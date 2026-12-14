"""Observe xdg-open calls in a single managed Linux client environment."""
from collections import deque
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import select
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from urllib.parse import urlsplit


@contextmanager
def _address(work, name='opens.sock'):
    # sockaddr_un is limited to 108 bytes, even when the client's temporary directory is deep.
    directory = os.open(work, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield f'/proc/self/fd/{directory}/{name}'
    finally:
        os.close(directory)


class LinuxOpens:
    def __init__(self, work):
        self.identity = uuid.uuid4().hex
        self.events = deque(maxlen=100)
        self.lock = threading.Lock()
        self.failed = False
        with ExitStack() as resources:
            self.channel = resources.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
            with _address(work) as address:
                self.channel.bind(address)
            resources.callback((work / 'opens.sock').unlink, missing_ok=True)
            self.channel.setblocking(False)
            # Closing the writer wakes the reader immediately, including when no links were opened.
            stop, writer = os.pipe()
            resources.callback(os.close, stop)
            worker = threading.Thread(target=self._listen, args=(stop,), name='testpilot-external-opens', daemon=True)
            try:
                worker.start()
            except BaseException:
                os.close(writer)
                raise
            resources.callback(worker.join)
            resources.callback(os.close, writer)
            self.resources = resources.pop_all()

    def _listen(self, stop):
        try:
            while True:
                ready, _, _ = select.select([stop, self.channel], [], [])
                if stop in ready:
                    return
                with self.lock:
                    self._drain()
        except OSError:
            self.failed = True

    def _drain(self):
        # Bound each turn so a burst cannot starve a read or shutdown.
        for _ in range(128):
            try:
                data = self.channel.recv(8193)
            except BlockingIOError:
                return True
            if len(data) > 8192:
                continue
            try:
                target = data.decode('utf8')
            except UnicodeDecodeError:
                continue
            status = None
            if target.startswith('\0'):
                status, _, target = target[1:].partition('\0')
                if status not in ('recorded', 'started', 'launch_failed'):
                    continue
            if len(target) > 2048 or any(ord(char) < 32 for char in target):
                continue
            # The wrapper sends a public URL, a basename, or a scheme. Validate before retaining it.
            if any(c in target for c in '/?#'):
                if not target.startswith(('http://', 'https://')) or public_target(target) != target:
                    continue
            sequence = self.events[-1][0] + 1 if self.events else 1
            self.events.append((sequence, target, status) if status else (sequence, target))
        return False

    def read(self, cursor):
        try:
            position = cursor_position(self.identity, cursor)
        except ValueError as exc:
            return dict(ok=False, code='invalid_cursor', error=str(exc))
        with self.lock:
            if not self.failed:
                try:
                    # Include events already sent before the cursor was requested.
                    deadline = time.monotonic() + .2
                    while not self._drain():
                        if time.monotonic() >= deadline:
                            return dict(ok=False, observer_available=False, code='observer_unavailable',
                                        error='Could not establish an observation boundary. Retry reading external opens.')
                    return page(self.identity, self.events, position)
                except OSError:
                    self.failed = True
        return dict(ok=False, observer_available=False, code='observer_unavailable', error='The external opener observer is unavailable.')

    def close(self):
        self.resources.close()


_OWNER_ENV = 'TESTPILOT_EXTERNAL_OPENS'


def prepare(work, mode='forward', *, detached=False, verify=False):
    real = shutil.which('xdg-open')
    if not real and mode == 'open':
        raise OSError('external_open_mode=open requires xdg-open.')
    if not real and mode == 'forward':
        return None, None
    if real:
        real = os.path.abspath(real)
    directory = work / 'open-bin'
    directory.mkdir(mode=0o700)
    wrapper = directory / 'xdg-open'
    module = Path(__file__).resolve()
    command = [sys.executable, str(module), str(work), real or '',
               'open-detached' if detached else mode]
    wrapper.write_text('#!/bin/sh\nexec ' + shlex.join(command) + ' "$@"\n', encoding='utf8')
    wrapper.chmod(0o700)
    environment = dict(os.environ, PATH=str(directory) + os.pathsep + os.environ.get('PATH', ''))
    if verify:
        environment[_OWNER_ENV] = str(work)
    observer = LinuxOpens(work)
    if verify:
        observer.executables = (wrapper, Path(sys.executable), *([Path(real).absolute()] if real else []))
        observer.module = module
    return observer, environment


def _launch_processes(work, *, one_c_only=False):
    import psutil
    if one_c_only:
        from _client_process import is_linux_client_candidate
    for process in psutil.process_iter(['name'] if one_c_only else []):
        if one_c_only and not is_linux_client_candidate(process.info['name']):
            continue
        try:
            if one_c_only:
                # process_iter may still hold the previous process for a reused PID.
                process = psutil.Process(process.pid)
            if process.environ().get(_OWNER_ENV) == str(work):
                yield process
        except psutil.Error:
            continue


def launched_listener(work, port, deadline):
    """Find the real client by the private launch environment and its listening socket."""
    import psutil
    from _client_process import is_linux_client_process

    while time.monotonic() < deadline:
        candidates = []
        for process in _launch_processes(work, one_c_only=True):
            if time.monotonic() >= deadline:
                break
            try:
                created = process.create_time()
                if not any(n.status == psutil.CONN_LISTEN and n.laddr.port == port
                           for n in process.net_connections(kind='tcp')):
                    continue
                current = psutil.Process(process.pid)
                if current.create_time() == created and is_linux_client_process(current):
                    candidates.append(current)
            except psutil.Error:
                continue
        remaining = deadline - time.monotonic()
        if remaining <= 0 or len(candidates) > 1:
            break
        if len(candidates) == 1:
            return candidates[0]
        time.sleep(min(.1, remaining))
    raise OSError('Could not verify the local 1C process for external_open_mode=auto.')


def _namespace_path(root, filename):
    """Resolve absolute symlinks within the client's root, not the controller's."""
    relative = deque(filename.parts[1:])
    resolved = []
    links = 0
    while relative:
        component = relative.popleft()
        if component == '..':
            if resolved:
                resolved.pop()
            continue
        path = root.joinpath(*resolved, component)
        if path.is_symlink():
            links += 1
            if links > 40:
                raise OSError('Could not resolve a path in the launched client.')
            link = path.readlink()
            if link.is_absolute():
                resolved.clear()
            relative.extendleft(reversed(link.parts[1:] if link.is_absolute() else link.parts))
        else:
            resolved.append(component)
    return root.joinpath(*resolved)


def _namespace_executable(root, path):
    candidate = _namespace_path(root, path)
    return candidate if candidate.is_file() and os.access(candidate, os.X_OK) else None


def _find_executable(root, cwd, environment, name):
    for directory in os.get_exec_path(environment):
        executable = _namespace_executable(root, cwd / directory / name)
        if executable is not None:
            return executable
    return None


def _interpreter(executable):
    """Get the interpreter of a script or the PT_INTERP of an ELF executable."""
    with executable.open('rb') as stream:
        head = stream.read(256)
        if head.startswith(b'#!'):
            line = head.partition(b'\n')[0][2:].strip(b' \t')
            name, _, argument = line.replace(b'\t', b' ').partition(b' ')
            if not name:
                raise OSError('Invalid external opener interpreter.')
            return os.fsdecode(name), os.fsdecode(argument.lstrip(b' '))
        if len(head) < 64 or head[:4] != b'\x7fELF' or head[4] not in (1, 2) or head[5] not in (1, 2):
            raise OSError('The external opener is not an executable Linux program.')
        endian = '<' if head[5] == 1 else '>'
        wide = head[4] == 2
        word = 'Q' if wide else 'I'
        offset, = struct.unpack_from(endian + word, head, 32 if wide else 28)
        entry_size, count = struct.unpack_from(endian + 'HH', head, 54 if wide else 42)
        size = os.fstat(stream.fileno()).st_size
        if count and (entry_size < (56 if wide else 32) or count > 4096 or offset + entry_size*count > size):
            raise OSError('Invalid external opener program headers.')
        for index in range(count):
            stream.seek(offset + index*entry_size)
            entry = stream.read(56 if wide else 32)
            if len(entry) < (56 if wide else 32):
                raise OSError('Incomplete external opener program headers.')
            if struct.unpack_from(endian + 'I', entry)[0] == 3:  # PT_INTERP
                start, = struct.unpack_from(endian + word, entry, 8 if wide else 4)
                size, = struct.unpack_from(endian + word, entry, 32 if wide else 16)
                if not 1 < size <= 4096:
                    raise OSError('Invalid external opener dynamic loader.')
                stream.seek(start)
                name = stream.read(size)
                if len(name) != size or not name.endswith(b'\0'):
                    raise OSError('Incomplete external opener dynamic loader path.')
                return os.fsdecode(name[:-1]), ''
    return None, ''


def _verify_executable(root, cwd, environment, executable, depth=0):
    if executable is None or depth > 4:
        raise OSError('The launched client cannot execute the external opener or its interpreter.')
    loader, argument = _interpreter(executable)
    if loader is None:
        return
    interpreter = Path(loader)
    if not interpreter.is_absolute():
        raise OSError('The external opener interpreter needs an absolute path.')
    _verify_executable(root, cwd, environment, _namespace_executable(root, interpreter), depth+1)
    if interpreter.name == 'env' and argument:
        try:
            words = shlex.split(argument[3:]) if argument.startswith('-S ') else [argument]
        except ValueError as exc:
            raise OSError('Invalid external opener interpreter arguments.') from exc
        environment = dict(environment)
        while words and '=' in words[0] and not words[0].startswith('-'):
            name, value = words.pop(0).split('=', 1)
            environment[name] = value
        if words and not words[0].startswith('-'):
            program = _find_executable(root, cwd, environment, words[0])
            _verify_executable(root, cwd, environment, program, depth+1)


def verify_environment(work, process, observer):
    """Check executable lookup and shared files from the actual client's mount namespace."""
    import psutil
    prefix = Path('/proc') / str(process.pid)
    root = prefix / 'root'
    try:
        environment = process.environ()
        cwd = Path(process.cwd())
        expected = work / 'open-bin' / 'xdg-open'
        resolved = _find_executable(root, cwd, environment, 'xdg-open')
    except (OSError, ValueError, psutil.Error):
        raise OSError('Could not read the launched client’s executable search path.') from None
    if resolved is None or not os.path.samefile(expected, resolved):
        raise OSError('The launched client does not resolve xdg-open to the Testpilot wrapper.')
    for path in observer.executables:
        _verify_executable(root, cwd, environment, _namespace_executable(root, path))
    for path in (expected, observer.module, work / 'opens.sock'):
        if not os.path.samefile(path, _namespace_path(root, path)):
            raise OSError('The launched client cannot access the external opener channel or wrapper.')


def _process_exited(process):
    import psutil
    try:
        return not process.is_running() or process.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def stop_owned(process):
    import psutil
    if process is not None and not _process_exited(process):
        try:
            process.kill()  # psutil also checks the captured PID creation time.
            process.wait(timeout=10)
        except psutil.NoSuchProcess:
            pass
        except psutil.Error as exc:
            raise OSError('Could not stop the verified 1C process.') from exc


def stop_startup(work):
    """Release children that still own the private environment before readiness."""
    deadline = time.monotonic() + 10
    while True:
        processes = list(_launch_processes(work))
        if not processes:
            return
        for process in processes:
            stop_owned(process)
        if time.monotonic() >= deadline:
            raise OSError('The unfinished launch still owns external opener resources.')


class DesktopOpens:
    """Observe at the controller, retain the wrapper for the life of the GUI client."""

    def __init__(self):
        self.work = Path(tempfile.mkdtemp(prefix='1c-testpilot-open-'))
        self.process = self.keeper = None
        try:
            self.observer, self.environment = prepare(self.work, mode='open', detached=True, verify=True)
        except BaseException:
            shutil.rmtree(self.work)
            raise

    def verify(self, port, deadline):
        self.process = launched_listener(self.work, port, deadline)
        verify_environment(self.work, self.process, self.observer)
        identity = self.work.stat()
        self.keeper = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--watch',
            str(self.work), str(identity.st_dev), str(identity.st_ino), str(self.process.pid),
            repr(self.process.create_time())], start_new_session=True, close_fds=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def matches(self, client):
        from _screenshots import CaptureError, resolve_process
        if self.process is None or self.poll() is not None:
            return False
        try:
            return resolve_process(client) == (self.process.pid, self.process.create_time())
        except CaptureError:
            return False

    def poll(self):
        return 0 if self.process is None or _process_exited(self.process) else None

    def read(self, cursor):
        if self.poll() is not None:
            return dict(ok=True, observer_available=False)
        return self.observer.read(cursor)

    def close(self):
        self.observer.close()

    def stop(self):
        if self.process is None:
            stop_startup(self.work)
        else:
            stop_owned(self.process)

    def finish(self):
        self.close()
        if self.keeper is not None:
            try:
                self.keeper.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass  # The independent owner will finish cleaning this directory.
        if (self.keeper is None or self.keeper.poll() is not None) and self.work.exists():
            shutil.rmtree(self.work)


def _watch(work, device, inode, pid, created):
    import psutil
    try:
        process = psutil.Process(pid)
        if process.create_time() == created:
            while not _process_exited(process):
                time.sleep(.2)
    except psutil.NoSuchProcess:
        pass
    try:
        actual = work.lstat()
        if (actual.st_dev, actual.st_ino) == (device, inode):
            shutil.rmtree(work)
    except FileNotFoundError:
        pass


def cursor_position(owner, cursor):
    if cursor is None:
        return 0
    identity, _, number = cursor.partition(':')
    if identity == owner and number.isascii() and number.isdecimal() and len(number) <= 18:
        return int(number)
    raise ValueError('Use next_cursor from this client.')


def page(owner, rows, position):
    last = rows[-1][0] if rows else 0
    if position > last:
        return dict(ok=False, code='invalid_cursor', error='The cursor exceeds the last observed event.')
    events = []
    for sequence, value, *status in rows:
        if sequence > position:
            event = dict(sequence=sequence, target=value)
            if status:
                event['status'] = status[0]
            events.append(event)
    return dict(ok=True, observer_available=True, events=events,
                next_cursor=f'{owner}:{last}',
                dropped=max(0, rows[0][0]-position-1) if rows else 0)


def public_target(value):
    scheme, _, rest = value.partition(':')
    if scheme.lower() in ('http', 'https'):
        # Remove private arguments before passing anything to urllib's cached parser.
        address = rest.partition('?')[0].partition('#')[0]
        if not address.startswith('//') or '\\' in address or any(ord(c) < 32 for c in address):
            return None
        authority, slash, path = address[2:].partition('/')
        host = authority.rsplit('@', 1)[-1]
        try:
            if not host or not urlsplit('//' + host).hostname:
                return None
        except ValueError:
            return None
        return (scheme.lower() + '://' + host + slash + path)[:2048]
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    return (Path(parts.path).name if parts.scheme in ('', 'file') else parts.scheme + ':')[:2048]


def _register(work, target, status=None):
    if target is None:
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender, _address(work) as address:
            sender.settimeout(.2)
            sender.connect(address)
            event = target if status is None else '\0' + status + '\0' + target
            payload = event.encode('utf8')
            return sender.send(payload) == len(payload)
    except (OSError, ValueError):
        return False


def forward(work, real, args, mode='forward'):
    target = public_target(args[0]) if len(args) == 1 and not args[0].startswith('-') else None
    if mode == 'record':
        return 0 if _register(work, target, 'recorded') else 2
    # A viewer can launch another xdg-open. Restore the search path it would normally inherit.
    wrapper = str(Path(work) / 'open-bin')
    os.environ['PATH'] = os.pathsep.join(p for p in os.get_exec_path() if p != wrapper)
    if mode in ('open', 'open-detached'):
        try:
            # Keep the new child under the isolated desktop supervisor. Do not retain
            # the opener's input/output or any protocol descriptors in the child.
            subprocess.Popen([real, *args], close_fds=True, start_new_session=mode == 'open-detached', stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            _register(work, target, 'launch_failed')
            return 1
        _register(work, target, 'started')
        return 0
    _register(work, target)
    os.execv(real, [real, *args])


if __name__ == '__main__':
    if sys.argv[1] == '--watch':
        _watch(Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]), float(sys.argv[6]))
        sys.exit(0)
    sys.exit(forward(sys.argv[1], sys.argv[2], sys.argv[4:], mode=sys.argv[3]))
