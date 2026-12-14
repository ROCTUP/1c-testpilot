"""Non-recorded, strictly correlated performance samples for pytest."""
from dataclasses import dataclass
from decimal import Decimal, localcontext
import json
import math
import re
import struct
import time

import guids as G
import tc1c
import _diagnostic_reads as D


ALIASES = {'Вызовы':'calls', 'Calls':'calls', 'Длительность':'duration', 'Duration':'duration',
           'Отправлено':'sent_bytes','Sent':'sent_bytes',
           'Принято':'received_bytes','Received':'received_bytes'}
FIELDS = ('calls','duration','sent_bytes','received_bytes')
TYPE = bytes.fromhex('9d013842497ec94f91dbb6b951d5cf8e')
MAX_EXPONENT = 512


def number(raw, pos):
    if pos>=len(raw):
        raise ValueError
    tag = raw[pos]
    if 0x81<=tag<=0x8a:
        return pos+1, Decimal(tag-0x81)
    fmt={0x8b:'<B',0x8d:'<H',0x8f:'<i'}.get(tag)
    if fmt:
        end=pos+1+struct.calcsize(fmt)
        if end>len(raw):raise ValueError
        return end,Decimal(struct.unpack_from(fmt,raw,pos+1)[0])
    if raw[pos:pos+2]==b'\x96\x1a' and pos+3<=len(raw):
        end=pos+3+raw[pos+2]
        if end>len(raw):raise ValueError
        value=raw[pos+3:end]
        if not re.fullmatch(rb'[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?',value):
            raise ValueError
        # Bound the exponent before Decimal can allocate or expand anything.
        exponent=re.search(rb'[eE]([+-]?\d+)$',value)
        if exponent and (len(exponent[1].lstrip(b'+-'))>4 or abs(int(exponent[1]))>MAX_EXPONENT):
            raise ValueError
        decimal=Decimal(value.decode('ascii'))
        if abs(decimal.as_tuple().exponent)>MAX_EXPONENT or abs(decimal.adjusted())>MAX_EXPONENT:
            raise ValueError
        return end,decimal
    raise ValueError


def metrics(body):
    prefix=b'\x81\x81\x81\xe1\x82\xcb\x23\x95'+TYPE
    if not body.startswith(prefix):raise ValueError
    p=len(prefix)
    if p>=len(body):raise ValueError
    tag=body[p];p+=1
    if 0xc1<=tag<=0xca:
        count=tag-0xc1
    elif tag in (0xcb,0xcd,0xcf):
        width={0xcb:1,0xcd:2,0xcf:4}[tag]
        if p+width>len(body):raise ValueError
        count=int.from_bytes(body[p:p+width],'little');p+=width
    else:
        raise ValueError
    if not 4<=count<=64:raise ValueError
    seen=set();out={}
    for i in range(count):
        prefix=b'\xc0\x4b\x53' if i==0 else b'\xe0\x4b\x53'
        if body[p:p+3]!=prefix:raise ValueError
        p+=3
        if p>=len(body) or body[p] not in range(0x97,0x9d):raise ValueError
        size,name=tc1c._text_at(body,p,compact=False)
        if not size or not name or name in seen:raise ValueError
        seen.add(name);p+=size
        if body[p:p+2]!=b'\xeb\x4e':raise ValueError
        p,value=number(body,p+2)
        if body[p:p+1]!=b'\x20' or not value.is_finite() or value<0:raise ValueError
        p+=1
        field=ALIASES.get(name)
        if field:
            if field!='duration' and value!=value.to_integral_value():raise ValueError
            if field in out and out[field]!=value:raise ValueError
            out[field]=value
    if body[p:]!=b'\x20\x20\x20' or set(out)!=set(FIELDS):
        raise ValueError
    return out


def reply(raw):
    p=tc1c._reply_status_offset(raw,G.GET_PERFORMANCE,expected_receiver=None)
    end=tc1c.result_end(raw)
    status=tc1c.decode_operation_status(raw,G.GET_PERFORMANCE,expected_receiver=None)
    if p is None or end<p or status is None:
        return None
    if status!=0:
        return dict(ok=False,code='counters_unavailable',status_code=status)
    try:
        return dict(ok=True,values=metrics(raw[p:end]))
    except (ValueError,ArithmeticError,UnicodeError,struct.error):
        # The response belongs to this command. The metric grammar, not the
        # transport correlation, failed; do not desynchronise a live client.
        return dict(ok=False,code='counters_unavailable')


@dataclass
class Sample:
    owner: tuple
    generation: int
    values: dict


def unavailable(reason):
    return dict(status='unavailable',reason=reason)


def prepared_owner(client):
    try:
        return D.capture(client._runtime.pool,{},diagnostic=False)
    except (D.Failure,D._connections.ConnectionError):
        return None


def sample(client, *, expected=None, prepared=None):
    """A five-second passive read; never reconnect or clean up another owner."""
    import _runtime as S
    deadline=time.monotonic()+5
    lock=client._lock
    acquired=False
    try:
        acquired=D.acquire(lock,deadline)
        if client._closed:
            return unavailable('connection_changed')
        with D.lease(client._runtime.pool,'pytest_performance',deadline,
                     expected=expected.owner if expected else prepared) as owner:
            wire=owner.client
            version=wire.platform_version or wire.DEFAULT_VER
            if S._ver_tuple(version)<S._ver_tuple('8.3.6'):
                return unavailable('unsupported_platform_version')
            D.passive_state(wire)
            generation=wire._performance_reset_generation
            if expected and generation!=expected.generation:
                return unavailable('counters_reset')
            old_deadline,track=wire._io_deadline,wire._track
            wire._io_deadline=min(deadline,old_deadline) if old_deadline is not None else deadline
            wire._track=None
            token=tc1c.DEFER_TRANSPORT_CLEANUP.set(True)
            try:
                try:
                    verdict=wire.send_cmd(G.GET_PERFORMANCE,None,kind='read818',middle=tc1c.PERF_MIDDLE,
                                          reply_validator=reply,decode_values=False)['verdict']
                except TimeoutError:
                    witnesses=wire._pending_replies
                    if (D.remaining(wire._io_deadline)>0 and wire._pending==1 and wire.known_pending()
                            and len(witnesses)==1 and witnesses[0].socket is wire.s
                            and (witnesses[0].method,witnesses[0].receiver,witnesses[0].kind,witnesses[0].validator)==
                                (G.GET_PERFORMANCE,None,'read818',reply)
                            and not vars(wire).get('_pending_reply_owner') and not vars(wire).get('_pending_reply_callback')):
                        verdict=wire.drain_pending(deadline=wire._io_deadline,require_known=True)[0][1]
                    else:
                        raise
                owner.verify()
                if wire._performance_reset_generation!=generation:
                    return unavailable('counters_reset')
                if not verdict or verdict.get('ok') is not True:
                    return unavailable('counters_unavailable')
                return Sample((owner.entry,wire,owner.stamp),generation,verdict['values'])
            finally:
                wire._io_deadline,wire._track=old_deadline,track
                tc1c.DEFER_TRANSPORT_CLEANUP.reset(token)
    except (D.Failure,S._connections.ConnectionError,OSError,RuntimeError,ValueError,ArithmeticError,
            TypeError,AttributeError,KeyError) as exc:
        code=getattr(exc,'code',None)
        if not acquired or code in ('connection_busy','diagnostic_timeout'):
            return unavailable('connection_busy')
        if code in ('connection_changed','connection_not_found','not_connected'):
            return unavailable('connection_changed')
        return unavailable('end_read_failed' if expected else 'start_read_failed')
    finally:
        if acquired:
            lock.release()


def json_number(value):
    if not value.is_finite() or value<0 or value.adjusted()>308:
        raise ValueError
    if value==value.to_integral_value():
        return int(value)
    f=float(value)
    if not math.isfinite(f) or Decimal(json.dumps(f,allow_nan=False))!=value:
        raise ValueError
    return f


def finish(client, start):
    if not isinstance(start,Sample):
        return start
    end=sample(client,expected=start)
    if not isinstance(end,Sample):
        return end
    if start.owner!=end.owner or start.generation!=end.generation:
        return unavailable('connection_changed')
    try:
        with localcontext() as context:
            context.prec=2*MAX_EXPONENT+512
            delta={k:end.values[k]-start.values[k] for k in FIELDS}
        if any(v<0 for v in delta.values()):
            return unavailable('counters_reset')
        return dict(status='measured',**{k:json_number(v) for k,v in delta.items()})
    except (ValueError,ArithmeticError,KeyError):
        return unavailable('counters_unavailable')
