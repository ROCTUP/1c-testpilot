"""Bounded, optional PDF finalization of the existing call journal.

No native-client commands are issued here. The child receives only a sealed
manifest and the sanitized events already written by the call logger.
"""
from collections import deque
from importlib import resources, util
import hashlib
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

import _artifacts as files


class ReportError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def font_paths():
    return tuple(resources.files('testpilot_resources').joinpath('fonts', name)
                 for name in ('DejaVuSans.ttf', 'DejaVuSans-Bold.ttf'))


def settings():
    try:
        timeout=float(os.environ.get('TC1C_PDF_TIMEOUT','120'))
    except ValueError:
        raise ValueError('TC1C_PDF_TIMEOUT must be a finite positive number.') from None
    if not math.isfinite(timeout) or timeout<=0:
        raise ValueError('TC1C_PDF_TIMEOUT must be a finite positive number.')
    return (timeout,
            files.positive_setting('TC1C_PDF_MEMORY_MB', 512) * 1024 * 1024,
            files.positive_setting('TC1C_CONNECTION_LIMIT', 16))


def preflight():
    try:
        settings()
        if util.find_spec('reportlab') is None or not all(p.is_file() for p in font_paths()):
            return dict(ok=False, code='report_dependency_missing',
                        error='PDF reports require 1c-testpilot[pdf] and the bundled DejaVu fonts.')
        if os.name != 'nt' and not sys.platform.startswith(('linux', 'darwin')):
            return dict(ok=False, code='pdf_platform_unsupported',
                        error='A bounded PDF renderer is unavailable on this platform.')
    except (ValueError, ImportError, OSError) as exc:
        return dict(ok=False, code='invalid_pdf_settings', error=str(exc))
    return None


_lock = threading.Lock()
_jobs = deque()
_running = False
_outstanding = set()
_wake = threading.Condition(_lock)
_expiry = {}


def enqueue(journal):
    global _running
    seconds, memory, limit = settings()
    journal.pdf_deadline = time.monotonic() + seconds
    with _wake:
        if len(_outstanding) >= limit+1:
            raise ReportError('pdf_resource_limit', 'The PDF report queue is full.')
        journal.store.track_pdf(journal)
        _jobs.append((journal, memory))
        _outstanding.add(journal)
        timer=threading.Timer(seconds,_expire_queued,args=(journal,))
        timer.daemon=True
        _expiry[journal]=timer
        timer.start()
        if not _running:
            _running = True
            threading.Thread(target=_worker, name='testpilot-pdf', daemon=True).start()
        _wake.notify_all()


def _expire_queued(journal):
    with _lock:
        item=next((job for job in _jobs if job[0] is journal),None)
        if item is None:
            return
        _jobs.remove(item)
        _expiry.pop(journal,None)
    try:
        journal.pdf_failed('pdf_timeout','The PDF report expired in the rendering queue.')
    finally:
        with _lock:_outstanding.discard(journal)


def wait(journal):
    # Absolute deadlines belong to the jobs, not to each new waiter.
    remaining = max(0, (journal.pdf_deadline or time.monotonic()) + 1 - time.monotonic())
    if not journal.completion.wait(remaining):
        journal.pdf_failed('pdf_timeout','The PDF report exceeded its time limit.',wait_completion=False)


def shutdown():
    with _lock:
        pending = tuple(_outstanding)
    for journal in pending:
        wait(journal)


def _worker():
    global _running
    while True:
        with _wake:
            if not _jobs:
                _running = False
                return
            journal, memory = _jobs.popleft()
            timer=_expiry.pop(journal,None)
            if timer is not None:timer.cancel()
        try:
            _render_job(journal, memory)
        except ReportError as exc:
            journal.pdf_failed(exc.code, str(exc))
        except files.ArtifactError as exc:
            journal.pdf_failed('pdf_timeout' if exc.code=='artifact_timeout' else 'pdf_render_failed',
                               str(exc))
        except Exception:
            journal.pdf_failed('pdf_render_failed', 'The PDF report could not be generated.')
        finally:
            if not journal.completion.is_set() and journal.pdf_status=='error':
                journal._complete()
            with _lock:
                _outstanding.discard(journal)


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ReportError('pdf_timeout', 'The PDF report exceeded its time limit.')
    return remaining


def _windows_limit(proc, memory):
    import win32api
    import win32con
    import win32job
    job = win32job.CreateJobObject(None, '')
    try:
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        info['BasicLimitInformation']['LimitFlags'] |= (
            win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY | win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        info['ProcessMemoryLimit'] = memory
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        process=win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE,
                                     False, proc.pid)
        try:
            win32job.AssignProcessToJobObject(job, process)
        finally:
            process.Close()
        return job
    except BaseException:
        job.Close()
        raise


def _render_job(journal, memory):
    deadline = journal.pdf_deadline
    _remaining(deadline)
    if 'events.jsonl' not in journal.files:
        raise ReportError('pdf_journal_unavailable', 'No confirmed journal events are available.')
    # Do not publish a report with an unconfirmed event stream. A confirmed
    # partial final write is tracked separately by Store.append.
    parent = journal.store.root.resolve() / '.pdf-scratch'
    parent.mkdir(exist_ok=True)
    if parent.resolve() != parent or files.reparse(parent.lstat()):
        raise ReportError('pdf_storage_unavailable', 'The private PDF scratch directory is unavailable.')
    import psutil
    _clean_scratch(parent,deadline)
    with tempfile.TemporaryDirectory(prefix='render-', dir=parent) as scratch:
        (Path(scratch)/'owner.json').write_text(json.dumps(dict(kind='testpilot-pdf-1',pid=os.getpid(),
                     created=psutil.Process().create_time())),encoding='utf8')
        output = Path(scratch) / 'report.part'
        spec = dict(directory=str(journal.directory.resolve()), output=str(output),
                    files=journal.files, summary=journal.final_summary,
                    memory=memory, max_bytes=journal.store.max_bytes,deadline=deadline)
        env = dict(os.environ)
        # Preserve callers' explicit Python import paths, e.g. a venv or an
        # editable installation. The module path is not taken from log data.
        env['PYTHONPATH'] = os.pathsep.join(str(p) for p in sys.path if p)
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        proc = subprocess.Popen([sys.executable, '-m', '_pdf_report', '--render'],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, env=env, creationflags=flags)
        job = None
        try:
            if os.name == 'nt':
                try:
                    job = _windows_limit(proc, memory)
                except Exception as exc:
                    raise ReportError('pdf_resource_limit', 'Could not establish the PDF memory limit.') from exc
            process=psutil.Process(proc.pid)
            payload=json.dumps(spec, ensure_ascii=False).encode('utf8')
            while True:
                try:
                    proc.communicate(payload,timeout=min(.25,_remaining(deadline)))
                    break
                except subprocess.TimeoutExpired:
                    payload=None  # communicate continues the original exchange.
                    try:
                        if process.memory_info().rss>memory:
                            raise ReportError('pdf_resource_limit','The PDF renderer exceeded its memory limit.')
                    except psutil.NoSuchProcess:
                        pass
                    if output.exists() and output.stat().st_size>spec['max_bytes']:
                        raise ReportError('pdf_resource_limit','The PDF renderer exceeded its file-size limit.')
            if os.name!='nt':
                import signal
                if proc.returncode==-signal.SIGALRM:
                    raise ReportError('pdf_timeout','The PDF renderer exceeded its time limit.')
            if proc.returncode == 3 or proc.returncode < 0 or proc.returncode >= 0x80000000:
                raise ReportError('pdf_resource_limit', 'The PDF renderer exceeded its memory or file-size limit.')
            if proc.returncode == 4:
                raise ReportError('pdf_journal_unavailable', 'The recorded events changed or could not be verified.')
            if proc.returncode or not output.is_file():
                raise ReportError('pdf_render_failed', 'The PDF renderer did not produce a report.')
            _remaining(deadline)
            with journal._stop_lock:
                if journal.completion.is_set():return
                if journal.pdf_cancelled.is_set():
                    raise ReportError('pdf_timeout','The PDF report was cancelled.')
                if not journal.store.publish_pdf(journal, output, deadline=deadline):
                    _remaining(deadline)
                    raise ReportError('pdf_log_limit_exceeded', 'The finished PDF does not fit within the journal quota.')
                with journal._pdf_state_lock:
                    cancelled=journal.pdf_cancelled.is_set()
                    if not cancelled:journal.pdf_status='ready'
                if cancelled:
                    journal.store.retract_pdf(journal)
                    raise ReportError('pdf_timeout','The PDF report was cancelled before confirmation.')
                journal._complete()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
            if job is not None:
                job.Close()


def _clean_scratch(parent,deadline):
    """Reclaim only flat scratch directories from a verified, dead renderer owner."""
    import psutil
    for directory in parent.glob('render-*'):
        _remaining(deadline)
        try:
            if files.reparse(directory.lstat()) or not directory.is_dir() or directory.resolve().parent!=parent:
                continue
            marker=directory/'owner.json'
            if files.reparse(marker.lstat()) or marker.stat().st_size>4096:
                continue
            owner=json.loads(marker.read_text('utf8'))
            if owner.get('kind')!='testpilot-pdf-1':
                continue
            try:
                process=psutil.Process(owner['pid'])
                if process.is_running() and process.create_time()==owner['created']:
                    continue
            except psutil.NoSuchProcess:
                pass
            paths=list(directory.iterdir())
            if any(p.name not in ('owner.json','report.part') or files.reparse(p.lstat()) or not p.is_file() for p in paths):
                continue
            for p in paths:
                if p!=marker:p.unlink()
            if list(directory.iterdir())==[marker]:
                marker.unlink()
                directory.rmdir()
        except (OSError,ValueError,KeyError,TypeError,psutil.Error):
            continue


class BoundedOutput:
    def __init__(self, stream, limit):
        self.stream, self.limit, self.size = stream, limit, 0

    def write(self, data):
        if self.size + len(data) > self.limit:
            raise MemoryError('PDF output exceeds its limit')
        count = self.stream.write(data)
        if count!=len(data):
            raise OSError('Incomplete PDF write')
        self.size += count
        return count


def _verified_stream(directory, manifest, name):
    row = manifest.get(name)
    if row is None:
        raise files.ArtifactError('artifact_unavailable', 'Journal member is unavailable.')
    return files.verified_open(directory / name, row['info'])


def _index(stream, expected, line_limit):
    """Keep positions, relationships and counts, not the full parsed results."""
    from _log_reports import identity as event_id, status
    digest = hashlib.sha256()
    nodes = {}
    order = []
    shots = {}
    partial = False
    while True:
        offset = stream.tell()
        line = stream.readline(line_limit + 1)
        if not line:
            break
        if len(line) > line_limit:
            raise MemoryError('Journal event exceeds the PDF event limit')
        digest.update(line)
        if not line.endswith(b'\n'):
            partial = True
            break
        event = json.loads(line)
        kind = event.get('event')
        if kind in ('start', 'wait_start', 'pytest_step_start', 'pytest_failure'):
            identity = event_id(event)
            parent = (event.get('wait_id') if kind == 'start' else None) or event.get('parent_call_id') or event.get('parent_step_id')
            if identity in nodes:
                raise ValueError('Duplicate journal event')
            node = nodes[identity] = dict(start=offset, parent=parent, finish=None, state='interrupted', kind=kind)
            order.append(identity)
            if kind == 'pytest_failure':
                node.update(finish=offset, state=status(event))
                if event.get('screenshot'):
                    shots[identity] = offset
        elif kind in ('finish', 'wait_finish', 'pytest_step_finish'):
            identity = event_id(event)
            if identity not in nodes:
                nodes[identity] = dict(start=None, parent=None, finish=None, state='interrupted', kind=kind)
                order.append(identity)
                partial = True
            nodes[identity].update(finish=offset, state=status(event))
        elif kind == 'screenshot':
            shots[event.get('call_id')] = offset
    if digest.hexdigest() != expected:
        raise files.ArtifactError('artifact_changed', 'The recorded journal changed.')
    return nodes, order, shots, partial


def _render(spec):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Image
    from xml.sax.saxutils import escape
    from PIL import Image as PIL
    import _log_reports as reports

    directory = Path(spec['directory'])
    manifest = spec['files']
    summary = spec['summary']
    for name, path in zip(('TestpilotSans', 'TestpilotSansBold'), font_paths()):
        with resources.as_file(path) as font:
            pdfmetrics.registerFont(TTFont(name, str(font)))
    normal = ParagraphStyle('Main', fontName='TestpilotSans', fontSize=9, leading=13,
                            splitLongWords=1, spaceAfter=3)
    heading = ParagraphStyle('Heading', parent=normal, fontName='TestpilotSansBold',
                             fontSize=11, leading=15, spaceBefore=6, keepWithNext=True)
    error = ParagraphStyle('Error', parent=normal, textColor=colors.HexColor('#992929'))
    caption = ParagraphStyle('Caption', parent=normal, textColor=colors.HexColor('#46546A'), fontSize=8)
    flow = []

    def para(value, style=normal, depth=0):
        # Escape all user-controlled strings. No markup, links or file names
        # from the journal are interpreted by ReportLab's paragraph parser.
        text = escape(str(value)).replace('\n', '<br/>')
        if depth:
            style = ParagraphStyle('Nested', parent=style, leftIndent=min(depth, 5) * 12)
        flow.append(Paragraph(text or ' ', style))

    def compact(value, limit=600):
        text = json.dumps(value, ensure_ascii=False)
        return text if len(text) <= limit else text[:limit] + '… [полностью в events.jsonl]'

    with _verified_stream(directory, manifest, 'events.jsonl') as stream:
        nodes, order, shots, partial = _index(stream, manifest['events.jsonl']['sha256'],
                                             min(spec['max_bytes'], spec['memory'] // 8))
        def event_at(offset):
            if offset is None:
                return {}
            stream.seek(offset)
            return json.loads(stream.readline(min(spec['max_bytes'], spec['memory'] // 8) + 1))

        para('Протокол проверки — 1C Testpilot', heading)
        para('Журнал: ' + summary['logging_id'] + '\nПодключение: ' + str(summary['connection_id']))
        from datetime import datetime
        duration=(datetime.fromisoformat(summary['stopped_at'])-datetime.fromisoformat(summary['started_at'])).total_seconds()
        para(f"{summary['started_at']} — {summary['stopped_at']}\nДлительность: {max(0,duration):.2f} с. "
             f"Причина остановки: {summary['reason']}")
        counts = {state: sum(n['state'] == state and not n['kind'].startswith('pytest_') for n in nodes.values())
                  for state in ('failed', 'broken', 'interrupted')}
        para(f"Начато вызовов: {summary['calls']}; завершено: {summary['completed']}; "
             f"ошибок: {counts['failed'] + counts['broken']}; прервано: {counts['interrupted']}. "
             f"Запись: {'полная' if summary['complete'] and not partial and not counts['interrupted'] else 'неполная'}.")
        if partial:
            para('Последняя запись журнала неполна. Показаны подтверждённые события.', error)
        for r in summary.get('report_errors', ()):
            para('Ошибка отчёта: ' + compact(r), error)
        if any(n['kind'].startswith('pytest_') for n in nodes.values()):
            para('Итог фаз pytest доступен в result.json. Полные события сохранены в events.jsonl.', caption)
        else:
            para('Статусы относятся к вызовам клиента, а не к результату теста. '
                 'Полные параметры и результаты сохранены в events.jsonl.', caption)
        children = {}
        for identity in order:
            parent = nodes[identity]['parent']
            children.setdefault(parent if parent in nodes and parent != identity else None, []).append(identity)
        seen = set()
        stack = [(n, 0) for n in reversed(children.get(None, []))]
        # Corrupt cycles cannot cause recursive or repeated rendering.
        stack[:0] = [(n, 0) for n in reversed(order)]
        while stack:
            identity, depth = stack.pop()
            if identity in seen:
                continue
            seen.add(identity)
            node = nodes[identity]
            start, finish = event_at(node['start']), event_at(node['finish'])
            ev = finish or start
            result = ev.get('result')
            kind = node['kind']
            label = reports.title(start or finish) if not kind.startswith('wait_') else 'Ожидание: ' + str(start.get('description', ''))
            prefix = '' if kind.startswith('pytest_') else f'{identity}. '
            para(f"{prefix}{label} — {node['state']} ({finish.get('duration_ms', 0)} мс)",
                 heading, depth)
            para(start.get('time', ev.get('time', '')), caption, depth)
            params = dict(arguments=ev.get('arguments', {}), targets=ev.get('targets', {}))
            if any(params.values()):
                para(compact(params), caption, depth)
            if isinstance(result, dict):
                if result.get('error') is not None:
                    para(str(result['error']), error, depth)
                if result.get('message') is not None:
                    para(str(result['message']), normal, depth)
                scalars = {k: v for k,v in result.items() if k not in ('error', 'message')
                           and isinstance(v, (str, bool, int, float, type(None)))}
                other = {k: len(v) for k,v in result.items() if isinstance(v, (list, dict))}
                if scalars or other:
                    para(compact(dict(scalars, **({'collections': other} if other else {}))), normal, depth)
            elif result is not None:
                para(compact(result), normal, depth)
            if node['state'] == 'interrupted':
                para('Этап не завершён.' if kind.startswith('pytest_step_') else 'Вызов не завершён.', error, depth)
            if identity in shots:
                shot = event_at(shots[identity])
                if kind == 'pytest_failure':
                    phase = shot.get('phase')
                    expected = f'screenshots/failure-{phase}.png' if phase in ('setup', 'call', 'teardown') else None
                    shot = shot.get('screenshot', {})
                else:
                    expected = f'screenshots/{identity:06d}.png' if type(identity) is int else None
                path = shot.get('path')
                if path is not None and path == expected and path in manifest:
                    try:
                        png = io.BytesIO()
                        row = manifest[path]
                        files.copy_verified(directory/path, row['info'], row['sha256'], png.write, lambda: None)
                        png.seek(0)
                        with PIL.open(png) as im:
                            w,h = im.size
                            if im.format != 'PNG' or w*h > 24_000_000:
                                raise ValueError('Invalid screenshot')
                            ratio = min(485/w, 335/h, 1)
                            im.thumbnail((1600, 1200))
                            picture = io.BytesIO()
                            im.convert('RGB').save(picture, format='PNG')
                            picture.seek(0)
                        flow.append(Image(picture, width=w*ratio, height=h*ratio))
                        if shot.get('metadata', {}).get('capture_complete') is False:
                            para('Снимок неполный: некоторые окна отсутствуют.', caption, depth)
                    except (OSError, ValueError, files.ArtifactError):
                        para('Сохранённый снимок недоступен или изменён.', error, depth)
                else:
                    para(shot.get('error') or 'Сохранённый снимок недоступен.', error, depth)
            flow.append(Spacer(1, 3))
            stack.extend((n, depth+1) for n in reversed(children.get(identity, [])))
        with Path(spec['output']).open('xb') as raw:
            doc = SimpleDocTemplate(BoundedOutput(raw, spec['max_bytes']), pagesize=A4,
                                    leftMargin=36, rightMargin=36, topMargin=36, bottomMargin=36)
            def footer(canvas, doc):
                canvas.setFont('TestpilotSans', 8)
                canvas.drawRightString(A4[0]-36, 19, f'Страница {doc.page}')
            doc.build(flow, onFirstPage=footer, onLaterPages=footer)
        # Confirm the exact event data used in both passes.
        stream.seek(0)
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(files.CHUNK), b''):
            digest.update(block)
        if digest.hexdigest() != manifest['events.jsonl']['sha256']:
            raise files.ArtifactError('artifact_changed', 'Journal changed during rendering.')


def _main():
    try:
        # stdin is the gate: on Windows the parent assigns the Job Object before
        # sending the specification; no heavy import precedes the memory limit.
        # The controller always writes UTF-8. Windows GUI/console code pages
        # need not agree with it (in particular paths may contain Cyrillic).
        spec = json.load(sys.stdin.buffer)
        if os.name != 'nt':
            import resource
            import signal
            resource.setrlimit(resource.RLIMIT_AS, (spec['memory'], spec['memory']))
            resource.setrlimit(resource.RLIMIT_FSIZE, (spec['max_bytes'], spec['max_bytes']))
            signal.signal(signal.SIGALRM,signal.SIG_DFL)
            signal.setitimer(signal.ITIMER_REAL,max(.001,spec['deadline']-time.monotonic()))
        _render(spec)
        return 0
    except MemoryError:
        return 3
    except (files.ArtifactError, json.JSONDecodeError):
        return 4
    except Exception:
        return 2


if __name__ == '__main__':
    sys.exit(_main())
