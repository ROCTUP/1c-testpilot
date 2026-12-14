"""Verify a point in a captured HTML region before dispatching mouse events."""
from collections import OrderedDict
from dataclasses import dataclass
import io
import math
import threading
import time
import uuid

import _code_execution as service
import _html_capture as capture
import _html_desktop as desktop
import _html_dom as dom
import tc1c
from _screenshots import CaptureError, Screenshot


_TTL = 300
_COUNT = 8
_BYTES = 16 * 1024 * 1024
_RECEIPTS = 16


@dataclass(frozen=True)
class Frame:
    client: object
    socket: object
    target: tuple
    geometry: dict
    png: bytes
    region: tuple
    size: tuple
    scale: int
    expires: float

    def css_point(self, x, y):
        cx, cy, cw, ch = self.region
        width, height = self.size
        left, top = self.geometry['origin']
        sx, sy = self.geometry['scale']
        px = math.floor((cx + (x + .5) * cw / width - left) / sx)
        py = math.floor((cy + (y + .5) * ch / height - top) / sy)
        vw, vh = self.geometry['viewport']
        if 0 <= px < vw and 0 <= py < vh:
            return px, py

    def matches(self, other):
        meta = other.metadata
        return (self.geometry == other.geometry and self.region == tuple(meta['region'])
                and self.size == (meta['width'], meta['height']) and self.scale == meta['scale'])


class Store:
    def __init__(self):
        self.frames = OrderedDict()
        self.bytes = 0
        self.lock = threading.Lock()

    def _remove(self, ident):
        self.bytes -= len(self.frames.pop(ident).png)

    def _prune(self):
        now = time.monotonic()
        for ident, frame in list(self.frames.items()):
            if frame.expires <= now or vars(frame.client).get('s') is not frame.socket:
                self._remove(ident)

    def save(self, client, key, handle, shot):
        sock = vars(client).get('s')
        if not desktop.client_connected(client) or len(shot.png) > _BYTES:
            return None
        ident = uuid.uuid4().hex
        meta = shot.metadata
        frame = Frame(client, sock, (key, handle.casefold()), shot.geometry, shot.png, tuple(meta['region']),
                      (meta['width'], meta['height']), meta['scale'], time.monotonic() + _TTL)
        with self.lock:
            self._prune()
            client._html_point_frames = self
            if vars(client).get('s') is not sock or not desktop.client_connected(client):
                return None
            while len(self.frames) >= _COUNT or self.bytes + len(shot.png) > _BYTES:
                self._remove(next(iter(self.frames)))
            self.frames[ident] = frame
            self.bytes += len(shot.png)
        return ident

    def get(self, client, key, handle, ident):
        with self.lock:
            self._prune()
            frame = self.frames.get(ident)
            if (frame and frame.client is client and frame.socket is vars(client).get('s')
                    and frame.target == (key, handle.casefold())):
                self.frames.move_to_end(ident)
                return frame

    def remove_client(self, client):
        with self.lock:
            for ident, frame in list(self.frames.items()):
                if frame.client is client:
                    self._remove(ident)


def _patch(png, size, x, y):
    from PIL import Image

    bounds = max(0, x-8), max(0, y-8), min(size[0], x+9), min(size[1], y+9)
    with Image.open(io.BytesIO(png), formats=['PNG']) as image:
        return image.crop(bounds).convert('RGB').tobytes()


def _save_result(client, request_id, result, *, helper_id=None):
    receipts = vars(client).setdefault('_html_point_receipts', {})
    receipts[request_id] = (result.copy(), helper_id)
    if len(receipts) > _RECEIPTS:
        del receipts[next(iter(receipts))]
    return result


def _result(reply, request_id, *, failure_stage='check_point'):
    result = {k: v for k, v in reply.items() if k in
              ('ok', 'code', 'error', 'clicked', 'input_sent', 'stage', 'document_id')}
    result['request_id'] = request_id
    result.setdefault('stage', 'complete' if result['ok'] else failure_stage)
    uncertain = (result.get('code') in ('helper_protocol_error', 'execution_failed') and result['stage'] == 'apply_point')
    result.setdefault('clicked', None if uncertain else False)
    result.setdefault('input_sent', result['clicked'])
    if result.get('code') in ('html_item_stale', 'html_document_changed', 'html_screenshot_changed',
                              'html_screenshot_unavailable'):
        result['suggested_action'] = 'get_html_screenshot'
    return result


def settle_receipt(client, pending, response):
    request_id = pending['point_request']
    receipt = vars(client).get('_html_point_receipts', {}).get(request_id)
    if receipt and receipt[1] == pending['request_id']:
        reply = dom.unpack(response, pending['html_target'])
        _save_result(client, request_id, _result(reply, request_id, failure_stage='apply_point'))


def _read_receipt(runtime, client, request_id):
    found = vars(client).get('_html_point_receipts', {}).get(request_id) if client is not None else None
    if not found:
        return dom.fail('request_unavailable', 'The HTML point result is unavailable on this connection.')
    result, helper_id = found
    if not helper_id:
        return result.copy()
    deadline = dom.DEADLINE.get() or time.monotonic() + 3.
    try:
        with dom.operation_budget(client, deadline):
            capture.preflight(client, deadline)
            reply = service.read_html_desktop_result(runtime, client, helper_id)
    except (CaptureError, service.Failure, OSError, RuntimeError):
        reply = None
    if reply is None:
        return dict(result, code='execution_pending', error='The HTML point result has not been confirmed.')
    return vars(client)['_html_point_receipts'][request_id][0].copy()


def click(runtime, client, key, handle, *, screenshot_id, x, y, timeout, request_id):
    if request_id is not None:
        return _read_receipt(runtime, client, request_id)
    if not runtime.SCREENSHOTS:
        return dom.fail('screenshots_disabled', 'Screenshots are disabled on this server.', clicked=False)
    if runtime._state.get('rec_active'):
        return dom.fail('execution_not_recordable', 'Finish recording before clicking an HTML point.', clicked=False)
    frames = runtime._html_point_storage()
    frame = frames.get(client, key, handle, screenshot_id)
    if frame is None:
        return dom.fail('html_screenshot_unavailable', 'Take another screenshot of this HTML field.', clicked=False,
                        suggested_action='get_html_screenshot')
    if not (0 <= x < frame.size[0] and 0 <= y < frame.size[1]):
        return dom.fail('invalid_arguments', 'The point must be inside the returned PNG.', clicked=False)
    point = frame.css_point(x, y)
    if point is None:
        return dom.fail('invalid_arguments', 'The point is outside the verified HTML viewport.', clicked=False)
    pending = vars(client).get('_service_pending') or {}
    if pending:
        return dom.fail('execution_pending', 'Retrieve the previous helper result before clicking.', clicked=False,
                        request_id=pending.get('point_request') or pending.get('file_request') or pending['request_id'])

    request_id = uuid.uuid4().hex
    deadline = min(frame.expires, dom.DEADLINE.get() or time.monotonic() + timeout)
    cancellation = desktop.CANCELLATION.get()
    stage = 'check_target'

    def at(value):
        nonlocal stage
        stage = value
        if cancellation is not None:
            cancellation.stage = stage

    def remember(reply, helper_id=None):
        result = _result(reply, request_id)
        if cancellation is not None:
            cancellation.clicked = result['clicked']
        if vars(client).get('s') is frame.socket:
            _save_result(client, request_id, result, helper_id=helper_id)
        return result

    def check_frame():
        if frames.get(client, key, handle, screenshot_id) is not frame:
            raise CaptureError('html_screenshot_unavailable', 'Take another screenshot of this HTML field.')

    if cancellation is not None:
        cancellation.request_id = request_id
    _save_result(client, request_id, _result(dom.fail('execution_pending', 'The click is being verified.', stage=stage), request_id))
    expected = dict(expected_document=frame.geometry['document'], visual_anchor=frame.geometry['scope_ref'])
    try:
        with dom.operation_budget(client, deadline), desktop.Lease(client, deadline) as lease, \
                desktop.operation(client, deadline, guard=lease.check):
            check_frame()
            lease.check()
            if 'html_point_click' not in (vars(client).get('_testpilot_service') or {}).get('capabilities', ()):
                raise CaptureError('helper_version_mismatch', 'The connected helper cannot click points on HTML screenshots.')
            window = capture.preflight(client, deadline, 'html_screenshot')
            if window['id'] != frame.geometry['window'] or desktop.resolve_process(client) != frame.geometry['process']:
                raise CaptureError('html_screenshot_changed', 'The HTML window changed. Take another screenshot.')
            error = dom.check_editor_idle(runtime, client, key)
            if error is not None:
                return remember(dict(error, stage=stage))
            at('verify_screenshot')
            shot = capture._capture(runtime, client, key, handle, None, None, frame.scale, False, lease, expected=expected)
            if not isinstance(shot, Screenshot):
                if shot.get('code') in ('html_item_stale', 'html_document_changed', 'target_hidden',
                                       'html_screenshot_geometry_unavailable', 'html_screenshot_target_unconfirmed'):
                    raise CaptureError('html_screenshot_changed', 'The HTML target changed. Take another screenshot.')
                return remember(dict(shot, stage=stage))
            if not frame.matches(shot) or _patch(frame.png, frame.size, x, y) != _patch(shot.png, frame.size, x, y):
                raise CaptureError('html_screenshot_changed', 'The area at the point changed. Take another screenshot.')
            at('apply_point')
            if capture.preflight(client, deadline)['id'] != window['id']:
                raise CaptureError('html_screenshot_changed', 'The HTML window changed. Take another screenshot.')
            check_frame()
            lease.check()
            reply = dom.run(runtime, client, 'point_apply', key, handle, strict_pages=True, **expected,
                            point_x=point[0], point_y=point[1], point_layout=shot.geometry['layout'],
                            point_request=request_id, point_lease=lease.filename)
            if reply.get('ok') or 'clicked' in reply:
                return remember(reply)
            failure = reply
    except (CaptureError, service.Failure, tc1c.OperationError, OSError, RuntimeError) as exc:
        if isinstance(exc, CaptureError):
            failure = dom.fail(exc.code, str(exc))
        elif isinstance(exc, service.Failure):
            failure = exc.result
        elif isinstance(exc, tc1c.OperationError):
            failure = exc.result()
        else:
            failure = dom.fail('html_point_unavailable', 'The HTML point operation could not be completed.')
    pending = vars(client).get('_service_pending') or {}
    if pending.get('point_request') == request_id and pending.get('point_commit_sent'):
        return remember(dom.fail('html_point_uncertain', 'The click result is unconfirmed. Read it with request_id.',
                                 clicked=None, input_sent=None, stage=stage), helper_id=pending['request_id'])
    if time.monotonic() >= frame.expires:
        failure = dom.fail('html_screenshot_unavailable', 'Take another screenshot of this HTML field.')
    return remember(dict(failure, stage=stage))
