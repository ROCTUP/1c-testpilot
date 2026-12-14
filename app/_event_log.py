"""Current-session event log and immutable reverse-page continuations."""
import uuid
import base64
import json

import _diagnostic_reads as D
import _code_execution as E

COLUMNS = ('date', 'session', 'level', 'event', 'comment', 'user', 'application',
           'computer', 'metadata', 'data_presentation', 'transaction_status')
DEFAULT_COLUMNS = ['date', 'session', 'level', 'event', 'comment', 'metadata', 'data_presentation']
LEVELS = ('error', 'warning', 'information', 'note')
NATIVE_LIMIT = 5000
PROOF_BYTES = 1048576
FILTERS = frozenset({'date_from', 'date_to', 'levels', 'events', 'session',
                     'comment_contains', 'columns', 'limit'})


def strings(value, name, allowed=None):
    if value is None:
        return None
    if (not isinstance(value, list) or not 1 <= len(value) <= 100
            or any(not isinstance(v, str) or not v or len(v)>2048 or
                   (allowed is not None and v not in allowed) for v in value)):
        D.fail('invalid_arguments', f'{name} must be a nonempty list of valid strings.')
    if len(set(value)) != len(value):
        D.fail('invalid_arguments', f'{name} must not contain duplicates.')
    return value


def validate(args):
    extra = set(args) - FILTERS - {'connection_id', 'max_response_bytes', 'cursor', 'timeout'}
    if extra:
        D.unsupported_parameters(extra,'Unsupported event-log parameter.')
    args = dict(args)
    args['timeout'] = D.finite(args.get('timeout', 30), 'timeout')
    args['max_response_bytes'] = D.response_limit(args.get('max_response_bytes', 65536))
    cursor = args.get('cursor')
    if cursor is not None:
        if not isinstance(cursor, str) or not cursor.startswith('el') or len(cursor)!=34:
            D.fail('invalid_arguments', 'Use next_cursor returned by get_event_log.')
        if FILTERS & args.keys():
            D.fail('invalid_arguments', 'Continue with cursor, connection_id, timeout and max_response_bytes only.')
        return args
    start = D.iso_date(args.get('date_from'))
    end = D.iso_date(args.get('date_to'), upper=True)
    if start is not None and end is not None and start>end:
        D.fail('invalid_arguments', 'date_from must not exceed date_to.')
    session = args.get('session')
    if session is not None:
        sessions = session if isinstance(session,list) else [session]
        if (not 1<=len(sessions)<=100 or any(type(x) is not int or not 0<x<=2147483647 for x in sessions)
                or len(set(sessions))!=len(sessions)):
            D.fail('invalid_arguments','session must be a positive integer or a list of up to 100 distinct positive integers.')
        if start is None or end is None:
            D.fail('invalid_arguments','Explicit session selection requires date_from and date_to.')
    columns = strings(args.get('columns'), 'columns', COLUMNS) or DEFAULT_COLUMNS
    columns = ['date','session', *(x for x in columns if x not in ('date','session'))]
    comment = args.get('comment_contains')
    if comment is not None and (not isinstance(comment,str) or not comment or len(comment)>2048):
        D.fail('invalid_arguments','comment_contains must be a nonempty string up to 2048 characters.')
    limit = args.get('limit',100)
    if type(limit) is not int or not 1<=limit<=500:
        D.fail('invalid_arguments','limit must be an integer from 1 to 500.')
    args.update(date_from=start, date_to=end, session=session, columns=columns, limit=limit,
                levels=strings(args.get('levels'),'levels',LEVELS), events=strings(args.get('events'),'events'),
                comment_contains=comment)
    return args


def admit(reader, args):
    reader.cursor = None
    if args.get('cursor') is not None:
        origin = E.form_property_origin(reader.c, vars(reader.c).get('_testpilot_service'))
        previous,reader.cursor_pin = reader.store.pin(args['cursor'], reader.c, origin)
        if previous is None or previous.get('kind') != 'event_log':
            D.fail('cursor_unavailable', 'This event-log cursor expired or belongs to another reader, connection or helper. Start a new query.')
        reader.cursor = previous
        reader.cursor_origin = origin


def malformed():
    D.fail('event_log_unavailable', 'The helper returned an invalid or incomplete event-log page.')


def exact_date(value):
    if not isinstance(value,str) or len(value)!=19:
        malformed()
    try:
        if D.iso_date(value) != value:
            malformed()
    except D.Failure:
        malformed()
    return value


def valid_proof(value, row=None):
    if not isinstance(value,str) or len(value)>PROOF_BYTES:
        return False
    try:
        if value.startswith('h:'):
            return len(value)==46 and len(base64.b64decode(value[2:],validate=True))==32
        if value.startswith('j:') and len(value.encode('utf8'))<=PROOF_BYTES+2:
            observed=json.loads(value[2:])
            return isinstance(observed,dict) and (row is None or row==observed)
    except (ValueError,UnicodeError):
        pass
    return False


def run(reader, args):
    if reader.cursor is not None:
        if reader.cursor_origin != reader.origin:
            D.fail('cursor_unavailable','The event-log cursor belongs to a replaced helper.')
        query = reader.cursor['query']
        fixed = reader.cursor['fixed']
        boundary = reader.cursor['boundary']
        expected_session = reader.cursor['reader_session']
    else:
        query = {k:args[k] for k in FILTERS}
        fixed = boundary = None
        expected_session = None
    limit = args['max_response_bytes']
    result = reader.request('event_log', dict(query=query, fixed=fixed, boundary=boundary,
                                             reader_session=expected_session,
                                             transport_bytes=8*limit+PROOF_BYTES))
    if result.get('ok') is not True:
        return D.helper_failure(result,'event_log_unavailable')
    fixed_out = result.get('fixed')
    if not isinstance(fixed_out,dict):
        malformed()
    needed = {'scope','session','date_from','date_to'}
    own = query['session'] is None
    if own:
        needed.add('session_started_at')
    if set(fixed_out) != needed or fixed_out['scope']!=('current_session' if own else 'selected_sessions'):
        malformed()
    start,end=exact_date(fixed_out['date_from']),exact_date(fixed_out['date_to'])
    if own:
        if type(fixed_out['session']) is not int or fixed_out['session']<=0:
            malformed()
        exact_date(fixed_out['session_started_at'])
        if start<fixed_out['session_started_at']:
            malformed()
    else:
        actual=fixed_out['session']
        if (actual!=query['session'] or
                (isinstance(actual,list) and any(type(n) is not int for n in actual)) or
                (not isinstance(actual,list) and type(actual) is not int)):
            malformed()
    if fixed is not None and fixed != fixed_out:
        D.fail('event_log_changed','The event-log session or fixed period changed.')
    session_witness=result.get('reader_session')
    if (not isinstance(session_witness,dict) or set(session_witness)!={'session','session_started_at'}
            or type(session_witness['session']) is not int or session_witness['session']<=0):
        malformed()
    exact_date(session_witness['session_started_at'])
    if expected_session is not None and session_witness!=expected_session:
        D.fail('event_log_changed','The server session of the reader changed. Start a new query.')
    if own and (session_witness['session']!=fixed_out['session']
                or session_witness['session_started_at']!=fixed_out['session_started_at']):
        malformed()
    reader.read_session=session_witness
    now = exact_date(result.get('server_time'))
    if end>now or (query['date_from'] is not None and start<query['date_from']) or (
            query['date_to'] is not None and end>query['date_to']):
        malformed()
    columns = query['columns']
    items = result.get('candidates')
    more = result.get('has_more')
    if not isinstance(items,list) or len(items)>query['limit'] or type(more) is not bool:
        malformed()
    sessions = fixed_out['session'] if isinstance(fixed_out['session'],list) else [fixed_out['session']]
    last = boundary['date'] if boundary else end
    for item in items:
        if not isinstance(item,dict) or set(item)!={'entry','proof'}:
            malformed()
        row = item['entry']
        if (not isinstance(row,dict) or set(row)!=set(columns)
                or item['proof'] is not None and not valid_proof(item['proof'],row)):
            malformed()
        date = exact_date(row['date'])
        if not start<=date<=last or type(row['session']) is not int or row['session'] not in sessions:
            malformed()
        last = date
        for col,v in row.items():
            if col in ('date','session'):
                continue
            if col=='level':
                if v not in (*LEVELS,'unknown'):
                    malformed()
            elif col=='metadata' and isinstance(v,list):
                if any(not isinstance(m,str) for m in v):
                    malformed()
            elif v is not None and not isinstance(v,str):
                malformed()
    lookahead = result.get('lookahead')
    if lookahead is not None:
        if not isinstance(lookahead,dict) or set(lookahead)!={'date','proof'} or not more:
            malformed()
        date=exact_date(lookahead['date'])
        if not start<=date<=last or not valid_proof(lookahead['proof']):
            malformed()
    if boundary:
        # The helper has verified the skipped prefix; independently check the
        # next witness that has actually been transferred to the manager.
        first = dict(date=items[0]['entry']['date'],proof=items[0]['proof']) if items else lookahead
        if first != boundary['next']:
            D.fail('event_log_changed','The inclusive event-log boundary changed. Start a new query.')
    if not items and more:
        D.fail('event_log_transport_limit','The first unread event could not be transferred within the helper transport limit.')
    if len(D.encoded(result))>8*limit+2*PROOF_BYTES:
        D.fail('event_log_transport_limit','The helper event-log response exceeded its transport limit.')
    reader.page = (query, fixed_out, boundary, items, more, lookahead)
    return dict(ok=True, **fixed_out, server_time=now, columns=columns,
                time_precision='second', order='newest_first')


def continuation(query, fixed, previous, items, next_item, reader_session):
    if not items or next_item is None:
        return None
    date = items[-1]['entry']['date']
    prefix = [item['proof'] for item in items if item['entry']['date']==date]
    if previous is not None and previous['date']==date:
        prefix = previous['prefix']+prefix
    # No page is allowed to consume the last native slot and blindly assume
    # that it can skip an unbounded number of rows in the same second.
    if len(prefix)>=NATIVE_LIMIT-1 or any(not valid_proof(p) for p in prefix) or not valid_proof(next_item['proof']):
        return None
    boundary = dict(date=date,prefix=prefix,next=next_item)
    if len(D.encoded(boundary))>PROOF_BYTES:
        return None
    return dict(kind='event_log',query=query,fixed=fixed,boundary=boundary,reader_session=reader_session)


def finalize(reader, args, result):
    limit = args['max_response_bytes']
    reader.page_output=None
    if result.get('ok') is not True:
        return D.bounded_error(reader,result,limit,'event_log_response_limit')
    query,fixed,previous,items,more,lookahead = reader.page
    base = D.common(reader,result)
    rows = reader.S._profiles.redact([r['entry'] for r in items])
    sizes = [0]
    for row in rows:
        sizes.append(sizes[-1]+len(D.encoded(row)))
    token = 'el'+uuid.uuid4().hex
    pinned = (args['cursor'],) if args.get('cursor') else ()
    options=page_options(reader,base,sizes,token,query,fixed,previous,items,more,lookahead)
    reader.page_output=(base,rows,token,pinned,query,fixed,previous,items,options)
    return choose_page(reader,args,save=False)


def publish(reader,args,result):
    if reader.page_output is None:
        return result
    # Re-evaluate against current capacity only after the dispatcher confirmed
    # the owner. No previous cursor is evicted by an undeliverable candidate.
    return choose_page(reader,args,save=True)


def choose_page(reader,args,*,save):
    base,rows,token,pinned,query,fixed,previous,items,options=reader.page_output
    limit=args['max_response_bytes']
    # Only a short capacity decision and one actual allocation require
    # the shared store lock. In particular, building each possible boundary
    # never reparses/rehashes thousands of already verified skipped rows.
    with reader.store.access():
        capacity=reader.store.capacity(reader.c,reader.origin,protected=pinned)
        choice=fallback=None
        required=None
        for count,has_more,saved_size,next_item,with_cursor,without_boundary,without_cache in reversed(options):
            can_save=has_more and saved_size is not None and saved_size<=capacity
            response_size=(with_cursor if can_save else without_cache if saved_size is not None and has_more
                           else without_boundary)
            if count==1:required=response_size
            if response_size>limit:continue
            variant=(count,has_more,can_save,saved_size,next_item)
            if not has_more or can_save:
                choice=variant
                break
            if fallback is None:fallback=variant
        choice=choice or fallback
        if choice is not None:
            count,has_more,can_save,saved_size,next_item=choice
            D.check_deadline(reader.deadline)
            if save:
                reader.confirm_delivery()
            response=dict(base,entries=rows[:count],returned=count,has_more=has_more,next_cursor=None)
            if can_save:
                if save:
                    saved=continuation(query,fixed,previous,items[:count],next_item,reader.read_session)
                    def confirm():
                        D.check_deadline(reader.deadline)
                        reader.confirm_delivery()
                    if saved is None or not reader.store.put(token,reader.c,reader.origin,saved,protected=pinned,confirm=confirm):
                        D.fail('diagnostic_cache_limit','The diagnostic continuation could not be reserved. Retry with narrower filters.')
                response['next_cursor']=token
            elif has_more:
                response['continuation_error']='diagnostic_cache_limit' if saved_size is not None else 'event_log_boundary_limit'
                response['hint']='Narrow the period or filters to continue.'
            return response
    if items:
        return D.bounded_error(reader,dict(ok=False,code='event_log_record_too_large',
            error='The next complete event does not fit. Increase max_response_bytes or start a new query with fewer columns.',
            required_bytes=required),limit,'event_log_response_limit')
    return D.bounded_error(reader,dict(ok=False,code='event_log_response_limit',
        error='The event-log response metadata does not fit.'),limit,'event_log_response_limit')


def page_options(reader,base,sizes,token,query,fixed,previous,items,more,lookahead):
    """Exact incremental byte counts, including every possible boundary."""
    options=[]
    prev_proofs=previous['prefix'] if previous else []
    previous_bytes=sum(len(D.encoded(p)) for p in prev_proofs)
    saved_base=len(D.encoded(dict(kind='event_log',query=query,fixed=fixed,boundary=None,
                                  reader_session=reader.read_session)))-4
    group_date=None
    prefix_bytes=prefix_count=0
    prefix_valid=True
    for count in range(1,len(items)+1) if items else (0,):
        D.check_deadline(reader.deadline)
        next_item=(dict(date=items[count]['entry']['date'],proof=items[count]['proof'])
                   if count<len(items) else lookahead)
        has_more=more or count<len(items)
        saved_size=None
        if count:
            item=items[count-1];date=item['entry']['date'];proof=item['proof']
            if date!=group_date:
                group_date=date
                same=previous is not None and previous['date']==date
                prefix_count=len(prev_proofs) if same else 0
                prefix_bytes=previous_bytes if same else 0
                prefix_valid=True
            prefix_count+=1
            prefix_bytes+=len(D.encoded(proof))
            prefix_valid=prefix_valid and proof is not None
            if has_more and next_item is not None and next_item['proof'] is not None and prefix_valid:
                boundary_size=(len(D.encoded(dict(date=date,prefix=[],next=None)))-4
                               +len(D.encoded(next_item))+prefix_bytes+prefix_count-1)
                if prefix_count<NATIVE_LIMIT-1 and boundary_size<=PROOF_BYTES:
                    saved_size=saved_base+boundary_size
        response=dict(base,entries=[],returned=count,has_more=has_more,next_cursor=None)
        row_size=sizes[count]+max(count-1,0)
        no_cursor_size=len(D.encoded(response))+row_size
        with_cursor=len(D.encoded(dict(response,next_cursor=token)))+row_size
        if has_more:
            common=dict(response,hint='Narrow the period or filters to continue.')
            without_boundary=len(D.encoded(dict(common,continuation_error='event_log_boundary_limit')))+row_size
            without_cache=len(D.encoded(dict(common,continuation_error='diagnostic_cache_limit')))+row_size
        else:
            without_boundary=without_cache=no_cursor_size
        options.append((count,has_more,saved_size,next_item,with_cursor,without_boundary,without_cache))
    return options
