"""Opt-in accounting for one admitted action on one test-client socket."""
from contextvars import ContextVar
import time


ACTIONS = frozenset(('read_rows', 'find_rows', 'search', 'get_context'))
_ACTIVE = ContextVar('protocol_stats', default=None)


def argument_error(action, arguments):
    value = arguments.get('include_protocol_stats')
    if action in ACTIONS and value is not None and type(value) is not bool:
        return dict(ok=False, code='invalid_arguments', error='include_protocol_stats must be a boolean.')


class Measurement:
    def __init__(self, client, sock):
        self.client = client
        self.socket = sock
        self.epoch = client._transport_epoch
        self.started = time.monotonic()
        self.requests = 0
        self.bytes_received = 0
        self.elapsed_ms = None
        self.token = _ACTIVE.set(self)

    def stop(self):
        if self.elapsed_ms is None:
            self.elapsed_ms = round((time.monotonic() - self.started) * 1000)
            _ACTIVE.reset(self.token)

    def result(self):
        return dict(requests=self.requests, bytes_received=self.bytes_received, elapsed_ms=self.elapsed_ms)


def start(client, enabled):
    if enabled is not True or client is None:
        return None
    sock = getattr(client, 's', None)
    if sock is not None and not client._interrupted and sock.fileno() != -1:
        return Measurement(client, sock)


def active(client, sock):
    meter = _ACTIVE.get()
    if (meter is not None and meter.client is client and meter.socket is sock
            and meter.epoch == client._transport_epoch):
        return meter
