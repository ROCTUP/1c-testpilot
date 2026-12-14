"""Connection ownership and request-local state. No 1C protocol or credentials here."""
from collections.abc import MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
import os
import math
import socket
import threading
import time
import uuid
from _launch_config import database_key


class ConnectionError(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = details


def empty_state():
    return {'client': None, 'window_key': None, 'launched_pid': None}


class State(MutableMapping):
    """Existing handlers use this mapping within the selected request's context."""
    def __init__(self):
        self.legacy = empty_state()
        self.current = ContextVar('tc1c_connection_state', default=None)

    def data(self):
        value = self.current.get()
        return self.legacy if value is None else value

    def __getitem__(self, key): return self.data()[key]
    def __setitem__(self, key, value): self.data()[key] = value
    def __delitem__(self, key): del self.data()[key]
    def __iter__(self): return iter(self.data())
    def __len__(self): return len(self.data())
    def copy(self): return self.data().copy()

    @contextmanager
    def bind(self, value):
        token = self.current.set(value)
        try: yield
        finally: self.current.reset(token)


def endpoint(host, port):
    host = host.strip().lower()
    if host in ('localhost', '::1'): host = '127.0.0.1'
    return host, port


def free_port(port=None):
    """Check an explicit local port or let the OS allocate one."""
    if port is not None and (isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535):
        raise ConnectionError('invalid_port', 'port must be between 1 and 65535.')
    with socket.socket() as s:
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try: s.bind(('127.0.0.1', port or 0))
        except OSError as exc:
            raise ConnectionError('port_in_use', 'The requested test-client port is already in use.') from exc
        return s.getsockname()[1]


def client_connected(client):
    """Whether the local transport is open; this does not probe the remote client."""
    if client is None or getattr(client, 'closed', False) or getattr(client, '_interrupted', False):
        return False
    sock = getattr(client, 's', None)
    return getattr(client, 's', True) is not None and (sock is None or sock.fileno() != -1)


def owns_launch(state):
    return bool(state.get('launched_pid') or state.get('launched_process') is not None
                or state.get('_isolated_process') is not None)


def protocol_status(client):
    if not client_connected(client):
        return {'connected': False, 'pending_replies': None, 'protocol_state': 'disconnected'}
    pending = getattr(client, '_pending', 0)
    if getattr(client, '_pending_uncertain', False) or pending and not getattr(client, 'known_pending', lambda: False)():
        return {'connected': True, 'pending_replies': None, 'protocol_state': 'uncertain'}
    return {'connected': True, 'pending_replies': pending,
            'protocol_state': 'awaiting_reply' if pending else 'connected'}


def process_alive(state):
    from _startup_diagnostics import running_owner
    process = running_owner(state)
    if process is None or state.get('launched_pid') is None:
        return None
    capture = state.get('_startup_capture')
    guard = getattr(capture, 'owner_lock', None)
    if guard is not None and not guard.acquire(blocking=False):
        return None
    try:
        return process.poll() is None
    except (OSError, RuntimeError):
        return None
    finally:
        if guard is not None:
            guard.release()


class Connection:
    def __init__(self, host, port, base=None, user=None):
        self.id = 'c' + uuid.uuid4().hex[:16]
        self.host, self.port = endpoint(host, port)
        self.base, self.user = base, user
        self.state = empty_state()
        self.state['connection_id'] = self.id
        self.lock = threading.RLock()
        # A worker can retire its own activity without waiting for unrelated
        # connections' registry/interrupt operations.
        self.transition = threading.RLock()
        self.starting = True
        self.active = None
        self.disconnect_cleanup = None
        self.interrupting = False
        self.deferred_cleanup = False

    def activity(self):
        active = self.active
        return {'busy': active is not None,
                'active_action': active[0] if active else None,
                'active_seconds': round(time.monotonic() - active[1], 3) if active else None}

    def info(self):
        import _scenario_recording
        c = self.state.get('client')
        return {'connection_id': self.id, 'profile': self.state.get('profile'), 'host': self.host, 'port': self.port,
                'base': self.base, 'user': self.user,
                'version': getattr(c, 'platform_version', None) or self.state.get('_launch_version'),
                **protocol_status(c), 'starting': self.starting,
                'launched': owns_launch(self.state), 'process_alive': process_alive(self.state),
                'startup_stage': self.state.get('_startup_stage'),
                'desktop': self.state.get('desktop'),
                **({'screen_resolution': self.state['screen_resolution']} if self.state.get('screen_resolution') else {}),
                'recording': bool(self.state.get('rec_active')), 'recording_status': _scenario_recording.status(self.state), **self.activity()}


class Pool:
    def __init__(self, state, limit=None, legacy=None, wait_timeout=None):
        self.state = state
        self.legacy = legacy
        self.limit = int(os.environ.get('TC1C_CONNECTION_LIMIT', '16')) if limit is None else limit
        if isinstance(self.limit, bool) or not isinstance(self.limit, int) or self.limit < 1:
            raise ValueError('TC1C_CONNECTION_LIMIT must be a positive integer')
        self.wait_timeout = float(os.environ.get('TC1C_QUEUE_TIMEOUT', '60') if wait_timeout is None else wait_timeout)
        if not math.isfinite(self.wait_timeout) or self.wait_timeout <= 0:
            raise ValueError('TC1C_QUEUE_TIMEOUT must be a finite positive number')
        self.lock = threading.RLock()
        self.entries = {}
        self.legacy_lock = threading.RLock()

    def legacy_state(self):
        return self.state.legacy if self.legacy is None else self.legacy

    def list(self):
        with self.lock: entries = list(self.entries.values())
        return [c.info() for c in entries]

    def reserve(self, host, port, *, launch=False, connection_id=None, base=None, user=None):
        """Reserve before network I/O; concurrent launches cannot take the same endpoint."""
        with self.lock:
            if launch:
                if connection_id is not None:
                    raise ConnectionError('invalid_connection_id', 'launch_client creates a new connection; omit connection_id.')
                if port is None:
                    for _ in range(20):
                        port = free_port()
                        if not any((c.host, c.port) == ('127.0.0.1', port) or c.state.get('_html_inspector_port') == port
                                   for c in self.entries.values()): break
                    else: raise ConnectionError('port_in_use', 'No free test-client port could be allocated.')
            host, port = endpoint(host, port)
            if host == '127.0.0.1' and port is not None and any(
                    c.state.get('_html_inspector_port') == port for c in self.entries.values()):
                raise ConnectionError('port_in_use', 'This local port is reserved for an HTML inspector.')
            if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
                raise ConnectionError('invalid_port', 'port must be between 1 and 65535.')
            existing = next((c for c in self.entries.values() if (c.host, c.port) == (host, port)), None)
            if connection_id is not None:
                selected = self.entries.get(connection_id)
                if selected is None:
                    raise ConnectionError('connection_not_found', 'Unknown connection_id. Use list_connections.')
                if selected is not existing:
                    raise ConnectionError('connection_mismatch', 'The host and port do not belong to this connection_id.')
            if existing:
                if launch or existing.starting:
                    raise ConnectionError('connection_in_use', 'This test-client endpoint is already in use.')
                return existing
            if len(self.entries) >= self.limit:
                raise ConnectionError('connection_limit_exceeded', 'Close an unused connection or increase TC1C_CONNECTION_LIMIT.')
            if launch: free_port(port)
            c = Connection(host, port, base, user)
            self.entries[c.id] = c
            return c

    def select(self, connection_id=None, refs=(), *, stop=False, offline=False):
        with self.lock:
            selected = None
            if connection_id is not None:
                selected = self.entries.get(connection_id)
                if selected is None:
                    raise ConnectionError('connection_not_found', 'Unknown connection_id. Use list_connections.')
            owners = set()
            for ref in refs:
                owner = None
                for c in self.entries.values():
                    registry = getattr(c.state.get('client'), '_object_handles', None)
                    namespace = getattr(registry, '_namespace', None)
                    if namespace and isinstance(ref, str) and ref.startswith('e' + namespace + '-'):
                        owner = c
                        break
                if owner is None:
                    # Preserve standalone Python-handler use with its legacy client.
                    if not self.entries and connection_id is None and self.legacy_state().get('client') is not None:
                        return None
                    raise ConnectionError('stale_ref', 'Unknown or expired element reference. Find the element again.')
                owners.add(owner)
            if len(owners) > 1 or (selected is not None and owners and selected not in owners):
                raise ConnectionError('connection_mismatch', 'The supplied references and connection_id must belong to one connection.')
            if owners: selected = next(iter(owners))
            if selected is not None:
                if offline and selected.starting:
                    raise ConnectionError('connection_busy', 'This connection is still starting.')
                return selected
            choices = [c for c in self.entries.values() if not c.starting and
                       (offline or c.state.get('client') is not None or (stop and owns_launch(c.state)))]
            if len(choices) == 1: return choices[0]
            if len(choices) > 1:
                raise ConnectionError('connection_required', 'Several connections are available. Supply connection_id or an element ref.')
            if self.entries:
                raise ConnectionError('not_connected', 'No connected test client. Use connect or list_connections.')
            return None

    @contextmanager
    def use(self, connection, action=None, *, timeout=None, queue_deadline=None):
        wait = self.wait_timeout if timeout is None else max(0, min(self.wait_timeout, timeout))
        if connection is None:
            if not self.legacy_lock.acquire(timeout=wait):
                raise ConnectionError('connection_busy', 'The previous action is still running.',
                                      queue_timeout=wait)
            try:
                with self.state.bind(self.legacy_state()): yield
            finally:
                self.legacy_lock.release()
            return
        def busy():
            return ConnectionError('connection_busy', 'The previous action is still running. Check list_connections or disconnect with force=true.',
                                   connection_id=connection.id, queue_timeout=wait, **connection.activity())

        # For a bounded readiness admission acquire the registry first, but
        # never wait on a busy connection while holding it. In particular, an
        # expired registry wait must not lead to unbounded finally/cleanup
        # under that same lock, or strand a forced-disconnect callback.
        registry_held = False
        if queue_deadline is None:
            if not connection.lock.acquire(timeout=wait):
                raise busy()
        else:
            while True:
                remaining = queue_deadline - time.monotonic()
                if remaining <= 0 or not self.lock.acquire(timeout=remaining):
                    raise busy()
                if connection.lock.acquire(blocking=False):
                    registry_held = True
                    break
                self.lock.release()
                time.sleep(max(0, min(.02, queue_deadline - time.monotonic())))
        previous = connection.active
        try:
            if not registry_held:
                self.lock.acquire()
            try:
                if self.entries.get(connection.id) is not connection:
                    raise ConnectionError('connection_not_found', 'This connection has been closed. Use list_connections.')
                with connection.transition:
                    if connection.disconnect_cleanup is not None:
                        raise ConnectionError('connection_busy', 'Forced disconnection is finishing.',
                                              connection_id=connection.id, **connection.activity())
                    if previous is None:
                        connection._passive_lease = None
                    if previous is None and action is not None:
                        connection.active = (action, time.monotonic())
            finally:
                self.lock.release()
            with self.state.bind(connection.state): yield
        finally:
            with connection.transition:
                # If interrupt() is still doing OS/HTML housekeeping, the
                # forcing thread will acquire this now-idle connection and
                # finish cleanup itself. Never wait for that housekeeping from
                # a completed readiness reader.
                cleanup = (connection.disconnect_cleanup if previous is None and not connection.interrupting
                           and not connection.deferred_cleanup else None)
                if cleanup is None:
                    connection.active = previous
                    connection.lock.release()
            if cleanup is not None:
                try:
                    # Clear state only after the owning worker stops using it.
                    # Neither registry nor transition is held during cleanup.
                    with self.state.bind(connection.state): cleanup()
                finally:
                    with connection.transition:
                        connection.disconnect_cleanup = None
                        connection.active = previous
                        connection.lock.release()

    def force_disconnect(self, connection, cleanup):
        if connection is None:
            raise ConnectionError('not_connected', 'No registered connection to disconnect.')
        with self.lock:
            if self.entries.get(connection.id) is not connection:
                raise ConnectionError('connection_not_found', 'This connection has been closed.')
            with connection.transition:
                activity = connection.activity()
                c = connection.state.get('client')
                if connection.disconnect_cleanup is not None:
                    raise ConnectionError('connection_busy', 'Forced disconnection is already finishing.',
                                          connection_id=connection.id, **activity)
                acquired = connection.lock.acquire(blocking=False)
                if not acquired and (c is None or not hasattr(c, 'interrupt')
                                     or activity['active_action'] in ('connect', 'launch_client')):
                    raise ConnectionError('connection_busy', 'The running action has no interruptible connection yet.',
                                          connection_id=connection.id, **activity)
                connection.disconnect_cleanup = cleanup
                connection.interrupting = True
                passive_owner = getattr(connection, '_passive_lease', None) is not None
                connection.deferred_cleanup = not acquired and (
                    activity['active_action'] == 'wait_client_ready' or
                    passive_owner)
        # The reservation above prevents another command from entering. The
        # potentially slow interrupt need not hold any registry/transition lock.
        try:
            if c is not None and hasattr(c, 'interrupt'):
                c.interrupt()
        except BaseException:
            with connection.transition:
                connection.interrupting = False
                connection.disconnect_cleanup = None
                connection.deferred_cleanup = False
                if acquired: connection.lock.release()
            raise
        with connection.transition:
            connection.interrupting = False
            if not acquired:
                acquired = connection.lock.acquire(blocking=False)
            deferred = not acquired and connection.deferred_cleanup
            if acquired:
                connection.deferred_cleanup = False
            # If the old worker has not returned, its finally owns cleanup.
        if deferred:
            # An explicit bounded reader is already finished with native I/O
            # when it returns. The force command, not that reader, owns the
            # potentially slower registry/receipt cleanup after its lock drops.
            def finish_when_idle():
                with connection.lock:
                    try:
                        with self.state.bind(connection.state): cleanup()
                    except Exception:
                        import logging
                        logging.getLogger(__name__).warning('Deferred forced-disconnect cleanup failed; retry disconnect.')
                    finally:
                        with connection.transition:
                            connection.disconnect_cleanup = None
                            connection.deferred_cleanup = False
            context = copy_context()
            try:
                threading.Thread(target=context.run, args=(finish_when_idle,), daemon=True).start()
            except RuntimeError:
                if passive_owner:
                    # A bounded passive lease never owns teardown. If no
                    # cleanup thread can be started, this force command must
                    # wait for the interrupted reader and finish the cleanup.
                    connection.lock.acquire()
                    with connection.transition:
                        connection.deferred_cleanup = False
                    acquired = True
                else:
                    # Legacy Pool.use releases can take over the cleanup.
                    with connection.transition:
                        connection.deferred_cleanup = False
                        acquired = connection.lock.acquire(blocking=False)
        if acquired:
            try:
                with self.state.bind(connection.state): cleanup()
            finally:
                with connection.transition:
                    connection.disconnect_cleanup = None
                    connection.lock.release()
        return {'ok': True, 'connection_id': connection.id, 'connected': False,
                'forced': True, 'cleanup_pending': not acquired,
                'interrupted_action': activity['active_action'],
                'outcome_unknown': activity['busy']}

    def finish(self, connection):
        if connection is None: return
        with self.lock:
            connection.starting = False
            if connection.state.get('client') is None and not owns_launch(connection.state):
                import _scenario_recording
                _scenario_recording.dispose_state(connection.state)
                self.entries.pop(connection.id, None)

    def close(self):
        with self.lock: entries = list(self.entries.values())
        failures = []
        for connection in entries:
            with connection.lock:
                with connection.transition:
                    if connection.disconnect_cleanup is not None:
                        failures.append(OSError('Forced disconnection is still finishing.'))
                        continue
                c = connection.state.get('client')
                if c is not None:
                    try: c.close()
                    except Exception: pass
                isolated = connection.state.get('_isolated_process')
                if isolated is not None:
                    try: isolated.close()
                    except Exception as exc:
                        failures.append(exc)
                        continue
                observer = connection.state.get('_desktop_opens')
                if observer is not None:
                    observer.close()
                capture = connection.state.get('_startup_capture')
                if capture is not None:
                    capture.release()
                    if isolated is not None and not capture.stopped_cleanup():
                        failures.append(OSError('Could not release startup output.'))
                        continue
                import _scenario_recording
                _scenario_recording.dispose_state(connection.state)
                connection.state.clear()
                with self.lock: self.entries.pop(connection.id, None)
        legacy = self.legacy_state()
        isolated = legacy.get('_isolated_process')
        observer = legacy.get('_desktop_opens')
        if isolated is not None or observer is not None or legacy.get('_startup_capture') is not None:
            try:
                if isolated is not None: isolated.close()
                if observer is not None: observer.close()
                c = legacy.get('client')
                if c is not None: c.close()
                capture = legacy.get('_startup_capture')
                if capture is not None:
                    capture.release()
                    if isolated is not None and not capture.stopped_cleanup():
                        raise OSError('Could not release startup output.')
                legacy.clear()
                legacy.update(empty_state())
            except Exception as exc: failures.append(exc)
        if failures:
            from _startup_diagnostics import safe_error
            raise OSError('Could not release an isolated client: %s' % safe_error(failures[0]))
