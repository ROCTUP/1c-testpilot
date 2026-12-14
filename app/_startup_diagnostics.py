"""Bounded output capture for an owned launch. No commands to the test client.

On a default desktop a small detached reader owns the pipes (the application
may outlive its controller). Isolated launches use their existing owner: local
reader threads on Windows, the display supervisor on Linux.
"""
import base64
import codecs
import json
import locale
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time

from _launch_config import Redactor, scan, safe_urls


RAW_LIMIT = 64 * 1024                 # per source, including redaction context
STREAM_LIMIT = 4 * 1024                # delivered UTF-8 bytes per stream
PLATFORM_LIMIT = 8 * 1024
_SIDECAR_LIMIT = 4 * RAW_LIMIT
_NAMES = ('platform.out', 'streams.json', 'streams.tmp', 'ready', 'discard', 'done', 'unavailable')


def _regular(info):
    return stat.S_ISREG(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400


def _identity(info):
    return info.st_dev, info.st_ino


class Directory:
    def __init__(self, path=None, identity=None):
        self.path = Path(tempfile.mkdtemp(prefix='1c-testpilot-startup-') if path is None else path)
        # Python versions before 3.13 do not enforce mkdtemp's 0700 mode
        # on Windows. Restrict our NEW directory even with a shared TEMP.
        if path is None and os.name == 'nt':
            try:
                import ntsecuritycon
                import win32api
                import win32security as security
                token = security.OpenProcessToken(win32api.GetCurrentProcess(), security.TOKEN_QUERY)
                try:
                    sid = security.GetTokenInformation(token, security.TokenUser)[0]
                    dacl = security.ACL()
                    dacl.AddAccessAllowedAceEx(security.ACL_REVISION_DS, 3, ntsecuritycon.FILE_ALL_ACCESS, sid)
                    security.SetNamedSecurityInfo(str(self.path), security.SE_FILE_OBJECT,
                        security.DACL_SECURITY_INFORMATION | security.PROTECTED_DACL_SECURITY_INFORMATION,
                        None, None, dacl, None)
                finally:
                    token.Close()
            except Exception as exc:
                self.path.rmdir()
                raise OSError('Could not create private startup capture.') from exc
        self.identity = _identity(self.path.lstat()) if identity is None else tuple(identity)
        if not self.valid():
            raise OSError('Startup capture directory is unavailable.')

    def valid(self):
        try:
            info = self.path.lstat()
            return (stat.S_ISDIR(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400
                    and _identity(info) == self.identity)
        except OSError:
            return False

    def descriptor(self):
        return dict(path=str(self.path), identity=self.identity)

    def open_read(self, name):
        if not self.valid() or name not in _NAMES:
            raise OSError('Startup capture is unavailable.')
        path = self.path / name
        expected = path.lstat()
        if not _regular(expected):
            raise OSError('Startup capture source is not a regular file.')
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
                     | getattr(os, 'O_NONBLOCK', 0))
        try:
            actual = os.fstat(fd)
            if not _regular(actual) or _identity(actual) != _identity(expected) or not self.valid():
                raise OSError('Startup capture source changed.')
            return os.fdopen(fd, 'rb')
        except BaseException:
            os.close(fd)
            raise

    def mark(self, name):
        if self.valid() and name in ('ready', 'discard', 'done', 'unavailable'):
            try:
                with (self.path / name).open('xb'):
                    pass
            except FileExistsError:
                pass

    def marked(self, name):
        return self.valid() and (self.path / name).is_file()

    def remove(self, name):
        if self.valid() and name in _NAMES:
            try:
                path = self.path / name
                if _regular(path.lstat()):
                    path.unlink()
            except FileNotFoundError:
                pass

    def cleanup(self):
        if not self.valid():
            return not self.path.exists()
        for name in _NAMES:
            try:
                self.remove(name)
            except OSError:
                pass  # The native /Out may still be locked.
        try:
            self.path.rmdir()        # Never recursively delete a directory or unknown files.
        except OSError:
            return False
        return True


class HeadTail:
    def __init__(self):
        self.head = bytearray()
        self.tail = bytearray()
        self.size = 0

    def feed(self, data):
        self.size += len(data)
        first = min(RAW_LIMIT // 2 - len(self.head), len(data))
        self.head.extend(data[:first])
        if first < len(data):
            self.tail.extend(data[first:])
            del self.tail[:max(0, len(self.tail) - RAW_LIMIT // 2)]

    def snapshot(self):
        return bytes(self.head), bytes(self.tail), self.size > RAW_LIMIT, self.size - len(self.tail)


class PipeDrain:
    def __init__(self, streams, directory=None):
        self.directory = directory
        self._lock = threading.Lock()
        self._buffers = {name: HeadTail() for name in streams}
        self._discarded = False
        self._errors = set()
        self._readers = []
        self._ended = threading.Event()
        self._publisher = None
        for name, stream in streams.items():
            thread = threading.Thread(target=self._drain, args=(name, stream), daemon=True)
            self._readers.append(thread)
            thread.start()
        if directory is not None:
            self._publisher = threading.Thread(target=self._publish, daemon=True)
            self._publisher.start()

    def _drain(self, name, stream):
        try:
            with stream:
                while True:
                    part = os.read(stream.fileno(), 65536)
                    if not part:
                        return
                    with self._lock:
                        if not self._discarded:
                            self._buffers[name].feed(part)
                    # Do not keep the last raw chunk while blocked on the
                    # next read, especially once capture is discard-only.
                    part = None
        except OSError:
            with self._lock:
                self._errors.add(name)

    def snapshot(self):
        with self._lock:
            return {name: b.snapshot() for name, b in self._buffers.items()}, bool(self._errors)

    def discard(self):
        with self._lock:
            self._discarded = True
            self._buffers.clear()
        if self.directory is not None:
            try:
                self.directory.mark('discard')
                self.directory.remove('streams.json')
            except OSError:
                pass

    def done(self):
        return not any(thread.is_alive() for thread in self._readers)

    def join(self, timeout):
        until = time.monotonic() + timeout
        for thread in self._readers:
            thread.join(max(0, until - time.monotonic()))
        if self._publisher is not None:
            self._publisher.join(max(0, until - time.monotonic()))

    def _publish(self):
        # File I/O never runs on a pipe reader, nor under the retention lock.
        previous = None
        while True:
            if self.directory.marked('discard'):
                self.discard()
            finished = self.done()
            snapshot, errors = self.snapshot()
            try:
                if self._discarded:
                    # Do not retain the previous raw snapshot or its base64
                    # serialization in this long-lived publisher's locals.
                    previous = None
                    data = None
                    self.directory.remove('streams.json')
                elif snapshot != previous or finished:
                    data = {name: [base64.b64encode(a).decode('ascii'), base64.b64encode(b).decode('ascii'), cut, offset]
                            for name, (a, b, cut, offset) in snapshot.items()}
                    if not self.directory.valid():
                        raise OSError('Startup capture directory changed.')
                    tmp = self.directory.path / 'streams.tmp'
                    self.directory.remove('streams.tmp')
                    with tmp.open('xb') as stream:
                        stream.write(json.dumps(dict(streams=data, partial=errors)).encode('ascii'))
                    os.replace(tmp, self.directory.path / 'streams.json')
                    previous = snapshot
                    data = None
                # Discard may have arrived after taking the snapshot and
                # before its atomic replacement, even on the last iteration.
                if self._discarded or self.directory.marked('discard'):
                    self.discard()
                    previous = data = None
                    snapshot = {}
                    self.directory.remove('streams.tmp')
                if finished:
                    self.directory.mark('done')
            except (OSError, ValueError):
                with self._lock:
                    self._errors.add('snapshot')
            if finished:
                self._ended.set()
                return
            time.sleep(.1)


def _read_snapshot(directory):
    with directory.open_read('streams.json') as stream:
        raw = stream.read(_SIDECAR_LIMIT + 1)
    if len(raw) > _SIDECAR_LIMIT:
        raise OSError('Startup output snapshot is too large.')
    data = json.loads(raw)
    return ({name: (base64.b64decode(a, validate=True), base64.b64decode(b, validate=True), cut, offset)
             for name, (a, b, cut, offset) in data['streams'].items() if name in ('stdout', 'stderr')}, data['partial'])


def _native_output(directory):
    with directory.open_read('platform.out') as stream:
        head = stream.read(RAW_LIMIT // 2)
        size = stream.seek(0, os.SEEK_END)
        offset = max(len(head), size - RAW_LIMIT // 2)
        stream.seek(offset)
        tail = stream.read(RAW_LIMIT // 2)
        return head, tail, size > RAW_LIMIT, offset


def _decode_parts(head, tail, cut, mask, tail_offset=0):
    prefix = head[:4]
    if prefix.startswith(b'\xff\xfe'):
        encoding = 'utf-16-le'
    elif prefix.startswith(b'\xfe\xff'):
        encoding = 'utf-16-be'
    elif prefix.startswith(b'\xef\xbb\xbf'):
        encoding = 'utf-8-sig'
    else:
        sample = head + tail
        if sample and sample[1::2].count(0) > len(sample) // 5:
            encoding = 'utf-16-le'
        elif sample and sample[::2].count(0) > len(sample) // 5:
            encoding = 'utf-16-be'
        else:
            try:
                if cut:
                    # Each retained boundary can split a UTF-8 character.
                    aligned = tail.lstrip(bytes(range(0x80, 0xc0)))
                    codecs.getincrementaldecoder('utf8')().decode(head, final=False)
                    codecs.getincrementaldecoder('utf8')().decode(aligned, final=False)
                    tail = aligned
                else:
                    sample.decode('utf8')
                encoding = 'utf8'
            except UnicodeError:
                preferred = locale.getpreferredencoding(False)
                encoding = ('cp1251' if preferred.lower().replace('-', '') in ('utf8', 'cp65001')
                            else 'mbcs' if os.name == 'nt' else preferred)
        if not encoding.startswith('utf-16') and b'\0' in head:
            # A BOM-less UTF-16 message dominated by Cyrillic can have few
            # NULs and still be byte-valid UTF-8 (with many control characters).
            candidate = 'utf-16-le' if head[1::2].count(0) >= head[::2].count(0) else 'utf-16-be'
            def readable(value):
                return sum(ch.isprintable() or ch in '\n\r\t' for ch in value) / max(1, len(value))
            if readable(head.decode(candidate, 'replace')) > readable(head.decode(encoding, 'replace')) + .15:
                encoding = candidate
    if not cut:
        return mask.text((head + tail).decode(encoding, 'replace').lstrip('\ufeff'))
    if encoding.startswith('utf-16') and tail_offset % 2:
        tail = tail[1:]
    a = head.decode(encoding, 'replace').lstrip('\ufeff').rstrip('\ufffd')
    b = tail.decode(encoding, 'replace').lstrip('\ufeff')
    # A truncated tail may begin inside an unknown, native-generated URL's
    # query. Do not expose an orphaned partial line as standalone diagnostics.
    if '\n' in b:
        b = b.split('\n', 1)[1]
    else:
        b = ''
    return mask.text(a, right=True) + '\n…\n' + mask.text(b, left=True)


def _clip(value, maximum):
    value = value.replace('\0', '').strip()
    data = value.encode('utf8', 'replace')
    if len(data) <= maximum:
        return value, False
    n = (maximum - 7) // 2
    return data[:n].decode('utf8', 'ignore') + '\n…\n' + data[-n:].decode('utf8', 'ignore'), True


def safe_error(exc):
    if isinstance(exc, (subprocess.TimeoutExpired, subprocess.CalledProcessError)):
        return type(exc).__name__ + ': the launch or cleanup process did not complete successfully.'
    return safe_urls(str(exc)) or type(exc).__name__


def running_owner(state):
    observer = state.get('_desktop_opens')
    return observer if observer is not None and observer.process is not None else state.get('launched_process')


def owner_exited(state):
    owner = running_owner(state)
    if owner is None:
        return False
    try:
        return owner.poll() is not None
    except (OSError, RuntimeError):
        return False  # Unknown OS state is not positive evidence of an exit.


def exit_details(state):
    owner = running_owner(state)
    if owner is None:
        return {}
    try:
        code = owner.poll()
    except (OSError, RuntimeError):
        return {}
    if type(code) is not int or owner is state.get('_desktop_opens'):
        return {}
    source = 'supervisor' if sys.platform == 'linux' and state.get('_isolated_process') is owner else 'launcher'
    if state.get('_launch_identity') and state.get('_real_peer') == state['_launch_identity']:
        if source != 'supervisor':
            source = 'client'
    return dict(process_exit_code=code, exit_code_source=source)


def process_identity(pid):
    import psutil
    if type(pid) is not int or pid <= 0:
        return None
    try:
        p = psutil.Process(pid)
        return p.pid, p.create_time()
    except (psutil.Error, TypeError, ValueError):
        return None


def peer_ownership(state, client):
    """Prove a match or a contradiction when the OS exposes the real peer.

    A different PID alone is not a contradiction for a container launcher.
    """
    import psutil
    from _screenshots import resolve_process, CaptureError
    try:
        peer = resolve_process(client)
    except (CaptureError, OSError, psutil.Error, ValueError):
        return 'unknown'
    if process_identity(peer[0]) != peer:
        return 'unknown'
    previous = state.get('_real_peer')
    if previous is not None:
        return 'matched' if previous == peer else 'mismatch'
    owner = state.get('_launch_identity')
    if owner == peer:
        state['_real_peer'] = peer
        return 'matched'
    observer = state.get('_desktop_opens')
    if observer is not None and observer.process is not None:
        if (observer.process.pid, observer.process.create_time()) == peer:
            state['_real_peer'] = peer
            return 'matched'
        return 'mismatch'
    isolated = state.get('_isolated_process')
    if os.name == 'nt' and isolated is not None and getattr(isolated, 'job', None) is not None:
        try:
            import win32api
            import win32job
            handle = win32api.OpenProcess(0x1000, False, peer[0])  # QUERY_LIMITED_INFORMATION
            try:
                belongs = win32job.IsProcessInJob(handle, isolated.job)
            finally:
                handle.Close()
            if belongs:
                state['_real_peer'] = peer
            return 'matched' if belongs else 'mismatch'
        except Exception:
            return 'unknown'
    try:
        parents = psutil.Process(peer[0]).parents()
        ancestors = {(p.pid, p.create_time()) for p in parents}
        supervisor = getattr(isolated, '_supervisor', None)
        if owner in ancestors or supervisor is not None and process_identity(supervisor.pid) in ancestors:
            state['_real_peer'] = peer
            return 'matched'
        if owner is not None and state.get('_launch_native_path'):
            p = psutil.Process(owner[0])
            if (p.create_time() == owner[1] and os.path.normcase(os.path.realpath(p.exe())) ==
                    os.path.normcase(state['_launch_native_path'])):
                # A native, tracked 1C process is not a generic launcher.
                return 'mismatch'
    except psutil.Error:
        pass
    return 'unknown'


class Capture:
    """The controller's sole interest in one launch's diagnostics."""
    def __init__(self, arguments, desktop, deadline, mask=None):
        self.mask = mask or Redactor(arguments)
        self.final = None
        self.directory = None
        self.worker = None
        self.local = None
        self.writers = None
        self.remote = False
        self.active = True
        self._lock = threading.RLock()
        self.owner_lock = threading.RLock()
        self._released = threading.Event()
        self._discard_requested = threading.Event()
        self._owner = None
        self._capture_status = 'unavailable'
        self.platform_mode = 'caller_managed' if any(n == 'out' for n, _ in scan(arguments.get('extra_args'))) else 'unavailable'
        try:
            self.directory = Directory()
        except OSError:
            return
        self.mask.hide_private_path(self.directory.path)
        if desktop == 'isolated' and sys.platform == 'linux':
            self.remote = True
            self._capture_status = 'available'
        else:
            self._prepare_pipes(desktop, deadline)
        if self.platform_mode != 'caller_managed':
            # A default client can outlive us. Without its independent drain
            # owner we cannot guarantee removal of a locked native /Out file.
            if sys.platform != 'linux' and (desktop == 'isolated' or self.worker is not None):
                self.platform_mode = 'file'
            elif self._capture_status == 'available':
                self.platform_mode = 'redirected_to_stdout'

    def _prepare_pipes(self, desktop, deadline):
        readers, writers = {}, {}
        try:
            for name in ('stdout', 'stderr'):
                read, write = os.pipe()
                readers[name], writers[name] = os.fdopen(read, 'rb', buffering=0), os.fdopen(write, 'wb', buffering=0)
            if desktop == 'isolated':
                self.local = PipeDrain(readers)
                readers = {}
            else:
                self.worker = _start_drain_worker(self.directory, readers, deadline)
            self.writers = writers
            writers = {}
            self._capture_status = 'available'
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            pass  # No writer has started. DEVNULL is the safe fallback.
        finally:
            for stream in (*readers.values(), *writers.values()):
                stream.close()

    def platform_args(self):
        if self.platform_mode == 'file':
            return ['/Out', str(self.directory.path / 'platform.out')]
        if self.platform_mode == 'redirected_to_stdout' and not self.remote:
            return ['/Out', '/dev/stdout']
        return []

    def streams(self):
        return self.writers or dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def supervisor_settings(self):
        return self.directory.descriptor() if self.remote else None

    def close_writers(self):
        for stream in (self.writers or {}).values():
            stream.close()
        self.writers = None

    def bind_owner(self, owner, identity=None):
        self._owner = owner
        self.close_writers()
        self.update_owner_identity(identity)
        threading.Thread(target=self._watch_exit, daemon=True).start()

    def update_owner_identity(self, identity):
        with self._lock:
            if not self._released.is_set() and self.worker is not None and identity is not None:
                self._control(dict(owner=identity))

    def _control(self, value):
        try:
            if self.worker is not None and self.worker.stdin is not None and not self.worker.stdin.closed:
                self.worker.stdin.write((json.dumps(value) + '\n').encode('ascii'))
                self.worker.stdin.flush()
        except (OSError, ValueError):
            self._capture_status = 'partial'

    def _watch_exit(self):
        while not self._released.wait(.15):
            try:
                with self.owner_lock:
                    exited = self._owner.poll() is not None
            except (OSError, RuntimeError):
                exited = False
            if not exited:
                if self._discard_requested.is_set():
                    self.discard()
                    self._discard_requested.clear()
                continue
            # Serialize final read/deletion with the caller stopping the job.
            with self._lock:
                if not self._released.is_set():
                    self.finalize()
            return

    def request_discard(self):
        """A successful readiness observation needs no filesystem I/O itself."""
        self._discard_requested.set()

    def snapshot(self):
        with self._lock:
            if self.final is not None:
                return dict(self.final)
            if self.mask is None:
                return {}
            output = {'platform_output_status': self.platform_mode}
            partial = self._capture_status != 'available'
            if self.worker is not None and self.worker.poll() is not None:
                partial = True  # A stale sidecar is not proof of a live reader.
            if self.remote and (self.directory.marked('unavailable') or not self.directory.marked('ready')):
                if self.platform_mode == 'redirected_to_stdout':
                    output['platform_output_status'] = 'unavailable'
                partial = True

            def retain(name, parts, maximum):
                head, tail, cut, offset = parts
                value, clipped = _clip(_decode_parts(head, tail, cut, self.mask, offset), maximum)
                # Redact the actual delivered text as well as the decoded raw
                # parts: normalization must never reconstruct a credential.
                value, clipped_again = _clip(self.mask.text(value), maximum)
                clipped |= clipped_again
                if value:
                    output[name] = value
                if cut or clipped:
                    output[name + '_truncated'] = True
                return bool(value)

            if self.platform_mode == 'file':
                try:
                    output['platform_output_status'] = 'captured' if retain('platform_output', _native_output(self.directory), PLATFORM_LIMIT) else 'empty'
                except FileNotFoundError:
                    output['platform_output_status'] = 'empty'
                except (OSError, UnicodeError, ValueError):
                    output['platform_output_status'] = 'unavailable'
            try:
                if self.local is not None:
                    streams, errors = self.local.snapshot()
                elif self.worker is not None or self.remote:
                    streams, errors = _read_snapshot(self.directory)
                else:
                    streams, errors = {}, True
                partial |= errors
                for name, parts in streams.items():
                    retain(name, parts, STREAM_LIMIT)
            except (OSError, ValueError, KeyError, UnicodeError, TypeError):
                partial = True
            if partial:
                output['output_capture_status'] = 'unavailable' if self._capture_status == 'unavailable' else 'partial'
            return output

    def discard(self):
        with self._lock:
            if self._released.is_set():
                return  # A natural exit already captured its final reason.
            self.active = False
            self.mask = None
            self.final = None
            if self.local is not None:
                self.local.discard()
            if self.directory is not None:
                try:
                    self.directory.mark('discard')
                    self.directory.remove('streams.json')
                except OSError:
                    pass
            self._control(dict(discard=True))

    def finalize(self):
        """Store only sanitized final output before the owned files disappear."""
        with self._lock:
            if self._released.is_set():
                return
            self.close_writers()
            if self.active:
                if self.local is not None:
                    self.local.join(.4)
                elif self.directory is not None and (self.worker is not None or self.remote):
                    until = time.monotonic() + .4
                    while not self.directory.marked('done') and time.monotonic() < until:
                        time.sleep(.02)
                self.final = self.snapshot()
            self.release(keep_final=True)

    def release(self, *, keep_final=False):
        with self._lock:
            self.close_writers()
            self.active = False
            self.mask = None
            if not keep_final:
                self.final = None
            self._released.set()
            if self.local is not None:
                self.local.discard()
            if self.worker is not None:
                # EOF means discard, not kill. A default client's writer may
                # still be alive when the MCP server exits.
                if self.worker.stdin is not None:
                    try:
                        self.worker.stdin.close()
                    except OSError:
                        pass
            elif self.directory is not None:
                self.directory.cleanup()

    def stopped_cleanup(self):
        """Only after the owning process/job was stopped; keep failed cleanup retryable."""
        if self.worker is not None:
            try:
                self.worker.wait(timeout=2)
            except subprocess.TimeoutExpired:
                return False
        return self.directory is None or self.directory.cleanup()


def enrich(result, capture):
    if capture is None:
        return result
    data = capture.snapshot()
    if not data:
        return result
    result['diagnostics'] = data
    for name, label in (('platform_output', 'Platform output'), ('stderr', 'Process stderr'),
                        ('stdout', 'Process stdout (including platform output)' if data.get('platform_output_status') == 'redirected_to_stdout'
                         else 'Process stdout')):
        if data.get(name):
            first = next((line.strip() for line in data[name].splitlines() if line.strip()), '')
            if first:
                result['error'] = result.get('error', 'The client did not start.').rstrip('.') + '. ' + label + ': ' + first[:500]
                break
    return result


def _start_drain_worker(directory, readers, deadline):
    args = [sys.executable, str(Path(__file__)), '--drain', json.dumps(directory.descriptor())]
    options = dict(stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    handles = []
    if os.name == 'nt':
        import msvcrt
        handles = [msvcrt.get_osfhandle(s.fileno()) for s in readers.values()]
        info = subprocess.STARTUPINFO(lpAttributeList={'handle_list': handles})
        options.update(startupinfo=info, creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
        for handle in handles:
            os.set_handle_inheritable(handle, True)
        args.extend(map(str, handles))
    else:
        fds = tuple(s.fileno() for s in readers.values())
        options.update(pass_fds=fds, start_new_session=True)
        args.extend(map(str, fds))
    worker = None
    try:
        worker = subprocess.Popen(args, **options)
        while time.monotonic() < deadline:
            if directory.marked('ready') and worker.poll() is None:
                return worker
            if worker.poll() is not None:
                break
            time.sleep(.015)
        raise OSError('Startup output reader could not be started.')
    except BaseException:
        if worker is not None:
            worker.kill()
            worker.wait(timeout=2)
            worker.stdin.close()
        raise
    finally:
        for handle in handles:
            os.set_handle_inheritable(handle, False)


def _worker(directory, handles):
    if os.name == 'nt':
        import msvcrt
        handles = [msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY) for h in handles]
    reader = PipeDrain({n: os.fdopen(h, 'rb', buffering=0) for n, h in zip(('stdout', 'stderr'), handles)}, directory)
    released = threading.Event()
    owner = []

    def control():
        try:
            for line in sys.stdin.buffer:
                message = json.loads(line)
                if 'owner' in message:
                    owner[:] = message['owner']
                if message.get('discard'):
                    reader.discard()
                    directory.mark('discard')
                    directory.remove('streams.json')
        finally:
            reader.discard()
            try:
                directory.mark('discard')
                directory.remove('streams.json')
            finally:
                released.set()

    threading.Thread(target=control, daemon=True).start()
    directory.mark('ready')
    # Keep draining for the lifetime of the writers, not the controller.
    while not reader.done():
        released.wait(.15)
        if released.is_set():
            time.sleep(.15)
    reader.join(1)
    released.wait()
    # A wrapper can exit before the actual client, and /Out may still be
    # locked. On Windows an unlocked owned file can be safely removed; never
    # remove another directory or signal any process based on a PID.
    if len(owner) == 2:
        import psutil
        pid, created = owner
        while True:
            try:
                p = psutil.Process(pid)
                if p.create_time() != created or not p.is_running() or p.status() == psutil.STATUS_ZOMBIE:
                    break
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                break
            except psutil.AccessDenied:
                break
            time.sleep(.3)
    for _ in range(20):
        if directory.cleanup():
            return
        time.sleep(.25)


if __name__ == '__main__' and len(sys.argv) == 5 and sys.argv[1] == '--drain':
    _worker(Directory(**json.loads(sys.argv[2])), list(map(int, sys.argv[3:])))
