"""Observe HTTP(S) browser launches from one isolated Windows test client."""
from collections import deque
import ctypes
from ctypes import wintypes
import os
import threading
import uuid

import psutil
import pywintypes
import win32api
import win32event
import win32file
import win32job

from _external_opens import cursor_position, page, public_target


class _Association(ctypes.Structure):
    _fields_ = [('key', ctypes.c_void_p), ('port', wintypes.HANDLE)]


_kernel = ctypes.WinDLL('kernel32', use_last_error=True)
_associate = _kernel.SetInformationJobObject
_associate.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(_Association), wintypes.DWORD]
_associate.restype = wintypes.BOOL
_dequeue = _kernel.GetQueuedCompletionStatus
_dequeue.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(ctypes.c_size_t),
                     ctypes.POINTER(ctypes.c_void_p), wintypes.DWORD]
_dequeue.restype = wintypes.BOOL
_association = ctypes.WinDLL('shlwapi').AssocQueryStringW
_association.argtypes = [wintypes.DWORD, ctypes.c_int, wintypes.LPCWSTR, wintypes.LPCWSTR,
                         wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
_association.restype = ctypes.c_long


def _browser_path(scheme):
    # ASSOCF_IS_PROTOCOL, ASSOCSTR_EXECUTABLE
    buf = ctypes.create_unicode_buffer(32768)
    size = wintypes.DWORD(len(buf))
    if _association(0x1000, 2, scheme, 'open', buf, ctypes.byref(size)) == 0:
        return os.path.normcase(buf.value)
    return None


class BrowserLaunches:
    def __init__(self, job):
        self.job = job
        self.thread = None
        self.identity = uuid.uuid4().hex
        self.events = deque(maxlen=100)
        self.recent_launches = deque(maxlen=self.events.maxlen)
        self.changed = threading.Condition()
        self.sent_barriers = self.seen_barriers = 0
        self.port = win32file.CreateIoCompletionPort(-1, None, 0, 1)
        try:
            assoc = _Association(1, int(self.port))
            if not _associate(int(job), win32job.JobObjectAssociateCompletionPortInformation,
                              ctypes.byref(assoc), ctypes.sizeof(assoc)):
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException:
            self.port.Close()
            raise

    def start(self, client_pid):
        thread = threading.Thread(target=self._run, args=(client_pid,), name='testpilot-browser-launches', daemon=True)
        thread.start()
        self.thread = thread

    def _run(self, client_pid):
        message, key, pid = wintypes.DWORD(), ctypes.c_size_t(), ctypes.c_void_p()
        # Job notifications carry a PID in the OVERLAPPED slot, not a Python OVERLAPPED object.
        try:
            while self.job is not None:
                if not _dequeue(int(self.port), ctypes.byref(message), ctypes.byref(key), ctypes.byref(pid), 1000):
                    if ctypes.get_last_error() == win32event.WAIT_TIMEOUT:
                        continue
                    return
                if not key.value:
                    return
                if key.value == 2:
                    with self.changed:
                        self.seen_barriers += 1
                        self.changed.notify_all()
                    continue
                if message.value != win32job.JOB_OBJECT_MSG_NEW_PROCESS or pid.value == client_pid:
                    continue
                try:
                    self._observe(pid.value, client_pid)
                except (psutil.Error, pywintypes.error, OSError, ValueError):
                    # The process can exit before its command line becomes readable.
                    continue
        finally:
            with self.changed:
                self._detach()
                self.port.Close()
                self.port = None
                self.changed.notify_all()

    def _observe(self, pid, client_pid):
        # Pin the process and verify job membership before inspecting its arguments.
        handle = win32api.OpenProcess(0x1000, False, pid)
        try:
            with self.changed:
                if self.job is None or not win32job.IsProcessInJob(handle, self.job):
                    return
            proc = psutil.Process(pid)
            exe = os.path.normcase(proc.exe())
            schemes = [s for s in ('http', 'https') if _browser_path(s) == exe]
            if not schemes or proc.ppid() != client_pid:
                return
            identity = (pid, proc.create_time())
            prefixes = tuple(s + '://' for s in schemes)
            targets = []
            for arg in proc.cmdline()[1:]:
                if arg.lower().startswith(prefixes):
                    target = public_target(arg)
                    if target is not None:
                        targets.append(target)
            if not targets:
                return
            with self.changed:
                if identity in self.recent_launches or self.job is None:
                    return
                self.recent_launches.append(identity)
                for target in targets:
                    seq = self.events[-1][0] + 1 if self.events else 1
                    self.events.append((seq, target))
                self.changed.notify_all()
        finally:
            handle.Close()

    def read(self, cursor, wait=0, before_click=False):
        try:
            position = cursor_position(self.identity, cursor)
        except ValueError as exc:
            return dict(ok=False, code='invalid_cursor', error=str(exc))
        can_observe = any(_browser_path(s) for s in ('http', 'https'))
        with self.changed:
            if not can_observe:
                if before_click or not self.events:
                    return dict(ok=True, observer_available=False)
                return dict(page(self.identity, self.events, position), observer_available=False)
            if before_click and self.port and self.job:
                # Consume earlier launches before taking the click's starting cursor.
                win32file.PostQueuedCompletionStatus(self.port, 0, 2, None)
                self.sent_barriers += 1
                barrier = self.sent_barriers
                self.changed.wait_for(lambda: self.seen_barriers >= barrier or not self.port or not self.job, timeout=wait)
                if self.seen_barriers < barrier:
                    return dict(ok=False, observer_available=False, code='observer_unavailable',
                                error='Could not establish an observation boundary before the click.')
            result = page(self.identity, self.events, position)
            if wait and not before_click and self.port and self.job and result.get('ok') and not result['events']:
                previous = self.events[-1][0] if self.events else 0
                self.changed.wait_for(lambda: not self.port or not self.job or (self.events and self.events[-1][0] > previous), timeout=wait)
                result = page(self.identity, self.events, position)
            if self.port is None or self.job is None:
                return dict(ok=False, observer_available=False, code='observer_unavailable',
                            error='The external opener observer is unavailable.')
            return result

    def _detach(self):
        if self.job is not None:
            assoc = _Association()
            _associate(int(self.job), win32job.JobObjectAssociateCompletionPortInformation,
                       ctypes.byref(assoc), ctypes.sizeof(assoc))
            self.job = None

    def close(self):
        with self.changed:
            self._detach()
            self.changed.notify_all()
            if self.thread is None:
                self.port.Close()
                self.port = None
                return
            if self.port is not None:
                try:
                    win32file.PostQueuedCompletionStatus(self.port, 0, 0, None)
                except pywintypes.error:
                    pass  # The bounded dequeue also checks for shutdown.
        self.thread.join(timeout=.25)
