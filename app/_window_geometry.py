"""Measured main-window geometry for the local, connected 1C client."""
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from _screenshots import CaptureError, resolve_process
import _html_desktop as desktop


ACTIONS = frozenset({'get_window_geometry', 'set_window_geometry'})
PIXELS = 24_000_000
WINDOW_RANGE = 65535


def valid_resolution(value):
    return (isinstance(value, list) and len(value) == 2
            and all(type(n) is int and 0 < n <= WINDOW_RANGE for n in value)
            and value[0]*value[1] <= PIXELS)


def resolution_error(value, mode):
    if value is None:
        return None
    if not valid_resolution(value):
        return failure('invalid_screen_resolution', 'screen_resolution must be [width,height] in positive integer pixels, at most 24 million pixels.')
    if sys.platform != 'linux' or mode != 'isolated':
        return failure('screen_resolution_unsupported', 'screen_resolution is supported only when launching an isolated Linux client.')
    return None


def failure(code, error, **details):
    return dict(ok=False, code=code, error=error, **details)


def argument_error(operation=None, width=None, height=None, timeout=10, *, read=False):
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60:
        return failure('invalid_arguments', 'timeout must be a positive number up to 60 seconds.', operation_sent=False)
    if read:
        return None
    if operation not in ('resize', 'maximize', 'restore'):
        return failure('invalid_arguments', 'Choose resize, maximize, or restore.', operation_sent=False)
    if operation == 'resize':
        if any(type(v) is not int or not 0 < v <= WINDOW_RANGE for v in (width,height)):
            return failure('invalid_arguments', 'resize requires positive integer width and height in pixels.', operation_sent=False)
    elif width is not None or height is not None:
        return failure('invalid_arguments', 'width and height are accepted only with resize.', operation_sent=False)
    return None


def public_error(action, kw):
    if action not in ACTIONS:
        return None
    operation=kw.get('operation')
    if operation is None and action=='set_window_geometry':operation='resize'
    return argument_error(operation, kw.get('width'), kw.get('height'),
                          kw.get('timeout', 10) if kw.get('timeout') is not None else 10,
                          read=action == 'get_window_geometry')


def pending(client):
    data = vars(client)
    return bool(data.get('_pending') or data.get('_pending_uncertain') or data.get('_interrupted')
                or data.get('_service_pending') or data.get('_html_file_picker_pending'))


def request(runtime, client, timeout, operation=None, width=None, height=None, *, title_pattern=None):
    read = operation is None
    invalid = argument_error(operation, width, height, timeout, read=read)
    if invalid:
        return invalid
    if sys.platform not in ('win32','linux'):
        return failure('window_geometry_unsupported', 'Window geometry requires a local Windows or Linux/X11 client.',operation_sent=False)
    if pending(client):
        return failure('window_geometry_blocked', 'Resolve pending client replies or dialogs before inspecting window geometry.',operation_sent=False)
    from _html_dom import DEADLINE, operation_budget
    deadline = min(time.monotonic()+timeout, DEADLINE.get() or float('inf'))
    socket = vars(client).get('s')
    sent = False
    restore = vars(client).get('_geometry_restore')

    def guard():
        cancel = desktop.CANCELLATION.get()
        if (runtime._state.get('client') is not client or vars(client).get('s') is not socket
                or not desktop.client_connected(client) or pending(client)):
            raise CaptureError('window_geometry_blocked', 'The connected client or its pending state changed.')
        if time.monotonic() >= deadline or cancel is not None and cancel.cancelled.is_set():
            raise CaptureError('window_geometry_timeout', 'The window operation expired or was cancelled.')

    try:
        guard()
        identity = resolve_process(client,deadline)
        guard()
        with operation_budget(client, deadline):
            if not read:
                window = runtime._window(client,native_fallback=False)
                key = window.get('key')
                if not window.get('ok') or not key or window.get('native') or window.get('addressable') is False:
                    return failure('window_geometry_blocked', 'A current addressable work window is required before changing geometry.',operation_sent=False)
                runtime._code_execution.guard(client, None, key)
                blocked = runtime._check_pending_text_input(client)
                if blocked is not None:
                    return dict(blocked,operation_sent=False)
                guard()
            # Separate connected processes/windows are independent. Do not
            # serialize their geometry on the shared HTML-picker lock.
            with desktop.Lease(client, deadline) as lease:
                isolated = vars(client).get('_isolated_process')
                req = dict(pid=identity[0],created=identity[1],operation=operation or 'read',
                           size=[width,height] if operation=='resize' else None,
                           isolated=isolated is not None,deadline=deadline,restore=restore,
                           **lease.request())
                if title_pattern is not None:
                    req['title_pattern'] = title_pattern
                guard()
                sent = None if not read else False
                remaining = max(0.001,deadline-time.monotonic())
                if isolated is not None:
                    result = isolated.call('window_geometry',req,timeout=remaining)
                else:
                    proc = subprocess.run([sys.executable,str(Path(__file__))],
                                          input=json.dumps(req).encode('utf8'),capture_output=True,
                                          timeout=remaining,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                    if proc.returncode or len(proc.stdout)>65536:
                        raise OSError('Invalid geometry reply')
                    result = json.loads(proc.stdout)
                sent = result.get('operation_sent',sent)
                if resolve_process(client,deadline)!=identity or vars(client).get('s') is not socket or runtime._state.get('client') is not client:
                    raise CaptureError('window_geometry_unconfirmed','The client changed before its geometry could be confirmed.')
                next_restore = result.pop('_restore',None)
                if next_restore is not None:
                    client._geometry_restore=next_restore
                elif read or sent is not False:
                    client._geometry_restore=None
    except (CaptureError, subprocess.TimeoutExpired, OSError, ValueError, RuntimeError) as exc:
        # A lost helper response cannot prove whether an async OS request was
        # already delivered. Never retry a mutation or claim it was unsent.
        if hasattr(exc,'result'):
            details=exc.result() if callable(exc.result) else exc.result
            result=dict(details,operation_sent=False)
        else:
            code=getattr(exc,'code','window_geometry_unavailable')
            if code=='screenshot_remote_client':
                code='window_geometry_remote_client'
            elif code in ('screenshot_timeout','html_io_timeout'):
                code='window_geometry_timeout'
            elif code.startswith('screenshot_'):
                code='window_geometry_unavailable'
            if not read and sent is not False:
                code='window_geometry_unconfirmed'
            result=failure(code,'The local window geometry could not be confirmed. Inspect the window before retrying.',
                           operation_sent=sent,changed=None if sent is not False else False,verified=False)
    if not read:
        result.setdefault('operation_sent',sent)
        result.setdefault('verified',False)
        result.setdefault('changed',False if result['operation_sent'] is False else None)
        result['operation']=operation
        if operation=='resize':
            result.update(requested_width=width,requested_height=height)
        if result['operation_sent'] is not False and (not result.get('ok') or result.get('changed') is not False):
            runtime._state['window_key']=None
            client._mcp_window_state={}
            runtime._html_point_storage().remove_client(client)
            if runtime._state.get('rec_active') and getattr(client,'_track',None) is not None:
                runtime._state.setdefault('rec_native_errors',[]).append('set_window_geometry')
    return result


def process_check(req):
    import psutil
    from _client_process import is_linux_client_process

    process = psutil.Process(req['pid'])
    if process.create_time() != req['created'] or not process.is_running():
        raise CaptureError('window_geometry_unavailable', 'The connected client process changed.')
    names = ('1cv8c.exe', '1cv8.exe', '1cv8c', '1cv8')
    matching = is_linux_client_process(process) if sys.platform == 'linux' else process.name().lower() in names
    if not matching:
        raise CaptureError('window_geometry_unavailable', 'The connected client process changed.')
    desktop.check_lease(req)


class Native:
    title_match_flags = 0

    def __init__(self, req):
        self.req=req
        self.sent=False
        self.before=None
        self.restore=None
        pattern = req.get('title_pattern')
        try:
            self.pattern = re.compile(pattern, self.title_match_flags) if pattern is not None else None
        except re.error as exc:
            raise CaptureError('invalid_window_pattern', f'Invalid window title pattern: {exc}') from exc

    def check(self):
        process_check(self.req)

    def check_title(self):
        if self.pattern is not None:
            match = self.pattern.search if self.title_match_flags else self.pattern.fullmatch
            title = self.title()
            if title is None or not match(title):
                raise CaptureError('window_title_mismatch', 'The main window title does not match the pattern.')

    def send(self, callback):
        self.check()
        self.read(block=True)
        self.check_title()
        self.check()
        self.sent=True
        callback()

    def settled(self, predicate):
        # Reserve a small part of the caller's deadline for returning the
        # measured receipt. A rejected request is not proof of a size clamp.
        end=min(time.monotonic()+3.,self.req['deadline']-.12)
        previous=None
        stable=0
        while True:
            result=self.read()
            key=(result['x'],result['y'],result['width'],result['height'],result['state'])
            stable=stable+1 if key==previous else 0
            if stable>=2 and predicate(result):
                return result,True
            if time.monotonic()>=end:
                return result,False
            previous=key
            time.sleep(min(.08,max(0,end-time.monotonic())))

    def result(self, actual, reached, *, constrained=False):
        value=dict(ok=reached,**actual)
        if self.req['operation']!='read':
            value.update(operation_sent=self.sent,
                         changed=any(actual[k]!=self.before[k] for k in ('x','y','width','height','state')),
                         verified=reached)
        if not reached:
            value.update(code='window_size_constrained' if constrained else 'window_geometry_unconfirmed',
                         error='The operating system limited the window size.' if constrained else
                         'The requested window geometry could not be confirmed.')
        if self.restore is not None:
            value['_restore']=self.restore
        return value

    def run(self):
        self.before=self.read(block=self.req['operation']!='read')
        op=self.req['operation']
        state=self.before['state']
        if op=='read':
            return self.result(self.before,True)
        self.check_title()
        if state in ('minimized','fullscreen','partially_maximized'):
            return failure('window_geometry_state_unsupported','Restore the window to a supported visible state first.',operation_sent=False)
        if op=='resize':
            w,h=self.req['size']
            screen=self.before['screen_resolution']
            if w*h>max(PIXELS,screen[0]*screen[1],self.before['width']*self.before['height']):
                return failure('window_geometry_limit','Requested window exceeds the geometry resource limit.',operation_sent=False)
        return self.change(op)


def dispatch(req):
    worker=None
    try:
        process_check(req)
        if sys.platform=='win32':
            from _window_geometry_windows import Windows
            worker=Windows(req)
        elif sys.platform=='linux':
            from _window_geometry_linux import Linux
            worker=Linux(req)
        else:
            raise CaptureError('window_geometry_unsupported','Window geometry is unavailable on this platform.')
        return worker.run()
    except Exception as exc:
        sent=worker.sent if worker is not None else False
        if not sent and isinstance(exc,CaptureError) and exc.code=='window_title_mismatch':
            return dict(ok=True, operation_sent=False, changed=False, verified=False, title_matched=False)
        return failure('window_geometry_unconfirmed' if sent else getattr(exc,'code','window_geometry_unavailable'),
                       str(exc) if isinstance(exc,CaptureError) else 'The native main window could not be inspected.',
                       operation_sent=sent,verified=False,changed=None if sent else False)
    finally:
        if worker is not None:
            worker.close()


if __name__=='__main__':
    print(json.dumps(dispatch(json.load(sys.stdin.buffer))))
