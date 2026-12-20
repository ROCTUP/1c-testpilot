"""Source-aware admission and public operations for persistent test references."""
from contextlib import contextmanager,ExitStack,nullcontext
import inspect
import json
import sys
import time
from types import SimpleNamespace

import _reference_common as C
import _reference_files as Files
import _form_baselines as Forms
import _file_comparison as FileComparison
import _mxl_document as Documents
import _mxl_details as Details
import _mxl_reader as M
import _report_table_projection as ReportTable
import _document_exports as Export
import _snapshot_delivery as Delivery
import _snapshots as N
import _artifacts as A
import _connections
import _refs
import _checks
import _html_response
import _field_batches as B
import _call_logging
import tc1c


ACTIONS=dict(save_baseline='tc_form',check_baseline='tc_form',get_document_areas='tc_doc',
             get_document_images='tc_doc',compare_document='tc_doc',compare_files='tc_session')
DOCUMENT_ACTIONS=frozenset(('get_document_areas','get_document_images','compare_document','read_document','find_text'))
EXTENDED_PARAMS=frozenset(('source_filename','source_location','artifact_id','area_name','resolve_presentation','max_response_bytes',
                           'section','limit','offset'))
SOURCE=dict(key=None,handle=None,ref=None,filename=None,export_id=None,source_filename=None,source_location=None,artifact_id=None)
DIFF=dict(max_differences=20,max_value_chars=500,max_response_bytes=C.DEFAULT_RESPONSE,diagnostics_dir=None)
SAVE=dict(filename=None,key=None,handle=None,ref=None,snapshot_id=None,root_key=None,root_ref=None,read_profile=None,
          properties=None,visible_only=None,include_commands=None,include_tables=None,max_rows=None,elements=None,
          structure_mode='equals',ignore=None,table_rules=None,overwrite=False,timeout=120,max_response_bytes=C.DEFAULT_RESPONSE)
CHECK=dict(filename=None,key=None,handle=None,ref=None,timeout=0,interval=.25,io_timeout=120,**DIFF)
DOC_COMPARE=dict(SOURCE,baseline_filename=None,compare=None,comparison_mode='equals',area=None,area_name=None,
                 cell_mode='stored',resolve_presentation=False,ignore_cells=None,ignore_areas=None,ignore_images=None,
                 numeric_rules=None,image_mode='bytes',image_positions=True,timeout=120,**DIFF)
FILES=dict(baseline_filename=None,actual_filename=None,actual_location='manager',artifact_id=None,format='auto',
           encoding='utf-8-sig',normalize_newlines=False,delimiter=',',ordered=True,columns=None,timeout=120,**DIFF)
CATALOG=dict(SOURCE,limit=100,offset=0,timeout=120,diagnostics_dir=None,max_response_bytes=C.DEFAULT_RESPONSE)
READ=dict(SOURCE,area=None,area_name=None,start_address=None,max_cells=1000,read_mode='native',resolve_presentation=False,
          timeout=120,max_response_bytes=C.DEFAULT_RESPONSE,section=None,limit=None,offset=None)
DEFAULTS=dict(save_baseline=SAVE,check_baseline=CHECK,compare_document=DOC_COMPARE,compare_files=FILES,
              get_document_areas=dict(CATALOG,name=None),get_document_images=dict(CATALOG,image_name=None),
              read_document=dict(READ,presentation='cells',header_area=None,projection_id=None),
              find_text=dict(READ,text=None,match='contains',case_sensitive=False))


def extended(action,arguments):
    return action in ACTIONS or action in ('read_document','find_text') and (
        arguments.get('presentation') not in (None,'cells') or arguments.get('header_area') is not None or
        arguments.get('projection_id') is not None or
        any(arguments.get(k) is not None and (k!='resolve_presentation' or arguments[k] is not False)
            for k in EXTENDED_PARAMS) or isinstance(arguments.get('export_id'),str) and arguments['export_id'].startswith('er'))


def offline(action,args):
    if action=='compare_files':return args.get('actual_location','manager')!='client'
    if action=='save_baseline':return args.get('snapshot_id') is not None
    if action in DOCUMENT_ACTIONS:
        return (not args.get('key') and not args.get('ref') and not args.get('filename') and
                args.get('source_location','manager')!='client' and not args.get('resolve_presentation'))
    return False


def validate(action,arguments,mode,*,deferred_target=False):
    defaults=DEFAULTS[action]
    supplied={k:v for k,v in arguments.items() if k not in ('action','connection_id','check') and v is not None}
    if set(supplied)-set(defaults):C.fail('invalid_arguments','Use only the parameters of the selected reference action.',unexpected_parameters=sorted(set(supplied)-set(defaults)))
    args=dict(defaults,**supplied);args['_explicit']=set(supplied)
    if arguments.get('connection_id') is not None:
        C.text(arguments['connection_id'],'connection_id')
    for name in ('filename','baseline_filename','actual_filename','source_filename','export_id','artifact_id','snapshot_id','diagnostics_dir',
                 'ref','root_ref','key','handle','root_key','area_name','name','image_name','start_address','encoding'):
        if args.get(name) is not None:C.text(args[name],name,limit=4096)
    if mode=='id' and any(args.get(n) for n in ('key','handle','root_key')) or mode!='id' and any(args.get(n) for n in ('ref','root_ref')):
        C.fail('invalid_arguments','Use the published reference representation for this action.')
    for prop in ('resolve_presentation','overwrite','image_positions','case_sensitive','ordered','normalize_newlines'):
        if prop in args:C.boolean(args[prop],prop)
    C.integer(args['max_response_bytes'],'max_response_bytes',4096,1048576)
    if 'max_differences' in args:C.integer(args['max_differences'],'max_differences',1,1000)
    if 'max_value_chars' in args:C.integer(args['max_value_chars'],'max_value_chars',1,1000000)
    if action=='check_baseline':
        C.number(args['timeout'],'timeout',0,3600);C.number(args['io_timeout'],'io_timeout',.001,3600)
        C.number(args['interval'],'interval',.001,3600)
    else:C.number(args['timeout'],'timeout',.001,3600)
    if action in ('save_baseline','check_baseline'):
        if not args['filename'] or not args['filename'].lower().endswith('.json'):C.fail('invalid_arguments','filename must identify a JSON form baseline.')
        if action=='save_baseline':
            if args.get('snapshot_id') and any(args.get(k) for k in ('key','handle','ref','root_key','root_ref')):
                C.fail('invalid_arguments','Use snapshot_id without live UI addresses.')
            Forms.validate_save(args)
        return args
    if action=='compare_files':
        if not args['baseline_filename'] or (args['actual_filename'] is None)==(args['artifact_id'] is None):
            C.fail('invalid_arguments','Supply baseline_filename and either actual_filename or artifact_id.')
        C.enum(args['actual_location'],'actual_location',('manager','client'));C.enum(args['format'],'format',FileComparison.FORMATS)
        if args['artifact_id'] and 'actual_location' in supplied:C.fail('invalid_arguments','artifact_id is already a confirmed file source.')
        if type(args['delimiter']) is not str or len(args['delimiter'])!=1 or args['delimiter'] in '\r\n"\0':C.fail('invalid_arguments','delimiter must be one CSV separator character.')
        if args['columns'] is not None:C.unique_strings(args['columns'],'columns')
        if args['actual_filename'] is not None:
            FileComparison.format_for(args,SimpleNamespace(name=args['baseline_filename']),
                                      SimpleNamespace(name=args['actual_filename']))
        elif args['format']!='auto':
            FileComparison.validate_options(args,args['format'])
        return args
    section=args.get('section')
    if action in ('read_document','find_text'):
        if section is None:
            if args['limit'] is not None or args['offset'] is not None:
                C.fail('invalid_arguments','limit and offset require an MXL section.')
        else:
            C.enum(section,'section',Details.SECTIONS if action=='read_document' else Details.TEXT_SECTIONS)
            if args['read_mode']!='export' or args.get('presentation','cells')!='cells' or args['resolve_presentation']:
                C.fail('invalid_arguments','An MXL section requires read_mode=export without table presentation or live value resolution.')
            if any(args.get(k) is not None for k in ('start_address','header_area','projection_id')) or args['max_cells']!=READ['max_cells']:
                C.fail('invalid_arguments','Page an MXL section with limit and offset.')
            if section in Details.GLOBAL_SECTIONS and (args['area'] is not None or args['area_name'] is not None):
                C.fail('invalid_arguments','This MXL section describes the whole document. Omit area and area_name.')
            args['limit']=CATALOG['limit'] if args['limit'] is None else args['limit']
            args['offset']=CATALOG['offset'] if args['offset'] is None else args['offset']
    if action=='read_document':
        C.enum(args['presentation'],'presentation',('cells','table'))
        if args['presentation']!='table' and (args['header_area'] is not None or args['projection_id'] is not None):
            C.fail('invalid_arguments','header_area and projection_id require presentation=table.')
        if args['presentation']=='table':
            C.integer(args['max_cells'],'max_cells',1,10000)
            if 'read_mode' not in supplied and any(args.get(k) for k in ('export_id','source_filename','artifact_id','filename')):
                args['read_mode']='export'
            C.enum(args['read_mode'],'read_mode',('native','export'))
            area=Documents.rectangle(args['area']) if args['area'] is not None else None
            header=Documents.rectangle(args['header_area']) if args['header_area'] is not None else None
            if header is not None:
                if args['area'] is None and args['area_name'] is None:C.fail('invalid_arguments','header_area requires an explicitly selected area.')
                if area is not None and ((area[0],area[1],area[3])!=(header[0],header[1],header[3]) or header[2]>area[2]):
                    C.fail('invalid_arguments','header_area must start at the top and cover the full selected width.')
            if args['start_address'] is not None:
                pos=M.coordinates(args['start_address'])
                if not pos:
                    C.fail('invalid_arguments','start_address must be a physical RnCn cell address at the start of a row.')
                if area is not None and (pos[1]!=area[1] or not area[0]<=pos[0]<=area[2]):
                    C.fail('invalid_arguments','start_address must be the beginning of a row in the selected area.')
                if args['read_mode']=='native' and header is not None and pos[0]<=header[2]:
                    C.fail('invalid_arguments','The native continuation must begin on a body row after the header.')
            if area is not None:
                width=area[3]-area[1]+1
                required=width
                if args['read_mode']=='native' and header is not None:
                    required=width*(header[2]-header[0]+1)+(width if area[2]>header[2] else 0)
                if args['max_cells']<required:
                    C.fail('table_page_too_large','max_cells cannot hold the required complete rows.',required_cells=required)
            if args['projection_id'] is not None:
                C.text(args['projection_id'],'projection_id',limit=128)
                if args['start_address'] is None or args['read_mode']=='export' and (not args['export_id'] or args['resolve_presentation']):
                    C.fail('invalid_arguments','Continue the same table projection with start_address and the original source (export_id for exports).')
            if args['read_mode']=='native':
                if (not deferred_target and (not (args['key'] or args['ref']) or mode!='id' and not args['handle']) or
                    any(args[k] is not None for k in ('filename','export_id','source_filename','source_location','artifact_id','area_name')) or args['resolve_presentation']):
                    C.fail('invalid_arguments','Native table reading requires a live document address; file sources and named areas require export mode.')
                if args['area'] is not None:Documents.rectangle(args['area'])
                return args
    live=bool(args['key'] or args['ref'] or args['filename'] or args['handle'])
    options=sum((live,args['export_id'] is not None,args['source_filename'] is not None,args['artifact_id'] is not None))
    if options!=1 or live and (not (args['key'] or args['ref']) or not args['filename'] or mode!='id' and not args['handle']):
        C.fail('invalid_arguments','Choose one source: document address + new .mxl filename, export_id, source_filename, or artifact_id.')
    if args['source_location'] is not None and args['source_filename'] is None:C.fail('invalid_arguments','source_location only applies to source_filename.')
    args['source_location']=C.enum(args['source_location'] or 'manager','source_location',('manager','client'))
    for k in ('filename','source_filename'):
        if args.get(k) and not args[k].lower().endswith('.mxl'):C.fail('invalid_arguments','Use an MXL document file.')
    if 'area' in args and args['area'] is not None:
        Documents.rectangle(args['area'])
        if args.get('area_name'):C.fail('invalid_arguments','Use area or area_name, not both.')
    if action in ('get_document_areas','get_document_images') or section is not None:
        C.integer(args['limit'],'limit',1,1000);C.integer(args['offset'],'offset',0,2**31-1)
        if args['offset'] and args['export_id'] is None:C.fail('invalid_arguments','Continue a saved catalog using its export_id.')
        if action=='find_text':C.text(args['text'],'text',limit=1000000);C.enum(args['match'],'match',('contains','exact'))
    elif action=='compare_document':
        if not args['baseline_filename'] or not args['baseline_filename'].lower().endswith('.mxl'):C.fail('invalid_arguments','baseline_filename must be an existing MXL file on the manager.')
        C.enum(args['comparison_mode'],'comparison_mode',('equals','contains'))
        C.enum(args['cell_mode'],'cell_mode',('stored','presentation'));C.enum(args['image_mode'],'image_mode',('bytes','pixels','stored'))
        if args['compare'] is None:
            args['compare']=[s for s in Documents.DEFAULT_SECTIONS if s!='dimensions' or args['comparison_mode']=='equals']
        if set(C.unique_strings(args['compare'],'compare'))-set(Documents.SECTIONS):C.fail('invalid_arguments','Unknown document comparison section.')
        if args['resolve_presentation'] and (args['cell_mode']!='presentation' or 'cells' not in args['compare']):
            C.fail('invalid_arguments','resolve_presentation requires cell_mode=presentation and cells comparison.')
        if args['ignore_cells'] is not None:
            for rect in C.unique_strings(args['ignore_cells'],'ignore_cells',nonempty=False):Documents.rectangle(rect)
        if args['ignore_areas'] is not None:C.unique_strings(args['ignore_areas'],'ignore_areas',nonempty=False)
        for field in ('ignore_images','numeric_rules'):
            value=args[field]
            if value is not None and (not isinstance(value,list) or len(value)>1000):C.fail('invalid_arguments',field+' must be a list.')
        for rule in args['ignore_images'] or ():
            C.keys(rule,('name','cell','kind'),name='ignored image')
            if len(rule)!=1:C.fail('invalid_arguments','Choose one image selector.')
            if 'kind' in rule:C.enum(rule['kind'],'kind',('background',))
            elif 'cell' in rule:
                if M.coordinates(rule['cell']) is None:C.fail('invalid_arguments','Invalid image cell address.')
            else:C.text(rule['name'],'name')
        for rule in args['numeric_rules'] or ():
            C.keys(rule,('area','area_name','tolerance','decimal_separator'),('tolerance',),name='numeric rule')
            if ('area' in rule)==('area_name' in rule):C.fail('invalid_arguments','Choose one numeric area selector.')
            if 'area' in rule:Documents.rectangle(rule['area'])
            else:C.text(rule['area_name'],'area_name')
            if type(rule['tolerance']) is not str or C.decimal(rule['tolerance'])<0:C.fail('invalid_arguments','Tolerance must be a nonnegative decimal string.')
            C.enum(rule.get('decimal_separator','auto'),'decimal_separator',('auto','.',','))
    else:
        if args['read_mode']!='export':C.fail('invalid_arguments','Existing MXL sources and named areas require read_mode=export.')
        C.integer(args['max_cells'],'max_cells',1,10000)
        if action=='find_text':C.text(args['text'],'text',limit=1000000);C.enum(args['match'],'match',('contains','exact'))
    return args


def public_error(action,args,mode):
    if not extended(action,args):return None
    try:validate(action,args,mode)
    except C.Failure as exc:
        cap=args.get('max_response_bytes')
        return C.bounded_result(exc.result(),cap if type(cap) is int and 4096<=cap<=1048576 else C.DEFAULT_RESPONSE)
    return None


def _exception(exc):
    if isinstance(exc,C.Failure):return exc.result()
    if isinstance(exc,(A.ArtifactError,Export.F.Unavailable,_connections.ConnectionError)):return exc.result()
    if isinstance(exc,N.Failure):return dict(ok=False,code=exc.code,error=str(exc),**exc.details)
    if isinstance(exc,M.Invalid):return dict(ok=False,code='invalid_mxl',error=str(exc))
    if isinstance(exc,M.Cancelled):return dict(ok=False,code='operation_cancelled',error=str(exc))
    if isinstance(exc,M.Unsupported):return dict(ok=False,code='mxl_structure_unavailable',error=str(exc))
    if isinstance(exc,TimeoutError):return dict(ok=False,code='reference_io_timeout',error=str(exc))
    if isinstance(exc,tc1c.OperationError):return exc.result()
    if isinstance(exc,(_checks.Failure,B.Failure,_refs.RefError)):
        return dict(ok=False,code=exc.code,error=str(exc),**getattr(exc,'details',{}))
    if isinstance(exc,OSError):return dict(ok=False,code='file_unavailable',error=str(exc))
    return dict(ok=False,code='reference_operation_failed',error=str(exc))


def _resolve(S,c,args,*,strict_lineage=False):
    for public,internal in (('ref','key'),('root_ref','root_key')):
        if args.get(public):
            registry=_refs.for_client(c)
            key,handle=registry.resolve(args[public])
            if not handle:C.fail('ref_unavailable','Find the target again; its handle is unavailable.')
            args[internal]=key
            if public=='ref':args['handle']=handle
            if strict_lineage:
                S._element_observation.witness_original(S,key,handle,registry._lineage.get(key,()))
            else:S._form_observation.witness_address(key,handle)
    if args.get('key'):
        tc1c.validate_address(args['key'],args.get('handle'))
        if args.get('handle'):S._form_observation.witness_address(args['key'],args['handle'])
    if args.get('root_key'):tc1c.validate_address(args['root_key'],None)


def _actual_file(S,c,args,deadline,budget,closed,*,document=False):
    name=args.get('source_filename' if document else 'actual_filename')
    location=args.get('source_location' if document else 'actual_location','manager')
    if args.get('artifact_id'):return Files.artifact_copy(S,args['artifact_id'],deadline,args.get('_artifact_owner'))
    if location=='client':return Files.client_copy(S,c,name,deadline,budget,closed)
    return Files.manager_copy(S,name,deadline)


@contextmanager
def document_source(S,c,args,deadline,budget,closed,receipt):
    store=S._document_export_storage();entry=None;source=None
    eid=args['export_id'];owner,generation,_=N.identity(S) if c is not None else (None,None,None)
    try:
        if eid:
            if args.get('_export_owner') is None:owner=generation=None
            entry=store.acquire(eid,owner,generation);source=entry['source']
        elif args['source_filename'] or args['artifact_id']:
            source=_actual_file(S,c,args,deadline,budget,closed,document=True)
        else:
            if args.get('presentation')=='table':
                prior=ReportTable.readiness(S,c,args['key'],args['handle'],verify_target=True)
            with Files.live_destination(S,c,args['filename'],deadline,budget,closed) as (guard,kind),Files.capture_budget(S) as capture_limit:
                with Export.capture_save(S,c,args['key'],args['handle'],args['filename'],'mxl',None,True,'required',
                    max(.001,deadline-time.monotonic()),closed=closed,destination_guard=guard,backend_kind=kind,capture_limit=capture_limit) as (saved,capture):
                    receipt.update({k:v for k,v in saved.items() if k not in ('target','ok')})
                    if not saved.get('ok') or capture is None or not capture.verified_digest:
                        C.fail(saved.get('code','export_verification_unavailable'),saved.get('error','The actual MXL export was not confirmed.'))
                    source=Files.captured_copy(S,capture.path,capture.verified_digest,deadline,name=args['filename'].replace('\\','/').rsplit('/',1)[-1])
            if args.get('presentation')=='table':
                receipt['source_sha256']=source.sha256
                receipt['report_state']=prior
                try:after=ReportTable.readiness(S,c,args['key'],args['handle'],verify_target=True)
                except C.Failure as exc:
                    if exc.code=='report_not_ready':C.fail('restart_required','The report state changed after saving the file.')
                    raise
                if prior is not None and after is not None and prior!=after:
                    C.fail('restart_required','The report state changed while saving the file.')
        if source is None:C.fail('file_unavailable','No confirmed MXL source is available.')
        if not source.name.lower().endswith('.mxl'):C.fail('invalid_file_format','The selected file is not an MXL artifact.')
        yield source,entry,owner,generation
    finally:
        if source is not None:source.release()


def _load_document(source,budget,deadline,closed,pixels=False,*,sections=(),keep_areas=False):
    # Only immutable private copies reach the existing MXL grammar.
    return Documents.read(source.path,budget=budget,deadline=deadline,closed=closed,pixels=pixels,
                          sections=sections,keep_areas=keep_areas)


def _display(S,c,model,source,args,deadline,budget,closed):
    if not args.get('resolve_presentation'):return model
    if c is None:C.fail('presentation_unavailable','Use an explicitly connected 1C client for presentation resolution.')
    projection=model.projection(args.get('area'),args.get('area_name'))
    pending=model.pending(projection)
    if not pending:
        values={};context={'method':'stored_text'}
    else:
        try:values,context=Export.resolve_bytes(S,c,source,pending,max(0,budget-model.size_bytes),deadline,closed,
                                               **({'allow_unavailable':True} if args.get('presentation')=='table' else {}))
        except (M.PresentationUnavailable,Export.F.Unavailable) as exc:C.fail('presentation_unavailable',str(exc))
    resolved=model.with_presentations(values)
    if resolved.size_bytes>budget:
        C.fail('resource_limit','The resolved document exceeds its assigned memory budget.')
    import hashlib
    resolved.resolution_context=hashlib.sha256(C.encoded(context)).hexdigest()
    resolved.resolution_cells=frozenset(values)
    resolved.resolution_required=bool(pending)
    return resolved


def document_action(S,c,action,args,deadline,closed):
    storage=S._document_export_storage();budget=storage.memory_bytes
    receipt={};tx=Delivery.CURRENT.get()
    detail_section=args.get('section')
    with ExitStack() as stack:
        baseline=None;expected=None;source=None
        try:
            sections=frozenset(args.get('compare',()))
            if detail_section:sections=frozenset((detail_section,))
            metadata_only=bool(sections) and sections<=Details.GLOBAL_SECTIONS
            area_catalog=action=='get_document_areas' or 'areas' in sections and sections<=Details.GLOBAL_SECTIONS|{'areas'}
            keep_areas=area_catalog or 'areas' in sections or bool(sections & Details.GLOBAL_SECTIONS and
                                                                  (args.get('area') or args.get('area_name')))
            needed=sections or frozenset(({'get_document_areas':'areas','get_document_images':'images'}.get(action,'cells'),))
            pixels=args.get('image_mode')=='pixels' and 'images' in sections
            if action=='compare_document':
                baseline=stack.enter_context(Files.manager_copy(S,args['baseline_filename'],deadline))
                expected=_load_document(baseline,budget//2,deadline,closed,pixels,sections=sections,keep_areas=keep_areas)
                # Validate baseline-associated rules before any SaveAs.
                if not metadata_only and hasattr(expected,'projection'):
                    Documents.baseline_projection(expected,args)
                    if expected.has_cells:expected=_display(S,c,expected,baseline,args,deadline,budget//2,closed)
            source,entry,owner,generation=stack.enter_context(document_source(S,c,args,deadline,budget,closed,receipt))
            if baseline is not None and source.origin is not None and source.origin==baseline.origin:
                C.fail('same_comparison_file','Use independent baseline and actual documents.')
            view=(entry or {}).get('view')
            text_view=(action in ('read_document','find_text') and detail_section is None or
                       action=='compare_document' and 'cells' in sections and args.get('cell_mode')=='presentation')
            same_projection=(view is None or (view.get('area'),view.get('area_name'))==(args.get('area'),args.get('area_name')))
            if text_view and not args.get('resolve_presentation') and not same_projection:
                C.fail('invalid_export_projection','Continue with the area used when creating this immutable presentation view.')
            saved=entry['model'] if entry and entry.get('extended') else None
            use_saved=(saved is not None and needed.issubset(getattr(saved,'loaded_sections',())) and
                       not pixels and not args.get('resolve_presentation'))
            model_budget=budget//2 if baseline else budget
            if use_saved and saved.size_bytes>model_budget:
                if not metadata_only:C.fail('resource_limit','The cached document exceeds the memory available for a two-document comparison.')
                use_saved=False
            model=entry['model'] if use_saved else _load_document(source,budget//2 if baseline else budget,deadline,closed,pixels,
                                                                sections=sections,keep_areas=keep_areas)
            text_available=text_view and model.has_cells
            if text_available and not use_saved and entry and not args.get('resolve_presentation') and isinstance(entry['model'],M.Sheet):
                # Known old display values were resolved from this exact copy.
                values={f'R{r}C{c}':t for _,(_,items) in entry['model'].rows.items() for r,c,t,_ in items}
                model=model.with_presentations(values)
            elif text_available and not use_saved and entry and entry.get('extended') and view is not None and same_projection and not args.get('resolve_presentation'):
                values={Documents.address(cell):record['text'] for cell,record in entry['model'].cells.items() if record['text'] is not None}
                model=model.with_presentations(values)
            if model.size_bytes>model_budget:
                C.fail('resource_limit','The document projection exceeds its assigned memory budget.')
            if action=='compare_document':
                if text_available and args.get('resolve_presentation'):
                    try:model.projection(args.get('area'),args.get('area_name'))
                    except C.Failure:pass  # compare() preserves proved missing-area mismatches.
                    else:model=_display(S,c,model,source,args,deadline,budget//2,closed)
                context_changed=(args.get('resolve_presentation') and
                    getattr(expected,'resolution_required',False) and getattr(model,'resolution_required',False) and
                    expected.resolution_context!=model.resolution_context)
                if context_changed:
                    # The literal file values remain evidence. Helper-derived
                    # display strings from incompatible contexts do not.
                    def discard(doc):
                        import copy
                        out=copy.copy(doc);out.cells=dict(doc.cells)
                        for addr in doc.resolution_cells:
                            cell=M.coordinates(addr)
                            out.cells[cell]=dict(out.cells[cell],text=None)
                        return out
                    expected=discard(expected);model=discard(model)
                result=Documents.compare(expected,model,args)
                if context_changed and result.get('matched') is not True:
                    result.setdefault('unavailable',[]).append(dict(reason='presentation_context_changed'))
                result.update(receipt,baseline_sha256=baseline.sha256,actual_sha256=source.sha256)
                result.update(Files.diagnostics(S,args['diagnostics_dir'],{'expected.mxl':baseline,'actual.mxl':source},result,deadline))
                return result
            new_view=args.get('resolve_presentation') is True
            table_projection=action=='read_document' and args.get('presentation')=='table'
            if detail_section is not None:
                result=Documents.detail_page(model,args,query=action=='find_text')
            elif action in ('read_document','find_text'):
                model=_display(S,c,model,source,args,deadline,budget,closed)
                query=(args['text'],args['match'],args['case_sensitive']) if action=='find_text' else None
                if not table_projection:
                    result=model.page(args['start_address'],args['max_cells'],args['area'],args['area_name'],limit=args['max_response_bytes'],query=query)
            else:
                name=args.get('name') if action=='get_document_areas' else args.get('image_name')
                result=Documents.catalog(model,action,name,args['offset'],args['limit'],args['max_response_bytes'])
                catalog=model.areas if action=='get_document_areas' else model.placements
                if args['diagnostics_dir']:
                    result.update(Files.diagnostics(S,args['diagnostics_dir'],{'catalog.json':C.encoded(catalog)},result,deadline))
            # Offline file-backed views stay reader-owned even when a client
            # explicitly resolved their display strings.
            if (entry is not None and entry['owner'] is None or entry is None and not args['key'] and args['source_location']!='client'):
                owner=generation=None
            if tx is not None:
                tx.kind='export';tx.offline=owner is None
                if c is not None and (owner is not None or args.get('resolve_presentation')):
                    tx.export_transport=_html_response.transport_stamp(c)
                tx.save_receipt=dict(receipt,read_mode='export')
            if use_saved and not new_view:
                eid=args['export_id']
                if tx is not None:tx.watch_baseline(storage,eid)
            else:
                eid=storage.reserve(owner,generation,source.name,model,source=source,extended=True,
                                    view=dict(area=args.get('area'),area_name=args.get('area_name'),
                                              context=getattr(model,'resolution_context',None)) if new_view else None)
            metadata=dict(receipt,export_id=eid,source_retained=True,read_mode='export',source_kind='export' if entry else 'file' if args['source_filename'] else 'artifact' if args['artifact_id'] else 'live',source_sha256=source.sha256)
            if table_projection:
                result=ReportTable.export_page(model,args,metadata)
            else:result.update(metadata)
            return result
        except Exception as exc:
            result=dict(receipt,**_exception(exc))
            if args.get('presentation')=='table' or detail_section is not None:
                if tx is not None:
                    tx.reject_candidate()
                if source is not None:
                    result.setdefault('source_sha256',source.sha256)
                if args.get('filename') and receipt.get('file_verified') and result.get('source_sha256'):
                    result.update(retry_source_filename=args['filename'],retry_source_location='client',
                                  suggested_action=action)
            if action=='compare_document':
                result.setdefault('matched',None);result.setdefault('complete',False)
                copies={name:copy for name,copy in (('expected.mxl',baseline),('actual.mxl',source)) if copy is not None}
                result.update(Files.diagnostics(S,args['diagnostics_dir'],copies,result,deadline))
            return result


def run(S,c,action,args,deadline,closed):
    if action=='read_document' and args.get('presentation')=='table' and args['read_mode']=='native':
        return ReportTable.native_page(S,c,args,deadline,closed)
    if action=='save_baseline':return Forms.save(S,c,args,deadline)
    if action=='check_baseline':
        with ExitStack() as stack:
            copies={}
            try:
                source=stack.enter_context(Files.manager_copy(S,args['filename'],deadline));copies['expected.json']=source
                expected=Forms.load_file(S,source)
                result,actual=Forms.check(S,c,args,expected,deadline)
                result.update(baseline_sha256=source.sha256);copies['actual.json']=C.encoded(actual)
            except Exception as exc:
                result=dict(_exception(exc),matched=None,complete=False)
            result.update(Files.diagnostics(S,args['diagnostics_dir'],copies,result,deadline))
            return result
    if action=='compare_files':
        budget=S._snapshot_storage().memory_bytes
        with ExitStack() as stack:
            copies={}
            try:
                baseline=stack.enter_context(Files.manager_copy(S,args['baseline_filename'],deadline));copies['expected']=baseline
                actual=stack.enter_context(_actual_file(S,c,args,deadline,budget,closed));copies['actual']=actual
                result=FileComparison.compare(baseline,actual,args,budget,deadline)
            except Exception as exc:
                result=dict(_exception(exc),matched=None,complete=False)
            result.update(Files.diagnostics(S,args['diagnostics_dir'],copies,result,deadline))
            return result
    return document_action(S,c,action,args,deadline,closed)


def _route(S,action,args,cid):
    pool=S._connection_pool();connection=None;needs_client=not offline(action,args)
    if cid is not None and args.get('artifact_id'):
        with pool.lock:
            if cid not in pool.entries:C.fail('connection_not_found','Unknown connection_id.')
        args['_artifact_owner']=cid
    if action in DOCUMENT_ACTIONS and args.get('export_id'):
        meta=S._document_export_storage().describe(args['export_id']);args['_export_owner']=meta['owner']
        if meta['owner'] is not None:
            with pool.lock:
                matches=[e for e in pool.entries.values() if e.state.get('_snapshot_owner')==meta['owner'] and not e.starting]
            if len(matches)==1:
                connection=matches[0]
                if cid and cid!=connection.id:C.fail('export_unavailable','The export belongs to another connection.')
            elif not pool.entries and S._state.get('_snapshot_owner')==meta['owner']:pass
            else:C.fail('export_unavailable','The export owner is unavailable.')
            needs_client=True
        elif not args.get('resolve_presentation'):
            if cid is not None:C.fail('invalid_arguments','Offline export_id does not select a connection.')
            return None,False,False
    if action=='save_baseline' and args.get('snapshot_id'):
        return pool.select(cid,(),offline=True),False,True
    if not needs_client:
        if cid is not None:
            if not args.get('artifact_id'):C.fail('invalid_arguments','This operation does not select a connection.')
            with pool.lock:
                if cid not in pool.entries:C.fail('connection_not_found','Unknown connection_id.')
            args['_artifact_owner']=cid
        return None,False,False
    if args.get('resolve_presentation') and not args.get('key') and not args.get('ref') and args.get('source_location')!='client' and args.get('_export_owner') is None:
        if S._execution.get() is None and cid is None:C.fail('connection_required','Select a connection explicitly for MXL presentation resolution.')
    if connection is None:connection=pool.select(cid,[v for k,v in args.items() if k in ('ref','root_ref') and v])
    return connection,True,True


def dispatch(S,action,arguments,*,raw=False):
    """Admission is shared by raw MCP arguments and the Python Client."""
    mode='off' if raw else S._address_mode()
    try:args=validate(action,arguments,mode)
    except C.Failure:
        failure=public_error(action,arguments,mode)
        return failure if raw else S._deliver(failure)
    deadline=C.DEADLINE.get()
    requested=time.monotonic()+args.get('io_timeout',args['timeout'])
    deadline=min(requested,deadline if deadline is not None else float('inf'))
    token=C.DEADLINE.set(deadline);tx=Delivery.CURRENT.get();closed=tx.closed if tx is not None else None
    closed_token=C.CLOSED.set(closed)
    try:
        pool=S._connection_pool()
        bound_direct=raw and S._state.get('client') is not None and not args.get('export_id')
        if bound_direct:
            connection=None;needs_client=not offline(action,args);bind=needs_client or args.get('snapshot_id') is not None
        else:connection,needs_client,bind=_route(S,action,args,arguments.get('connection_id'))
        with (pool.use(connection,action=action,timeout=max(0,deadline-time.monotonic())) if bind and not bound_direct else nullcontext()),S._form_observation.input_witness():
            C.check(deadline,closed)
            c=S._state.get('client') if needs_client else None
            if needs_client and (c is None or not _connections.client_connected(c)):
                C.fail('not_connected','Connect to a test client first.')
            if c is not None:
                _checks.pending(c);tc1c.check_composition(c)
                if vars(c).get('_ui_action_unsettled'):raise tc1c.UnsettledAction()
                native_action=action if action in ('save_baseline','check_baseline') or action=='read_document' and args.get('presentation')=='table' and args.get('read_mode')=='native' else 'write_content_to_file' if action in DOCUMENT_ACTIONS and (args.get('key') or args.get('ref')) else None
                if native_action and S._blocked_by_version(native_action,c):
                    C.fail('unsupported_platform_version','The live operation is unavailable on this platform version.')
                _resolve(S,c,args,strict_lineage=action=='read_document' and args.get('presentation')=='table')
            if tx is not None and bind:tx.bind(S)
            # Preserve established native guards and the outer scenario deadline.
            journal=S._state.get('_call_journal') if bind else None
            call=None
            if journal is not None and journal.active:
                try:call=journal.begin(ACTIONS.get(action,'tc_doc'),action,arguments,S._logging_targets(arguments))
                except Exception:journal.pause('log_write_failed')
            stamp=_html_response.transport_stamp(c) if c is not None else None
            log_token=_call_logging.CURRENT.set(call)
            capture_id=S._state.get('rec_capture_id') if c is not None else None
            try:
                with (S._html_dom.operation_budget(c,deadline) if c is not None else nullcontext()),_refs.observation(c) if c is not None else nullcontext():
                    suspension=None
                    try:
                        if c is not None and action in ('compare_document','compare_files') and S._state.get('rec_active'):
                            suspension=_checks.Session(S,c,action,args)
                            suspension.mutation()
                        result=run(S,c,action,args,deadline,closed)
                    finally:
                        if suspension is not None:
                            try:suspension.finish()
                            except Exception as exc:
                                suspension.effects.update(recording_error=str(exc))
                    if suspension is not None and suspension.effects:
                        result.update(suspension.effects)
                if c is not None and not _html_response.transport_live(c,stamp):
                    # Keep any observed SaveAs receipt but do not claim a
                    # match on a transport that changed during observation.
                    result.update(ok=False,code='connection_changed',error='The connected client changed during the reference operation.')
                    if 'matched' in result:result.update(matched=None,complete=False)
                    if action=='read_document' and args.get('presentation')=='table' or args.get('section') is not None:
                        result.update(complete=False,page_coverage_complete=False,coverage_complete=False)
                        if tx is not None:tx.reject_candidate()
                        result.pop('export_id',None);result.pop('projection_id',None)
            except Exception as exc:
                result=_exception(exc)
            finally:_call_logging.CURRENT.reset(log_token)
            if c is not None and action in ('check_baseline','compare_document','compare_files') and (
                    S._state.get('client') is c and capture_id==S._state.get('rec_capture_id')):
                import _scenario_checks
                def record_check():
                    _scenario_checks.record(S,c,action,args,result)
                    return result
                result=S._scenario_draft_capture.run(S,c,action,record_check)
            if connection is not None and needs_client:result.setdefault('connection_id',connection.id)
            if call is not None:
                try:
                    call['result']=C.bounded_result(result,args['max_response_bytes'])
                    call['capture_skipped']='reference_observation'
                    journal.finish(call,None)
                except Exception:journal.pause('log_write_failed')
    except Exception as exc:
        result=_exception(exc)
        if action in ('check_baseline','compare_document','compare_files'):result.setdefault('matched',None);result.setdefault('complete',False)
    finally:C.CLOSED.reset(closed_token);C.DEADLINE.reset(token)
    if action in ('check_baseline','compare_document','compare_files') and not result.get('ok'):
        result.setdefault('matched',None);result.setdefault('complete',False)
    result=C.bounded_result(result,args['max_response_bytes'])
    if args.get('section') is not None and result.get('code')=='response_budget_exceeded':
        if tx is not None:tx.reject_candidate()
        if args.get('filename') and result.get('file_verified') and result.get('source_sha256'):
            result.update(retry_source_filename=args['filename'],retry_source_location='client',suggested_action=action)
            result=C.bounded_result(result,args['max_response_bytes'])
    if raw:
        if tx is not None and tx.has_work:tx.note(result)
        return result
    return S._deliver_form_result(result,action,tx)


def execute(S,action,arguments,*,raw=False):
    # Direct registered handlers are used by the Python/native runtime and
    # tests. Public dispatch validates before starting any side effects.
    if action in ('get_document_areas','get_document_images','read_document','find_text') and Delivery.CURRENT.get() is None:
        with Delivery.delivery(Delivery.reader()) as tx:
            result=dispatch(S,action,arguments,raw=raw)
            failure=tx.finish(result==tx.expected)
            return (failure if raw else S._deliver(failure)) if failure is not None else result
    return dispatch(S,action,arguments,raw=raw)


def direct(S,action,arguments):
    return execute(S,action,arguments,raw=True)
