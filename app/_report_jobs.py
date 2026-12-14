"""Observation of one BSP report form's actual background-job identifier."""
import hashlib
import re
import time

import _diagnostic_reads as D
import _code_execution as E
import _refs
import _snapshot_delivery
import tc1c


FORM = re.compile(r'\.ManagedForm\[([0-9a-fA-F-]{36})\]$')
STATES = ('active', 'completed', 'failed', 'canceled')
HINT = 'The background job state does not establish that the document is ready. Check report cells or read the document separately.'


def admit(reader, args):
    registry = _refs.for_client(reader.c)
    if 'ref' in args:
        key, handle = registry.resolve(args['ref'])
        ancestors = registry._lineage.get(key, ())
    else:
        key, handle = args['key'], args['handle']
        ancestors = D.LINEAGE.get()
    match = FORM.search(key or '')
    if not match or not handle:
        D.fail('invalid_arguments','Select the original ManagedForm of the report, not its window or document field.')
    reader.form = dict(key=key,handle=handle,id=D.uuid_text(match[1]),ancestors=[list(x) for x in ancestors])
    reader.binding_id = 'rj'+hashlib.sha256(D.encoded([
        _snapshot_delivery.reader(), reader.owner.entry.id if reader.owner.entry else id(reader.c),
        key, handle])).hexdigest()
    reader.binding = None
    reader.binding_origin = E.form_property_origin(reader.c,vars(reader.c).get('_testpilot_service'))
    if args.get('job_id') is not None:
        proof = reader.store.get(reader.binding_id,reader.c,reader.binding_origin)
        if (not proof or proof.get('kind')!='report_job' or
                any(proof['form'][k]!=reader.form[k] for k in ('key','handle','id'))
                or proof.get('id')!=args['job_id']):
            D.fail('report_job_not_observed','Use a job_id previously observed for this same report form and connection.')
        lineage=dict(proof['form']['ancestors'])
        for address,h in reader.form['ancestors']:
            if address in lineage and lineage[address]!=h:
                D.fail('ref_unavailable','The original form lineage changed.')
            lineage[address]=h
        reader.form['ancestors']=[list(x) for x in lineage.items()]
        reader.binding = proof


def invalidate(reader):
    reader.binding = None
    reader.store.remove(reader.binding_id)


def confirm_form(reader):
    def read():
        c,S = reader.c,reader.S
        for address,handle in (*reader.form['ancestors'],(reader.form['key'],reader.form['handle'])):
            obj = S._ref_live_object(c,address)
            if not obj or obj.get('key')!=address or (handle and obj.get('handle')!=handle):
                invalidate(reader)
                D.fail('ref_unavailable','The original report form disappeared or was replaced. Find it again.')
            if address==reader.form['key'] and obj.get('class')!='ManagedForm':
                invalidate(reader)
                D.fail('ref_unavailable','The original report form is no longer available.')
    try:
        reader.native_read(read)
    except (tc1c.OperationError,E.Failure) as exc:
        if getattr(exc,'code',None) in ('target_unavailable','service_form_protected'):
            invalidate(reader)
            D.fail('ref_unavailable','The original report form is no longer available.')
        raise


def malformed():
    D.fail('report_job_unavailable','The helper returned an invalid report-job observation.')


def validate_date(value, nullable=False):
    if nullable and value is None:
        return
    try:
        if not isinstance(value,str) or len(value)!=19 or D.iso_date(value)!=value:
            malformed()
    except D.Failure:
        malformed()


def observe(reader, args, *, operation='state', timeout=None):
    if reader.binding is not None and reader.binding_origin != reader.origin:
        invalidate(reader)
        D.fail('report_job_not_observed','The previous observation belongs to a replaced helper.')
    confirm_form(reader)
    proof = reader.binding
    result = reader.request('report_job', dict(operation=operation, form_id=reader.form['id'],
        job_id=proof['id'] if proof else None, report_name=proof['report_name'] if proof else None,
        session=proof['session'] if proof else None,
        session_started_at=proof['session_started_at'] if proof else None,
        error_chars=min(262144, args['max_response_bytes']*2),
        budget_ms=max(1,int(1000*min(D.remaining(reader.deadline),timeout or 3600)))),timeout)
    confirm_form(reader)
    if result.get('ok') is not True:
        if result.get('code') in ('report_job_changed','report_job_not_owned','ref_unavailable','report_job_unsupported'):
            invalidate(reader)
        return D.helper_failure(result,'report_job_unavailable')
    if result.get('form_id')!=reader.form['id']:
        invalidate(reader)
        malformed()
    name=result.get('report_name')
    session=result.get('session')
    if (not isinstance(name,str) or not name.startswith(('Отчет.','Report.'))
            or type(session) is not int or session<=0):
        malformed()
    validate_date(result.get('session_started_at'))
    validate_date(result.get('server_time'))
    if proof and (proof['report_name'],proof['session'],proof['session_started_at'])!=(
            name,session,result['session_started_at']):
        invalidate(reader)
        D.fail('report_job_changed','The report or its session changed.')
    if operation=='child_session':
        if not proof or result.get('job_id')!=proof['id']:
            malformed()
        return result
    old=reader.store.get(reader.binding_id,reader.c,reader.origin)
    if old and (old['report_name'],old['session'],old['session_started_at'])!=(
            name,session,result['session_started_at']):
        invalidate(reader)
        old=None
    status=result.get('job_status')
    job=result.get('job')
    if status=='not_observed' and job is None and not proof:
        # A bare read must not reuse yesterday's completed ID.
        return dict(ok=True,report_name=name,job_status=status,job=None,server_time=result['server_time'],
                    tracking_available=False)
    if status not in STATES or not isinstance(job,dict) or job.get('state')!=status:
        malformed()
    try:
        job_id = D.uuid_text(job.get('id'))
    except D.Failure:
        malformed()
    if proof and job_id!=proof['id']:
        invalidate(reader)
        D.fail('report_job_changed','The report form now refers to a different background job.')
    expected_fields=('id','state','name','method','started_at','finished_at','parent_session','error')
    if any(k not in job for k in expected_fields):
        malformed()
    parent=job['parent_session']
    if parent is not None and (type(parent) is not int or parent!=session):
        invalidate(reader)
        D.fail('report_job_not_owned','The background job belongs to another session.')
    for k in ('name','method','error'):
        if job[k] is not None and not isinstance(job[k],str):
            malformed()
    validate_date(job['started_at'],True)
    validate_date(job['finished_at'],True)
    if job.get('error_truncated') is True and (type(job.get('error_original_chars')) is not int
            or not isinstance(job['error'],str) or job['error_original_chars']<len(job['error'])):
        malformed()
    mapping = (old.get('mapping') if old and old.get('id')==job_id and old.get('report_name')==name
               and all(old['form'][k]==reader.form[k] for k in ('key','handle','id')) and old.get('session')==session
               and old.get('session_started_at')==result['session_started_at'] else None)
    reader.binding=dict(kind='report_job',id=job_id,form=reader.form, report_name=name,session=session,
                        session_started_at=result['session_started_at'],mapping=mapping)
    reader.binding_origin=reader.origin
    job={k:job[k] for k in (*expected_fields,'error_truncated','error_original_chars') if k in job}
    job.update(job_session=None,job_session_started_at=None,job_session_status='not_requested')
    if mapping:
        job.update(mapping,job_session_status='found' if status=='active' else 'previously_observed')
    return dict(ok=True,report_name=name,job_status=status,server_time=result['server_time'],
                tracking_available=False,job=job)


def child_session(reader,args,result):
    job=result['job']
    if job is None or job['job_session'] is not None:
        return result
    if result['job_status']!='active':
        job['job_session_status']='not_observed'
        return result
    budget=min(2.,D.remaining(reader.deadline)/4)
    if budget<.05:
        job['job_session_status']='budget_exhausted'
        return result
    old_deadline=reader.deadline
    wire_deadline=reader.c._io_deadline
    reader.deadline=min(old_deadline,time.monotonic()+budget)
    reader.c._io_deadline=min(wire_deadline,reader.deadline)
    try:
        mapping=observe(reader,args,operation='child_session',timeout=budget)
        if not mapping.get('ok'):
            if mapping.get('code') in ('report_job_changed','report_job_not_owned','ref_unavailable','report_job_unsupported'):
                return mapping
            job['job_session_status']='unavailable'
            return result
        status=mapping.get('job_session_status')
        if status=='found':
            number=mapping.get('job_session')
            started=mapping.get('job_session_started_at')
            if type(number) is not int or number<=0 or number==reader.binding['session']:
                malformed()
            validate_date(started)
            reader.binding['mapping']=dict(job_session=number,job_session_started_at=started)
            job.update(reader.binding['mapping'],job_session_status='found')
        elif status in ('permission_denied','not_observed','ambiguous','budget_exhausted','unavailable'):
            job['job_session_status']=status
        else:
            malformed()
    except (D.Failure,E.Failure,OSError,RuntimeError,ValueError) as exc:
        error=D.exception(exc)
        if error.get('code') in ('connection_changed','helper_not_ready','ref_unavailable','report_job_changed',
                                  'report_job_not_owned','diagnostic_cancelled','connection_reconnect_required'):
            raise
        if (vars(reader.c).get('_service_pending') or {}).get('purpose')==D.PURPOSE:
            job['job_session_status']='pending'
            result['helper_request_pending']=True
        else:
            job['job_session_status']='unavailable'
    finally:
        reader.deadline=old_deadline
        reader.c._io_deadline=wire_deadline
    return result


def run(reader,args):
    if reader.action=='get_report_job':
        result=observe(reader,args)
        if result.get('ok') and args['include_job_session']:
            result=child_session(reader,args,result)
        return result
    last=None
    while True:
        try:
            result=observe(reader,args)
        except (D.Failure,E.Failure,OSError,RuntimeError,ValueError) as exc:
            error=D.exception(exc)
            if error.get('code') not in ('diagnostic_timeout','execution_timeout'):
                raise
            result=dict(last or dict(job_status='unavailable',job=None,tracking_available=False),
                        ok=False,code='report_job_timeout',error='The background-job observation timed out. The job was not cancelled.')
            break
        if not result.get('ok'):
            break
        status=result['job_status']
        last=result
        if status=='not_observed':
            result=dict(result,ok=False,code='report_job_not_observed',
                error='No background job was observed in this form. Check the document or repeat the observation after a deferred start.')
            break
        if status!='active':
            if status!='completed':
                result=dict(result,ok=False,code='report_job_'+status,error='The background job '+status+'.')
            break
        left=D.remaining(reader.deadline)
        if left<=0:
            result=dict(last,ok=False,code='report_job_timeout',error='The background job did not finish within the timeout.')
            break
        event=D.CANCEL.get()
        delay=min(left,args['interval'])
        if event is not None:
            if event.wait(delay):
                D.fail('diagnostic_cancelled','The wait was cancelled. The job was not cancelled.')
        else:
            time.sleep(delay)
    return dict(result,result_ready=None,suggested_action='check_cells',hint=HINT)


def finalize(reader,args,result):
    # Measure the actual observation before storing its ID. A response that
    # cannot be returned must not make an unseen UUID usable on the next call.
    reader.binding_candidate=bool(reader.binding is not None and isinstance(result.get('job'),dict)
                                 and result['job'].get('id')==reader.binding['id'])
    result=dict(result,tracking_available=reader.binding_candidate)
    if not result.get('ok'):
        result.setdefault('job_status','unavailable')
        result.setdefault('job',None)
    return fit(reader,args,D.common(reader,result))


def publish(reader,args,result):
    # This runs after the final connection/instance verification. Recheck
    # the owner under the store lock immediately before publishing the proof.
    if reader.binding_candidate and isinstance(result.get('job'),dict) and result['job'].get('id')==reader.binding['id']:
        try:
            saved=reader.store.put(reader.binding_id,reader.c,reader.origin,reader.binding,
                                  confirm=reader.confirm_delivery)
        except D.Failure as exc:
            if exc.code not in ('connection_busy','diagnostic_timeout'):
                raise
            saved=False
        if not saved:
            result=dict(result,tracking_available=False)
            result=fit(reader,args,result)
    return result


def fit(reader,args,result):
    limit=args['max_response_bytes']
    if len(D.encoded(result))<=limit:
        return result
    job=result.get('job')
    if isinstance(job,dict) and isinstance(job.get('error'),str):
        original=job['error']
        job['error_original_chars']=max(len(original),job.get('error_original_chars') or 0)
        job['error_truncated']=True
        lo,hi=0,len(original)
        while lo<hi:
            mid=(lo+hi+1)//2
            job['error']=original[:mid]
            if len(D.encoded(result))<=limit:lo=mid
            else:hi=mid-1
        job['error']=original[:lo]
        if len(D.encoded(result))<=limit:
            return result
    return D.bounded_error(reader,dict(ok=False,code='report_job_response_limit',
        error='The complete job observation exceeds max_response_bytes. Increase the response limit.'),
        limit,'report_job_response_limit')
