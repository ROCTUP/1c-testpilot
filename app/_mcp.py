"""MCP publication and response encoding for the shared 1C runtime."""
import asyncio
import base64
import functools
import inspect
import json
import logging
import os
import time
import typing
import weakref
import uuid
from contextlib import nullcontext
import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.tools import Tool
from mcp.types import CallToolResult, ImageContent, TextContent, Tool as MCPTool
from mcp.server.lowlevel import NotificationOptions
import _html_dom
import _html_context_snapshots
import _form_observation
import _element_observation
import _snapshot_delivery
import _document_exports
import _html_desktop
import _html_history
import _response
import _screenshots
import _connection_readiness
import _artifacts
import _artifact_http
import _http_auth
import _navigation_links
import _row_navigation
import _minor_ui
import _action_observation
import _checks
import _reference_state
import _ui_operations as _ui
import _diagnostic_reads as _diag

CUSTOM_TOOLS = frozenset({'tc_list_custom_bsl_functions', 'tc_execute_custom_bsl_function'})
HTML_ACTIONS = frozenset({'get_html_context', 'click_html_element', 'set_html_value', 'wait_html_element'}) | set(_html_dom.ACTION_FEATURE)
SERVICE_TOOLS = CUSTOM_TOOLS | {'tc_execute_code', 'tc_execute_query', 'tc_get_metadata', 'tc_run_compatible_scenario'}


def tool_definition(info):
    return MCPTool(name=info.name, title=info.title, description=info.description, inputSchema=info.parameters,
                   outputSchema=info.output_schema, annotations=info.annotations, icons=info.icons, _meta=info.meta)


def table_arguments_error(runtime, arguments):
    """Validate new row options before the SDK's grouped-schema coercions."""
    action = arguments.get('action')
    invalid = runtime._row_arguments_error(action, arguments)
    if invalid is not None or not _row_navigation.multi(action, arguments):
        return invalid
    from pydantic import TypeAdapter, ValidationError
    fn = runtime._ACTIONS['tc_table'][action]
    supplied = {k: v for k, v in arguments.items() if k != 'connection_id'}
    invalid = runtime._action_argument_error(fn, supplied)
    if invalid is None:
        fields = []
        for p in runtime._public_parameters(fn):
            if supplied.get(p.name) is not None:
                try:
                    TypeAdapter(p.annotation).validate_python(supplied[p.name], strict=True)
                except ValidationError:
                    fields.append(p.name)
        if arguments.get('connection_id') is not None and not isinstance(arguments['connection_id'], str):
            fields.append('connection_id')
        if fields:
            invalid = dict(ok=False, code='invalid_arguments', error='Invalid multi-step navigation argument type or value.',
                           invalid_parameters=fields)
    return _row_navigation.zero(action, arguments, invalid) if invalid is not None else None


class TestpilotMCP(FastMCP):
    """Advertise optional operations supported by the connected clients."""
    def __init__(self, runtime, **kwargs):
        self.runtime = runtime
        descriptions = os.environ.get('TC1C_MCP_DESCRIPTIONS', 'short').strip().lower()
        if descriptions not in ('short', 'full'):
            raise ValueError('TC1C_MCP_DESCRIPTIONS must be short or full')
        self.short_descriptions = descriptions == 'short'
        self._sessions = weakref.WeakSet()
        self._html_readers = weakref.WeakKeyDictionary()
        self._local_html_reader = uuid.uuid4().hex
        self._visibility = (False, frozenset())
        self._visibility_tasks = set()
        self._native_doc = None
        self._loop = None
        self._http_auth_loaded = False
        self._http_auth_verifier = None
        super().__init__('1c-testpilot', **kwargs)
        create = self._mcp_server.create_initialization_options
        self._mcp_server.create_initialization_options = functools.partial(
            create, notification_options=NotificationOptions(tools_changed=True))
        # A cold SDK cache normally calls tools/list, which refreshes helpers.
        # Known definitions can be selected from the current visibility without native I/O.
        lookup = self._mcp_server._get_cached_tool_definition

        async def definition(name):
            info = self.published_tool(name, self._visibility)
            if info is not None:
                return tool_definition(info)
            if name in CUSTOM_TOOLS:
                return None
            return await lookup(name)

        self._mcp_server._get_cached_tool_definition = definition

    def published_tool(self, name, visibility):
        custom, features = visibility
        info = self._tool_manager.get_tool(name)
        if info is None or name in CUSTOM_TOOLS and not custom:
            return None
        if name == 'tc_doc' and self._native_doc is not None:
            if 'html_dom' not in features:
                return self._native_doc
            return self.document_tool(features - _diag.CAPABILITIES)
        if name in ('tc_app', 'tc_form') and hasattr(self, 'diagnostic_tool'):
            html_screenshot = name == 'tc_app' and {'html_dom', 'html_screenshot'} <= features
            return self.diagnostic_tool(name, features & _diag.CAPABILITIES, html_screenshot)
        return info

    def describe_action(self, name: str):
        """Read help for a chosen action when its signature and short description lack a needed detail.
        Pass an action name (e.g. "read_rows") or a published standalone tool name.
        Omit connection_id; the lookup uses the published catalogue."""
        if name in SERVICE_TOOLS:
            group = name
        elif name == 'describe_action':
            group = 'tc_app'
        else:
            group = self.runtime._ACTION_GROUP.get(name)
        tool = self.published_tool(group, self._visibility) if group is not None else None
        description = getattr(tool.fn, '_action_help', {}).get(name) if tool is not None else None
        if description is None:
            return dict(ok=False, code='action_not_published',
                        error='Use an exact published action name or a standalone tool name from the MCP catalog.')
        return dict(ok=True, tool=group, name=name, description=description)

    def prepare_http_auth(self, *, dedicated_process=False):
        if not self._http_auth_loaded:
            self._http_auth_verifier = _http_auth.load()
            self._http_auth_loaded = True
        if dedicated_process:
            _http_auth.consume_environment()
        return self._http_auth_verifier

    def streamable_http_app(self):
        verifier = self.prepare_http_auth()
        return _http_auth.install(super().streamable_http_app(), verifier,
                                  getattr(self, '_artifact_download_route', None))

    def sse_app(self, mount_path=None):
        verifier = self.prepare_http_auth()
        return _http_auth.install(super().sse_app(mount_path), verifier,
                                  getattr(self, '_artifact_download_route', None))

    def helper_visibility(self, deadline=None, *, cached_only=False):
        pool = self.runtime._pool
        if not pool.lock.acquire(blocking=not cached_only):
            return self._visibility
        try:
            services = [(client, vars(client).get('_testpilot_service') or {})
                        for entry in pool.entries.values() if (client := entry.state.get('client')) is not None]
        finally:
            pool.lock.release()
        custom = self.runtime._code_execution.SETTINGS.functions and any(s.get('functions') for _, s in services)
        html = set()
        for client, service in services:
            if self.runtime._connections.client_connected(client) and _diag.supported(self.runtime,client):
                diagnostic = set(service.get('capabilities', ())) & _diag.CAPABILITIES
                if diagnostic and service.get('html_instance'):
                    client._on_transport_lost = self.transport_lost
                    html.update(diagnostic)
            if 'html_dom' in service.get('capabilities', ()):
                client._on_transport_lost = self.transport_lost
                if self.runtime._connections.client_connected(client):
                    features = set(service['capabilities']) & (_html_dom.FEATURES | {'html_dom'})
                    if not _html_context_snapshots._instance(service) or 'html_context_snapshots' not in features:
                        features.difference_update({'html_item_attrs', 'html_visible_target', 'html_action_ready'})
                    features.discard('html_windows_console_history')
                    if features & _html_desktop.FEATURES:
                        supported = self._visibility[1] if cached_only else _html_desktop.capabilities(client, deadline)
                        features.difference_update(_html_desktop.FEATURES - supported)
                    if 'html_file_input' not in features:
                        features.discard('html_file_picker')
                    if 'html_screenshot' not in features:
                        features.discard('html_point_click')
                    html.update(features)
                    if getattr(client, '_html_history_owner', None) and _html_dom.history_feature() in service['capabilities']:
                        html.add('html_console_history')
                        if ('html_windows_console_history' in self._visibility[1] if cached_only else _html_history.windows_enabled(client)):
                            html.add('html_windows_console_history')
        return custom, frozenset(html)

    def refresh_helpers(self, arguments=None):
        """Check ServiceInfo only while owning that connection's routed I/O."""
        runtime=self.runtime
        pool=runtime._pool
        if arguments is None:
            with pool.lock:
                entries=list(pool.entries.values())
        else:
            try:
                entry=pool.select(arguments.get('connection_id'),[arguments['ref']] if arguments.get('ref') else [])
            except runtime._connections.ConnectionError:
                return
            entries=[entry] if entry is not None else []
        deadline=time.monotonic()+2.0
        caller_deadline = _html_dom.DEADLINE.get()
        if caller_deadline is not None:
            deadline = min(deadline, caller_deadline)
        for entry in entries:
            client=entry.state.get('client')
            cached=vars(client).get('_testpilot_service') if client is not None else None
            if (client is None or not runtime._connections.client_connected(client)
                    or arguments is None and not (cached and 'ServiceInfo' in cached.get('fields', {}) or vars(client).get('_html_service_seen'))
                    or time.monotonic()>=deadline):
                continue
            try:
                with pool.use(entry,'helper_visibility',timeout=0):
                    if entry.state.get('client') is not client:
                        continue
                    _diag.passive_state(client,text=True)
                    with _html_dom.operation_budget(client,deadline), _html_context_snapshots.bound_transport(client):
                        runtime._code_execution.refresh_html_service(runtime,client)
            except (runtime._connections.ConnectionError, runtime._code_execution.Failure, _diag.Failure, OSError, RuntimeError):
                # A busy/closing client is not probed concurrently. Its next safe
                # discovery or explicitly addressed call refreshes the cache.
                continue

    def _drop_html_reader(self, reader):
        pool=self.runtime._pool
        _action_observation.close_reader(reader)
        _diag.drop_reader(pool,reader)
        with pool.lock:
            clients=[entry.state.get('client') for entry in pool.entries.values()]
            self.runtime._snapshot_store.drop_reader(reader)
            self.runtime._document_export_store.drop_reader(reader)
        for client in clients:
            if client is not None:
                _action_observation.drop_reader(client, reader)
                with _html_context_snapshots.response._lock(client):
                    store=vars(client).get('_html_context_store')
                    if store is not None:
                        store.drop_reader(reader)

    def transport_lost(self):
        # Called by the keepalive thread after it closes its own socket.
        loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(lambda: loop.create_task(self.notify_visibility()))
            except RuntimeError:
                pass  # The MCP event loop has already stopped.

    async def notify_visibility(self, *, background=False, cached_only=False):
        visible = (self.helper_visibility(cached_only=True) if cached_only else
                   await anyio.to_thread.run_sync(self.helper_visibility, abandon_on_cancel=True)
                   if background else self.helper_visibility())
        if visible == self._visibility:
            return visible
        self._visibility = visible
        for name in ('tc_doc', 'tc_app', 'tc_form', *CUSTOM_TOOLS):
            self._mcp_server._tool_cache.pop(name,None)
        for session in list(self._sessions):
            try:
                await session.send_tool_list_changed()
            except Exception:
                logging.getLogger(__name__).debug('Could not notify an MCP session of tool changes', exc_info=True)
                self._sessions.discard(session)
        return visible

    def remember_session(self):
        self._loop = asyncio.get_running_loop()
        try:
            self._sessions.add(self.get_context().session)
        except (ValueError, LookupError):
            pass  # Direct Python calls to FastMCP have no protocol session.

    async def list_tools(self):
        self.remember_session()
        await anyio.to_thread.run_sync(self.refresh_helpers, abandon_on_cancel=True)
        visibility = await self.notify_visibility()
        return [tool_definition(info) for tool in self._tool_manager.list_tools()
                if (info := self.published_tool(tool.name, visibility)) is not None]

    def reader_id(self):
        reader=self._local_html_reader
        try:
            session=self.get_context().session
            reader=self._html_readers.get(session)
            if reader is None:
                reader=uuid.uuid4().hex
                self._html_readers[session]=reader
                weakref.finalize(session,self._drop_html_reader,reader).atexit=False
        except (ValueError,LookupError):
            pass
        return reader

    async def call_tool(self, name, arguments):
        action = (arguments or {}).get('action')
        if action == 'describe_action':
            if name != 'tc_app' or not self.short_descriptions:
                return protocol_result(dict(ok=False, code='action_not_published',
                                            error='This action is unavailable in the current MCP catalog.'))
            target = arguments.get('name')
            if set(arguments) != {'action', 'name'} or not isinstance(target, str) or not target.strip():
                return protocol_result(dict(ok=False, code='invalid_arguments',
                                            error='Pass only name, the exact action or standalone tool name.'))
            return protocol_result(self.describe_action(target))
        if name == 'tc_app' and 'name' in (arguments or {}):
            return protocol_result(dict(ok=False, code='invalid_arguments',
                                        error='The name parameter in tc_app selects help for describe_action.'))
        invalid = _action_observation.public_error(action, arguments or {})
        if invalid is not None:
            return protocol_result(invalid)
        if isinstance(action,str) and action in _diag.ACTIONS:
            if _diag.ACTIONS[action]!=name:
                return protocol_result(dict(ok=False,code='invalid_arguments',error='Use '+_diag.ACTIONS[action]+' for this action.'))
            tool=self._tool_manager.get_tool(name)
            if tool is None or action not in getattr(tool.fn,'_published_actions',()):
                return protocol_result(dict(ok=False,code='unsupported_platform_version',error='This diagnostic action is not published.'))
            invalid=_diag.public_error(action,arguments or {},self.runtime._address_mode())
            if invalid is not None:return protocol_result(invalid)
            self.remember_session()
            with _snapshot_delivery.request(self.reader_id(),action):
                result=await tool.fn(**arguments)
            # Do not refresh native helpers as a side effect of diagnostics.
            task=asyncio.create_task(self.notify_visibility(cached_only=True))
            self._visibility_tasks.add(task)
            task.add_done_callback(self._visibility_tasks.discard)
            return protocol_result(result)
        invalid = (_element_observation.public_error(action, arguments or {}) or
                   _minor_ui.public_error(action, arguments or {}))
        if invalid is not None:
            return protocol_result(invalid)
        if name=='tc_scenario' and isinstance(action,str):
            from _scenario_uilog import arguments_error, is_local, prepare_replay
            invalid=arguments_error(self.runtime,action,arguments or {})
            if invalid is not None:return protocol_result(invalid)
            if is_local(action,arguments or {}) or prepare_replay(action,arguments or {}):
                tool=self._tool_manager.get_tool(name)
                if tool is not None:
                    self.remember_session()
                    with _artifact_http.delivery(self):
                        return protocol_result(await tool.fn(**arguments))
        reference = isinstance(action,str) and _reference_state.extended(action,arguments or {})
        if reference:
            expected_group = _reference_state.ACTIONS.get(action,'tc_doc')
            if name != expected_group:
                return protocol_result(dict(ok=False,code='invalid_arguments',error='Use '+expected_group+' for this action.'))
            tool = self._native_doc if name=='tc_doc' else self._tool_manager.get_tool(name)
            if tool is None or action not in getattr(tool.fn,'_published_references',()):
                return protocol_result(dict(ok=False,code='unsupported_platform_version',error='This action is not published.'))
            invalid = _reference_state.public_error(action,arguments,self.runtime._address_mode())
            if invalid is not None:return protocol_result(invalid)
        if isinstance(action,str) and _ui.enhanced(action,arguments or {}):
            if _ui.GROUPS.get(action)!=name:
                return protocol_result(dict(ok=False,code='invalid_arguments',error='Use '+_ui.GROUPS[action]+' for this action.'))
            tool=self._tool_manager.get_tool(name)
            if tool is None or action not in getattr(tool.fn,'_published_ui',()):
                return protocol_result(dict(ok=False,code='unsupported_platform_version',error='This action is not published for the configured platform.'))
            try:
                request=_ui.prepare(self.runtime,action,arguments or {},self.runtime._address_mode())
                _ui.capture(self.runtime._pool,request)
                reader = self.reader_id()
                with _ui.admitted(request), _snapshot_delivery.request(reader, action), _action_observation.request(reader):
                    return protocol_result(await tool.fn(**(arguments or {})))
            except Exception as exc:
                return protocol_result(_ui.result_error(exc))
        if isinstance(action,str) and action in _checks.ACTIONS and _checks.ACTIONS[action]!=name:
            return protocol_result(_checks.refusal('invalid_arguments','Use '+_checks.ACTIONS[action]+' for this check.'))
        if isinstance(action,str) and _checks.ACTIONS.get(action)==name and self._tool_manager.get_tool(name) is not None:
            # Keep actual JSON strings and nested objects before the SDK's
            # pre_parse_json or a dynamic helper discovery.
            arguments = arguments or {}
            tool = self._native_doc if name=='tc_doc' else self._tool_manager.get_tool(name)
            if tool is None or action not in getattr(tool.fn,'_published_checks',()):
                return protocol_result(_checks.refusal('unsupported_platform_version','This check is not published for the configured platform.'))
            invalid = _checks.public_error(action, arguments, self.runtime._address_mode())
            if invalid is not None:
                return protocol_result(invalid)
            try:
                witness = _checks.capture(self.runtime._pool,action,arguments,self.runtime._address_mode())
                with _checks.admitted(witness):
                    return protocol_result(await tool.fn(**arguments))
            except _checks.Failure as exc:
                return protocol_result(exc.result())
        # The new raw-check branch is intentionally strict. Widening the
        # *group* schema for its fractional timeouts and nested expectations
        # must not weaken the previous SDK validation of legacy actions.
        if not reference and isinstance(action,str) and name in set(_checks.ACTIONS.values()) | set(_reference_state.ACTIONS.values()) | set(_diag.ACTIONS.values()):
            old=self._tool_manager.get_tool(name)
            if old is not None:
                legacy=getattr(old.fn,'_check_legacy_types',{})
                if legacy:
                    from pydantic import TypeAdapter
                    parsed=old.fn_metadata.pre_parse_json(arguments or {})
                    for parameter,annotation in legacy.items():
                        value=parsed.get(parameter)
                        if value is not None:
                            TypeAdapter(annotation).validate_python(value)
        if name == 'tc_window' and action in _navigation_links.ACTIONS and self._tool_manager.get_tool(name) is not None:
            return protocol_result(_navigation_links.dispatch(action, arguments))
        if name == 'tc_table':
            invalid = table_arguments_error(self.runtime, arguments or {})
            if invalid is not None:
                return protocol_result(invalid)
        reader = self.reader_id()
        invalid = _form_observation.public_error((arguments or {}).get('action'), arguments or {}) if name == 'tc_form' else None
        if invalid is not None:
            return protocol_result(invalid)
        with _artifact_http.delivery(self), _html_context_snapshots.delivery(reader) as transaction, _action_observation.request(reader), \
                _snapshot_delivery.request(reader, (arguments or {}).get('action') if name in ('tc_form', 'tc_doc','tc_session') else name) as form_tx:
            try:
                result = await self._call_tool(name, arguments)
            except Exception:
                if form_tx.has_work:
                    return protocol_result(form_tx.fail())
                raise
            if form_tx.has_work:
                failure = form_tx.finish(form_tx.matches_protocol(result))
                if failure is not None:
                    return protocol_result(failure)
            if isinstance(result,CallToolResult) and result.isError:
                return result
            if transaction.proposal is not None and not _matches_html_delivery(result,transaction.proposal):
                failure=_html_context_snapshots.fail('html_context_delivery_lost','The HTML result could not be delivered unchanged.')
            else:
                failure = transaction.finish()
            if failure is None:
                return result
            # Finalization happens after FastMCP's conversion. Return protocol
            # content here, not a raw TOON string or an unconverted dictionary.
            return protocol_result(failure)

    async def _call_tool(self, name, arguments):
        arguments = arguments or {}
        action = arguments.get('action')
        if isinstance(action,str) and _reference_state.extended(action,arguments):
            # Offline sources must not trigger helper visibility or window reads.
            self.remember_session()
            tool = self._native_doc if name=='tc_doc' else self._tool_manager.get_tool(name)
            return protocol_result(await tool.fn(**arguments))
        if name == 'tc_window' and action in _navigation_links.ACTIONS and self._tool_manager.get_tool(name) is not None:
            return protocol_result(_navigation_links.dispatch(action, arguments))
        if name == 'tc_table':
            invalid = table_arguments_error(self.runtime, arguments)
            if invalid is not None:
                return protocol_result(invalid)
        self.remember_session()
        if action=='get_artifact_link':
            invalid=_artifacts.link_arguments_error(arguments.get('artifact_id'),arguments.get('logging_id'),
                     arguments.get('report'),120 if arguments.get('timeout') is None else arguments['timeout'])
            if invalid:return protocol_result(invalid)
        if action in ('get_screenshot','get_html_screenshot') and (
                arguments.get('filename') is not None or arguments.get('return_image') is False):
            try:
                _artifacts.destination(self.runtime,arguments.get('filename'),
                                       True if arguments.get('return_image') is None else arguments['return_image'])
            except _artifacts.ArtifactError as exc:
                return protocol_result(exc.result())
        if name == 'tc_session' and action == 'wait_client_ready':
            invalid = _connection_readiness.public_error(action, arguments)
            if invalid is not None:
                return protocol_result(invalid)
            # A null optional timeout means the handler default, consistently
            # with Python and the dispatcher's omission of null parameters.
            if arguments.get('timeout') is None:
                arguments = {k: v for k, v in arguments.items() if k != 'timeout'}
        if name == 'tc_session' and action == 'launch_client':
            resolution=arguments.get('screen_resolution')
            if resolution is not None and not self.runtime._window_geometry.valid_resolution(resolution):
                return protocol_result(self.runtime._window_geometry.resolution_error(resolution,arguments.get('desktop')))
            # FastMCP validation includes raw input values, including launch
            # credentials. Apply the very same schema before dispatch.
            from pydantic import ValidationError
            metadata = self._tool_manager._tools[name].fn_metadata
            try:
                metadata.arg_model.model_validate(metadata.pre_parse_json(arguments))
            except ValidationError as exc:
                fields = sorted({error['loc'][0] for error in exc.errors(include_input=False, include_context=False)
                                 if error.get('loc') and error['loc'][0] in metadata.arg_model.model_fields})
                return protocol_result(dict(ok=False, code='invalid_arguments', error='Invalid launch argument type or value.',
                                            invalid_parameters=fields))
        composed = name == 'tc_doc' and _html_dom.composed_action(action, arguments)
        bounded = name == 'tc_doc' and (action == 'click_html_point'
                                       or action=='get_html_screenshot' and arguments.get('filename') is not None
                                       or _html_dom.expanded_history(action, arguments)
                                        or composed or _html_dom.bounded_context_read(action, arguments))
        if name == 'tc_table':
            from _list_settings import enhanced as bounded_list
            bounded = bounded_list(action, arguments)
        point_receipt = action == 'click_html_point' and arguments.get('request_id') is not None
        native_document = name == 'tc_doc' and action in ('write_content_to_file', 'read_document', 'find_text')
        try:
            if native_document:
                invalid = _document_exports.arguments_error(action, arguments)
                if invalid is not None:
                    return protocol_result(invalid)
            if name == 'tc_table':
                from _list_settings import public_error as list_error
                invalid = list_error(action, arguments)
                if invalid is not None:
                    return protocol_result(invalid)
                if _row_navigation.multi(action, arguments):
                    # Already validated against the selected action's actual
                    # signature. Keep literal addresses/names, not FastMCP's
                    # pre-parsed JSON strings, and preserve structured counts.
                    tool = self._tool_manager.get_tool(name)
                    if tool is not None:
                        return protocol_result(await tool.fn(**{k: v for k, v in arguments.items() if v is not None}))
            if name in CUSTOM_TOOLS and not self.helper_visibility()[0]:
                raise ValueError('Custom BSL functions are not available in connected clients.')
            if name == 'tc_doc' and not native_document:
                if action in ('get_html_screenshot', 'select_html_file', 'click_html_point', 'get_html',
                                               'download_html_file', 'get_html_diagnostics') or _html_dom.enhanced_parameters(action, arguments):
                    invalid = _html_dom.public_error(action, arguments)
                    if invalid is not None:
                        return protocol_result(invalid)
                with _html_dom.call_deadline(action, arguments) if bounded else nullcontext():
                    deadline = _html_dom.DEADLINE.get()
                    if point_receipt:
                        if not self.runtime.SCREENSHOTS:
                            return protocol_result(_html_dom.fail('request_unavailable', 'The HTML point result is unavailable on this connection.'))
                        html = frozenset({'html_point_click'})
                    elif bounded:
                        with anyio.move_on_after(_html_dom.queue_budget(deadline)) as visibility_wait:
                            _, html = await anyio.to_thread.run_sync(self.helper_visibility, deadline, abandon_on_cancel=True)
                        if visibility_wait.cancel_called or time.monotonic() >= deadline:
                            return protocol_result(_html_dom.fail('html_io_timeout', 'The HTML operation expired in the queue.', stage='queue'))
                    else:
                        _, html = self.helper_visibility()
                    required = set()
                    if action == 'get_html_context' and _html_dom.item_attributes(arguments):
                        required.add('html_item_attrs')
                    if arguments.get('visible_only') is True:
                        required.add('html_visible_target')
                    if composed and arguments.get('ready_timeout'):
                        required.add('html_action_ready')
                    if required and isinstance(html, (set, frozenset)) and required - html and 'html_dom' in html:
                        return protocol_result(_html_dom.fail('helper_version_mismatch', 'The connected helper lacks the requested HTML operation.'))
                    if (action=='get_html_context' and _html_context_snapshots.requested(arguments)
                            and _html_context_snapshots.CAPABILITY not in html
                            and ('html_dom' not in html or arguments.get('result_mode') is not None
                                 or arguments.get('save_as_snapshot') is True and arguments.get('presentation')!='table')):
                        if bounded:
                            with anyio.move_on_after(_html_dom.queue_budget(deadline)) as refresh_wait:
                                await anyio.to_thread.run_sync(self.refresh_helpers, arguments, abandon_on_cancel=True)
                                _, html = await anyio.to_thread.run_sync(self.helper_visibility, deadline, abandon_on_cancel=True)
                            if refresh_wait.cancel_called or time.monotonic() >= deadline:
                                return protocol_result(_html_dom.expired_queue())
                        else:
                            await anyio.to_thread.run_sync(self.refresh_helpers,arguments,abandon_on_cancel=True)
                            _,html=self.helper_visibility()
                        # A direct request can reach the selected runtime's
                        # capability check even while publication is still stale.
                        if 'html_dom' in html:
                            html=html | {_html_context_snapshots.CAPABILITY,'html_projections'}
                    return await self.document_tool(html).run(arguments, context=self.get_context(), convert_result=True)
            if native_document and hasattr(self, '_native_doc'):
                return await self._native_doc.run(arguments, context=self.get_context(), convert_result=True)
            return await super().call_tool(name, arguments)
        finally:
            if action in _artifacts.GEOMETRY_ACTIONS or action == 'get_artifact_link' or _row_navigation.multi(action, arguments):
                pass  # Local OS/file operations do not refresh other clients' helper state.
            elif bounded and not native_document:
                task = asyncio.create_task(self.notify_visibility(background=True))
                self._visibility_tasks.add(task)
                task.add_done_callback(self._visibility_tasks.discard)
            elif name == 'tc_session' and action in ('wait_client_ready', 'list_connections', 'launch_client'):
                if action == 'launch_client':
                    task = asyncio.create_task(self.notify_visibility(background=True))
                    self._visibility_tasks.add(task)
                    task.add_done_callback(self._visibility_tasks.discard)
                elif action == 'list_connections':
                    # Preserve tool-list changes from already observed helper
                    # metadata, without refreshing native/desktop state.
                    await self.notify_visibility(cached_only=True)
            elif not ((name == 'tc_form' and action in _form_observation.OFFLINE) or native_document):
                await self.notify_visibility()


def _matches_html_delivery(result, proposal):
    """Confirm FastMCP converted the prepared result, not an intervening refusal."""
    data,encoded=proposal[:2]
    if isinstance(result,CallToolResult):
        blocks=result.content
    elif isinstance(result,tuple):
        blocks=result[0]
    else:
        blocks=result
    if not isinstance(blocks,list) or len(blocks)!=1 or not isinstance(blocks[0],TextContent):
        return False
    if encoded is not None:
        return blocks[0].text==encoded
    try:
        return json.loads(blocks[0].text)==data
    except (TypeError,ValueError):
        return False


def protocol_result(result):
    """Encode a result returned before FastMCP's tool-level conversion."""
    encoded = format_result(result)
    message = encoded if isinstance(encoded, str) else json.dumps(encoded, ensure_ascii=False)
    return CallToolResult(content=[TextContent(type='text', text=message)],
                          structuredContent=encoded if isinstance(encoded, dict) else None)


def format_result(result, *, addrs=False):
    if isinstance(result, _screenshots.Screenshot):
        message = _response.respond(result.metadata)
        if not isinstance(message, str):
            message = json.dumps(message, ensure_ascii=False)
        return CallToolResult(content=[TextContent(type='text', text=message),
            ImageContent(type='image', mimeType='image/png', data=base64.b64encode(result.png).decode('ascii'))],
            structuredContent=result.metadata)
    return _response.respond(result, addrs=addrs)


_CHECKS_SHORT = ('Checks: matched=true/false/null (unknown), complete. timeout=0 reads once. '
                 'Text: string or {text,match,case_sensitive,normalize_spaces,decimal_separator}. '
                 'Numeric: match=numeric, decimal point, no grouping.')
_CHECKS_FULL = ('Checks: ok/matched=true only for a proved match; false is a mismatch, null is unknown; '
                'complete indicates full observation. timeout=0 reads once; positive seconds poll at interval '
                '(default .25), not a native I/O deadline. Text expectations: exact string or '
                '{text,match:exact|contains|starts_with|ends_with|wildcard|numeric,case_sensitive,normalize_spaces,'
                'decimal_separator:auto|.|,}. Numeric expected text uses an ungrouped decimal point. '
                'max_differences/max_value_chars limit diagnosis, not comparison.')
_OBSERVE_SHORT = ('observe_changes=["fields", "messages"] compares previously confirmed field values or passive message reads. '
                  'Read diagnostics.fields.changes and diagnostics.added_messages.')
_OBSERVE_FULL = (_OBSERVE_SHORT + ' Fields uses earlier reads of displayed or accepted values and accepted writes on the same form. '
                 'Example: read VAT, then choose a new organization with observe_changes=["fields"]. '
                 'For a fields-only comparison omit diagnostics_wait. Messages compares the same window before and after. '
                 'diagnostics_wait=0..60 seconds (fractions allowed, default 2); 0 reads once after the action. '
                'added_messages=null means additions could not be established. With a closed initial panel, '
                 'diagnostics.messages may still contain the current messages.')
_WORKFLOW_STEP = 'steps=[{action:"input_text",target:{name:"Comment"},arguments:{text:"Test"}}]'
_WORKFLOW_EXAMPLE = ('For a second step append {action:"check_fields",target:{cls:"ManagedForm"},'
                     'arguments:{checks:[{name:"Comment",text:"Test"}]}}. '
                     'Use the ordinary action descriptions for arguments; bind a unique find/window to reuse its address. '
                     'All object addresses must belong to the same connection.')
_WITHOUT_CONNECTION_ID = {'describe_action', 'list_shortcuts', 'list_profiles', 'list_connections', 'launch_client',
                          'compare_files'} | _navigation_links.ACTIONS
_DOCUMENT_SOURCE_NOTE = ('For offline manager files omit connection_id. Use connection_id when needed for a client file.')

_SHORT_ACTION_TEXT = {
    'add_rows': ('Add and fill 1–100 rows: rows=[{cells:[{column:"ElementName",text:"…"}]}]. Cells also accept checked/select. '
                 'Finish existing row editing first. Selection or skip_unchanged needs an identifiable new row. '
                 'Stops at refusal. Earlier rows remain unsaved.'),
    'answer_dialog': ('Answer a standard dialog by button_name, exact button_title or confirm (no arguments defaults to Yes). '
                      'expected_question verifies dialog and closing. confirm alone skips closure verification.'),
    'begin_edit_current_area': ('Edit the current spreadsheet area with input_text then end_edit_current_area. '
                                'In view mode can open a drill-down menu, object or chooser, sometimes in the same window.'),
    'check_baseline': ('Compare an active form with an approved JSON baseline across sessions. Uses its saved selectors/rules. '
                       'timeout polls. io_timeout bounds I/O.'),
    'check_cells': ('Assert spreadsheet cells=[{address:"R2C1",text:"Total"}]. Use positive RnCm or an exact merged '
                    'rectangle. text accepts numeric expectations.'),
    'check_choice_list': ('Assert displayed choices, e.g. expected_items=["Alpha","Beta"], ordered=true. '
                          'Omit mode for equality. source=configured reads a closed field list, open requires an open list, '
                          'auto picks a confirmed source.'),
    'check_fields': ('Assert fields on one active form: checks=[{name:"Amount",text:"10",visible:true}]. '
                     'Use the form address for exact names, or field addresses inside checks. Supports displayed text, '
                     'presentation, edit_text, visible/enabled/readonly, filled and checked.'),
    'check_form_state': ('Assert form state, e.g. expected_state={modified:false,current_pages:[{group:"Pages",page:"Main"}],'
                         'current_element:"Amount"}. All supplied properties must match. Use exact technical names.'),
    'check_objects': ('Assert an object count with find_objects filters. expected_count=0 waits for absence, {min:1} for presence. '
                      'root_key restricts descendants. scope=application omits it.'),
    'check_row_count': ('Count without returning row values. expected_count is an integer or {min,max}. '
                        'conditions=[{column:"Item",text:"Bolt",match:"contains"}]. '
                        'scope=selected/current preserves selection. scope=all can clear it. '
                        'Read actual_count and matched. Partial reads can prove bounds.'),
    'check_rows': ('Assert displayed rows with expected_rows=[{"Displayed title":"Text"}]. equals/contains count duplicates. '
                   'excludes forbids matches. ordered=true uses a subsequence for contains. unavailable for selected or excludes. '
                   'scope=all clears selection.'),
    'check_user_messages': ('Assert window messages, e.g. expected_messages=[{text:"Required",match:"contains"}]. '
                            'equals/contains/excludes count duplicates. Passive wait by default. closed or unreadable is unknown.'),
    'check_window': ('Assert active/open/closed by address, title or form_name. With closed, an address means that exact '
                     'observed instance. selectors mean no matching open window.'),
    'choose_from_drop_list': ('Choose displayed text or a 0-based index in the open drop-down. The value is applied immediately.'),
    'clear_list_search': ('Clear search while keeping list settings. Inspect get_list_search_state. search_field removes only '
                          'its exact direct item (8.3.16+). return_rows=false skips row reads and their selection reset.'),
    'close_user_messages_panel': 'Hide the addressed or active message panel. Reopening can show earlier messages.',
    'close_window': ('Close the addressed or active window and verify disappearance. If window_not_closed, inspect the form '
                     'or answer its dialog before retrying.'),
    'close_windows': ('Close working windows, default all. Stops at modified forms or '
                      'pending input by default. on_modified=discard allows closing. on_pending_input=cancel cancels edits. '
                      'answer_save_dialogs=true needs discard and answers standard No.'),
    'collapse': ('Collapse a form group or table node. Table targets: current, row_column+row_value or fields={column:text}. '
                 'Group commands need 8.3.6+, state 8.3.16+.'),
    'compare_document': ('Compare MXL against baseline_filename. Opt in to notes, drilldowns, drawings, layout, formatting or '
                         'printing in compare. layout and printing apply to the whole file. '
                         'image_mode=stored checks saved image references. matched=null is unknown.'),
    'compare_snapshot': ('Compare snapshot_id with its original live form. Use a new snapshot after reopening. '
                         'table_changes uses saved settings and leaves rows selected.'),
    'compare_snapshots': ('Compare snapshot_id (before) and other_snapshot_id (after) of the same form/generation/scope. '
                          'Page differences by summary/elements/tables/interaction.'),
    'convert_from_navigation_link': ('Extract metadata and UUID from an object e1cib/data URL or an external e1c link.'),
    'convert_to_navigation_link': ('Build a 1C object link from UUID and full metadata name, e.g. Catalog.Partners.'),
    'create': ('Open a new object form like the reference field’s +. Activate that field first and verify the active window.'),
    'create_snapshot': ('Save an in-memory form baseline for compare_snapshot/read_snapshot. Use get_context profiles/properties. '
                        'include_tables reads displayed rows and leaves them selected. Returns snapshot_id.'),
    'delete_rows': ('Delete current or selected rows. a list may mark them. Omit confirm to leave the question open. '
                    'unmark=true reverses supported marks. deleted=null is unverified. selected and unmark need 8.3.6+.'),
    'execute_actions': ('Run existing UI actions on one connection. Steps may use selectors, bind and after_window. '
                        'Stops at refusal. Prior changes remain.'),
    'execute_choice_from_list': ('Choose a modal list item by displayed text or 0-based index. Address its ManagedForm. '
                                 'For field drop-downs use choose_from_drop_list.'),
    'execute_choice_from_menu': ('Run a context-menu path, e.g. index="Print\\nDocuments\\nInvoice", on its owner or root. '
                                 'Native open menus use displayed text or a 0-based index.'),
    'execute_command': ('Open a navigation link or command URL, e.g. e1cib/list/Справочник.Контрагенты. '
                        'For a button, find it and use click.'),
    'expand': ('Expand a form group or table node. subordinates includes child rows. Table targets: current, '
               'row_column+row_value or fields={column:text}. Group commands need 8.3.6+, state 8.3.16+.'),
    'find_objects': ('Find objects by name/title (* and ?), cls or type. root_key defaults to the active window. '
                     'scope=application omits it. visible_only checks actual form/page visibility. Page with next_cursor.'),
    'find_rows': ('Find selectable rows in the current table under its filters/groups. Keeps search and settings. '
                  'All conditions=[{column:"Displayed title",'
                  'text:"value",match:"contains"}] must match. Modes: exact (default), contains, starts_with, ends_with. '
                  'columns projects results. Clears selection, can move cursor, refuses unfinished edits. '
                  'Check complete and matches_truncated.'),
    'find_text': ('Find literal cell text by match=contains/exact, optionally area. Continue with start_address=next_address. '
                  'For MXL use read_mode=export. section=notes/drawings/layout/printing searches notes, captions, group names '
                  'or headers/footers. Continue a section with export_id and offset=next_offset.'),
    'get_active_window': ('Read active window address, title and class. Use get_child_objects for its form. '
                          'client_busy with dialog address can identify an answerable local file dialog.'),
    'get_area_text': 'Read one spreadsheet area. omit area for the current one.',
    'get_child_objects': ('Read one level (parent, children: [...]) with addresses, type and ManagedForm.form_name. '
                          'Omit parent for the last observed or active window. scope=application without parent lists windows.'),
    'get_choice_list': ('Read radio options or the current open choice/drop-down list. Open an input field’s list immediately before reading.'),
    'get_command_interface': ('Read current command tree. all_sections=true switches sections, attempts restoration and enables '
                              'cached section/search. Open command URLs with execute_command.'),
    'get_context_menu': 'Get a context-menu root. Inspect children with get_child_objects.',
    'get_context': ('Discover the active form and its elements. read_profile=structure/availability/interaction_state/field_values/full, '
                    'or request properties. Quick visible overview: availability, visible_only=true, include_commands=false. '
                    'result_mode=changes reads differences. save_as_snapshot saves a fixed state. include_tables can change selection.'),
    'get_document_areas': ('List MXL named areas. Pass source_filename (source_location=client for client paths), artifact_id, '
                           'export_id, or field with an absolute .mxl filename. Page with export_id and next_offset. Use area_name to read.'),
    'get_document_images': ('List MXL image placements and hashes without image bytes. Sources as in get_document_areas. '
                            'image_name filters names/aliases. Page with export_id and next_offset.'),
    'get_current_error': 'Read the session’s last client error or null. details includes causes, module locations and stacks.',
    'get_edit_text': ('Read the current edit buffer. "" is empty and null unavailable. For accepted values use get_data_presentation.'),
    'get_event_log': ('Read the registration log with current permissions and Testpilot processing. Filter times, events, '
                      'comment_contains or levels=["error"] (error/warning/information/note). Explicit sessions need both dates. '
                      'Page with next_cursor.'),
    'get_html': ('Read static markup or presentation=text by field address. Page these with limit, then cursor=next_cursor alone. '
                 'presentation=attachment_names lists images by offset. presentation=attachment needs name.'),
    'get_list_search_state': ('Passively read search text and view-status items (8.3.16+). null means unreadable. '
                              'External additions are candidates. readable channels may be incomplete.'),
    'get_list_settings': ('Read filters/orders or sections=["grouping","conditional_appearance"]. filter_hierarchy adds parent/depth. '
                          'For revision and rule details request conditional_appearance and conditional_details=true. '
                          'rule_index is 0-based.'),
    'get_list_settings_fields': ('List displayed field captions and full paths for the requested kind of settings. '
                                 'Use max_depth/root_path for nested fields. check coverage.'),
    'get_parent': 'Read the parent metadata and address of one element in parent: [...].',
    'get_report_job': ('Read the BSP report’s background job. Address the ManagedForm. Omit job_id to discover it. '
                       'include_job_session adds the active child session. Requires Testpilot processing.'),
    'get_report_settings': ('Read quick report settings by ManagedForm address: names, values, use flags, comparisons. '
                            'include_details=true may open and restore extra editors.'),
    'get_screenshot': ('Capture a local 1C window and popups on Windows or Linux X11/XWayland, preserving focus. '
                       'region=[x,y,width,height] uses original pixels. filename saves PNG as an artifact. '
                       'return_image=false needs filename.'),
    'get_selected_rows': ('Read selected rows as displayed column-title maps. Platform chooses columns and order.'),
    'get_state_presentation': ('Read field state text. For a spreadsheet, structured=true returns visible, additional_show_mode, '
                               'picture_ref and state_status=present/absent/unavailable. Absence alone does not prove report readiness.'),
    'get_user_message_texts': ('Read window messages. open_if_closed=false is passive. wait polls in fractional seconds before '
                               'opening. Default can temporarily open a closed local panel and restore it. Remote needs an open panel.'),
    'get_view_status_item_texts': ('Read ordered view-status item texts. Address an item by exact text. Empty does not establish '
                                  'absence of filters/search.'),
    'goto_next_element': ('Move to the next tab stop by ManagedForm address. May finish pending input. Read the accepted presentation. '
                          'Reference fields can still require selection.'),
    'goto_row': ('Seek from current row, inclusive, no wrap. Use displayed column+value or fields={title:value}. case-sensitive '
                 '* and ? supported. Move off the current row before seeking another match. A miss reaches the directional edge. '
                 'found=null is unknown. toggle_selection without criteria stays on the current row.'),
    'is_enabled': ('Read own availability. effective=true checks visibility, form and ancestors, returning own_enabled and '
                   'reason/blocker or unknown. Check the effect after clicking.'),
    'is_visible': ('Read own visibility. effective=true checks form, pages and ancestors. Visibility alone does not establish '
                   'clickability.'),
    'launch_client': ('Launch and optionally connect using profile, file base, server base with server=true or HTTP(S) URL. '
                      'desktop=isolated on Windows/Linux. wait limits startup. connect=false waits for the port. '
                      'Credentials in arguments/URLs can appear in the process command line.'),
    'open_file': ('Open an absolute path on the 1C client. External EPF needs a verified local client and no queued dialog answers. '
                  'Check opened and verification.'),
    'open_user_messages_panel': ('Open the addressed or active window’s message panel if closed. Requires local client and active '
                                 'window. shared Windows/Linux desktops need foreground focus, macOS needs Accessibility. '
                                 'Check opened and panel_open.'),
    'read_document': ('Read spreadsheet cells/spans. presentation=table structures report rows. Native area needs 8.3.25+. '
                      'read_mode=export reads source_filename/artifact_id or saves a field to an absolute client .mxl filename. '
                      'section=values/notes/drilldowns/drawings/layout/formatting/printing reads saved properties. '
                      'Continue with export_id and start_address=next_address for cells or offset=next_offset for sections.'),
    'read_fields': ('Read fields on one active form without moving focus. Default properties=["text"]. Also '
                    'presentation, edit_text, flags and optional helper properties. effective checks context. TOON groups join by '
                    'zero-based index. For assertions use check_fields.'),
    'read_rows': ('Read positions under current filters/groups. start_row=5,max_rows=3 returns 5–7. Reads afresh, order may vary. '
                  'max_rows=0 counts only. columns uses displayed titles/column_key. details=["columns","hierarchy","row_data"] '
                  '(row_data needs helper. later slices only columns). Clears selection, may move cursor. refuses unfinished edits. '
                  'Check row_count, truncated, details_status.'),
    'record_finish': ('Finish UILOG capture. Return uilog or save to manager path. record_get_result can retrieve the last result.'),
    'record_get_result': ('Retrieve the last UILOG by optional capture_id, or a requested recoverable capture. Omit path to return XML.'),
    'record_start': ('Start UILOG capture in synth (Testpilot actions) or native (including manual input). path saves a draft. '
                     'continue with the same path and keep_steps after replaying needed steps. record_checks preserves assertions.'),
    'run_scenario': ('Replay UILOG from uilog, manager path or capture_id. check_only validates. strict stops at invalid steps/refusals. '
                     'Draft range is inclusive, 1-based. Replay can change data.'),
    'save_baseline': ('Save an approved portable JSON baseline from an active form or snapshot_id. elements selects fields. '
                      'ignore excludes properties. include_tables with table_rules selects rows/columns.'),
    'search': ('Set standard list search, empty clears. Filters remain. Reads stable rows and clears selection. If search_dialog_required, '
               'use search_advanced. External controls can move focus and need a local client.'),
    'search_advanced': ('Submit native Find for exact search_field from get_list_search_fields. Nonempty text. match=exact/contains/starts_with '
                        'or omit if unavailable. Different fields accumulate, same field replaces. return_rows=false skips reads and '
                        'selection reset. Check submitted after a read failure.'),
    'select_rows': ('Replace selection above/below current row. count is the total, null goes to edge. include_current controls '
                    'inclusion of the start. Single selection limits to one. Inspect selection and cursor before retrying.'),
    'select_value': ('Choose exact value or match={displayed column title: exact text} with expected for verification. '
                     'Large chooser: search_in_choice=true with match or value+choice_column. For composite fields use '
                     'get_value_types then data_type and value/match or scalar text. search_text tries autocomplete. '
                     'open_create_if_missing opens an unsaved creation form after proven absence.'),
    'select_values': ('Set a list-valued input/current cell: values=["Exact choice"] or [{match:{"Code":"123"},expected:"Item"}]. '
                      '[{text:"Literal"}] only for string lists. mode=replace/add/remove. replace [] clears. search_in_choice with '
                      'match or value+choice_column uses exact Find (except removal).'),
    'set_cell_text': ('Set current cell by column element name. Empty clears. Finishes and reads back. Resolve row_edit_pending '
                      'before moving. Formatting can make verification inconclusive.'),
    'set_file_dialog_result': ('Prepare the next dialog answer: result=true with filename(s) or result=false to cancel. '
                               'filter_index is 0-based. Queue with set_file_dialog_results.'),
    'set_file_dialog_results': ('Queue FIFO answers=[{result:true,filename:"path",filter_index:0},{result:false}]. '
                                'A filename list chooses several files in one dialog. append=false replaces (8.3.25+).'),
    'set_fields': ('Fill 1–100 fields in order. select takes select_value/select_values arguments. Named fields resolve as they appear. '
                   'skip_unchanged needs confirmed values. Prior edits can remain after a refusal. Save separately.'),
    'set_list_settings': ('Set filters, sorting, grouping or formatting by caption/field_path. filters=[{field,comparison,value}] or '
                          '[{group,conditions}]. comparison=eq/ge/contains etc. Use date for fixed dates, localized value for relative. '
                          'Append by default. replace applies only to supplied sections ([] clears). conditional_updates=[{index,if_match,parameters}] '
                          'uses revision from get_list_settings(sections=["conditional_appearance"],conditional_details=true). '
                          'keep separate from replace/conditional_appearance. Inspect partial edits before retry.'),
    'set_report_settings': ('Fill settings=[{name:"Warehouse",value:"Main"},{name:"Details",enabled:true}] on the active report form. '
                            'Use a logical name or returned control address. Supports text/choice/list/comparison/period. Value enables '
                            'use unless enabled=false. Generate separately. Earlier changes can remain.'),
    'set_row_values': ('Edit one existing row directly in its table. conditions picks a unique row by displayed column titles '
                       '(default current). Fill cells=[{column:"ElementName",text:"…"}] or checked/select. Get element names '
                       'with get_child_objects on the table. Single/multi select. match needs expected. '
                       'Check final_verified=true and results[].value_after (multi: values_after). '
                       'skip_unchanged needs verified values. Partial edits may remain. Save separately.'),
    'start_choosing': ('Open a reference chooser, managing focus and cell editing. CalendarField selects its current date, '
                       'so use goto_date first. Check opened and active window.'),
    'text_within_area_bounds': ('Check if spreadsheet area text fits (false means clipped to #####). Omit area for the current cell.'),
    'wait_for_closing': ('Wait up to timeout for window_title to close. omitted title captures the initially active window.'),
    'write_content_to_file': ('Save a document. filename changes its filename (Save As). Spreadsheet format uses extension or file_format/filter_index. '
                              'verify_file=required checks output. Read save_accepted, file_verified and format_verified.'),
}


def group_description(S, group, acts, pub_group, seen, short, html_screenshot):
    intro = S._GROUP_DOC.get(group, group)
    if group == 'tc_table':
        if 'find_objects' in pub_group:
            address = 'ref' if S._response.REF_MODE == 'id' else 'key/handle'
            intro += f' Find the Table with tc_find(action="find_objects", cls="Table"); use its {address}.'
        if {'find_rows', 'read_rows', 'check_row_count'} <= acts.keys():
            intro += (' check_row_count counts without values (scope=selected for selected rows). '
                      'find_rows preserves search. read_rows reads positions.' if short else
                      ' To check counts without row values, use check_row_count (scope="selected" for selected rows). '
                      'Use find_rows to match existing rows without changing the search, read_rows for a range of positions.')
        if 'set_row_values' in acts:
            intro += ' Edit one identified row with set_row_values and conditions.'
        if acts.keys() & S._row_search.CELL_LIMIT_ACTIONS.keys():
            intro += (' max_cell_chars limits returned text (0/null: full). Check truncated_cells. Matching/counts use original values.'
                      if short else ' ' + S._CELL_LIMIT_NOTE)
    if group == 'tc_field':
        if 'select_value' in acts:
            intro += ' For an exact existing value prefer select_value (search_in_choice=true for a large chooser).'
        if 'select_values' in acts:
            intro += ' For list-valued fields use select_values with replace, add or remove.'
    if group == 'tc_doc' and {'read_document', 'find_text', 'write_content_to_file'} <= acts.keys():
        intro += (' read_document reads report rows. find_text finds cells. write_content_to_file saves.' if short else
                  ' Use read_document for report rows, find_text for matches, and write_content_to_file to save a document.')
    if acts.keys() & _checks.ACTIONS.keys():
        intro += ' ' + (_CHECKS_SHORT if short else _CHECKS_FULL)
    if 'get_html_context' in acts:
        intro += (' Use get_html_context for live HTML. Pass field address and item_ref to HTML actions.' if short else
                  ' Read controls inside an HTMLDocumentField with get_html_context. Pass the field address and the returned '
                  'item_ref to click_html_element or set_html_value. Read back edits with get_html_context.')
        if not short and 'click_html_element' in acts:
            intro += " To select a specific link, use role='link' in get_html_context and click its item_ref."
    if 'wait_html_page' in acts:
        intro += ' Find an embedded document by title or URL with wait_html_page.'
    if 'get_html_diagnostics' in acts:
        intro += ' Use get_html_diagnostics for page errors.'
    notes = ('\n* required. Pass only listed action parameters. Trailing versions are minimum 1C.'
             if short else S._PARAM_NOTE)
    if acts.keys() & S._VERIFY_ACTIONS:
        notes += ('\nok=true means accepted. Verify effects by reading state. target_hidden covers this element only. '
                  'failure_context.complete=false means partial diagnostics.'
                  if short else S._EFFECT_NOTE)

    screenshot_notes = []
    if html_screenshot and 'get_html_screenshot' in pub_group:
        screenshot_notes.append('For an HTMLDocumentField, tc_doc(action="get_html_screenshot") captures its actual bounds.')
    if 'get_artifact_link' in pub_group:
        screenshot_notes.append('On HTTP, pass artifact_id to tc_session(action="get_artifact_link") for download.')
    full_blocks = {}
    short_blocks = {}
    extra_notes = {'get_screenshot': ' '.join(screenshot_notes), 'execute_actions': _WORKFLOW_STEP}
    if 'get_artifact_link' in pub_group:
        extra_notes['write_content_to_file'] = ('For an HTTP download use publish_artifact=true, verify_file=required and an '
                                               'absolute spreadsheet filename. Check artifact_published before using artifact_id.')
    if 'get_html_context' in acts:
        extra_notes['get_html'] = 'For the live page and its controls use get_html_context.'
    if 'add_rows' in acts:
        extra_notes['table_add_row'] = 'Use add_rows to create filled rows.'
    if 'check_row_count' in acts:
        extra_notes['get_selected_rows'] = ('This returns the row values. To verify only the count without retrieving those values, '
                                            'use check_row_count(scope="selected", expected_count=…).')
    if 'find_rows' in acts:
        for action in ('search', 'search_advanced'):
            extra_notes[action] = 'To match rows while keeping current search criteria, use find_rows.'
    if 'delete_view_status_item' in pub_group:
        extra_notes['clear_list_search'] = 'For a separate addition use delete_view_status_item on its address.'
    if 'execute_command' in acts:
        extra_notes['convert_to_navigation_link'] = 'Open the result with execute_command(command=navigation_link).'
    if 'clear_file_dialog_result' in acts:
        extra_notes['set_file_dialog_result'] = 'Use clear_file_dialog_result to remove unused answers.'
        extra_notes['set_file_dialog_results'] = extra_notes['set_file_dialog_result']
    if 'execute_choice_from_menu' in pub_group:
        extra_notes['get_context_menu'] = ('Use execute_choice_from_menu with index="Parent\\nSubmenu\\nCommand" '
                                           'on the owner or spreadsheet menu root for a known exact path.')
        extra_notes['begin_edit_current_area'] = 'Continue a drill-down menu with execute_choice_from_menu.'
    if 'get_current_page' in acts:
        extra_notes['is_visible'] = 'Use get_current_page to identify the displayed page.'
    if 'get_area_text' in acts:
        extra_notes['get_current_area_text'] = 'Prefer get_area_text for new calls.'
    if 'wait_client_ready' in acts:
        extra_notes['list_connections'] = 'Use wait_client_ready to test responsiveness.'
    if 'read_rows' in pub_group:
        extra_notes['create_snapshot'] = 'Use read_rows separately for a table that requires sequential reading.'
    if 'compare_snapshot' in acts:
        extra_notes['compare_snapshots'] = 'Use compare_snapshot to compare a saved state with its live form.'
    for action, handler in sorted(acts.items()):
        extra = extra_notes.get(action, '')
        full_extra = extra + '. ' + _WORKFLOW_EXAMPLE if action == 'execute_actions' and 'check_fields' in pub_group else extra
        full_blocks[action] = S._fmt_action(action, handler, extra=full_extra)
        if short:
            short_text = getattr(handler, '_short_description', None) or _SHORT_ACTION_TEXT.get(action)
            short_blocks[action] = S._fmt_action(action, handler, short=True, extra=extra, description=short_text)
    if 'set_list_settings' in short_blocks:
        short_blocks['set_list_settings'] += ('\n    For complex argument examples, use '
                                              'tc_app(action="describe_action", name="set_list_settings").')
    listed_blocks = short_blocks if short else full_blocks
    description = (intro + S._common_hint(group, acts, pub_group) + notes + '\nActions:\n'
                   + '\n'.join(listed_blocks.values()) + '\n')

    ref_params = [name for name in ('ref', 'root_ref') if name in seen]
    if S._response.REF_MODE == 'id' and ref_params:
        addresses = '/'.join(ref_params)
        description += (f'{addresses} selects the client. Otherwise set connection_id for multiple clients. ' if short else
                        f'{addresses} selects the client; otherwise set connection_id when several clients are connected. ')
        if acts.keys() & S._batches.FIELD_ACTIONS.keys():
            description += ('targets/entries refs also select it. Use one connection. ' if short else
                            'targets/entries references also select it; all must belong to one connection. ')
        if 'check_fields' in acts:
            description += ('checks.ref also selects it. ' if short else 'Nested checks.ref also selects the connection. ')
    elif group == 'tc_session':
        description += ('Set connection_id to name an existing connection. Omit it for launch_client, list_connections and list_profiles. '
                        'For connect, it must belong to the same host and port. ')
    else:
        description += ('Set connection_id for multiple clients. ' if short else
                        'Set connection_id when several clients are connected. ')
    if not short or group == 'tc_session':
        description += 'Use tc_session(action="list_connections").'
    if acts.keys() & _reference_state.DOCUMENT_ACTIONS:
        description += ' ' + _DOCUMENT_SOURCE_NOTE
    if acts.keys() & _navigation_links.ACTIONS:
        description += ' The two navigation link converters are offline: omit connection_id and UI addresses.'
    observed = [action for action in ('click', 'select_value', 'select_values', 'input_text', 'clear', 'set_check', 'set_fields')
                if group == 'tc_field' and action in acts]
    if observed:
        description += '\nFor ' + ', '.join(observed) + ', ' + (_OBSERVE_SHORT if short else _OBSERVE_FULL)
        if not short and 'execute_actions' in pub_group:
            description += ' The same arguments work on execute_actions steps.'
    if S._response.DETAIL == 'compact':
        description += ('\nCompact replies may omit echoes.' if short else
                        '\nSuccess may omit target/connection echoes and shorten window details.')
    if S._response.COMPACT and any(('tc_' + a) in S._response.ADDR_TOOLS for a in acts):
        description += S._response.HINT
    if S._response.REF_MODE == 'id' and (ref_params or any(a in S._refs.OBJECT_SLOTS or a == 'get_active_window' for a in acts)):
        description += ('\nReuse refs unchanged. Re-find expired elements.' if short else
                        ('\nUse returned references unchanged in %s; re-find expired elements.' % '/'.join(ref_params)
                         if ref_params else '\nUse returned references unchanged in actions accepting them; re-find expired elements.'))

    help_blocks = {}
    if short:
        for action, block in full_blocks.items():
            related = []
            if action in _checks.ACTIONS:
                related.append(_CHECKS_FULL)
            if action in observed:
                related.append(_OBSERVE_FULL)
            if action in S._VERIFY_ACTIONS:
                related.append(S._EFFECT_NOTE.strip())
            if action in S._row_search.CELL_LIMIT_ACTIONS:
                related.append(S._CELL_LIMIT_NOTE)
            if S._response.COMPACT and ('tc_' + action) in S._response.ADDR_TOOLS:
                related.append(S._response.HINT.strip())
            if action == 'connect':
                related.append('Use connection_id only to reconnect the same registered host and port.')
            elif action in _reference_state.DOCUMENT_ACTIONS:
                related.append(_DOCUMENT_SOURCE_NOTE)
                if 'resolve_presentation' in inspect.signature(acts[action]).parameters:
                    related.append('resolve_presentation=true on a manager file requires an explicitly selected helper.')
            elif action not in _WITHOUT_CONNECTION_ID:
                address = ('A returned ref selects its connection. '
                           if any(p.name in ('ref', 'root_ref') for p in S._public_parameters(acts[action])) else '')
                related.append(address + 'Set connection_id when needed to choose among several connections.')
            if '*' in block.splitlines()[0]:
                related.append('* marks a required action parameter.')
            help_blocks[action] = '\n'.join([block, *related])
    return description, help_blocks


def group_dispatch(S, group, acts, pub_group, control_limiter, *, short=False, html_screenshot=False):
    params = [inspect.Parameter('action', inspect.Parameter.KEYWORD_ONLY,
                                annotation=typing.Literal[tuple(sorted(acts))]),
              inspect.Parameter('connection_id', inspect.Parameter.KEYWORD_ONLY,
                                default=None, annotation=str)]
    seen = set()
    positions = {}
    for fn in acts.values():
        for p in S._public_parameters(fn):
            if p.name not in seen:
                seen.add(p.name)
                positions[p.name] = len(params)
                params.append(inspect.Parameter(p.name, inspect.Parameter.KEYWORD_ONLY,
                                                default=None, annotation=p.annotation))
            else:
                i = positions[p.name]
                # Preserve integer JSON values when another action accepts fractional
                # values under the same parameter name (for example timeout).
                if {params[i].annotation, p.annotation} == {int, float}:
                    params[i] = params[i].replace(annotation=int | float)
                elif p.name in ('presentation','section') and all(typing.get_origin(a) is typing.Literal
                        for a in (params[i].annotation, p.annotation)):
                    values = dict.fromkeys(typing.get_args(params[i].annotation) + typing.get_args(p.annotation))
                    params[i] = params[i].replace(annotation=typing.Literal[tuple(values)])
    legacy_types={}
    reference_actions={a for a in acts if a in _reference_state.ACTIONS}
    diagnostic_actions=set(acts) & _diag.ACTIONS.keys()
    if set(acts) & _checks.ACTIONS.keys() or reference_actions or diagnostic_actions:
        # The public group schema is a superset; exact selected-action
        # validation for assertions happens before worker admission.
        for prop in positions:
            if prop not in ('timeout','interval','window_title','scope') and not any(
                    p.name==prop for a in reference_actions | diagnostic_actions for p in S._public_parameters(acts[a])):
                continue
            if prop not in positions:
                continue
            i=positions[prop]
            annotations=[p.annotation for fn in acts.values() for p in S._public_parameters(fn) if p.name==prop]
            if len(set(annotations))>1:
                old=[p.annotation for a,fn in acts.items() if a not in _checks.ACTIONS and a not in reference_actions and a not in diagnostic_actions
                     for p in S._public_parameters(fn) if p.name==prop]
                if old:
                    original=old[0]
                    for annotation in old[1:]:
                        if {original,annotation}=={int,float}:original=int|float
                        elif prop=='presentation' and all(typing.get_origin(a) is typing.Literal for a in (original,annotation)):
                            original=typing.Literal[tuple(dict.fromkeys(typing.get_args(original)+typing.get_args(annotation)))]
                    legacy_types[prop]=original
                params[i]=params[i].replace(annotation=typing.Union[tuple(dict.fromkeys(annotations))])
    if group == 'tc_table' and 'output_list' in acts and 'columns' in positions:
        params[positions['columns']] = params[positions['columns']].replace(annotation=S._list_output.Columns)
    desc, action_help = group_description(S, group, acts, pub_group, seen, short, html_screenshot)

    async def dispatch(_acts=acts, _group=group, **kw):
        action = kw.get('action')
        if action == 'describe_action' and action in _acts:
            return S._deliver(_acts[action](kw['name']))
        if action in _diag.ACTIONS and action in _acts:
            import threading
            event=threading.Event()
            try:
                args=_diag.validate(action,kw,S._address_mode())
                with _diag.deadline_for(args['timeout']) as deadline:
                    witness=_diag.capture(S._connection_pool(),args)
                    token=_diag.ADMISSION.set(witness)
                    cancel=_diag.CANCEL.set(event)
                    started=threading.Event()
                    def invoke():
                        started.set()
                        return S._dispatch_action(_acts,_group,kw)
                    with _diag.running(_snapshot_delivery.reader(),event):
                        task=asyncio.create_task(anyio.to_thread.run_sync(invoke,abandon_on_cancel=True))
                        try:
                            done,_=await asyncio.wait({task},timeout=_diag.remaining(deadline))
                            if done or started.is_set():
                                return await task
                            task.cancel()
                            return S._deliver(dict(ok=False,code='connection_busy',error='The diagnostic request expired in the worker queue.'))
                        finally:
                            event.set()
                            if not task.done():task.cancel()
                            _diag.CANCEL.reset(cancel)
                            _diag.ADMISSION.reset(token)
            except (_diag.Failure,S._connections.ConnectionError) as exc:
                return S._deliver(_diag.exception(exc))
        if action in _acts and _reference_state.extended(action,kw):
            C=_reference_state.C
            try:args=_reference_state.validate(action,kw,S._address_mode())
            except C.Failure as exc:return S._deliver(exc.result())
            deadline=time.monotonic()+args.get('io_timeout',args['timeout'])
            token=C.DEADLINE.set(deadline)
            try:
                import threading
                started=threading.Event()
                tx=_snapshot_delivery.CURRENT.get()
                def invoke_reference():
                    started.set()
                    return S._dispatch_action(_acts,_group,kw)
                task=asyncio.create_task(anyio.to_thread.run_sync(invoke_reference,abandon_on_cancel=True))
                try:
                    done,_=await asyncio.wait({task},timeout=max(0,deadline-time.monotonic()))
                    if done:return task.result()
                    if started.is_set():
                        # The worker owns the native deadline and must report
                        # any accepted SaveAs rather than lose its receipt.
                        return await task
                    if tx is not None:tx.closed.set()
                    task.cancel()
                    return S._deliver(dict(ok=False,code='reference_io_timeout',error='The operation expired in the worker queue.'))
                except BaseException:
                    if tx is not None:tx.closed.set()
                    task.cancel()
                    raise
            finally:C.DEADLINE.reset(token)
        if _ui.enhanced(action,kw) and action in _acts and _ui.GROUPS.get(action)==_group:
            try:
                request=_ui.REQUEST.get() or _ui.capture(S._connection_pool(),_ui.prepare(S,action,kw,S._address_mode()))
                remaining=request.queue_deadline-time.monotonic()
                if remaining>0:
                    if action in ('open_file','answer_file_dialog'):
                        from _html_desktop import CANCELLATION, Cancellation
                        import threading
                        cancellation=Cancellation()
                        token=CANCELLATION.set(cancellation)
                        started=threading.Event()
                        task=None
                        try:
                            def operation():
                                started.set()
                                return S._dispatch_action(_acts,_group,kw)
                            with _ui.admitted(request):
                                task=asyncio.create_task(anyio.to_thread.run_sync(operation,abandon_on_cancel=True))
                                done,_=await asyncio.wait({task},timeout=remaining)
                                if done or started.is_set():
                                    return await task
                            return S._deliver(dict(ok=False,code='connection_busy',stage='queue',action_sent=False,
                                                   error='The operation expired waiting for a worker.'))
                        finally:
                            cancellation.cancel()
                            if task is not None and not task.done():
                                task.cancel()
                            CANCELLATION.reset(token)
                    with _ui.admitted(request),anyio.move_on_after(remaining):
                        return await anyio.to_thread.run_sync(functools.partial(S._dispatch_action,_acts,_group,kw))
                return S._deliver(dict(ok=False,code='connection_busy',error='The operation expired waiting for a worker.',stage='queue'))
            except Exception as exc:
                return S._deliver(_ui.result_error(exc))
        if action in _checks.ACTIONS and action in _acts and _checks.ACTIONS[action]==_group:
            invalid=_checks.public_error(action,kw,S._address_mode())
            if invalid is not None:
                return S._deliver(invalid)
            try:
                w=_checks.ADMISSION.get() or _checks.capture(S._connection_pool(),action,kw,S._address_mode())
                remaining=w.queue_deadline-time.monotonic()
                if remaining>0:
                    with _checks.admitted(w),anyio.move_on_after(remaining):
                        return await anyio.to_thread.run_sync(functools.partial(S._dispatch_action,_acts,_group,kw))
                return S._deliver(_checks.refusal('connection_busy','The check expired while waiting for a worker.'))
            except _checks.Failure as exc:
                return S._deliver(exc.result())
        if _group == 'tc_window' and action in _navigation_links.ACTIONS and action in _acts:
            return S._deliver(_navigation_links.dispatch(action, kw))
        if _group == 'tc_table':
            invalid = table_arguments_error(S, kw)
            if invalid is not None:
                return S._deliver(invalid)
        if _row_navigation.multi(action, kw):
            # Bound worker admission, then let Pool.use and the admitted series
            # own execution. A cancelled wait must never abandon a sent move.
            queue_limit = S._connection_pool().wait_timeout
            remaining = _html_dom.queue_budget(_html_dom.DEADLINE.get())
            inherited_limit = remaining is not None and remaining <= queue_limit
            if inherited_limit and remaining <= 0:
                return S._deliver(_row_navigation.expired_queue(action, kw))
            with anyio.move_on_after(remaining if inherited_limit else queue_limit):
                return await anyio.to_thread.run_sync(functools.partial(S._dispatch_action, _acts, _group, kw))
            if inherited_limit:
                return S._deliver(_row_navigation.expired_queue(action, kw))
            return S._deliver(_row_navigation.zero(action, kw, dict(ok=False, code='connection_busy',
                              error='The row navigation expired while waiting for a worker.'), stage='queue'))
        control = _group == 'tc_session' and (kw.get('action') == 'list_connections' or
                  (kw.get('action') == 'disconnect' and kw.get('force') is True))
        with _html_dom.call_deadline(kw.get('action'), kw):
            invoke = functools.partial(S._dispatch_action, _acts, _group, kw)
            limiter = (control_limiter if control else getattr(S.mcp,'_artifact_limiter',None)
                       if kw.get('action')=='get_artifact_link' else None)
            budget = _html_dom.queue_budget(_html_dom.DEADLINE.get())
            if kw.get('action')=='get_artifact_link' and budget is not None:
                budget=min(budget,S._connection_pool().wait_timeout)
            if kw.get('action') == 'wait_client_ready':
                try:
                    witness = _connection_readiness.capture_admission(S._connection_pool(), kw.get('connection_id'))
                except S._connections.ConnectionError as exc:
                    return S._deliver(_connection_readiness.connection_failure(exc))
                with _connection_readiness.admitted(witness):
                    with anyio.move_on_after(_html_dom.queue_budget(_html_dom.DEADLINE.get())):
                        return await anyio.to_thread.run_sync(invoke, limiter=limiter)
                return S._deliver(_connection_readiness.expired_queue())
            if budget is None:
                return await anyio.to_thread.run_sync(invoke, limiter=limiter)
            point = kw.get('action') == 'click_html_point'
            if (point or kw.get('action')=='select_html_file' or
                    kw.get('action')=='get_html_screenshot' and kw.get('filename') is None or
                    _html_dom.expanded_history(kw.get('action'), kw)):
                cancellation = _html_desktop.Cancellation()
                if point and kw.get('request_id') is not None:
                    cancellation.request_id = kw['request_id']
                    cancellation.clicked = None
                    cancellation.stage = 'await_result'
                token = _html_desktop.CANCELLATION.set(cancellation)

                def desktop_action():
                    cancellation.started = True
                    return invoke()

                try:
                    with anyio.move_on_after(budget):
                        return await anyio.to_thread.run_sync(desktop_action, limiter=limiter, abandon_on_cancel=True)
                    cancellation.cancel()
                    result = _html_dom.fail('html_io_timeout', 'The HTML desktop operation expired.',
                                            stage='await_result' if cancellation.started else 'queue')
                    if cancellation.request_id is not None:
                        outcome = {'clicked': cancellation.clicked} if point else {'selected': cancellation.selected}
                        result.update(request_id=cancellation.request_id, **outcome)
                        if cancellation.started:
                            result['stage'] = cancellation.stage
                    elif point:
                        result['clicked'] = False
                    return S._deliver(result)
                finally:
                    cancellation.cancel()
                    _html_desktop.CANCELLATION.reset(token)
            # The limiter wait is cancellable. The worker stays shielded once admitted
            # so a dispatched action can always report its known stage or receipt.
            with anyio.move_on_after(budget):
                return await anyio.to_thread.run_sync(invoke, limiter=limiter)
            return S._deliver(_html_dom.expired_queue())

    dispatch.__signature__ = inspect.Signature(params)
    dispatch._check_legacy_types = legacy_types
    dispatch._published_checks = frozenset(acts.keys() & _checks.ACTIONS.keys())
    dispatch._published_references = frozenset(acts.keys() & (_reference_state.ACTIONS.keys() | {'read_document','find_text'}))
    dispatch._published_ui = frozenset(acts.keys() & _ui.GROUPS.keys())
    dispatch._published_actions = frozenset(acts)
    dispatch._action_help = action_help
    dispatch.__name__ = group
    dispatch.__doc__ = desc
    return dispatch


def set_group_schema(S, tool):
    if S._response.REF_MODE == 'id' or tool.name == 'tc_doc':
        # Reject contradictory key/handle arguments before dispatch.
        model = tool.fn_metadata.arg_model
        model.model_config['extra'] = 'forbid'
        model.model_rebuild(force=True)
        tool.parameters = model.model_json_schema()


def short_html_description(action, parameters, features):
    params = {p.name: p for p in parameters}
    names = params.keys()
    if action == 'get_html_context':
        parts = ['Read live HTML text, controls and values. Filter by text/role. Use item_ref to act. '
                 'Continue with the same field and cursor=next_cursor.']
        if 'selector' in names:
            parts.append('selector is CSS. exact=true matches full text.')
        if 'within' in names:
            parts.append('within scopes to one container.')
        if 'presentation' in names:
            parts.append('presentation=' + '/'.join(typing.get_args(params['presentation'].annotation)) + '.')
        if {'all_matches', 'selector'} <= names:
            parts.append('Use all_matches with presentation=text and selector.')
        if 'attrs' in names:
            attrs = 'attrs=true includes tag/id/name'
            if 'html_item_attrs' in features:
                attrs += ' and test attributes. Use item_ref for one item'
            parts.append(attrs + '.')
        if 'options_for' in names:
            parts.append('options_for=select item_ref reads options. selected_only keeps selected ones.'
                         if 'selected_only' in names else 'options_for reads options by select item_ref.')
        if 'html_file_input' in features:
            parts.append('role=file_input finds pickers. file_selection reads names/sizes by item_ref.'
                         if 'presentation' in names else 'role=file_input finds pickers.')
        if 'save_as_snapshot' in names and 'result_mode' in names:
            parts.append('Save with save_as_snapshot. Compare by snapshot_id.')
        elif {'save_as_snapshot', 'presentation'} <= names:
            parts.append('Save presentation=table with save_as_snapshot. Compare by snapshot_id.')
        if 'result_mode' in names:
            parts.append('result_mode=changes reads differences.')
        if {'presentation', 'areas'} <= names:
            parts.append('Follow root and area cursors.')
        return ' '.join(parts)
    if action == 'wait_html_element':
        modes = '/'.join(typing.get_args(params['state'].annotation))
        parts = [f'Wait for HTML element state={modes}. timeout=0 reads once.']
        if 'selector' in names:
            parts.append('Filter by CSS selector or role/text. exact=true matches full text.')
        else:
            parts.append('Filter by role/text.')
        if 'page_title' in names:
            parts.append('Match page_title/page_url or wait for change from previous_document.')
        if 'expected_value' in names:
            parts.append('expected_value is text, boolean or selected strings, according to state.')
        return ' '.join(parts)
    if action == 'get_html_diagnostics':
        parts = ['Start error capture before the action, then read or stop. check_scripts parses inline scripts.']
        if 'html_console_history' in features:
            parts.append('history reads retained WebKit console on opted-in local Linux/Windows.')
        if 'include_collapsed' in names:
            parts.append('On Windows include_collapsed reads folded groups.')
        if 'html_resource_diagnostics' in features:
            parts.append('Reports skipped external scripts.')
        if 'include_external' in names:
            parts.append('operation=scripts checks syntax. include_external re-reads script resources.')
        return ' '.join(parts)
    if action not in ('click_html_element', 'set_html_value', 'focus_html_element'):
        return None

    parts = [{'click_html_element': 'Click one HTML button/link.',
              'set_html_value': 'Set HTML editor text with value.',
              'focus_html_element': 'Focus and verify one HTML control.'}[action]]
    parts.append('Address the field and item_ref or a unique CSS selector.' if 'selector' in names
                 else 'Address the field and item_ref.')
    if 'within' in names:
        parts.append('Scope a match with within. Use role/text where available.')
    if 'request_id' in names:
        parts.append('After uncertain delivery, query with request_id alone.')
    if 'ready_timeout' in names:
        parts.append('ready_timeout waits before sending once. 0 disables waiting.')
    if 'visible_only' in names and 'selector' in names:
        parts.append('visible_only=true requires one visible CSS match.')
    if 'mode' in names:
        parts.append('mode=mouse sends mouse events.')
    if 'allow_generic' in names:
        parts.append('Custom widgets need selector and allow_generic.')
    if 'validate_form' in names:
        parts.append('validate_form checks HTML constraints before native submit.')
    if 'checked' in names:
        parts.append('Use checked for checkbox/radio (radio requires true). Supply one of value, checked'
                     + (', values.' if 'values' in names else '.'))
    if 'match_by' in names:
        parts.append('match_by=label/value for select options.')
    if 'values' in names:
        parts.append('values replaces a multi-selection. old_text+value replaces one exact fragment.')
    if 'setter' in names:
        parts.append('append/focus are optional. setter=native uses the native setter.')
    if 'after_input' in names:
        parts.append('after_input=' + '/'.join(typing.get_args(params['after_input'].annotation)) +
                     ('. submitter_ref selects the submit button.' if 'submitter_ref' in names else '.'))
    if 'expect' in names:
        parts.append('Verify with expect={element:{selector,state,expected_value}}. expect.transition=changed checks text/value.')
    if 'diagnostics' in names:
        parts.append('diagnostics checks 1C messages/dialogs.')
    return ' '.join(parts)


def supported_html_action(fn, action, features):
    if 'html_context_snapshots' not in features:
        features = set(features) - {'html_item_attrs', 'html_visible_target', 'html_action_ready'}
    details_marker = '\n\nDetails:\n'
    descriptions = {
        'get_html_context': ('Read live text, values and controls. Filter by text or role. Continue with the same field and next_cursor; '
                             'use returned item_ref for actions.' + details_marker +
                             'A page may contain fewer than limit. With cursor only the field and optional timeout are used. '
                             'timeout defaults to 30 seconds, positive up to 3600. TOON flat lists keep their order; '
                             'blank cells mean empty or not applicable.'),
        'wait_html_element': 'Wait for text or role. state=visible waits for appearance, gone for disappearance. timeout=0 checks once.',
        'click_html_element': 'Click a button or link using the HTML field address and item_ref. Retrieve an uncertain result by request_id alone.',
        'set_html_value': 'Pass the HTML field address, item_ref and value to set editor text. Retrieve an uncertain result by request_id alone.',
    }
    hints = {
        'html_console_history': {'get_html_diagnostics': 'operation=history reads WebKit-retained errors from page load on an opted-in local Linux or Windows client.'},
        'html_windows_console_history': {'get_html_diagnostics': 'For Windows history, include_collapsed reads closed console groups.' + details_marker +
                                         'This temporarily opens two inspectors.'},
        'html_resource_diagnostics': {'get_html_diagnostics': 'check_scripts reports skipped external script URLs.'},
        'html_document': {'get_html_context': 'presentation=text retains paragraphs; page gives title, URL and document_id.', 'wait_html_element': 'Wait for page_title/page_url or a change from previous_document.'},
        'html_search': {'get_html_context': 'selector filters by CSS, exact matches full text, attrs=true includes tag/id/name.',
                        'wait_html_element': 'selector filters by CSS. attached/detached check DOM presence. exact matches full text.'},
        'html_action_ready': {a: 'ready_timeout waits for one ready target before acting; 0..3600 seconds, 0 disables it. Never repeats a sent action.' for a in
                              ('click_html_element', 'set_html_value', 'focus_html_element')},
        'html_dom': {a: 'diagnostics=true checks native 1C messages/dialogs after the action.' + details_marker +
                     'Messages may belong to earlier actions. diagnostics_wait=0..60 (default 2; 0 reads once). '
                     'diagnostics_stop_on_unmodified can stop when the form becomes unmodified. With diagnostics=true, '
                     'timeout bounds the whole operation.' for a in
                     ('click_html_element', 'set_html_value')},
        'html_select': {'get_html_context': 'options_for lists options by select item_ref.',
                        'set_html_value': 'Choose a select option with match_by=label/value.'},
        'html_selector_actions': {'click_html_element': 'Address one visible control by item_ref or unique selector. For a custom widget use selector and allow_generic.',
                                  'set_html_value': 'Use item_ref or a unique CSS selector.'},
        'html_typed_controls': {'set_html_value': 'Use checked=true/false for a checkbox, checked=true for a radio.'},
        'html_mouse': {'click_html_element': 'mode=mouse sends down/up/click at its position.'},
        'html_input': {'set_html_value': 'append adds text, focus focuses the editor first, setter=native uses its native setter.'},
        'html_enter': {'set_html_value': 'after_input=enter sends Enter.'},
        'html_submit': {'set_html_value': 'after_input=submit submits the form. Supply submitter_ref when it has several submit buttons.'},
        'html_scoped': {'get_html_context': 'within selects one container; use role=link and text to find a link in it.',
                        'click_html_element': 'Use role/text with within to select a control inside one container.',
                        'set_html_value': 'Use role/text with within to select a control inside one container.'},
        'html_conditions': {'wait_html_element': 'Wait for enabled, checked, text, value, expanded, selected or selection with expected_value.',
                            'wait_html_page': 'Use element to wait for a condition on the identified page.',
                            'click_html_element': 'Use expect={element:{selector,state,expected_value}} to verify the result after one click.',
                            'set_html_value': 'Use expect to verify the result after editing; transition=changed checks for a new value.'},
        'html_editor': {'set_html_value': 'old_text plus value replaces one exact fragment; values sets the entire multiple selection.'},
        'html_validate_form': {'click_html_element': 'validate_form checks HTML constraints before clicking a native submit button.'},
        'html_file_input': {'get_html_context': 'Use role=file_input to list file controls.'},
        'html_context_snapshots': {'get_html_context': 'Read changes with result_mode=changes.' +
            details_marker + 'Changes mode returns full first and compares the same '
            'read criteria afterwards; full restarts it. Follow all root and area cursors until context_complete=true. '
            'item_id and row_key identify records for comparison; use live item_ref for actions.'},
        'html_scripts': {'get_html_diagnostics': 'operation=scripts checks script syntax. include_external makes bounded repeat reads of script resources.'},
        'html_download_text': {'download_html_file': 'On supported clients, use text for a link label, optionally with exact or within.'},
        'html_point_click': {'get_html_screenshot': 'When screenshot_id is present, click_html_point accepts a pixel of this PNG.'},
    }

    @functools.wraps(fn)
    def supported(*args, **kwargs):
        return fn(**supported.__signature__.bind(*args, **kwargs).arguments)

    sig = inspect.signature(fn)
    parameters = []
    for p in sig.parameters.values():
        feature = _html_dom.PARAM_FEATURE.get(p.name)
        if p.name == 'selector' and action in ('click_html_element', 'set_html_value'):
            feature = 'html_selector_actions'
        if p.name in ('role', 'text', 'exact') and action in ('click_html_element', 'set_html_value'):
            feature = 'html_scoped'
        if action == 'download_html_file' and p.name in ('text', 'within', 'exact'):
            feature = 'html_download_text'
        if p.name == 'timeout' and action in ('click_html_element', 'set_html_value'):
            feature = 'html_dom' if 'html_dom' in features else 'html_conditions'
        if p.name == 'timeout' and action == 'focus_html_element':
            feature = 'html_action_ready'
        if p.name == 'timeout' and action == 'get_html_diagnostics':
            feature = 'html_scripts'
        if p.name == 'item_ref' and action == 'get_html_context':
            feature = ('html_item_attrs' if 'html_item_attrs' in features else
                       'html_file_input' if 'html_file_input' in features else 'html_projections')
        if p.name == 'item_ref' and action == 'wait_html_element':
            feature = 'html_conditions'
        if feature and feature not in features:
            continue
        if action == 'get_html_diagnostics' and p.name == 'operation':
            operations = ('start', 'read', 'stop') + (('history',) if 'html_console_history' in features else ())
            operations += ('scripts',) if 'html_scripts' in features else ()
            p = p.replace(annotation=typing.Literal[operations])
        if action == 'get_html_context' and p.name == 'presentation':
            modes = ('text', 'page')
            modes += ('table', 'list', 'markup', 'areas') if 'html_projections' in features else ()
            modes += ('frames',) if 'html_frames' in features else ()
            modes += ('file_selection',) if 'html_file_input' in features else ()
            p = p.replace(annotation=typing.Literal[modes])
        if p.name == 'after_input':
            modes = tuple(v for v in ('enter', 'submit') if 'html_' + v in features)
            if not modes:
                continue
            p = p.replace(annotation=typing.Literal[modes])
        if p.name == 'state':
            states = _html_dom.LEGACY_STATES if 'html_search' in features else ('visible', 'gone')
            states += _html_dom.VALUE_STATES if 'html_conditions' in features else ()
            p = p.replace(annotation=typing.Literal[states])
        if p.name == 'role':
            roles = ('text', 'heading', 'link', 'button', 'textbox')
            if action == 'get_html_context' and 'html_file_input' in features:
                roles += ('file_input',)
            p = p.replace(annotation=typing.Literal[roles + (('combobox',) if 'html_select' in features else ()) + (_html_dom.TYPED_ROLES if 'html_typed_controls' in features else ())])
        parameters.append(p)
    supported.__signature__ = sig.replace(parameters=parameters)
    names = {param.name for param in parameters}
    selected = [descriptions.get(action) or inspect.getdoc(fn)]
    selected.extend(entries[action] for feature, entries in hints.items() if feature in features and action in entries)
    if action == 'get_html_context':
        if {'all_matches', 'selector'} <= names:
            selected.append('Use all_matches with presentation=text and selector.')
        if {'save_as_snapshot', 'snapshot_id'} <= names:
            selected.append('Save with save_as_snapshot and compare by snapshot_id with optional limit and timeout.')
        if {'selected_only', 'options_for'} <= names:
            selected.append('Use selected_only with options_for to read selected options.')
        if 'attrs' in names and 'html_item_attrs' in features:
            selected.append('attrs=true includes present data-testid/data-test/data-qa/data-cy; add item_ref to inspect one item.')
        if 'presentation' in names:
            if 'html_projections' in features:
                selected.append('Use table/list/markup/areas for structured reading; follow root and area cursors.')
            if 'html_frames' in features:
                selected.append('presentation=frames lists iframe containers.')
            if 'html_file_input' in features:
                selected.append('presentation=file_selection reads file names and sizes using item_ref.')
    if 'selector' in names and action in {'get_html_screenshot', 'select_html_file', 'download_html_file'}:
        selected.append('Use selector="canvas" for a chart element.' if action == 'get_html_screenshot'
                        else 'A CSS selector can identify the element instead of item_ref.')
    if {'selector', 'visible_only'} <= names:
        selected.append('visible_only=true with selector requires one visible CSS match.')
    parts = [text.partition(details_marker) for text in selected]
    supported.__doc__ = ' '.join(common for common, _, _ in parts)
    details = ' '.join(extra for _, _, extra in parts if extra)
    if details:
        supported.__doc__ += details_marker + details
    supported._short_description = short_html_description(action, parameters, features)
    return supported


def register(S):
    # Status and forced disconnection must remain reachable even when ordinary
    # workers are all waiting for 1C or for a connection lock.
    control_limiter = anyio.CapacityLimiter(4)
    mcp = S.mcp
    short = mcp.short_descriptions
    mcp._artifact_limiter = anyio.CapacityLimiter(2)
    tv = S._ver_tuple(S._TARGET) if S._TARGET else None
    # сначала отбираем ВСЕ публикуемые действия: и enum, и указатели на общие операции должны
    # строиться от одного и того же набора, иначе описание сошлётся на исключённое действие
    published = {}
    for group, actions in S._ACTIONS.items():
        if group == 'tc_run_compatible_scenario' and not S._call_logging.enabled('TC1C_COMPATIBLE_SCENARIOS', 'false'):
            continue
        if group == 'tc_execute_code' and not S._code_execution.SETTINGS.code:
            continue
        if group == 'tc_execute_query' and not S._code_execution.SETTINGS.query:
            continue
        if group == 'tc_get_metadata' and not S._code_execution.SETTINGS.metadata_enabled:
            continue
        if group in CUSTOM_TOOLS and not S._code_execution.SETTINGS.functions:
            continue
        acts = {a: fn for a, fn in actions.items()
                if not (tv and S._ver_tuple(S.TOOL_MIN_VERSION.get('tc_' + a, '')) > tv
                        and a not in _reference_state.ACTIONS and a not in ('read_document','find_text'))
                and (a not in ('get_screenshot', 'get_html_screenshot', 'click_html_point') or S.SCREENSHOTS)
                and (a != 'get_artifact_link' or getattr(mcp, 'artifact_registry', None) is not None)
                and (a not in S._call_logging.ACTIONS or S.LOGGING)}
        if acts:
            published[group] = acts        # группа без доступных действий не публикуется вовсе
    if short:
        published.setdefault('tc_app', {})['describe_action'] = mcp.describe_action
    pub_group = {a: g for g, acts in published.items() for a in acts}

    @functools.lru_cache(maxsize=8)
    def diagnostic_tool(group, features, html_screenshot=False):
        acts={a:fn for a,fn in published[group].items()
              if a not in _diag.FEATURES or _diag.FEATURES[a] in features}
        tool = Tool.from_function(group_dispatch(S, group, acts, pub_group, control_limiter,
                                                 short=short, html_screenshot=html_screenshot))
        set_group_schema(S,tool)
        return tool
    mcp.diagnostic_tool = diagnostic_tool

    for group, acts in published.items():
        if group in SERVICE_TOOLS:
            action, handler = next(iter(acts.items()))
            params = [inspect.Parameter(p.name, inspect.Parameter.KEYWORD_ONLY,
                        default=p.default, annotation=p.annotation) for p in inspect.signature(handler).parameters.values()]
            params.append(inspect.Parameter('connection_id', inspect.Parameter.KEYWORD_ONLY, default=None, annotation=str))
            async def execute_dispatch(_acts=acts, _group=group, _action=action, **kw):
                return await anyio.to_thread.run_sync(functools.partial(S._dispatch_action, _acts, _group,
                                                       dict(action=_action, **kw)))
            execute_dispatch.__signature__ = inspect.Signature(params)
            execute_dispatch.__name__ = group
            connection_note = '\nSet connection_id when several clients are connected.'
            signature = f'{group}({S._format_parameters(params)})\n'
            full = signature + S._action_description(handler) + connection_note
            execute_dispatch._action_help = {group: full}
            desc = S._action_description(handler, short=True) + connection_note if short else full
            mcp.tool(name=group, description=desc)(execute_dispatch)
            tool = mcp._tool_manager._tools[group]
            tool.fn_metadata.arg_model.model_config['extra'] = 'forbid'
            tool.fn_metadata.arg_model.model_rebuild(force=True)
            tool.parameters = tool.fn_metadata.arg_model.model_json_schema()
            continue
        dispatch = group_dispatch(S, group, acts, pub_group, control_limiter, short=short)
        if group == 'tc_doc':
            ordinary = {a: fn for a, fn in acts.items() if a not in HTML_ACTIONS}
            native = group_dispatch(S, group, ordinary, pub_group, control_limiter, short=short)
            native_tool = Tool.from_function(native)
            set_group_schema(S, native_tool)
            mcp._native_doc = native_tool
            @functools.lru_cache(maxsize=8)
            def document_tool(features, actions=acts):
                if not features:
                    return native_tool
                if features is True:
                    features = frozenset({'html_dom'})
                supported = {a: supported_html_action(fn, a, features) if a in HTML_ACTIONS else fn
                             for a, fn in actions.items() if not _html_dom.ACTION_FEATURE.get(a) or _html_dom.ACTION_FEATURE[a] in features}
                tool = Tool.from_function(group_dispatch(S, 'tc_doc', supported, pub_group, control_limiter, short=short))
                set_group_schema(S, tool)
                return tool
            mcp.document_tool = document_tool
        mcp.tool(name=group, description=dispatch.__doc__)(dispatch)
        set_group_schema(S, mcp._tool_manager._tools[group])


def install(S):
    S.mcp = TestpilotMCP(S, host=os.environ.get('TC1C_HTTP_HOST', '127.0.0.1'),
                   port=int(os.environ.get('TC1C_HTTP_PORT', '6004')),
                   streamable_http_path=os.environ.get('TC1C_HTTP_PATH', '/mcp'))
    _artifact_http.install(S.mcp)
    S._format_result = format_result
    S._register_groups = functools.partial(register, S)
    S._register_groups()
    def main(*, dedicated_process=False):
        transport = os.environ.get('TC1C_TRANSPORT', 'stdio').strip().lower().replace('_', '-')
        try:
            if transport in ('http', 'streamable-http', 'sse'):
                try:
                    S.mcp.prepare_http_auth(dedicated_process=dedicated_process)
                except _http_auth.ConfigError as exc:
                    raise SystemExit(str(exc)) from None
            if getattr(S.mcp,'artifact_registry',None) is not None:
                anyio.run(_artifact_http.serve,S.mcp,transport)
            else:
                S.mcp.run(transport='streamable-http' if transport in ('http', 'streamable-http') else
                          'sse' if transport == 'sse' else 'stdio')
        finally:
            try:
                for connection in list(S._pool.entries.values()):
                    with S._pool.use(connection):
                        client=S._state.get('client')
                        if client is not None:
                            _html_context_snapshots.release_session(S,client)
                        journal = S._state.get('_call_journal')
                        if journal is not None:
                            journal.stop(reason='server_stopped',wait_pdf=False)
            finally:
                S._pool.close()
                S._document_export_store.clear()
                _reference_state.Files.close_global()
                import _pdf_report
                _pdf_report.shutdown()
                if getattr(S.mcp,'artifact_registry',None) is not None:
                    S.mcp.artifact_registry.close()
    S.main = main
