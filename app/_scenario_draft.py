"""Durable, manager-side scenario drafts. The platform never reads this file."""

from contextlib import contextmanager, ExitStack
from copy import deepcopy
from dataclasses import dataclass
import json
import hashlib
import os
from pathlib import Path
import re
import uuid
import xml.etree.ElementTree as ET

import _artifacts as A
import _reference_files


FORMAT = 'testpilot-scenario-draft'
STATES = frozenset(('recorded', 'awaiting_completion', 'outcome_unknown', 'incomplete'))


class DraftError(ValueError):
    def __init__(self, code, error, **details):
        super().__init__(error)
        self.code = code
        self.details = details

    def result(self):
        return dict(ok=False, code=self.code, error=str(self), **self.details)


def fail(code, error, **details):
    raise DraftError(code, error, **details)


def corrupt():
    fail('scenario_draft_invalid', 'The scenario draft contains an invalid header, record or step reference.')


def encode(record):
    return (json.dumps(record, ensure_ascii=True, separators=(',', ':'), allow_nan=False) + '\n').encode('ascii')


def read_record(raw):
    try:
        record = json.loads(raw.decode('utf-8-sig'))
    except (ValueError, UnicodeError, RecursionError):
        corrupt()
    if not isinstance(record, dict):
        corrupt()
    return record


def checked_path(S, path):
    try:
        destination = Path(os.path.abspath(os.path.expanduser(path)))
        if A.reserved(destination, S, journals=True):
            fail('invalid_file_path', 'Use a path outside private Testpilot storage.')
        if destination.resolve() != destination:
            fail('invalid_file_path', 'A scenario draft needs a regular path without symbolic links.')
        return destination
    except (OSError, RuntimeError) as exc:
        fail('scenario_draft_unavailable', str(exc))


def file_stat(path):
    result = A.regular(path)
    if getattr(result, 'st_nlink', 1) != 1:
        fail('invalid_file_path', 'A scenario draft needs a regular file with a unique path.')
    return result


def file_lock(stream, *, writer):
    """Lock a reserved byte on Windows so offline inspection can read the data."""
    try:
        if os.name == 'nt':
            import msvcrt
            import pywintypes
            import win32file

            location = pywintypes.OVERLAPPED()
            location.OffsetHigh = 1 << 29
            flags = 3 if writer else 1  # FAIL_IMMEDIATELY, plus EXCLUSIVE_LOCK for a writer
            try:
                win32file.LockFileEx(msvcrt.get_osfhandle(stream.fileno()), flags, 1, 0, location)
            except pywintypes.error as exc:
                if exc.winerror in (32, 33):
                    fail('scenario_draft_in_use', 'The scenario draft is in use.')
                raise OSError(exc.winerror, str(exc)) from exc
        else:
            import fcntl

            flags = fcntl.LOCK_EX if writer else fcntl.LOCK_SH
            fcntl.flock(stream.fileno(), flags | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        fail('scenario_draft_in_use', 'Finish or cancel the writing capture or wait for the current replay.')
    except OSError as exc:
        if getattr(exc, 'winerror', None) in (32, 33):
            fail('scenario_draft_in_use', 'The scenario draft is in use.')
        raise


def has_header(stream):
    position = stream.tell()
    try:
        first = stream.read(4096).lstrip()
        return first.startswith((b'{', b'\xef\xbb\xbf{'))
    finally:
        stream.seek(position)


@dataclass(frozen=True)
class Group:
    id: int
    action: str
    status: str
    reason: str | None = None
    offset: int | None = None
    binding_names: tuple = ()

    def describe(self, number):
        result = dict(number=number, action=self.action, status=self.status)
        if self.reason:
            result['reason'] = self.reason
        return result


class Index:
    """Read or update the visible branch without retaining the XML history."""

    def __init__(self, header, path):
        self.path = path
        self.file_id = header.get('id')
        self.mode = header.get('mode')
        if header.get('format') != FORMAT or not isinstance(self.file_id, str) or not self.file_id or self.mode not in ('synth', 'native'):
            corrupt()
        if type(header.get('version')) is not int or header['version'] != 1:
            fail('scenario_draft_version', 'This version of the scenario draft format is unsupported.')
        self.groups = []
        self.ready = 0
        self.sequence = 0
        self.start = None
        self.session = None
        self.intent = None
        self.valid_bytes = 0

    def summary(self, *, selection=None, full=False):
        result = dict(path=str(self.path), mode=self.mode, revision=f'{self.file_id}:{self.sequence}',
                      step_count=len(self.groups), replayable_through_step=self.ready)
        if self.start is not None:
            result['start_pending'] = True
        if self.ready < len(self.groups):
            result['blocked_step'] = self.groups[self.ready].describe(self.ready + 1)
        if selection is not None:
            first, last = selection
            result.update(from_step=first, to_step=last)
        else:
            first, last = 1, len(self.groups)
        if full:
            result['groups'] = [self.groups[i].describe(i + 1) for i in range(first - 1, last)]
        return result

    def select(self, first, last, *, full=False):
        if first is None and last is None and not self.groups:
            return (1, 0)
        first = 1 if first is None else first
        last = len(self.groups) if last is None else last
        if not (1 <= first <= last <= len(self.groups)):
            fail('invalid_step_range', 'Select a range inside the scenario draft.', draft=self.summary(full=full))
        if last > self.ready:
            fail('scenario_draft_incomplete', 'The requested range extends past the last fully recorded step.',
                 draft=self.summary(selection=(first, last), full=full))
        return first, last

    def set_group(self, index, group):
        if index == len(self.groups):
            self.groups.append(group)
        else:
            self.groups[index] = group
        if group.status != 'recorded':
            self.ready = min(self.ready, index)
        while self.ready < len(self.groups) and self.groups[self.ready].status == 'recorded':
            self.ready += 1

    def complete_group(self, group, record, offset):
        status = record.get('status')
        reason = record.get('reason')
        if not isinstance(status, str) or status not in STATES or reason is not None and not isinstance(reason, str):
            corrupt()
        if status == 'recorded' and not isinstance(record.get('xml'), str):
            corrupt()
        bindings=record.get('bindings',{})
        if not isinstance(bindings,dict):
            corrupt()
        return Group(group.id,group.action,status,reason,offset if status=='recorded' else None,tuple(bindings))

    def apply(self, record, offset):
        seq = record.get('seq')
        if type(seq) is not int or seq != self.sequence + 1:
            corrupt()
        event = record.get('event')
        if event == 'start':
            keep = record.get('keep')
            if type(keep) is not int or not 0 <= keep <= self.ready:
                corrupt()
            self.start = (seq, keep)
        elif event in ('started', 'start_refused'):
            if self.start is None or record.get('start') != self.start[0]:
                corrupt()
            if event == 'started':
                del self.groups[self.start[1]:]
                self.ready = len(self.groups)
                self.session = seq
                self.intent = None
                if self.mode == 'native':
                    self.groups.append(Group(seq, 'native_segment', 'awaiting_completion', 'finish_required'))
            self.start = None
        elif event == 'intent':
            action = record.get('action')
            if self.mode != 'synth' or self.session is None or self.intent is not None or not isinstance(action, str):
                corrupt()
            previous = None
            index = len(self.groups)
            if 'group' in record:
                if not self.groups or self.groups[-1].id != record['group'] or self.groups[-1].status != 'awaiting_completion':
                    corrupt()
                index -= 1
                previous = self.groups[index]
            group = previous or Group(seq, action, 'outcome_unknown')
            self.intent = (seq, index, previous)
            self.set_group(index, Group(group.id, group.action, 'outcome_unknown', 'result_not_recorded'))
        elif event == 'result':
            if self.intent is None or record.get('intent') != self.intent[0]:
                corrupt()
            _, index, previous = self.intent
            if record.get('status') == 'omitted':
                if previous is None:
                    self.groups.pop()
                else:
                    self.set_group(index, previous)
            else:
                self.set_group(index, self.complete_group(self.groups[index], record, offset))
            self.intent = None
        elif event == 'step':
            action = record.get('action')
            if self.mode != 'synth' or self.session is None or self.intent is not None or not isinstance(action, str):
                corrupt()
            group = Group(seq, action, 'recorded')
            self.set_group(len(self.groups), self.complete_group(group, record, offset))
        elif event in ('finish', 'cancel'):
            if self.session is None or record.get('session') != self.session:
                corrupt()
            if self.mode == 'native':
                if event == 'cancel' or record.get('status') == 'omitted':
                    self.groups.pop()
                else:
                    self.set_group(len(self.groups) - 1, self.complete_group(self.groups[-1], record, offset))
            self.session = self.intent = None
        else:
            corrupt()
        self.sequence = seq


def registry(S):
    return _reference_files.registry(S)


def scan(S, stream, path):
    from _scenario_recording import reserve, release

    store = registry(S)
    # A record may carry XML. Leave space for the JSON decoder and retained index.
    limit = max(1, store.max_bytes // 8)
    header = stream.readline(min(limit, 4096) + 1)
    if not header.endswith(b'\n'):
        corrupt()
    index = Index(read_record(header), path)
    index.valid_bytes = stream.tell()
    charge = 0
    try:
        while raw := stream.readline(limit + 1):
            if len(raw) > limit:
                fail('resource_limit', 'A scenario draft record exceeds the configured working budget.')
            if not raw.endswith(b'\n'):
                break
            work = len(raw) * 5 + 4096
            if not reserve(store, work):
                fail('resource_limit', 'There is insufficient memory to read the scenario draft.')
            try:
                if not reserve(store, 512):
                    fail('resource_limit', 'There is insufficient memory for the scenario draft index.')
                charge += 512
                index.apply(read_record(raw), index.valid_bytes)
                used = (len(index.groups) + 1) * 512
                if charge > used:
                    release(store, charge - used)
                    charge = used
                index.valid_bytes = stream.tell()
            finally:
                release(store, work)
        return index
    finally:
        release(store, charge)


class Writer:
    """One capture holds this file handle until Finish, Cancel or owner cleanup."""

    def __init__(self, S, stream, path, lease, index):
        from _scenario_recording import reserve

        self.S = S
        self.stream = stream
        self.path = path
        self.lease = lease
        self.index = index
        self.stamp = A.stamp(file_stat(path))
        self._summary = index.summary()
        self.error = None
        self.pending = None
        self.locators = {}
        self.close_anchors = {}
        self.native_open_closes = {}
        self.native_closed_titles = {}
        self.budget = registry(S)
        self.charge = (len(index.groups) + 1) * 512
        if not reserve(self.budget, self.charge):
            fail('resource_limit', 'There is insufficient memory to continue the scenario draft.')

    @property
    def summary(self):
        return deepcopy(self._summary)

    def verify(self):
        self.lease.check()
        if not A.matches_open(os.fstat(self.stream.fileno()), self.stamp) or A.stamp(file_stat(self.path)) != self.stamp:
            fail('file_changed', 'The scenario draft changed outside its recording.')

    def append(self, event, **values):
        from _scenario_recording import reserve, release

        if self.error is not None:
            fail('scenario_draft_write_failed', self.error)
        slot = 0
        try:
            if event == 'step' or event == 'intent' and 'group' not in values or event == 'started' and self.index.mode == 'native':
                if not reserve(self.budget, 512):
                    fail('resource_limit', 'The scenario draft index exceeds the configured working budget.')
                slot = 512
            record = dict(seq=self.index.sequence + 1, event=event, **values)
            raw = encode(record)
            if len(raw) > registry(self.S).max_bytes // 8:
                fail('resource_limit', 'The scenario draft record exceeds the configured working budget.')
            self.verify()
            offset = self.stream.seek(0, os.SEEK_END)
            if offset != self.index.valid_bytes:
                fail('file_changed', 'The scenario draft size changed.')
            self.stream.write(raw)
            self.stream.flush()
            os.fsync(self.stream.fileno())
            self.stamp = A.stamp(file_stat(self.path))
            self.verify()
            self.index.apply(record, offset)
            self.index.valid_bytes = offset + len(raw)
            used = (len(self.index.groups) + 1) * 512
            release(self.budget, self.charge + slot - used)
            self.charge = used
            slot = 0
            self._summary = self.index.summary()
            return record['seq']
        except (OSError, ValueError, A.ArtifactError) as exc:
            self.error = str(exc)
            fail('scenario_draft_write_failed', self.error, draft=self.summary)
        finally:
            if slot:
                release(self.budget, slot)

    def close(self):
        from _scenario_recording import release

        try:
            self.stream.close()
        except OSError as exc:
            self.error = self.error or str(exc)
        finally:
            if self.charge:
                release(self.budget, self.charge)
                self.charge = 0
            self.lease.__exit__()

    def interrupt_group(self, reason):
        if self.pending is not None:
            previous = self.index.groups[-1]
            intent = self.append('intent',action=previous.action,group=previous.id)
            self.append('result',intent=intent,status='incomplete',reason=reason)
            self.pending = None


def open_writer(S, path, mode, keep):
    path = checked_path(S, path)
    with destination_transition(path):
        return _open_writer(S,path,mode,keep)


@contextmanager
def destination_transition(path):
    """Serialize creation and replacement where Windows cannot rename an open file."""
    if os.name != 'nt':
        yield
        return
    import win32event

    identity=hashlib.sha256(os.path.normcase(str(path)).encode('utf8')).hexdigest()
    mutex=win32event.CreateMutex(None,False,'Local\\TestpilotScenario-'+identity)
    try:
        acquired=win32event.WaitForSingleObject(mutex,0) in (0,0x80)
        if not acquired:
            fail('scenario_draft_in_use','The scenario destination is being opened by another operation.')
        try:
            yield
        finally:
            win32event.ReleaseMutex(mutex)
    finally:
        mutex.Close()


def _open_writer(S, path, mode, keep):
    lease = A.DirectoryLease(A.Destination(Path(path.anchor), path), create=False)
    stream = None
    try:
        lease.__enter__()
        flags = os.O_RDWR | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
        if keep is None:
            flags |= os.O_CREAT | os.O_EXCL
        else:
            before = file_stat(path)
        directory = {} if os.name == 'nt' else {'dir_fd': lease.handles[-1]}
        stream = os.fdopen(os.open(path if os.name == 'nt' else path.name, flags, 0o600, **directory), 'r+b')
        file_lock(stream, writer=True)
        current = file_stat(path)
        if A.identity(os.fstat(stream.fileno())) != A.identity(current):
            fail('file_changed', 'The scenario draft path changed before recording.')
        if keep is None:
            header = dict(format=FORMAT, version=1, id=uuid.uuid4().hex, mode=mode)
            stream.write(encode(header))
            stream.flush()
            os.fsync(stream.fileno())
            if directory:
                os.fsync(directory['dir_fd'])
        elif A.stamp(current) != A.stamp(before):
            fail('file_changed', 'The scenario draft changed before continuation.')
        stream.seek(0)
        index = scan(S, stream, path)
        if mode is not None and index.mode != mode:
            fail('scenario_draft_mode_mismatch', 'Continue with the recording mode of the scenario draft.',
                 draft=index.summary())
        if keep is not None and keep > index.ready:
            fail('invalid_keep_steps', 'Keep only the fully recorded initial steps.', draft=index.summary())
        if os.fstat(stream.fileno()).st_size != index.valid_bytes:
            stream.truncate(index.valid_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        return Writer(S, stream, path, lease, index)
    except BaseException as exc:
        if stream is not None:
            stream.close()
        lease.__exit__()
        if isinstance(exc, FileExistsError):
            fail('scenario_draft_exists', 'Use keep_steps to continue an existing scenario draft.')
        if isinstance(exc, FileNotFoundError) and keep is not None:
            fail('scenario_draft_not_found', 'keep_steps requires an existing scenario draft.')
        if isinstance(exc, (OSError, A.ArtifactError)):
            fail('scenario_draft_unavailable', str(exc))
        raise


@contextmanager
def snapshot(S, path, *, verify_after=True):
    try:
        destination = checked_path(S, path)
        stamp = A.stamp(file_stat(destination))
        flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        stream = os.fdopen(os.open(destination, flags), 'rb')
    except A.ArtifactError as exc:
        code = 'file_changed' if exc.code in ('artifact_changed', 'artifact_path_changed') else 'scenario_read_failed'
        fail(code, str(exc), path=str(path))
    except OSError as exc:
        fail('scenario_read_failed', str(exc), path=str(path))
    with stream:
        def verify():
            try:
                if A.matches_open(os.fstat(stream.fileno()), stamp) and A.stamp(file_stat(destination)) == stamp:
                    return
            except (OSError, A.ArtifactError):
                pass
            fail('file_changed', 'The scenario draft changed while reading.')
        verify()
        yield stream, destination, stamp
        if verify_after:
            verify()


@contextmanager
def replay_lease(S, path, expected):
    with snapshot(S, path, verify_after=False) as (stream, _, stamp):
        file_lock(stream, writer=False)
        if stamp != expected or not A.matches_open(os.fstat(stream.fileno()), expected) or A.stamp(file_stat(path)) != expected:
            fail('file_changed', 'The checked scenario draft changed before replay.')
        yield


@contextmanager
def export_destination(S, destination, expected):
    """Protect sources, including other active drafts, from an XML/Python export."""
    with ExitStack() as stack:
        stream, _, stamp = stack.enter_context(snapshot(S, destination, verify_after=False))
        file_lock(stream, writer=False)
        if stamp != expected or A.stamp(file_stat(destination)) != expected:
            fail('file_changed','The scenario destination changed before export.')
        if has_header(stream):
            header = stream.readline(4096)
            try:
                owned = json.loads(header).get('format') == FORMAT
            except (ValueError, AttributeError):
                owned = False
            if owned:
                fail('invalid_artifact_filename', 'Choose a different destination for the scenario export.')
        if os.name=='nt':
            # The caller still owns destination_transition, which excludes a
            # new draft writer while os.replace closes this pathname.
            stack.close()
        yield


@dataclass(frozen=True)
class Replay:
    path: Path
    stamp: tuple
    summary: dict


def _read_fragment(stream, group, limit):
    stream.seek(group.offset)
    record = read_record(stream.readline(limit + 1))
    xml = record.get('xml')
    if not isinstance(xml, str) or re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', xml, re.I):
        corrupt()
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        corrupt()
    if root.tag.rsplit('}', 1)[-1] != 'uilog':
        corrupt()
    bindings = record.get('bindings', {})
    if not isinstance(bindings, dict) or any(type(i) is not int or i < 0 for i in bindings.values()):
        corrupt()
    return root, bindings


def _link_groups(plan, root, owners, bindings, all_bindings, selection):
    import _scenario_checks as checks
    import _scenario_replay as replay

    nodes = list(plan.root.iter())
    elements = list(root.iter())
    xml_for = {id(node): element for node, element in zip(nodes, elements)}
    by_group = {}
    for window, owner in zip(plan.root.children, owners):
        for node in window.iter():
            node.draft_group = owner
            if node.tag == 'close':
                by_group.setdefault(owner[0], []).append(node)
    with_steps={node.draft_group[0] for node in plan.steps}
    for number in range(selection[0],selection[1]+1):
        if number not in with_steps:
            fail('scenario_draft_invalid','A saved step contains no executable UILOG action.',step=number)
    anchors = {}
    for number, binding in bindings.items():
        closes = by_group.get(number, ())
        for label, ordinal in binding.items():
            if label in anchors or ordinal >= len(closes):
                corrupt()
            anchors[label] = closes[ordinal]
    links = []
    for node in plan.steps:
        if node.legacy_error or node.issues:
            continue
        target = (node.semantic or {}).get('target')
        if not isinstance(target, dict) or target.get('kind') != 'closed_window':
            continue
        label = target.get('binding_id')
        if not isinstance(label,str):
            corrupt()
        anchor = anchors.get(label)
        if anchor is None or anchor.index >= node.index:
            required=all_bindings.get(label)
            fail('scenario_draft_dependency_missing', 'Include the earlier close required by this check.',
                 step=node.draft_group[0],**({'required_step':required} if required is not None else {}))
        try:
            checks.verify_anchor(anchor, target)
        except ValueError as exc:
            fail('scenario_draft_dependency_changed', str(exc), step=node.draft_group[0])
        links.append((node, target, anchor))

    replay.close_pair(plan)
    for node in plan.steps:
        pair = getattr(node, 'close_pair', None)
        if pair and node.draft_group != pair[0].draft_group:
            node.attrib['confirm'] = 'none'
            xml_for[id(node)].set('confirm', 'none')
            del node.close_pair
    for node, target, anchor in links:
        target['bind_before'] = dict(ordinal=anchor.index, location=anchor.location, signature=checks.signature(anchor))
        payload = json.dumps(node.semantic, ensure_ascii=True, separators=(',', ':'))
        node.attrib['payload'] = payload
        xml_for[id(node)].set('payload', payload)
    checks.link(plan)


def compile_draft(S, stream, path, stamp, first=None, last=None, *, full=False, export=False):
    """Assemble a checked prefix or range, keeping every normalized node's origin."""
    import _scenario_recording as recording
    import _scenario_uilog as uilog

    stream.seek(0)
    index = scan(S, stream, path)
    selection = index.select(first, last, full=full)
    summary = index.summary(selection=selection, full=full)
    first, last = selection
    root = ET.Element('uilog')
    owners = []
    bindings = {}
    charge = 0
    plan = None
    store = registry(S)
    try:
        for number in range(first, last + 1):
            group = index.groups[number - 1]
            stream.seek(group.offset)
            size = len(stream.readline(store.max_bytes // 8 + 1))
            work = size * 12 + 4096
            if not recording.reserve(store, work):
                fail('resource_limit', 'The selected scenario steps exceed the working budget.', draft=summary)
            charge += work
            fragment, binding = _read_fragment(stream, group, size)
            owners.extend([(number, group.id)] * len(fragment))
            bindings[number] = binding
            root.extend(fragment)
        xml = ET.tostring(root, encoding='unicode', xml_declaration=True)
        plan = uilog.parse(S, xml, source_complete=True, input_path=path, link_checks=False)
        all_bindings={name:i for i,group in enumerate(index.groups,1) for name in group.binding_names}
        _link_groups(plan,root,owners,bindings,all_bindings,selection)
        plan.draft = Replay(path, stamp, summary)
        return plan, ET.tostring(root, encoding='unicode', xml_declaration=True) if export else None
    except DraftError as exc:
        if plan is not None:
            plan.release()
        exc.details.setdefault('draft', summary)
        raise
    except BaseException:
        if plan is not None:
            plan.release()
        raise
    finally:
        recording.release(store, charge)
