"""Private Xvfb displays. A supervisor owns children and watches the server socket for EOF."""
import ctypes
import json
import os
from pathlib import Path
import select
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time

MAX_MESSAGE = 24 * 1024 * 1024
OPEN_OBSERVER_SOCKET = 'opens-read.sock'


def _send(channel, value):
    body = json.dumps(value).encode('utf8')
    if len(body) > MAX_MESSAGE:
        raise OSError('The isolated desktop response is too large.')
    channel.sendall(struct.pack('!I', len(body)) + body)


def _receive(channel, deadline=None, buffer=None):
    buffer = bytearray() if buffer is None else buffer

    def fill(size):
        while len(buffer) < size:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0: raise TimeoutError('Isolated desktop response timed out.')
                channel.settimeout(remaining)
            part = channel.recv(size - len(buffer))
            if not part:
                raise EOFError('The isolated desktop supervisor disconnected.')
            buffer.extend(part)

    fill(4)
    size, = struct.unpack_from('!I', buffer)
    if size > MAX_MESSAGE:
        raise OSError('The isolated desktop response is too large.')
    fill(4 + size)
    reply = json.loads(buffer[4:])
    buffer.clear()
    return reply


def _authority(path, number, cookie):
    # Xauthority: FamilyLocal, hostname, display number, protocol, opaque cookie.
    fields = [socket.gethostname().encode(), str(number).encode(), b'MIT-MAGIC-COOKIE-1', cookie]
    path.write_bytes(struct.pack('>H', 256) + b''.join(struct.pack('>H', len(f)) + f for f in fields))
    path.chmod(0o600)


def _read_display_number(ready, channel, deadline):
    """-displayfd is a pipe: one read need not contain its entire line."""
    data = bytearray()
    while b'\n' not in data:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise OSError('Xvfb did not start in time.')
        readable, _, _ = select.select([ready, channel], [], [], remaining)
        if channel in readable:
            raise EOFError('The server ended during display startup.')
        if ready not in readable:
            raise OSError('Xvfb did not start in time.')
        part = os.read(ready, 32 - len(data))
        if not part:
            break
        data.extend(part)
        if len(data) >= 32:
            raise OSError('Xvfb returned an invalid display number.')
    number = bytes(data).strip()
    if not number.isdigit():
        raise OSError('Xvfb could not create the isolated display.')
    return number.decode('ascii')


class IsolatedProcess:
    def __init__(self, args=None, *, deadline=None, history_port=None, external_open_mode='forward', verify_open_port=None,
                 startup_capture=None, capture_platform_output=False, screen_resolution=None):
        self.args, self.pid, self.returncode = args, None, None
        self._lock = threading.Lock()
        self._reply_buffer = bytearray()
        self._pending_reply = False
        self._channel = self._supervisor = None
        if args is not None:
            try:
                self.start(args, deadline=deadline, history_port=history_port, external_open_mode=external_open_mode,
                           verify_open_port=verify_open_port, startup_capture=startup_capture,
                           capture_platform_output=capture_platform_output,screen_resolution=screen_resolution)
            except BaseException as exc:
                try:
                    self.close()
                except Exception as cleanup_error:
                    exc.owner = self
                    raise exc from cleanup_error
                raise

    def start(self, args, *, deadline=None, history_port=None, external_open_mode='forward', verify_open_port=None,
              startup_capture=None, capture_platform_output=False,screen_resolution=None):
        xvfb = shutil.which('Xvfb')
        if xvfb is None:
            raise OSError('Isolated launch requires Xvfb. Install xvfb (Debian/Ubuntu: sudo apt install xvfb).')
        self.args = args
        self._channel, child = socket.socketpair()
        self._supervisor = None
        try:
            self._supervisor = subprocess.Popen([sys.executable, str(Path(__file__)), '--supervisor', str(child.fileno())],
                pass_fds=(child.fileno(),), start_new_session=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            child.close()
            remaining = 20 if deadline is None else min(20, deadline - time.monotonic())
            if verify_open_port is not None and deadline is not None:
                remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Test-client startup deadline expired.')
            result = self._request(dict(action='start', args=args, xvfb=xvfb, history_port=history_port,
                                        external_open_mode=external_open_mode, verify_open_port=verify_open_port,
                                        startup_capture=startup_capture, capture_platform_output=capture_platform_output,
                                        screen_resolution=screen_resolution,
                                        deadline=time.monotonic() + remaining), remaining)
            if not result.get('ok'):
                raise OSError(result.get('error', 'The isolated display could not be started.'))
            self.pid, self.created = result['pid'], result['created']
            self.screen_resolution=result.get('screen_resolution')
            self._open_observer = result.get('open_observer')
        finally:
            child.close()

    def _request(self, message, timeout):
        deadline = time.monotonic() + timeout
        if not self._lock.acquire(timeout=max(0., timeout)):
            raise TimeoutError('The isolated desktop is busy.')
        try:
            if self._channel is None:
                raise OSError('The isolated desktop is no longer available.')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('The isolated desktop request expired.')
            try:
                if self._pending_reply:
                    _receive(self._channel, deadline, self._reply_buffer)
                    self._pending_reply = False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('The isolated desktop request expired.')
                self._channel.settimeout(remaining)
                try:
                    _send(self._channel, message)
                except TimeoutError as exc:
                    raise OSError('The request could not be sent in full.') from exc
                self._pending_reply = True
                result = _receive(self._channel, deadline, self._reply_buffer)
                self._pending_reply = False
                return result
            except TimeoutError:
                # The worker may finish after the caller times out. Drain its
                # framed result before using the channel again.
                raise
            except (EOFError, ValueError, OSError) as exc:
                # A broken exchange cannot be reused for a later command.
                self._channel.close()
                self._channel = None
                raise OSError('The isolated desktop supervisor did not respond.') from exc
        finally:
            self._lock.release()

    def poll(self):
        if self._supervisor is not None:
            self.returncode = self._supervisor.poll()
        return self.returncode

    def wait(self, timeout=20):
        if self._supervisor is not None:
            self.returncode = self._supervisor.wait(timeout=timeout)
        return self.returncode

    def close(self):
        with self._lock:
            if self._channel is not None:
                self._channel.close()
                self._channel = None
        self.wait()
        if self.returncode not in (None, 0):
            # The supervisor also exits with the client's code. Its cleanup runs in finally.
            if self.returncode == 125:
                raise OSError('Could not release all isolated desktop resources.')

    def call(self, action, request, timeout=10):
        from _screenshots import CaptureError
        if action not in ('screenshot', 'keyboard', 'clipboard', 'external_opens', 'html_desktop', 'window_geometry'):
            raise OSError('This isolated desktop operation is not supported on Linux.')
        if self.poll() is not None:
            raise CaptureError('screenshot_desktop_unavailable', 'The isolated desktop is no longer running.')
        if action == 'external_opens':
            return self._read_open_events(request, timeout)
        bounded = (action in ('clipboard', 'html_desktop', 'window_geometry') or
                   action == 'screenshot' and request.get('html_proof') is not None or
                   action == 'keyboard' and request.get('lease') is not None)
        message = dict(action=action, request=request, timeout=timeout, launch_pid=self.pid, launch_created=self.created)
        if bounded:
            message['deadline'] = time.monotonic() + timeout
        try:
            # The launcher may be a wrapper. The capture helper validates the connected
            # process separately and only reads its windows on this private display.
            result = self._request(message, timeout if bounded else timeout + 3)
        except TimeoutError as exc:
            raise subprocess.TimeoutExpired(action, timeout) from exc
        except OSError as exc:
            raise CaptureError('screenshot_desktop_unavailable',
                               'The isolated desktop supervisor is unavailable. Restart the test client.') from exc
        if result.get('timed_out'):
            raise subprocess.TimeoutExpired('screenshot', timeout)
        return result

    def _read_open_events(self, request, timeout):
        from _external_opens import _address
        if self._open_observer is None:
            return dict(ok=True, observer_available=False)
        deadline = time.monotonic() + timeout
        # A timed-out observation closes only its request socket. The supervisor
        # continues owning the desktop through the original control channel.
        with socket.socket(socket.AF_UNIX) as channel, _address(self._open_observer, OPEN_OBSERVER_SOCKET) as address:
            channel.settimeout(timeout)
            channel.connect(address)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('External openings read timed out.')
            channel.settimeout(remaining)
            _send(channel, dict(cursor=request['cursor']))
            try:
                return _receive(channel, deadline)
            except EOFError as exc:
                raise OSError('The external opener observer disconnected.') from exc


def _reply_open_events(listener, opens):
    try:
        connection, _ = listener.accept()
        with connection:
            connection.settimeout(.25)
            message = _receive(connection, time.monotonic() + .25)
            if not isinstance(message, dict):
                return
            cursor = message.get('cursor')
            if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 64):
                _send(connection, dict(ok=False, code='invalid_cursor', error='Use next_cursor from get_external_opens.'))
                return
            connection.settimeout(.25)
            _send(connection, opens.read(cursor))
    except (EOFError, OSError, ValueError):
        # A reader can cancel without affecting the client or subsequent reads.
        pass


def _subreaper():
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), 'Could not supervise isolated client processes.')


def _cleanup(xvfb):
    """Only descendants of this dedicated supervisor; reap adopted orphan children too."""
    import psutil
    current = psutil.Process()
    started = time.monotonic()
    deadline = started + 5
    while time.monotonic() < deadline:
        children = current.children(recursive=True)
        for child in children:
            try:
                if xvfb is not None and child.pid == xvfb.pid and time.monotonic() - started < 1:
                    child.terminate()  # X server removes its socket and lock on normal termination.
                else:
                    child.kill()
            except psutil.NoSuchProcess:
                pass
        # Do not reap live group leaders before signalling their descendants.
        while True:
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
                if not pid: break
            except ChildProcessError:
                return
        time.sleep(.05)
    raise OSError('Some isolated desktop processes did not stop.')


def _display_files(number, pid):
    """Remember only the files created by this X server, including their inode identities."""
    lock = Path('/tmp/.X' + number + '-lock')
    sock = Path('/tmp/.X11-unix/X' + number)
    result = []
    for path, expected in ((lock, stat.S_ISREG), (sock, stat.S_ISSOCK)):
        try:
            info = path.lstat()
        except FileNotFoundError:
            # Xorg's -displayfd mode may omit the traditional lock file.
            if path == lock: continue
            raise
        if info.st_uid != os.getuid() or not expected(info.st_mode):
            raise OSError('Xvfb display ownership could not be established.')
        if path == lock and int(path.read_text().strip()) != pid:
            raise OSError('The Xvfb lock belongs to another process.')
        result.append((path, info.st_dev, info.st_ino))
    return result


def _release_display_files(files):
    for path, device, inode in files:
        try:
            info = path.lstat()
            if (info.st_dev, info.st_ino) == (device, inode):
                path.unlink()
        except FileNotFoundError:
            pass


def _supervise(channel):
    from Xlib import display
    from Xlib.ext import composite
    import psutil
    _subreaper()
    work = None; xvfb = None; desktop = None; files = []
    opens = observer_listener = None
    verified_client = None
    verify_port = None
    capture_dir = drain = None
    controller = (os.getppid(), None)
    try:
        message = _receive(channel)
        if message.get('action') != 'start':
            raise ValueError('Expected an isolated client launch.')
        if message.get('startup_capture') is not None:
            from _startup_diagnostics import Directory
            capture_dir = Directory(**message['startup_capture'])
            try:
                p = psutil.Process(controller[0])
                controller = (p.pid, p.create_time())
            except psutil.Error:
                pass
        work = Path(tempfile.mkdtemp(prefix='1c-testpilot-'))
        authority = work / 'Xauthority'
        cookie = os.urandom(16)
        _authority(authority, '', cookie)
        ready, notify = os.pipe()
        try:
            resolution=message.get('screen_resolution') or [1920,1080]
            from _window_geometry import valid_resolution
            if not valid_resolution(resolution):
                raise ValueError('Invalid isolated screen resolution.')
            xvfb = subprocess.Popen([message['xvfb'], '-displayfd', str(notify), '-screen', '0', f'{resolution[0]}x{resolution[1]}x24',
                '-nolisten', 'tcp', '-auth', str(authority), '-noreset'], pass_fds=(notify,),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            os.close(notify); notify = None
            number = _read_display_number(ready, channel, min(time.monotonic() + 10, message['deadline']))
            files = _display_files(number, xvfb.pid)
        finally:
            os.close(ready)
            if notify is not None: os.close(notify)
        _authority(authority, number, cookie)
        # This process is dedicated to one client, never the MCP server's environment.
        os.environ.update(DISPLAY=':' + number, XAUTHORITY=str(authority), GDK_BACKEND='x11', QT_QPA_PLATFORM='xcb')
        for key in ('WAYLAND_DISPLAY', 'DBUS_SESSION_BUS_ADDRESS', 'SESSION_MANAGER'):
            os.environ.pop(key, None)
        desktop = display.Display()
        actual_resolution=[desktop.screen().width_in_pixels,desktop.screen().height_in_pixels]
        if actual_resolution!=resolution or time.monotonic()>=message['deadline']:
            raise OSError('The requested isolated screen resolution could not be confirmed.')
        if not desktop.has_extension('Composite') or not desktop.has_extension('X-Resource'):
            raise OSError('Xvfb lacks the Composite or X-Resource extension required for screenshots.')
        desktop.screen().root.composite_redirect_subwindows(composite.RedirectAutomatic)
        desktop.sync()
        import _external_opens
        open_mode = message.get('external_open_mode', 'forward')
        verify_port = message.get('verify_open_port')
        try:
            settings = {'verify': True} if verify_port is not None else {}
            opens, environment = _external_opens.prepare(work, mode=open_mode, **settings)
        except (OSError, RuntimeError):
            if open_mode != 'forward':
                raise
            environment = None
        if opens is not None:
            observer_listener = socket.socket(socket.AF_UNIX)
            with _external_opens._address(work, OPEN_OBSERVER_SOCKET) as address:
                observer_listener.bind(address)
            observer_listener.listen(2)
            observer_listener.setblocking(False)
        if message.get('history_port'):
            environment = dict(os.environ if environment is None else environment,
                               WEBKIT_INSPECTOR_SERVER='127.0.0.1:'+str(message['history_port']))
        args = message['args']
        writers = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if capture_dir is not None:
            from _startup_diagnostics import PipeDrain
            readers, pipes = {}, {}
            try:
                for name in writers:
                    read, write = os.pipe()
                    readers[name], pipes[name] = os.fdopen(read, 'rb', buffering=0), os.fdopen(write, 'wb', buffering=0)
                drain = PipeDrain(readers, capture_dir)
                readers = {}
                writers = pipes
                pipes = {}
                if message.get('capture_platform_output'):
                    args = args + ['/Out', '/dev/stdout']
                try:
                    capture_dir.mark('ready')
                except OSError:
                    pass  # A failed capture-status file must not prevent launch.
            except (OSError, RuntimeError):
                try:
                    capture_dir.mark('unavailable')
                except OSError:
                    pass
            finally:
                for stream in (*readers.values(), *pipes.values()):
                    stream.close()
        try:
            client = subprocess.Popen(args, env=environment, stdin=subprocess.DEVNULL, **writers)
        finally:
            if drain is not None:
                for stream in writers.values():
                    stream.close()
        created = psutil.Process(client.pid).create_time()
        if verify_port is not None:
            verified_client = _external_opens.launched_listener(work, verify_port, message['deadline'])
            _external_opens.verify_environment(work, verified_client, opens)
        _send(channel, dict(ok=True, pid=client.pid, created=created, screen_resolution=actual_resolution,
                            open_observer=str(work) if opens else None))
        watched = [channel] if observer_listener is None else [channel, observer_listener]
        while True:
            code = client.poll()
            if verified_client is not None and _external_opens._process_exited(verified_client):
                return 0
            if verified_client is None and code is not None:
                return code if 0 <= code < 125 else 1
            if xvfb.poll() is not None:
                raise OSError('The isolated display stopped unexpectedly.')
            ready, _, _ = select.select(watched, [], [], .2)
            if channel not in ready:
                if observer_listener in ready:
                    _reply_open_events(observer_listener, opens)
                continue
            message = _receive(channel)
            request = message.get('request', {})
            action = message.get('action')
            if (action not in ('screenshot', 'keyboard', 'html_desktop','window_geometry', 'clipboard') or message.get('launch_pid') != client.pid
                    or message.get('launch_created') != created):
                raise ValueError('The request does not belong to this isolated client.')
            try:
                payload = json.dumps(request)
                timeout = min(60 if action=='window_geometry' else 10, message['timeout'])
                if 'deadline' in message:
                    timeout = min(timeout, message['deadline'] - time.monotonic())
                    if timeout <= 0:
                        raise subprocess.TimeoutExpired(action, 0)
                if action == 'clipboard':
                    from _clipboard import Failure, linux_operation
                    try:
                        answer = linux_operation(request, timeout)
                    except Failure as exc:
                        answer = dict(ok=False, code=exc.code, error=str(exc))
                    _send(channel, answer)
                    continue
                if action in ('html_desktop','window_geometry'):
                    helper='_window_geometry.py' if action=='window_geometry' else '_html_desktop.py'
                    result = subprocess.run([sys.executable, str(Path(__file__).with_name(helper))],
                                            input=payload.encode('utf8'), capture_output=True, timeout=timeout)
                else:
                    helper = '_keyboard.py' if action == 'keyboard' else '_screenshot_linux.py'
                    result = subprocess.run([sys.executable, str(Path(__file__).with_name(helper)), payload],
                        stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
                if result.returncode or len(result.stdout) > MAX_MESSAGE:
                    raise OSError('The screenshot helper failed.')
                answer = json.loads(result.stdout)
            except subprocess.TimeoutExpired:
                answer = dict(timed_out=True)
            except (ValueError, OSError):
                if action == 'window_geometry':
                    answer=dict(ok=False,code='window_geometry_unconfirmed',operation_sent=None,error='The geometry helper did not respond.')
                elif action == 'html_desktop':
                    answer = dict(ok=False, code='html_desktop_unavailable', error='The isolated desktop could not be inspected.')
                elif action == 'keyboard':
                    answer = dict(ok=False, code='keyboard_failed', error='The isolated client shortcut could not be delivered.')
                elif action == 'clipboard':
                    answer = dict(ok=False, code='clipboard_unavailable', error='Cannot access the isolated X11 clipboard.')
                else:
                    answer = dict(ok=False, code='screenshot_failed', error='The isolated client screenshot could not be captured.')
            _send(channel, answer)
    except EOFError:
        return 0
    except Exception as exc:
        try: _send(channel, dict(ok=False, error=str(exc)))
        except OSError: pass
        return 1
    finally:
        try:
            from _clipboard import release_linux_owners
            release_linux_owners()
            if desktop is not None: desktop.close()
        except Exception:
            # A failed X server has already closed this connection. Process/file cleanup
            # below remains authoritative; a disconnected X socket is not a cleanup failure.
            pass
        finally:
            try:
                if observer_listener is not None: observer_listener.close()
                if opens is not None: opens.close()
            finally:
                try:
                    if verified_client is not None:
                        _external_opens.stop_owned(verified_client)
                    elif verify_port is not None:
                        _external_opens.stop_startup(work)
                finally:
                    try:
                        _cleanup(xvfb)
                        _release_display_files(files)
                        if work is not None: shutil.rmtree(work)
                    finally:
                        if drain is not None:
                            drain.join(.8)
                        if capture_dir is not None:
                            # An explicit stop closes the control socket too.
                            # Retain the final snapshot for a still-live owner;
                            # an orphaned supervisor must free it itself.
                            try:
                                p = psutil.Process(controller[0])
                                alive = p.create_time() == controller[1] and p.is_running()
                            except psutil.Error:
                                alive = False
                            if not alive:
                                capture_dir.cleanup()


if __name__ == '__main__':
    try:
        with socket.socket(fileno=int(sys.argv[2])) as channel:
            result = _supervise(channel)
    except Exception:
        result = 125
    sys.exit(result)
