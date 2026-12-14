"""Read retained WebKitGTK console messages for a document of an owned 1C client."""
from collections import deque
import json
import os
import socket
import struct
import sys
import time
import uuid

import psutil

import _html_dom as dom
from _external_opens import public_target


class InspectorError(Exception):
    def __init__(self, message, reason='document_unverified'):
        super().__init__(message)
        self.reason = reason


def launch_port(excluded):
    if sys.platform != 'linux' or os.environ.get('WEBKIT_INSPECTOR_SERVER'):
        raise InspectorError('History requires a Linux launch without a preconfigured WebKit inspector.')
    for _ in range(20):
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
            if port not in excluded:
                return port
    raise InspectorError('Could not allocate a separate local inspector port.')


def owns_socket(pid, created, address, peer=None):
    process = psutil.Process(pid)
    if process.create_time() != created:
        return False
    for candidate in [process, *process.children(recursive=True)]:
        try:
            for entry in candidate.net_connections(kind='tcp4'):
                if entry.laddr == address and (
                    entry.status == psutil.CONN_LISTEN if peer is None else
                    entry.status == psutil.CONN_ESTABLISHED and entry.raddr == peer
                ):
                    return True
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            continue
    return False


def target_list(body):
    """Read the connection ID and WebPage IDs in a GVariant (ta(tsssb))."""
    connection, = struct.unpack_from('<Q', body)
    array = body[8:]
    if not array:
        return connection, set()
    width = 1 if len(array) <= 255 else 2 if len(array) <= 65535 else 4
    table = int.from_bytes(array[-width:], 'little')
    if table >= len(array) or (len(array)-table) % width or (len(array)-table)//width > 128:
        raise InspectorError('Invalid or oversized WebKit target list.')
    start = 0
    pages = set()
    for pos in range(table, len(array), width):
        end = int.from_bytes(array[pos:pos+width], 'little')
        start = (start + 7) & ~7
        if not start + 8 < end <= table:
            raise InspectorError('Invalid WebKit target boundary.')
        if array.startswith(b'WebPage\0', start+8, end):
            pages.add((connection, struct.unpack_from('<Q', array, start)[0]))
        start = end
    return connection, pages


def public_url(value):
    if isinstance(value, str) and value.partition(':')[0].lower() in ('http','https'):
        return (public_target(value) or '')[:512]
    return ''


class Console:
    def __init__(self, sock, deadline, limit):
        self.sock, self.deadline = sock, deadline
        self.targets = set()
        self.requested = set()
        self.pages = {}
        self.selected = None
        self.page = None
        self.serial = 0
        self.messages = deque(maxlen=limit)
        self.count = 0
        self.last_entry = None
        self.repeat_count = 0

    def send(self, name, body=b''):
        data = name.encode('ascii') + b'\0' + body
        self.sock.settimeout(dom.remaining(self.deadline))
        self.sock.sendall(struct.pack('>IB', len(data), 1) + data)

    def read(self, length):
        data = bytearray()
        while len(data) < length:
            self.sock.settimeout(dom.remaining(self.deadline))
            chunk = self.sock.recv(length-len(data))
            if not chunk:
                raise InspectorError('The inspector disconnected during reading.')
            data.extend(chunk)
        return bytes(data)

    def receive(self):
        size, flags = struct.unpack('>IB', self.read(5))
        if not 0 < size <= 4*1024*1024 or flags != 1:
            raise InspectorError('Unsupported WebKit frame.')
        name, _, body = self.read(size).partition(b'\0')
        if name == b'SetTargetList':
            connection, pages = target_list(body)
            self.targets = {t for t in self.targets if t[0] != connection} | pages
            self.requested.intersection_update(self.targets)
            self.pages = {k:v for k,v in self.pages.items() if k in self.targets}
            if len(self.targets) > 128:
                raise InspectorError('The target list exceeded its limit.')
            if self.selected and self.selected not in self.targets:
                raise InspectorError('The inspector target disappeared.')
        elif name == b'SendMessageToFrontend':
            address = struct.unpack_from('<QQ', body)
            if address not in self.requested:
                return {}
            msg = json.loads(body[16:].rstrip(b'\0'))
            method, params = msg.get('method'), msg.get('params', {})
            if method == 'Target.targetCreated':
                info = params['targetInfo']
                if info.get('type') == 'page' and not info.get('isProvisional'):
                    self.pages[address] = info['targetId']
            elif method == 'Target.didCommitProvisionalTarget':
                self.pages[address] = params['newTargetId']
            elif method == 'Target.targetDestroyed' and self.pages.get(address) == params.get('targetId'):
                self.pages.pop(address, None)
            selected = address == self.selected
            if selected and self.pages.get(address) != self.page:
                raise InspectorError('The inspected document changed.')
            if method == 'Target.dispatchMessageFromTarget' and self.pages.get(address) == params.get('targetId'):
                inner = json.loads(params['message'])
                if selected and inner.get('method') == 'Console.messageAdded':
                    self.record(inner['params']['message'])
                elif selected and inner.get('method') == 'Console.messageRepeatCountUpdated':
                    self.repeat(inner['params']['count'])
                elif selected and inner.get('method') == 'Console.messagesCleared':
                    if inner.get('params', {}).get('reason') == 'main-frame-navigation':
                        raise InspectorError('The inspected document navigated.')
                    self.messages.clear()
                    self.count = self.repeat_count = 0
                    self.last_entry = None
                return dict(inner, address=address, page=params.get('targetId'))
            elif selected and 'error' in msg:
                raise InspectorError('WebKit declined the inspector command.')
        return {}

    def record(self, message):
        self.last_entry = None
        self.repeat_count = 0
        if message.get('level') in ('error','warning'):
            self.last_entry = dict(level=message['level'], message=str(message.get('text') or '')[:1024],
                                   source=public_url(message.get('url') or ''),
                                   line=int(message.get('line') or 0), column=int(message.get('column') or 0))
            self.repeat(message.get('repeatCount', 1))

    def repeat(self, count):
        if self.last_entry is None:
            return
        if type(count) is not int or count < max(1, self.repeat_count):
            raise InspectorError('Invalid console repeat count.')
        added = count - self.repeat_count
        self.count += added
        self.messages.extend([self.last_entry] * min(added, self.messages.maxlen))
        self.repeat_count = count

    def request(self, address, page, method, params):
        self.serial += 1
        inner = dict(id=self.serial, method=method, params=params)
        outer = dict(id=self.serial, method='Target.sendMessageToTarget',
                     params=dict(targetId=page, message=json.dumps(inner)))
        self.send('SendMessageToBackend', struct.pack('<QQ', *address) + json.dumps(outer).encode() + b'\0')
        return self.serial

    def command(self, method, params):
        serial = self.request(self.selected, self.page, method, params)
        while True:
            reply = self.receive()
            if reply.get('id') == serial and reply.get('address') == self.selected:
                if 'error' in reply or 'result' not in reply:
                    raise InspectorError('WebKit could not confirm the requested operation.')
                return reply['result']

    @staticmethod
    def marker_check(session, expected, replacement=None):
        attr = 'data-testpilot-history-' + uuid.UUID(session).hex
        read = 'document.documentElement.getAttribute("'+attr+'")'
        expression = read+' === "'+str(uuid.UUID(expected))+'"'
        if replacement is not None:
            value = str(uuid.UUID(replacement))
            expression += ' && (document.documentElement.setAttribute("'+attr+'","'+value+'"),true)'
        return dict(expression=expression, returnByValue=True, doNotPauseOnExceptionsAndMuteConsole=True)

    def history(self, session, document, verify):
        self.send('SetupInspectorClient')
        tried = set()
        pending = {}
        while self.selected is None:
            for address in sorted(self.targets - self.requested):
                self.send('Setup', struct.pack('<QQ', *address))
                self.requested.add(address)
            for address, page in self.pages.items():
                if (address,page) in tried:
                    continue
                if len(tried) >= 128:
                    raise InspectorError('Too many page changes during inspector setup.')
                tried.add((address,page))
                proof = str(uuid.uuid4())
                serial = self.request(address,page,'Runtime.evaluate',self.marker_check(session,document,proof))
                pending[serial] = address,page,proof
            reply = self.receive()
            request = pending.get(reply.get('id'))
            if not request or (reply.get('address'),reply.get('page')) != request[:2]:
                continue
            del pending[reply['id']]
            evaluated = reply.get('result') or {}
            if evaluated.get('result', {}).get('value') is True and not evaluated.get('wasThrown') and verify(request[2]):
                self.selected, self.page, proof = request
        self.command('Console.enable', {})
        check = self.command('Runtime.evaluate', self.marker_check(session, proof))
        if check.get('result', {}).get('value') is not True or check.get('wasThrown'):
            raise InspectorError('The document changed while reading console messages.')
        return dict(ok=True, document_id=document, coverage='webkit_retained', messages=list(self.messages),
                    truncated=self.count > len(self.messages), engine_dropped=None)


def bind_owner(client, owner):
    if sys.platform == 'win32':
        from _screenshots import CaptureError, resolve_process
        try:
            if resolve_process(client) != owner[:2]:
                return
        except CaptureError:
            return
        client._html_history_transport = client.s
    client._html_history_owner = owner


def windows_enabled(client):
    service = getattr(client, '_testpilot_service', None) or {}
    transport = getattr(client, 's', None)
    return (sys.platform == 'win32' and bool(getattr(client, '_html_history_owner', None))
            and transport is not None and getattr(client, '_html_history_transport', None) is transport
            and 'html_windows_history' in service.get('capabilities', ()))


def history(runtime, client, key, handle, limit, include_collapsed=None):
    if type(limit) is not int or not 1 <= limit <= 100:
        return dom.fail('invalid_limit', 'limit must be from 1 to 100.')
    owner = getattr(client, '_html_history_owner', None)
    if include_collapsed is not None:
        if not windows_enabled(client) or not runtime._state.get('launched_process'):
            return dom.fail('html_history_unavailable', 'include_collapsed requires a local Windows client launched with html_console_history enabled.')
        if include_collapsed:
            from _html_console_windows import history as expanded_history
            return expanded_history(runtime, client, key, handle, limit, owner)
    if owner and sys.platform == 'win32' and runtime._state.get('launched_process'):
        from _html_history_windows import history as read_windows
        return read_windows(runtime, client, key, handle, limit, owner)
    if not owner or sys.platform != 'linux' or not runtime._state.get('launched_process'):
        return dom.fail('html_history_unavailable', 'Launch a local Windows or Linux client with html_console_history enabled.')
    pid, created, port = owner
    address = ('127.0.0.1', port)
    deadline = min(time.monotonic()+8, getattr(client, '_io_deadline', None) or float('inf'))
    try:
        from _screenshots import resolve_process
        client_pid, birth = resolve_process(client)
        if (client_pid, birth) != (pid, created):
            children = psutil.Process(pid).children(recursive=True)
            if not any((p.pid,p.create_time()) == (client_pid,birth) for p in children):
                raise InspectorError('Could not link the 1C process to its launcher.', 'client_process_unverified')
        if not owns_socket(pid, created, address):
            raise InspectorError('Could not verify the owner of the inspector listener.', 'listener_unverified')
        with dom.wait_budget(client, dom.remaining(deadline)):
            target = dom.run(runtime, client, 'history_target', key, handle)
            if not target.get('ok'):
                return target
            document = target['document_id']
            proof = ''
            def verify(candidate):
                nonlocal proof
                proof = candidate
                checked = dom.run(runtime, client, 'history_verify', key, handle, expected_document=document, proof=candidate)
                if not checked.get('ok'):
                    raise dom.service.Failure(checked['code'], checked['error'])
                return checked['confirmed']
            try:
                with socket.create_connection(address, timeout=dom.remaining(deadline)) as sock:
                    client._html_inspector_socket = sock
                    if client._interrupted or client.s is None:
                        raise InspectorError('The connection was interrupted.')
                    if not owns_socket(pid, created, address, sock.getsockname()):
                        raise InspectorError('Could not verify the owner of the inspector connection.', 'peer_unverified')
                    result = Console(sock, deadline, limit).history(client._html_namespace, document, verify)
            finally:
                client._html_inspector_socket = None
                if time.monotonic() < deadline and not client._interrupted and client.s is not None:
                    current = dom.run(runtime, client, 'history_release', key, handle, expected_document=document, proof=proof)
                else:
                    raise InspectorError('The deadline expired before confirming the document.')
            if not current.get('ok'):
                return current
            if not current['confirmed']:
                raise InspectorError('The HTML field navigated during console reading.')
            return result
    except dom.service.Failure as exc:
        return exc.result
    except InspectorError as exc:
        return dom.fail('html_history_scope_unknown', str(exc), reason=exc.reason)
    except (OSError, ValueError, KeyError, TypeError, struct.error, psutil.Error, RuntimeError) as exc:
        return dom.fail('html_history_scope_unknown', 'Could not confirm the retained console for this document. Use diagnostics start/read for subsequent events.',
                        reason=getattr(exc,'code',None) or 'inspector_unavailable')
