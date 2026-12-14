"""Read document text, page metadata, diagnostics and downloaded artifacts."""
import base64
import binascii
import hashlib
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import uuid
from html.parser import HTMLParser
from collections import OrderedDict
from copy import deepcopy
from urllib.parse import unquote, unquote_to_bytes

import _html_dom as dom
import _find_pages
import _html_response
import _snapshots
from _connections import client_connected


PAGE_BYTES = 16 * 1024 * 1024
PAGE_LIMIT = 50_000


def _result_too_large():
    return _find_pages.Failure('html_result_too_large', 'The document exceeds the static HTML paging limit.')


class _TextParser(HTMLParser):
    blocks = {'br', 'p', 'div', 'li', 'tr', 'h1', 'h2', 'h3', 'h4', 'pre', 'section'}
    excluded = {'head', 'script', 'style', 'textarea', 'select', 'template', 'iframe', 'object', 'noscript', 'datalist'}
    void = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}

    def __init__(self, paged=False):
        super().__init__()
        self.parts = []
        self.stack = []
        self.remaining = 20_000
        self.truncated = False
        self.has_css = False
        self.paged = paged
        self.storage = 0

    def reserve(self, size):
        self.storage += size
        if self.storage > PAGE_BYTES:
            raise _result_too_large()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'style' or (tag == 'link' and 'stylesheet' in (attrs.get('rel') or '').lower().split()):
            self.has_css = True
        hidden = ('hidden' in attrs or (tag == 'dialog' and 'open' not in attrs) or 'contenteditable' in attrs and attrs['contenteditable'] != 'false'
                  or attrs.get('aria-hidden') == 'true'
                  or re.search(r'(?:^|;)\s*(?:display\s*:\s*none|opacity\s*:\s*0(?:\.0+)?(?=\s*(?:!important|;|$))|visibility\s*:\s*(?:hidden|collapse))\b',
                               attrs.get('style') or '', re.I))
        if attrs.get('style') and not hidden:
            self.has_css = True
        parent = self.stack[-1] if self.stack else None
        suppressed = bool(hidden or tag in self.excluded or (parent and parent['hidden']))
        if parent and parent['closed']:
            suppressed |= tag != 'summary' or parent['summary']
            if tag == 'summary':
                parent['summary'] = True
        if tag not in self.void:
            entry = dict(tag=tag, hidden=suppressed, closed=tag=='details' and 'open' not in attrs, summary=False)
            if self.paged:
                entry['size'] = sys.getsizeof(entry) + sys.getsizeof(tag) + 32
                self.reserve(entry['size'])
            self.stack.append(entry)
        if suppressed:
            return
        if tag in self.blocks:
            self.handle_data('\n')

    def handle_endtag(self, tag):
        if tag in self.void:
            return
        for i in range(len(self.stack)-1, -1, -1):
            if self.stack[i]['tag'] == tag:
                if self.paged:
                    self.storage -= sum(entry['size'] for entry in self.stack[i:])
                del self.stack[i:]
                break
        if tag in self.blocks or tag == 'td':
            self.handle_data('\t' if tag == 'td' else '\n')

    def handle_data(self, data):
        if data and (not self.stack or not (self.stack[-1]['hidden'] or self.stack[-1]['closed'])):
            if self.paged:
                self.reserve(sys.getsizeof(data) + 16)
                self.parts.append(data)
                return
            part = data[:self.remaining]
            if part:
                self.parts.append(part)
                self.remaining -= len(part)
            self.truncated |= len(part) < len(data)


def static_text(result, *, paged=False):
    if not result.get('ok') and 'html' not in result:
        return result
    if result.get('html') is None or result.get('value_status') == 'unavailable':
        return dom.fail('state_unavailable', 'The platform could not read this HTML field.', source='static_markup')
    if paged and sys.getsizeof(result['html']) > PAGE_BYTES:
        raise _result_too_large()
    parser = _TextParser(paged)
    parser.feed(result['html'])
    parser.close()
    if parser.has_css:
        return dom.fail('html_static_visibility_unknown', 'This markup uses stylesheets. Read live text with get_html_context.',
                        source='static_markup')
    text = ''.join(parser.parts).strip()
    if paged and sys.getsizeof(text) > PAGE_BYTES:
        raise _result_too_large()
    return dict(ok=True, source='static_markup', text=text, length=len(text), truncated=parser.truncated)


def get_html_error(arguments):
    address = arguments.get('ref') or arguments.get('key') and arguments.get('handle')
    cursor = arguments.get('cursor')
    if cursor is not None:
        if any(arguments.get(k) is not None for k in ('ref', 'key', 'handle', 'limit', 'offset',
                                                       'presentation', 'name', 'expected_sha256')):
            return dom.fail('invalid_cursor_arguments', 'Use cursor by itself to continue reading static HTML.')
        return None
    limit = arguments.get('limit')
    presentation = arguments.get('presentation')
    if limit is not None:
        maximum = 256 if presentation == 'attachment_names' else PAGE_LIMIT
        if type(limit) is not int or not 1 <= limit <= maximum:
            return dom.fail('invalid_limit', f'Use an integer limit from 1 to {maximum}.')
    offset = arguments.get('offset')
    if offset is not None and (presentation != 'attachment_names' or type(offset) is not int or offset < 0):
        return dom.fail('invalid_arguments', 'offset is a nonnegative integer for attachment_names.')
    name, digest = arguments.get('name'), arguments.get('expected_sha256')
    if presentation == 'attachment':
        if (not isinstance(name, str) or not name or len(name) > 1024 or limit is not None
                or digest is not None and (not isinstance(digest, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', digest))):
            return dom.fail('invalid_arguments', 'Supply an attachment name and optionally its SHA-256.')
    elif name is not None or digest is not None or presentation not in (None, 'text', 'attachment_names'):
        return dom.fail('invalid_arguments', 'Choose static markup, text, attachment_names or attachment.')
    if not address:
        return dom.fail('invalid_arguments', 'Supply the HTML field reference, or continue with cursor.')
    return None


class StaticPages:
    """Keep immutable projections on the controller, scoped to a live transport."""

    def __init__(self):
        self.lock = threading.Lock()
        self.entries = OrderedDict()
        self.size = 0
        self.timer = None

    def _remove(self, identity):
        self.size -= self.entries.pop(identity)['size']

    def _prune(self):
        now = time.monotonic()
        while self.entries:
            identity, saved = next(iter(self.entries.items()))
            if saved['expires'] > now:
                break
            self._remove(identity)

    def _schedule(self):
        if self.entries and self.timer is None:
            expires = next(iter(self.entries.values()))['expires']
            self.timer = threading.Timer(max(0, expires - time.monotonic()), self._expire)
            self.timer.daemon = True
            self.timer.start()
        elif not self.entries and self.timer is not None:
            self.timer.cancel()
            self.timer = None

    def _expire(self):
        with self.lock:
            if self.timer is threading.current_thread():
                self.timer = None
                self._prune()
                self._schedule()

    def remove_client(self, client):
        with self.lock:
            for identity, saved in list(self.entries.items()):
                if saved['client'] is client:
                    self._remove(identity)
            self._schedule()

    @staticmethod
    def _page(value, field, limit, offset=0, identity=None):
        end = min(offset + limit, len(value))
        page = dict(ok=True, offset=offset, total_chars=len(value),
                    next_cursor=f'{identity}:{end}' if end < len(value) else None)
        page[field] = value[offset:end]
        if field == 'text':
            page['source'] = 'static_markup'
        return page

    @staticmethod
    def _available(client, transport):
        return client_connected(client) and getattr(client, 's', None) is transport

    @staticmethod
    def _unavailable():
        return dom.fail('cursor_unavailable', 'The cursor expired or belongs to another connection. Read the field again.')

    def start(self, client, transport, field, value, limit):
        size = sys.getsizeof(value)
        if size > PAGE_BYTES:
            raise _result_too_large()
        with self.lock:
            client._html_static_pages = self
            if not self._available(client, transport):
                return self._unavailable()
            if len(value) <= limit:
                return self._page(value, field, limit)
            size += 512  # Entry, cursor key and OrderedDict links.
            if size > PAGE_BYTES:
                raise _result_too_large()
            self._prune()
            while self.size + size > PAGE_BYTES:
                self._remove(next(iter(self.entries)))
            identity = uuid.uuid4().hex
            self.entries[identity] = dict(client=client, transport=transport, field=field, value=value,
                                          limit=limit, size=size, expires=time.monotonic() + _find_pages.TTL)
            self.size += size
            self._schedule()
            return self._page(value, field, limit, identity=identity)

    def resume(self, client, cursor):
        match = re.fullmatch(r'([a-f0-9]{32}):([1-9][0-9]{0,7})', cursor) if isinstance(cursor, str) else None
        if match is None:
            return dom.fail('invalid_cursor', 'Use next_cursor returned by get_html.')
        identity, offset = match[1], int(match[2])
        with self.lock:
            self._prune()
            self._schedule()
            saved = self.entries.get(identity)
            if (saved is None or saved['client'] is not client
                    or not self._available(client, saved['transport'])):
                return self._unavailable()
            if offset >= len(saved['value']) or offset % saved['limit']:
                return dom.fail('invalid_cursor', 'Use next_cursor returned by get_html.')
            return self._page(saved['value'], saved['field'], saved['limit'], offset, identity)


def static_pages(pool):
    with pool.lock:
        pages = getattr(pool, 'html_static_pages', None)
        if pages is None:
            pages = pool.html_static_pages = StaticPages()
        return pages


CHUNK_BYTES = 160 * 1024
_DOWNLOAD_TARGETS = ('item_ref', 'selector', 'url', 'text', 'within', 'exact')
_BEFORE_TRANSFER = frozenset({
    'html_target_ambiguous', 'html_target_missing', 'html_download_target', 'html_download_url',
    'html_item_stale', 'html_scope_missing', 'html_scope_ambiguous', 'html_scan_incomplete',
    'html_row_identity_unavailable', 'target_hidden', 'invalid_selector',
    'html_field_unavailable', 'inactive_page', 'unsupported_element_type', 'html_document_not_ready',
})
_DISPOSITION_PARAM = re.compile(r';\s*([^;=\s]+)\s*=\s*("(?:\\.|[^"\\])*"|[^;"]*)\s*(?=;|$)')
_DEVICE_FILENAME = re.compile(r'(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$)', re.I)


def download_error(arguments):
    target = {k: arguments.get(k) for k in _DOWNLOAD_TARGETS}
    requested = arguments.get('request_id')
    addressed = any(arguments.get(k) is not None for k in ('key', 'handle', 'ref'))
    if requested is not None:
        if (not isinstance(requested, str) or not re.fullmatch(r'[a-f0-9]{32}', requested)
                or addressed or any(value is not None for value in target.values())):
            return dom.fail('request_unavailable', 'Use request_id without an address or source to continue the download.')
        return None
    address = arguments.get('ref') or arguments.get('key') and arguments.get('handle')
    if not address or sum(target[k] is not None for k in ('item_ref', 'selector', 'url', 'text')) != 1:
        return dom.fail('invalid_arguments', 'Address one HTML field and supply exactly one item_ref, selector, URL or link text.')
    if target['text'] is None and (target['within'] is not None or target['exact'] is not None):
        return dom.fail('invalid_arguments', 'Use within and exact only with link text.')
    url = target.pop('url')
    if url is not None and (not isinstance(url, str) or not url.strip()):
        return dom.fail('invalid_arguments', 'Supply a nonempty URL.')
    return dom.target_error(target)


def remove_partial(job):
    job['part'].unlink(missing_ok=True)


def disconnect(client):
    vars(client).pop('_html_download_directory', None)
    for job in vars(client).pop('_html_downloads', {}).values():
        with job['lock']:
            timer = job.pop('timer', None)
            if timer:
                timer.cancel()
            try:
                remove_partial(job)
            except OSError:
                pass


def expire_download(job):
    with job['lock']:
        if job.get('timer') is not threading.current_thread() or 'result' in job:
            return
        job.pop('timer')
        job['result'] = dom.fail('html_download_expired', 'The incomplete download expired.')
        try:
            remove_partial(job)
        except OSError:
            job['result']['partial_cleanup_failed'] = True


def _disposition_name(disposition):
    ordinary = None
    for match in _DISPOSITION_PARAM.finditer(disposition):
        kind, value = match[1].lower(), match[2].strip()
        if value.startswith('"'):
            value = re.sub(r'\\(["\\])', r'\1', value[1:-1])
        if kind == 'filename' and value and ordinary is None:
            ordinary = value
        if kind == 'filename*':
            parts = value.split("'", 2)
            if (len(parts) != 3 or parts[0].lower() not in ('utf-8', 'iso-8859-1')
                    or not re.fullmatch(r"(?:[a-zA-Z0-9!#$&+.^_\x60|~-]|%[0-9a-fA-F]{2})+", parts[2])):
                continue
            try:
                return unquote_to_bytes(parts[2]).decode(parts[0])
            except UnicodeError:
                pass
    return ordinary


def download_name(reply):
    name = _disposition_name(str(reply.get('disposition') or ''))
    if not name and 'url_filename' in reply:
        name = unquote(reply['url_filename'] or 'download')
    if not name:
        name = reply.get('filename') or 'download'
    name = str(name).replace('\\', '/').rsplit('/', 1)[-1]
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f-\x9f\ud800-\udfff]', '_', name).rstrip(' .')
    if _DEVICE_FILENAME.fullmatch(name.partition('.')[0].rstrip(' ')):
        name = '_' + name
    return name or 'download'


def _component(name, number=1):
    suffix = f' ({number})' if number > 1 else ''
    encoding = 'utf-16-le' if os.name == 'nt' else sys.getfilesystemencoding()
    limit = 510 if os.name == 'nt' else 255
    stem, extension = os.path.splitext(name)
    if len(extension.encode(encoding)) > limit // 2:
        stem, extension = name, ''
    remaining = limit - len((suffix + extension).encode(encoding))
    stem = stem.encode(encoding)[:remaining].decode(encoding, 'ignore').rstrip(' .') or 'download'
    component = stem + suffix + extension
    return '_' + component if _DEVICE_FILENAME.fullmatch(component.partition('.')[0].rstrip(' ')) else component


def _publish(part, name):
    number = 1
    while True:
        final = part.with_name(_component(name, number))
        try:
            if os.name == 'nt':
                part.rename(final)
            else:
                os.link(part, final)
        except FileExistsError:
            number += 1
        else:
            return final


def save_attachment(pictures, name, expected_sha256):
    data = pictures.get(name)
    if data is None:
        return dom.fail('html_attachment_not_found', 'The current HTML response has no attachment with that name.')
    if len(data) > 50 * 1024 * 1024:
        return dom.fail('html_attachment_limit', 'The HTML attachment exceeds 50 MiB.')
    digest = hashlib.sha256(data).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256.lower():
        return dom.fail('html_attachment_changed', 'The current attachment has a different SHA-256.')
    basename = name.replace('\\', '/').rsplit('/', 1)[-1]
    filename = 'file-' + (re.sub(r'[^\w. -]', '_', basename)[:100].strip(' .') or 'download')
    folder = None
    try:
        folder = Path(tempfile.mkdtemp(prefix='testpilot-html-'))
        part = folder / 'transfer.part'
        if part.write_bytes(data) != len(data):
            raise OSError('Incomplete write')
        final = folder / filename
        os.replace(part, final)
    except OSError:
        if folder is not None:
            try:
                part.unlink(missing_ok=True)
                folder.rmdir()
            except OSError:
                return dom.fail('html_download_write_failed', 'Could not save the attachment.', partial_cleanup_failed=True)
        return dom.fail('html_download_write_failed', 'Could not save the attachment.')
    return dict(ok=True, path=str(final), filename=filename, size=len(data), sha256=digest)


def wait_page(runtime, client, key, handle, title, url, previous, timeout):
    last = None
    with dom.wait_budget(client, timeout):
        end = time.monotonic() + timeout
        while True:
            try:
                page = dom.run(runtime, client, 'page', key, handle, previous_document=previous)
            except dom.service.Failure as exc:
                return dict(exc.result, last=last)
            except TimeoutError:
                return dom.fail('html_io_timeout', 'Could not read the HTML page before the deadline.', last=last)
            if page.get('ok'):
                last = {k: v for k, v in page.items() if k != 'ok'}
                if (previous and page.get('changed') is None):
                    return dom.fail('html_document_unknown', 'The previous document can no longer be identified.')
                if ((not previous or page['changed']) and (not title or title in page['title'])
                        and (not url or url in page['url'])):
                    return dict(page, found=True, state='page')
            elif page.get('code') != 'html_document_not_ready':
                return dict(page, last=last)
            elif last is None:
                last = dict(document_state='loading')
            left = end - time.monotonic()
            if left <= 0:
                return dom.fail('html_wait_timeout', 'The requested HTML page was not observed.', last=last)
            time.sleep(min(left, .1))


def matches_page(page, title, url):
    return (not title or title in page['title']) and (not url or url in page['url'])


def unreadable_page(page):
    return (page.get('code') in ('html_document_not_ready', 'inactive_page')
            or page.get('code') == 'html_field_unavailable' and page.get('visible') is False)


def active_scope(runtime, client, root):
    window = runtime._window(client)
    if not window.get('key'):
        if not window.get('ok'):
            return None, window
        if not root and not window.get('native') and window.get('code') in (None, 'no_active_work_window', 'active_window_unavailable'):
            return None, None
        return None, dom.fail('active_window_unavailable', 'The target window could not be identified.')
    if root:
        owner = dom.fields.owner(runtime, root)
        if owner and runtime._collection_parent(owner) != window['key']:
            return None, dom.fail('html_field_unavailable', 'The requested form is not active.')
        if runtime._ref_live_object(client, root) is None:
            return None, dom.fail('element_unavailable', 'The search root is no longer available.')
        if owner:
            return (window['key'], owner, root), None
        if root != window['key']:
            return None, dom.fail('form_required', 'Choose the active window or a root on its form.')
    forms = [obj['key'] for obj in runtime._search_objects(client, window['key']) if obj.get('class') == 'ManagedForm']
    if len(forms) > 1:
        return None, dom.fail('form_required', 'Several forms share the active window. Supply a form root.')
    return ((window['key'], forms[0], forms[0]) if forms else None), None


def discover_page(runtime, client, root, title, url, element=None, expected_document=None, evidence=None):
    scope, error = active_scope(runtime, client, root)
    if error or scope is None:
        return error
    fields = runtime.tc_find_objects(root_key=scope[2], type='HTMLDocumentField')
    if not fields.get('ok'):
        return fields
    candidate = None
    result = None
    loading = False
    states = {}
    for field in fields['objects']:
        page = dom.run(runtime, client, 'page_preview', field['key'], field.get('handle'))
        state = 'readable' if page.get('ok') else page.get('code', 'unavailable')
        states[state] = states.get(state, 0) + 1
        if not page.get('ok'):
            if unreadable_page(page):
                loading |= page['code'] == 'html_document_not_ready'
                continue
            result = page
            break
        if matches_page(page, title, url):
            if candidate is not None:
                result = dom.fail('html_page_ambiguous', 'Several HTML fields match. Narrow the title, URL or root.')
                break
            candidate = field
    if result is None and candidate is not None and not loading:
        page = dom.run(runtime, client, 'page', candidate['key'], candidate.get('handle'))
        if page.get('ok') and matches_page(page, title, url):
            result = dict(ok=True, found=True, page=dict(candidate, **{k:v for k,v in page.items() if k != 'ok'}))
        elif not page.get('ok') and not unreadable_page(page):
            result = page
    if result and result.get('ok'):
        selected = result['page']
        confirmed = dom.run(runtime, client, 'page', selected['key'], selected['handle'])
        if not confirmed.get('ok'):
            result = None if unreadable_page(confirmed) else confirmed
        elif selected['document_id'] != confirmed['document_id'] or not matches_page(confirmed, title, url):
            result = None
        else:
            selected.update(title=confirmed['title'], url=confirmed['url'])
            if element is not None:
                if expected_document and expected_document != selected['document_id']:
                    return dom.fail('html_document_changed', 'The document changed while waiting for the element.')
                observed = dom.run(runtime, client, 'observe', selected['key'], selected['handle'],
                                   condition=element, expected_document=selected['document_id'], emit_target=True)
                if dom.waiting_for_scope(observed, element):
                    observed = dict(condition_met=False)
                elif not observed.get('ok'):
                    return observed
                result.update(condition_met=observed['condition_met'])
                result['observation'] = {k: observed[k] for k in ('found', 'observed') if k in observed}
                if observed.get('scope_ref'):
                    result['scope_ref'] = observed['scope_ref']
                if observed.get('item_ref'):
                    result['item_ref'] = observed['item_ref']
    current, error = active_scope(runtime, client, root)
    if error:
        return error
    if scope == current and evidence is not None:
        evidence.update(states=states, fields=len(fields['objects']))
    return result if scope == current else None


def wait_for_page(runtime, client, root, title, url, timeout, element=None):
    if not (title or url) or any(v is not None and not v.strip() for v in (title, url)):
        return dom.fail('invalid_arguments', 'Supply a nonempty page_title or page_url.')
    if runtime._state.get('rec_active'):
        return dom.fail('execution_not_recordable', 'Finish XML scenario recording before accessing an HTML field.')
    if element is not None:
        error = dom.condition_error(element)
        if error is not None:
            return error
    with dom.wait_budget(client, timeout):
        helper = vars(client).get('_testpilot_service')
        if helper is None:
            helper, _ = dom.service.discover(runtime, client)
        if helper is None:
            return dom.fail('helper_not_ready', 'Connect the Testpilot processing before waiting for HTML pages.')
        if 'html_page_discovery' not in helper.get('capabilities', ()):
            return dom.fail('helper_version_mismatch', 'The connected helper lacks HTML page discovery.')
        if element is not None and 'html_conditions' not in helper.get('capabilities', ()):
            return dom.fail('helper_version_mismatch', 'The connected helper lacks HTML element conditions.')
        expected_document = None
        last = None
        while True:
            evidence = {}
            try:
                result = discover_page(runtime, client, root, title, url, element, expected_document, evidence)
            except dom.service.Failure as exc:
                return dict(exc.result, last=last)
            except TimeoutError:
                return dom.fail('html_io_timeout', 'Could not read the HTML page before the deadline.', last=last)
            if evidence:
                last = evidence
            if result is not None:
                if not result.get('ok') or result.get('condition_met') is not False:
                    return result
                expected_document = result['page']['document_id']
                last = dict(evidence, page=result['page'], observation=result['observation'])
                if result.get('scope_ref'):
                    element = dict(element, within={'item_ref': result['scope_ref']})
            left = client._io_deadline - time.monotonic()
            if timeout and left > 0:
                time.sleep(min(.1, timeout/5, left))
            if not timeout or time.monotonic() >= client._io_deadline:
                return dom.fail('html_wait_timeout', 'The requested HTML page was not observed.', last=last)


def diagnostics(runtime, client, key, handle, operation, cursor, limit, check_scripts=False):
    if type(limit) is not int or not 1 <= limit <= 100:
        return dom.fail('invalid_limit', 'limit must be from 1 to 100.')
    document, collection, offset = None, None, 0
    if cursor:
        try:
            document, collection, position = cursor.split(':')
            uuid.UUID(collection)
            uuid.UUID(document)
            offset = int(position)
            if not 0 <= offset < 2**53 or operation == 'start':
                raise ValueError
        except ValueError:
            return dom.fail('invalid_cursor', 'Use the cursor returned for this document.')
    response = dom.run(runtime, client, 'diagnostics', key, handle, operation=operation,
                       expected_document=document, offset=offset, limit=limit, collection=collection,
                       new_collection=uuid.uuid4().hex if operation == 'start' else None, check_scripts=check_scripts)
    if response.get('ok'):
        response['cursor'] = '%s:%s:%d' % (response['document_id'], response.pop('collection'), response.pop('next_offset'))
    elif (operation == 'read' and response.get('code') == 'html_diagnostics_unavailable'
          and getattr(client, '_html_history_owner', None)
          and dom.history_feature() in (getattr(client, '_testpilot_service', None) or {}).get('capabilities', ())):
        response = dict(response, hint='For errors from page load, call get_html_diagnostics with operation=history and the same field.')
    return response


def inspect_scripts(runtime, client, key, handle, include_external, timeout):
    timeout = 15 if timeout is None else timeout
    if type(timeout) not in (int, float) or not 0 < timeout <= 30:
        return dom.fail('invalid_timeout', 'Script inspection timeout must be positive and at most 30 seconds.')
    job = uuid.uuid4().hex
    document = None
    operation = 'scripts_start'
    with dom.wait_budget(client, timeout):
        while True:
            budget_ms = max(0, int((client._io_deadline - time.monotonic()) * 1000))
            result = dom.run(runtime, client, 'diagnostics', key, handle, operation=operation,
                             include_external=bool(include_external), job=job, expected_document=document,
                             script_budget_ms=budget_ms)
            if not result.get('ok') or not result.get('pending'):
                return result
            operation = 'scripts_poll'
            document = result['document_id']
            left = client._io_deadline - time.monotonic()
            if left <= .15:
                # The document-local job also expires if a navigation or transport error prevents cleanup.
                try:
                    dom.run(runtime, client, 'diagnostics', key, handle, operation='scripts_cancel',
                            include_external=True, job=job, expected_document=document)
                except (dom.service.Failure, RuntimeError, OSError):
                    pass
                return dom.fail('html_wait_timeout', 'The external script inspection did not finish in time.')
            time.sleep(min(.08, left - .15))


def compare_projection(runtime, client, key, handle, snapshot_id, *, read_timeout=None):
    with _html_response._lock(client):
        snapshots = vars(client).get('_html_snapshots', {})
        baseline = snapshots.get(snapshot_id)
    if not baseline or baseline['target'] != (key, handle):
        return dom.fail('html_snapshot_unavailable', 'Create a snapshot of this HTML table again.')
    result = dom.run(runtime, client, 'context', key, handle, presentation='table',
                     item_ref=baseline['target_ref'], limit=100, **baseline['options'],
                     **({'read_timeout': read_timeout} if read_timeout is not None else {}))
    if not result.get('ok'):
        if result.get('code') == 'html_document_changed':
            with _html_response._lock(client):
                for sid,saved in list(snapshots.items()):
                    if saved['target']==baseline['target'] and saved['document']==baseline['document']:
                        del snapshots[sid]
        return result
    before = baseline['rows']
    if result.get('document_id') != baseline['document']:
        with _html_response._lock(client):
            _prune_projections(snapshots,key,handle,result.get('document_id'))
        return dom.fail('html_document_changed', 'The table belongs to a different document.')
    if result.get('columns') != baseline['columns']:
        return dom.fail('html_snapshot_columns_changed', 'The projected columns changed; read the table again.')
    after = projection_rows(result)
    if after is None:
        return dom.fail('html_snapshot_incomplete', 'The current table projection has no complete set of unique row keys.')
    with _html_response._lock(client):
        if vars(client).get('_html_snapshots') is snapshots and snapshots.get(snapshot_id) is baseline:
            # A comparison renews access order, not the original captured data.
            snapshots[snapshot_id] = snapshots.pop(snapshot_id)
    return dict(ok=True, snapshot_id=snapshot_id, document_id=baseline['document'], columns=deepcopy(baseline['columns']),
                added=[dict(row_key=k, cells=v[1], index=v[0]) for k, v in after.items() if k not in before],
                removed=[dict(row_key=k, index=v[0]) for k, v in before.items() if k not in after],
                modified=[dict(row_key=k, cells=v[1], index=v[0]) for k, v in after.items()
                          if k in before and v[1] != before[k][1]],
                moved=[dict(row_key=k, before=before[k][0], after=v[0]) for k, v in after.items()
                       if k in before and v[0] != before[k][0]],
                current_count=len(after))


def projection_rows(result):
    if result.get('truncated') or result.get('next_cursor'):
        return None
    rows = result['items']
    count = result.get('reported_row_count')
    if count is not None and (not str(count).isdecimal() or int(count) != result.get('observed_row_count')):
        return None
    indexed = {}
    for index, row in enumerate(rows, 1):
        key = row.get('row_key')
        if not key or key in indexed or row.get('text_truncated'):
            return None
        indexed[key] = (index, row['cells'])
    return indexed


def save_projection(client, key, handle, result, *, storage, **options):
    if not result.get('ok'):
        return result
    from _html_context_snapshots import transport_valid
    with _html_response._lock(client):
        if not transport_valid(client):
            return dom.fail('html_field_unavailable', 'The HTML connection changed before saving the snapshot.')
        _prune_projections(vars(client).get('_html_snapshots',{}),key,handle,result.get('document_id'))
        rows = projection_rows(result)
        if rows is None or not result.get('target_ref') or not result.get('document_id'):
            return dict(result, snapshot_error='html_snapshot_incomplete',
                        hint='Use a complete table projection with distinct row keys.')
        identity = uuid.uuid4().hex
        entry = deepcopy(dict(target=(key, handle), target_ref=result['target_ref'], document=result['document_id'],
                              options=options, columns=result['columns'], rows=rows))
        entry['size_bytes'] = _snapshots.deep_size(entry) + 256
        if entry['size_bytes'] > storage.memory_bytes:
            return dict(result, snapshot_error='html_snapshot_storage_full')
        snapshots = vars(client).setdefault('_html_snapshots', {})
        size = sum(v['size_bytes'] for v in snapshots.values())
        while snapshots and (len(snapshots) >= storage.limit or size + entry['size_bytes'] > storage.memory_bytes):
            size -= snapshots.pop(next(iter(snapshots)))['size_bytes']
        snapshots[identity] = entry
    return dict(result, snapshot_id=identity)


def _prune_projections(snapshots,key,handle,document):
    if not document:
        return
    for sid,saved in list(snapshots.items()):
        if saved['target'][0]==key and (saved['target'][1]!=handle or saved['document']!=document):
            del snapshots[sid]


def drop_projections(client, key):
    snapshots = vars(client).get('_html_snapshots', {})
    for sid, saved in list(snapshots.items()):
        field = saved['target'][0]
        if field == key or field.startswith(key + '.'):
            del snapshots[sid]


def _download_folder(runtime, client):
    context = runtime._execution.get() if runtime is not None else None
    if context is not None and context.artifacts is not None:
        folder = context.artifacts / 'downloads'
    else:
        journal = runtime._state.get('_call_journal') if runtime is not None else None
        if journal is not None and journal.active:
            folder = journal.store.root / 'downloads' / journal.directory.name
        else:
            folder = vars(client).get('_html_download_directory')
            if folder is None:
                folder = client._html_download_directory = Path(tempfile.mkdtemp(prefix='testpilot-html-'))
    folder.mkdir(parents=True, exist_ok=True)
    return folder.absolute()


def settle_transfer(client, pending, response):
    request_id, operation = pending['html_transfer']
    job = vars(client).get('_html_downloads', {}).get(request_id)
    if job is not None:
        with job['lock']:
            result = dom.unpack(response, job['address'])
            job['reply'] = operation, result
            if operation == 'start':
                if result.get('code') in _BEFORE_TRANSFER:
                    job['released'] = True
                elif result.get('ok'):
                    job['release_document'] = result['document_id']


def _transfer_pending(client, job):
    pending = vars(client).get('_service_pending') or {}
    return (pending.get('html_transfer') or (None,))[0] == job['id']


def _call_transfer(runtime, client, job, operation, end):
    def execute(options):
        return dom.service.execute(runtime, client, mode='html_dom', context='client', options=options,
                                   check_permissions=False, timeout=min(30, dom.remaining(end)))

    if _transfer_pending(client, job):
        execute(dict(action='receipt'))
    if job.get('reply', (None,))[0] == operation:
        return job.pop('reply')[1]
    if operation == 'start' and job['started']:
        return dom.fail('execution_pending', 'The outcome of the download start is still unknown.')
    options = dict(operation=operation, job=job['id'], offset=job['offset'], chunk=CHUNK_BYTES,
                   max_bytes=job['maximum'], expected_document=job['document'] or job.get('release_document'))
    if operation == 'start':
        try:
            reply = dom.run(runtime, client, 'download', job['key'], job['handle'],
                            transfer_target=job['address'], **job['target'], **options)
        finally:
            # A timeout before sending leaves no transfer to reconcile. Once
            # the helper owns this request, only its receipt can resolve it.
            job['started'] = _transfer_pending(client, job) or job.get('reply', (None,))[0] == 'start'
        if reply.get('ok'):
            job['started'] = True
    elif not job['address']:
        reply = dom.run(runtime, client, 'download', job['key'], job['handle'],
                        transfer_target=job['address'], **options)
    else:
        # The processing checks the original field, document and transfer id.
        options.update(job['address'])
        reply = dom.unpack(execute(options), options)
    job.pop('reply', None)
    return reply


def _release_transfer(runtime, client, job, operation, end):
    if not job['started'] or job.get('released'):
        return True
    try:
        if _transfer_pending(client, job):
            dom.service.execute(runtime, client, mode='html_dom', context='client',
                                options=dict(action='receipt'), check_permissions=False,
                                timeout=min(30, dom.remaining(end)))
        if job.get('released'):
            return True
        saved = job.get('reply')
        reply = saved[1] if saved and saved[0] in ('cancel', 'finish') else None
        if reply is None or not reply.get('ok'):
            reply = _call_transfer(runtime, client, job, operation, end)
            if reply.get('code') == 'previous_execution_completed':
                reply = _call_transfer(runtime, client, job, operation, end)
        job['released'] = reply.get('ok') or reply.get('code') == 'html_download_expired'
    except (RuntimeError, OSError):
        return False
    if job['released']:
        job.pop('reply', None)
    return job['released']


def reset_test_downloads(runtime, client, timeout):
    """Release the previous test's transfers before assigning another artifact directory."""
    jobs = vars(client).get('_html_downloads', {})
    end = time.monotonic() + timeout
    with dom.wait_budget(client, timeout):
        for job in jobs.values():
            with job['lock']:
                if not _release_transfer(runtime, client, job, 'cancel', end):
                    raise RuntimeError('Could not confirm cancellation of the previous test’s HTML download.')
    disconnect(client)


def _save_download(job, reply):
    source, status = reply.get('source', 'http'), reply.get('status')
    size = reply['size']
    if (type(size) is not int or size != job['offset'] or source not in ('http', 'blob', 'data')
            or source != 'http' and job['target']['url'] is not None
            or source == 'http' and (type(status) is not int or not 200 <= status < 300)):
        return dom.fail('html_download_invalid', 'The received file size or status is invalid.')
    try:
        final = _publish(job['part'], download_name(reply))
    except OSError:
        return dom.fail('html_download_write_failed', 'Could not publish the file on the controller.')
    result = dict(ok=True, request_id=job['id'], path=str(final), filename=final.name, size=size,
                  source=source, status=status, content_type=reply.get('content_type'), sha256=job['digest'].hexdigest())
    job['result'] = result
    try:
        remove_partial(job)
    except OSError:
        result['partial_cleanup_failed'] = True
    import _artifacts
    if _artifacts.current() is not None:
        try:
            info=_artifacts.regular(final)
            _artifacts.attach_file(result,job.get('_artifact_owner'),info=info)
        except (OSError,_artifacts.ArtifactError):
            result['artifact_error']=dict(code='artifact_unavailable',error='The file was saved, but its download registration failed.')
    if source == 'http' and reply.get('url'):
        from _external_opens import public_target
        public_url = public_target(reply['url'])
        if public_url:
            result['url'] = public_url
    return result


def _advance_download(runtime, client, job, timeout):
    end = time.monotonic() + timeout

    def discard(result):
        result = job['result'] = dict(result, request_id=job['id'])
        try:
            remove_partial(job)
        except OSError:
            result['partial_cleanup_failed'] = True
        _release_transfer(runtime, client, job, 'cancel', end)
        return result

    try:
        with dom.wait_budget(client, timeout):
            while time.monotonic() < end:
                operation = 'read' if job['document'] is not None else 'start'
                reply = _call_transfer(runtime, client, job, operation, end)
                if not reply.get('ok'):
                    if reply.get('code') in ('execution_pending', 'html_io_timeout', 'previous_execution_completed'):
                        break
                    return discard(reply)
                job['document'] = reply['document_id']
                data = base64.b64decode(reply['data'], validate=True)
                if (type(reply['offset']) is not int or reply['offset'] != job['offset'] or len(data) > CHUNK_BYTES
                        or job['offset'] + len(data) > job['maximum']):
                    return discard(dom.fail('html_download_invalid', 'The file exceeded its limit or a chunk was out of order.'))
                if data:
                    try:
                        with job['part'].open('ab') as stream:
                            if stream.write(data) != len(data):
                                raise OSError('Incomplete write')
                    except OSError:
                        return discard(dom.fail('html_download_write_failed', 'Could not save the file on the controller.'))
                    job['digest'].update(data)
                    job['offset'] += len(data)
                if reply['done']:
                    result = _save_download(job, reply)
                    if not result.get('ok'):
                        return discard(result)
                    _release_transfer(runtime, client, job, 'finish', end)
                    return result
                if not data:
                    time.sleep(min(.05, max(0, end-time.monotonic())))
    except (binascii.Error, ValueError, KeyError, TypeError):
        return discard(dom.fail('html_download_invalid', 'The helper returned an invalid file chunk.'))
    except dom.service.Failure as exc:
        if exc.result.get('code') not in ('execution_pending', 'html_io_timeout', 'execution_timeout'):
            return discard(exc.result)
    except (OSError, RuntimeError):
        pass
    if not client_connected(client):
        return discard(dom.fail('html_download_interrupted', 'The test-client connection closed during the download.'))
    job['timer'] = timer = threading.Timer(65, expire_download, args=(job,))
    timer.daemon = True
    timer.start()
    return dom.fail('html_download_pending', 'Continue with request_id within 60 seconds.', request_id=job['id'])


def download(runtime, client, key, handle, *, item_ref, selector, url, request_id, max_mb, timeout,
             text=None, within=None, exact=None):
    invalid = download_error(locals())
    if invalid is not None:
        return invalid
    if type(max_mb) is not int or not 1 <= max_mb <= 50:
        return dom.fail('invalid_limit', 'max_mb must be from 1 to 50.')
    if not dom.action_timeout_valid(timeout):
        return dom.fail('invalid_timeout', 'timeout must be positive and at most 3600 seconds.')
    jobs = vars(client).setdefault('_html_downloads', {})
    if request_id is not None:
        job = jobs.get(request_id)
        if job is None:
            return dom.fail('request_unavailable', 'Use a download request_id from the same connection.')
        _html_response.receipt_origin(client, job.get('_html_transport'))
    else:
        target = dict(item_ref=item_ref, selector=selector, url=url, text=text, within=within, exact=exact)
        service = vars(client).get('_testpilot_service')
        if text is not None and service is not None and 'html_download_text' not in service.get('capabilities', ()):
            return dom.fail('helper_version_mismatch', 'The connected helper cannot download links by text.')
        for previous in jobs.values():
            if 'result' not in previous:
                return dom.fail('html_download_busy', 'Retrieve the active download first.', request_id=previous['id'])
            if previous.get('address') and (previous['key'] == key or _transfer_pending(client, previous)):
                with previous['lock']:
                    _release_transfer(runtime, client, previous, 'finish', time.monotonic() + min(timeout, 3))
                if _transfer_pending(client, previous):
                    return dom.fail('html_download_busy', 'The previous download has not been released.')
        request_id = uuid.uuid4().hex
        try:
            folder = _download_folder(runtime, client)
            part = folder / f'.transfer-{request_id}.part'
            with part.open('xb'):
                pass
        except OSError:
            return dom.fail('html_download_write_failed', 'Could not prepare the download directory on the controller.')
        if len(jobs) >= 8:
            del jobs[next(iter(jobs))]
        job = jobs[request_id] = dict(id=request_id, key=key, handle=handle, target=target, part=part,
                                      maximum=max_mb*1024*1024, digest=hashlib.sha256(), offset=0,
                                      started=False, document=None, address={}, lock=threading.RLock())
        job['_html_transport'] = _html_response.transport_stamp(client)
        job['_artifact_owner'] = getattr(runtime,'_state',{}).get('connection_id')
    with job['lock']:
        if 'result' in job:
            return job['result']
        timer = job.pop('timer', None)
        if timer is not None:
            timer.cancel()
        return _advance_download(runtime, client, job, timeout)
