"""Bounded, typed comparison primitives shared by portable test references."""
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import time

import _check_matching as matching


DEADLINE=ContextVar('reference_deadline',default=None)
CLOSED=ContextVar('reference_cancelled',default=None)
DEFAULT_RESPONSE=65536


class Failure(RuntimeError):
    def __init__(self,code,message,**details):
        super().__init__(message)
        self.code,self.details=code,details

    def result(self):
        return dict(ok=False,code=self.code,error=str(self),**self.details)


def fail(code,message,**details):
    raise Failure(code,message,**details)


def check(deadline=None,closed=None):
    if closed is None:closed=CLOSED.get()
    if closed is not None and closed.is_set():fail('operation_cancelled','The reference operation was cancelled.')
    end=DEADLINE.get() if deadline is None else deadline
    if end is not None and time.monotonic()>=end:fail('reference_io_timeout','The reference operation exceeded its I/O deadline.')


def number(value,name,low,high):
    if type(value) not in (int,float) or not math.isfinite(value) or not low<=value<=high:
        fail('invalid_arguments',f'{name} must be a finite number from {low} to {high}.')
    return value


def integer(value,name,low,high):
    if type(value) is not int or not low<=value<=high:
        fail('invalid_arguments',f'{name} must be an integer from {low} to {high}.')
    return value


def text(value,name,*,empty=False,limit=4096):
    if type(value) is not str or (not empty and not value) or len(value)>limit:
        fail('invalid_arguments',f'{name} must be a string of at most {limit} characters.')
    try:value.encode('utf8')
    except UnicodeError:fail('invalid_arguments',f'{name} must contain valid Unicode.')
    return value


def boolean(value,name):
    if type(value) is not bool:fail('invalid_arguments',f'{name} must be a boolean.')
    return value


def enum(value,name,choices):
    if type(value) is not str or value not in choices:
        fail('invalid_arguments',f'{name} must be one of '+', '.join(choices)+'.')
    return value


def unique_strings(value,name,*,limit=10000,nonempty=True):
    if not isinstance(value,list) or len(value)>limit or (nonempty and not value):
        fail('invalid_arguments',f'{name} must be a list of unique strings.')
    result=[text(v,name) for v in value]
    if len(set(result))!=len(result):fail('invalid_arguments',f'{name} contains duplicate values.')
    return result


def keys(obj,allowed,required=(),name='record'):
    if type(obj) is not dict or set(obj)-set(allowed) or set(required)-set(obj):
        fail('invalid_arguments',f'Invalid {name}; expected fields: '+', '.join(allowed)+'.')
    return obj


def decimal(value):
    """Exact finite values; bound coefficient/exponent before arithmetic."""
    try:
        raw=str(value)
        if len(raw)>10000:raise ValueError
        d=Decimal(raw)
        t=d.as_tuple()
        if not d.is_finite() or len(t.digits)>10000 or abs(t.exponent)>10000:raise ValueError
        return d
    except (ValueError,InvalidOperation,OverflowError):
        fail('value_unavailable','The decimal value exceeds the supported exact numeric range.')


def within(left,right,tolerance):
    values=[decimal(v).as_tuple() for v in (left,right,tolerance)]
    exponent=min(v.exponent for v in values)
    def coefficient(v):
        n=0
        for digit in v.digits:n=n*10+digit
        return (-n if v.sign else n)*10**(v.exponent-exponent)
    a,b,t=map(coefficient,values)
    return abs(a-b)<=t


def numeric_text(value,separator):
    if type(value) is not str:return None
    if len(value)>10000:return None
    # Use the same accepted grouping/decimal grammar as check_fields.
    values={matching._number(value,s) for s in (('.',',') if separator=='auto' else (separator,))}-{None}
    return next(iter(values)) if len(values)==1 else None


def _unique(pairs):
    obj={}
    for key,value in pairs:
        if key in obj:fail('invalid_file_format','Duplicate JSON object key.',key=key[:240])
        obj[key]=value
    return obj


def json_loads(data,*,numeric=False,budget=128*1024**2):
    # Check byte size before materialization; verify depth and allocation as
    # well as duplicate keys. JSON surrogates are not portable UTF-8 values.
    if len(data)>budget//4:fail('resource_limit','The JSON document exceeds the comparison memory budget.')
    try:
        obj=json.loads(data.decode('utf-8-sig') if isinstance(data,bytes) else data,
                       object_pairs_hook=_unique,parse_constant=lambda x:fail('invalid_file_format','Non-finite JSON number.'),
                       **({'parse_float':decimal,'parse_int':decimal} if numeric else {}))
    except (ValueError,UnicodeError,RecursionError) as exc:fail('invalid_file_format','The JSON document is invalid: '+str(exc)[:240])
    stack=[(obj,0)];used=0
    while stack:
        check()
        value,depth=stack.pop()
        if depth>80:fail('resource_limit','The JSON document is nested too deeply.')
        used+=64
        if isinstance(value,dict):
            used+=64*len(value)
            for k,v in value.items():stack.extend(((k,depth+1),(v,depth+1)))
        elif isinstance(value,list):
            used+=16*len(value);stack.extend((v,depth+1) for v in value)
        elif isinstance(value,str):
            try:used+=len(value.encode('utf8'))*4
            except UnicodeError:fail('invalid_file_format','The JSON contains invalid Unicode.')
        elif isinstance(value,Decimal):used+=len(value.as_tuple().digits)*2
        elif isinstance(value,float) and not math.isfinite(value):
            fail('invalid_file_format','The JSON contains a non-finite number.')
        if used>budget:fail('resource_limit','The JSON model exceeds the comparison memory budget.')
    return obj


def jsonable(value):
    if isinstance(value,Decimal):return str(value)
    if isinstance(value,dict):return {str(k):jsonable(v) for k,v in value.items()}
    if isinstance(value,(list,tuple)):return [jsonable(v) for v in value]
    return value


def encoded(value):
    return json.dumps(jsonable(value),ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf8')


def preview(value,limit):
    value=jsonable(value)
    if type(value) is str and len(value)>limit:
        return dict(text_preview=value[:limit],text_truncated=True,text_length=len(value),
                    text_sha256=hashlib.sha256(value.encode('utf8')).hexdigest())
    if isinstance(value,(dict,list)):
        # Large nested differences must not turn a diagnostic into a second
        # copy of the whole document. Preserve the digest of the full value.
        if isinstance(value,dict) and len(value)<=32 and all(len(k)<=limit for k in value):
            return {k:preview(v,limit) for k,v in value.items()}
        if isinstance(value,list) and len(value)<=32:return [preview(v,limit) for v in value]
        digest=hashlib.sha256();first=[];remaining=limit;length=0
        for part in json.JSONEncoder(ensure_ascii=False,sort_keys=True,separators=(',',':')).iterencode(value):
            check();digest.update(part.encode('utf8'));length+=len(part)
            if remaining:
                sample=part[:remaining];first.append(sample);remaining-=len(sample)
        return dict(value_preview=''.join(first),value_truncated=True,value_length=length,value_sha256=digest.hexdigest())
    return value


class Differences:
    def __init__(self,max_differences=20,max_value_chars=500):
        self.limit,self.chars=max_differences,max_value_chars
        self.items=[];self.count=0;self.unknown=False;self.partial=False;self.unknown_reasons=[];self.compared={}

    def add(self,kind,expected=None,actual=None,**identity):
        self.count+=1
        if len(self.items)<self.limit:
            self.items.append(preview(dict(kind=kind,expected=expected,actual=actual,**identity),self.chars))

    def unavailable(self,reason,**identity):
        self.unknown=True
        if len(self.unknown_reasons)<self.limit:
            self.unknown_reasons.append(preview(dict(reason=reason,**identity),self.chars))

    def result(self,**extra):
        matched=False if self.count else None if self.unknown else True
        out=dict(ok=matched is True,matched=matched,complete=not self.unknown and not self.partial,compared=self.compared,
                 difference_count=None if self.unknown else self.count,differences=self.items,
                 differences_truncated=self.count>len(self.items),**extra)
        if self.unknown:out.update(observed_difference_count=self.count,unavailable=self.unknown_reasons)
        if matched is not True:out.update(code='check_failed' if matched is False else 'comparison_unavailable',
                    error='The observed state differs from the baseline.' if matched is False else 'The requested comparison could not be completely verified.')
        return out


def payload_size(value,*,toon=False):
    if toon:
        from toon_format import encode
        return len(encode(jsonable(value)).encode('utf8'))
    return len(json.dumps(jsonable(value),ensure_ascii=False,allow_nan=False).encode('utf8'))


def bounded_result(result,limit):
    # Use both encodings to keep Python, JSON and TOON reply sizes bounded.
    # Pagination-specific code has already selected and advanced its page.
    def fits(value):return max(payload_size(value),payload_size(value,toon=True))<=limit-512
    if fits(result):return result
    out=dict(result)
    for field in ('differences','unavailable','ignored','table_effects','errors'):
        values=out.get(field)
        if isinstance(values,list) and values:
            while values and not fits(out):
                values=values[:len(values)//2];out[field]=values
                out[field+'_truncated']=True
    if fits(out):return out
    if any(field in out for field in ('rows','matches','areas','images','items','unavailable_cells')):
        # Never advance a saved page past entries dropped by final formatting.
        return dict(ok=False,complete=False,code='response_budget_exceeded',
                    error='The selected page exceeds the response budget. Request a larger max_response_bytes or a smaller page.',
                    **{k:out[k] for k in ('save_accepted','saved','file_verified','format_verified','source_sha256') if k in out})
    # Long diagnostic names/messages are previews; never advertise a
    # shortened path as an actionable filename. Preserve the exact receipt.
    important=('ok','matched','complete','coverage_complete','code','save_accepted','saved','file_verified',
               'format_verified','source_retained','export_id','next_offset','next_address','has_more',
               'total_count','difference_count','observed_difference_count','row_count','element_count',
               'table_count','schema_version','baseline_sha256','actual_sha256','source_sha256','scanned_cells','match_count','nonempty_cells',
               'diagnostics_artifact_id','diagnostics_complete','verification_reason','file_size','format',
               'retry_source_location','suggested_action')
    small={k:out[k] for k in important if k in out}
    small['response_truncated']=True
    if 'error' in out:small['error']=str(out['error'])[:300]
    if 'filename' in out:small['filename_preview']=str(out['filename'])[:256]
    if 'diagnostics_dir' in out:small['diagnostics_dir_preview']=str(out['diagnostics_dir'])[:256]
    return small
