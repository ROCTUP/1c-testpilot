"""Owned inactive Windows desktops and bounded helpers. Imported lazily on Windows."""
import ctypes
from ctypes import wintypes
from functools import wraps
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid


def _win32_errors(method):
    """Expose OS failures consistently; pywintypes.error is not an OSError."""
    @wraps(method)
    def call(*args, **kwargs):
        import pywintypes
        try:
            return method(*args, **kwargs)
        except pywintypes.error as exc:
            raise OSError(exc.winerror, f'{exc.funcname}: {exc.strerror}') from exc
    return call


def helper_reply(worker, body, timeout, guard=None):
    """Wait for a disposable helper, polling the lease for cancellable calls."""
    if guard is None:
        stdout, _ = worker.communicate(body, timeout=timeout)
    else:
        until = time.monotonic() + timeout
        while True:
            try:
                guard()
            except (OSError, ValueError):
                if body is None:
                    # The revoked helper cannot start new input. Give its active
                    # native call time to release the keys and input queue.
                    try:
                        worker.communicate(timeout=.55)
                    except subprocess.TimeoutExpired:
                        pass
                raise
            remaining = until - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(worker.args, timeout)
            try:
                stdout, _ = worker.communicate(body, timeout=min(.1, remaining))
                break
            except subprocess.TimeoutExpired:
                body = None
    if worker.returncode:
        raise OSError('The Windows desktop helper failed.')
    return json.loads(stdout)


class HelperStopError(OSError):
    def __init__(self, worker, original):
        super().__init__('The Windows desktop helper did not release its process and pipes in time.')
        self.worker = worker
        self.original = original


def stop_helper(worker):
    original = sys.exc_info()[1]
    try:
        if worker.poll() is None:
            worker.kill()
        worker.communicate(timeout=.4)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HelperStopError(worker, original) from exc
    for stream in (worker.stdout, worker.stderr):
        if stream is not None:
            stream.close()


def _create_process(args, desktop, job, streams=None):
    """Assign the job atomically at process creation, including on parent failure."""
    class StartupInfo(ctypes.Structure):
        _fields_ = [('cb', wintypes.DWORD), ('reserved', wintypes.LPWSTR), ('desktop', wintypes.LPWSTR),
                    ('title', wintypes.LPWSTR), ('x', wintypes.DWORD), ('y', wintypes.DWORD),
                    ('xsize', wintypes.DWORD), ('ysize', wintypes.DWORD), ('xchars', wintypes.DWORD),
                    ('ychars', wintypes.DWORD), ('fill', wintypes.DWORD), ('flags', wintypes.DWORD),
                    ('show', wintypes.WORD), ('reserved_size', wintypes.WORD), ('reserved_ptr', ctypes.c_void_p),
                    ('stdin', wintypes.HANDLE), ('stdout', wintypes.HANDLE), ('stderr', wintypes.HANDLE)]
    class StartupInfoEx(ctypes.Structure):
        _fields_ = [('startup', StartupInfo), ('attributes', ctypes.c_void_p)]
    class ProcessInfo(ctypes.Structure):
        _fields_ = [('process', wintypes.HANDLE), ('thread', wintypes.HANDLE),
                    ('pid', wintypes.DWORD), ('tid', wintypes.DWORD)]
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)]
    k.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    k.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t,
                                           ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
    k.UpdateProcThreadAttribute.restype = wintypes.BOOL
    k.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    k.DeleteProcThreadAttributeList.restype = None
    k.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                                 wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                                 ctypes.POINTER(StartupInfoEx), ctypes.POINTER(ProcessInfo)]
    k.CreateProcessW.restype = wintypes.BOOL
    size = ctypes.c_size_t()
    count = 2 if streams else 1
    k.InitializeProcThreadAttributeList(None, count, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    attributes = ctypes.create_string_buffer(size.value)
    if not k.InitializeProcThreadAttributeList(attributes, count, 0, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    std_handles = []
    stdin = None
    try:
        jobs = (wintypes.HANDLE * 1)(int(job))
        # PROC_THREAD_ATTRIBUTE_JOB_LIST, available on Windows 10 and newer.
        if not k.UpdateProcThreadAttribute(attributes, 0, 0x0002000d, jobs, ctypes.sizeof(jobs), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
        info = StartupInfoEx()
        info.startup.cb = ctypes.sizeof(info)
        info.startup.desktop = 'WinSta0\\' + desktop
        info.attributes = ctypes.cast(attributes, ctypes.c_void_p)
        if streams:
            import msvcrt
            import win32api
            stdin = open(os.devnull, 'rb')
            current = win32api.GetCurrentProcess()
            for stream in (stdin, streams['stdout'], streams['stderr']):
                std_handles.append(win32api.DuplicateHandle(current, msvcrt.get_osfhandle(stream.fileno()),
                                                           current, 0, True, 2))  # DUPLICATE_SAME_ACCESS
            inherited = (wintypes.HANDLE * 3)(*(int(h) for h in std_handles))
            # Explicit HANDLE_LIST alongside the atomic JOB_LIST. No other
            # inheritable handles (including other launches' pipes) are passed.
            if not k.UpdateProcThreadAttribute(attributes, 0, 0x00020002, inherited, ctypes.sizeof(inherited), None, None):
                raise ctypes.WinError(ctypes.get_last_error())
            info.startup.flags |= 0x100  # STARTF_USESTDHANDLES
            info.startup.stdin, info.startup.stdout, info.startup.stderr = inherited[:]
        process = ProcessInfo()
        command = ctypes.create_unicode_buffer(subprocess.list2cmdline(args))
        if not k.CreateProcessW(args[0], command, None, None, bool(streams), 0x00080000 | 0x08000000,
                                None, None, ctypes.byref(info), ctypes.byref(process)):
            raise ctypes.WinError(ctypes.get_last_error())
        return process.process, process.thread, process.pid
    finally:
        k.DeleteProcThreadAttributeList(attributes)
        for handle in std_handles:
            handle.Close()
        if stdin is not None:
            stdin.close()


class IsolatedProcess:
    """Own the desktop and kill-on-close job, rather than relying on a reusable PID."""
    @_win32_errors
    def __init__(self, args=None, *, streams=None):
        self.args, self.pid, self.returncode = args, None, None
        self.process = self.job = self.desktop = None
        self.browser_launches = None
        self.name = 'Testpilot_' + uuid.uuid4().hex
        self._process_lock = threading.Lock()
        if args is not None:
            try:
                self.start(args, streams=streams)
            except BaseException as exc:
                try:
                    self.close()
                except Exception as cleanup_error:
                    exc.owner = self
                    raise exc from cleanup_error
                raise

    @_win32_errors
    def start(self, args, *, streams=None):
        import win32api
        import win32job
        import win32service
        import pywintypes
        from _external_opens_windows import BrowserLaunches
        self.args = args
        self.desktop = win32service.CreateDesktop(self.name, 0, 0x01ff, None)
        self.job = win32job.CreateJobObject(None, '')
        info = win32job.QueryInformationJobObject(self.job, win32job.JobObjectExtendedLimitInformation)
        info['BasicLimitInformation']['LimitFlags'] = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(self.job, win32job.JobObjectExtendedLimitInformation, info)
        try:
            self.browser_launches = BrowserLaunches(self.job)
        except (OSError, pywintypes.error):
            pass  # Observation is optional for an isolated desktop.
        self.process, thread, self.pid = (_create_process(args, self.name, self.job, streams)
                                          if streams else _create_process(args, self.name, self.job))
        win32api.CloseHandle(thread)
        if self.browser_launches is not None:
            try:
                self.browser_launches.start(self.pid)
            except RuntimeError:
                self.browser_launches.close()
                self.browser_launches = None

    @_win32_errors
    def poll(self):
        import win32event
        import win32process
        with self._process_lock:
            if self.process is not None and win32event.WaitForSingleObject(self.process, 0) == 0:
                self.returncode = win32process.GetExitCodeProcess(self.process)
            return self.returncode

    @_win32_errors
    def wait(self, timeout=10):
        import win32event
        if self.process is not None and win32event.WaitForSingleObject(self.process, max(0, int(timeout * 1000))) != 0:
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.poll()

    @_win32_errors
    def close(self):
        import win32api
        import win32job
        if self.browser_launches is not None:
            self.browser_launches.close()
            self.browser_launches = None
        if self.job is not None:
            win32job.TerminateJobObject(self.job, 1)
            self.wait()
            deadline = time.monotonic() + 10
            while win32job.QueryInformationJobObject(self.job, win32job.JobObjectBasicAccountingInformation)['ActiveProcesses']:
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(self.args, 10)
                time.sleep(.02)
            self.job.Close()
            self.job = None
        with self._process_lock:
            if self.process is not None:
                win32api.CloseHandle(self.process)
                self.process = None
        if self.desktop is not None:
            self.desktop.CloseDesktop()
            self.desktop = None

    @_win32_errors
    def call(self, action, request, timeout=10, *, guard=None):
        """A helper waits for stdin until assigned to the same owned job."""
        import win32job
        if action == 'external_opens':
            if self.poll() is not None or self.browser_launches is None:
                return dict(ok=True, observer_available=False)
            return self.browser_launches.read(request['cursor'], request.get('wait', 0), request.get('before_click', False))
        if self.job is None or self.poll() is not None or request['pid'] != self.pid:
            raise OSError('The isolated client is no longer running.')
        if guard is not None:
            guard()
        worker = subprocess.Popen([sys.executable, str(Path(__file__))], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True)
        try:
            win32job.AssignProcessToJobObject(self.job, int(worker._handle))
            body = json.dumps(dict(desktop=self.name, action=action, request=request)).encode('utf8')
            return helper_reply(worker, body, timeout, guard)
        finally:
            stop_helper(worker)


def _worker(message):
    import psutil
    import win32service
    name = message['desktop']
    if not name.startswith('Testpilot_') or not name.removeprefix('Testpilot_').isalnum():
        raise ValueError('Invalid isolated desktop.')
    desktop = win32service.OpenDesktop(name, 0, False, 0x01ff)
    # This disposable thread has no windows or hooks. Never switch the input desktop.
    desktop.SetThreadDesktop()
    request = message['request']
    process = psutil.Process(request['pid'])
    if process.create_time() != request['created'] or process.name().lower() not in ('1cv8.exe', '1cv8c.exe'):
        raise ValueError('The isolated client process changed.')
    if message['action'] == 'screenshot':
        from _screenshot_windows import capture_windows
        return capture_windows(dict(request, isolated=True))
    if message['action'] == 'html_history':
        from _html_history_windows import dispatch
        return dispatch(request)
    if message['action'] == 'html_desktop':
        from _html_desktop import dispatch
        return dispatch(request)
    if message['action'] == 'window_geometry':
        from _window_geometry import dispatch
        return dispatch(request)
    if message['action'] == 'keyboard':
        from _keyboard import dispatch
        return dispatch(dict(request, isolated=True))
    if message['action'] == 'clipboard':
        from _clipboard import windows
        return windows(request)
    from _native_window import active_secondary_window, close_secondary_window
    if message['action'] == 'active_window':
        return {'window': active_secondary_window(request['pid'])}
    if message['action'] == 'close_window':
        window = request['window']
        if window['pid'] != request['pid']:
            raise ValueError('The window belongs to another client.')
        return {'closed': close_secondary_window(window)}
    raise ValueError('Unknown desktop operation.')


if __name__ == '__main__':
    try:
        result = _worker(json.loads(sys.stdin.buffer.read()))
    except Exception as exc:
        result = {'ok': False, 'code': getattr(exc, 'code', 'isolated_desktop_unavailable'), 'error': str(exc)}
    print(json.dumps(result, ensure_ascii=True))
