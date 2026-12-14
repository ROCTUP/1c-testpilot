"""Opt-in strict search and compact suggestions from an already read tree."""
from contextlib import contextmanager
from contextvars import ContextVar
from difflib import SequenceMatcher
import heapq
import time

import _collection
import _check_matching as M
import _checks as C
import _code_execution as E
import _element_observation as O
import _form_observation as F
import _find_pages
import _refs
import _snapshots as N
import tc1c


TRACE = ContextVar('element_search_trace', default=None)
FORM_TRACE = ContextVar('search_form_scope', default=None)
MAX_HINTS = 5


@contextmanager
def trace():
    evidence = []
    token = TRACE.set(evidence)
    try:
        yield evidence
    finally:
        TRACE.reset(token)


@contextmanager
def address_evidence(client):
    """Reuse only native scope reads the caller already performs."""
    data = dict(client=client, forms={}, attempts=0, origin=O.transport_stamp(client))
    token = FORM_TRACE.set(data)
    def received(c, method, key, kind, middle, reply):
        if c is not client or middle != b'\xe1' + b'\x81' * 7:
            return
        frame = _find_pages.native_structure(method, key, kind, middle, reply)
        if frame is not None:
            remember_forms(data, key, frame[0])
    watch = tc1c.REPLY_OBSERVERS.set((*tc1c.REPLY_OBSERVERS.get(), received))
    try:
        yield data
    finally:
        tc1c.REPLY_OBSERVERS.reset(watch)
        FORM_TRACE.reset(token)


def remember_forms(data, root, rows):
    forms = data['forms']
    pairs = {k:o['handle'] for k,o in forms.items()}
    for key in _find_pages.conflicts(pairs, rows, root=root, complete=True, recursive=False):
        forms.pop(key, None)
    for o in rows:
        if o.get('class') == 'ManagedForm':
            if o.get('form_name') and o.get('handle'):
                forms[o['key']] = o
            else:
                forms.pop(o['key'],None)


def capture(root, raw, windows_raw=None):
    evidence = TRACE.get()
    if evidence is not None:
        evidence[:] = [(root, raw, windows_raw)]


def clear_trace():
    evidence = TRACE.get()
    if evidence is not None:
        evidence.clear()
    data = FORM_TRACE.get()
    if data is not None:
        if data['attempts']:
            data['forms'].clear()
        data['attempts'] += 1


def row(obj):
    result = {k: obj.get(k) for k in ('key', 'handle', 'name', 'class', 'type', 'title')}
    result.update({k: obj[k] for k in ('form_name', 'url', 'home_page', 'is_main') if k in obj})
    return result


def hint(obj, reason, blocker=None):
    out = {k: obj.get(k) for k in ('key', 'handle', 'name', 'title', 'class', 'type')}
    out['reason'] = reason
    if blocker:
        out.update(blocker_key=blocker['key'], blocker_handle=blocker.get('handle'), blocker_name=blocker.get('name'))
    return out


def uniform(items):
    cols = list(dict.fromkeys(k for row in items for k in row))
    return [{k: row.get(k) for k in cols} for row in items]


def criteria_match(obj, criteria, budget):
    unknown = False
    for name, wanted in criteria.items():
        attribute = 'class' if name == 'cls' else name
        actual = obj.get(attribute)
        if actual is None:
            if name == 'type' and obj.get('class') in _collection.known_classes() and obj['class'] not in _collection._TYPE_BY_CLASS:
                return False
            unknown = True
            continue
        matched = M.match_name(wanted, actual, budget) if name in ('name', 'title') else actual == wanted
        if matched is False:
            return False
        if matched is None:
            unknown = True
    return None if unknown else True


def suggestions(rows, criteria, *, hidden=(), allowed=lambda obj: True):
    """No native calls, no changes to matching. Keep only the best five hints."""
    if not rows and not hidden:
        return {}
    candidates = []
    count = 0
    selected = set()
    # Hidden exact matches are stronger evidence than spelling guesses.
    for obj, state in hidden:
        if allowed(obj) and obj.get('handle') and obj['key'] not in selected:
            selected.add(obj['key'])
            count += 1
            if len(candidates) < MAX_HINTS:
                candidates.append(hint(obj, state.reason or 'not_visible', state.blocker))
    budget = M.Budget()
    best = []
    texts = [(k, criteria[k]) for k in ('name', 'title') if criteria.get(k)]
    fixed = {k: v for k, v in criteria.items() if k in ('cls', 'type')}
    if texts:
        try:
            for index, obj in enumerate(rows):
                if obj['key'] in selected or not obj.get('handle') or not allowed(obj):
                    continue
                if criteria_match(obj, fixed, budget) is not True:
                    continue
                failures = [(k, wanted) for k, wanted in texts
                            if M.match_name(wanted, obj.get(k), budget) is not True]
                if len(failures) != 1:
                    continue
                name, wanted = failures[0]
                alt = 'title' if name == 'name' else 'name'
                if obj.get(name) is None:
                    continue  # Unknown is not a spelling error.
                literal = wanted.replace('*', '').replace('?', '')
                if not literal or not M.safe_text(wanted):
                    continue
                if M.match_name(wanted, obj.get(alt), budget) is True:
                    score, reason = 2., 'matches_' + alt
                elif len(literal) >= 3 and len(wanted) <= 256 and len(obj[name]) <= 256:
                    budget.use(max(1, len(wanted)*len(obj[name])))
                    score = SequenceMatcher(None, literal.casefold(), obj[name].casefold(), autojunk=False).ratio()
                    if score < .72:
                        continue
                    reason = 'similar_' + name
                else:
                    continue
                count += 1
                item = (score, -index, reason, obj)
                if len(best) < MAX_HINTS:
                    heapq.heappush(best, item)
                elif item[:2] > best[0][:2]:
                    heapq.heapreplace(best, item)
        except M.Limit:
            # Suggestions are optional; do not invent a threshold result.
            return dict(suggestions=uniform(candidates)) if candidates else {}
    for _, _, reason, obj in sorted(best, reverse=True):
        if len(candidates) >= MAX_HINTS:
            break
        candidates.append(hint(obj, reason))
    out = dict(suggestions=uniform(candidates)) if candidates else {}
    if count > len(candidates) and candidates:
        out['suggestions_truncated'] = True
    return out


def suggestions_from_trace(client, evidence, criteria):
    if not evidence:
        return {}
    root, raw, windows_raw = evidence[-1]
    try:
        rows = F.decode_structure(raw, root)
        if windows_raw is not None:
            windows = F.decode_structure(windows_raw, None)
            known = {o['key']: o for o in windows}
            for obj in rows:
                if obj['key'].split('.', 1)[0] not in known:
                    return {}
                if obj['key'] in known and obj != known[obj['key']]:
                    return {}
                known[obj['key']] = obj
            rows = list(known.values())
        uncertain = {o['key'].split('.', 1)[0] for o in rows if o.get('class') == 'ManagedForm'
                     and not o.get('form_name') and getattr(client, '_service_guard_installed', False)}
        # A nested subtree omits its owning form. A previously checked window
        # may have been classified from a descriptor without a metadata name;
        # that is not positive evidence of a public form for new address hints.
        if getattr(client, '_service_guard_installed', False):
            public_forms = {o['key'] for o in rows if o.get('class') == 'ManagedForm' and o.get('form_name')}
            scope = FORM_TRACE.get()
            if scope and scope['client'] is client and scope['origin'] == O.transport_stamp(client):
                public_forms.update(k for k,o in scope['forms'].items()
                                    if not E.protected(client,k) and
                                    F.expected_handle(k) in (None,o['handle']))
            if root and any(form not in public_forms for form in _find_pages.path(root)
                            if _collection.object_class(form) == 'ManagedForm'):
                return {}
            if root and '.' in root and not any(f.startswith(root.split('.', 1)[0] + '.') for f in public_forms):
                return {}
        rows = E.filter_objects(client, rows)
        registry = _refs.for_client(client)
        def allowed(obj):
            entry = registry._entries.get(obj['key'])
            return (obj['key'].split('.', 1)[0] not in uncertain and
                    (entry is None or entry[1] in (None, obj.get('handle'))))
        return suggestions(rows, criteria, allowed=allowed)
    except (N.Failure, ValueError, TypeError, UnicodeError, M.Limit):
        return {}


def _visibility(reader, obj):
    if obj.get('class') in O.O.WINDOW_CLASSES:
        active = reader.active(required=False)
        if active is None or not obj.get('handle'):
            return O.State(None, reason='window_state_unavailable')
        return O.State(O.same_window(active, obj), reason=None if O.same_window(active, obj) else 'inactive_window')
    if not obj.get('handle'):
        return O.State(None, reason='element_state_unavailable')
    return reader.state(obj, 'visible')


def _attempt(reader, criteria, root_key, app, visible_only, anchor):
    roots = reader.roots()
    if app:
        active = reader.active(required=False)
        permitted = dict(roots)
        if active and active['key'] not in permitted:
            main = roots.get('MainFrame' + active['key'][len('HomePage'):]) if active.get('class') == 'HomePage' else None
            if not O.same_window(active, main):
                C.fail('window_state_changed', 'The active work window is outside the observed collection.', transient=True)
            permitted[active['key']] = active
        objects = dict(roots)
        for obj in reader.tree(None):
            if reader.window_key(obj['key']) not in permitted:
                C.fail('search_structure_unavailable', 'An object belongs to an unobserved work window.')
            if obj['key'] in objects and not O.same(objects[obj['key']], obj):
                C.fail('search_structure_unavailable', 'Conflicting object descriptions were returned.')
            objects[obj['key']] = obj
        rows = list(objects.values())
        verify_keys = False
    elif root_key:
        target = reader.lookup(root_key, anchor.get('handle'))
        if anchor.get('object') is not None and not O.same(anchor['object'], target):
            C.fail('ref_unavailable', 'The original search root changed.')
        anchor.update(handle=target['handle'], object=target)
        # lookup already obtained a complete, strict enclosing tree. Reuse its
        # structural slice instead of accepting a conflicting second subtree.
        # Derived roots have their own native source and need their own read.
        rows = (reader.tree(root_key) if root_key == reader.window_key(root_key) or root_key in reader.derived
                else [o for o in reader.window_tree(reader.window_key(root_key)).values()
                      if o['key'].startswith(root_key + '.')])
        verify_keys = [reader.window_key(root_key)] if reader.window_key(root_key) != root_key else False
    else:
        active = reader.active()
        root = reader.root(active['key'])
        if not O.same_window(active, root):
            C.fail('window_state_changed', 'The active work window changed.', transient=True)
        if anchor.get('object') is not None and not O.same_window(anchor['object'], active):
            C.fail('window_state_changed', 'The original search window is no longer active.', transient=True)
        anchor['object'] = active
        reader.pin(root['key'], root['handle'])
        reader.pin(active['key'], active['handle'])
        rows = reader.tree(active['key'])
        verify_keys = False
    matches, uncertain, hidden = [], [], []
    unknown_criteria = unknown_visibility = 0
    public_rows = []
    for obj in rows:
        reader.session.check_budget()
        public = reader.public(obj)
        if public is False:
            continue
        if public is True:
            public_rows.append(obj)
        matching = criteria_match(obj, criteria, reader.budget)
        if matching is False:
            continue
        if public is None:
            unknown_criteria += 1
            continue  # Never publish or probe a potentially protected object.
        state = _visibility(reader, obj) if visible_only else O.State(True)
        if state.value is False:
            if matching is True:
                hidden.append((obj, state))
            continue
        if matching is None:
            unknown_criteria += 1
            if len(uncertain) < MAX_HINTS:
                uncertain.append(hint(obj, 'match_attributes_unavailable'))
        elif state.value is None:
            unknown_visibility += 1
            if len(uncertain) < MAX_HINTS:
                uncertain.append(hint(obj, state.reason or 'visibility_unavailable', state.blocker))
        elif not obj.get('handle'):
            unknown_criteria += 1
            if len(uncertain) < MAX_HINTS:
                uncertain.append(hint(obj, 'element_identity_unavailable'))
        else:
            matches.append(obj)
    reader.verify(structures=True if visible_only else verify_keys)
    # An unknown service form discovered during verification is not an
    # admissible public result even if the earlier tree looked ordinary.
    if any(reader.public(o) is not True for o in matches):
        C.fail('search_state_changed', 'The public search scope changed during reading.', transient=True)
    uncertain = [o for o in uncertain if reader.public(o) is True]
    return matches, uncertain, hidden, public_rows, unknown_criteria, unknown_visibility


def run(S, client, *, action, name=None, cls=None, type=None, title=None, root_key=None,
        scope='window', timeout=0, visible_only=False, require_unique=False, limit=None,
        binding=False):
    criteria = {k: v for k, v in dict(name=name, cls=cls, type=type, title=title).items() if v}
    end = time.monotonic() + max(timeout or 0, 0)
    composition = tc1c.UI_COMPOSITION.get()
    if composition is not None:
        end = min(end, composition.deadline)
    anchor = {'handle': F.expected_handle(root_key)} if root_key else {}
    pins = {root_key: anchor['handle']} if root_key and anchor['handle'] else {}
    origin = O.transport_stamp(client)
    single = action == 'find_object'
    while True:
        try:
            O.require_origin(S, client, origin)
            with O.observing(S, client, action) as reader:
                reader.pins = pins
                found, unknown, hidden, rows, ncriteria, nvisible = _attempt(
                    reader, criteria, root_key, scope == 'application', visible_only, anchor)
                O.require_origin(S, client, origin)
                count = len(found)
                incomplete = ncriteria or nvisible
                if single and require_unique and count > 1:
                    if binding:
                        code, message = 'ambiguous_target', 'A binding requires exactly one complete matching object.'
                    else:
                        code, message = 'ambiguous_object', 'Several elements match. Narrow the search or use find_objects.'
                    result = dict(ok=False, object=None, code=code, error=message,
                                  candidates=uniform([hint(o, 'matched') for o in found[:MAX_HINTS]]),
                                  complete=not incomplete)
                    result['confirmed_match_count' if incomplete else 'match_count'] = count
                    if count > MAX_HINTS:
                        result['candidates_truncated'] = True
                    return result
                if incomplete:
                    result = dict(ok=False, complete=False,
                                  code='search_state_unavailable' if ncriteria else 'visibility_unavailable',
                                  error='The complete matching set could not be established.')
                    if ncriteria:
                        result['reason'] = 'match_attributes_or_scope_unavailable'
                    if nvisible:
                        result['visibility_unknown_count'] = nvisible
                    if single:
                        result['object'] = None
                        result['candidates'] = uniform((unknown + [hint(o, 'matched') for o in found])[:MAX_HINTS])
                    else:
                        result['objects'] = [row(o) for o in found[:limit]]
                        if unknown:
                            result['candidates'] = uniform(unknown)
                elif single and found:
                    return dict(ok=True, object=row(found[0]), complete=True)
                elif found:
                    result = dict(ok=True, objects=[row(o) for o in found], complete=True)
                    return (_find_pages.for_client(client).start(result, limit, client=client, strict=True,
                                                                 observed=reader.seen) if limit is not None else result)
                else:
                    result = (dict(ok=False, object=None, code='target_not_found' if binding else 'object_not_found',
                                   error='No matching element was observed.', complete=True) if single
                              else dict(ok=True, objects=[], complete=True))
                    result.update(suggestions(rows, criteria, hidden=hidden, allowed=lambda o: reader.public(o) is True))
                    seen_c = {o.get('class') for o in rows if o.get('class')}
                    seen_t = {o.get('type') for o in rows if o.get('type')}
                    diag = S._empty_find_diag(cls, type, seen_c, seen_t)
                    if (detail := diag.pop('error_detail', None)):
                        result['note'] = 'nothing matched: ' + detail
                    result.update(diag)
                    if not single and limit is not None:
                        result = _find_pages.for_client(client).start(result, limit, client=client, strict=True)
        except (C.Failure, N.Failure, E.Failure, _refs.RefError, tc1c.OperationError,
                OSError, RuntimeError, ValueError, M.Limit) as exc:
            result = O.failure(exc, complete=False, **({'object': None} if single else {'objects': []}))
            if isinstance(exc, M.Limit):
                result['code'] = 'resource_limit'
            if result['code'] in ('snapshot_structure_unavailable', 'snapshot_unstable', 'structure_unavailable'):
                result['code'] = 'search_structure_unavailable'
            transient = isinstance(exc, C.Failure) and exc.transient
            if not transient:
                return result
            if result['code'] in ('object_state_changed', 'window_state_changed', 'element_state_changed', 'page_state_changed'):
                result['code'] = 'search_state_changed'
        if time.monotonic() >= end:
            return result
        # The first attempt has its own budget; the polling deadline only
        # controls starting the next one, never an already sent frame.
        delay = min(.5, max(0., end - time.monotonic()))
        if composition is not None:
            composition.sleep(delay)
        else:
            time.sleep(delay)
        if time.monotonic() >= end:
            return result
