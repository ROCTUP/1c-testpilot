"""Client startup and local operating-system steps."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

import psutil

from ..errors import Failure
from .file_steps import path
from .infobase_steps import _client
from .language_steps import async_timeout, require_commands, save_to_variable


_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def minimize_all_windows(run, entry, args, step):
    if sys.platform != 'win32':
        return True
    require_commands(run)
    powershell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    command = "$ErrorActionPreference = 'Stop'; (New-Object -ComObject Shell.Application).MinimizeAll()"
    try:
        result = subprocess.run([str(powershell), '-NoProfile', '-NonInteractive', '-Command', command],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=run.left(),
                                creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired as exc:
        raise Failure('scenario_timeout', 'The Windows shell timed out while minimizing windows.') from exc
    except OSError as exc:
        raise Failure('desktop_action_failed', 'The Windows shell could not be started.') from exc
    if result.returncode:
        raise Failure('desktop_action_failed', 'The Windows shell could not minimize the windows.',
                      returncode=result.returncode, detail=result.stderr.decode(errors='replace').strip())
    return True


def _arguments(text):
    if '\x00' in text or any(char in text for char in '\r\n') or text.count('"') % 2:
        raise Failure('invalid_step_arguments', 'The platform argument list has invalid quoting.')
    return [word.replace('"', '') for word in re.findall(r'(?:[^"\s]+|"[^"]*")+', text)]


def start_client(run, entry, args, step, *, as_manager=False, connect_only=False):
    sessions = run.sessions
    deadline = min(sessions.deadline, time.monotonic() + 10) if connect_only else None
    if connect_only:
        sessions.select(connect=True, connect_deadline=deadline)
        return True
    label = sessions.profile_row
    profile = sessions.profiles.get(label, {})
    overrides = {}
    if as_manager:
        config = profile.get('extra_args') or []
        overrides['extra_args'] = [*(_arguments(config) if isinstance(config, str) else config),
                                   '/CNoLoadConfig', '/TestManager']
    if args:
        run.require_args(args, 2)
        user, password = (run.text(a) for a in args)
        if password:
            run.mask.items.add(password)
        anonymous = user.casefold() == 'нетлогина'
        overrides.update(user='' if anonymous else user, password='' if anonymous else password)
        run.set('Логин', user)
        run.set('Пароль', password)
    if not as_manager and sessions.source is not None and sessions.connection_id == sessions.source.entry.id:
        _client(run, 'УстановитьКраткийЗаголовокПриложения("Vanessa-behavior");', source=True)
    sessions.select(connect=True, launch=True, overrides=overrides or None)
    return True


def _pid(value):
    try:
        pid = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise Failure('invalid_step_arguments', 'A process ID must be a positive integer.') from exc
    if pid <= 0 or str(pid) != str(value).strip().lstrip('+'):
        raise Failure('invalid_step_arguments', 'A process ID must be a positive integer.')
    return pid


def check_pid(run, entry, args, step, *, exists):
    return run.check(psutil.pid_exists(_pid(run.text(args[0]))) is exists,
                     'The process ID does not have the requested state.')


def _process(pid):
    try:
        return psutil.Process(pid)
    except psutil.NoSuchProcess:
        return None


def _named(name):
    if not name or Path(name).name != name or any(character in name for character in ('/', '\\', '*', '?')):
        raise Failure('invalid_step_arguments', 'Specify a single process name.')
    return [process for process in psutil.process_iter(['name'])
            if (process.info.get('name') or '').casefold() == name.casefold()]


def _wait(run, process, timeout):
    if process is not None:
        run.check(run.poll(timeout, lambda: not process.is_running(), interval=1), 'The specified process is still running.')
    return True


def wait_pid(run, entry, args, step):
    if sys.platform.startswith('linux'):
        raise Failure('unsupported_platform', 'Не реализовано.')
    return _wait(run, _process(_pid(run.text(args[0]))), async_timeout(run, step, run.value(args[1])))


def wait_client(run, entry, args, step):
    if sys.platform.startswith('linux'):
        raise Failure('unsupported_platform', 'Не реализовано.')
    sessions = run.sessions
    label = sessions._name(run.text(args[0]))
    timeout = async_timeout(run, step, run.value(args[1]))
    target = sessions.aliases.get(label) if label else sessions.source
    if target is None:
        connection = sessions._lookup(label)
        if connection is None:
            host, port = _profile_endpoint(run, label)
            return _wait(run, _listening_client(host, port), timeout)
        target = sessions._reserve(sessions.pool, connection, sessions.execution)
    state = target.entry.state
    client = target.client
    if target.entry.host != '127.0.0.1':
        raise Failure('dependency_unavailable', 'Only a local client process can be observed.')
    from _screenshots import CaptureError, resolve_process
    try:
        pid, created = resolve_process(client, deadline=sessions.deadline)
    except CaptureError as exc:
        if run.R._connections.process_alive(state) is False:
            sessions.release_exited(target)
            return True
        if exc.code not in ('screenshot_client_unavailable', 'screenshot_process_unavailable'):
            raise Failure('observation_incomplete', 'The connected client process could not be identified.') from exc
        process = _listening_client(target.entry.host, target.entry.port)
    else:
        process = _process(pid)
        if process and process.create_time() != created:
            process = None
    _wait(run, process, timeout)
    sessions.release_exited(target)
    return True


def _profile_endpoint(run, label):
    sessions = run.sessions
    if label not in sessions.profiles:
        raise Failure('profile_not_found', 'The named client profile was not found.')
    profile = sessions._client_profile(label)
    if profile.get('profile'):
        profile = dict(sessions._profile_settings(profile['profile']), **profile)
    return run.R._connections.endpoint(profile.get('host') or '127.0.0.1', int(profile.get('port') or 0))


def _listening_client(host, port):
    if host != '127.0.0.1' or not port:
        raise Failure('dependency_unavailable', 'Observing an untracked test client requires a local profile port.')
    try:
        listeners = {connection.pid for connection in psutil.net_connections(kind='tcp')
                     if connection.status == psutil.CONN_LISTEN and connection.laddr and connection.laddr.port == port
                     and connection.laddr.ip in ('127.0.0.1', '0.0.0.0', '::', '::1', '::ffff:127.0.0.1')}
    except (OSError, psutil.AccessDenied) as exc:
        raise Failure('observation_incomplete', 'The OS did not expose the listener for the test client.') from exc
    if not listeners:
        return None
    processes = (_process(pid) for pid in listeners if pid is not None)
    clients = [process for process in processes if process is not None and _is_test_client(process) and process.is_running()]
    if len(clients) != 1:
        raise Failure('observation_incomplete', 'The listener could not be attributed to one test client.')
    return clients[0]


def wait_name(run, entry, args, step):
    name = run.text(args[0])
    return run.check(run.poll(async_timeout(run, step, run.value(args[1])), lambda: _named(name)),
                     'The named process did not appear.')


def _is_test_client(process):
    from _client_process import is_linux_client_process

    try:
        is_1c = (is_linux_client_process(process) if sys.platform.startswith('linux')
                 else process.name().casefold() in ('1cv8.exe', '1cv8c.exe', '1cv8', '1cv8c'))
        return is_1c and any(arg.casefold() in ('/testclient', '-testclient') for arg in process.cmdline())
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


def terminate(run, entry, args, step, *, scope):
    require_commands(run)
    if scope == 'owned':
        sessions = run.sessions
        for target in list(sessions.targets.values()):
            run.left()
            if target.entry.id in sessions.launched and run.R._connections.owns_launch(target.entry.state):
                sessions._close_target(target)
        return True
    if scope == 'name':
        processes = _named(run.text(args[0]))
    elif scope == 'pid':
        process = _process(_pid(run.text(args[0])))
        processes = [process] if process is not None else []
    else:
        processes = [process for process in psutil.process_iter() if _is_test_client(process)]
    if any(process.pid == os.getpid() for process in processes):
        raise Failure('invalid_step_arguments', 'The scenario executor cannot terminate its own process.')
    for process in processes:
        run.left()
        try:
            process.kill()
            process.wait(timeout=run.left())
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied as exc:
            raise Failure('action_failed', 'The OS refused to end the specified process.', pid=process.pid) from exc
        except psutil.TimeoutExpired as exc:
            raise Failure('scenario_timeout', 'The termination of the specified process was not confirmed.') from exc
    return True


def remember_pid(run, entry, args, step):
    save_to_variable(run, args[0], os.getpid())
    return True


def open_image(run, entry, args, step):
    require_commands(run)
    image = path(run, step, run.text(args[0]), kind='file')
    if os.name == 'nt':
        os.startfile(str(image))
    else:
        command = 'open' if sys.platform == 'darwin' else 'xdg-open'
        subprocess.Popen([command, str(image)], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return True


def internet(run, entry, args, step):
    require_commands(run)
    ping = shutil.which('ping')
    if ping is None:
        raise Failure('dependency_unavailable', 'The local ping executable is unavailable.')
    options = ['-n', '1', '-w', '2000'] if os.name == 'nt' else ['-c', '1']
    for host in ('ya.ru', '8.8.8.8'):
        try:
            outcome = subprocess.run([ping, *options, host], timeout=min(3, run.left()), check=False,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     creationflags=_NO_WINDOW)
        except subprocess.TimeoutExpired:
            continue
        if outcome.returncode == 0:
            return True
    return run.check(False, 'Internet access could not be verified using ICMP.')


def platform_batch(run, entry, args, step, *, operation):
    require_commands(run)
    raw = run.text(args[0])
    run.mask.items.add(raw)
    extra = _arguments(raw)
    if not extra or any(word.casefold().startswith(('/out', '-out')) for word in extra):
        raise Failure('invalid_step_arguments', 'Provide platform arguments for the infobase without /Out.')
    profile = run.sessions.profiles.get(run.sessions.profile_row, {})
    exe = run.R._find_1cv8(profile.get('version'))
    if not exe:
        raise Failure('dependency_unavailable', 'The full 1C platform executable was not found.')
    exe = Path(exe).resolve()
    platform_executable = '1cv8.exe' if os.name == 'nt' else '1cv8'
    if exe.name.casefold() != platform_executable:
        exe = exe.with_name(platform_executable)
    if not exe.is_file():
        raise Failure('dependency_unavailable', 'The full 1C platform executable was not found.')
    argv = [str(exe), 'CreateInfoBase' if operation == 'create' else 'DESIGNER', *extra]
    archive = None
    if operation != 'create':
        archive = path(run, step, run.text(args[1]), kind='file' if operation == 'restore' else None)
        argv.extend(['/RestoreIB' if operation == 'restore' else '/DumpIB', str(archive)])
    for option, argument in run.R._launch_config.scan(extra):
        if option.rsplit('.', 1)[-1] in ('n', 'p', 'pwd') and argument:
            run.mask.items.add(argument)
    with tempfile.TemporaryDirectory(prefix='testpilot-vanessa-platform-') as scratch:
        log = Path(scratch) / 'platform.out'
        try:
            outcome = subprocess.run([*argv, '/Out', str(log)], cwd=step.path.parent, check=False,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     creationflags=_NO_WINDOW, timeout=run.left())
        except subprocess.TimeoutExpired as exc:
            raise Failure('scenario_timeout', 'The platform batch operation exceeded the scenario deadline.') from exc
        data = log.read_bytes() if log.is_file() else b''
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        diagnostic = data.decode('utf-16', errors='replace')
    else:
        try:
            diagnostic = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            diagnostic = data.decode('cp1251', errors='replace')
    refused = 'неверные или отсутствующие параметры соединения с информационной базой' in diagnostic.casefold()
    if outcome.returncode or refused:
        raise Failure('platform_batch_failed', 'The platform batch operation failed.',
                      exit_code=outcome.returncode, platform_output=run.mask(diagnostic[-4000:]))
    if operation == 'dump' and not archive.is_file():
        raise Failure('observation_incomplete', 'The dump file was not created.')
    return True
