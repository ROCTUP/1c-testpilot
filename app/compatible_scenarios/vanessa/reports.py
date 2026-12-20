"""Publish optional feature reports with the same step statuses as the runner."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile
import uuid
from xml.etree import ElementTree as XML

from ..errors import Failure
from .project import enabled, setting


def _json(value):
    return json.dumps(value, ensure_ascii=False, default=str).encode('utf-8')


def stage_allure_attachment(run, name, raw, text):
    settings = run.program.project.settings
    if len(raw) >= 10_000_000 or not enabled(settings, 'allurecreatereport', 'ДелатьОтчетВФорматеАллюр'):
        return {}
    masked = run.mask(text)
    data = raw if masked == text else masked.encode('utf-8')
    try:
        staged = run.resources.enter_context(tempfile.TemporaryFile())
        staged.write(data)
        staged.seek(0)
    except OSError as exc:
        return {'attachment_error': str(exc)}
    index = len(run.allure_files)
    run.allure_files[index] = (name, staged)
    return {'allure_attachment': index}


def _publish(path, content, *, ownership=None, kind=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.vanessa-', delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(content)
    try:
        # Publish a complete file and avoid clobbering another scenario's report.
        if ownership is None:
            os.link(temporary, path)
        else:
            _replace_publication(path, temporary, ownership, kind)
    except FileExistsError as exc:
        raise Failure('report_exists', 'The Vanessa report path already exists.', path=path) from exc
    finally:
        temporary.unlink(missing_ok=True)
    return str(path)


def _publication_stamp(info):
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size]


def _replace_publication(path, temporary, ownership, kind):
    from _scenario_draft import DraftError, file_lock

    ownership.mkdir(parents=True, exist_ok=True)
    key = sha256(os.path.normcase(str(path)).encode('utf-8')).hexdigest()
    with (ownership / (key + '.json')).open('a+b') as record:
        try:
            file_lock(record, writer=True)
        except DraftError as exc:
            raise Failure('report_in_use', 'Another run is publishing to this path.', path=path) from exc
        record.seek(0)
        raw = record.read(256)
        previous = json.loads(raw) if raw else None
        try:
            current = path.lstat()
        except FileNotFoundError:
            os.link(temporary, path)
        else:
            if previous != dict(kind=kind, stamp=_publication_stamp(current)):
                raise FileExistsError(path)
            os.replace(temporary, path)
        record.seek(0)
        record.truncate()
        record.write(json.dumps(dict(kind=kind, stamp=_publication_stamp(path.lstat()))).encode('ascii'))
        record.flush()
        os.fsync(record.fileno())


def _cucumber(cases):
    grouped = {}
    for case in cases:
        source = case['path']
        feature = grouped.setdefault(source, dict(uri=source, name=Path(source).stem, elements=[]))
        events = []
        for step in case['steps']:
            event = dict(name=step['phrase'], line=step['line'],
                         result=dict(status='failed' if step.get('ok') is False and not step.get('handled') else 'passed',
                                     duration=round(step.get('elapsed', 0) * 1_000_000_000)))
            if event['result']['status'] == 'failed':
                event['result']['error_message'] = step.get('error', '')
            events.append(event)
        if case.get('status') in ('skipped', 'pending'):
            events.append(dict(name='Scenario execution', line=case['scenario_line'],
                               result=dict(status=case['status'])))
        elif not case['ok'] and not any(event['result']['status'] == 'failed' for event in events):
            events.append(dict(name='Scenario execution', line=case['scenario_line'],
                               result=dict(status='failed', error_message=case.get('error', ''))))
        feature['elements'].append(dict(type='scenario', name=case['scenario'], line=case['scenario_line'], steps=events))
    return _json(list(grouped.values()))


def _junit(cases):
    root = XML.Element('testsuite', name='Vanessa', tests=str(len(cases)),
                       failures=str(sum(not case['ok'] for case in cases)),
                       skipped=str(sum(case.get('status') in ('skipped', 'pending') for case in cases)))
    for case in cases:
        test = XML.SubElement(root, 'testcase', name=case['scenario'], classname=Path(case['path']).stem,
                              file=case['path'], line=str(case.get('line', case['scenario_line'])),
                              time=str(case['elapsed']))
        if case.get('status') in ('skipped', 'pending'):
            XML.SubElement(test, 'skipped', message=case['status'])
        elif not case['ok']:
            node = XML.SubElement(test, 'failure', type=case.get('code', 'scenario_failed'))
            node.text = case.get('error', '')
    return XML.tostring(root, encoding='utf-8', xml_declaration=True)


def _allure(case, uid, attachments):
    labels = [{'name': 'framework', 'value': 'Vanessa'}]
    parameters, links = [], []
    for event in case.get('report_metadata', {}).get('allure', ()):
        name, args = event.get('name', ''), event.get('arguments', [])
        if name in ('ЯУстанавливаюНазваниеФичи', 'ЯУстанавливаюНазваниеЭпика', 'ЯУстанавливаюНазваниеИстории') and args:
            label = {'ЯУстанавливаюНазваниеФичи': 'feature', 'ЯУстанавливаюНазваниеЭпика': 'epic',
                     'ЯУстанавливаюНазваниеИстории': 'story'}[name]
            labels.append(dict(name=label, value=args[0]))
        elif 'Метке' in name and len(args) == 2:
            labels.append(dict(name=args[0], value=args[1]))
        elif 'Ссылку' in name and args:
            links.append(dict(url=args[0], name=args[0], type='link'))
        elif 'Параметр' in name:
            parameters.extend(dict(name=str(row[0]), value=str(row[1])) for row in [args, *event.get('rows', [])]
                              if len(row) == 2)
    status = case.get('status') or ('passed' if case['ok'] else 'failed')
    steps = []
    for step in case['steps']:
        event = dict(name=step['phrase'], status='failed' if not step['ok'] and not step.get('handled') else 'passed')
        if event['status'] == 'failed':
            event['statusDetails'] = {'message': step.get('error', '')}
        attachment = attachments.get(step.get('allure_attachment'))
        if attachment is not None:
            event['attachments'] = [attachment]
        steps.append(event)
    return _json(dict(uuid=uid, name=case['scenario'], fullName=f"{case['path']}:{case['scenario_line']}",
                      status='skipped' if status == 'pending' else status, labels=labels, parameters=parameters, links=links,
                      statusDetails={'message': case.get('error', '')}, steps=steps))


def publish(project, cases, mask, *, status, runtime, attachments=None):
    settings = project.settings
    want_cucumber = enabled(settings, 'cucumbercreatereport', 'ДелатьОтчетВФорматеCucumberJson')
    want_junit = enabled(settings, 'junitcreatereport', 'ДелатьОтчетВФорматеjUnit')
    want_allure = enabled(settings, 'allurecreatereport', 'ДелатьОтчетВФорматеАллюр')
    want_status = enabled(settings, 'createlogs', 'ВыгружатьСтатусВыполненияСценариевВФайл')
    if not any((want_cucumber, want_junit, want_allure, want_status)):
        return None
    from _artifacts import output_root

    identifier = uuid.uuid4().hex
    output = output_root(runtime)
    base = output / 'vanessa' / identifier
    files = []
    failures = []

    def write(kind, config, filename, content, *, file_path=False):
        try:
            project.deadline()
            target = setting(settings, *config)
            path = base / kind / filename
            permitted = (*project.roots, output)
            publication = None
            if target:
                location = project.resource_name(target, project.root)
                publication = location if file_path else (location / filename).resolve()
            if publication and not any(publication.is_relative_to(root) for root in permitted):
                raise Failure('report_path_unavailable', 'The report directory is outside the project or artifact roots.',
                              path=publication)
            entry = dict(kind=kind, path=_publish(path, content))
            files.append(entry)
            if publication:
                if publication in (*project.inputs, *project.features, project.settings_file):
                    raise Failure('report_exists', 'The report path is an input to the scenario.', path=publication)
                entry['published_path'] = _publish(publication, content, ownership=base.parent / '.published', kind=kind)
        except (OSError, ValueError, Failure) as exc:
            failures.append(mask(exc.result if isinstance(exc, Failure)
                                 else dict(code='report_failed', error=str(exc), kind=kind)))
            return False
        return True

    if want_cucumber:
        filename = 'CucumberJson.json'
        if enabled(settings, 'AddingConditionsToScenarioName', 'ДобавлятьКИмениСценарияУсловияВыгрузки'):
            build = str(setting(settings, 'NameCurrentBuild', 'ИмяТекущейСборки', default=''))
            build = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', build)[:40].strip()
            filename = build + '-' + filename
        write('cucumber', ('cucumberreportpath', 'КаталогВыгрузкиCucumberJson'), filename, _cucumber(cases))
    if want_junit:
        write('junit', ('junitpath', 'КаталогВыгрузкиJUnit'), 'junit.xml', _junit(cases))
    if want_allure:
        for case in cases:
            uid = uuid.uuid4().hex
            config = ('allurepath', 'КаталогВыгрузкиAllure')
            linked = {}
            for step in case['steps']:
                index = step.get('allure_attachment')
                if attachments and index in attachments and index not in linked:
                    name, staged = attachments[index]
                    filename = f'{uid}-{index}-attachment.txt'
                    try:
                        content = staged.read()
                    except OSError as exc:
                        failures.append(mask(dict(code='report_failed', error=str(exc), kind='allure')))
                        continue
                    if write('allure', config, filename, content):
                        linked[index] = dict(name=mask(name), source=filename, type='text/plain')
            write('allure', config, f'{uid}-result.json', _allure(case, uid, linked))
    if want_status:
        write('status', ('logpath', 'ПутьКФайлуДляВыгрузкиСтатусаВыполненияСценариев'), 'BuildStatus.log',
              str(status).encode('ascii'), file_path=True)
    return dict(id=identifier, files=files, errors=failures, complete=not failures)
