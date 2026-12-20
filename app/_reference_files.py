"""Confirmed test-file revisions under operator configured directories.

No directory listing, arbitrary filesystem service, or implicit remote fallback.
The same Registry quota is used for temporary copies and HTTP artifact storage.
"""
from contextlib import contextmanager,ExitStack
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path,PureWindowsPath,PurePosixPath
import re
import stat
import threading
import time
import uuid

import _artifacts as A
import _reference_common as C
import _export_files as F
import _html_response


_registry_lock=threading.RLock()
_registry=None


def registry(S):
    active=A.current()
    if active is not None:return active
    runtime=S._execution.get()
    global _registry
    with _registry_lock:
        if runtime is None:
            if _registry is None or _registry.closed.is_set():_registry=A.Registry()
            return _registry
        if getattr(runtime,'reference_registry',None) is None:runtime.reference_registry=A.Registry()
        return runtime.reference_registry


def close_global():
    global _registry
    with _registry_lock:
        if _registry is not None:_registry.close();_registry=None


def test_root():
    return Path(os.environ.get('TC1C_TEST_FILES_DIR',str(A.output_root()))).expanduser().absolute().resolve()


def _parts(filename,flavour):
    C.text(filename,'filename')
    if re.search(r'[\x00-\x1f]',filename) or filename.endswith(('/','\\')):
        C.fail('invalid_file_path','Use a regular file inside the configured test directory.')
    cls=PureWindowsPath if flavour=='windows' else PurePosixPath
    # Inspect the caller's original components, before any canonicalization.
    if any(p in ('.','..') for p in re.split(r'[/\\]' if flavour=='windows' else '/',filename)):
        C.fail('invalid_file_path','Parent traversal and dot path components are not allowed.')
    p=cls(filename)
    if flavour=='windows':
        if p.drive and not re.fullmatch(r'[A-Za-z]:',p.drive):C.fail('invalid_file_path','Use an ordinary local drive path.')
        if p.drive and not p.is_absolute():C.fail('invalid_file_path','Drive-relative paths are not allowed.')
        for name in p.parts:
            if name==p.anchor:continue
            if PureWindowsPath(name).is_reserved() or name.endswith((' ','.')) or re.search(r'[<>:"|?*]',name):
                C.fail('invalid_file_path','The path has an invalid Windows component.')
    elif '\\' in filename or ':' in filename:
        C.fail('invalid_file_path','Use a path in the client or manager POSIX filesystem, not a URL.')
    return p


def under_root(filename,root,flavour,*,absolute=False):
    cls=PureWindowsPath if flavour=='windows' else PurePosixPath
    p=_parts(filename,flavour);base=cls(root)
    if not base.is_absolute():C.fail('test_files_root_unavailable','The configured test directory must be absolute.')
    if not p.is_absolute():
        if absolute:C.fail('invalid_file_path','An absolute path on the 1C client is required.')
        if p.anchor:C.fail('invalid_file_path','Ambiguous rooted filename.')
        p=base/p
    try:relative=p.relative_to(base)
    except ValueError:C.fail('file_outside_test_directory','The file is outside the configured test directory.')
    if not relative.parts or any(part.lower() in A.PRIVATE or part.lower().startswith('.testpilot-') for part in relative.parts):
        C.fail('invalid_file_path','The file is in a reserved or private test namespace.')
    return p


def manager_target(S,filename,*,diagnostics=False,missing=False):
    root=A.output_root(S) if diagnostics else test_root()
    p=Path(under_root(filename,str(root),'windows' if os.name=='nt' else 'posix'))
    if A.reserved(p,S,journals=True):C.fail('invalid_file_path','Internal journals and private files are not test inputs.')
    try:A.own_components(root,p,allow_missing=missing)
    except FileNotFoundError:
        if not missing:C.fail('file_unavailable','The test file does not exist.',filename=str(p))
        raise
    return A.Destination(root,p)


@dataclass
class Copy:
    registry:object
    snapshot:object
    name:str
    origin:object=None
    refs:int=1

    @property
    def path(self):return self.snapshot.path
    @property
    def size(self):return self.snapshot.info[2]
    @property
    def sha256(self):return self.snapshot.sha256

    def retain(self):
        with self.registry.lock:
            if self.refs<=0:C.fail('file_unavailable','The confirmed copy is no longer available.')
            self.refs+=1
        return self

    def release(self):
        with self.registry.lock:
            if self.refs<=0:return
            self.refs-=1
            if not self.refs and self.registry._remove_file(self.path):
                self.registry.used-=self.size
                if self.registry.closed.is_set():self.registry.cleanup()

    def __enter__(self):return self
    def __exit__(self,*_):self.release()


def _copy_open(S,stream,stamp,verify,name,origin,deadline):
    reg=registry(S)
    size=stamp[2]
    if size>reg.max_bytes:C.fail('resource_limit','The test file exceeds the temporary artifact storage limit.')
    initial=hashlib.sha256();read=0
    while True:
        C.check(deadline);block=stream.read(A.CHUNK)
        if not block:break
        read+=len(block)
        if read>size:C.fail('file_changed','The test file grew while reading.')
        initial.update(block)
    if read!=size:C.fail('file_changed','The test file changed while reading.')
    verify();digest=initial.hexdigest()
    def write(out,check):
        stream.seek(0);h=hashlib.sha256();n=0
        while True:
            check();C.check(deadline);block=stream.read(A.CHUNK)
            if not block:break
            n+=len(block)
            if n>size:C.fail('file_changed','The test file grew while copying.')
            h.update(block);out.write(block)
        verify()
        if n!=size or h.hexdigest()!=digest:C.fail('file_changed','The test file contents changed while copying.')
    snap=reg._make(write,deadline,owned=True)
    return Copy(reg,snap,name,origin)


def manager_copy(S,filename,deadline):
    return copy_manager_target(S,manager_target(S,filename),deadline)


def copy_manager_target(S,target,deadline):
    """Copy a regular file whose root was selected by the calling test workflow."""
    with A.DirectoryLease(target,create=False) as lease:
        before=A.regular(target.path);stamp=A.stamp(before)
        flags=os.O_RDONLY|getattr(os,'O_BINARY',0)|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0)
        if os.name=='nt':fd=os.open(target.path,flags)
        else:fd=os.open(target.path.name,flags,dir_fd=lease.handles[-1])
        with os.fdopen(fd,'rb') as stream:
            def verify():
                lease.check()
                if not A.matches_open(os.fstat(stream.fileno()),stamp) or A.stamp(A.regular(target.path))!=stamp:
                    C.fail('file_changed','The test file changed during observation.')
            verify()
            return _copy_open(S,stream,stamp,verify,target.path.name,('manager',A.identity(before)),deadline)


def captured_copy(S,path,digest,deadline,*,name=None,origin=None):
    path=Path(path).absolute();before=A.regular(path);reg=registry(S)
    if before.st_size>reg.max_bytes:C.fail('resource_limit','The file exceeds the temporary artifact quota.')
    snap=reg._make(lambda out,check:A.copy_verified(path,A.stamp(before),digest,out.write,check),deadline,owned=True)
    return Copy(reg,snap,name or path.name,origin)


@contextmanager
def capture_budget(S):
    """Charge the transient SaveAs verification copy to the same spool quota.

    Keep room for its immutable retained copy until the temporary capture
    is deleted. Do not evict persistent expected files.
    """
    reg=registry(S)
    with reg.lock:
        reg.cleanup()
        limit=(reg.max_bytes-reg.used)//2
        if limit<1 or reg.closed.is_set():C.fail('resource_limit','No temporary file quota is available.')
        reg.reserve(limit)
    try:yield limit
    finally:
        with reg.lock:
            reg.used-=limit
            if reg.closed.is_set():reg.cleanup()


def artifact_copy(S,artifact_id,deadline,owner=None):
    reg=A.current()
    if reg is None:C.fail('artifact_unavailable','Use an existing local test file or export_id outside HTTP.')
    with reg.lock:
        src=reg.sources.get(artifact_id)
        if src is None or src.kind!='file' or owner is not None and src.owner not in (None,owner):
            C.fail('artifact_unavailable','The confirmed file artifact is unavailable.')
    if not src.building.acquire(timeout=max(0,deadline-time.monotonic())):C.fail('artifact_timeout','The artifact is busy.')
    try:
        with reg.lock:
            if reg.sources.get(artifact_id) is not src:C.fail('artifact_unavailable','The file artifact was removed.')
            info,sha,path,name=src.info,src.sha256,src.path,src.name
        if info is None or sha is None:C.fail('artifact_unavailable','The file artifact is not confirmed.')
        snap=reg._make(lambda out,check:A.copy_verified(path,info,sha,out.write,check),deadline,owned=True)
        return Copy(reg,snap,name,('manager',tuple(info[:2])))
    finally:src.building.release()


def _configured_root(S,c,local):
    trust=S._state.get('_client_files_trust')
    if trust and trust.get('client') is c and _html_response.transport_live(c,trust['origin']):return trust['root']
    if local:return os.environ.get('TC1C_CLIENT_TEST_FILES_DIR')
    return None


def _local(S,c,filename):
    import _screenshots
    try:pid,created=_screenshots.resolve_process(c,deadline=C.DEADLINE.get())
    except _screenshots.CaptureError as exc:
        if exc.code=='screenshot_remote_client':return None
        C.fail('client_file_unavailable','The connected client filesystem could not be identified.',reason=exc.code)
    # Once a local process was identified, policy/namespace failures are
    # terminal, never an invitation to use a weaker remote path.
    if os.name=='nt':flavour='windows'
    else:flavour='posix'
    root=_configured_root(S,c,True)
    proc_root=None
    if os.name!='nt' and os.path.isdir('/proc/'+str(pid)+'/root'):
        import sys
        if sys.platform=='linux':
            proc_root=Path('/proc')/str(pid)/'root'
            same=(A.identity(proc_root.stat())==A.identity(Path('/').stat())
                  and A.identity((proc_root.parent/'ns/mnt').stat())==A.identity(Path('/proc/self/ns/mnt').stat()))
            if not same and not root:C.fail('test_files_root_unavailable','Configure a test directory in the client namespace.')
            if same:proc_root=None
    if not root:root=str(test_root())
    path=under_root(filename,root,flavour,absolute=True)
    # Verify original components before _export_files.resolve_path can
    # canonicalize them. The /proc/PID/root link itself is a process witness.
    if proc_root is not None:
        parent=proc_root
        for component in path.parts[1:]:
            parent=parent/component
            try:info=parent.lstat()
            except FileNotFoundError:break
            if A.reparse(info):C.fail('invalid_file_path','The client path contains a link.')
    else:
        root_path=Path(root).absolute()
        A.own_components(root_path,Path(path),allow_missing=True)
    resolved,namespace,key=F.resolve_path(str(path),pid,created)
    return dict(pid=pid,created=created,root=root,filename=str(path),resolved=resolved,location=(namespace,key),proc_root=proc_root)


@contextmanager
def _namespace_parent(info):
    root=info['proc_root'];parts=PurePosixPath(info['filename']).parts
    fds=[]
    try:
        fds.append(os.open(root,os.O_RDONLY|os.O_DIRECTORY))
        for part in parts[1:-1]:fds.append(os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fds[-1]))
        # The path and every retained parent must still designate the same
        # directories; otherwise a rename could redirect a later SaveAs.
        def verify():
            path=root
            for i,fd in enumerate(fds):
                if i:path=path/parts[i]
                physical=path.stat() if i==0 else path.lstat()
                if i and A.reparse(physical) or A.identity(os.fstat(fd))!=A.identity(physical):
                    C.fail('artifact_path_changed','The client directory namespace changed.')
        verify()
        yield fds[-1],parts[-1],verify
    finally:
        for fd in reversed(fds):os.close(fd)


def local_copy(S,info,deadline):
    if info['proc_root'] is None:
        target=A.Destination(Path(info['root']).absolute(),Path(info['filename']).absolute())
        if A.reserved(target.path,S,journals=True):C.fail('invalid_file_path','The file is in a private namespace.')
        with A.DirectoryLease(target,create=False) as lease:
            before=A.regular(target.path);stamp=A.stamp(before)
            flags=os.O_RDONLY|getattr(os,'O_BINARY',0)|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0)
            fd=os.open(target.path,flags) if os.name=='nt' else os.open(target.path.name,flags,dir_fd=lease.handles[-1])
            with os.fdopen(fd,'rb') as stream:
                def verify():
                    lease.check();_,ns,key=F.resolve_path(info['filename'],info['pid'],info['created'])
                    if (ns,key)!=info['location'] or not A.matches_open(os.fstat(stream.fileno()),stamp) or A.stamp(A.regular(target.path))!=stamp:
                        C.fail('file_changed','The local client file or its namespace changed.')
                verify();return _copy_open(S,stream,stamp,verify,target.path.name,('manager',A.identity(before)),deadline)
    with _namespace_parent(info) as (parent,name,check_parents):
        before=os.stat(name,dir_fd=parent,follow_symlinks=False)
        if A.reparse(before) or not stat.S_ISREG(before.st_mode):C.fail('invalid_file_path','The client file is not regular.')
        stamp=A.stamp(before)
        with os.fdopen(os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=parent),'rb') as stream:
            def verify():
                check_parents()
                _,ns,key=F.resolve_path(info['filename'],info['pid'],info['created'])
                if (ns,key)!=info['location'] or not A.matches_open(os.fstat(stream.fileno()),stamp) or A.stamp(os.stat(name,dir_fd=parent,follow_symlinks=False))!=stamp:
                    C.fail('file_changed','The local client file or its namespace changed.')
            verify();return _copy_open(S,stream,stamp,verify,name,(info['location'][0],A.identity(before)),deadline)


def remote_backend(S,c,filename,deadline,budget,closed):
    import _document_exports as D
    root=_configured_root(S,c,False)
    if not root:C.fail('test_files_root_unavailable','Configure client_files_dir in a trusted connection profile.')
    backend=D.Remote(S,c,filename,deadline,budget,closed)
    trust=S._state.get('_client_files_trust')
    instance=backend.instance.get('html_instance')
    if not trust or not instance or trust.get('helper_instance') not in (None,instance):
        C.fail('client_file_unavailable','The trusted remote helper changed. Reconnect with the configured profile.')
    trust['helper_instance']=instance
    if 'test_file_snapshot' not in backend.instance.get('capabilities',()):
        C.fail('client_file_unavailable','The connected helper cannot read confirmed existing test files.')
    info=backend.call('snapshot_info')
    flavour=info.get('path_flavour')
    if flavour not in ('windows','posix'):C.fail('client_file_unavailable','The remote filesystem type is unavailable.')
    path=under_root(filename,root,flavour,absolute=True)
    backend.options.update(filename=str(path),root=root)
    return backend


def client_copy(S,c,filename,deadline,budget,closed=None):
    info=_local(S,c,filename)
    if info is not None:return local_copy(S,info,deadline)
    backend=remote_backend(S,c,filename,deadline,budget,closed)
    import _document_exports as D
    try:
        with D.location_lock(backend.location,deadline,closed):
            backend.started=True
            response=backend.call('snapshot_prepare')
            size,revision=response.get('size'),response.get('revision')
            if type(size) is not int or not 0<=size<=backend.options['max_bytes'] or type(revision) is not int or revision<1:
                C.fail('client_file_unavailable','The remote file snapshot was not confirmed.')
            reg=registry(S)
            def write(out,check):
                offset=0
                while offset<size:
                    check();length=min(120*1024,size-offset)
                    out.write(backend.chunk(offset,length,size,revision));offset+=length
            snap=reg._make(write,deadline,owned=True)
            if snap.info[2]!=size:
                reg._remove_file(snap.path)
                with reg.lock:reg.used-=snap.info[2]
                C.fail('client_file_unavailable','The remote file snapshot length changed.')
            return Copy(reg,snap,re.split(r'[/\\]',filename)[-1],('remote',backend.location,filename))
    finally:backend.release()


@contextmanager
def live_destination(S,c,filename,deadline,budget,closed=None):
    """New comparison exports never intentionally replace an existing file."""
    info=_local(S,c,filename)
    if info is None:
        backend=remote_backend(S,c,filename,deadline,budget,closed)
        def guard():
            C.check(deadline,closed)
            if backend.call('snapshot_destination').get('exists') is not False:
                C.fail('destination_conflict','Use a new output filename for this comparison.')
        guard();yield guard,'remote';return
    if info['proc_root'] is None:
        target=A.Destination(Path(info['root']).absolute(),Path(info['filename']).absolute())
        if A.reserved(target.path,S,journals=True):C.fail('invalid_file_path','The output is in a private namespace.')
        with A.DirectoryLease(target,create=False) as lease:
            def guard():
                C.check(deadline,closed);lease.check()
                _,ns,key=F.resolve_path(info['filename'],info['pid'],info['created'])
                if (ns,key)!=info['location']:C.fail('destination_conflict','The output namespace changed.')
                try:target.path.lstat()
                except FileNotFoundError:return
                C.fail('destination_conflict','Use a new output filename for this comparison.')
            guard();yield guard,'local'
        return
    with _namespace_parent(info) as (parent,name,check_parents):
        def guard():
            C.check(deadline,closed)
            check_parents()
            _,ns,key=F.resolve_path(info['filename'],info['pid'],info['created'])
            if (ns,key)!=info['location']:C.fail('destination_conflict','The output namespace changed.')
            try:os.stat(name,dir_fd=parent,follow_symlinks=False)
            except FileNotFoundError:return
            C.fail('destination_conflict','Use a new output filename for this comparison.')
        guard();yield guard,'local'


def publish_baseline(S,target,data,overwrite,deadline,*,previous=None):
    """No-replace by default; only an existing validated reference may be replaced."""
    from _document_exports import location_lock
    key=('baseline',os.path.normcase(str(target.path.absolute())))
    with location_lock(key,deadline),A.DirectoryLease(target) as lease:
        revision=None
        if target.path.exists():
            if not overwrite:C.fail('baseline_exists','The baseline already exists; overwrite is explicit.')
            before,digest=A.file_info(target.path,deadline=deadline)
            if previous!=(('manager',A.identity(before)),digest):
                C.fail('baseline_changed','The baseline changed after destination validation.')
            with A.verified_open(target.path,A.stamp(before)) as f:
                from _form_baselines import validate_file
                limit=S._snapshot_storage().memory_bytes
                validate_file(C.json_loads(f.read(limit//4+1),budget=limit))
            revision=(A.stamp(before),digest)
        elif previous is not None:C.fail('baseline_changed','The baseline disappeared after destination validation.')
        C.check(deadline)
        if revision is None:
            info=lease.publish(data,lambda:C.check(deadline))
        else:
            part=A.Destination(target.root,target.path.parent/('.testpilot-'+uuid.uuid4().hex+'.part'))
            with A.DirectoryLease(part,create=False) as temp:
                info=temp.publish(data,lambda:C.check(deadline))
                try:
                    lease.check();now,sha=A.file_info(target.path,deadline=deadline)
                    if (A.stamp(now),sha)!=revision:C.fail('baseline_changed','The baseline changed before replacement.')
                    C.check(deadline)
                    if os.name=='nt':os.replace(part.path,target.path)
                    else:os.replace(part.path.name,target.path.name,src_dir_fd=lease.handles[-1],dst_dir_fd=lease.handles[-1])
                    lease.check();info=A.regular(target.path)
                finally:
                    if part.path.exists():A.remove_confirmed(part.root,part.path,A.stamp(info))
        return dict(saved=True,filename=str(target.path),baseline_sha256=hashlib.sha256(data).hexdigest())


def diagnostics(S,dirname,members,result,deadline):
    if dirname is None:return {}
    # Create a new directory exclusively. Existing directories are not bundles
    # we own, so never remove, overwrite or append into those directories.
    manifest=dict(format='testpilot.comparison-diagnostics',complete=False,files={})
    target=None;directory=None;directory_identity=None;published={};manifest_published=False
    try:
        C.check(deadline)
        target=manager_target(S,dirname,diagnostics=True,missing=True)
        directory=target.path
        with A.DirectoryLease(target) as parent:
            if os.name=='nt':directory.mkdir()
            else:os.mkdir(directory.name,mode=0o700,dir_fd=parent.handles[-1])
            directory_identity=A.identity(directory.lstat())
            def ensure():
                parent.check()
                if A.identity(directory.lstat())!=directory_identity:C.fail('artifact_path_changed','The diagnostic directory changed.')
            used=0;quota=registry(S).max_bytes
            for name,data in [*members.items(),('differences.json',C.encoded(result))]:
                C.check(deadline);ensure()
                # Bounded immutable input copies, not arbitrary original paths.
                if isinstance(data,Copy):
                    if used+data.size>quota:C.fail('resource_limit','The diagnostic bundle exceeds its output budget.')
                    digest=hashlib.sha256();size=data.size
                    def blocks():
                        with A.verified_open(data.path,data.snapshot.info) as f:
                            while block:=f.read(A.CHUNK):
                                C.check(deadline);digest.update(block);yield block
                        if digest.hexdigest()!=data.sha256:C.fail('file_changed','The confirmed input copy changed.')
                    dest=A.Destination(target.root,directory/name)
                    with A.DirectoryLease(dest,create=False) as lease:info=lease.publish_stream(size,blocks(),lambda:(ensure(),C.check(deadline)))
                    sha=data.sha256
                else:
                    size=len(data);sha=hashlib.sha256(data).hexdigest()
                    if used+size>quota:C.fail('resource_limit','The diagnostic bundle exceeds its output budget.')
                    dest=A.Destination(target.root,directory/name)
                    with A.DirectoryLease(dest,create=False) as lease:info=lease.publish(data,lambda:(ensure(),C.check(deadline)))
                published[name]=A.stamp(info)
                used+=size
                if used>quota:C.fail('resource_limit','The diagnostic bundle exceeds its output budget.')
                manifest['files'][name]=dict(size=size,sha256=sha)
            manifest['complete']=not result.get('differences_truncated') and result.get('complete',True)
            manifest['matched']=result.get('matched')
            dest=A.Destination(target.root,directory/'manifest.json')
            with A.DirectoryLease(dest,create=False) as lease:lease.publish(C.encoded(manifest),lambda:(ensure(),C.check(deadline)))
            manifest_published=True
            out=dict(diagnostics_dir=str(directory),diagnostics_complete=manifest['complete'])
            reg=A.current()
            if reg is not None:
                ids=[]
                for n in [*manifest['files'],'manifest.json']:
                    info,sha=A.file_info(directory/n,deadline=deadline);ids.append(reg.register_file(directory/n,info,sha,S._state.get('connection_id')))
                out['diagnostics_artifact_id']=reg.register_bundle(ids,S._state.get('connection_id'))
            return out
    except (OSError,ValueError,RuntimeError) as exc:
        failure=dict(code=getattr(exc,'code','diagnostics_failed'),error=str(exc)[:400])
        out=dict(diagnostics_complete=False,diagnostics_error=failure)
        if directory_identity is not None:
            if manifest_published:
                out['diagnostics_dir']=str(directory)
                return out
            if failure['code']=='operation_cancelled':
                try:
                    with A.DirectoryLease(target,create=False) as parent:
                        parent.check()
                        if A.identity(directory.lstat())==directory_identity:
                            for name,stamp in published.items():
                                A.remove_confirmed(target.root,directory/name,stamp)
                            if A.identity(directory.lstat())==directory_identity:
                                if os.name=='nt':directory.rmdir()
                                else:os.rmdir(directory.name,dir_fd=parent.handles[-1])
                except (OSError,ValueError,RuntimeError):pass
                return out
            try:
                C.check(deadline)
                dest=A.Destination(target.root,directory/'manifest.json')
                with A.DirectoryLease(dest,create=False) as lease:
                    if A.identity(directory.lstat())==directory_identity:
                        manifest.update(complete=False,error=failure,matched=result.get('matched'))
                        lease.publish(C.encoded(manifest),lambda:C.check(deadline))
                        out['diagnostics_dir']=str(directory)
            except (OSError,ValueError,RuntimeError):pass
        return out
