"""One bounded loopback exchange with an owned native Web Inspector."""

import base64
import hashlib
import json
import re
import secrets
import socket
import time

from pydantic_core import to_json

from _html_console_script import BOOTSTRAP, COLLECT
from _html_history import InspectorError, public_url
from _screenshots import CaptureError


MAX_BYTES = 4 * 1024 * 1024
MAX_NODES = 4096
MAX_DEPTH = 32
MAX_INTEGER = (1 << 53) - 1
ORIGIN = b'file://'
SCRIPT = base64.b64encode(COLLECT)
INTEGRITY = 'sha256-' + base64.b64encode(hashlib.sha256(COLLECT).digest()).decode('ascii')
BOOTSTRAP = BOOTSTRAP.replace(b'__SCRIPT_LENGTH__', str(len(SCRIPT)).encode('ascii')).replace(
    b'__SCRIPT_INTEGRITY__', INTEGRITY.encode('ascii'))
BOOTSTRAP_INTEGRITY = 'sha256-' + base64.b64encode(hashlib.sha256(BOOTSTRAP).digest()).decode('ascii')
COVERAGE = 'windows_inspector_retained'


def _json(value):
    return json.dumps(value, ensure_ascii=True, separators=(',', ':'))


def _integer(value, low=0, high=MAX_INTEGER):
    return type(value) is int and low <= value <= high


def _string(value, size):
    return (type(value) is str and len(value) <= size and
            all(not 0xd800 <= ord(char) <= 0xdfff for char in value))


def _location(source, line, column):
    if not (_string(source, 8192) and _integer(line) and _integer(column)):
        raise ValueError
    return dict(source=public_url(source), line=line, column=column)


def _decode(data, limit):
    if set(data) != {'scanned', 'boundary', 'matched', 'rows', 'groups'}:
        raise ValueError
    scanned, boundary, matched, rows, groups = (data[k] for k in ('scanned', 'boundary', 'matched', 'rows', 'groups'))
    if (not _integer(scanned, 1, MAX_NODES) or not _integer(boundary, 1, scanned)
            or not _integer(matched, 0, boundary - 1) or type(rows) is not list
            or type(groups) is not list or len(rows) != min(matched, limit) or len(groups) >= boundary):
        raise ValueError
    known = {}
    last_id = last_position = 0
    for group in groups:
        if type(group) is not list or len(group) != 6:
            raise ValueError
        group_id, position, title, source, line, column = group
        if (not _integer(position, last_position + 1, boundary - 1)
                or not _integer(group_id, last_id + 1, position) or not _string(title, 1024)):
            raise ValueError
        known[group_id] = (position, dict(group_id=group_id, title=title, **_location(source, line, column)))
        last_id, last_position = group_id, position
    messages = []
    positions = {entry[0] for entry in known.values()}
    parents = {}
    previous_path = []
    closed = set()
    last_position = 0
    size = 0
    for row in rows:
        if type(row) is not list or len(row) != 8:
            raise ValueError
        position, level, text, source, line, column, repeat, path = row
        if (not _integer(position, last_position + 1, boundary - 1) or position in positions
                or level not in ('error', 'warning') or not _string(text, 1024)
                or repeat is not None and not _integer(repeat, 1)
                or type(path) is not list or len(path) > MAX_DEPTH):
            raise ValueError
        if not messages and matched - len(rows) + sum(group < position for group in positions) >= position:
            raise ValueError
        groups_path = []
        ancestor = 0
        for index, group_id in enumerate(path):
            if not _integer(group_id, ancestor + 1, MAX_NODES) or group_id not in known:
                raise ValueError
            group_position, group = known[group_id]
            if group_position >= position or parents.setdefault(group_id, path[:index]) != path[:index]:
                raise ValueError
            ancestor = group_id
            groups_path.append(group)
        common = 0
        while common < min(len(previous_path), len(path)) and previous_path[common] == path[common]:
            common += 1
        closed.update(previous_path[common:])
        if closed.intersection(path) or any(known[group][0] <= last_position for group in path[common:]):
            raise ValueError
        previous_path = path
        item = dict(level=level, message=text, **_location(source, line, column), repeat_count=repeat, group_path=groups_path)
        size += len(json.dumps(item, ensure_ascii=False).encode('utf-8')) + 1
        if size > MAX_BYTES - 1024:
            raise InspectorError('The retained console exceeded the reading limit.', 'console_too_large')
        messages.append(item)
        last_position = position
    if parents.keys() != known.keys() or matched + len(known) >= boundary:
        raise ValueError
    result = dict(ok=True, coverage=COVERAGE, messages=messages, truncated=matched > limit, engine_dropped=None)
    # MCP can render the expanded result as indented JSON.
    if len(to_json(result, indent=2)) > MAX_BYTES - 1024:
        raise InspectorError('The retained console exceeded the reading limit.', 'console_too_large')
    return result


def _unique_pairs(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _header(line):
    name, sep, value = line.partition(b':')
    if not sep or not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
        raise ValueError
    return name.lower(), value.strip(b' \t')


class Exchange:
    def __init__(self, guard, deadline, witness, limit):
        self.guard, self.deadline, self.limit = guard, deadline, limit
        self.script_proof = secrets.token_urlsafe(18)
        self.proof = secrets.token_urlsafe(24)
        self.path = '/' + secrets.token_urlsafe(24)
        self.witness = witness
        self.started = False

    def __enter__(self):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            self.listener.bind(('127.0.0.1', 0))
            self.listener.listen(4)
            self.host = f'127.0.0.1:{self.listener.getsockname()[1]}'
            self.url = 'http://' + self.host + self.path
        except BaseException:
            self.listener.close()
            raise
        return self

    def __exit__(self, *_):
        self.listener.close()

    def command(self, bootstrap, frontend):
        expires = int((time.time() + max(0, self.deadline - time.monotonic())) * 1000)
        bootstrap.write_bytes(BOOTSTRAP)
        arguments = _json([self.url, self.script_proof, self.proof, self.witness, self.limit, expires])
        options = _json([bootstrap.as_uri(), BOOTSTRAP_INTEGRITY, arguments, frontend])
        return ('(function(u,h,a,f){if(self!==top||location.href!==f||InspectorFrontendHost.inspectionLevel()!==1)return;'
                'var s=document.createElement("script");s.src=u;s.integrity=h;'
                's.id=a;document.head.appendChild(s)}).apply(null,' + options + ')')

    def _time_left(self, until):
        self.guard()
        remaining = until - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return min(remaining, .1)

    def _recv(self, conn, size, until):
        while True:
            conn.settimeout(self._time_left(until))
            try:
                chunk = conn.recv(size)
            except socket.timeout:
                continue
            if not chunk:
                raise ValueError
            return chunk

    def _read_header(self, conn):
        buffer = bytearray()
        until = min(self.deadline, time.monotonic() + 1.)
        while len(buffer) <= 8192:
            buffer.extend(self._recv(conn, 4096, until))
            head, end, body = buffer.partition(b'\r\n\r\n')
            if end and len(head) <= 8192:
                request, *lines = bytes(head).split(b'\r\n')
                method, path, version = request.split(b' ')
                headers = _unique_pairs([_header(line) for line in lines])
                if (version not in (b'HTTP/1.1', b'HTTP/1.0')
                        or headers.get(b'host') != self.host.encode('ascii') or b'transfer-encoding' in headers):
                    raise ValueError
                return method, path, headers, body
        raise ValueError

    def _respond(self, conn, status, body=b'', *, cors=False):
        cors_header = b'Access-Control-Allow-Origin: ' + ORIGIN + b'\r\n' if cors else b''
        header = (b'HTTP/1.1 ' + status + b'\r\nConnection: close\r\nCache-Control: no-store\r\n'
                  b'Content-Type: text/plain\r\nContent-Length: ' + str(len(body)).encode('ascii')
                  + b'\r\n' + cors_header + b'\r\n')
        conn.settimeout(self._time_left(self.deadline))
        conn.sendall(header + body)

    def _request(self, conn):
        method, path, headers, body = self._read_header(conn)
        target = self.path.encode('ascii')
        origin, size, expect = (headers.get(k) for k in (b'origin', b'content-length', b'expect'))
        if method == b'GET':
            if body or size not in (None, b'0') or origin not in (None, ORIGIN) or expect is not None:
                raise ValueError
            if not self.started and path == target:
                self._respond(conn, b'200 OK', self.script_proof.encode('ascii') + SCRIPT, cors=origin == ORIGIN)
                self.started = True
            else:
                raise ValueError
            return None
        if (method != b'POST' or path != target or not self.started or origin != ORIGIN or size is None
                or expect not in (None, b'100-continue') or not re.fullmatch(rb'[1-9][0-9]{0,6}', size)
                or headers.get(b'content-type', b'').lower().split(b';', 1)[0].strip() != b'text/plain'):
            raise ValueError
        length = int(size)
        if not len(body) <= length <= MAX_BYTES:
            raise ValueError
        if expect is not None:
            conn.settimeout(self._time_left(self.deadline))
            conn.sendall(b'HTTP/1.1 100 Continue\r\n\r\n')
        until = min(self.deadline, time.monotonic() + 3.)
        while len(body) < length:
            body.extend(self._recv(conn, min(65536, length - len(body)), until))
        self.guard()
        packet = json.loads(body.decode('utf-8'), object_pairs_hook=_unique_pairs)
        if (type(packet) is not dict or set(packet) != {'proof', 'result'} or packet['proof'] != self.proof
                or type(packet['result']) is not dict):
            raise ValueError
        result = packet['result']
        self.guard()
        try:
            self._respond(conn, b'204 No Content', cors=True)
        except OSError:
            pass
        if set(result) == {'error'}:
            error = result['error']
            if error == 'collection_timeout':
                raise CaptureError('html_io_timeout', 'The native console collection expired.')
            if error in ('navigation_history_preserved', 'console_session_replaced', 'console_too_large', 'console_unverified'):
                raise InspectorError('Could not confirm the retained console for this document.', error)
            raise InspectorError('The native console response could not be verified.', 'console_unverified')
        try:
            result = _decode(result, self.limit)
        except (ValueError, KeyError) as exc:
            raise InspectorError('The native console response could not be verified.', 'console_unverified') from exc
        self.guard()
        return result

    def read(self):
        # Only one request is handled at a time, so one valid POST can commit.
        for _ in range(8):
            while True:
                self.listener.settimeout(self._time_left(self.deadline))
                try:
                    conn, _ = self.listener.accept()
                    break
                except socket.timeout:
                    continue
            with conn:
                try:
                    result = self._request(conn)
                except CaptureError:
                    raise
                except (ValueError, OSError, RecursionError):
                    try:
                        self._respond(conn, b'400 Bad Request')
                    except OSError:
                        pass
                    continue
                if result is not None:
                    return result
        raise InspectorError('The inspector did not return a valid response.', 'exchange_unverified')
