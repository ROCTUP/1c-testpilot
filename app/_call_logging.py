"""Incremental MCP call journals. No protocol commands and no replayable scenarios."""
from contextvars import ContextVar
from contextlib import contextmanager
from datetime import datetime
import html
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import threading
import time
import uuid
import _log_reports
import _artifacts as _files
from _screenshots import Screenshot


ACTIONS = frozenset({'start_logging', 'stop_logging', 'get_logging_status'})
MODES = ('off', 'actions', 'all')
CURRENT = ContextVar('testpilot_logged_call', default=None)
WAIT = ContextVar('testpilot_logged_wait', default=None)
_SECRET_KEYS = {'password', 'pwd', 'secret', 'token', 'authorization', 'auth',
                'download_url', 'artifact_id', 'pdf_artifact_id'}
_HTML_PRIVATE = {'get_html_context', 'get_html_diagnostics', 'list_html_pages', 'wait_html_page', 'get_external_opens',
                 'download_html_file', 'set_html_value', 'click_html_element', 'wait_html_element', 'focus_html_element',
                 'send_html_keys', 'get_html_screenshot', 'select_html_file', 'click_html_point'}


def html_log(action, data):
    if not isinstance(data, dict):
        return data
    if action == 'click_html_hyperlink' and 'external_opens' in data:
        return {k: v for k, v in data.items() if k != 'external_opens'}
    if action == 'get_html' and (data.get('presentation') == 'attachment' or 'sha256' in data):
        return {k: data[k] for k in ('action', 'presentation', 'ok', 'code', 'size', 'connection_id') if k in data}
    if action == 'get_html' and ('cursor' in data or 'limit' in data or 'total_chars' in data):
        return {k: data[k] for k in ('action', 'presentation', 'ok', 'code', 'offset', 'limit', 'total_chars',
                                     'connection_id') if k in data}
    if action not in _HTML_PRIVATE:
        return data
    public = ('action', 'ok', 'code', 'stage', 'connection_id', 'request_id', 'ref', 'handle', 'key',
              'operation', 'limit', 'offset', 'size', 'status', 'coverage', 'truncated', 'checked',
              'verified', 'clicked', 'input_sent', 'found', 'changed', 'total_fields', 'has_more', 'condition_met',
              'selected', 'change_sent', 'dialog_open', 'width', 'height', 'scope', 'activated')
    return {k: data[k] for k in public if k in data}


def wait_log(data):
    if isinstance(data, Screenshot):
        return html_log('get_html_screenshot', data.metadata)
    if isinstance(data, (tuple, list)):
        return [wait_log(item) for item in data]
    if not isinstance(data, dict):
        return data
    if data.get('presentation') == 'file_selection':
        return html_log('get_html_context', data)
    if data.get('coverage') == 'windows_inspector_retained':
        return html_log('get_html_diagnostics', data)
    if {'request_id', 'selected', 'dialog_open'} <= data.keys():
        return html_log('select_html_file', data)
    if {'total_chars', 'offset', 'next_cursor'} <= data.keys() and ('html' in data or 'text' in data):
        return html_log('get_html', data)
    if 'request_id' in data and ('candidates' in data or {'path', 'sha256', 'size'} <= data.keys()
                                 or str(data.get('code', '')).startswith('html_download')):
        return html_log('download_html_file', data)
    return {k: wait_log(v) for k, v in data.items()}


def enabled(name, default='true'):
    return os.environ.get(name, default).strip().lower() not in ('false', '0', 'no', 'off')


def now():
    return datetime.now().astimezone().isoformat(timespec='milliseconds')


def clean(value):
    if isinstance(value, dict):
        return {str(k): ('***' if str(k).lower() in _SECRET_KEYS or 'password' in str(k).lower()
                         else clean(v)) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [clean(v) for v in value]
    if isinstance(value, bytes):
        return {'binary_bytes': len(value)}
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return str(value)


def encode(value):
    return (json.dumps(clean(value), ensure_ascii=False) + '\n').encode('utf-8', errors='backslashreplace')


def observe(result, picture=None):
    call = CURRENT.get()
    if call is not None:
        call['result'] = clean(html_log(call.get('action'), result))
        call['picture'] = picture


_HTML = '''<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>1C Testpilot — журнал</title>
<style>body{font:16px system-ui;margin:24px auto;max-width:1100px;padding:0 16px;color:#182332}
header{position:sticky;top:0;z-index:2;background:white;padding:20px 0 16px;border-bottom:1px solid #dce2ea}
header h1{font-size:26px;line-height:1.3;margin:0 0 18px;letter-spacing:-.4px}
.toolbar{display:flex;align-items:center;flex-wrap:wrap;gap:12px}
.fold-controls{display:flex;align-items:center;gap:8px}
.fold-controls button{display:inline-flex;align-items:center;justify-content:center;width:44px;height:44px;padding:10px;color:#526071;border:1px solid #cbd5e1;border-radius:8px;background:#f8fafc;cursor:pointer}
.fold-controls button:hover{background:#edf2f7;color:#182332}.fold-controls button:focus-visible{outline:2px solid #2563eb;outline-offset:2px}
.fold-controls svg{width:22px;height:22px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.search-box{display:flex;align-items:center;flex:1 1 280px;gap:10px;min-width:0;padding:0 12px;border:1px solid #cbd5e1;border-radius:8px;background:#f8fafc}
.search-box svg{width:18px;height:18px;flex:none;color:#64748b}
.search-box input{width:100%;min-width:0;height:42px;border:0;outline:0;background:transparent;font:inherit;color:inherit}
.search-box input::placeholder{color:#64748b}.search-box:focus-within{border-color:#2563eb;box-shadow:0 0 0 3px #2563eb20}
.error-filter{display:flex;align-items:center;gap:9px;min-height:42px;padding:0 12px;border:1px solid #dce2ea;border-radius:8px;cursor:pointer;white-space:nowrap}
.error-filter input{width:16px;height:16px;margin:0;accent-color:#b42318}.error-filter:has(input:checked){background:#fff1f0;border-color:#f0aaa3;color:#9d271c}
.refresh{font:inherit;font-weight:600;color:#334155;background:#f8fafc;border:1px solid #cbd5e1;border-radius:8px;padding:10px 16px;cursor:pointer}
.refresh:hover{background:#edf2f7}.refresh:focus-visible,.error-filter:focus-within{outline:2px solid #2563eb;outline-offset:2px}
.header-note{display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px 20px;margin-top:12px;font-size:13px;color:#64748b}
@media(max-width:600px){header h1{font-size:22px}.search-box{flex-basis:100%}.error-filter{flex:1}.header-note{flex-direction:column}}
article,.pytest-step{border:1px solid #ccd3dd;border-radius:8px;padding:16px;margin:16px 0}
article.failed,.pytest-step.failed,.pytest-step.broken{border-left:5px solid #b42318}summary{cursor:pointer}
.wait-probe{margin:12px 0;padding:12px;border:1px solid #dce2ea;border-radius:8px}
article.waiting{border-left:5px solid #64748b}
.call-title{font-size:18px}.call-meta{display:block;margin-top:10px}.call-body{margin-top:12px}
pre{white-space:break-spaces;word-break:normal;overflow-wrap:anywhere;font-size:13px}
.json-line{display:block;padding-left:var(--json-indent);text-indent:calc(-1 * var(--json-indent))}
mark.search-hit{background:#fde68a;color:#182332;border-radius:2px}
img{max-width:100%;max-height:420px}small{color:#526071}.notice{color:#9d271c}
.screenshot-link{cursor:zoom-in}
#image-viewer{width:94vw;height:92vh;max-width:none;max-height:none;padding:0;border:1px solid #475569;border-radius:12px;background:#111827;color:#f1f5f9;overflow:hidden}
#image-viewer::backdrop{background:#0f172acc;backdrop-filter:blur(3px)}
.viewer-shell{display:flex;flex-direction:column;width:100%;height:100%;background:#111827}
.viewer-shell:fullscreen{width:100vw;height:100vh}
.viewer-bar{display:flex;align-items:center;flex-wrap:wrap;gap:10px;padding:12px 16px;border-bottom:1px solid #334155}
#image-title{flex:1;min-width:120px;font-size:15px;overflow-wrap:anywhere}
.viewer-bar button{display:inline-flex;align-items:center;justify-content:center;width:36px;height:36px;flex:none;color:#cbd5e1;border:0;border-radius:6px;background:transparent;padding:7px;cursor:pointer}
.viewer-bar button svg{width:22px;height:22px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
#image-fullscreen .icon-collapse{display:none}#image-fullscreen[aria-pressed="true"] .icon-expand{display:none}#image-fullscreen[aria-pressed="true"] .icon-collapse{display:block}
.viewer-bar button:hover:not(:disabled){background:#334155}.viewer-bar button:focus-visible{outline:2px solid #93c5fd;outline-offset:2px}
.viewer-bar button:disabled{opacity:.3;cursor:default}
#image-position{min-width:5ch;text-align:center;color:#cbd5e1;font-size:13px;font-variant-numeric:tabular-nums}
.viewer-stage{position:relative;flex:1;min-height:0;padding:12px;overflow:auto}
.image-nav{position:absolute;top:50%;transform:translateY(-50%);display:flex;align-items:center;justify-content:center;width:52px;height:52px;padding:8px;border:1px solid #ffffff50;border-radius:50%;background:#0f172acc;color:white;box-shadow:0 2px 12px #0006;cursor:pointer}
.image-nav svg{width:32px;height:32px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.image-nav:hover:not(:disabled){background:#0f172a}.image-nav:focus-visible{outline:3px solid #93c5fd;outline-offset:3px}
.image-nav:disabled{opacity:.3;cursor:default}
#image-previous{left:24px}#image-next{right:24px}
@media(max-width:600px){.image-nav{width:44px;height:44px}#image-previous{left:16px}#image-next{right:16px}}
#viewer-image{display:block;width:100%;height:100%;max-width:none;max-height:none;object-fit:contain}
#image-viewer.expanded{width:100vw;height:100vh;margin:0;border:0;border-radius:0}
#viewer-note{margin:0;padding:8px 16px;color:#cbd5e1;font-size:13px}
</style>
<header><h1>1C Testpilot — журнал вызовов</h1>
<div class="toolbar">
<label class="search-box">
<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4.5 4.5"/></svg>
<input id="search" type="search" aria-label="Поиск по действию или тексту" placeholder="Поиск по действию или тексту" oninput="filter()">
</label>
<div class="fold-controls" role="group" aria-label="Отображение блоков">
<button type="button" id="collapse-all" onclick="setAllExpanded(false)" title="Свернуть всё" aria-label="Свернуть всё"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 11 6-6 6 6m-12 8 6-6 6 6"/></svg></button>
<button type="button" id="expand-all" onclick="setAllExpanded(true)" title="Развернуть всё" aria-label="Развернуть всё"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 5 6 6 6-6m-12 8 6 6 6-6"/></svg></button>
</div>
<label class="error-filter"><input id="errors" type="checkbox" onchange="filter()"> Только ошибки</label>
<button class="refresh" type="button" onclick="location.reload()">Обновить</button>
</div>
<div class="header-note"><span>Обновите отчёт, чтобы увидеть новые вызовы.</span><span>Время — в часовом поясе MCP-сервера.</span></div></header>
<dialog id="image-viewer" aria-labelledby="image-title">
<div class="viewer-shell" id="viewer-shell">
<div class="viewer-bar"><strong id="image-title" aria-live="polite">Снимок экрана</strong>
<span id="image-position"></span>
<button type="button" id="image-fullscreen" onclick="toggleImageFullscreen()" title="Во весь экран" aria-label="Во весь экран" aria-pressed="false">
<svg class="icon-expand" viewBox="0 0 24 24" aria-hidden="true"><path d="M8 3H3v5m13-5h5v5M3 16v5h5m13-5v5h-5"/></svg>
<svg class="icon-collapse" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 8h5V3m8 0v5h5M8 21v-5H3m18 0h-5v5"/></svg></button>
<button type="button" onclick="closeImageViewer()" autofocus title="Закрыть" aria-label="Закрыть просмотр изображения"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18"/></svg></button></div>
<div class="viewer-stage"><img id="viewer-image" alt="Снимок окна 1С">
<button type="button" class="image-nav" id="image-previous" onclick="moveImage(-1)" title="Предыдущий снимок (←)" aria-label="Предыдущий снимок"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m14 6-6 6 6 6"/></svg></button>
<button type="button" class="image-nav" id="image-next" onclick="moveImage(1)" title="Следующий снимок (→)" aria-label="Следующий снимок"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m10 6 6 6-6 6"/></svg></button>
</div>
<p id="viewer-note" role="status" hidden></p>
</div></dialog>
<script>function highlightMatches(element,matches){
const walker=document.createTreeWalker(element,NodeFilter.SHOW_TEXT),nodes=[];
let node,offset=0,first=0;
while(node=walker.nextNode())nodes.push(node);
for(const node of nodes){
const text=node.data,end=offset+text.length;
while(first<matches.length&&matches[first].index+matches[first][0].length<=offset)first++;
const fragment=document.createDocumentFragment();let used=0;
for(let i=first;i<matches.length&&matches[i].index<end;i++){
const start=Math.max(0,matches[i].index-offset),stop=Math.min(text.length,matches[i].index+matches[i][0].length-offset);
fragment.append(document.createTextNode(text.slice(used,start)));
const mark=document.createElement('mark');mark.className='search-hit';mark.textContent=text.slice(start,stop);
fragment.append(mark);used=stop;
}
if(used){fragment.append(document.createTextNode(text.slice(used)));node.replaceWith(fragment);}
offset=end;
}
}
function filter(){
const query=document.getElementById('search').value;
const escaped=Array.from(query,c=>('.*+?^${}()|[]'.includes(c)||c.charCodeAt(0)===92)?String.fromCharCode(92)+c:c).join('');
const pattern=query?new RegExp(escaped,'giu'):null;
const err=document.getElementById('errors').checked;
document.querySelectorAll('article').forEach(e=>{
e.querySelectorAll('mark.search-hit').forEach(mark=>{const parent=mark.parentNode;mark.replaceWith(document.createTextNode(mark.textContent));parent.normalize();});
const matches=pattern?[...e.textContent.matchAll(pattern)]:[];
e.hidden=(err&&!e.classList.contains('failed'))||(pattern!==null&&matches.length===0);
if(!e.hidden&&matches.length)highlightMatches(e,matches);
});
document.querySelectorAll('.pytest-step').forEach(e=>{
e.hidden=(err&&!e.matches('.failed,.broken')&&!e.querySelector('.failed,.broken'))||
(pattern!==null&&[...e.textContent.matchAll(pattern)].length===0);
});
}
function setAllExpanded(expanded){document.querySelectorAll('article details,.pytest-step details').forEach(e=>{e.open=expanded;});}
const imageViewer=document.getElementById('image-viewer'), viewerShell=document.getElementById('viewer-shell');
const viewerImage=document.getElementById('viewer-image'), viewerNote=document.getElementById('viewer-note');
let previousOverflow='';
let imageLinks=[],imageIndex=-1;
function showImage(index){
if(index<0||index>=imageLinks.length)return;
imageIndex=index;const link=imageLinks[index];viewerImage.src=link.href;
const title=link.closest('article').querySelector('.call-title').textContent;
document.getElementById('image-title').textContent=title;viewerImage.alt=title;
document.getElementById('image-position').textContent=`${index+1} / ${imageLinks.length}`;
document.getElementById('image-previous').disabled=index===0;
document.getElementById('image-next').disabled=index===imageLinks.length-1;
document.querySelector('.viewer-stage').scrollTo(0,0);
}
function moveImage(offset){if(imageViewer.open)showImage(imageIndex+offset);}
document.addEventListener('keydown',event=>{
if(!imageViewer.open||event.altKey||event.ctrlKey||event.metaKey||event.shiftKey)return;
if(event.key==='ArrowLeft'||event.key==='ArrowRight'){
event.preventDefault();moveImage(event.key==='ArrowLeft'?-1:1);
}
});
document.addEventListener('click',event=>{
const link=event.target.closest('a.screenshot-link');
if(!link||event.ctrlKey||event.metaKey||event.shiftKey||event.altKey||event.button!==0)return;
if(typeof imageViewer.showModal!=='function')return;
event.preventDefault();
imageLinks=[...document.querySelectorAll('a.screenshot-link')].filter(link=>!link.closest('[hidden]'));
showImage(imageLinks.indexOf(link));
viewerNote.hidden=true;imageViewer.classList.remove('expanded');
previousOverflow=document.documentElement.style.overflow;document.documentElement.style.overflow='hidden';
imageViewer.showModal();updateFullscreenButton();
});
async function closeImageViewer(){
if(document.fullscreenElement===viewerShell){try{await document.exitFullscreen();}catch(e){}}
imageViewer.close();
}
imageViewer.addEventListener('cancel',event=>{event.preventDefault();closeImageViewer();});
imageViewer.addEventListener('click',event=>{if(event.target===imageViewer)closeImageViewer();});
imageViewer.addEventListener('close',()=>{
document.documentElement.style.overflow=previousOverflow;viewerImage.removeAttribute('src');
imageLinks=[];imageIndex=-1;
imageViewer.classList.remove('expanded');viewerNote.hidden=true;updateFullscreenButton();
});
function updateFullscreenButton(){
const full=document.fullscreenElement===viewerShell||imageViewer.classList.contains('expanded');
const button=document.getElementById('image-fullscreen'),label=full?'Свернуть':'Во весь экран';
button.title=label;button.setAttribute('aria-label',label);
button.setAttribute('aria-pressed',String(full));
}
async function toggleImageFullscreen(){
try{
if(document.fullscreenElement===viewerShell)await document.exitFullscreen();
else if(imageViewer.classList.contains('expanded'))imageViewer.classList.remove('expanded');
else if(document.fullscreenEnabled&&viewerShell.requestFullscreen)await viewerShell.requestFullscreen();
else throw new Error('Fullscreen unavailable');
viewerNote.hidden=true;
}catch(e){
imageViewer.classList.add('expanded');viewerNote.textContent='Полноэкранный режим недоступен. Изображение развёрнуто в окне браузера.';viewerNote.hidden=false;
}
updateFullscreenButton();
}
document.addEventListener('fullscreenchange',updateFullscreenButton);
</script>
'''


def json_block(value):
    lines = []
    for line in json.dumps(value, ensure_ascii=False, indent=2).splitlines():
        # Keep a hanging indent without letting long object-address keys fill the block.
        key = re.match(r'^\s*"(?:[^"\\]|\\.)*":\s*', line)
        leading = len(line) - len(line.lstrip(' '))
        indent = min(24, max(leading + 8, key.end() + 1 if key else 0))
        content = re.sub(r'([.\-\u2013\u2014])', r'\1<wbr>', html.escape(line, quote=True))
        lines.append(f'<span class="json-line" style="--json-indent:min({indent}ch,20vw)">'
                     + content + '</span>')
    return '<pre>' + ''.join(lines) + '</pre>'


def card(event, probe=False):
    esc = lambda v: html.escape(str(v), quote=True)
    result = event['result']
    skipped = isinstance(result, dict) and result.get('skipped')
    failed = not skipped and isinstance(result, dict) and (result.get('ok') is False or 'exception' in result)
    tag = 'div' if probe else 'article'
    state = 'wait-probe' if probe else ('skipped' if skipped else 'failed' if failed else 'passed')
    status = 'Проверка' if probe else ('Пропущено' if skipped else 'Ошибка' if failed else 'Ответ получен')
    text = (f'<{tag} class="{state}"><details class="call" open>'
            f'<summary><strong class="call-title">#{event["call_id"]} '
            f'{esc(_log_reports.title(event))}</strong><small class="call-meta">'
            f'{esc(event["time"])} · {esc(event["connection_id"])} · '
            f'{event["duration_ms"]} мс · {status}</small></summary>'
            '<div class="call-body">')
    for label, key in [('Параметры', 'arguments'), ('Адреса элементов', 'targets'), ('Результат', 'result')]:
        text += f'<details><summary>{label}</summary>{json_block(event.get(key, {}))}</details>'
    shot = event.get('screenshot', {})
    if shot.get('path'):
        path = esc(shot['path'])
        text += f'<p><a class="screenshot-link" href="{path}" target="_blank"><img loading="lazy" src="{path}" alt="Состояние после вызова"></a></p>'
    if shot:
        text += '<details><summary>Захват экрана</summary>' + json_block(shot) + '</details>'
    return (text + f'</div></details></{tag}>\n').encode('utf-8')


class Journal:
    def __init__(self, store, directory, connection_id, mode, reports=('html',)):
        self.store, self.directory = store, directory
        self.connection_id, self.mode = connection_id, mode
        self.active = True
        self.reason = None
        self.calls = self.completed = self.bytes = self.screenshot_errors = 0
        self.started_at = now()
        self.reports = reports
        self.report_errors = []
        self.sink = None
        self.stopped = False
        self.registry = _files.current()
        self.provenance = self.registry is not None or 'pdf' in reports
        self.files = {}
        self.folder_identities={}
        self._hashes = {}
        self._pytest_steps = set()
        self.provenance_invalid = False
        self.completion = threading.Event()
        self.sealed=threading.Event()
        self._stop_lock = threading.RLock()
        self.final_summary = None
        self.completed_identity = self.completed_digest = None
        self.pdf_status = 'pending' if 'pdf' in reports else None
        self.pdf_report = self.pdf_artifact_id = None
        self.pdf_deadline = None
        self.pdf_cancelled = threading.Event()
        self._pdf_state_lock=threading.Lock()
        self.artifact_error = None

    def report_event(self, method, event):
        if self.sink is not None:
            try:
                getattr(self.sink, method)(event)
            except Exception as exc:
                if len(self.report_errors) < 10:
                    self.report_errors.append(dict(format='allure', error=str(exc)))
                logging.getLogger(__name__).warning('Allure report failed: %s', exc)

    def html(self, data):
        if 'html' in self.reports:
            self.store.append(self, 'report.html', data)

    def status(self):
        result=dict(ok=True, active=self.active, logging_id=self.directory.name,
                    connection_id=self.connection_id, screenshot_mode=self.mode,
                    started_at=self.started_at, calls=self.calls, completed=self.completed,
                    bytes=self.bytes, screenshot_errors=self.screenshot_errors,
                    directory=str(self.directory), journal=str(self.directory / 'events.jsonl'),
                    report=str(self.directory / 'report.html') if 'html' in self.reports else None,
                    reports=list(self.reports), report_errors=list(self.report_errors),
                    allure_results=(str(self.store.allure_directory or self.directory / 'allure-results')
                                    if 'allure' in self.reports else None), reason=self.reason)
        if self.pdf_status is not None:
            result.update(pdf_status=self.pdf_status,pdf_report=self.pdf_report)
            if self.pdf_artifact_id is not None:result['pdf_artifact_id']=self.pdf_artifact_id
            if self.stopped and not self.completion.is_set() and self.pdf_status in ('ready','error'):
                result['finalization_pending']=True
        if self.artifact_error is not None:result['artifact_error']=dict(self.artifact_error)
        return result

    def pause(self, reason):
        self.active = False
        self.reason = reason
        logging.getLogger(__name__).warning('Call logging paused (%s): %s', self.directory.name, reason)

    def project_steps(self):
        if self.store.pytest_steps is None or not self.active:
            return None
        with self.store.lock:
            current = None
            for step in self.store.pytest_steps():
                identity = step['step_id']
                if identity not in self._pytest_steps:
                    event = dict(step, event='pytest_step_start', connection_id=self.connection_id)
                    if not self.store.append(self, 'events.jsonl', encode(event)):
                        break
                    self._pytest_steps.add(identity)
                    title = html.escape(step['description'])
                    self.html((f'<section id="{identity}" class="pytest-step waiting"><details class="call" open>'
                               f'<summary><strong class="call-title">{title}</strong>'
                               '<small class="call-meta">Этап выполняется</small></summary><div class="call-body">\n'
                               ).encode('utf-8'))
                current = identity
            return current

    def finish_step(self, step):
        with self.store.lock:
            identity = step['step_id']
            if identity not in self._pytest_steps or not self.active:
                return
            event = dict(step, event='pytest_step_finish', time=now(), connection_id=self.connection_id)
            if not self.store.append(self, 'events.jsonl', encode(event)):
                return
            self._pytest_steps.remove(identity)
            state = _log_reports.status(event)
            caption = {'passed': 'Этап завершён', 'skipped': 'Этап пропущен'}.get(state, 'Ошибка этапа')
            result = event['result']
            text = f'<p class="notice">{html.escape(result["error"])}</p>' if result.get('error') else ''
            label = json.dumps(f'{caption} · {step["duration_ms"]} мс', ensure_ascii=False)
            self.html((text + '</div></details></section>\n'
                       f'<script>(()=>{{const e=document.getElementById("{identity}");'
                       f'e.className="pytest-step {state}";e.querySelector(".call-meta").textContent={label};}})();</script>\n'
                       ).encode('utf-8'))

    def pytest_failure(self, phase, error, evidence, picture):
        if phase not in ('setup', 'call', 'teardown'):
            raise ValueError('Unknown pytest phase.')
        with self.store.lock:
            if not self.active:
                return None
            event = dict(event='pytest_failure', failure_id='failure-' + phase, phase=phase,
                         description=f'Ошибка pytest ({phase})', time=evidence['time'],
                         connection_id=self.connection_id, result=dict(ok=False, error=error['message']),
                         diagnostics=evidence)
            step = evidence.get('step_id')
            if step:
                event['parent_step_id'] = step
            path = None
            if picture is not None:
                relative = f'screenshots/failure-{phase}.png'
                if self.store.append(self, relative, picture.png, exclusive=True):
                    path = self.directory / relative
                    event['screenshot'] = dict(path=relative, metadata=picture.metadata)
            if self.store.append(self, 'events.jsonl', encode(event)):
                self._failure_html(event)
            return path

    def _failure_html(self, event):
        text = (f'<article class="failed"><details class="call" open><summary><strong class="call-title">'
                f'{html.escape(event["description"])}</strong></summary><div class="call-body">'
                f'<p class="notice">{html.escape(event["result"]["error"])}</p>')
        step = event.get('parent_step_id')
        if step:
            label = ' → '.join(event['diagnostics']['step_path'])
            text += f'<p><a href="#{html.escape(step, quote=True)}">{html.escape(label)}</a></p>'
        shot = event.get('screenshot')
        if shot:
            relative = shot['path']
            text += (f'<p><a class="screenshot-link" href="{relative}">'
                     f'<img loading="lazy" src="{relative}" alt="Снимок при ошибке pytest"></a></p>')
        text += '<details><summary>Диагностика</summary>' + json_block(clean(event['diagnostics'])) + '</details>'
        self.html((text + '</div></details></article>\n').encode('utf-8', errors='backslashreplace'))

    def begin(self, tool, action, arguments, targets):
        if not self.active:
            return None
        step = self.project_steps()
        self.calls += 1
        call = dict(event='start', call_id=self.calls, time=now(), connection_id=self.connection_id,
                    tool=tool, action=action, arguments=clean(html_log(action, arguments)), targets=clean(targets))
        parent = CURRENT.get()
        if parent is not None and parent.get('connection_id') == self.connection_id:
            call['parent_call_id'] = parent['call_id']
        waiting = WAIT.get()
        if waiting is not None and waiting[0] is self:
            call['wait_id'] = waiting[1]
        if step is not None and 'parent_call_id' not in call and 'wait_id' not in call:
            call['parent_step_id'] = step
        if not self.store.append(self, 'events.jsonl', encode(call)):
            return None
        self.report_event('begin', call)
        if action == 'run_scenario':
            self.html((f'<article id="scenario-{self.calls}" class="waiting"><details class="call" open>'
                       f'<summary><strong class="call-title">#{self.calls} Сценарий / run_scenario</strong>'
                       '<small class="call-meta">Сценарий выполняется</small></summary><div class="call-body">'
                       '<details><summary>Параметры</summary>' + json_block(call['arguments'])
                       + '</details>\n').encode('utf8'))
        return dict(call, clock=time.monotonic(), result=None, picture=None)

    def finish(self, call, capture=None):
        if call is None:
            return
        html_projection = call['action'] == 'get_html' and call['arguments'].get('presentation') in (
            'text', 'attachment_names', 'attachment')
        if self.mode == 'actions' and (call['action'] in _HTML_PRIVATE or html_projection):
            capture = None
        event = {k: v for k, v in call.items() if k not in ('clock', 'picture')}
        if isinstance(event.get('result'), dict) and 'total_chars' in event['result'] and call['action'] == 'get_html':
            event['result'] = html_log('get_html', event['result'])
        elif html_projection:
            event['result'] = html_log('get_html_context', event.get('result'))
        else:
            event['result'] = html_log(call['action'], event.get('result'))
        event.update(event='finish', time=now(), duration_ms=round((time.monotonic() - call['clock']) * 1000))
        event = clean(event)
        # Persist the outcome BEFORE capture: a helper crash must not hide a performed action.
        if not self.store.append(self, 'events.jsonl', encode(event)):
            self.report_event('finish', event)
            return
        self.completed += 1
        # Polling belongs to one wait step, not to the screenshot timeline.
        # In particular, an expected missing window must not trigger capture.
        if 'wait_id' not in call and (capture is not None or (self.mode != 'off' and call['picture'] is not None)):
            shot = {'captured_at': now()}
            try:
                picture = call['picture'] if call['picture'] is not None else capture()
                path = f'screenshots/{call["call_id"]:06d}.png'
                if self.store.append(self, path, picture.png):
                    metadata = (html_log(call['action'], picture.metadata) if call['action'] == 'get_html_screenshot'
                                else picture.metadata)
                    shot.update(path=path, metadata=clean(metadata))
                else:
                    shot.update(code=self.reason, error='Screenshot was not saved.')
            except Exception as exc:
                self.screenshot_errors += 1
                shot.update(code=getattr(exc, 'code', 'screenshot_failed'), error=str(exc))
            shot['captured_at'] = now()
            event['screenshot'] = shot
            if not self.store.append(self, 'events.jsonl', encode(dict(event='screenshot', call_id=call['call_id'], **shot))):
                self.report_event('finish', event)
                return
        if call['action'] == 'run_scenario':
            failed = isinstance(event.get('result'), dict) and event['result'].get('ok') is False
            summary = json.dumps(f'{event["duration_ms"]} мс · ' + ('Ошибка' if failed else 'Сценарий завершён'), ensure_ascii=False)
            self.html(('<details><summary>Результат сценария</summary>' + json_block(event['result'])
                       + '</details></div></details></article>\n<script>(()=>{const e=document.getElementById("scenario-'
                       + str(call['call_id']) + '");e.className="'
                       + ('failed' if failed else 'passed') + '";e.querySelector(".call-meta").textContent='
                       + summary + ';})();</script>\n').encode('utf8'))
        else:
            self.html(card(event, probe='wait_id' in event))
        self.report_event('finish', event)

    def begin_wait(self, description, timeout, interval):
        step = self.project_steps()
        identity = 'wait-' + uuid.uuid4().hex
        event = dict(event='wait_start', wait_id=identity, time=now(),
                     connection_id=self.connection_id, description=description,
                     timeout=timeout, interval=interval)
        parent = CURRENT.get()
        if parent is not None:
            event['parent_call_id'] = parent['call_id']
        elif step is not None:
            event['parent_step_id'] = step
        self.store.append(self, 'events.jsonl', encode(event))
        self.report_event('begin', event)
        heading = (f'<article id="{identity}" class="waiting"><details class="call" open>'
                   f'<summary><strong class="call-title">{html.escape(description)}</strong>'
                   '<small class="call-meta">Ожидание выполняется</small></summary>'
                   '<details><summary>Подробности проверок</summary>\n')
        self.html(heading.encode('utf8'))
        return identity

    def finish_wait(self, identity, result, attempts, seconds):
        result = clean(wait_log(result))
        event = dict(event='wait_finish', wait_id=identity, time=now(),
                     connection_id=self.connection_id, result=result,
                     attempts=attempts, duration_ms=round(seconds * 1000))
        self.store.append(self, 'events.jsonl', encode(event))
        failed = not result.get('ok')
        status = 'Ошибка ожидания' if failed else 'Ожидание завершено'
        summary = json.dumps(f'{status} · {seconds:.2f} с · Проверок: {attempts}', ensure_ascii=False)
        ending = ('</details><details><summary>Результат ожидания</summary>'
                  + json_block(result) + '</details></details></article>\n'
                  + f'<script>(()=>{{const e=document.getElementById("{identity}");'
                  + f'e.className="{"failed" if failed else "passed"}";'
                  + f'e.querySelector(".call-meta").textContent={summary};}})();</script>\n')
        self.html(ending.encode('utf8'))
        self.report_event('finish', event)

    def _summary(self):
        return dict(logging_id=self.directory.name,connection_id=self.connection_id,started_at=self.started_at,
                    stopped_at=getattr(self,'stopped_at',now()),calls=self.calls,completed=self.completed,
                    screenshot_errors=self.screenshot_errors,reason=self.reason,reports=list(self.reports),
                    report_errors=[dict(format=r.get('format'),error=str(r.get('error',''))[:2048],
                                        **({'code':r['code']} if 'code' in r else {})) for r in self.report_errors[:10]],
                    complete=(self.reason not in ('log_limit_exceeded','log_write_failed') and self.calls==self.completed
                              and not self.provenance_invalid and not self._pytest_steps))

    def _complete(self):
        with self._stop_lock:
            if self.completion.is_set():return
            self.final_summary=self._summary()
            self.store.complete(self)
            if self.provenance and self.completed_identity is None:
                self.artifact_error=dict(code='journal_manifest_unavailable',
                                         error='The journal completion manifest could not be confirmed.')
            if self.registry is not None:
                try:
                    if self.pdf_report and 'report.pdf' in self.files:
                        row=self.files['report.pdf']
                        self.pdf_artifact_id=self.registry.register_file(self.directory/'report.pdf',
                            _files.regular(self.directory/'report.pdf'),row['sha256'],self.connection_id)
                except (OSError,RuntimeError,ValueError) as exc:
                    self.artifact_error=dict(code=getattr(exc,'code','artifact_unavailable'),error='Report download registration failed.')
                self.registry.finish_journal(self)
            self.store.finished_journal(self)
            self.completion.set()
            self._hashes.clear()

    def pdf_failed(self,code,message,*,wait_completion=True):
        self.pdf_cancelled.set()
        # Terminal report status is independent of the potentially busy
        # disk Store. A deadline must not wait for another journal's lock.
        with self._pdf_state_lock:
            if self.completion.is_set() or self.pdf_status=='ready':return
            first=self.pdf_status!='error'
            self.pdf_status='error'
            if first:self.report_errors.append(dict(format='pdf',code=code,error=message))
        if wait_completion:
            self._complete()
        elif self._stop_lock.acquire(blocking=False):
            try:
                if self.store.lock.acquire(blocking=False):
                    try:self._complete()
                    finally:self.store.lock.release()
            finally:self._stop_lock.release()

    def stop(self, reason='stopped', *, wait_pdf=True):
        if self.sealed.is_set():
            # The renderer may hold the finalization lock. A repeated stop
            # joins the same bounded receipt, not that worker's disk lock.
            if wait_pdf and self.pdf_status=='finalizing':
                import _pdf_report
                _pdf_report.wait(self)
            return self.status()
        with self._stop_lock:
            if not self.stopped:
                self.stopped=True
                if self.active:
                    for _ in self._pytest_steps:
                        self.html('<p class="notice">Этап не завершён.</p></div></details></section>\n'.encode('utf-8'))
                    self.store.append(self,'events.jsonl',encode(dict(event='stop',time=now(),reason=reason)))
                self.report_event('stop',reason)
                self.active=False
                self.reason=self.reason or reason
                self.stopped_at=now()
                self.final_summary=self._summary()
                if self.pdf_status is not None:
                    self.pdf_status='finalizing'
                    try:
                        import _pdf_report
                        _pdf_report.enqueue(self)
                    except Exception:
                        self.pdf_failed('pdf_resource_limit','The PDF report could not be scheduled.')
                else:self._complete()
                self.sealed.set()
        if wait_pdf and self.pdf_status=='finalizing':
            import _pdf_report
            _pdf_report.wait(self)
        return self.status()


def valid_member(name):
    if name in ('session.json','events.jsonl','report.html','report.pdf'):return True
    return isinstance(name, str) and bool(re.fullmatch(
        r'screenshots/(?:[0-9]+|failure-(?:setup|call|teardown))\.png|allure-results/[A-Za-z0-9-]+\.(?:json|png)', name))


def tracked_manifest(directory, marker_name='completed'):
    """Validate a durable completion manifest for retention, not for HTTP discovery."""
    try:
        marker=directory/marker_name
        if marker.stat().st_size>64*1024*1024 or _files.reparse(marker.lstat()):return None
        value=json.loads(marker.read_text('utf8'))
        if value.get('format')!='testpilot-retention-1' or value.get('logging_id')!=directory.name or not value.get('valid'):
            return None
        entries=value.get('files')
        if not isinstance(entries,dict) or 'session.json' not in entries or any(not valid_member(n) for n in entries):return None
        for name,row in entries.items():
            if not isinstance(row,dict) or not isinstance(row.get('info'),list) or len(row['info'])!=5 or not isinstance(row.get('sha256'),str):return None
        return entries
    except (OSError,ValueError,TypeError,AttributeError):return None


class Store:
    def __init__(self, root=None, max_bytes=None, screenshots=None, default_mode=None,
                 reports=None, allure_factory=None, allure_directory=None, collect_results=False,
                 pytest_user=None, pytest_steps=None):
        self.root = Path(root or os.environ.get('TC1C_LOG_DIR', 'logs')).expanduser().resolve()
        try:
            self.max_bytes = max_bytes if max_bytes is not None else int(os.environ.get('TC1C_LOG_MAX_MB', '1024')) * 1024 * 1024
        except ValueError:
            raise ValueError('TC1C_LOG_MAX_MB must be a positive integer') from None
        if not isinstance(self.max_bytes, int) or isinstance(self.max_bytes, bool) or self.max_bytes <= 0:
            raise ValueError('TC1C_LOG_MAX_MB must be a positive integer')
        self.screenshots = enabled('TC1C_LOG_SCREENSHOTS') if screenshots is None else screenshots
        self.default_mode = default_mode
        self.reports = _log_reports.formats(os.environ.get('TC1C_LOG_REPORTS', 'html') if reports is None else reports)
        self.allure_factory = allure_factory or _log_reports.SessionAllure
        self.allure_directory = allure_directory
        self.pytest_user = pytest_user
        self.pytest_steps = pytest_steps
        self.pytest_journals = []
        if default_mode is not None and default_mode not in MODES:
            raise ValueError('default_mode must be off, actions or all')
        self.lock = threading.RLock()
        self.active = set()
        self.total = None
        self.pins = {}
        self.pin_lock=threading.Lock()
        self.reserved = {}
        self.collect_results=collect_results
        self.pdf_results={}
        self.journal_errors=[]
        self.pdf_pending=set()
        self.pdf_lock=threading.Lock()

    def owned(self,*,deadline=None):
        """Only exact, marked directories; never follow links during retention."""
        if not self.root.exists():
            return []
        found = []
        for directory in self.root.glob('session-*'):
            _files.check_deadline(deadline)
            tracked=False
            if directory.is_symlink() or not directory.is_dir() or (hasattr(directory, 'is_junction') and directory.is_junction()):
                continue
            try:
                if directory.resolve().parent != self.root.resolve():
                    continue
                marker = directory / 'session.json'
                try:
                    if _files.reparse(marker.lstat()) or marker.stat().st_size>1024*1024:
                        raise ValueError('invalid journal marker')
                    metadata=json.loads(marker.read_text('utf-8'))
                    if metadata.get('format') != 'testpilot-call-log-1':
                        raise ValueError('unrecognized journal marker')
                except (OSError,ValueError,AttributeError):
                    # A damaged marker must not turn an existing owned-looking
                    # journal into invisible free space. Never delete it.
                    if not re.fullmatch(r'session-[0-9]{8}T[0-9]{6}-[0-9a-f]{12}',directory.name):
                        continue
                    metadata=None
                completed=directory/'completed'
                # Only a genuine historical empty marker may use legacy
                # retention. Removing the flag from session.json must not
                # turn a current tracked manifest into an unrestricted tree.
                try:
                    cm=completed.lstat()
                    manifest_marker=_files.reparse(cm) or cm.st_size!=0
                except FileNotFoundError:
                    manifest_marker=False
                retired=directory/'retiring'
                retirement=retired.exists() or retired.is_symlink()
                tracked=retirement or metadata is None or metadata.get('retention_manifest')==1 or manifest_marker
                paths = list(directory.iterdir())
                folders = [directory / name for name in ('screenshots', 'allure-results')]
                for folder in folders:
                    if folder.is_dir() and not folder.is_symlink() and not (hasattr(folder, 'is_junction') and folder.is_junction()):
                        paths.extend(folder.iterdir())
                unsafe=any(p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction()) for p in paths)
                unexpected=any(p.is_dir() and p not in folders for p in paths)
                if (unsafe or unexpected) and not tracked:continue
                size=sum(p.lstat().st_size for p in paths if stat.S_ISREG(p.lstat().st_mode) and not _files.reparse(p.lstat()))
                if tracked:
                    manifest=tracked_manifest(directory,'retiring' if retirement else 'completed')
                    actual={p.relative_to(directory).as_posix() for p in paths if p.is_file() and not p.is_symlink()}
                    if retirement and manifest is not None:
                        allowed=set(manifest)|{'retiring'}
                        if 'completed' in actual and _files.identity(_files.regular(completed))==_files.identity(_files.regular(retired)):
                            allowed.add('completed')
                        confirmed='retiring' in actual and actual<=allowed
                    else:
                        confirmed=metadata is not None and manifest is not None and actual==set(manifest)|{'completed'}
                    if unsafe or unexpected or not confirmed:
                        # A malformed/new tracked directory is not free space or
                        # a deletion candidate. Unknown nested content is conservative.
                        found.append((directory,max(size,self.max_bytes) if unsafe or unexpected else size,None));continue
                found.append((directory,size,paths))
            except (OSError, ValueError):
                if tracked:
                    found.append((directory,self.max_bytes,None))
                continue
        return sorted(found, key=lambda row: row[0].name)

    def room(self, count, *, deadline=None):
        _files.check_deadline(deadline)
        if count > self.max_bytes:
            return False
        if self.total is None:
            self.total = sum(size for _, size, _ in self.owned(deadline=deadline))
        reserved=sum(self.reserved.values())
        if self.total + reserved + count <= self.max_bytes:
            return True
        for directory, size, paths in self.owned(deadline=deadline):
            _files.check_deadline(deadline)
            with self.pin_lock:pinned=bool(self.pins.get(directory))
            if paths is None or directory in self.active or pinned:
                continue
            retiring=(directory/'retiring').is_file()
            marker=directory/('retiring' if retiring else 'completed')
            if not marker.is_file():continue
            try:
                metadata=json.loads((directory/'session.json').read_text('utf8'))
            except (OSError,ValueError):
                if not retiring:continue
                metadata={}
            try:
                marker_info=_files.regular(marker)
            except (OSError,RuntimeError):continue
            if retiring or metadata.get('retention_manifest')==1 or marker_info.st_size!=0:
                manifest=tracked_manifest(directory,marker.name)
                if manifest is None:continue
                try:
                    marker_info,marker_digest=_files.file_info(marker,deadline=deadline)
                    original_identity=_files.identity(marker_info)
                    remaining={name:row for name,row in manifest.items() if (directory/name).exists() or not retiring}
                    for name,row in remaining.items():
                        info,digest=_files.file_info(directory/name,deadline=deadline)
                        if list(_files.stamp(info))!=row['info'] or digest!=row['sha256']:raise ValueError('changed')
                    actual={p.relative_to(directory).as_posix() for p in directory.iterdir() if p.is_file()}
                    for folder in ('screenshots','allure-results'):
                        if (directory/folder).is_dir():actual.update(p.relative_to(directory).as_posix() for p in (directory/folder).iterdir() if p.is_file())
                    expected=set(remaining)|{marker.name}
                    if retiring and 'completed' in actual and _files.identity(_files.regular(directory/'completed'))==_files.identity(marker_info):
                        expected.add('completed')
                    if actual!=expected or _files.stamp(_files.regular(marker))!=_files.stamp(marker_info):continue
                    if not retiring:
                        destination=directory/'retiring'
                        with _files.DirectoryLease(_files.Destination(self.root,destination),create=False) as lease:
                            lease.check()
                            if _files.stamp(_files.regular(marker))!=_files.stamp(marker_info):continue
                            _files.check_deadline(deadline)
                            if os.name=='nt':os.rename(marker,destination)
                            else:
                                os.link(marker,destination.name,dst_dir_fd=lease.handles[-1],follow_symlinks=False)
                        marker=destination
                    if (directory/'completed').exists():
                        old=directory/'completed';old_info=_files.regular(old)
                        if _files.identity(old_info)!=_files.identity(marker_info) or not _files.remove_confirmed(self.root,old,_files.stamp(old_info)):
                            continue
                    marker_info,digest=_files.file_info(marker,deadline=deadline)
                    if _files.identity(marker_info)!=original_identity or digest!=marker_digest:continue
                except (OSError,RuntimeError,ValueError):continue
                removed=True
                # Keep the retirement marker until every remaining confirmed
                # member is removed. A later Store can resume after sharing
                # violations/deadlines without adopting foreign files.
                members=sorted(remaining.items(),key=lambda item:item[0]=='session.json')
                for name,row in [*members,(marker.name,dict(info=_files.stamp(marker_info)))]:
                    _files.check_deadline(deadline)
                    if not _files.remove_confirmed(self.root,directory/name,row['info']):
                        removed=False
                        break
                if not removed:
                    self.total=sum(n for _,n,_ in self.owned(deadline=deadline))
                    continue
                for name in ('screenshots','allure-results'):
                    try:(directory/name).rmdir()
                    except (FileNotFoundError,OSError):pass
                try:directory.rmdir()
                except OSError:pass
                self.total=sum(n for _,n,_ in self.owned(deadline=deadline))
                if self.total+reserved+count<=self.max_bytes:return True
                continue
            # All targets above were checked to stay below this exact journal directory.
            for path in paths:
                if path.is_file():
                    path.unlink()
            for name in ('screenshots', 'allure-results'):
                folder = directory / name
                if folder.exists():
                    folder.rmdir()
            directory.rmdir()
            self.total -= size
            if self.total + reserved + count <= self.max_bytes:
                return True
        return False

    def append(self, journal, filename, data, *, exclusive=False):
        with self.lock:
            before=None
            opened=None
            try:
                if not journal.active:
                    return False
                extra=512+len(filename.encode('utf8')) if journal.provenance and filename not in journal.files else 0
                if not self.room(len(data)+extra):
                    journal.pause('log_limit_exceeded')
                    return False
                path = journal.directory / filename
                if journal.provenance or exclusive:
                    if not valid_member(filename):raise OSError('Unrecognized journal member')
                    before=journal.files.get(filename)
                    if exclusive and before is not None:
                        return False
                    if before is not None and list(_files.stamp(_files.regular(path)))!=before['info']:
                        raise OSError('Journal member changed')
                    with _files.DirectoryLease(_files.Destination(self.root,path),create=False) as lease:
                        if journal.provenance:
                            for folder,ident in lease.ancestors:
                                saved=journal.folder_identities.setdefault(folder,ident)
                                if saved!=ident:raise OSError('Journal directory changed')
                        with lease.append_stream(before['info'] if before is not None else None) as stream:
                            if extra:
                                self.reserved[journal.directory]=self.reserved.get(journal.directory,0)+extra
                            opened=_files.identity(os.fstat(stream.fileno()))
                            if stream.write(data)!=len(data):raise OSError('Incomplete journal write')
                            stream.flush()
                        lease.check()
                        # Win32 publishes its last-write time when the final
                        # writer closes; the receipt describes that file.
                        info=_files.regular(path)
                    if _files.identity(info)!=opened or info.st_size!=(before['info'][2] if before else 0)+len(data):
                        raise OSError('Journal member changed')
                    if journal.provenance:
                        h=journal._hashes.setdefault(filename,hashlib.sha256());h.update(data)
                        journal.files[filename]=dict(info=list(_files.stamp(info)),sha256=h.hexdigest())
                else:
                    with path.open('ab') as stream:
                        stream.write(data)
                        stream.flush()
                journal.bytes += len(data)
                self.total += len(data)
                return True
            except Exception as exc:
                # Disk errors must never replace the tool's real outcome.
                self.total = None
                if exclusive and opened is None and isinstance(exc, FileExistsError):
                    return False
                if journal.provenance:
                    # On a short write, retain only a demonstrably unchanged
                    # prefix and bytes from this particular attempted append.
                    confirmed=False
                    if opened is not None:
                        try:
                            confirmed=self._confirm_partial(journal,filename,before,opened,data)
                        except (OSError,RuntimeError,ValueError):
                            pass
                    if not confirmed:journal.provenance_invalid=True
                journal.pause('log_write_failed')
                return False

    def _confirm_partial(self,journal,filename,before,opened,data):
        path=journal.directory/filename
        info=_files.regular(path)
        if _files.identity(info)!=opened:return
        prefix=before['info'][2] if before is not None else 0
        if info.st_size<prefix or info.st_size>prefix+len(data):return
        h=hashlib.sha256()
        with _files.verified_open(path,_files.stamp(info)) as stream:
            remaining=prefix
            while remaining:
                block=stream.read(min(remaining,_files.CHUNK))
                if not block:return
                h.update(block);remaining-=len(block)
            if before is not None and h.hexdigest()!=before['sha256']:return
            tail=stream.read(len(data)+1)
            if not data.startswith(tail):return
            h.update(tail)
        journal.files[filename]=dict(info=list(_files.stamp(info)),sha256=h.hexdigest())
        journal._hashes[filename]=h
        journal.bytes+=len(tail)
        return True

    def start(self, connection_id, mode=None, reports=None):
        try:
            reports = self.reports if reports is None else _log_reports.formats(reports)
        except ValueError as exc:
            return dict(ok=False, code='invalid_logging_reports', error=str(exc))
        mode = mode or self.default_mode or ('actions' if self.screenshots else 'off')
        if mode not in MODES:
            return {'ok': False, 'code': 'invalid_logging_mode', 'error': 'screenshot_mode must be off, actions or all.'}
        if mode != 'off' and not self.screenshots:
            return {'ok': False, 'code': 'log_screenshots_disabled', 'error': 'Screenshot logging is disabled on this server; use screenshot_mode="off".'}
        with self.lock:
            directory = self.root / ('session-' + datetime.now().astimezone().strftime('%Y%m%dT%H%M%S') + '-' + uuid.uuid4().hex[:12])
            journal = Journal(self, directory, connection_id, mode, reports)
            if 'pdf' in reports:
                import _pdf_report
                error=_pdf_report.preflight()
                if error is not None:return error
            try:
                self.root.mkdir(parents=True, exist_ok=True)
                if journal.provenance:
                    # Account for foreign additions and previously sealed
                    # tracked sessions at a new journal boundary.
                    self.total=None
                initial = [('session.json', encode(dict(format='testpilot-call-log-1', connection_id=connection_id,
                                                       started_at=journal.started_at, reports=reports,
                                                       **({'retention_manifest':1} if journal.provenance else {})))),
                           ('events.jsonl', encode(dict(event='session_start', time=now(), connection_id=connection_id,
                                                       screenshot_mode=mode, reports=reports)))]
                if 'html' in reports:
                    initial.append(('report.html', _HTML.encode('utf-8')))
                reserve=32768 if journal.provenance else 0
                if not self.room(sum(len(data)+ (512+len(name.encode('utf8')) if journal.provenance else 0) for name,data in initial)+reserve):
                    return {'ok': False, 'code': 'log_limit_exceeded', 'error': 'No room for a new call journal.'}
                directory.mkdir(mode=0o700 if os.name != 'nt' else 0o777)
                (directory / 'screenshots').mkdir()
                if journal.provenance:
                    for folder in (self.root,directory,directory/'screenshots'):
                        journal.folder_identities[folder]=_files.identity(folder.lstat())
                self.active.add(directory)
                if reserve:self.reserved[directory]=reserve
                for filename, data in initial:
                    if not self.append(journal, filename, data):
                        self.complete(journal)
                        return {'ok': False, 'code': journal.reason, 'error': 'Could not start call logging.'}
                if 'allure' in reports:
                    try:
                        journal.sink = self.allure_factory(journal)
                    except Exception as exc:
                        journal.report_errors.append(dict(format='allure', error=str(exc)))
                if journal.registry is not None:
                    try:journal.registry.register_journal(journal)
                    except RuntimeError as exc:journal.artifact_error=dict(code=getattr(exc,'code','artifact_unavailable'),error='Journal download registration failed.')
                journal.project_steps()
                if self.pytest_steps is not None:
                    receipt = dict(logging_id=directory.name, events=f'{directory.name}/events.jsonl')
                    if 'html' in reports:
                        receipt['html_report'] = f'{directory.name}/report.html'
                    self.pytest_journals.append(receipt)
                return journal
            except Exception:
                self.active.discard(directory)
                self.reserved.pop(directory,None)
                return {'ok': False, 'code': 'log_write_failed', 'error': 'Could not create the call journal in TC1C_LOG_DIR.'}

    def complete(self, journal):
        with self.lock:
            try:
                marker=journal.directory/'completed'
                if journal.provenance:
                    data=encode(dict(format='testpilot-retention-1',logging_id=journal.directory.name,
                                     valid=not journal.provenance_invalid,summary=journal.final_summary or journal._summary(),files=journal.files))
                    allocated=self.reserved.get(journal.directory,0)
                    if len(data)>allocated and not self.room(len(data)-allocated):raise OSError('Journal manifest quota')
                    with _files.DirectoryLease(_files.Destination(self.root,marker),create=False) as lease:
                        if any(journal.folder_identities.get(folder,ident)!=ident for folder,ident in lease.ancestors):
                            raise OSError('Journal directory changed')
                        info=lease.publish(data)
                    journal.completed_identity=_files.stamp(info)
                    journal.completed_digest=hashlib.sha256(data).hexdigest()
                    journal.bytes+=len(data)
                    if self.total is not None:self.total+=len(data)
                else:marker.touch()
            except (OSError,RuntimeError,ValueError):
                if journal.provenance:self.total=None
            self.reserved.pop(journal.directory,None)
            self.active.discard(journal.directory)

    @contextmanager
    def pin(self,directory,deadline=None):
        acquired=self.lock.acquire() if deadline is None else self.lock.acquire(timeout=max(0.,deadline-time.monotonic()))
        if not acquired:
            _files.fail('artifact_timeout','The journal could not be pinned before the deadline.')
        try:
            _files.check_deadline(deadline)
            if directory in self.active or not (directory/'completed').is_file():
                _files.fail('artifact_unavailable','The completed journal is no longer available.')
            with self.pin_lock:
                self.pins[directory]=self.pins.get(directory,0)+1
        finally:self.lock.release()
        try:yield
        finally:
            with self.pin_lock:
                count=self.pins[directory]-1
                if count:self.pins[directory]=count
                else:self.pins.pop(directory,None)

    def publish_pdf(self,journal,path,*,deadline=None):
        from _export_files import verify_format
        before=_files.regular(path)
        if verify_format(path,'pdf',deadline).get('format_verified') is not True:
            _files.fail('pdf_render_failed','The rendered PDF file could not be verified.')
        info,digest=_files.file_info(path,deadline=deadline)
        if _files.stamp(before)!=_files.stamp(info):return False
        remaining=None if deadline is None else max(0.,deadline-time.monotonic())
        acquired=self.lock.acquire() if remaining is None else self.lock.acquire(timeout=remaining)
        if not acquired:
            return False
        try:
            extra=512+len('report.pdf')
            if journal.pdf_cancelled.is_set() or journal.completion.is_set():return False
            if not self.room(info.st_size+extra,deadline=deadline):return False
            target=journal.directory/'report.pdf'
            if target.exists():return False
            self.reserved[journal.directory]=self.reserved.get(journal.directory,0)+extra
            _files.check_deadline(deadline)
            if journal.pdf_cancelled.is_set() or journal.completion.is_set():return False
            with _files.DirectoryLease(_files.Destination(self.root,target),create=False) as lease:
                if any(journal.folder_identities.get(folder,ident)!=ident for folder,ident in lease.ancestors):
                    return False
                _files.check_deadline(deadline)
                if journal.pdf_cancelled.is_set():return False
                if os.name=='nt':os.rename(path,target)
                else:
                    os.link(path,target.name,dst_dir_fd=lease.handles[-1],follow_symlinks=False)
                    path.unlink()
                lease.check()
                actual=_files.regular(target)
                if _files.identity(actual)!=_files.identity(info) or actual.st_size!=info.st_size:
                    _files.fail('artifact_changed','The PDF changed before publication.')
            journal.files['report.pdf']=dict(info=list(_files.stamp(actual)),sha256=digest)
            self.total+=info.st_size;journal.bytes+=info.st_size
            journal.pdf_report=str(target)
            return True
        finally:self.lock.release()

    def finished_journal(self,journal):
        with self.pdf_lock:
            self.pdf_pending.discard(journal)
            if not self.collect_results:
                return
            if journal.pdf_status is not None:
                result=journal.status()
                result.pop('finalization_pending',None)
                self.pdf_results[journal.directory.name]=result
            else:
                self.journal_errors.extend(dict(error, logging_id=journal.directory.name) for error in journal.report_errors)

    def track_pdf(self,journal):
        with self.pdf_lock:
            self.pdf_pending.add(journal)

    def retract_pdf(self,journal):
        """Never turn a cancelled finalization into a late successful report."""
        with self.lock:
            row=journal.files.pop('report.pdf',None)
            if row is not None:
                if _files.remove_confirmed(self.root,journal.directory/'report.pdf',row['info']):
                    size=row['info'][2]
                    journal.bytes-=size
                    if self.total is not None:self.total-=size
                else:
                    journal.provenance_invalid=True
                    self.total=None
            journal.pdf_report=None

    def wait_pdfs(self):
        import _pdf_report
        with self.pdf_lock:pending=list(self.pdf_pending)
        for journal in pending:
            _pdf_report.wait(journal)
            if self.collect_results:
                with self.pdf_lock:
                    # A terminal renderer error belongs to the test even
                    # while the completion marker is waiting for Store.lock.
                    if journal in self.pdf_pending:
                        self.pdf_results[journal.directory.name]=journal.status()

    def pdf_result_snapshot(self):
        with self.pdf_lock:
            return list(self.pdf_results.values())

    def report_error_snapshot(self):
        with self.pdf_lock:
            return list(self.journal_errors)
