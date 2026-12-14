"""Tester report exports and screenshot values using shared Testpilot operations."""
from compatible_scenarios.shared.bsl.binary import BinaryData
from decimal import Decimal
import hashlib
import os
from pathlib import Path
import io
import re
import tempfile
import time
import _export_files
import _artifacts

from compatible_scenarios.shared.bsl.language import Failure, boolean


def artifact(host, suffix):
    directory = getattr(host, '_artifact_directory', None)
    if directory is None:
        directory = Path(tempfile.mkdtemp(prefix='testpilot-scenario-'))
        host._artifact_directory = directory
    count = getattr(host, '_artifact_count', 0) + 1
    host._artifact_count = count
    return directory / f'{count}{suffix}'


def write_binary(host, value, filename):
    if not isinstance(filename, str) or not filename:
        raise Failure('scenario_failed', 'Write requires a nonempty filename.')
    try:
        _artifacts.check_private_destination(filename,host.R)
    except _artifacts.ArtifactError as exc:
        raise Failure(exc.code,str(exc)) from exc
    return host.operation('write_screenshot', {'filename': filename},
                          lambda: Path(filename).write_bytes(value.data) and None)


def binary_method(host, obj, name, args):
    if name in ('write', 'записать') and len(args) == 1: return write_binary(host, obj, args[0])
    if name in ('size', 'размер') and not args: return Decimal(len(obj.data))
    raise Failure('unsupported_scenario', f'Unsupported binary-data method {name}.')


def screenshot(adapter, args, filename=False):
    pattern = args[0] if args else ''
    compressed = args[1] if len(args) > 1 else None
    if not isinstance(pattern, str): raise Failure('scenario_failed', 'Screenshot pattern must be a string.')
    if compressed is not None: boolean(compressed)
    if pattern:
        active = adapter.action('get_active_window')
        match = re.fullmatch(re.escape(pattern).replace(r'\*','.*').replace(r'\?','.'),
                             active.get('title') or '', re.IGNORECASE)
        if not match:
            raise Failure('screenshot_target_unavailable', 'The screenshot pattern must match the active 1C window.')
    shot = adapter.action('get_screenshot')
    if shot.metadata.get('capture_complete') is False:
        raise Failure('screenshot_incomplete', 'The screenshot does not include all windows.', **shot.metadata)
    data = shot.png
    if compressed:
        from PIL import Image
        output = io.BytesIO()
        with Image.open(io.BytesIO(data)) as image: image.save(output, format='PNG', optimize=True)
        data = output.getvalue()
    host = adapter.host
    total = getattr(host, '_screenshot_bytes', 0) + len(data)
    if total > 64 * 1024 * 1024: raise Failure('scenario_limit', 'Scenario screenshots exceeded 64 MiB.')
    host._screenshot_bytes = total
    value = BinaryData(data)
    if not filename: return value
    path = artifact(host, '.png')
    if _artifacts.current() is None:
        write_binary(host, value, str(path))
    else:
        proof=[]
        def write():
            with path.open('xb') as stream:
                count=stream.write(data)
                stream.flush()
                identity=_artifacts.identity(os.fstat(stream.fileno()))
            try:
                info=_artifacts.regular(path)
                if count==len(data) and info.st_size==len(data) and _artifacts.identity(info)==identity:
                    proof.append((info,hashlib.sha256(data).hexdigest()))
            except (OSError,_artifacts.ArtifactError):
                pass
        host.operation('write_screenshot',{'filename':str(path)},write)
        register(host,path,proof[0] if proof else None)
    return str(path)


def spreadsheet(adapter, args):
    obj = adapter.field(args[0], args[1] if len(args) > 1 else None)
    if obj.data.get('type') != 'SpreadsheetDocumentField':
        raise Failure('unsupported_element_type', 'GetSpreadsheetContent requires a spreadsheet document field.')
    path = artifact(adapter.host, '.xlsx')
    deadline = min(adapter.host.deadline, time.monotonic() + 15)
    from _document_exports import SAVE_PROOF
    proof=[]
    token=SAVE_PROOF.set(proof if _artifacts.current() is not None else None)
    try:
        saved = adapter.action('write_content_to_file', obj, filename=str(path), file_format='xlsx',
                               timeout=max(.001, deadline-time.monotonic()))
    except Failure:
        if time.monotonic() >= adapter.host.deadline:
            raise Failure('scenario_timeout', 'The scenario deadline expired.')
        raise
    finally:
        SAVE_PROOF.reset(token)
    # Reuse the verified save result. Older queues or unavailable local
    # backends may still permit the previous unique-artifact observation.
    def wait_file():
        if saved.get('file_verified') is True and saved.get('format_verified') is True and path.is_file():
            return str(path)
        while True:
            if time.monotonic() >= adapter.host.deadline:
                raise Failure('scenario_timeout', 'The scenario deadline expired.')
            try:
                if _export_files.verify_format(path, 'xlsx', deadline).get('format_verified') is True:
                    return str(path)
            except (OSError, ValueError):
                pass
            if time.monotonic() >= deadline:
                if time.monotonic() >= adapter.host.deadline:
                    raise Failure('scenario_timeout', 'The scenario deadline expired.')
                raise Failure('export_file_unavailable', 'The XLSX file did not become readable within 15 seconds.', filename=str(path))
            adapter.host.pause(.1)
    result = adapter.host.operation('wait_export_file', {'filename': str(path)}, wait_file)
    if _artifacts.current() is not None:
        confirmed=None
        try:
            info,digest=_artifacts.file_info(path,deadline=deadline)
            if proof:
                if len(proof)==1 and digest==proof[0]:
                    confirmed=(info,digest)
            elif saved.get('file_verified') is not True:
                # Legacy native save: independently verify the unique newly
                # generated file, tying the format proof to the same bytes.
                checked=_export_files.verify_format(path,'xlsx',deadline)
                after,after_digest=_artifacts.file_info(path,deadline=deadline)
                if checked.get('format_verified') is True and digest==after_digest and _artifacts.stamp(info)==_artifacts.stamp(after):
                    confirmed=(info,digest)
        except (OSError,RuntimeError,ValueError):
            pass
        register(adapter.host,path,confirmed)
    if saved.get('dialog_answer_cleared') is False:
        # Do not erase the successful export or its cleanup diagnostics.
        adapter.host.messages.append('XLSX saved; file-dialog cleanup failed: ' + str(saved.get('cleanup_error')))
    return result


def register(host,path,proof):
    registry=_artifacts.current()
    if registry is None:
        return
    items=getattr(host,'_produced_artifacts',None)
    if items is None:
        items=host._produced_artifacts=[]
    current=host.connections.current
    owner=current[1].id if current is not None else host.R._state.get('connection_id')
    try:
        if proof is None:
            raise ValueError('Producer did not confirm the file bytes.')
        info,digest=proof
        actual,actual_digest=_artifacts.file_info(path,deadline=host.deadline)
        if _artifacts.stamp(actual)!=_artifacts.stamp(info) or actual_digest!=digest:
            raise ValueError('Producer file changed.')
        ident=registry.register_file(path,info,digest,owner)
        items.append(dict(artifact_id=ident,filename=path.name,connection_id=owner))
    except (OSError,RuntimeError,ValueError):
        items.append(None)


def summary(host):
    items=getattr(host,'_produced_artifacts',None)
    registry=_artifacts.current()
    if not items or registry is None:
        return {}
    root=host.connections.root
    owner=root[1].id if root is not None else None
    ident=None
    error=None
    with registry.lock:
        valid=[item for item in items if item is not None and item['artifact_id'] in registry.sources]
        failed=len(items)-len(valid)
        try:
            if len(valid)==1:ident=valid[0]['artifact_id']
            elif valid:ident=registry.register_bundle([v['artifact_id'] for v in valid],owner)
        except (RuntimeError,ValueError) as exc:
            error=dict(code=getattr(exc,'code','artifact_unavailable'),error='The scenario file archive could not be registered.')
    return dict(scenario_artifacts=dict(artifact_id=ident,artifact_count=len(valid),kind='archive' if len(valid)>1 else 'file',
                complete=not failed and error is None,failed_count=failed,files=valid,
                **({'artifact_error':error} if error is not None else {})))
