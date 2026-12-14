"""Bounded search results owned by one test-client connection."""
from collections import OrderedDict
from copy import deepcopy
import json
import re
import time
import uuid

TTL = 300
MAX_SEARCHES = 8
MAX_BYTES = 16 * 1024 * 1024

# Dots inside bracketed names are not hierarchy separators.
_SEGMENT = re.compile(r'[A-Za-z][A-Za-z0-9]*(?:\[[^\[\]]*\])?')


def path(key):
    return tuple(key[:part.end()] for part in _SEGMENT.finditer(key))


def tree_member(key, root, recursive, derived):
    # Native-derived objects need not appear in their owner's generic tree.
    if root is None and not recursive:
        return True  # The window's presence is still observable.
    return all(p.rsplit('.', 1)[-1] not in derived or
               (root is not None and (root == p or root.startswith(p + '.')))
               for p in path(key))


def native_structure(method, key, kind, middle, reply):
    from guids import GET_CHILD_OBJECTS
    if (method != GET_CHILD_OBJECTS or kind != 'read' or not reply.get('ok') or
            middle not in (b'\xe1' + b'\x81' * 7, b'\xe1\x82' + b'\x81' * 6)):
        return None
    from _form_observation import decode_structure
    from _snapshots import Failure as StructureFailure
    try:
        rows=decode_structure(reply['raw'],key)
        recursive=middle[1]==0x82
        if not recursive and any((path(o['key'])[-2] if len(path(o['key']))>1 else None)!=key for o in rows):
            return None  # An anomalous one-level frame does not establish absence.
        return rows,recursive
    except (StructureFailure, ValueError, TypeError, IndexError, KeyError):
        return None


def conflicts(witnesses, objects, *, root=None, complete=False, recursive=True, absent=None):
    """Which previously observed identities are contradicted by this live frame?"""
    now = {o['key']: o.get('handle') for o in objects if o.get('key')}
    for key, handle in witnesses.items():
        if absent and (key == absent or key.startswith(absent + '.')):
            yield key
        elif key in now:
            if handle is not None and now[key] is not None and now[key] != handle:
                yield key
        elif complete:
            parts = path(key)
            if root is None:
                if recursive:
                    missing = len(parts) > 1  # Application recursive replies omit roots.
                else:
                    branch = parts[0]
                    # A HomePage alias need not appear in the application roots.
                    if branch.startswith('HomePage['):
                        branch = 'MainFrame' + branch[len('HomePage'):]
                    missing = branch not in now and parts[0] not in now
                    if len(parts)==1 and branch in now and handle is not None and now[branch] is not None:
                        missing = missing or now[branch]!=handle
            elif root in parts[:-1]:
                missing = recursive or parts[parts.index(root) + 1] not in now
            else:
                missing = False
            if missing:
                yield key


def contradiction(rows, keys, *, root=None, complete=False, recursive=True, derived=()):
    """Reusable test for many issued references sharing observed ancestors."""
    now = {o['key']:o.get('handle') for o in rows}
    tree = {k:None for k in keys if tree_member(k,root,recursive,derived)} if complete else {}
    missing = set(conflicts(tree, rows, root=root,complete=complete,recursive=recursive)) if tree else set()
    def changed(key, handle):
        current = now.get(key)
        if current is None and complete and root is None and not recursive and len(path(key))==1 and key.startswith('HomePage['):
            current = now.get('MainFrame'+key[len('HomePage'):])
        return key in missing or handle is not None and current is not None and handle!=current
    return changed


class Failure(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def validate(limit, cursor, criteria):
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 1000):
        raise Failure('invalid_limit', 'limit must be an integer from 1 to 1000; omit it for all matches.')
    if cursor is not None:
        if not isinstance(cursor, str) or not cursor or len(cursor) > 64:
            raise Failure('invalid_cursor', 'Use next_cursor returned by find_objects.')
        if limit is not None or any(value is not None for value in criteria):
            raise Failure('invalid_cursor_arguments', 'Pass cursor without search filters or limit.')


class Store:
    def __init__(self):
        self.results = OrderedDict()

    def prune(self):
        now = time.monotonic()
        for key, value in list(self.results.items()):
            if now >= value['expires']:
                del self.results[key]

    def start(self, result, limit, *, client=None, strict=False, observed=None):
        self.prune()
        if len(result['objects']) <= limit:
            return self.page(result, limit, None, 0)
        witnesses = {}
        if strict:
            observed = observed or {}
            for obj in result['objects']:
                for key in path(obj['key']):
                    if key in observed:
                        witnesses[key] = observed[key].get('handle')
                witnesses[obj['key']] = obj.get('handle')
        size = len(json.dumps(result, ensure_ascii=False).encode('utf-8', 'surrogatepass'))
        if witnesses:
            size += len(json.dumps(witnesses, ensure_ascii=False).encode('utf-8', 'surrogatepass'))
        if size > MAX_BYTES:
            raise Failure('search_result_too_large', 'The search exceeds the paging cache limit. Narrow the search.')
        while self.results and (len(self.results) >= MAX_SEARCHES or
                sum(v['size'] for v in self.results.values()) + size > MAX_BYTES):
            self.results.popitem(last=False)
        identity = uuid.uuid4().hex
        self.results[identity] = dict(result=deepcopy(result), limit=limit, size=size,
                                     expires=time.monotonic() + TTL, strict=strict,
                                     epoch=getattr(client, '_transport_epoch', None), witnesses=witnesses)
        return self.page(result, limit, identity, 0)

    def resume(self, cursor, *, client=None):
        self.prune()
        identity, separator, offset = cursor.partition(':')
        saved = self.results.get(identity)
        if not separator or not offset.isascii() or not offset.isdecimal():
            raise Failure('invalid_cursor', 'Use next_cursor returned by find_objects.')
        if saved is None:
            raise Failure('cursor_unavailable', 'The cursor expired or belongs to another connection. Repeat the search.')
        offset = int(offset)
        if not 0 < offset < len(saved['result']['objects']) or offset % saved['limit']:
            raise Failure('invalid_cursor', 'Use next_cursor returned by find_objects.')
        if saved.get('strict'):
            import _refs
            registry = _refs.for_client(client)
            if (saved['epoch'] != getattr(client, '_transport_epoch', None) or
                    saved.get('invalid') or any(
                        handle is not None and key in registry._entries and
                        registry._entries[key][1] not in (None, handle)
                        for key, handle in saved['witnesses'].items())):
                raise Failure('cursor_unavailable', 'The saved search contains an outdated element. Repeat the search.')
            _refs.capture_lineage(client, saved['witnesses'])
        return self.page(saved['result'], saved['limit'], identity, offset)

    def observe(self, objects, *, root=None, complete=False, recursive=True, absent=None):
        """Invalidate retained strict observations, never publish an old pair.

        A complete recursive frame proves absence only inside that frame's
        receiver. An application recursive reply omits the window roots.
        """
        self.prune()
        retained = [v for v in self.results.values() if v.get('strict') and not v.get('invalid')]
        if not retained:
            return
        objects = tuple(objects)
        for saved in retained:
            if next(conflicts(saved['witnesses'], objects, root=root, complete=complete,
                              recursive=recursive, absent=absent), None) is not None:
                saved['invalid'] = True

    def observe_native(self, method, key, kind, middle, reply):
        """Only complete, unfiltered native collections establish disappearance.

        At the transport boundary this covers both public and internal traversal,
        including reads performed by older actions, without extra round trips.
        """
        self.prune()
        if not any(v.get('strict') and not v.get('invalid') for v in self.results.values()):
            return
        frame = native_structure(method, key, kind, middle, reply)
        if frame is not None:
            rows, recursive = frame
            self.observe(rows, root=key, complete=True, recursive=recursive)

    @staticmethod
    def page(result, limit, identity, offset):
        total = len(result['objects'])
        objects = result['objects'][offset:offset + limit]
        end = offset + len(objects)
        return dict(deepcopy({k:v for k,v in result.items() if k != 'objects'}),
                    objects=deepcopy(objects), total=total, returned=len(objects), offset=offset,
                    has_more=end < total, next_cursor=f'{identity}:{end}' if end < total else None)


def for_client(client):
    store = getattr(client, '_find_pages', None)
    if not isinstance(store, Store):
        store = client._find_pages = Store()
    return store


def has_strict(client):
    store = getattr(client, '_find_pages', None)
    return isinstance(store, Store) and any(r.get('strict') and not r.get('invalid')
                                           for r in store.results.values())


def observe(client, objects, *, root=None, complete=False, recursive=True, absent=None):
    store = getattr(client, '_find_pages', None)
    if isinstance(store, Store):
        store.observe(objects, root=root, complete=complete, recursive=recursive, absent=absent)
