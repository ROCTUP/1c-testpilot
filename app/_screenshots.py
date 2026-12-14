"""Local screenshot orchestration. Platform capture runs in a bounded child process."""
import base64
from dataclasses import dataclass
import ipaddress
import json
import os
import socket
from pathlib import Path
import subprocess
import sys
import time

from _client_process import is_linux_client_candidate, is_linux_client_process

MAX_PNG_BYTES = 8 * 1024 * 1024
CAPTURE_TIMEOUT = 10


class CaptureError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@dataclass
class Screenshot:
    png: bytes
    metadata: dict
    geometry: dict | None = None
    include_image: bool = True  # Internal delivery choice; the journal still owns the real PNG.


def validate_options(scale, grid, region):
    if type(scale) is not int or not 25 <= scale <= 100:
        raise CaptureError('invalid_screenshot_options', 'scale must be an integer from 25 to 100.')
    if type(grid) is not bool:
        raise CaptureError('invalid_screenshot_options', 'grid must be true or false.')
    if region is not None and (not isinstance(region, list) or len(region) != 4
            or any(type(v) is not int for v in region) or min(region[:2]) < 0 or min(region[2:]) <= 0):
        raise CaptureError('invalid_screenshot_options', 'region must be [x, y, width, height] in unscaled screenshot pixels.')


def _address(value):
    ip = ipaddress.ip_address(value.split('%')[0])
    return str(ip.ipv4_mapped or ip) if isinstance(ip, ipaddress.IPv6Address) else str(ip)


def resolve_process(client, deadline=None):
    """Match the live socket's reverse connection, never a title or just a listening port."""
    try:
        peer, local = client.s.getpeername(), client.s.getsockname()
    except (AttributeError, OSError, ValueError) as exc:
        raise CaptureError('screenshot_client_unavailable', 'Reconnect to the test client before taking a screenshot.') from exc
    if deadline is None:
        return resolve_endpoints(peer,local)
    timeout=deadline-time.monotonic()
    if timeout<=0:
        raise CaptureError('screenshot_timeout','The process identity lookup expired.')
    try:
        result=subprocess.run([sys.executable,str(Path(__file__)),'--resolve'],
            input=json.dumps(dict(peer=peer,local=local)).encode('utf8'),capture_output=True,
            timeout=timeout,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        reply=json.loads(result.stdout)
    except subprocess.TimeoutExpired as exc:
        raise CaptureError('screenshot_timeout','The process identity lookup expired.') from exc
    except (OSError,ValueError) as exc:
        raise CaptureError('screenshot_process_unavailable','The local client identity could not be read.') from exc
    if not reply.get('ok'):
        raise CaptureError(reply['code'],reply['error'])
    if time.monotonic()>=deadline:
        raise CaptureError('screenshot_timeout','The process identity lookup expired.')
    return tuple(reply['identity'])


def _linux_socket_owners(matches_socket):
    import psutil

    # WebKit children may share the socket. Attribute it to a confirmed client
    # process. Use a fresh identity because process_iter caches objects by PID.
    for candidate in psutil.process_iter(['name']):
        if not is_linux_client_candidate(candidate.info['name']):
            continue
        try:
            process = psutil.Process(candidate.pid)
            created = process.create_time()
            if not any(matches_socket(n) for n in process.net_connections(kind='tcp')):
                continue
            current = psutil.Process(process.pid)
            if current.create_time() == created and is_linux_client_process(current):
                yield current.pid, created
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue


def resolve_endpoints(peer,local):
    """The same process identity proof, usable in a deadline-bounded helper."""
    import psutil
    try:
        peer_ip,local_ip=_address(peer[0]),_address(local[0])
    except (ValueError,TypeError,IndexError) as exc:
        raise CaptureError('screenshot_client_unavailable','The client endpoints are unavailable.') from exc
    local_ips = {_address(a.address) for addresses in psutil.net_if_addrs().values()
                 for a in addresses if a.family in (socket.AF_INET, socket.AF_INET6)}
    if not ipaddress.ip_address(peer_ip).is_loopback and peer_ip not in local_ips:
        raise CaptureError('screenshot_remote_client',
                           'Screenshots require the MCP server and the 1C client on the same computer.')
    try:
        def matches_socket(n):
            return (n.status == psutil.CONN_ESTABLISHED and n.laddr and n.raddr
                    and (_address(n.laddr.ip), n.laddr.port) == (peer_ip, peer[1])
                    and (_address(n.raddr.ip), n.raddr.port) == (local_ip, local[1]))
        if sys.platform == 'linux':
            owners = set(_linux_socket_owners(matches_socket))
            if len(owners) == 1:
                pid, created = owners.pop()
                if psutil.Process(pid).create_time() == created:
                    return pid, created
            raise CaptureError('screenshot_process_unavailable', 'The local process for this connection could not be identified.')
        if sys.platform == 'darwin':
            # macOS requires root for the system-wide connection list.
            matches = set()
            for p in psutil.process_iter(['name']):
                if p.info['name'] not in ('1cv8', '1cv8c') or not p.is_running():
                    continue
                try:
                    connections = p.net_connections(kind='tcp')
                    if any(matches_socket(n) for n in connections): matches.add(p.pid)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        else:
            matches = {n.pid for n in psutil.net_connections(kind='tcp') if n.pid and matches_socket(n)}
        if len(matches) != 1:
            raise CaptureError('screenshot_process_unavailable', 'The local process for this connection could not be identified.')
        process = psutil.Process(matches.pop())
        names = ('1cv8.exe', '1cv8c.exe') if sys.platform == 'win32' else ('1cv8', '1cv8c')
        if process.name().lower() not in names:
            raise CaptureError('screenshot_process_unavailable', 'This connection could not be matched to a 1C client process.')
        return process.pid, process.create_time()
    except psutil.Error as exc:
        raise CaptureError('screenshot_process_unavailable', 'The operating system did not allow identifying the connected 1C process.') from exc


def capture(client, scale=100, grid=False, region=None, *, html_proof=None, deadline=None):
    validate_options(scale, grid, region)
    import _code_execution
    try:
        _code_execution.check_screenshot(client)
    except _code_execution.Failure as exc:
        raise CaptureError(exc.result['code'], str(exc)) from exc
    if sys.platform not in ('win32', 'linux'):
        raise CaptureError('screenshot_platform_unsupported', 'Screenshot capture is available on Windows and Linux with X11/XWayland.')
    pid, created = resolve_process(client) if deadline is None else resolve_process(client,deadline)
    request = dict(pid=pid, created=created, scale=scale, grid=grid, region=region)
    timeout = CAPTURE_TIMEOUT if deadline is None else min(CAPTURE_TIMEOUT, deadline - time.monotonic())
    if timeout <= 0:
        raise CaptureError('screenshot_timeout', 'The screenshot deadline expired before capture.')
    if html_proof is not None:
        request.update(html_proof=html_proof)
    isolated = vars(client).get('_isolated_process')
    try:
        if isolated is not None:
            out = isolated.call('screenshot', request, timeout=timeout)
        else:
            helper = '_screenshot_linux.py' if sys.platform == 'linux' else '_screenshot_windows.py'
            result = subprocess.run([sys.executable, str(Path(__file__).with_name(helper)),
                                     json.dumps(request)], stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if sys.platform == 'win32' else 0)
            if result.returncode or len(result.stdout) > MAX_PNG_BYTES * 2:
                raise CaptureError('screenshot_failed', 'The screenshot could not be captured.')
            out = json.loads(result.stdout)
    except subprocess.TimeoutExpired as exc:
        raise CaptureError('screenshot_timeout', '1C did not provide a screenshot in time. The client was left unchanged.') from exc
    except OSError as exc:
        raise CaptureError('screenshot_failed', 'The screenshot helper could not be started.') from exc
    except ValueError as exc:
        if isinstance(exc, CaptureError): raise
        raise CaptureError('screenshot_failed', 'The screenshot result could not be read.') from exc
    try:
        if not out.get('ok'):
            raise CaptureError(out['code'], out['error'])
        png = base64.b64decode(out.pop('png'), validate=True)
        if not png.startswith(b'\x89PNG\r\n\x1a\n') or len(png) > MAX_PNG_BYTES:
            raise ValueError('invalid PNG')
    except (ValueError, KeyError) as exc:
        if isinstance(exc, CaptureError):
            raise
        raise CaptureError('screenshot_failed', 'The screenshot result could not be read.') from exc
    # Reject a reconnect/process replacement during capture.
    identity=resolve_process(client) if deadline is None else resolve_process(client,deadline)
    if identity != (pid, created):
        raise CaptureError('screenshot_client_changed', 'The connected client changed during capture. Take another screenshot.')
    geometry = out.pop('html_calibration', None)
    if geometry:
        geometry.update(process=(pid, created), window=html_proof['window'])
    return Screenshot(png, out, geometry)


if __name__=='__main__':
    request=json.load(sys.stdin.buffer)
    try:
        result=dict(ok=True,identity=resolve_endpoints(request['peer'],request['local']))
    except CaptureError as exc:
        result=dict(ok=False,code=exc.code,error=str(exc))
    print(json.dumps(result))
