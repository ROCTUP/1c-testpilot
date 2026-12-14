"""Common, connection-free UILOG normalization and static admission.

The executor consumes these nodes (including their decoded arguments); a legacy
disposition is kept at the original location for compatibility. No UI calls here.
"""
from contextvars import ContextVar
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
import inspect
import json
import base64
import binascii
import struct
import os
from pathlib import Path
import re
import stat
import xml.etree.ElementTree as ET

from pydantic import TypeAdapter
import _artifacts as A
import _reference_files
import _selection_recording
import _field_batches as B
import _scenario_recording as R
import _scenario_draft as D
from tool_versions import TOOL_MIN_VERSION, GUID_MIN_VERSION
import guids as G


PREPARED = ContextVar('scenario_prepared_plan', default=None)
STRICT = ContextVar('scenario_strict_replay', default=False)
BINDINGS = ContextVar('scenario_window_bindings', default=None)
MAX_DEPTH=64

FIELD = {
    'activate':'activate','click':'click','clear':'clear','inputText':'input_text','inputHTML':'input_html',
    'setCheck':'set_check','setChecked':'set_check','increaseValue':'increase_value','decreaseValue':'decrease_value',
    'openDropList':'open_drop_list','closeDropList':'close_drop_list','startChoosing':'start_choosing',
    'startChoosingFromChoiceList':'start_choosing_from_choice_list','executeChoiceFromMenu':'execute_choice_from_menu',
    'chooseRow':'choose_row','gotoValue':'goto_value','executeChoiceFromChoiceList':'choose_from_drop_list',
    'gotoDate':'goto_date','setCurrentArea':'set_current_area','beginEditingCurrentArea':'begin_edit_current_area',
    'finishEditingCurrentArea':'end_edit_current_area','selectOption':'select_option',
    'clickHTMLHyperlink':'click_html_hyperlink','clickFormattedDocHyperlink':'click_formatted_doc_hyperlink',
    'clickFormattedStringHyperlink':'click_formatted_string_hyperlink','clickViewStatusItem':'click_view_status_item',
    'deleteViewStatusItem':'delete_view_status_item','gotoNextMonth':'calendar_next_month',
    'gotoPreviousMonth':'calendar_previous_month','gotoNextYear':'calendar_next_year',
    'gotoPreviousYear':'calendar_previous_year','gotoNextItem':'goto_next_item','gotoPreviousItem':'goto_previous_item',
    'writeContentToFile':'write_content_to_file','openField':'open_field','cancelEdit':'cancel_edit','create':'create',
    'expand':'expand','collapse':'collapse',
}
FORM={'activate':'activate','executeChoiceFromList':'execute_choice_from_list','executeChoiceFromMenu':'execute_choice_from_menu',
      'gotoNextItem':'goto_next_element','gotoPreviousItem':'goto_previous_element'}
TABLE={'addRow':'table_add_row','choose':'choose_row','gotoNextRow':'goto_next_row','gotoPreviousRow':'goto_previous_row',
       'gotoFirstRow':'goto_first_row','gotoLastRow':'goto_last_row','gotoRow':'goto_row','setOrder':'set_order',
       'gotoNextItem':'goto_next_item','gotoPreviousItem':'goto_previous_item','goOneLevelDown':'go_one_level_down',
       'goOneLevelUp':'go_one_level_up','endEditRow':'end_edit_row','setRowCheckboxes':'set_row_values',
       'deleteRow':'delete_row','deleteRows':'delete_rows','copyRow':'copy_row','changeRow':'change_row',
       'selectAllRows':'select_all_rows','deselectAllRows':'deselect_all_rows','selectRow':'select_row',
       'deselectRow':'deselect_row','switchRowDeleteMark':'switch_row_delete_mark','expand':'expand','collapse':'collapse',
       'click':'click','startChoosing':'start_choosing'}
TABLE_STRICT=(set(TABLE)-{'click','startChoosing'})|{'activate','executeChoiceFromMenu','chooseRow'}
# The historical table fallback also accepts the element methods (including
# activation and view-status items). The table-specific codec takes precedence.
TABLE = {**FIELD, **TABLE}
WINDOW={'close':'close_window','gotoNextWindow':'goto_next_window','gotoPreviousWindow':'goto_previous_window',
        'gotoStartPage':'goto_start_page','activateWindow':'activate_window','closeUserMessagesPanel':'close_user_messages_panel',
        'chooseUserMessage':'choose_user_message','setFileDialogResult':'set_file_dialog_result',
        'clearFileDialogResult':'clear_file_dialog_result','executeCommand':'execute_command','setChecked':'set_check',
        'testpilotSelection':'testpilotSelection','testpilotCheck':'testpilotCheck'}
GROUPS=frozenset(('FormGroup','FormPage','FormPages','FormCommandBar','FormCommandPanel','CommandBar','Group'))
RECEIVERS={'FormField':'field','FormButton':'field','FormDecoration':'field','FormItemAddition':'field','FormTable':'table'}
CHOICE_FIRST=frozenset(('executeChoiceFromList','executeChoiceFromMenu','clickHTMLHyperlink','clickFormattedDocHyperlink',
                        'clickFormattedStringHyperlink','clickViewStatusItem','deleteViewStatusItem'))
CHOICE_VALUE=frozenset(('selectOption','executeChoiceFromChoiceList'))
ROW_NAV=frozenset(('gotoFirstRow','gotoLastRow','gotoNextRow','gotoPreviousRow','gotoRow'))
TREE=frozenset(('expand','collapse','goOneLevelDown','goOneLevelUp'))
TABLE_CONFIRM=frozenset(('deleteRow','deleteRows','copyRow','switchRowDeleteMark'))
LEGACY_SELECTION=frozenset(('select_value','select_values','get_value_types','set_fields','set_row_values','add_rows'))


class ScenarioError(ValueError):
    def __init__(self,code,message,**details):
        super().__init__(message);self.code=code;self.details=details
    def result(self):return dict(ok=False,code=self.code,error=str(self),**self.details)


def bad(code,message,**details):raise ScenarioError(code,message,**details)


def localname(tag):return tag.rsplit('}',1)[-1]


def version_tuple(value):
    if not isinstance(value,str) or not re.fullmatch(r'[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}(?:\.[0-9]{1,8})?',value):
        bad('invalid_arguments','Use a platform version such as 8.3.27.1936.')
    return tuple(map(int,value.split('.')[:3]))


BASE_VERSION=max((GUID_MIN_VERSION[g] for g in (G.GET_ACTIVE_WINDOW,G.GET_CHILD_OBJECTS) if g in GUID_MIN_VERSION),
                 key=version_tuple,default='8.3.1')


def choice(attrs):
    v=attrs.get('index')
    if v in (None,''):return attrs.get('presentation','')
    try:return int(v)
    except ValueError:return v


def confirm(attrs,default='true'):
    v=str(attrs.get('confirm',default)).strip().lower()
    return None if v=='none' else v!='false'


def navigation(value):
    return (isinstance(value,str) and value==value.strip() and bool(re.fullmatch(
        r'(?:e1cib/\S.*|(?:e1c|https?)://\S.*)',value,re.I)) and not any(ord(x)<32 for x in value))


@contextmanager
def _open_file(S,path):
    try:
        p=Path(path).expanduser().absolute()
        if A.reserved(p,S,journals=True):bad('invalid_file_path','Private recording/log storage is not a scenario input.')
        resolved=p.resolve(strict=True);before=resolved.stat()
        if not stat.S_ISREG(before.st_mode) or A.reserved(resolved,S,journals=True):
            bad('invalid_file_path','Use a regular scenario file on the manager.')
        if getattr(before,'st_nlink',1)>1:bad('invalid_file_path','A linked scenario file has no unique input identity.')
        flags=os.O_RDONLY|getattr(os,'O_BINARY',0)|getattr(os,'O_NONBLOCK',0)|getattr(os,'O_NOFOLLOW',0)
        with os.fdopen(os.open(resolved,flags),'rb') as f:
            opened=os.fstat(f.fileno())
            if not stat.S_ISREG(opened.st_mode) or not A.matches_open(opened,A.stamp(before)):bad('file_changed','The scenario file changed before reading.')
            yield f,resolved,A.stamp(before)
            if not A.matches_open(os.fstat(f.fileno()),A.stamp(before)):bad('file_changed','The scenario file changed while reading.')
            if p.resolve(strict=True)!=resolved or A.stamp(resolved.stat())!=A.stamp(before):bad('file_changed','The scenario input changed.')
    except ScenarioError:raise
    except D.DraftError as exc:bad(exc.code,str(exc),**exc.details)
    except (OSError,ValueError,UnicodeError) as exc:bad('scenario_read_failed','The scenario file could not be read: '+str(exc),path=str(path))


def _file_plan(S, path, first, last, full):
    plan = None
    try:
        with _open_file(S, path) as (stream, resolved, stamp):
            if D.has_header(stream):
                D.checked_path(S, path)
                plan, _ = D.compile_draft(S, stream, resolved, stamp, first, last, full=full)
            else:
                if first is not None or last is not None:
                    bad('invalid_step_range', 'A step range requires a scenario draft file.')
                registry = _reference_files.registry(S)
                size = stamp[2]
                charge = size * 6 + 4096
                if not R.reserve(registry, charge):
                    bad('resource_limit','The scenario exceeds the configured working budget.')
                try:
                    raw = stream.read(size + 1)
                    if len(raw) != size:
                        bad('file_changed', 'The scenario file changed while reading.')
                    plan = parse(S, raw.decode('utf-8-sig'), input_path=resolved)
                finally:
                    R.release(registry, charge)
        return plan
    except BaseException:
        if plan is not None:
            plan.release()
        raise


@dataclass
class Node:
    tag: str
    attrib: dict
    children: tuple=()
    location: str=''
    receiver: str=''
    ancestors: tuple=()
    action: str|None=None
    params: dict=field(default_factory=dict)
    semantic: dict|None=None
    issues: list=field(default_factory=list)
    required: str|None=None
    conditional: list=field(default_factory=list)
    legacy_error: str|None=None
    ignored: bool=False
    index: int|None=None
    def get(self,key,default=None):return self.attrib.get(key,default)
    def __iter__(self):return iter(self.children)
    def __len__(self):return len(self.children)
    def iter(self):
        stack=[self]
        while stack:
            item=stack.pop();yield item;stack.extend(reversed(item.children))


@dataclass
class Plan:
    root: Node
    steps: list
    issues: list
    source_complete: bool|None=None
    capture_id: str|None=None
    input_path: Path|None=None
    registry: object=None
    charge: int=0
    draft: D.Replay | None = None
    def release(self):
        if self.charge:R.release(self.registry,self.charge);self.charge=0
    def report(self,version=None,*,full=False):
        ver=version_tuple(version) if version is not None else None
        issues=list(self.issues);requirements=[];conditional=[]
        if self.steps:
            requirements.append(BASE_VERSION)
            if ver is not None and ver<version_tuple(BASE_VERSION):
                issues.append(dict(code='unsupported_platform_version',tag='uilog',location=self.root.location,
                                   available_since=BASE_VERSION,connected_version=version,
                                   error='Scenario target discovery requires this platform version.'))
        for node in self.steps:
            if node.required:
                requirements.append(node.required)
                if ver is not None and ver<version_tuple(node.required):
                    issues.append(dict(code='unsupported_platform_version',tag=node.tag,location=node.location,
                                       index=node.index,available_since=node.required,connected_version=version))
            conditional.extend(dict(location=node.location,**d) for d in node.conditional)
        if self.source_complete is False:issues.append(dict(code='recording_incomplete',error='The source recording has known losses or an unconfirmed finish.'))
        unsupported=sum(x['code'] in ('unsupported_scenario_step','unsupported_platform_version','unknown_container') for x in issues)
        out=dict(ok=not issues,validation='static',executed=0,played=0,step_count=len(self.steps),source_complete=self.source_complete,
                 unsupported_count=unsupported,invalid_count=len(issues)-unsupported,issues=issues,
                 required_version=max(requirements,key=version_tuple) if requirements else None,
                 platform_compatible=False if any(x['code']=='unsupported_platform_version' for x in issues) else
                 (True if ver is not None and not conditional and not self.issues else None))
        if conditional:out['conditional_requirements']=conditional
        if issues:out.update(code='invalid_scenario',error='The scenario did not pass static validation.')
        if self.draft is not None:
            out['draft'] = self.draft.summary
        elif full:
            out['steps']=[dict(index=n.index,tag=n.tag,action=n.action,location=n.location,required_version=n.required) for n in self.steps]
        return out


def issue(node,code,message):
    node.issues.append(dict(code=code,error=message,tag=node.tag,location=node.location))


def _bool(node,key,default='false'):
    raw=node.get(key,default)
    if raw not in ('true','false'):issue(node,'invalid_arguments',key+' must be true or false.')
    return raw=='true'


def _int(node,key,default='0',minimum=None):
    try:v=int(node.get(key,default))
    except (TypeError,ValueError):
        issue(node,'invalid_arguments',key+' must be an integer.');node.legacy_error='Invalid '+key;return 0
    if minimum is not None and v<minimum:issue(node,'invalid_arguments',key+' is outside the supported range.')
    return v


def _fields(node):
    vals=[(n.get('title'),n.get('cellText')) for n in node if n.tag=='Field' and n.get('title')]
    if any(v is None for _,v in vals) or len({k for k,_ in vals})!=len(vals):issue(node,'invalid_arguments','Row criteria must have distinct columns and values.')
    for n in node:
        if n.tag=='Field' and not n.get('title'):issue(node,'invalid_arguments','A row criterion has no column title.')
        elif n.tag!='Field':issue(node,'unknown_container','Unexpected child of the row criterion.')
    return vals


def _validate_public(S,node):
    action=node.action
    if action not in S._ACTION_GROUP:return
    fn=S._ACTIONS[S._ACTION_GROUP[action]][action];sig=inspect.signature(fn);params=dict(node.params)
    # Codec-private witnesses are not public parameters.
    params={k:v for k,v in params.items() if k in sig.parameters}
    if 'key' in sig.parameters and 'key' not in params:params['key']='recorded-target'
    if 'handle' in sig.parameters and 'handle' not in params:params['handle']='recorded-handle'
    try:
        sig.bind(**params)
        for k,v in params.items():
            a=sig.parameters[k].annotation
            if v is not None and a is not inspect.Parameter.empty:TypeAdapter(a).validate_python(v,strict=True)
        error=S._row_arguments_error(action,params)
        if error:issue(node,error.get('code','invalid_arguments'),error['error'])
    except (TypeError,ValueError):issue(node,'invalid_arguments','Recorded arguments are invalid for '+action+'.')


def _validate_wire(S,node):
    """Validate the deterministic encoding before any earlier live step."""
    t=node.tag;p=node.params
    try:
        if t in CHOICE_FIRST|CHOICE_VALUE:
            value=p.get('index',p.get('value'))
            if isinstance(value,int) and value<0:raise ValueError('Choice indexes start at zero.')
            S.tc1c.mk_choice(value)
        elif t=='gotoValue':
            if not 0<=p['percent']<=100:raise ValueError('percent must be 0..100.')
            S.tc1c.mk_goto_value(p['percent'])
        elif t=='inputText':S.tc1c.mk_input_text(p['text'])
        elif t=='inputHTML':
            attachments={}
            for name,value in p['attachments'].items():
                if not name.isidentifier():raise ValueError('Invalid attachment identifier.')
                attachments[name]=base64.b64decode(''.join(value.split()),validate=True)
            S.tc1c.mk_html(p['html'],attachments or None)
        elif t=='gotoDate' and not node.legacy_error:S.tc1c.mk_date(p['year'],p['month'],p['day'])
        elif t in ('executeCommand','chooseUserMessage','setCurrentArea'):
            S.tc1c.mk_command(p.get('command',p.get('text',p.get('address'))))
        elif t=='setOrder':S.tc1c.mk_order(p['column'])
        elif t=='gotoRow':S.tc1c.mk_gotorow(fields=p['pairs'],toggle_selection=p['toggle_selection'],direction=p['direction'])
        elif t in TREE and node.receiver=='table' and p.get('pairs'):
            S.tc1c.mk_row_map(p['pairs'])
    except (ValueError,OverflowError,TypeError,KeyError,UnicodeError,struct.error,binascii.Error) as exc:
        issue(node,'invalid_arguments','The recorded values cannot be encoded: '+str(exc))


def _semantic(S,node):
    def members(pairs):
        if len({k for k,_ in pairs})!=len(pairs):
            issue(node,'invalid_arguments','The recorded JSON payload contains duplicate property names.')
        return dict(pairs)
    def constant(value):
        issue(node,'invalid_arguments','The recorded JSON payload contains a non-finite number.')
        return float(value)
    try:p=json.loads(node.attrib['payload'],object_pairs_hook=members,parse_constant=constant)
    except (KeyError,TypeError,ValueError,RecursionError,OverflowError):node.legacy_error='Invalid recorded JSON payload';issue(node,'invalid_scenario',node.legacy_error);return
    if not isinstance(p,dict):node.legacy_error='Invalid recorded payload';issue(node,'invalid_scenario',node.legacy_error);return
    node.semantic=p;a=p.get('action')
    try:
        if node.tag=='testpilotCheck':
            import _scenario_checks
            _scenario_checks.validate_payload(S,p)
            node.action=a;node.required=TOOL_MIN_VERSION.get('tc_'+a)
            if a=='check_cells' and any(':' in str(x.get('address','')) for x in p.get('arguments',{}).get('cells',[])):node.required='8.3.25'
            if a=='check_user_messages' and p.get('arguments',{}).get('open_if_closed') is True:
                node.conditional.append(dict(feature='open closed messages panel',since='8.3.6',local_desktop=True))
            return
        if a in _selection_recording.MINOR_ACTIONS:_selection_recording._validate_minor(S,p)
        elif a in S._list_settings.NEW_ACTIONS|S._list_settings.SETTINGS_ACTIONS:_selection_recording._validate_list_step(S,a,p)
        elif a in LEGACY_SELECTION:
            if not isinstance(p.get('form_name'),str) or not p['form_name'] or not isinstance(p.get('options'),dict):raise ValueError('Invalid historical payload.')
            if p['path'] is None and a!='set_fields' or p['path'] is not None and (not isinstance(p['path'],str) or p['path'] and not p['path'].startswith('.')):raise ValueError('Invalid historical locator.')
            if p['outcome'] not in ('ok','selected','creation_form_opened','choice_type_required'):raise ValueError('Invalid recorded outcome.')
            _selection_recording.validate_historical(S,p)
        else:raise ValueError('Unknown recorded workflow.')
        node.action=a;node.required=TOOL_MIN_VERSION.get('tc_'+a)
        if a=='set_check':node.required='8.3.6' if '.Table[' in p.get('path','') else '8.3.12'
        if a=='clear_list_search' and p['options'].get('search_field') is not None:
            node.required='8.3.16'
    except (ValueError,TypeError,KeyError,B.Failure,S._checks.Failure,S._reference_state.C.Failure) as exc:
        node.legacy_error=str(exc);issue(node,'invalid_scenario','Invalid recorded semantic step: '+str(exc))


def _decode(S,node,mode):
    t=node.tag;p=node.params;a=node.attrib
    routes={'field':FIELD,'table':TABLE,'form':FORM,'window':WINDOW}[mode]
    node.action=routes.get(t)
    if node.action is None:issue(node,'unsupported_scenario_step','Unsupported '+mode+' step.');return
    if mode=='table' and t not in TABLE_STRICT:
        issue(node,'unsupported_scenario_step','This recorded action cannot be applied to a table receiver.')
    if mode=='field' and node.ancestors:
        container=node.ancestors[-1][0]
        if 'ciPath' in node.ancestors[-1][1] and t not in ('activate','click'):
            issue(node,'unsupported_scenario_step','Only recorded activation or click is supported on a CI button.')
        allowed={
            'FormButton':{'activate','click'},
            'FormDecoration':{'activate','click','clickFormattedStringHyperlink','executeChoiceFromMenu'},
            'FormItemAddition':{'activate','click','inputText','clear','cancelEdit','executeChoiceFromMenu',
                                'clickViewStatusItem','deleteViewStatusItem'},
        }.get(container)
        if allowed is not None and t not in allowed:
            issue(node,'unsupported_scenario_step','This recorded action cannot be applied to '+container+'.')
    node.required=TOOL_MIN_VERSION.get('tc_'+node.action)
    if mode=='field' and t in ('expand','collapse'):
        node.required='8.3.6'
    allowed_children={'Field'} if t=='gotoRow' or t in TREE and mode=='table' else {'File'} if t=='setFileDialogResult' else set()
    if any(child.tag not in allowed_children or child.children for child in node.children):
        issue(node,'unknown_container','The action contains an unsupported nested node.')
    if t in ('testpilotSelection','testpilotCheck'):_semantic(S,node);return
    if t=='inputText':p.update(text=a.get('text',''),finish=False)
    elif t=='inputHTML':
        p.update(html=a.get('HTML') or a.get('html') or '',attachments={k.split('.',1)[1]:v for k,v in a.items() if k.startswith('attachment.')})
        if a.get('HTML') and a.get('html') and a['HTML']!=a['html']:issue(node,'invalid_arguments','Conflicting HTML aliases.')
        node.conditional.append(dict(feature='HTMLDocumentField replacement',since='8.3.25',helper=True))
    elif t=='setChecked':
        p['checked']=_bool(node,'checked');
        if a.get('checked') not in ('true','false'):node.legacy_error='setChecked requires checked="true" or "false"'
        if node.legacy_error and not node.issues:issue(node,'invalid_arguments',node.legacy_error)
        if a.get('guarded') not in (None,'true','false'):issue(node,'invalid_arguments','The guarded flag must be true or false.')
        if mode=='window':
            if a.get('guarded')!='true':
                issue(node,'unsupported_scenario_step','A window-level setChecked requires its guarded form locator.')
            node.semantic=dict(schema_version=1,action='set_check',form_name=a.get('form_name'),path=a.get('path'),options=dict(checked=p['checked']),outcome='ok')
            try:_selection_recording._validate_minor(S,node.semantic)
            except Exception as e:node.legacy_error=str(e);issue(node,'invalid_scenario','Invalid recorded checkbox locator.')
            node.required='8.3.6' if '.Table[' in (a.get('path') or '') else '8.3.12'
        else:
            node.required='8.3.6'
            if not any(tag=='FormTable' for tag,_ in node.ancestors):
                node.conditional.append(dict(feature='ordinary form checkbox state',since='8.3.12'))
    elif t in CHOICE_FIRST:
        p['index']=choice(a)
        if t=='executeChoiceFromMenu' and mode=='field':
            node.conditional.append(dict(feature='spreadsheet-document menu',since='8.3.25'))
    elif t in CHOICE_VALUE:
        p['value']=choice(a)
        if t=='executeChoiceFromChoiceList' and a.get('method')=='ExecuteChoiceFromChoiceList':node.action='execute_choice_from_choice_list';node.required=TOOL_MIN_VERSION.get('tc_'+node.action)
        if t=='executeChoiceFromChoiceList' and a.get('method') not in (None,'','ExecuteChoiceFromChoiceList','ChooseFromDropList'):
            issue(node,'invalid_arguments','Unknown recorded choice-list method.')
    elif t=='gotoValue':p['percent']=_int(node,'presentation')
    elif t=='gotoDate':
        try:y,m,d=map(int,(a.get('date','') or '').split('T')[0].split('-'));date(y,m,d);p.update(year=y,month=m,day=d)
        except ValueError:node.legacy_error='Invalid recorded date';issue(node,'invalid_arguments',node.legacy_error)
    elif t=='setCurrentArea':
        p['address']=a.get('area') or a.get('address') or a.get('presentation') or ''
        if len({a[k] for k in ('area','address','presentation') if a.get(k)})>1:issue(node,'invalid_arguments','Conflicting area aliases.')
    elif t in ('finishEditingCurrentArea','endEditRow'):p['cancel']=_bool(node,'cancel')
    elif t=='writeContentToFile':p['save_as']=_bool(node,'saveAs')
    elif t in ROW_NAV and mode=='table':
        selection_keys=('switchSelection','toggleSelection') if t=='gotoRow' else ('toggleSelection','switchSelection')
        p['toggle_selection']=(a.get(selection_keys[0]) or a.get(selection_keys[1]) or 'false')=='true'
        if any(a.get(k) not in (None,'true','false') for k in ('toggleSelection','switchSelection')):issue(node,'invalid_arguments','Invalid selection toggle.')
        if a.get('toggleSelection') and a.get('switchSelection') and a['toggleSelection']!=a['switchSelection']:
            issue(node,'invalid_arguments','Conflicting selection toggle aliases.')
        if t=='gotoRow':
            pairs=_fields(node);p['pairs']=pairs;p['fields']=dict(pairs) if pairs else None;p['direction']=a.get('direction','down')
            if p['direction'] not in ('up','down'):issue(node,'invalid_arguments','Invalid row direction.')
    elif t in TREE and mode=='table':
        pairs=_fields(node);p['pairs']=pairs;p['fields']=dict(pairs) if pairs else None
        if t=='expand':p['subordinates']=_bool(node,'subordinates')
    elif t=='setOrder':
        p['column']=a.get('columnTitle') or a.get('column') or ''
        if not p['column']:issue(node,'invalid_arguments','The recorded sort has no column title.')
        if a.get('columnTitle') and a.get('column') and a['columnTitle']!=a['column']:issue(node,'invalid_arguments','Conflicting sort column aliases.')
    elif t=='setRowCheckboxes':
        try:p['cells']=B.bounded(json.loads(a['cells']),['column','checked'])
        except Exception:node.legacy_error='Invalid recorded checkbox cells';issue(node,'invalid_arguments',node.legacy_error)
    elif t in TABLE_CONFIRM:
        p['confirm']=confirm(a)
        if a.get('confirm','true').strip().lower() not in ('true','false','none'):issue(node,'invalid_arguments','Invalid recorded confirmation.')
        if t=='deleteRows':
            p.update(scope=a.get('scope','current'),unmark=a.get('unmark','false').lower()=='true')
            if p['scope']=='selected' or p['unmark']:node.required='8.3.6'
            if a.get('unmark','false').lower() not in ('true','false'):issue(node,'invalid_arguments','Invalid deletion-mark flag.')
    elif t=='close':
        p.update(confirm=confirm(a,'none'),native_only=a.get('native')=='true')
        if 'targetTitle' in a:p['criteria']={k:a.get(v,'') for v,k in [('targetTitle','title'),('targetClass','class'),('targetUrl','url')]}
        if a.get('confirm','none') not in ('true','false','none'):issue(node,'invalid_arguments','Invalid close confirmation.')
        if a.get('native') not in (None,'true','false'):issue(node,'invalid_arguments','The native preview flag must be true or false.')
        selectors={'targetTitle','targetClass','targetUrl'}
        if selectors.intersection(a) and (not selectors.issubset(a) or
                a.get('targetClass') not in ('MainFrame','SecondaryFrame','HomePage') or p['native_only']):
            issue(node,'invalid_arguments','An explicit close requires all recorded window descriptors and an addressable window.')
        if p['native_only'] and p['confirm'] is not None:issue(node,'invalid_arguments','A native preview close has no recorded save answer.')
    elif t=='setFileDialogResult':
        p.update(result=a.get('result','true')!='false',filename=[f.get('name') for f in node if f.tag=='File' and f.get('name') is not None] or a.get('filename'),
                 filter_index=0 if a.get('filterIndex')=='' else _int(node,'filterIndex','0',0))
        if a.get('result','true') not in ('true','false'):issue(node,'invalid_arguments','Invalid file answer result.')
        if a.get('filename') and isinstance(p['filename'],list) and p['filename']!=[a['filename']]:
            issue(node,'invalid_arguments','Conflicting recorded file answer names.')
        try:S._file_dialogs.validate('set_file_dialog_result',dict(p,append=True))
        except S._ui_operations.Failure as exc:issue(node,'invalid_arguments',str(exc))
    elif t=='executeCommand':
        p['command']=a.get('command','')
        if not navigation(p['command']):issue(node,'invalid_navigation_link','The recorded command is not a recognized navigation link.')
    elif t=='chooseUserMessage':p['text']=a.get('text','')
    _validate_public(S,node)
    if not any(item['code']=='invalid_arguments' for item in node.issues):
        _validate_wire(S,node)


def ci_locator_error(S,tag,attrs,ancestors):
    """A synthesized CI locator is independent of the work-form hierarchy."""
    if 'ciPath' not in attrs:return None
    path=attrs['ciPath']
    if (tag not in ('FormField','FormButton') or
            not re.fullmatch(r'[A-Za-z][A-Za-z0-9]*(?:\[[^\[\]\r\n\x00]+\])?(?:\.[A-Za-z][A-Za-z0-9]*(?:\[[^\[\]\r\n\x00]+\])?)*',path)
            or S._key_class(path)!='CIButton' or re.search(r'(?:^|\.)(?:MainFrame|SecondaryFrame|ManagedForm|UnmanagedForm|HomePage)\[',path)):
        return 'Invalid stable command-interface path.'
    if (tuple(t for t,_ in ancestors)!=('window','form') or
            any(a.get(k) for _,a in ancestors for k in ('name','form_name','title','caption','ciPath'))):
        return 'A command-interface path cannot also specify a work-form or table receiver.'
    return None


def form_locator_error(S,tag,attrs,ancestors):
    if 'formPath' not in attrs:
        return None
    path = attrs['formPath']
    cls = {'FormField':'Group','FormItemAddition':'Additional'}.get(tag)
    if (cls is None or 'ciPath' in attrs or tuple(t for t,_ in ancestors)!=('window','form')
            or not S._collection.is_relative_object_path(path) or S._key_class(path)!=cls
            or re.search(r'\.(?:ManagedForm|UnmanagedForm|MainFrame|SecondaryFrame|HomePage)(?=\[|\.|$)',path)
            or S._collection.object_name(path)!=attrs.get('name')):
        return 'Invalid relative locator for a recorded form group or addition.'
    return None


def _node(S,element,location,mode,ancestors,steps):
    t=localname(element.tag);a=dict(element.attrib);n=Node(t,a,location=location,receiver=mode,ancestors=ancestors)
    kids=list(element);childmode=mode;childanc=ancestors;is_step=False
    if element.tag.startswith('{') and element.tag.split('}',1)[0]!='{http://v8.1c.ru/8.3/uilog':
        issue(n,'unknown_container','Unknown UILOG namespace.')
    if (getattr(element,'text',None) or '').strip() or any((getattr(k,'tail',None) or '').strip() for k in kids):
        issue(n,'invalid_arguments','Recorded values must use the supported attributes and child codecs.')
    if set(a)&{'key','handle','ref','root_key','root_ref','connection_id'}:
        issue(n,'invalid_arguments','Recorded locators cannot contain session-bound addresses.')
    error=ci_locator_error(S,t,a,ancestors) or form_locator_error(S,t,a,ancestors)
    if error:issue(n,'invalid_arguments',error)
    if mode=='root':
        if t=='uilog':
            childmode='root'
            if location!='/uilog':issue(n,'unknown_container','A nested UILOG root is not supported.')
        elif t=='ClientApplicationWindow':childmode='window';childanc=(('window',a),)
        else:
            issue(n,'unknown_container','Unexpected scenario root container.')
            # Old replay found window blocks through root wrappers.
            childmode='root'
    elif mode=='window':
        if t=='Form':childmode='form';childanc=ancestors+(('form',a),)
        elif t in WINDOW:is_step=True;childmode='data'
        else:
            issue(n,'unknown_container' if kids else 'unsupported_scenario_step','Unknown window node.')
            if kids:n.ignored=True;childmode='ignored'
            else:is_step=True
    elif mode=='form':
        if t in RECEIVERS:
            childmode=RECEIVERS[t];childanc=ancestors+((t,a),)
            if not a.get('name') and not a.get('ciPath'):issue(n,'invalid_arguments','The recorded receiver has no technical name.')
        elif t in FORM:is_step=True;childmode='data'
        else:
            if t not in GROUPS:issue(n,'unknown_container' if kids else 'unsupported_scenario_step','Unknown form node.')
            if kids:childmode='form';childanc=ancestors+((t,a),)
            elif t not in GROUPS:is_step=True
    elif mode=='table':
        if t in ('FormField','FormItemAddition'):
            childmode='field';childanc=ancestors+((t,a),)
            if not a.get('name'):issue(n,'invalid_arguments','The recorded table member has no technical name.')
        else:is_step=True;childmode='data'
    elif mode=='field':
        is_step=True;childmode='field' if t=='FormField' else 'data'
    elif mode in ('data','ignored'):
        childmode=mode
    if is_step:
        n.index=len(steps);steps.append(n)
    n.children=tuple(_node(S,k,location+'/'+localname(k.tag)+'['+str(i+1)+']',childmode,childanc,steps) for i,k in enumerate(kids))
    if is_step:
        if mode=='field' and t=='FormField':
            n.action='begin_edit_current_area';n.required=TOOL_MIN_VERSION.get('tc_begin_edit_current_area')
            if any('ciPath' in a for _,a in ancestors):issue(n,'unsupported_scenario_step','A CI button cannot contain an area editor.')
        else:_decode(S,n,mode)
    return n


def parse(S,xml,*,source_complete=None,capture_id=None,input_path=None,link_checks=True):
    registry=_reference_files.registry(S)
    # Account for the worst-case UTF-8/parser copy before materializing it.
    charge=len(xml)*16+4096
    if not R.reserve(registry,charge):bad('resource_limit','The scenario exceeds the configured working budget.')
    class Builder(ET.TreeBuilder):
        depth=0
        def start(self,tag,attrs):
            nonlocal charge
            self.depth+=1
            if self.depth>MAX_DEPTH:bad('resource_limit','The scenario containers are nested too deeply.')
            # Account for both ElementTree and normalized nodes, dictionaries,
            # locations and ancestor tuples before allocating the node.
            extra=1800+self.depth*160+R.cost(attrs)*3+len(tag)*16
            if not R.reserve(registry,extra):bad('resource_limit','The scenario exceeds the configured working budget.')
            charge+=extra
            return super().start(tag,attrs)
        def end(self,tag):
            self.depth-=1
            return super().end(tag)
    try:
        if re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b',xml,re.I):bad('invalid_scenario','DTD/entity declarations are not supported in UILOG.')
        try:root=ET.fromstring(xml,parser=ET.XMLParser(target=Builder()))
        except UnicodeError:bad('invalid_scenario','The scenario contains invalid Unicode.')
        except ET.ParseError as exc:bad('invalid_scenario','XML: '+str(exc))
        steps=[]
        try:node=_node(S,root,'/'+localname(root.tag),'root',(),steps)
        except RecursionError:bad('resource_limit','The scenario containers are nested too deeply.')
        all_issues=[]
        if node.tag!='uilog':all_issues.append(dict(code='invalid_scenario',error='Expected a UILOG root.'))
        for n in node.iter():
            for e in n.issues:all_issues.append(dict(e,**({'index':n.index} if n.index is not None else {})))
        plan=Plan(node,steps,all_issues,source_complete,capture_id,input_path,registry,charge)
        if link_checks:
            import _scenario_checks
            _scenario_checks.link(plan)
        return plan
    except BaseException:R.release(registry,charge);raise


def source(S,uilog=None,path=None,capture_id=None,*,strict=False,state=None,
           from_step=None,to_step=None,full=False):
    n=sum(x is not None for x in (uilog,path,capture_id))
    if strict and n!=1 or capture_id is not None and n!=1:bad('invalid_arguments','Supply exactly one of uilog, path or capture_id.')
    complete=None;input_path=None
    if capture_id is not None:
        with R.snapshot_view(state if state is not None else S._state.data(),capture_id) as result:
            if 'capture_id' not in result:bad(result.get('code','capture_not_found'),result.get('error','Recording unavailable.'))
            uilog=result.get('uilog');complete=result.get('recording_complete')
            if not isinstance(uilog,str) or not uilog:
                if result.get('draft') and not result.get('ok'):
                    bad(result.get('code','scenario_draft_incomplete'),result.get('error','The draft is incomplete.'),
                        draft=result['draft'])
                bad('scenario_xml_unavailable','The capture has no complete UILOG document.')
            return parse(S,uilog,source_complete=complete,capture_id=capture_id)
    elif not uilog and path:
        return _file_plan(S,path,from_step,to_step,full)
    if not isinstance(uilog,str) or not uilog:bad('invalid_arguments','provide uilog or path')
    return parse(S,uilog,source_complete=complete,capture_id=capture_id,input_path=input_path)


def is_local(action,args):
    return action in R.LOCAL or action=='run_scenario' and args.get('check_only') is True


def prepare_replay(action, args):
    return action == 'run_scenario' and (
        args.get('strict') is True or args.get('path') is not None and not args.get('uilog'))


def arguments_error(S, action, args, *, raw=True):
    if action not in ('run_scenario','record_start','record_status','record_get_result','convert_to_python'):
        return None
    if args.get('connection_id') is not None and not isinstance(args['connection_id'],str):
        return dict(ok=False,code='invalid_arguments',error='connection_id must be a string.')
    for name in ('check_only','strict','record_checks'):
        if name in args and (raw or args[name] is not None) and type(args[name]) is not bool:
            return dict(ok=False,code='invalid_arguments',error=name+' must be a boolean.')
    if action=='record_start' and args.get('mode') not in (None,'native','synth'):
        return dict(ok=False,code='invalid_arguments',error='Use mode native or synth.')
    if action=='record_start':
        path, keep = args.get('path'), args.get('keep_steps')
        if path is not None and (not isinstance(path, str) or not path.strip()):
            return dict(ok=False,code='invalid_arguments',error='path must be a nonempty manager file path.')
        if keep is not None and (type(keep) is not int or keep < 0 or path is None):
            return dict(ok=False,code='invalid_keep_steps',error='keep_steps must be a nonnegative integer for an existing draft path.')
    if action in ('run_scenario','convert_to_python'):
        names=('uilog','path','capture_id','output_path','version')
        for name in names:
            if args.get(name) is not None and not isinstance(args[name],str):
                return dict(ok=False,code='invalid_arguments',error=name+' must be a string.')
        if args.get('version') is not None and args.get('check_only') is not True:
            return dict(ok=False,code='invalid_arguments',error='version is only for static check_only.')
        if action=='convert_to_python' and args.get('connection_id') is not None and args.get('capture_id') is None:
            return dict(ok=False,code='invalid_arguments',error='connection_id is only needed with capture_id.')
        if (args.get('check_only') is True or prepare_replay(action,args)) and args.get('result_mode') not in (None,'summary','full'):
            return dict(ok=False,code='invalid_result_mode',error='Use result_mode=summary or full.')
    if action=='run_scenario':
        bounds = [args.get(name) for name in ('from_step','to_step') if args.get(name) is not None]
        if bounds and (args.get('path') is None or args.get('uilog') is not None or args.get('capture_id') is not None or
                       any(type(n) is not int or n < 1 for n in bounds) or len(bounds) == 2 and bounds[0] > bounds[1]):
            return dict(ok=False,code='invalid_step_range',error='Use positive, ordered step bounds with a scenario draft path.')
    if action=='record_get_result':
        for name in ('capture_id','path'):
            if args.get(name) is not None and not isinstance(args[name],str):
                return dict(ok=False,code='invalid_arguments',error=name+' must be a string.')
    return None


def known_version(state):
    c=state.get('client')
    version=getattr(c,'platform_version',None)
    provenance=getattr(c,'_scenario_version_source',None)
    if version and provenance!='default_hint':
        return version,provenance or 'declared'
    return None,'unknown'


def admission(S,args,state=None):
    """One immutable source read. For strict execution validate before the live queue."""
    check=args.get('check_only') is True
    strict=check or args.get('strict') is True
    full=args.get('result_mode')=='full'
    plan=source(S,args.get('uilog'),args.get('path'),args.get('capture_id'),strict=strict,state=state,
                from_step=args.get('from_step'),to_step=args.get('to_step'),full=full)
    try:
        if not strict and plan.draft is None:
            return plan,None
        version,origin=known_version(state or {})
        if check and args.get('version') is not None:version,origin=args['version'],'requested'
        report=plan.report(version,full=full)
        report.update(version=version,version_source=origin)
        target=S._vt(S._TARGET) if not check and S._execution.get() is None else ()
        if target and report['ok']:
            floors={'clear_list_search':'8.3.16','expand':'8.3.6','collapse':'8.3.6'}
            for node in plan.steps:
                if node.required is None or node.required!=floors.get(node.action) or target>=version_tuple(node.required):
                    continue
                refusal=S._version_refusal('tc_'+node.action,node.required,S._TARGET)
                report['issues'].append(dict(refusal,index=node.index,tag=node.tag,location=node.location))
                report.update(refusal,platform_compatible=False,unsupported_count=1)
                break
        if not check and report['ok'] and plan.steps and report['required_version'] and version is None:
            report.update(ok=False,code='platform_version_unknown',error='Connect with an explicit platform version, or launch a detected platform.')
        return plan,report
    except BaseException:
        plan.release()
        raise


def local(S,action,args):
    """Manager-only operations never acquire a live connection lease."""
    invalid=arguments_error(S,action,args,raw=False)
    if invalid:return invalid
    args=dict(args)
    connection_id=args.pop('connection_id',None)
    args.pop('action',None)
    args={k:v for k,v in args.items() if v is not None}
    invalid=S._action_argument_error(S._ACTIONS['tc_scenario'][action],args)
    if invalid:return invalid
    state=None
    try:
        needs=action in ('record_status','record_get_result') or args.get('capture_id') is not None or connection_id is not None
        if needs:
            pool=S._connection_pool()
            entry=pool.select(connection_id,offline=True)
            state=entry.state if entry else S._state.data()
            if not entry and not state.get('client'):bad('not_connected','Connect to or launch a test client first.')
        if action=='run_scenario':
            plan,report=admission(S,args,state)
            plan.release()
            return report
        if action=='convert_to_python':
            import _scenario_python
            return _scenario_python.convert(S,args,state)
        with S._state.bind(state):
            return S._ACTIONS['tc_scenario'][action](**args)
    except ScenarioError as exc:
        return dict(exc.result(),**({'validation':'static','executed':0,'played':0} if action=='run_scenario' else {}))
    except S._connections.ConnectionError as exc:
        return dict(ok=False,code=exc.code,error=str(exc),**exc.details)


def transport(c):
    return (getattr(c,'s',None),getattr(c,'_transport_epoch',0),getattr(c,'sess',None),getattr(c,'platform_version',None))
