import time

import pytest

import _code_execution as E
import _launch_config
import _profiles
import _runtime as R


@pytest.fixture(autouse=True)
def reset_processors():
    E.clear_processors()
    yield
    E.clear_processors()


class FakeClient:
    pass


def test_processor_form_names_include_russian_and_english_variants():
    helper, picker = E.processor_form_names('Обработка.ЮТТестПилот')

    assert helper == {
        'Обработка.ЮТТестПилот.Форма.Helper',
        'DataProcessor.ЮТТестПилот.Form.Helper',
    }
    assert picker == {
        'Обработка.ЮТТестПилот.Форма.FilePicker',
        'DataProcessor.ЮТТестПилот.Form.FilePicker',
    }
    assert E.processor_form_names('DataProcessor.ЮТТестПилот') == (helper, picker)


@pytest.mark.parametrize('value', [
    '', '   ', 'ЮТТестПилот', 'Обработка.', 'Обработка.A.B', 'Справочник.ЮТТестПилот', None,
])
def test_processor_form_names_reject_invalid_names(value):
    with pytest.raises(ValueError):
        E.processor_form_names(value)


def test_profile_accepts_code_processor_and_rejects_both_sources():
    config = {'base': '/tmp/ib', 'code_processor': 'Обработка.ЮТТестПилот'}
    assert _profiles.validate('embedded', config) == 'launch_client'

    with pytest.raises(_profiles.ProfileError) as exc:
        _profiles.validate('bad', {
            'base': '/tmp/ib',
            'code_epf': '/tmp/Testpilot.epf',
            'code_processor': 'Обработка.ЮТТестПилот',
        })
    assert 'code_epf' in str(exc.value)
    assert 'code_processor' in str(exc.value)

    with pytest.raises(_profiles.ProfileError) as exc:
        _profiles.validate('bad', {'base': '/tmp/ib', 'code_processor': 'bad'})
    assert 'code_processor' in str(exc.value)


def test_resolve_rejects_conflicting_explicit_code_sources():
    with pytest.raises(_profiles.ProfileError) as exc:
        _profiles.resolve('launch_client', {
            'code_epf': '/tmp/Testpilot.epf',
            'code_processor': 'Обработка.ЮТТестПилот',
        })
    assert exc.value.code == 'conflicting_code_source'


def test_resolve_rejects_invalid_explicit_code_processor():
    with pytest.raises(_profiles.ProfileError) as exc:
        _profiles.resolve('launch_client', {'code_processor': 'not-a-processing'})
    assert exc.value.code == 'invalid_code_processor'


def test_launch_config_selects_epf_or_processed_helper(tmp_path):
    epf = tmp_path / 'Testpilot.epf'
    epf.write_bytes(b'epf')

    external = E.launch_config(str(epf), None, python_api=True)
    assert external['mode'] == 'epf'
    assert external['path'] == str(epf)

    embedded = E.launch_config(None, 'Обработка.ЮТТестПилот', python_api=True)
    assert embedded['mode'] == 'processor'
    assert embedded['processor'] == 'Обработка.ЮТТестПилот'
    assert 'Обработка.ЮТТестПилот.Форма.Helper' in E.form_names()
    assert 'DataProcessor.ЮТТестПилот.Form.FilePicker' in E.picker_form_names()


def test_launch_config_rejects_conflicting_and_invalid_sources(tmp_path):
    epf = tmp_path / 'Testpilot.epf'
    epf.write_bytes(b'epf')

    with pytest.raises(E.Failure) as exc:
        E.launch_config(str(epf), 'Обработка.ЮТТестПилот', python_api=True)
    assert exc.value.result['code'] == 'conflicting_code_source'

    with pytest.raises(E.Failure) as exc:
        E.launch_config(None, 'bad', python_api=True)
    assert exc.value.result['code'] == 'invalid_code_processor'


def test_launch_arguments_use_execute_only_for_external_epf():
    spec = _launch_config.BaseSpec('/tmp/ib')
    embedded = R._build_launch_args(
        '/opt/1cv8c', spec, 1600, None, None, ['/CTestPilot'], True, None
    )
    external = R._build_launch_args(
        '/opt/1cv8c', spec, 1600, None, None, ['/C', 'SomeTests'], False, '/tmp/Testpilot.epf'
    )

    assert '/Execute' not in embedded
    assert '/CTestPilot' in embedded
    assert '/DisableStartupDialogs' in embedded
    assert external[-2:] == ['/Execute', '/tmp/Testpilot.epf']


def test_embedded_processor_forms_are_recognized_and_protected():
    E.register_processor('Обработка.ЮТТестПилот')
    client = FakeClient()
    helper_key = 'SecondaryFrame[1].ManagedForm[1]'
    picker_key = 'SecondaryFrame[2].ManagedForm[1]'
    work_key = 'MainFrame[0].ManagedForm[1]'
    objects = [
        {'class': 'ManagedForm', 'form_name': 'Обработка.ЮТТестПилот.Форма.Helper', 'key': helper_key},
        {'class': 'Button', 'name': 'RunClient', 'key': helper_key + '.Button[1]'},
        {'class': 'ManagedForm', 'form_name': 'DataProcessor.ЮТТестПилот.Form.FilePicker', 'key': picker_key},
        {'class': 'ManagedForm', 'key': work_key},
    ]

    visible = E.filter_objects(client, objects)

    assert visible == [objects[3]]
    assert E.protected(client, helper_key)
    assert E.protected(client, picker_key)
    assert E.protected(client, objects[1]['key'])
    assert not E.protected(client, work_key)


def test_prepare_processor_waits_for_helper_and_activates_work_window(monkeypatch):
    E.register_processor('Обработка.ЮТТестПилот')
    client = FakeClient()
    helper_key = 'SecondaryFrame[1].ManagedForm[1]'
    work_key = 'MainFrame[0].ManagedForm[1]'
    client._service_roots = {helper_key}
    client.sent = []

    def send_cmd(*args, **kwargs):
        client.sent.append((args, kwargs))
        return {'ok': True}

    client.send_cmd = send_cmd
    objects = [
        {'class': 'ManagedForm', 'key': helper_key, 'form_name': 'Обработка.ЮТТестПилот.Форма.Helper'},
        {'class': 'ManagedForm', 'key': work_key},
    ]
    windows = iter([{'key': helper_key}, {'key': work_key}])

    class FakeR:
        @staticmethod
        def _window(_client):
            return next(windows)

    monkeypatch.setattr(E, 'discover', lambda R, c, *, startup=False: ({'form': objects[0], 'fields': {}}, objects))

    E.prepare_processor(FakeR, client, 'Обработка.ЮТТестПилот', time.monotonic() + 2)

    assert client.sent
    assert all(work_key in args for args, _kwargs in client.sent)


def test_prepare_processor_reports_missing_helper_with_marker(monkeypatch):
    E.register_processor('Обработка.ЮТТестПилот')
    client = FakeClient()
    monkeypatch.setattr(E, 'discover', lambda R, c, *, startup=False: (None, []))

    with pytest.raises(E.Failure) as exc:
        E.prepare_processor(object(), client, 'Обработка.ЮТТестПилот', time.monotonic() + 0.01)

    assert exc.value.result['code'] == 'helper_not_ready'
    assert 'TestPilot' in exc.value.result['error']
    assert '/CTestPilot' in exc.value.result['error']
