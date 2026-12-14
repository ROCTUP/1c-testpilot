"""Immutable, connection- and reader-owned MXL exports with transactional publication."""
import uuid
import time
import _snapshots
import _snapshot_delivery as delivery


class Store(_snapshots.Store):
    def reserve(self, owner, generation, filename, model, *, source=None,extended=False,view=None):
        tx = delivery.CURRENT.get()
        entry = dict(snapshot_id=('er' if extended else 'e')+uuid.uuid4().hex, owner=owner, generation=generation,
                     reader=delivery.reader(), filename=filename, model=model,
                     size_bytes=model.size_bytes+(1536 if source is not None else 1024)+len(filename)*4,
                     source=source,extended=extended,view=view)
        with self.lock:
            if entry['size_bytes'] > self.memory_bytes:
                raise _snapshots.Failure('export_too_large', 'The export exceeds TC1C_SNAPSHOT_MEMORY_MB.')
            if tx is None:
                self._apply([entry], self._plan([entry]))
            else:
                if (tx.closed.is_set() or tx.store is not None or self.pending_count >= self.limit
                        or self.pending_size+entry['size_bytes'] > self.memory_bytes):
                    raise _snapshots.Failure('export_storage_full', 'The export could not reserve snapshot storage.')
                self._plan([entry])
                tx.store = self
                if tx.closed.is_set():
                    raise _snapshots.Failure('export_delivery_changed', 'The export request was cancelled.')
                self.pending[tx.token] = [entry]
                self.pending_size += entry['size_bytes']
                self.pending_count += 1
            if source is not None:source.retain()
        return entry['snapshot_id']

    @staticmethod
    def _release(entry):
        if entry is not None and entry.get('source') is not None:entry['source'].release()

    def _apply(self,candidates,remove,token=None):
        removed=[self.entries[sid] for sid in remove]
        super()._apply(candidates,remove,token)
        for entry in removed:self._release(entry)

    def cancel(self,token):
        with self.lock:
            entries=list(self.pending.get(token,()))
            super().cancel(token)
            for entry in entries:
                if self.entries.get(entry['snapshot_id']) is not entry:self._release(entry)

    def clear(self):
        with self.lock:
            for entry in self.entries.values():self._release(entry)
            for token in list(self.pending):self.cancel(token)
            super().clear()

    def describe(self,eid):
        with self.lock:
            entry=self.entries.get(eid)
            if entry is None or entry['reader']!=delivery.reader():
                raise _snapshots.Failure('export_unavailable','The export is unavailable for this reader.')
            return {k:entry.get(k) for k in ('owner','generation','extended','view')}

    def acquire(self,eid,owner,generation):
        with self.lock:
            entry=self.entries.get(eid)
            if entry is None or entry['reader']!=delivery.reader() or entry['owner']!=owner or entry['generation']!=generation:
                raise _snapshots.Failure('export_unavailable','The export is unavailable for this connection or reader.')
            if entry.get('source') is None:
                raise _snapshots.Failure('export_source_unavailable','The original file was not retained. Use a saved MXL or create a new export.')
            entry['source'].retain()
            self.entries.move_to_end(eid)
            return dict(entry)

    def get_export(self, eid, owner, generation):
        with self.lock:
            entry = self.entries.get(eid)
            if (entry is None or entry['generation'] != generation or entry['owner'] != owner
                    or entry['reader'] != delivery.reader()):
                raise _snapshots.Failure('export_unavailable', 'The export is unavailable for this connection or reader. Create a new export.')
            self.entries.move_to_end(eid)
            return entry['filename'], entry['model']

    def drop(self, predicate):
        with self.lock:
            for eid, entry in list(self.entries.items()):
                if predicate(entry):
                    self.size -= self.entries.pop(eid)['size_bytes']
                    self._release(entry)
            for token, pending in list(self.pending.items()):
                if any(predicate(entry) for entry in pending):
                    self.cancel(token)

    def drop_owner(self, owner):
        if owner is not None:
            self.drop(lambda entry: entry['owner'] == owner)

    def drop_reader(self, reader):
        self.drop(lambda entry: entry['reader'] == reader)

    def commit(self, token, owner, generation, *, reader_id=None, **options):
        with self.lock:
            pending = self.pending.get(token, [])
            baseline = options.get('baseline_id')
            if baseline is not None:
                entry = self.entries.get(baseline)
                closed = options.get('closed')
                if (not entry or pending or options.get('require_candidates') or closed is not None and closed.is_set()
                        or entry['reader'] != reader_id or entry['owner'] != owner or entry['generation'] != generation):
                    return False
                self.entries.move_to_end(baseline)
                return True
            if any(entry['reader'] != reader_id for entry in pending):
                self.cancel(token)
                return False
            return super().commit(token, owner, generation, reader_id=reader_id, **options)


def read(S, c, key, handle, start_address, max_cells, area, filename, export_id, timeout):
    import _document_exports as D
    import _mxl_reader as M
    import _list_ui as U
    import _field_batches as B
    import _connections
    import _html_response

    base = dict(ok=False, read_mode='export', rows=[], complete=False, next_address=None,
                scanned_cells=0, nonempty_cells=0)
    owner, generation, _ = _snapshots.identity(S)
    storage = S._document_export_storage()
    receipt = {}
    tx = delivery.CURRENT.get()
    closed = tx.closed if tx is not None else None
    try:
        M.check(None, closed)
        if not _connections.client_connected(c):
            raise _snapshots.Failure('export_unavailable', 'The export connection is closed.')
        origin = _html_response.transport_stamp(c)
        if export_id is not None:
            # Historical content does not share the native response queue.
            deadline = time.monotonic()+timeout
            old = getattr(c,'_io_deadline',None)
            if old is not None:
                deadline = min(deadline,old)
            filename, model = storage.get_export(export_id, owner, generation)
            page = model.page(start_address, max_cells, area, deadline, closed)
            if tx is not None:
                tx.kind = 'export'
                tx.export_transport = origin
                tx.watch_baseline(storage, export_id)
            return dict(page, read_mode='export', filename=filename, export_id=export_id)
        with U.budget(S, c, timeout):
            deadline = c._io_deadline
            if not all(S._guid_available(c, guid) for guid in (
                    S.G.GET_DOC_AREA_VERTICAL_SIZE, S.G.GET_DOC_AREA_HORIZONTAL_SIZE)):
                return dict(base, code='unsupported_platform_version',
                            error='Export reading requires document dimensions (1C 8.3.13 or newer).',
                            save_accepted=False)
            window, target = D.safe_ui(S, c, key, handle)
            height, width = S._document_bounds(c, key, handle)
            M.bounds(area, start_address, max_cells, height, width)
            M.check(deadline, closed)
            with D.capture_save(S, c, key, handle, filename, 'mxl', None, True, 'required',
                                min(timeout, max(.001, deadline-time.monotonic())),
                                retain_lease=True, closed=closed) as (saved, capture):
                receipt = {k: v for k,v in saved.items() if k not in ('target', 'ok')}
                if tx is not None:
                    tx.kind = 'export'
                    tx.save_receipt = dict(receipt, read_mode='export')
                    tx.export_transport = origin
                if (not saved.get('ok') or capture is None or saved.get('save_accepted') is not True
                        or saved.get('file_verified') is not True or saved.get('format_verified') is not True):
                    return dict(base, **receipt)
                try:
                    draft = M.read_draft(capture.path, deadline, storage.memory_bytes, closed)
                    if (draft.height, draft.width) != (height, width):
                        return dict(base, **receipt, code='document_changed',
                                    error='The exported data dimensions differ from the confirmed source document.')
                    if not _html_response.transport_live(c, origin):
                        raise _snapshots.Failure('export_unavailable', 'The export connection changed during reading.')
                    values = capture.resolve(draft) if draft.pending else None
                    model = draft.finish(values, deadline, storage.memory_bytes, closed)
                except M.Invalid as exc:
                    return dict(base, **{**receipt, 'format_verified': False, 'code': 'export_format_unverified',
                                        'error': str(exc)})
                except (M.Unsupported, MemoryError) as exc:
                    # The file was successfully saved. A fallback is a new,
                    # explicitly native read of the very same live field.
                    reason = ('mxl_presentation_unavailable' if isinstance(exc, M.PresentationUnavailable)
                              else 'mxl_layout_unsupported')
                    capture.release()
                    M.check(deadline, closed)
                    if area is not None and not S._guid_available(c, S.G.INCLUDED_IN_MERGED_AREA):
                        return dict(base, **receipt, code='unsupported_platform_version', fallback_reason=reason,
                                    error='Native area reading requires 1C platform 8.3.25 or newer to identify intersecting merged cells.')
                    try:
                        U.check(c)
                        if (not _html_response.transport_live(c, origin) or vars(c).get('_service_pending')):
                            raise ValueError('The source connection or helper state is unavailable.')
                        S._cell_window(c, window)
                        _, now = D.safe_ui(S, c, key, handle)
                        if not U.same(now, target) or S._document_bounds(c,key,handle) != (height,width):
                            raise ValueError('The source document changed.')
                        M.check(deadline, closed)
                        result = S._read_document_native(c, key, handle,start_address,max_cells,area,closed=closed)
                        M.check(deadline, closed)
                        return dict(result, **receipt, read_mode='native', fallback_reason=reason)
                    except (M.Cancelled, TimeoutError):
                        raise
                    except Exception as failure:
                        return dict(base, **receipt, code=reason, error=f'{exc} Native fallback is unavailable: {failure}')
                capture.release()
                M.check(deadline, closed)
                if not _html_response.transport_live(c, origin):
                    raise _snapshots.Failure('export_unavailable', 'The export connection closed during reading.')
                page = model.page(start_address, max_cells, area, deadline, closed)
                M.check(deadline, closed)
                # Retaining the exact confirmed MXL is optional for the old
                # text-only read contract. Never re-open the user's filename.
                source=None;retention_reason=None
                try:
                    from _reference_files import captured_copy
                    digest=capture.verified_digest
                    if digest:source=captured_copy(S,capture.path,digest,deadline,name=filename.rsplit('\\',1)[-1].rsplit('/',1)[-1])
                except Exception as exc:
                    source=None;retention_reason=getattr(exc,'code','source_copy_unavailable')
                try:
                    try:eid = storage.reserve(owner, generation, filename, model,source=source)
                    except _snapshots.Failure as exc:
                        if source is None:raise
                        source.release();source=None;retention_reason=exc.code
                        eid=storage.reserve(owner,generation,filename,model)
                finally:
                    if source is not None:source.release()
                retained=source is not None
                result=dict(page, **receipt, read_mode='export', export_id=eid,source_retained=retained)
                if not retained:result['source_retention_reason']=retention_reason or 'source_proof_unavailable'
                return result
    except Exception as exc:
        error = B.error(exc)
        if isinstance(exc, _snapshots.Failure):
            error = dict(code=exc.code,error=str(exc),**exc.details)
        elif isinstance(exc, D.F.Unavailable):
            error = exc.result()
        elif isinstance(exc, TimeoutError):
            error = dict(code='export_timeout', error=str(exc))
        elif isinstance(exc, M.Cancelled):
            error = dict(code='export_delivery_changed', error=str(exc))
        return dict(base, **{**receipt, **error, 'ok': False})
