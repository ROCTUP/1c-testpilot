"""Optional post-action observations; never change the outcome of the action itself."""
from contextlib import nullcontext
import math
import time
import tc1c


FAILURE_ACTIONS = frozenset({
    'click', 'activate', 'input_text', 'clear', 'choose_from_drop_list',
    'execute_choice_from_choice_list', 'set_cell_text', 'table_add_row', 'change_row',
    'end_edit_row', 'set_check', 'set_row_values',
})


def failure(S, c, key, handle, result, *, action=None):
    """Bounded observations after an interaction refusal, with no retry or focus change."""
    if (not c or not key or result.get('ok') is not False or
            getattr(c, '_pending', 0) or getattr(c, '_pending_uncertain', False) or
            getattr(c, '_interrupted', False) or vars(c).get('_ui_action_unsettled') or
            getattr(c, '_failure_diagnostic_busy', False) or
            not S._guid_available(c, S.G.GET_ACTIVE_WINDOW)):
        return result
    if result.get('status_code') not in (9, 10, 11, 12) and result.get('code') not in {
        'column_not_current', 'row_edit_interrupted', 'input_pending', 'row_edit_pending',
        'value_not_confirmed', 'final_values_not_confirmed', 'inactive_page',
        'row_edit_refused', 'column_focus_redirected', 'edit_state_unavailable',
    }:
        return result
    if 'failure_context' in result:
        return result
    if result.get('code') == 'readonly':
        return result  # The original handler has already confirmed the precise cause.
    from _action_observation import current
    observation = current(c, action, key)
    comparison = observation if observation is not None and 'messages' in observation.modes else None
    out = dict(complete=True, errors=[])
    track = getattr(c, '_track', None)
    from _element_observation import ReadBudget, observing
    budget = ReadBudget(c, 2, 24)
    deadline = time.monotonic() + 2
    reads = 0

    def read(label, fn, *args, **kwargs):
        nonlocal reads
        if comparison is not None:
            comparison.guard()
        if reads >= 24 or time.monotonic() >= deadline:
            raise RuntimeError('The diagnostic read budget was reached.')
        reads += 1
        r = fn(*args, **kwargs)
        if isinstance(r, dict) and r.get('ok') is False:
            out['errors'].append(dict(property=label, code=r.get('code', 'value_unavailable')))
            out['complete'] = False
        return r

    def obj(k):
        return read('object', S._ref_live_object, c, k)

    def flags(o):
        data = {k: o.get(k) for k in ('key', 'handle', 'name', 'title', 'type')}
        for prop, fn, guid in (('visible', S.tc_is_visible, S.G.CURRENT_VISIBLE),
                               ('enabled', S.tc_is_enabled, S.G.CURRENT_ENABLE)):
            if S._guid_available(c, guid):
                data[prop] = read(prop, fn, o['key'], o.get('handle')).get(prop)
                if type(data[prop]) is not bool:
                    out['complete'] = False
                    out['errors'].append(dict(property=prop, code='value_unavailable'))
        return data

    try:
        from _checks import pending
        pending(c)
    except Exception:
        return result
    token = tc1c.READ_BUDGETS.set((*tc1c.READ_BUDGETS.get(), budget.sending))
    try:
        c._track = None
        c._failure_diagnostic_busy = True
        target = obj(key)
        if not target or (handle and (target.get('handle') or '').lower() != handle.lower()):
            out.update(complete=False, code='target_unavailable')
            return dict(result, failure_context=out)
        out['target'] = flags(target)
        if action is not None and result.get('status_code') in (9, 10, 11, 12):
            prop = 'readonly' if result.get('status_code') == 10 and action in (
                'input_text', 'clear', 'set_check', 'set_cell_text', 'change_row', 'set_row_values') else 'enabled'
            try:
                with observing(S, c, action+'_diagnostics', budget=budget) as obs:
                    verified = obs.lookup(key, handle)
                    state = obs.state(verified, prop)
                    if state.reason:
                        obs.verify()
                        out['element_state'] = state.result(prop)
            except Exception:
                # Optional extra state must not replace the original outcome.
                # If the connection was lost, the next read is not permitted.
                pending(c)
        form_key = S._batches.owner(S, key)
        if comparison is None:
            window, window_handle = read('window', S._window, c), None
        else:
            window, window_handle = read('window', comparison.active_window)
        if not form_key or window.get('key') != S._collection_parent(form_key):
            out.update(complete=False, code='active_window_changed', window=window)
            return dict(result, failure_context=out)
        if (S._guid_available(c, S.G.GET_USER_MESSAGE_TEXTS) and 'messages' not in result):
            try:
                if comparison is None:
                    reply = read('messages', c.send_cmd, S.G.GET_USER_MESSAGE_TEXTS, window['key'],
                                 kind='read', middle=S.RC)
                    parsed = S._user_messages_result(reply)
                    messages = parsed.get('messages') if parsed.get('ok') else None
                else:
                    messages = read('messages', comparison.read_messages, window['key'])
                    comparison.failure_panel = window['key'], window_handle, messages
                out.update(messages=messages, messages_scope='window', messages_may_precede_action=True)
            except S.tc1c.OperationError as exc:
                if comparison is not None and exc.status == 17 and exc.correlated:
                    comparison.failure_panel = window['key'], window_handle, None
                out.update(messages=None, messages_code=exc.code)
            except Exception as exc:
                out.update(messages=None, complete=False)
                out['errors'].append(dict(property='messages', error=str(exc)))
                if getattr(c, '_pending', 0):
                    return dict(result, failure_context=out)
        form = obj(form_key)
        focus = read('focus', S.tc_get_current_element, form_key, form.get('handle')).get('item', []) if form else []
        focused = focus[0] if len(focus) == 1 else None
        table_key = key if S._key_class(key) == 'Table' else S._table_owner(key)
        if table_key:
            table = target if table_key == key else obj(table_key)
            if table:
                mode = read('editing', S.tc_current_mode_is_edit, table_key, table.get('handle')).get('edit_mode')
                if type(mode) is not bool:
                    out['complete'] = False
                    out['errors'].append(dict(property='editing', code='value_unavailable'))
                items = read('current_column', S.tc_get_current_item, table_key, table.get('handle')).get('item', [])
                column = items[0] if len(items) == 1 else None
                out['table'] = dict(key=table_key, handle=table.get('handle'), editing=mode,
                                    current_column=column)
                if focused and (focused.get('key') == table_key or S._table_owner(focused.get('key', '')) == table_key):
                    focused = column if mode is True else None
        if focused:
            focused = obj(focused['key'])
        if focused and focused.get('type') == 'InputField':
            out['focused_element'] = focused
            if S._guid_available(c, S.G.DROP_LIST_IS_OPEN):
                opened = read('drop_list_open', S.tc_drop_list_is_open, focused['key'], focused.get('handle')).get('open')
                out['drop_list_open'] = opened
                if opened is True and S._guid_available(c, S.G.GET_CHOICE_LIST):
                    choices = read('choices', S.tc_get_choice_list, focused['key'], focused.get('handle'))
                    if choices.get('status') == 'ok':
                        items = choices.get('items', [])
                        out['choices'] = [dict(index=i, text=x['text']) for i, x in enumerate(items[:100])]
                        out['choices_truncated'] = len(items) > 100
                    else:
                        out['complete'] = False
        parent = S._collection_parent(key)
        ancestors = []
        while parent and S._key_class(parent) != 'ManagedForm':
            if S._key_class(parent) == 'Group':
                group = obj(parent)
                if group:
                    ancestors.append(flags(group))
            parent = S._collection_parent(parent)
        if ancestors:
            out['ancestors'] = ancestors
        # CurrentOpened is intentionally not used to infer a collapsed parent:
        # supported platform builds have been observed to return inverted values.
        current = read('window', S._window, c)
        if current.get('key') != window.get('key'):
            out.update(complete=False, code='active_window_changed', window=current)
            if 'messages' in out:
                out.update(messages=None, messages_code='active_window_changed')
    except Exception as exc:
        out['complete'] = False
        out['errors'].append(dict(property='context', error=str(exc)))
    finally:
        c._track = track
        c._failure_diagnostic_busy = False
        tc1c.READ_BUDGETS.reset(token)
    return dict(result, failure_context=out)


def type_recommendation(S, c, action, key, handle, result):
    """Calendar refusals can occur before the usual failure-context path."""
    from _element_actions import CALENDAR_ACTIONS, recommendation
    if (action not in CALENDAR_ACTIONS or not c or not key or
            result.get('code') != 'unsupported_element_type' or result.get('suggested_action')):
        return result
    from _element_observation import observing, ReadBudget
    try:
        with observing(S, c, action+'_diagnostics', budget=ReadBudget(c, 2, 24)) as obs:
            obj = obs.lookup(key, handle)
            obs.verify()
            return recommendation(S, c, action, result, obj)
    except Exception:
        return result


def choice_window(S, c, key):
    """Read back a choice's window without turning an accepted choice into a failure."""
    observation = collect(S, c, enabled=False)
    window = observation.get('window', {})
    form = S._batches.owner(S, key)
    if window.get('ok') and form and window.get('key') == S._collection_parent(form):
        return {}
    return dict(window=window, window_changed=True if window.get('key') else None)


def validate(enabled, wait, stop_on_unmodified):
    if type(enabled) is not bool:
        return 'diagnostics must be a boolean.'
    if type(stop_on_unmodified) is not bool:
        return 'diagnostics_stop_on_unmodified must be a boolean.'
    if type(wait) not in (int, float) or not math.isfinite(wait) or not 0 <= wait <= 60:
        return 'diagnostics_wait must be a number from 0 to 60 seconds.'
    return None


def _live_form(S, c, key):
    try:
        return S._ref_live_object(c, key)
    except (S.tc1c.OperationError, TimeoutError):
        return None


def _modified(S, form):
    try:
        return S.tc_current_modified(form['key'], form['handle']).get('modified')
    except TimeoutError:
        # send_cmd checks the socket and drains any late reply before the next request.
        return None


def modified_form(S, c, target, *, comparison=None):
    key = S._batches.owner(S, target)
    if not key or not S._guid_available(c, S.G.CURRENT_MODIFIED):
        return None
    track = getattr(c, '_track', None)
    try:
        c._track = None
        with (comparison.passive() if comparison is not None else nullcontext()):
            form = _live_form(S, c, key)
            if form and form.get('handle') and _modified(S, form) is True:
                return form
    except (OSError, RuntimeError):
        if comparison is None:
            raise
    finally:
        c._track = track
    return None


def _dialog(S, c, window, check):
    """Read only a recognized native dialog, without remembering its children."""
    key = window.get('key')
    if not window.get('ok') or not key or not S._guid_available(c, S.G.GET_CHILD_OBJECTS):
        return None

    def root():
        check()
        reply = S._read_children(c, key)
        if not reply.get('ok'):
            return None
        forms = [o for o in S._coll(reply, key, remember=False) if o.get('class') == 'ManagedForm']
        if len(forms) == 1 and forms[0].get('form_name') in ('MessageBox', 'ErrorWindow'):
            return forms[0]
        return None

    try:
        form = root()
        if form is None:
            return None
        warning = form['form_name'] == 'MessageBox'
        name = 'Message' if warning else 'ErrorInfo'
        text = None
        try:
            check()
            reply = c.send_cmd(S.G.GET_CHILD_OBJECTS, form['key'], kind='read', middle=S.FIND_MIDDLE)
            if reply.get('ok'):
                items = S._coll(reply, form['key'], remember=False)
                matches = [o for o in items if o.get('class') == 'Decoration' and o.get('name') == name
                           and (o.get('key') or '').startswith(form['key'] + '.')] if len(items) <= 256 else []
                text = matches[0].get('title') if len(matches) == 1 else None
        except S.tc1c.OperationError:
            pass  # The form can be confirmed even when its text is unreadable.
        if not isinstance(text, str) or not text or text == name:
            text = None
        # Verify the form and the current window again before attributing its text.
        live = root()
        check()
        current = S._window(c)
        if (not live or live.get('key') != form.get('key') or live.get('handle') != form.get('handle')
                or not current.get('ok') or current.get('key') != key):
            return None
        result = dict(kind='message_box' if warning else 'error_window', text=text, window_key=key)
        if text is not None and len(text.encode('utf-16-le', 'surrogatepass')) > 8192:
            result['text'] = text.encode('utf-16-le', 'surrogatepass')[:8192].decode('utf-16-le', 'ignore')
            result['text_truncated'] = True
        return result
    except S.tc1c.OperationError:
        # Not all platform windows have a readable hierarchy. A complete refusal
        # is not proof of a dialog; the ordinary message read can still work.
        return None


def collect(S, c, enabled=False, wait=2.0, form=None, *, read_dialogs=False, budget_end=None,
            comparison=None):
    start = time.monotonic()
    deadline = start + wait
    if budget_end is not None:
        deadline = min(deadline, budget_end)
    if comparison is not None:
        deadline = min(deadline, comparison.time_limit())
    track = getattr(c, '_track', None)
    out = {}
    diagnostic = dict(status='unavailable', messages=None, messages_scope='window', timed_out=False)
    previous = None
    if comparison is not None:
        comparison.messages_finished = True

    def check():
        if comparison is not None:
            comparison.guard()
        if read_dialogs:
            if vars(c).get('_pending', 0) or vars(c).get('_interrupted'):
                raise RuntimeError('The connection has an unresolved response.')
            if budget_end is not None and time.monotonic() >= budget_end:
                raise TimeoutError('The diagnostics deadline expired.')

    def dialog(window):
        if not read_dialogs:
            return False
        observed = _dialog(S, c, window, check)
        if observed is None:
            return False
        out['window'] = window
        diagnostic.update(status='unavailable', messages=None, code='user_messages_unavailable',
                          message='The active window is a native dialog.', dialog=observed, stop_reason='dialog')
        return True

    def finish():
        if enabled:
            if comparison is not None:
                comparison.message_changes(diagnostic)
            diagnostic['seconds'] = round(time.monotonic() - start, 4)
            out['diagnostics'] = diagnostic
        return out

    def active_window():
        if comparison is None:
            return S._window(c), None
        native_fallback = comparison.action == 'click' and (S.READBACK or comparison.args.get('diagnostics'))
        return comparison.active_window(native_fallback=bool(native_fallback))

    try:
        c._track = None
        if not S._guid_available(c, S.G.GET_ACTIVE_WINDOW):
            out['window'] = dict(ok=False, key=None, title=None, addressable=False,
                code='unsupported_platform_version', message='Active-window reading requires platform 8.3.3 or newer.')
            diagnostic.update(code='unsupported_platform_version', message=out['window']['message'])
            return finish()
        while True:
            check()
            window, handle = active_window()
            out['window'] = window
            if not enabled:
                return out
            diagnostic.update(status='unavailable', messages=None)
            diagnostic.pop('code', None)
            diagnostic.pop('message', None)
            if dialog(window):
                return finish()
            if comparison is not None and not comparison.match_window(window, handle):
                diagnostic.update(code='active_window_changed' if comparison.window else 'active_window_unavailable',
                                  message='The original message window is no longer active or addressable.')
                return finish()
            if not window.get('ok') or not window.get('key'):
                form = None
                diagnostic.update(code=window.get('code', 'active_window_unavailable'),
                    message='Messages cannot be read from the active window.')
                # Preview/native windows have no address for this protocol operation.
                if window.get('native'):
                    return finish()
            elif not S._guid_available(c, S.G.GET_USER_MESSAGE_TEXTS):
                diagnostic.update(code='unsupported_platform_version',
                    message='User-message reading is unavailable on this platform.')
                return finish()
            else:
                unmodified = False
                if form and window['key'] == S._collection_parent(form['key']):
                    check()
                    with (comparison.passive() if comparison is not None else nullcontext()):
                        flag = _modified(S, form)
                        if flag is False:
                            # A stale receiver can also return false. Confirm its identity.
                            check()
                            live = _live_form(S, c, form['key'])
                            unmodified = bool(live and live.get('handle') == form['handle'])
                    if flag is not True:
                        form = None
                else:
                    form = None
                try:
                    check()
                    if comparison is None:
                        reply = c.send_cmd(S.G.GET_USER_MESSAGE_TEXTS, window['key'], kind='read', middle=S.RC)
                        messages = S._user_messages_result(reply).get('messages')
                    else:
                        reused, comparison.failure_panel = comparison.failure_panel, None
                        messages = reused[2] if reused and reused[:2] == (window['key'], handle) else comparison.read_messages(window['key'])
                    if messages is not None:
                        diagnostic.update(status='read', messages=messages)
                    else:
                        diagnostic.update(code='user_messages_unavailable', message='The message panel could not be read.')
                except S.tc1c.OperationError as exc:
                    if exc.status != 17 or comparison is not None and not exc.correlated:
                        raise
                    diagnostic.update(code='user_messages_unavailable',
                        message='The message panel is closed or unavailable.')
                # The message list belongs to the addressed window, not necessarily the
                # window that is active by the time the query returns.
                check()
                current, current_handle = active_window()
                out['window'] = current
                if (current.get('ok') and current.get('key') == window['key'] and
                        (comparison is None or comparison.match_window(current, current_handle))):
                    observed = diagnostic['messages'] if comparison is None else comparison.message_changes(diagnostic)
                    if comparison is not None and diagnostic['messages'] is not None:
                        previous = diagnostic.copy()
                    if (observed or unmodified) and dialog(current):
                        return finish()
                    if observed:
                        return finish()
                    if unmodified:
                        diagnostic['stop_reason'] = 'form_unmodified'
                        return finish()
                else:
                    form = None
                    diagnostic.update(status='unavailable', messages=None, code='active_window_changed',
                        message='The active window changed while reading its messages.')
                    if dialog(current):
                        return finish()
                    if comparison is not None:
                        return finish()
            if wait == 0:
                return finish()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                diagnostic['timed_out'] = True
                return finish()
            time.sleep(min(.15, remaining))
            if time.monotonic() >= deadline:
                diagnostic['timed_out'] = True
                return finish()
    except Exception as exc:
        # An additional read cannot undo the action that has already been sent. Do not
        # shorten socket deadlines either: normal action timeouts govern each query.
        S._state['window_key'] = None
        if comparison is not None and not comparison.transport_unresolved() and time.monotonic() >= comparison.time_limit():
            diagnostic = previous if previous is not None else dict(
                status='unavailable', messages=None, messages_scope='window',
                code='diagnostics_deadline_expired', message='The time for an additional read has expired.')
            diagnostic['timed_out'] = True
            return finish()
        expired = read_dialogs and budget_end is not None and time.monotonic() >= budget_end
        error = dict(code='diagnostics_deadline_expired', message='The HTML action deadline expired.') if expired else dict(code='diagnostics_read_failed', message=str(exc))
        if not expired:
            if isinstance(exc, S.tc1c.OperationError):
                detail = exc.result()
                error.update(code=detail['code'], message=detail['error'])
            elif comparison is not None and getattr(exc, 'code', None):
                error['code'] = exc.code
        out['window'] = dict(ok=False, key=None, title=None, addressable=False, **error)
        diagnostic.update(status='unavailable' if expired else 'failed', messages=None,
                          timed_out=expired or isinstance(exc, TimeoutError), **error)
        return finish()
    finally:
        c._track = track
