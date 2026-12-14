"""A finite, synchronous chain of registered UI actions, with local bindings."""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import inspect
import json
import re
import time
from typing import Annotated
from pydantic import BaseModel, ConfigDict, Field, StrictStr

import _ui_operations as U
import _ui_dialogs as D
import _window_closing as W
import _file_dialogs as F
import _checks
import _check_matching as M
import _code_execution
import _refs
import _selection_proof as P
import tc1c


class StepModel(BaseModel):
    model_config=ConfigDict(extra='forbid')
    action: StrictStr
    arguments: dict = Field(default_factory=dict)
    target: dict | None = None
    bind: StrictStr | None = None
    after_window: dict | None = None


Steps=Annotated[list[StepModel],Field(min_length=1,max_length=100)]

# Explicit registry: new methods are not automatically admitted. Keeping the
# actual names here also makes tests detect a changed public receiver contract.
ALLOWED={}
for group,names in {
    'tc_field':'''
input_text activate click set_check get_text get_tooltip get_context_menu get_choice_list
is_visible is_enabled is_readonly open_drop_list choose_from_drop_list increase_value decrease_value
get_current_page get_command_bar goto_value select_option get_state_presentation current_check
current_mode_is_edit get_view_status_item_texts click_view_status_item delete_view_status_item
select_value select_values get_value_types start_choosing start_choosing_from_choice_list execute_choice_from_choice_list
open_field clear create cancel_edit drop_list_is_open close_drop_list get_edit_text current_opened
title_is_shown wait_for_drop_list_generation get_data_presentation get_linked_window read_fields
set_fields check_fields check_choice_list get_element_actions
''',
    'tc_table':'''
get_selected_rows goto_first_row goto_next_row goto_previous_row goto_last_row select_all_rows
get_current_row select_row select_rows deselect_row deselect_all_rows read_rows search get_list_search_fields get_list_search_state
search_advanced clear_list_search find_rows copy_row delete_row delete_rows table_add_row
goto_next_item goto_previous_item go_one_level_up go_one_level_down change_row switch_row_delete_mark
end_edit_row expand collapse set_order choose_row can_be_expanded is_expanded get_current_item
get_cell_text goto_row set_cell_text add_rows set_row_values get_list_settings get_list_settings_fields
set_list_settings output_list reset_list_settings check_rows check_row_count
''',
    'tc_calendar':'goto_date calendar_next_month calendar_next_year calendar_previous_month calendar_previous_year',
    'tc_keyboard':'send_keys',
    'tc_find':'find_object find_objects wait_for_object_displayed check_objects',
    'tc_window':'''
activate_window answer_dialog check_user_messages check_window choose_user_message close_user_messages_panel
open_user_messages_panel close_window close_windows close_function_panel execute_command get_command_interface
get_user_message_texts goto_next_window goto_previous_window goto_start_page
''',
    'tc_form':'''
check_form_state current_modified execute_choice_from_list execute_choice_from_menu find_default_button
get_current_element goto_next_element goto_previous_element wait_for_closing get_context
get_report_settings set_report_settings
''',
    'tc_app':'''
get_active_window get_child_objects get_current_error get_parent get_performance set_file_dialog_result
set_file_dialog_results clear_file_dialog_result
''',
    'tc_doc':'''
begin_edit_current_area end_edit_current_area get_current_area_address get_current_area_text get_area_text
get_current_area_field get_doc_area_horizontal_size get_doc_area_vertical_size included_in_merged_area
set_area_text set_current_area text_within_area_bounds check_cells read_document find_text
get_formatted_string_hyperlinks click_formatted_doc_hyperlink click_formatted_string_hyperlink
input_html click_html_hyperlink click_html_element set_html_value focus_html_element send_html_keys
wait_html_element wait_html_page
''',
}.items():
    ALLOWED.update({a:group for a in names.split()})

NAME=re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,63}\Z')
CONFIRM_ACTIONS={'copy_row','delete_row','delete_rows','switch_row_delete_mark'}
PASSIVE_DIALOG={'get_active_window','get_child_objects','find_object','find_objects','check_window'}
HTML_ACTIONS={'click_html_element','set_html_value','focus_html_element','send_html_keys','wait_html_element','wait_html_page'}
ROOT_RECEIVERS={'find_object','find_objects','check_objects','wait_html_page'}


@dataclass
class Step:
    action: str
    args: dict
    target: dict | None
    bind: str | None
    after: dict | None
    encoded: object = None


@dataclass
class Plan:
    steps: list
    bindings: dict
    timeout: float
    mode: str
    refs: list


def _name(name):
    if not isinstance(name,str) or not NAME.fullmatch(name):
        U.fail('invalid_arguments','Binding names must contain 1..64 ASCII letters, digits or underscores, starting with a letter/underscore.')
    return name


def _literal(value,mode,refs):
    out=U.address(value,mode)
    if mode=='id':refs.append(out['ref'])
    return out


def _binding_or_address(value,mode,refs,names):
    if not isinstance(value,dict):
        U.fail('invalid_arguments','Supply an address or {binding:"name"}.')
    if 'binding' in value:
        if set(value)!={'binding'} or _name(value['binding']) not in names:
            U.fail('invalid_arguments','Use an already declared binding, not a forward reference.')
        return dict(value)
    return _literal(value,mode,refs)


def _target(value,mode,refs,names):
    if value is None:return None
    if not isinstance(value,dict):
        U.fail('invalid_arguments','target must be an address, binding or selector.')
    if any(k in value for k in ('ref','key','binding','handle')):
        return _binding_or_address(value,mode,refs,names)
    allowed={'name','title','cls','type','form_name','root'}
    if set(value)-allowed or not (set(value)-{'root'}):
        U.fail('invalid_arguments','A target selector needs name, title, cls, type or form_name.')
    out=dict(value)
    for k in set(value)-{'root'}:
        if not isinstance(value[k],str) or not value[k]:
            U.fail('invalid_arguments','Selector criteria must be nonempty strings.')
    if 'root' in value:
        out['root']=_binding_or_address(value['root'],mode,refs,names)
    return out


def _after(value,mode,refs,names):
    if value is None:return None
    if not isinstance(value,dict):
        U.fail('invalid_arguments','after_window must be an address, binding or expectation.')
    out=dict(value); timeout=U.time_value(out.pop('timeout',0),0,zero=True)
    if any(k in out for k in ('ref','key','handle','binding')):
        out=_binding_or_address(out,mode,refs,names)
    else:
        if not out or set(out)-{'window_title','form_name','window_class'}:
            U.fail('invalid_arguments','after_window needs a specific window or window_title/form_name/window_class.')
        if 'window_class' in out and out['window_class'] not in ('MainFrame','HomePage','SecondaryFrame'):
            U.fail('invalid_arguments','Unknown window_class.')
        if not out.get('window_title') and not out.get('form_name') and out.get('window_class') not in ('MainFrame','HomePage'):
            U.fail('invalid_arguments','A SecondaryFrame expectation needs its title or form name.')
        for k in ('window_title','form_name'):
            if k in out:out[k]=U.text_rule(out[k],k)
    out['timeout']=timeout
    return out


def slots(R,action,mode):
    params=inspect.signature(R._ACTIONS[ALLOWED[action]][action]).parameters
    public={'key':'ref','root_key':'root_ref'} if mode=='id' else {'key':'key','root_key':'root_key'}
    return {public[k]:k for k in ('key','root_key') if k in params}


def receiver(R,action,mode):
    choices=slots(R,action,mode)
    return next((p for p,k in choices.items() if k==('root_key' if action in ROOT_RECEIVERS else 'key')),None)


def _extra_options(R,action,args,mode,late):
    # Validators that need a receiver get an explicit deferred-target flag,
    # not an invented object key or a fabricated registry reference.
    if action in _checks.ACTIONS:
        _checks.validate(action,args,mode,deferred_target=bool(late))
    invalid=(R._report_settings.public_error(action,args,mode) or R._element_observation.public_error(action,args) or
             R._row_arguments_error(action,args) or R._value_selection.public_error(action,args) or
             R._form_observation.public_error(action,args) or R._list_settings.public_error(action,args) or
             R._document_exports.arguments_error(action,args,deferred_target=bool(late)) or R._html_dom.public_error(action,args))
    if invalid:
        raise U.Failure(invalid.get('code','invalid_arguments'),invalid.get('error','Invalid step arguments.'))
    if action=='read_fields' and (bad:=R._batches.property_error(args.get('properties'))):
        U.fail(bad.get('code','invalid_arguments'),bad.get('error','Invalid field properties.'))
    if action=='click':
        error=R._action_diagnostics.validate(args.get('diagnostics',False),args.get('diagnostics_wait',2.0),
                                               args.get('diagnostics_stop_on_unmodified',False))
        if error:U.fail('invalid_arguments',error)
    if action=='get_user_message_texts' and not 0<=args.get('wait',0)<=60:
        U.fail('invalid_arguments','wait must be a number from 0 to 60 seconds.')
    if action in ('goto_row','set_order') and R._is_index(args.get('column')):
        U.fail('invalid_arguments',R._COLUMN_BY_TITLE)
    if action=='goto_row':
        fields=args.get('fields')
        column,value=args.get('column'),args.get('value')
        if fields is not None and (column is not None or value is not None):
            U.fail('conflicting_row_criteria','Use either fields or column/value.')
        if (column is None)!=(value is None):
            U.fail('invalid_row_criterion','Supply both column and value.')
        if fields is not None and any(not isinstance(k,str) or not k or R._is_index(k) or
                            v is None or type(v) not in (str,int) for k,v in fields.items()):
            U.fail('invalid_row_criterion','Use a mapping of column titles to string or integer values.')
        if value is not None and type(value) not in (str,int):
            U.fail('invalid_row_criterion','Use a string or integer row value.')
        if args.get('direction','down').lower() not in ('down','up'):
            U.fail('invalid_arguments','direction must be down or up.')
    if action=='goto_value' and not 0<=args['percent']<=100:
        U.fail('invalid_arguments','percent must be from 0 to 100.')
    if action in ('choose_from_drop_list','select_option','execute_choice_from_list','execute_choice_from_menu',
                  'click_view_status_item','delete_view_status_item'):
        choice=args.get('index',args.get('value'))
        if type(choice) is int and choice<0:
            U.fail('invalid_arguments','An item index must be nonnegative.')
    if action=='execute_command':
        command=args['command']
        if not re.fullmatch(r'(?:e1cib/\S.*|(?:e1c|https?)://\S.*)',command.strip(),re.IGNORECASE) or any(ord(ch)<32 for ch in command):
            U.fail('invalid_navigation_link','Pass a navigation link, not a button name or title.')
    if 'max_rows' in args and args['max_rows'] is not None:
        minimum=0 if action=='read_rows' else 1
        if not minimum<=args['max_rows']<=10000:
            U.fail('invalid_row_limit',f'max_rows must be an integer from {minimum} to 10000.')
    if 'max_matches' in args and args['max_matches'] is not None and not 1<=args['max_matches']<=1000:
        U.fail('invalid_match_limit','max_matches must be an integer from 1 to 1000.')
    if 'max_cells' in args and args['max_cells'] is not None and not 1<=args['max_cells']<=10000:
        U.fail('invalid_cell_limit','max_cells must be an integer from 1 to 10000.')
    if action in ('read_rows','find_rows','search','search_advanced','clear_list_search'):
        R._row_search.output_options(args.get('columns'),args.get('text_format') or 'plain')
    if action=='search':
        if any(ch in args['text'] for ch in ('\0','\r','\n')):
            U.fail('invalid_search','text must be one line; empty text clears the search.')
        timeout=args.get('timeout',180)
        settle=args.get('settle_time',2)
        if not 0<settle<timeout<=3600:
            U.fail('invalid_settle_time','settle_time must be positive and less than timeout (at most 3600 seconds).')
    if action in ('set_fields','set_row_values','add_rows'):
        import _advanced_batches as A
        if action=='set_fields':
            A.validate_entries(args['entries'])
        elif action=='set_row_values':
            A.validate_entries(args['cells'])
        else:
            for row in args['rows']:A.validate_entries(row['cells'])
    if ('row_column' in args or 'row_value' in args) and (
            bool(args.get('row_column')) != (args.get('row_value') is not None)):
        U.fail('invalid_row_criterion','Supply both row_column and row_value.')
    if action=='goto_date':
        import datetime
        datetime.date(args['year'],args['month'],args['day'])
    if action in ('read_document','find_text'):
        if 'area' in args and R._document_span(args['area']) is None:
            U.fail('invalid_address','area must be an ordered cell rectangle, e.g. R2C3:R8C5.')
        if 'start_address' in args and R._document_cell(args['start_address']) is None:
            U.fail('invalid_address','start_address must be a cell, e.g. R2C3.')
        if action=='find_text' and not args.get('text'):
            U.fail('invalid_arguments','find_text requires nonempty text.')
    if action in ('get_area_text','get_current_area_text','text_within_area_bounds','set_current_area','set_area_text','included_in_merged_area'):
        area=args.get('address',args.get('area'))
        if area is not None and not R._area_form_ok(area):
            U.fail('invalid_address','Use a cell, range or valid named area.')
        if action=='set_area_text' and not re.fullmatch(r'R[1-9]\d*C[1-9]\d*',area or ''):
            U.fail('invalid_address','set_area_text requires one cell, e.g. R2C1.')
    if action=='input_html' and 'attachments' in args:
        import base64
        for name,value in args['attachments'].items():
            if not isinstance(name,str) or not name.isidentifier() or not isinstance(value,str):
                U.fail('invalid_arguments','attachments maps image identifiers to base64 strings.')
            try:
                base64.b64decode(value,validate=True)
            except (ValueError,TypeError):
                U.fail('invalid_arguments','attachments maps image identifiers to base64 strings.')
    if action=='send_keys' or action=='send_html_keys':
        import _keyboard
        _keyboard.combination(args.get('keys'))
    if action=='get_command_interface':
        R._command_interface.validate(args.get('all_sections',False),args.get('section'),args.get('search'),
                args.get('limit',50),args.get('offset',0),args.get('refresh',False),args.get('timeout',120))
    if action in ('find_object','find_objects','get_child_objects','check_objects'):
        if args.get('scope')=='application' and (late or args.get('key') or args.get('ref') or args.get('root_key') or args.get('root_ref')):
            U.fail('invalid_arguments','Application scope cannot take a root address.')
    if action=='set_fields' and any('name' in e for e in args.get('entries',[])) and not late and not (args.get('key') or args.get('ref')):
        U.fail('invalid_arguments','Name entries require the owning form address.')
    if action=='set_fields':
        value=args.get('field_timeout',5)
        if type(value) not in (float,int) or not 0<=value<=3600:
            U.fail('invalid_timeout','field_timeout must be 0..3600 seconds.')
    for k in ('timeout','settle_time','diagnostics_wait','ready_timeout'):
        if k in args and args[k] is not None:
            U.time_value(args[k],0,zero=True)


def validate(R,arguments,mode):
    if set(arguments)-{'steps','bindings','timeout','result_mode'}:
        U.fail('invalid_arguments','Use only steps, bindings, timeout and result_mode.')
    entries=arguments.get('steps')
    if not isinstance(entries,list) or not 1<=len(entries)<=100:
        U.fail('invalid_arguments','steps must contain 1..100 action objects.')
    refs=[];bindings={};names=set()
    source=arguments.get('bindings')
    if source is not None:
        if not isinstance(source,dict) or len(source)>100:
            U.fail('invalid_arguments','bindings must be an object of previously returned addresses.')
        for name,value in source.items():
            bindings[_name(name)]=_literal(value,mode,refs)
        names.update(bindings)
    result_mode=arguments.get('result_mode','summary')
    if result_mode not in ('summary','full'):
        U.fail('invalid_result_mode','result_mode must be summary or full.')
    steps=[]
    for index,entry in enumerate(entries):
        try:
            if not isinstance(entry,dict) or set(entry)-{'action','arguments','target','bind','after_window'}:
                U.fail('invalid_arguments','Each step contains action, arguments and optional target, bind, after_window.')
            action=entry.get('action')
            if not isinstance(action,str) or action not in ALLOWED or action not in R._ACTIONS.get(ALLOWED.get(action),{}):
                U.fail('unsupported_step_action','This action is not admitted in execute_actions.')
            args=entry.get('arguments',{})
            if not isinstance(args,dict):
                U.fail('invalid_arguments','Step arguments must be an object.')
            args=dict(args)
            if bad := (R._action_observation.public_error(action, args) or R._row_search.public_error(action, args)
                       or R._minor_ui.public_error(action, args)):
                U.fail(bad['code'], bad['error'])
            if {'action','connection_id','check'} & args.keys():
                U.fail('invalid_arguments','Step arguments cannot override the action, connection or error policy.')
            target=_target(entry.get('target'),mode,refs,names)
            primary=receiver(R,action,mode)
            late=set()
            if target is not None:
                if primary is None or primary in args or primary=='key' and 'handle' in args:
                    U.fail('invalid_arguments','The step target conflicts with its receiver parameters, or the action has no receiver.')
                late.add(primary)
                if primary=='key':late.add('handle')
            encoded=None
            if action=='answer_dialog':
                # A selector is a new search, not the address of a
                # previously observed dialog.
                exact_target=target is not None and any(k in target for k in ('ref','key','binding'))
                args=D.validate(args,mode,chain=not exact_target)
            elif action in ('set_file_dialog_results','set_file_dialog_result') and (action=='set_file_dialog_results' or args.get('append') is not None):
                args,encoded=F.validate(action,args)
            elif action=='close_windows':
                p=U.prepare(R,action,args,mode)
                args=p.arguments;refs.extend(p.refs)
            else:
                args=U.selected(R,action,args,mode,late=late)
                _extra_options(R,action,args,mode,late)
            if action in CONFIRM_ACTIONS:
                if args.get('confirm') is not None:
                    U.fail('invalid_arguments','Use an explicit answer_dialog step instead of confirm on table operations.')
                args['confirm']=None
            if action=='get_user_message_texts' and args.get('open_if_closed') is None:
                args['open_if_closed']=False
            if action=='get_performance' and args.get('clear') not in (None,False):
                U.fail('invalid_arguments','Do not clear counters inside execute_actions.')
            if action in ('find_objects',) and any(args.get(k) is not None for k in ('limit','cursor')):
                U.fail('invalid_arguments','Paged discovery is a standalone action.')
            if action=='get_context' and (args.get('result_mode')!='full' or args.get('save_as_snapshot') is not False or args.get('include_tables')):
                U.fail('invalid_arguments','In a chain get_context requires result_mode="full",save_as_snapshot=false and no table capture.')
            if action=='get_command_interface' and (args.get('all_sections') or args.get('refresh') or args.get('section') or args.get('search') or args.get('offset')):
                U.fail('invalid_arguments','Command catalogue scanning is a separate action.')
            native_table=(action=='read_document' and args.get('presentation')=='table' and args.get('read_mode','native')=='native')
            if action in ('read_document','find_text') and (args.get('read_mode','native') not in (None,'native') or args.get('filename') is not None or args.get('export_id') is not None or R._reference_state.extended(action,args) and not native_table):
                U.fail('invalid_arguments','Only native document reading is admitted in a chain.')
            if action in HTML_ACTIONS and args.get('request_id') is not None:
                U.fail('invalid_arguments','Retrieve a previous HTML result separately.')
            if action=='set_file_dialog_result' and encoded is None:
                # Validate the legacy-shaped answer fully, while retaining its
                # historical platform-dependent replacement semantics.
                F.validate(action,{**args,'append':True})
            for field,internal in slots(R,action,mode).items():
                if args.get(field) is not None:
                    addr={'ref':args[field]} if mode=='id' else {'key':args[field]}
                    if internal=='key' and mode!='id' and args.get('handle') is not None:addr['handle']=args['handle']
                    _literal(addr,mode,refs)
                    if action=='close_window' and internal=='key' and mode!='id' and not args[field].startswith('SecondaryFrame['):
                        U.fail('invalid_window','A chain can close only working SecondaryFrame windows.')
            for field in ('entries','targets','checks','settings'):
                if field not in args or action not in ('set_fields','read_fields','check_fields','set_report_settings'):
                    continue
                for row in args[field]:
                    if mode=='id' and 'ref' in row:_literal({'ref':row['ref']},mode,refs)
                    elif mode!='id' and 'key' in row:_literal({'key':row['key'],'handle':row.get('handle')},mode,refs)
            bind=entry.get('bind')
            if bind is not None:
                _name(bind)
                if bind in names or action not in ('get_active_window','find_objects','find_object'):
                    U.fail('invalid_arguments','bind needs a new name and a window or unique discovery action.')
                names.add(bind)
            after=_after(entry.get('after_window'),mode,refs,names)
            steps.append(Step(action,args,target,bind,after,encoded))
        except Exception as exc:
            result=U.result_error(exc)
            raise U.Failure(result.get('code','invalid_arguments'),result.get('error','Invalid step.'),
                            stopped_at=index,step_index=index,completed_steps=0,next_step=None)
    return Plan(steps,bindings,U.time_value(arguments.get('timeout'),120.),result_mode,refs)

def _bound_addr(scope,value,bindings):
    if 'binding' in value:
        return bindings[value['binding']]
    return scope.resolve(value,scope.request.mode)


def _match(obj,criteria):
    return all((M.match_name(value,obj.get(k),M.Budget()) if k in ('name','title') else
                obj.get('class' if k=='cls' else k)==value)
               for k,value in criteria.items() if k in ('name','title','cls','type'))


def resolve_target(scope,value,bindings,state):
    if value is None:return None
    if any(k in value for k in ('ref','key','binding')):
        return _bound_addr(scope,value,bindings)
    root=scope.live(_bound_addr(scope,value['root'],bindings)) if 'root' in value else state[1]
    if not root or _code_execution.protected(scope.c,root['key']):
        U.fail('ref_unavailable','No unambiguous active search root.')
    objects=[root]+scope.structure(root['key'])
    matches=[o for o in objects if _match(o,value)]
    if 'form_name' in value:
        forms={o['key']:o for o in objects if o.get('class')=='ManagedForm'}
        if 'root' in value:
            owner=scope.observation().owner(root['key'])
            if owner and owner not in forms:
                forms[owner]=scope.live({'key':owner,'handle':None})
        matches=[o for o in matches if o.get('form_name')==value['form_name'] or
                 'root' in value and forms.get(scope.observation().owner(o['key']),{}).get('form_name')==value['form_name']]
    if len(matches)!=1:
        U.fail('target_not_found' if not matches else 'ambiguous_target',
               'The step target must identify exactly one live object.',match_count=len(matches),
               candidates=[{k:o.get(k) for k in ('name','title','class','type','form_name')} for o in matches[:5]])
    return scope.pin_address(matches[0])


def resolved_args(scope,step,bindings,state):
    R=scope.S
    args={k:v for k,v in step.args.items() if v is not None}
    action=step.action
    if action in CONFIRM_ACTIONS:args['confirm']=None
    if action=='get_context':args['save_as_snapshot']=False
    scope.witness.root_handle=None
    target=resolve_target(scope,step.target,bindings,state) if step.target else None
    for public,internal in slots(R,action,scope.request.mode).items():
        addr=None
        if target is not None and public==receiver(R,action,scope.request.mode):
            addr=target
        elif args.get(public):
            raw={'ref':args[public]} if public.endswith('ref') else {'key':args[public]}
            if internal=='key' and args.get('handle') is not None:raw['handle']=args['handle']
            addr=scope.resolve(raw,scope.request.mode)
        if addr:
            strict=(R._element_observation.enhanced(action,args) or
                    R._minor_ui.strict_address(R,action,args,key=addr['key']) or
                    action in ('find_object','find_objects') and step.bind is not None)
            if strict and not addr.get('handle') and (scope.request.mode=='id' or R._minor_ui.strict_address(R,action,args,key=addr['key'])):
                U.fail('ref_unavailable','Find the element again; this observation requires its original address.')
            closing=action=='check_window' and args.get('window_state')=='closed'
            obj=scope.live(addr,allow_closed=closing)
            if public!=internal:args.pop(public,None)
            args[internal]=obj['key']
            if internal=='key' and 'handle' in inspect.signature(R._ACTIONS[ALLOWED[action]][action]).parameters:
                args['handle']=obj.get('handle')
            if internal=='root_key' or action=='close_function_panel':
                scope.witness.root_handle=obj.get('handle')
            if action=='answer_dialog':target=obj
            if action=='close_window' and obj['class']!='SecondaryFrame':
                U.fail('invalid_window','A chain can close only working SecondaryFrame windows.')
            if (internal=='key' and action not in ('answer_dialog','check_window','close_window','close_function_panel',
                    'send_keys','get_child_objects','get_parent','get_command_interface') and
                    action not in ('get_user_message_texts','check_user_messages','close_user_messages_panel','open_user_messages_panel')):
                session=getattr(scope.c,'_selection_type_session',None)
                owned_type=(action=='select_value' and args.get('search_in_choice') is True and session
                            and state[1] and state[1]['key']==session['window']
                            and P.address(obj)==P.address(session['source']))
                if action in STEP_MUTATIONS and state[1] and U.window_key(obj['key'])!=state[1]['key'] and not (
                        action=='activate' and obj.get('class')=='ManagedForm' or obj.get('class')=='CIButton'
                        or obj['key'].startswith('MainFrame[') and '.CI.' in obj['key'] or owned_type):
                    U.fail('inactive_form','Activate the addressed work window explicitly before changing its controls.')
    for name in ('entries','targets','checks','settings'):
        if action not in ('set_fields','read_fields','check_fields','set_report_settings') or name not in args:continue
        resolved=[]
        for item in args[name]:
            item=dict(item)
            if 'name' not in item:
                public={k:item.pop(k) for k in ('ref','key','handle') if k in item}
                addr=scope.resolve(public,scope.request.mode)
                if R._element_observation.enhanced(action,args) and not addr.get('handle'):
                    U.fail('ref_unavailable','Find the element again; this observation requires its original address.')
                obj=scope.live(addr)
                item.update(key=obj['key'],handle=obj.get('handle'))
            resolved.append(item)
        args[name]=resolved
    return args,target


# Semantically effectful public routes (including reads that move/change state).
STEP_MUTATIONS=frozenset('''
input_text activate click set_check open_drop_list choose_from_drop_list increase_value decrease_value
goto_value select_option click_view_status_item delete_view_status_item select_value select_values get_value_types
start_choosing start_choosing_from_choice_list execute_choice_from_choice_list open_field clear create
cancel_edit close_drop_list set_fields goto_first_row goto_last_row goto_next_row goto_previous_row
select_all_rows select_row select_rows deselect_row deselect_all_rows read_rows find_rows search get_list_search_fields
search_advanced clear_list_search copy_row delete_row delete_rows table_add_row goto_next_item
goto_previous_item go_one_level_up go_one_level_down change_row switch_row_delete_mark end_edit_row
expand collapse set_order choose_row goto_row set_cell_text add_rows set_row_values get_list_settings
get_list_settings_fields set_list_settings output_list reset_list_settings check_rows check_row_count
get_report_settings set_report_settings
goto_date calendar_next_month calendar_next_year calendar_previous_month calendar_previous_year
input_html click_html_hyperlink click_html_element set_html_value focus_html_element send_html_keys
click_formatted_doc_hyperlink click_formatted_string_hyperlink set_current_area begin_edit_current_area
end_edit_current_area set_area_text execute_choice_from_list execute_choice_from_menu
goto_next_element goto_previous_element send_keys execute_command goto_next_window goto_previous_window
goto_start_page activate_window close_window close_windows close_function_panel answer_dialog
choose_user_message close_user_messages_panel open_user_messages_panel
'''.split())


def _strict_find(scope,action,args,unique=False):
    if args.get('visible_only') or args.get('require_unique') or unique:
        options = {k:v for k,v in args.items() if k in ('name','cls','type','title','root_key','scope',
                                                       'timeout','visible_only','require_unique')}
        if unique:
            options['require_unique'] = True
        result = scope.S._element_search.run(scope.S, scope.c,
            action='find_object' if unique else action, binding=unique, **options)
        if unique and action=='find_objects' and result.get('ok'):
            result['objects']=[result.pop('object')]
        return result
    seconds=args.get('timeout',60 if action=='wait_for_object_displayed' else 0) or 0
    end=min(scope.deadline,time.monotonic()+seconds)
    criteria={k:v for k,v in args.items() if k in ('name','title','cls','type') and v}
    while True:
        if args.get('scope')=='application':
            roots=scope.roots()
            rows=[o for o in roots.values() if not _code_execution.protected(scope.c,o['key'])]
            for root in list(rows):
                rows.extend(scope.structure(root['key']))
        else:
            key=args.get('root_key') or scope.active()['key']
            rows=scope.structure(key)
        matches=[o for o in rows if _match(o,criteria)]
        if matches or time.monotonic()>=end:
            break
        scope.sleep(min(.25,max(0,end-time.monotonic())))
    if unique and len(matches)!=1:
        U.fail('target_not_found' if not matches else 'ambiguous_target',
               'A binding requires exactly one complete matching object.',match_count=len(matches))
    def public_hint(obj):
        key=obj['key']; owner=scope.observation().owner(key)
        return (not _code_execution.protected(scope.c,key) and
                not any(p in scope.ambiguous for p in U._find_pages.path(key)) and
                (not vars(scope.c).get('_service_guard_installed') or not owner or
                 bool(scope.known.get(owner,{}).get('form_name'))))
    hints=scope.S._element_search.suggestions(rows,criteria,allowed=public_hint) if not matches else {}
    if action=='find_objects':
        return dict(ok=True,objects=matches,**hints)
    if matches:return dict(ok=True,object=matches[0])
    return dict(ok=False,code='object_not_found',error='No matching object was observed.',**hints)


def _wait_window_closed(scope,args,state):
    title=args.get('window_title')
    duration=args.get('timeout',60)
    if title:
        matches=[o for o in state[0].values() if o.get('title')==title and not _code_execution.protected(scope.c,o['key'])]
        if len(matches)>1:
            U.fail('ambiguous_window','Several open windows have the specified title.')
        if not matches:
            if any(o.get('title') is None for o in state[0].values()):
                U.fail('window_state_unavailable','Some open window titles are unavailable.')
            return dict(ok=True,closed_title=title)
        target=matches[0]
    else:
        target=state[1]
        if target is None:
            U.fail('active_window_unavailable','No original active window could be identified.')
        title=target.get('title')
    end=min(scope.deadline,time.monotonic()+duration)
    while True:
        roots=scope.roots()
        current=roots.get(target['key'])
        if current is None:
            scope.closed[target['key']]=target
            scope.S._forget_closed_window(scope.c,target['key'])
            return dict(ok=True,closed_title=title,closed=target['key'])
        if not U.same(current,target):
            U.fail('window_state_unavailable','The original window address was reused.')
        if time.monotonic()+.05>=end:
            return dict(ok=False,code='window_not_closed',error='The original window is still open.',closed_title=None)
        scope.sleep(min(.2,max(0,end-time.monotonic()-.05)))


@dataclass
class Invocation:
    scope: object
    step: Step
    args: dict
    target: object
    index: int
    state: object = None
    result_state: object = None
    protocol_stats: dict | None = None


@contextmanager
def _html_arguments(scope,action,args):
    response=scope.S._html_response
    if action not in response.ACTIONS:
        yield args
        return
    call=response.Call(scope.c,action,args)
    call.paging=call.page_request=False
    call.aliases=scope.request.mode=='id'
    token=response.CURRENT.set(call)
    try:
        with call.bind(args):
            yield call.resolve(args)
    finally:
        response.CURRENT.reset(token)


@contextmanager
def _pinned_dialog_read(call,args):
    scope,action=call.scope,call.step.action
    form=D.known(call.state) if call.state and action in PASSIVE_DIALOG else None
    if form is None:
        yield args
        return
    original=call.state[1]
    def confirm():
        active=scope.active(raw=True)
        if not U.same(active,original) or not U.same(scope.form_of(active),form):
            U.fail('dialog_changed','The originally observed dialog is no longer active.')
    confirm()
    args=dict(args)
    if action in ('find_object','find_objects'):
        args.setdefault('root_key',original['key'])
    elif action=='get_child_objects':
        args.setdefault('key',original['key'])
    yield args
    confirm()


def invoke_bound(R,call,fn):
    scope,step,args=call.scope,call.step,call.args
    action=step.action
    # Use the same registered handlers/logging; only ownership, validated raw
    # arguments and internal result delivery are already established.
    parameter=inspect.signature(fn).parameters.get('timeout')
    timeout=args.get('timeout',parameter.default if parameter else None)
    if not isinstance(timeout,(int,float)):timeout=None
    if action in ('find_object','find_objects') and (step.bind is not None or args.get('visible_only') or args.get('require_unique')):
        timeout=None  # Polling bounds the start of a new search, not its in-flight read.
    if action=='answer_dialog' and timeout==0:timeout=30.
    with scope.budget(timeout),R._form_observation.input_witness(),_html_arguments(scope,action,args) as args, _pinned_dialog_read(call,args) as args:
        if args.get('key') and args.get('handle'):
            R._element_observation.witness_original(R,args['key'],args['handle'],scope.step_lineages.get(args['key'],()))
        if args.get('root_key') and scope.witness.root_handle:
            R._element_observation.witness_original(R,args['root_key'],scope.witness.root_handle,scope.step_lineages.get(args['root_key'],()))
        if R._element_observation.enhanced(action,args) and action=='read_fields':
            for entry in args.get('targets',()):
                R._element_observation.witness_original(R,entry['key'],entry['handle'],scope.step_lineages.get(entry['key'],()))
        if action in _checks.ACTIONS:
            validated=_checks.validate(action,args,'off')
            if action=='check_objects' and scope.witness.root_handle:
                validated['_root_handle']=scope.witness.root_handle
            return _checks.run(R,action,validated,resolved=True)
        if action=='answer_dialog':
            observed=D.known(call.state)
            target=call.target or (scope.live({'key':args['key'],'handle':args.get('handle')}) if args.get('key') else None)
            if observed is not None and target is None:target=call.state[1]
            return D.answer(scope,args,target=target,chain=True,expected_form=observed)
        if action=='close_window':
            result,call.result_state=W.close_one(scope,args)
            return result
        if action=='close_windows':
            return W.run(scope,args,mode='off')
        if action=='close_function_panel':
            return R._command_interface.close_function_panel(scope,args,mode='off')
        if step.encoded is not None:
            return F.run(scope,action,args,step.encoded)
        if action in ('find_object','find_objects','wait_for_object_displayed'):
            return _strict_find(scope,action,args,unique=step.bind is not None)
        if action=='get_child_objects':
            key=args.get('key')
            if args.get('scope')=='application':
                return dict(ok=True,parent=None,children=[o for o in scope.roots().values() if not _code_execution.protected(scope.c,o['key'])])
            key=key or scope.active()['key']
            return dict(ok=True,parent=key,children=scope.structure(key,recursive=False))
        if action=='get_active_window':
            active=scope.active()
            if call.state and D.known(call.state) and not U.same(active,call.state[1]):
                U.fail('dialog_changed','The originally observed dialog is no longer active.')
            return dict(ok=True,**active,addressable=True)
        if action=='wait_for_closing':
            return _wait_window_closed(scope,args,call.state)
        if action=='get_context':
            context_args = dict(args)
            context_args.pop('include_protocol_stats', None)
            return R._form_context.run_stateless(R, **context_args)
        inner=R._row_navigation.admitted(R,action,args) if R._row_navigation.multi(action,args) else nullcontext()
        with inner,R._html_dom.readiness_phase(action,args):
            bound=inspect.signature(fn).bind(**args);bound.apply_defaults()

            def invoke():
                result=fn(*bound.args,**bound.kwargs)
                if action=='input_text' and args.get('finish',True) is False and result.get('ok'):
                    # Preserve the original proof of the unfinished editor
                    # before reading any optional action diagnostics.
                    try:
                        obj=scope.live({'key':args['key'],'handle':args['handle']})
                        actual=scope.observation().text(obj,'edit_text')
                        result['buffer_matches']=actual==args['text']
                    except Exception:
                        result['buffer_matches']=None
                return result

            return R._action_observation.run(R, scope.c, action, bound.arguments, invoke, invocation=call)


def _dialog_read_allowed(action,args,state):
    if action=='answer_dialog':return True
    if action not in PASSIVE_DIALOG:return False
    key=state[1]['key']
    root=args.get('root_key') or args.get('key')
    if args.get('scope')=='application' or root and root!=key and not root.startswith(key+'.'):
        return False
    if action=='check_window':
        return args.get('window_state','active') in ('open','active') and (root==key or root is None)
    return True


def _dialog_target_allowed(scope,step,bindings,state):
    """Reject forbidden actions and foreign roots before any target traversal."""
    if step.action!='answer_dialog' and step.action not in PASSIVE_DIALOG:
        return False
    if step.action!='answer_dialog' and step.args.get('scope')=='application':
        return False
    dialog=state[1]['key']
    def within(address):
        key=_bound_addr(scope,address,bindings)['key']
        return key==dialog or key.startswith(dialog+'.')
    if step.target:
        if any(k in step.target for k in ('ref','key','binding')):
            if not within(step.target):return False
        elif 'root' in step.target and not within(step.target['root']):
            return False
    for public,internal in slots(scope.S,step.action,scope.request.mode).items():
        if step.args.get(public):
            address={'ref' if scope.request.mode=='id' else 'key':step.args[public]}
            if internal=='key' and scope.request.mode!='id' and step.args.get('handle'):
                address['handle']=step.args['handle']
            if not within(address):return False
    if step.action=='check_window' and step.args.get('window_state','active') not in ('active','open'):
        return False
    return True


def _expected(scope,expect,bindings,state):
    active=state[1]
    if active is None:return False
    if any(k in expect for k in ('ref','key','binding')):
        v={k:value for k,value in expect.items() if k!='timeout'}
        target=_bound_addr(scope,v,bindings)
        return active['key']==target['key'] and (target.get('handle') is None or active.get('handle')==target['handle'])
    if 'window_class' in expect and active['class']!=expect['window_class']:return False
    if 'window_title' in expect and M.match_text(expect['window_title'],active.get('title')) is not True:return False
    if 'form_name' in expect:
        form=state[2].get(active['key']) or scope.form_of(active)
        if M.match_text(expect['form_name'],form.get('form_name') if form else None) is not True:return False
    return True


def _owned_type(scope,state,step=None):
    """Recognize only the existing, source-owned standard TypeTree."""
    session=getattr(scope.c,'_selection_type_session',None)
    if not session or not state[1] or state[1]['key']!=session['window']:
        return None
    if step is not None:
        if step.action!='select_value' or step.args.get('search_in_choice') is not True:
            U.fail('choice_type_pending','Finish or explicitly cancel the existing value type choice before this step.')
        intent=session.get('search_intent')
        if intent is not None and scope.S._value_selection.search_intent(step.args)!=intent:
            U.fail('choice_intent_changed','Repeat the original search selection when continuing the type choice.')
    form=state[2].get(session['window'])
    if (not form or form.get('class')!='UnmanagedForm' or form.get('form_name') is not None
            or scope.S._collection_parent(session['tree']['key'])!=form['key']):
        U.fail('choice_type_unavailable','The owned standard type dialog changed.')
    source=session['source']
    selector=scope.S._value_selection.EnhancedSelector(scope.S,scope.c,**P.address(source),max_rows=500)
    selector.resume(session)
    return session


def _sequence_known(state,owned_type=None):
    if owned_type is not None:
        # This placeholder is private to classification. Never publish it as
        # a real form name or let it relax another unknown native window.
        roots,active,forms=state
        key=owned_type['window']
        if active and active['key']==key and key in forms:
            return D.known((roots,active,{**forms,key:{**forms[key],'form_name':'OwnedValueTypeDialog'}}))
    return D.known(state)


def _wait_after(scope,expect,bindings,state,transition=None,owned_type=None):
    end=min(scope.deadline,time.monotonic()+expect['timeout']) if expect is not None else time.monotonic()
    while True:
        matched=expect is None or _expected(scope,expect,bindings,state)
        changed=transition(state,matched) if transition is not None else None
        if changed:return state,matched,changed
        if matched:return state,True,None
        if _sequence_known(state,owned_type) or time.monotonic()+.05>=end:return state,False,None
        scope.sleep(min(.25,max(0,end-time.monotonic())))
        state=scope.windows(all_forms=True)


def _root_changes(scope,before,after,action,expect,result,*,dialog_answered=None,closed_target=None,
                  type_opened=None,type_closed=None):
    changes=scope.changes(before,after)
    allowed_closed=set()
    allowed_open=set()
    if action in ('close_window','wait_for_closing'):
        if result.get('closed'):allowed_closed.add(result['closed'])
    if action=='close_windows':
        allowed_closed.update(item['window']['key'] for item in result.get('closed',[]) if item.get('closed'))
    if dialog_answered:allowed_closed.add(dialog_answered)
    if closed_target:allowed_closed.add(closed_target)
    if type_closed:
        if result.get('type_verified') is not True or not after[1] or after[1]['key']!=type_closed['origin'] or type_closed['window'] in after[0]:
            return changes or {'type_return_unconfirmed':True}
        allowed_closed.add(type_closed['window'])
    if type_opened:allowed_open.add(type_opened['window'])
    known=_sequence_known(after,type_opened)
    if known and after[1]:allowed_open.add(after[1]['key'])
    if expect and after[1]:allowed_open.add(after[1]['key'])
    if any(o['key'] not in allowed_closed for o in changes.get('closed',[])) or any(o['key'] not in allowed_open for o in changes.get('opened',[])):
        return changes
    return None


def _receipt(result):
    fields=('code','error','target','committed','input_status','edit_finished','buffer_matches','sent','request_id',
            'selection_cleared','cleanup_error','selection_cleanup_error','verified','final_verified','matched','complete',
            'steps_executed','prepared_count','preparation_uncertain','clear_confirmed','failed_index',
            'close_request_accepted','closed_count','remaining_count','answered','dialog_closed',
            'selection_sent','outcome_unknown','changes_started','stage','dialog_answered','deletion_status',
            'panel_closed','action_sent','data_outcome','selected_count','boundary_reached','selection_started',
            'diagnostics_connection_unavailable',
            'last_confirmed_selected_count','checked','changed','opened','submitted','clear_verified')
    return {k:result[k] for k in fields if k in result}


def _unconfirmed(action,args,result):
    if result.get('outcome_unknown') or result.get('preparation_uncertain') or result.get('cleanup_error') or result.get('selection_cleanup_error') or result.get('unsettled_native_action'):
        return True
    if action in ('read_rows','find_rows','search') and result.get('selection_cleared') is False:return True
    if action=='input_text' and result.get('ok'):
        if args.get('finish',True):
            return result.get('committed') is not True and result.get('verification')!='numeric_equivalent'
        return result.get('buffer_matches') is not True
    if result.get('ok') and (result.get('verified') is False or result.get('final_verified') is False):
        return True
    if result.get('code') in ('value_verification_inconclusive','value_verification_failed','close_unverified',
                             'dialog_close_unverified','dialog_not_closed'):
        return True
    if action in ('send_keys','send_html_keys') and result.get('sent') is not True:return True
    if action=='set_check' and args.get('checked') is not None and result.get('ok') and result.get('verified') is not True:return True
    if action=='select_rows' and result.get('ok') and result.get('complete') is not True:return True
    return False


def _bind(scope,step,result,bindings):
    if step.bind is None:return
    if step.action=='get_active_window':obj=result
    elif step.action=='find_objects':obj=result['objects'][0]
    else:obj=result['object']
    bindings[step.bind]=scope.pin_address(obj)


def _minor_version(scope, step, bindings):
    R=scope.S
    action,args=step.action,step.args
    if action=='clear_list_search' and args.get('search_field') is not None:
        problem=R._minor_ui.version_error(R,scope.c,action,args,published=True)
        return dict(problem,**R._list_settings.SELECTIVE_NOT_SUBMITTED) if problem else None
    if R._minor_ui.new_selection(action,args):
        return R._minor_ui.version_error(R,scope.c,action,args,published=True)
    if action not in ('set_check','select_rows','set_list_settings','execute_choice_from_menu','get_report_settings','set_report_settings','expand','collapse'):
        return None
    target=step.target or {}
    addr=None
    if 'binding' in target:
        addr=bindings.get(target['binding'])  # only initial, already known bindings
    elif any(k in target for k in ('key','ref')):
        addr=scope.resolve(target,scope.request.mode)
    else:
        raw={k:args[k] for k in ('key','handle','ref') if args.get(k) is not None}
        if raw:addr=scope.resolve(raw,scope.request.mode)
    key=addr['key'] if addr else None
    kind=target.get('type')
    if not key and action in ('expand','collapse'):
        kind=target.get('cls')
    if action=='execute_choice_from_menu' and key and R._key_class(key)=='EditField' and addr.get('handle'):
        current=scope.lookup(key)
        if current and current.get('handle')==addr['handle']:
            kind=current.get('type')
    context=bool(action=='execute_choice_from_menu' and R._minor_ui.multiline(args.get('index')) and
                 (key and R._key_class(key) in ('Group','Decoration','Table','Additional','ContextMenu') or
                  key and R._key_class(key)=='EditField' and kind is not None and kind!='SpreadsheetDocumentField' or
                  target.get('cls') in ('Group','Decoration','Table','Additional','ContextMenu') or
                  target.get('cls')=='EditField' and kind is not None and kind!='SpreadsheetDocumentField'))
    return R._minor_ui.version_error(R,scope.c,action,args,key=key,kind=kind,context=context,published=True)

def run(scope,plan):
    if any(scope.S._minor_ui.new_selection(step.action,step.args) for step in plan.steps):
        from _selection_proof import clean_lists_scope
        with clean_lists_scope(scope):
            return _run(scope,plan)
    return _run(scope,plan)


def _run(scope,plan):
    R,c=scope.S,scope.c
    bindings={name:scope.resolve(value,scope.request.mode) for name,value in plan.bindings.items()}
    records=[];results_size=0;state=None;owner=None;pending_close=None
    failure=None;stop_index=None;next_step=None;status='completed'
    def stop(code,message,index,*,kind='paused',resume=True,**details):
        nonlocal failure,stop_index,status,next_step
        failure=dict(ok=False,code=code,error=message,**details)
        stop_index=index;status=kind;next_step=index if resume and pending_close is None else None
    # All statically knowable version/capability failures precede the first UI mutation.
    try:
        for i,step in enumerate(plan.steps):
            name='tc_'+step.action
            version_problem=_minor_version(scope,step,bindings)
            if version_problem:
                raise U.Failure(version_problem['code'],version_problem['error'],step_index=i,
                                **{k:v for k,v in version_problem.items() if k not in ('ok','code','error')})
            minimum=R.TOOL_MIN_VERSION.get(name)
            version=R._conn_ver(c)
            if R._execution.get() is None and R._TARGET and R._vt(minimum)>R._vt(R._TARGET):
                version=R._TARGET
            required=[]
            if step.action=='delete_rows' and (step.args.get('scope')=='selected' or step.args.get('unmark')):
                required.append(R.G.GET_SELECTED_ROWS)
            if step.action=='check_cells' and any(R._document_span(cell.get('address')) for cell in step.args.get('cells',[])):
                required.append(R.G.INCLUDED_IN_MERGED_AREA)
            if step.action in ('read_document','find_text') and step.args.get('area') is not None:
                required.append(R.G.INCLUDED_IN_MERGED_AREA)
            for guid in required:
                v=R.GUID_MIN_VERSION.get(guid)
                if R._vt(v)>R._vt(minimum):minimum=v
            if R._vt(version) and R._vt(minimum)>R._vt(version):
                err=R._version_refusal(name,minimum,version)
                raise U.Failure(err['code'],err['error'],available_since=minimum,connected_version=version,step_index=i)
            if step.action in HTML_ACTIONS:
                service=vars(c).get('_testpilot_service') or {}
                features=set(service.get('capabilities',()))
                options={**step.args,'action':R._html_dom._PUBLIC_ACTION.get(step.action)}
                if options.get('visible_only') or options.get('ready_timeout'):options['strict_target']=True
                if options.get('ready_timeout'):options['ready_ms']=1
                needed={'html_dom',R._html_dom.ACTION_FEATURE.get(step.action,'html_dom')}|R._html_dom.required_features(options)
                if needed-features:
                    U.fail('helper_not_ready' if not service else 'helper_version_mismatch',
                           'The selected HTML step requires the corresponding connected helper capabilities.',
                           step_index=i,missing_capabilities=sorted(needed-features))
                # Aliases already returned to the caller are literal
                # addresses too; reject expired ones before the first effect.
                if step.action in R._html_response.ACTIONS:
                    with _html_arguments(scope,step.action,step.args):
                        pass
            if step.encoded is not None and not step.args.get('append') and not R._guid_available(c,R.G.CLEAR_FILE_DIALOG_RESULT):
                U.fail('unsupported_platform_version','Replacing file-dialog answers requires ClearFileDialogResult.',step_index=i)
        state=scope.windows(all_forms=True)
        initial_type=_owned_type(scope,state,plan.steps[0]) if plan.steps else None
        if not _sequence_known(state,initial_type):owner=state[0].get(initial_type['origin']) if initial_type else state[1]
    except Exception as exc:
        error=U.result_error(exc)
        out=dict(ok=False,status='failed',complete=False,total_steps=len(plan.steps),completed_steps=0,
                 stopped_at=error.get('step_index',0),next_step=None,**{k:v for k,v in error.items() if k!='ok'})
        if error.get('submitted') is False and 'step_index' in error:
            out['step_receipts']=[dict(index=error['step_index'],action='clear_list_search',submitted=False,clear_verified=None)]
        return out
    control_receipts=[]
    for index,step in enumerate(plan.steps):
        action=step.action
        record=dict(index=index,action=action,state='not_started')
        accepted=False
        invoke=None
        records.append(record)
        try:
            scope.start_step(action,step.args)
            before=scope.windows(all_forms=True)
            type_before=_owned_type(scope,before,step)
            dialog_form=_sequence_known(before,type_before)
            # A delayed question can arrive between two steps. No other
            # unexpected root/active transition authorizes a mutation.
            changed=scope.changes(state,before)
            delayed=dialog_form and not changed.get('closed') and len(changed.get('opened',[]))==1 and U.same(changed['opened'][0],before[1])
            if changed and not delayed:
                stop('window_changed','The window state changed between steps.',index,window_changes=changed);state=before;break
            state=before
            scope.start_window=before[1]
            if dialog_form and not _dialog_target_allowed(scope,step,bindings,before):
                stop('unexpected_dialog','The active dialog must be answered explicitly.',index,dialog=D.public(D.read(scope,before)));break
            args,target=resolved_args(scope,step,bindings,before)
            if type_before and (args.get('key'),args.get('handle'))!=(type_before['source']['key'],type_before['source']['handle']):
                U.fail('choice_type_pending','The addressed field is not the source of the owned type dialog.')
            if dialog_form and not _dialog_read_allowed(action,args,before):
                stop('unexpected_dialog','The active dialog must be answered explicitly.',index,dialog=D.public(D.read(scope,before)));break
            if dialog_form and action=='check_window':
                args.setdefault('key',before[1]['key']);args.setdefault('handle',before[1].get('handle'))
            # Close-group nested lists have their own address slots.
            if action=='close_windows':
                for name in ('windows','exclude'):
                    if args.get(name) is not None:args[name]=[scope.resolve(a,scope.request.mode) for a in args[name]]
            if action=='close_function_panel' and 'key' in args:
                args.pop('handle',None)
            if action=='answer_dialog':
                D.validate(args,'off',chain=True)
            scope.step_args=args
            invoke=Invocation(scope,step,args,target,index,state=before)
            token=U.BOUND.set(invoke)
            try:
                with U.recording(scope,action):
                    result=R._dispatch_connected_action(R._ACTIONS[ALLOWED[action]],ALLOWED[action],dict(action=action,**args))
            finally:
                U.BOUND.reset(token)
            if vars(c).get('_service_pending'):
                scope.own_helper=scope.helper_origin=None
                scope.unknown=True
            if not isinstance(result,dict):
                result=dict(ok=False,code='invalid_step_result',error='The action returned no structured result.')
            record['receipt']=_receipt(result)
            if args.get('observe_changes'):
                record['receipt']['ok'] = result.get('ok')
            if action in ('expand','collapse') and 'opened' in result:
                receipt=dict(index=index,action=action,opened=result['opened'],changed=result['changed'])
                if 'submitted' in result:receipt['submitted']=result['submitted']
                control_receipts.append(receipt)
            elif action=='clear_list_search' and args.get('search_field') is not None and 'submitted' in result:
                control_receipts.append(dict(index=index,action=action,submitted=result['submitted'],
                                             clear_verified=result.get('clear_verified')))
            accepted=result.get('ok') is True or result.get('close_request_accepted') is True
            try:
                size=len(json.dumps(result,ensure_ascii=False,allow_nan=False).encode('utf8'))
            except (ValueError,UnicodeError,TypeError):
                size=4*1024*1024+1
            if plan.mode=='full' and results_size+size<=4*1024*1024:
                record['result']=result;results_size+=size
            elif plan.mode=='full':
                record.update(result_omitted=True,omission_reason='response_limit')
            if args.get('observe_changes') and 'diagnostics' in result and 'result' not in record:
                details = result['diagnostics']
                try:
                    detail_size = len(json.dumps(details, ensure_ascii=False, allow_nan=False).encode('utf8'))
                except (ValueError, UnicodeError, TypeError):
                    detail_size = 4*1024*1024+1
                if results_size+detail_size<=4*1024*1024:
                    results_size += detail_size
                else:
                    details = R._action_observation.summary(details)
                control_receipts.append(dict(index=index, action=action, ok=result.get('ok'), diagnostics=details))
            if scope.unknown or scope.pair is not None or _unconfirmed(action,args,result):
                record['state']='effect_unknown'
                stop(result.get('code','ui_effect_unknown'),result.get('error','The step effect could not be confirmed.'),index,kind='uncertain',resume=False)
                break
            if result.get('diagnostics_connection_unavailable'):
                record['state'] = ('awaiting_condition' if accepted else
                                   'not_started' if result.get('changes_started') is False else 'failed')
                code = ('connection_reconnect_required'
                        if c.s is None or c._pending_uncertain or c._interrupted else 'connection_reply_pending')
                stop(code, 'The diagnostics reply is unresolved. Inspect the connection before continuing.', index, resume=False)
                break
            # A Close accepted with a still-open question is the only
            # explicitly deferred action contract.
            if result.get('ok') is not True:
                state=invoke.result_state or scope.windows(all_forms=True)
                if (action=='close_window' and result.get('close_request_accepted') and result.get('code')=='window_not_closed'
                        and D.known(state) and not _root_changes(scope,before,state,action,None,result)):
                    pending_close=(record,result['target'],step.after)
                    record['state']='pending_close'
                    later=[s.action for s in plan.steps[index+1:]]
                    first_nonpassive=next((a for a in later if a not in PASSIVE_DIALOG),None)
                    if first_nonpassive=='answer_dialog':
                        continue
                    stop('unexpected_dialog','The accepted Close is waiting for an explicit answer.',index,resume=False,
                         dialog=D.public(D.read(scope,state)));break
                record['state']='failed'
                stop(result.get('code','step_failed'),result.get('error','A step failed.'),index,kind='failed',resume=False)
                break
            _bind(scope,step,result,bindings)
            previous_dialog=before[1]['key'] if dialog_form and action=='answer_dialog' else None
            closed_target=pending_close[1] if pending_close and action=='answer_dialog' else None
            after=invoke.result_state or scope.windows(all_forms=True)
            type_after=_owned_type(scope,after) if action=='get_value_types' and result.get('dialog_open') is True and result.get('complete') is True else None
            def transition(observed,matched):
                return _root_changes(scope,before,observed,action,step.after if matched else None,result,
                                     dialog_answered=previous_dialog,closed_target=closed_target,
                                     type_opened=type_after,type_closed=type_before)
            after,matched,changed=_wait_after(scope,step.after,bindings,after,transition,type_after)
            state=after
            dialog_after=_sequence_known(after,type_after)
            if pending_close and action=='answer_dialog':
                previous,key,expected=pending_close
                if key not in after[0]:
                    scope.closed[key]=scope.known.get(key,{'key':key})
                    R._forget_closed_window(c,key)
                    def close_transition(observed,matched):
                        return _root_changes(scope,before,observed,action,expected if matched else None,result,
                                             dialog_answered=previous_dialog,closed_target=key)
                    if changed:
                        close_matched=expected is None
                    else:
                        after,close_matched,changed=_wait_after(scope,expected,bindings,after,close_transition)
                    state=after
                    previous['state']='completed' if close_matched else 'awaiting_condition'
                    pending_close=None
                    if not close_matched:
                        record['state']='completed'
                        stop('window_expectation_unmet','The closed window transition was not confirmed.',previous['index'],resume=False);break
                elif not dialog_after:
                    previous['state']='failed';pending_close=None
                    record['state']='completed'
                    stop('window_not_closed','The dialog closed but the original window remains open.',previous['index'],kind='failed',resume=False);break
            if changed and not matched:
                record['state']='awaiting_condition'
                stop('window_changed','An unexpected window transition occurred before the expected state.',index,resume=False,window_changes=changed);break
            if not matched:
                record['state']='awaiting_condition'
                stop('window_expectation_unmet','The action returned but after_window was not confirmed.',index,resume=False);break
            if changed:
                record['state']='completed'
                stop('window_changed','Unexpected root windows changed during the step.',index+1,window_changes=changed);break
            record['state']='completed'
            if dialog_after:
                if index+1==len(plan.steps):
                    stop('unexpected_dialog','A dialog remains open.',index+1,dialog=D.public(D.read(scope,after)));break
                continue
            if dialog_form and action=='answer_dialog':
                return_expected=step.after is not None or owner is not None and U.same(owner,after[1])
                if index+1<len(plan.steps) and not return_expected:
                    stop('window_changed','Specify the expected working window after answering the dialog.',index+1);break
            elif not U.same(before[1],after[1]) and step.after is None:
                natural_close=(action in ('close_windows','close_window') and index+1==len(plan.steps) or
                               type_before is not None and after[1] and after[1]['key']==type_before['origin'] or
                               type_after is not None)
                if not natural_close:
                    stop('window_changed','The active work window changed; specify after_window before dependent steps.',index+1);break
            owner=after[1]
        except Exception as exc:
            error=U.result_error(exc)
            record['receipt']={**record.get('receipt',{}),**_receipt(error)}
            record['state']='effect_unknown' if scope.unknown or scope.pair else 'awaiting_condition' if accepted else 'failed' if scope.sent else 'not_started'
            stop(error.get('code','step_failed'),error.get('error','Step failed.'),index,
                 kind='uncertain' if record['state']=='effect_unknown' else 'failed',resume=not scope.sent)
            break
        finally:
            if invoke is not None and invoke.protocol_stats is not None:
                record.setdefault('receipt', {})['protocol_stats'] = invoke.protocol_stats
                control_receipts.append(dict(index=index, action=action, protocol_stats=invoke.protocol_stats))
    if pending_close is not None:
        if failure is None:stop('window_not_closed','The accepted Close remains unresolved.',pending_close[0]['index'],resume=False)
        next_step=None
        stop_index=pending_close[0]['index']
    completed=sum(row['state']=='completed' for row in records)
    out=dict(ok=failure is None and completed==len(plan.steps),status=status,complete=failure is None and completed==len(plan.steps),
             total_steps=len(plan.steps),completed_steps=completed,stopped_at=stop_index,
             next_step=next_step,result_mode=plan.mode,bindings=bindings)
    if state is not None:out['active_window']=state[1]
    if control_receipts:out['step_receipts']=control_receipts
    if failure:
        out.update(failure)
        if stop_index is not None and stop_index<len(records):
            row=records[stop_index]
            out['stopped_step']={k:v for k,v in row.items() if k!='result'}
        out['completed_indices']=[r['index'] for r in records if r['state']=='completed']
    if plan.mode=='full':out['steps']=records
    return out
