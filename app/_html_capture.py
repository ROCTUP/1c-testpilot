"""Capture a verified HTML region using witnesses in the original window image."""
import math
import secrets
import time
from contextvars import ContextVar

import _code_execution
import _html_desktop
import _html_dom as dom
import _screenshots
import tc1c


PREFLIGHT = ContextVar('html_desktop_preflight', default=None)


def preflight(client, deadline, feature=None):
    if feature and feature not in _html_desktop.capabilities(client, deadline):
        raise _screenshots.CaptureError('html_desktop_unsupported', 'This action requires a supported local Windows or Linux/X11 desktop.')
    rows = _html_desktop.inventory(client, deadline)
    if any(w['modal'] for w in rows):
        raise _screenshots.CaptureError('html_desktop_modal', 'Close the open dialog before using this HTML action.')
    active = [w for w in rows if w['active']]
    if len(active) != 1 or (vars(client).get('_isolated_process') is None and not active[0]['foreground']):
        raise _screenshots.CaptureError('html_screenshot_target_unconfirmed', 'Activate the addressed 1C window and retry.')
    return active[0]


def capture(runtime, client, key, handle, *, item_ref, selector, scale, activate, timeout):
    if not runtime.SCREENSHOTS:
        return dom.fail('screenshots_disabled', 'Screenshots are disabled on this server.')
    if runtime._state.get('rec_active'):
        return dom.fail('execution_not_recordable', 'Finish recording before taking an HTML screenshot.')
    if not key or not handle:
        return dom.fail('invalid_arguments', 'Supply the HTML field reference.')
    error = dom.target_error(dict(item_ref=item_ref, selector=selector))
    if error:
        return error
    try:
        _screenshots.validate_options(scale, False, None)
        if type(activate) is not bool or not dom.action_timeout_valid(timeout):
            return dom.fail('invalid_arguments', 'Use a boolean activate and a positive timeout of at most 3600 seconds.')
        deadline = dom.DEADLINE.get() or time.monotonic() + timeout
        with _html_desktop.Lease(client, deadline) as lease, _html_desktop.operation(client, deadline):
            shot = _capture(runtime, client, key, handle, item_ref, selector, scale, activate, lease)
            if isinstance(shot, _screenshots.Screenshot) and shot.geometry:
                screenshot_id = runtime._html_point_storage().save(client, key, handle, shot)
                if screenshot_id:
                    shot.metadata['screenshot_id'] = screenshot_id
            return shot
    except _screenshots.CaptureError as exc:
        return dom.fail(exc.code, str(exc))
    except _code_execution.Failure as exc:
        return exc.result


def _capture(runtime, client, key, handle, item_ref, selector, scale, activate, lease, *, expected=None):
    deadline = lease.deadline
    current = PREFLIGHT.get()
    window = preflight(client, deadline, 'html_screenshot')
    if current is not None and current[0] is client and current[1]['id'] != window['id']:
        return dom.fail('html_screenshot_target_unconfirmed', 'The addressed HTML window changed before capture.')
    owner = runtime._batches.owner(runtime, key)
    if not owner:
        return dom.fail('unsupported_element_type', 'Use a managed form HTML-document field.')
    result = dom.accessible(runtime, client, owner, key, handle, False, True)
    if result:
        return result
    expected = dict(expected or {})
    if activate:
        error = dom.check_editor_idle(runtime, client, key)
        if error:
            return error
        target = dom.run(runtime, client, 'visual_target', key, handle, item_ref=item_ref, selector=selector,
                         strict_pages=True)
        if not target.get('ok'):
            return target
        expected = dict(expected_document=target['document_id'], visual_anchor=target.get('scope_ref'))
        lease.check()
        result = runtime.tc_activate(key=key, handle=handle)
        if not result.get('ok'):
            return result
        if preflight(client, deadline)['id'] != window['id']:
            return dom.fail('html_screenshot_target_unconfirmed', 'The addressed HTML window changed during activation.')
    if deadline - time.monotonic() < 1:
        return dom.fail('html_io_timeout', 'The screenshot deadline expired before preparing the HTML field.')
    colors = [tuple(n.to_bytes(3, 'big')) for n in secrets.SystemRandom().sample(range(0x231161, 0xefffff), 5)]
    css = ['#%02x%02x%02x' % c for c in colors]
    token = secrets.token_hex(16)
    shot = None
    document = None
    cleanup = None
    begun = False
    failure = None
    scoped = bool(item_ref or selector or expected.get('visual_anchor'))
    point = 'html_point_click' in (vars(client).get('_testpilot_service') or {}).get('capabilities', ())
    mark = {}
    try:
        lease.check()
        begun = True
        result = dom.run(runtime, client, 'visual_begin', key, handle, item_ref=item_ref, selector=selector,
                         strict_pages=True, visual_token=token, visual_edges=css[:4], visual_outline=css[4],
                         visual_lease=max(1, round(1000 * min(12., deadline-time.monotonic()))),
                         visual_file_lease=lease.filename, visual_point=True if point else None, **expected)
        if not result.get('ok'):
            raise _code_execution.Failure(result.get('code', 'html_screenshot_target_unconfirmed'),
                                          result.get('error', 'The HTML area could not be prepared.'),
                                          **{k: v for k, v in result.items() if k not in ('ok', 'code', 'error')})
        document = result['document_id']
        geometry = result['geometry']
        if point and isinstance(result.get('point_layout'), str) and result['point_layout'] and (
                not scoped or isinstance(result.get('scope_ref'), str)):
            mark = dict(visual_point=True, visual_anchor=result.get('scope_ref'))
        for values, length, minimum, maximum in (([geometry.get('dpr')], 1, .5, 8),
                 (geometry.get('viewport'), 2, 1, 20000),
                 (geometry.get('element') if scoped else [], 2 if scoped else 0, .01, 20000)):
            if (not isinstance(values, list) or len(values) != length or
                    not all(type(v) in (float, int) and math.isfinite(v) and minimum <= v <= maximum for v in values)):
                raise _screenshots.CaptureError('html_screenshot_geometry_unavailable',
                                                'The HTML document did not provide reliable viewport geometry.')
        proof = dict(window=window['id'], edges=colors[:4], viewport=geometry['viewport'], dpr=geometry['dpr'])
        if scoped:
            proof.update(outline=colors[4], element=geometry['element'])
        if preflight(client, deadline)['id'] != window['id']:
            raise _screenshots.CaptureError('html_screenshot_target_unconfirmed',
                                            'The addressed HTML window changed during capture.')
        lease.check()
        shot = _screenshots.capture(client, scale=scale, html_proof=proof, deadline=deadline-.35)
    except _screenshots.CaptureError as exc:
        failure = dom.fail(exc.code, str(exc))
    except _code_execution.Failure as exc:
        failure = exc.result
    except tc1c.OperationError as exc:
        failure = exc.result()
    finally:
        if begun and not vars(client).get('_service_pending') and deadline > time.monotonic():
            try:
                if preflight(client, deadline)['id'] == window['id']:
                    cleanup = dom.run(runtime, client, 'visual_end', key, handle, strict_pages=True, visual_token=token,
                                      expected_document=document, **mark)
            except (_screenshots.CaptureError, _code_execution.Failure, tc1c.OperationError, OSError):
                pass  # The page's expiry handler still removes its marks.
    cleaned = bool(cleanup and cleanup.get('ok'))
    if failure is not None:
        return dict(failure, cleanup_confirmed=False) if begun and not cleaned else failure
    if not cleaned:
        return dom.fail('html_screenshot_cleanup_unavailable', 'The screenshot field changed before cleanup could be confirmed.')
    if (mark and shot.geometry and shot.metadata.get('capture_complete')
            and cleanup.get('point_layout') == result['point_layout']):
        shot.geometry.update(document=document, layout=result['point_layout'], scope_ref=mark['visual_anchor'])
    else:
        shot.geometry = None
    shot.metadata.update(document_id=document, scope='element' if scoped else 'field', activated=activate)
    return shot
