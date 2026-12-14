"""Explicit local output files and bounded, immutable HTTP delivery of produced artifacts.

The HTTP catalog accepts producer receipts, not caller-supplied read paths.  It is
independent of the native connection pool and never invokes the test client.
"""
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import math
import mimetypes
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import stat
import tempfile
import threading
import time
from urllib.parse import urlsplit
import zipfile


CURRENT = ContextVar('testpilot_artifact_delivery', default=None)
PRIVATE = frozenset({'.http-cache', '.pdf-scratch'})
GEOMETRY_ACTIONS = frozenset({'get_window_geometry', 'set_window_geometry'})
CHUNK = 256 * 1024


class ArtifactError(RuntimeError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code, self.details = code, details

    def result(self):
        return dict(ok=False, code=self.code, error=str(self), **self.details)


def fail(code, message, **details):
    raise ArtifactError(code, message, **details)


def enabled():
    return os.environ.get('TC1C_HTTP_ARTIFACTS', 'true').strip().lower() not in ('0','false','no','off')


def http_transport():
    return os.environ.get('TC1C_TRANSPORT', 'stdio').strip().lower().replace('_','-') in ('http','streamable-http','sse')


def positive_setting(name, default):
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        raise ValueError(f'{name} must be a positive integer.') from None
    if value <= 0:
        raise ValueError(f'{name} must be a positive integer.')
    return value


def output_root(runtime=None):
    execution=getattr(runtime,'_execution',None)
    context = execution.get() if execution is not None else None
    if context is not None and getattr(context,'artifacts',None) is not None:
        return Path(context.artifacts).absolute().resolve()
    return Path(os.environ.get('TC1C_ARTIFACT_DIR', 'artifacts')).expanduser().absolute().resolve()


def log_roots(runtime=None):
    roots = {Path(os.environ.get('TC1C_LOG_DIR', 'logs')).expanduser().absolute().resolve()}
    if runtime is not None:
        store = getattr(runtime,'_journal_store',lambda:None)()
        if store is not None:
            roots.add(store.root.resolve())
        execution=getattr(runtime,'_execution',None)
        context = execution.get() if execution is not None else None
        if context is not None and getattr(context,'artifacts',None) is not None:
            roots.add(Path(context.artifacts).resolve())
    return roots


def reserved(path, runtime=None, *, journals=False):
    """Protect new private namespaces even from existing explicit file writers."""
    p = Path(path).absolute()
    candidates = {p, p.resolve()}
    roots = log_roots(runtime) | {output_root(runtime), output_root()}
    for candidate in candidates:
        for root in roots:
            try:
                parts = candidate.relative_to(root).parts
            except ValueError:
                continue
            if not parts:
                continue
            first = parts[0].lower()
            if first in PRIVATE:
                return True
            if journals and root in log_roots(runtime) and (first.startswith('session-') or first == 'allure-results'):
                return True
    return False


def check_private_destination(path, runtime=None):
    try:
        blocked = reserved(path, runtime)
    except (OSError, ValueError, RuntimeError):
        blocked = True
    if blocked:
        fail('invalid_artifact_filename', 'The destination is reserved for internal Testpilot files.')


def reparse(s):
    return stat.S_ISLNK(s.st_mode) or bool(getattr(s, 'st_file_attributes', 0) & 0x400)


def identity(s):
    return (s.st_dev, s.st_ino)


def stamp(s):
    return (*identity(s), s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def matches_open(info, expected):
    # Python's Windows fstat and lstat can report different ctime semantics
    # for the same NTFS file (last change versus creation time). Verify the
    # full path stamp separately; compare handle identity, size and mtime.
    length=4 if os.name=='nt' else 5
    return stamp(info)[:length]==tuple(expected)[:length]


def regular(path):
    s = Path(path).lstat()
    if reparse(s) or not stat.S_ISREG(s.st_mode):
        fail('artifact_changed', 'The artifact is not the confirmed regular file.')
    return s


def own_components(root, path, *, allow_missing=False):
    """Reject untrusted links below an operator-resolved root."""
    p = Path(root)
    for component in Path(path).relative_to(p).parts:
        p = p / component
        try:
            info = p.lstat()
        except FileNotFoundError:
            if allow_missing:
                return
            raise
        if reparse(info):
            fail('artifact_path_changed', 'An artifact path contains a link or reparse point.')


@dataclass(frozen=True)
class Destination:
    root: Path
    path: Path


def destination(runtime, filename, return_image):
    if type(return_image) is not bool:
        fail('invalid_arguments', 'return_image must be a boolean.')
    if filename is None:
        if not return_image:
            fail('invalid_arguments', 'return_image=false requires filename for a saved PNG.')
        return None
    if (not isinstance(filename, str) or not filename or len(filename) > 4096 or
            re.search(r'[\x00-\x1f]', filename) or filename.endswith(('/', '\\'))):
        fail('invalid_artifact_filename', 'Use a nonempty PNG filename inside the artifact directory.')
    try:
        raw = Path(filename)
        # Reject ambiguous Windows components on either platform; ordinary Unicode is fine.
        parts = PureWindowsPath(filename).parts
        windows=PureWindowsPath(filename)
        if any(p in ('..', '.') or (':' in p and not (p==windows.anchor and windows.is_absolute()
                   and re.fullmatch(r'[A-Za-z]:',windows.drive))) for p in parts) or '..' in raw.parts:
            fail('invalid_artifact_filename', 'Artifact filenames must not contain parent traversal or alternate streams.')
        if any(PureWindowsPath(p).is_reserved() or p.endswith((' ', '.')) or re.search(r'[<>"|?*]',p)
               for p in raw.parts if p != raw.anchor):
            fail('invalid_artifact_filename', 'The artifact filename contains an invalid path component.')
        if raw.suffix.lower() != '.png' or (os.name != 'nt' and ('\\' in filename or ':' in filename)):
            fail('invalid_artifact_filename', 'Use a .png file path on the Testpilot computer.')
        if os.name == 'nt' and raw.drive and not re.fullmatch(r'[A-Za-z]:',raw.drive):
            fail('invalid_artifact_filename', 'Use a local drive, not UNC or device paths.')
        root = output_root(runtime)
        path = raw if raw.is_absolute() else root / raw
        path = path.absolute()
        path.relative_to(root)
        own_components(root, path, allow_missing=True)
        if reserved(path, runtime, journals=True):
            fail('invalid_artifact_filename', 'The destination is reserved for internal Testpilot files.')
        if path.exists():
            fail('artifact_exists', 'The PNG destination already exists; choose another filename.')
        return Destination(root, path)
    except ArtifactError:
        raise
    except (OSError, ValueError, RuntimeError):
        fail('invalid_artifact_filename', 'Use a valid PNG path inside the configured artifact directory.')


class DirectoryLease:
    """Pin each ancestor during a no-replace publish; detect external POSIX moves."""
    def __init__(self, target, *, create=True):
        self.target = target
        self.create = create
        self.handles = []
        self.ancestors = []

    def __enter__(self):
        try:
            if self.create:
                self.target.root.mkdir(parents=True, exist_ok=True)
            root = self.target.root
            current = root
            self._open(current)
            for name in self.target.path.parent.relative_to(root).parts:
                current = current / name
                if self.create and os.name == 'nt':
                    current.mkdir(exist_ok=True)
                elif self.create:
                    try:
                        os.mkdir(name, mode=0o700, dir_fd=self.handles[-1])
                    except FileExistsError:
                        pass
                self._open(current, name)
            self.check()
            return self
        except BaseException:
            self.__exit__()
            raise

    def _open(self, path, name=None):
        if os.name == 'nt':
            import win32file
            # No sharing for delete: the pinned ancestors cannot be renamed out
            # from under the writer. Reject existing junctions/reparse points.
            before = path.lstat()
            if reparse(before) or not stat.S_ISDIR(before.st_mode):
                fail('artifact_path_changed', 'The destination directory changed.')
            h = win32file.CreateFile(str(path), 0x80, 1 | 2, None, 3, 0x02000000 | 0x00200000, None)
            self.handles.append(h)
            after = path.lstat()
            if identity(after) != identity(before) or reparse(after):
                fail('artifact_path_changed', 'The destination directory changed.')
            self.ancestors.append((path, identity(after)))
        else:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            fd = os.open(path if name is None else name, flags,
                         **({} if name is None else {'dir_fd': self.handles[-1]}))
            self.handles.append(fd)
            self.ancestors.append((path, identity(os.fstat(fd))))

    def check(self):
        for p, expected in self.ancestors:
            try:
                s = p.lstat()
                if reparse(s) or not stat.S_ISDIR(s.st_mode) or identity(s) != expected:
                    raise OSError('path changed')
            except OSError:
                fail('artifact_path_changed', 'The artifact directory moved or changed during saving.')
        if self.target.path.parent.resolve() != self.target.path.parent:
            fail('artifact_path_changed', 'The artifact directory changed during saving.')

    def __exit__(self, *_):
        for h in reversed(self.handles):
            try:
                if os.name == 'nt':
                    h.Close()
                else:
                    os.close(h)
            except OSError:pass
        self.handles.clear()

    @contextmanager
    def append_stream(self, expected=None):
        self.check()
        path=self.target.path
        if os.name=='nt':
            stream=path.open('ab' if expected is not None else 'xb')
        else:
            flags=os.O_WRONLY|os.O_NOFOLLOW
            flags|=os.O_APPEND if expected is not None else os.O_CREAT|os.O_EXCL
            stream=os.fdopen(os.open(path.name,flags,0o600,dir_fd=self.handles[-1]),'ab')
        with stream:
            if expected is not None and not matches_open(os.fstat(stream.fileno()),expected):
                fail('artifact_changed','The journal member changed.')
            yield stream

    def publish(self, data, check=lambda: None):
        return self.publish_stream(len(data),(data[offset:offset+CHUNK] for offset in range(0,len(data),CHUNK)),check)

    def publish_stream(self, size, blocks, check=lambda: None):
        name = self.target.path.name
        part = '.testpilot-' + secrets.token_hex(16) + '.part'
        tmp = self.target.path.parent / part
        committed = False
        created = None
        fd = self.handles[-1] if os.name != 'nt' else None
        try:
            check(); self.check()
            if fd is None:
                stream = tmp.open('xb')
            else:
                stream = os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                          0o600, dir_fd=fd), 'wb')
            with stream:
                created = identity(os.fstat(stream.fileno()))
                written_size=0
                for block in blocks:
                    check()
                    written_size+=len(block)
                    if written_size>size:
                        raise OSError('The file grew during publication')
                    if stream.write(block) != len(block):
                        raise OSError('Incomplete file write')
                if written_size!=size:
                    raise OSError('The file length changed during publication')
                stream.flush()
            written=(tmp.lstat() if fd is None else os.stat(part,dir_fd=fd,follow_symlinks=False))
            if identity(written)!=created or written.st_size!=size:
                fail('artifact_path_changed','The temporary PNG changed before publication.')
            check(); self.check()
            if fd is None:
                os.rename(tmp,self.target.path)  # Windows rename does not replace.
                committed = True
            else:
                os.link(part,name,src_dir_fd=fd,dst_dir_fd=fd,follow_symlinks=False)
                committed = True
                # Remove the second link before measuring the final stamp
                # (ctime changes). Keep it inside the rollback boundary.
                linked=os.stat(part,dir_fd=fd,follow_symlinks=False)
                if identity(linked)!=created or not remove_confirmed_at(fd,part,stamp(linked)):
                    fail('screenshot_save_failed','The temporary publication link could not be removed.',
                         partial_cleanup_failed=True)
            self.check()
            saved = regular(self.target.path)
            if identity(saved) != created or saved.st_size != size:
                fail('artifact_path_changed', 'The published PNG could not be confirmed.')
            return saved
        except BaseException as exc:
            if not committed and isinstance(exc,FileExistsError):
                fail('artifact_exists','The PNG destination already exists; choose another filename.')
            if committed:
                cleaned=False
                try:
                    s = (self.target.path.lstat() if fd is None else os.stat(name,dir_fd=fd,follow_symlinks=False))
                    if identity(s)==created and stamp(s)[:4]==stamp(written)[:4]:
                        cleaned=(remove_confirmed(self.target.root,self.target.path,stamp(s)) if fd is None
                                 else remove_confirmed_at(fd,name,stamp(s)))
                except FileNotFoundError:
                    cleaned=True
                except OSError:
                    pass
                if not cleaned:
                    raise ArtifactError('screenshot_save_failed','The PNG publication could not be confirmed.',
                                        file_saved=None,partial_cleanup_failed=True) from exc
            raise
        finally:
            if created is not None:
                try:
                    s = tmp.lstat() if fd is None else os.stat(part,dir_fd=fd,follow_symlinks=False)
                    if identity(s) == created:
                        removed=(remove_confirmed(self.target.root,tmp,stamp(s)) if fd is None
                                 else remove_confirmed_at(fd,part,stamp(s)))
                        if not removed:
                            raise OSError('Temporary file could not be removed')
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    # The temporary name is ours; a cleanup failure must not
                    # disguise a final name that was already confirmed.
                    if not committed:
                        raise ArtifactError('screenshot_save_failed','A temporary PNG could not be removed.',
                                            file_saved=False,partial_cleanup_failed=True) from exc


def save_png(target,data,check=lambda:None):
    try:
        check()
        with DirectoryLease(target) as lease:
            info = lease.publish(data,check)
    except ArtifactError:
        raise
    except (OSError, RuntimeError, ValueError):
        fail('screenshot_save_failed','Could not save the PNG in the artifact directory.')
    return dict(path=str(target.path), filename=target.path.name, size=info.st_size,
                sha256=hashlib.sha256(data).hexdigest(), file_saved=True), info


def remove_confirmed_at(fd,name,expected,check=lambda:None):
    """Remove a verified inode through an already pinned POSIX directory."""
    try:
        before=os.stat(name,dir_fd=fd,follow_symlinks=False)
        if reparse(before) or not stat.S_ISREG(before.st_mode) or stamp(before)!=tuple(expected):
            return False
        quarantine='.retire-'+secrets.token_hex(16)+'.part'
        check()
        os.rename(name,quarantine,src_dir_fd=fd,dst_dir_fd=fd)
        removed=False
        try:
            moved=os.stat(quarantine,dir_fd=fd,follow_symlinks=False)
            check()
            if reparse(moved) or not stat.S_ISREG(moved.st_mode) or stamp(moved)[:4]!=tuple(expected)[:4]:
                return False
            os.unlink(quarantine,dir_fd=fd)
            removed=True
            return True
        finally:
            if not removed:
                try:
                    os.link(quarantine,name,src_dir_fd=fd,dst_dir_fd=fd,follow_symlinks=False)
                    os.unlink(quarantine,dir_fd=fd)
                except OSError:
                    # Preserve a concurrent replacement rather than unlink it.
                    pass
    except (OSError,RuntimeError,ValueError):
        return False


def remove_confirmed(root,path,expected):
    """Remove an exact owned file, not a concurrent replacement at its name."""
    try:
        path=Path(path)
        with DirectoryLease(Destination(Path(root),path),create=False) as lease:
            if stamp(regular(path))!=tuple(expected):return False
            if os.name=='nt':
                import ctypes
                from ctypes import wintypes
                import win32file
                # The handle denies concurrent rename/delete. Mark that opened
                # file for deletion, not whatever later occupies its path.
                handle=win32file.CreateFile(str(path),0x10000|0x80,1|2,None,3,0x00200000,None)
                try:
                    lease.check()
                    if stamp(regular(path))!=tuple(expected):return False
                    api=ctypes.WinDLL('kernel32',use_last_error=True).SetFileInformationByHandle
                    api.argtypes=[wintypes.HANDLE,ctypes.c_int,ctypes.c_void_p,wintypes.DWORD]
                    api.restype=wintypes.BOOL
                    delete=ctypes.c_ubyte(1)
                    return bool(api(int(handle),4,ctypes.byref(delete),ctypes.sizeof(delete)))
                finally:handle.Close()
            # Rename on the pinned directory, verify the renamed inode before
            # unlinking. A replacement is never discarded, even if it raced
            # with the last stat immediately before the rename.
            return remove_confirmed_at(lease.handles[-1],path.name,expected,lease.check)
    except (OSError,RuntimeError,ValueError):
        return False


def check_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        fail('artifact_timeout','The artifact operation exceeded its deadline.')


def file_info(path, *, deadline=None):
    """Fingerprint a producer's already-published local regular file."""
    path = Path(path).absolute()
    before = regular(path)
    digest = hashlib.sha256()
    size = 0
    with verified_open(path,stamp(before)) as stream:
        while True:
            check_deadline(deadline)
            block = stream.read(CHUNK)
            if not block: break
            size += len(block)
            if size > before.st_size:
                fail('artifact_changed','The produced file changed.')
            digest.update(block)
    if size != before.st_size:
        fail('artifact_changed','The produced file changed.')
    return before, digest.hexdigest()


@contextmanager
def verified_open(path, expected):
    """Only open the exact previously identified regular file, never a replacement."""
    path = Path(path)
    fd = None
    try:
        if path.resolve() != path or stamp(regular(path)) != tuple(expected):
            fail('artifact_changed','The produced file changed or was replaced.')
        fd = os.open(path, os.O_RDONLY | getattr(os,'O_BINARY',0) | getattr(os,'O_NOFOLLOW',0))
        with os.fdopen(fd,'rb') as stream:
            fd = None
            if not matches_open(os.fstat(stream.fileno()),expected):
                fail('artifact_changed','The produced file changed or was replaced.')
            yield stream
            if not matches_open(os.fstat(stream.fileno()),expected) or stamp(regular(path)) != tuple(expected):
                fail('artifact_changed','The produced file changed while reading.')
    except ArtifactError:
        raise
    except (OSError, ValueError, RuntimeError):
        fail('artifact_unavailable','The produced file is no longer accessible.')
    finally:
        if fd is not None: os.close(fd)


def copy_verified(path, expected, digest, write, check):
    h = hashlib.sha256(); size = 0
    with verified_open(path,expected) as stream:
        while True:
            check()
            block = stream.read(CHUNK)
            if not block: break
            size += len(block)
            if size > expected[2]:
                fail('artifact_changed','The produced file changed.')
            h.update(block);write(block)
    if size != expected[2] or h.hexdigest() != digest:
        fail('artifact_changed','The produced file has different contents.')
    return size


@dataclass
class Snapshot:
    path: Path
    info: tuple
    sha256: str
    token: str | None = None
    expires: float = 0
    expires_at: str | None = None
    readers: int = 0
    owned_source: bool = False


@dataclass
class Source:
    id: str
    owner: str | None
    name: str
    kind: str = 'file'
    path: Path | None = None
    info: tuple | None = None
    sha256: str | None = None
    snapshot: Snapshot | None = None
    logging_id: str | None = None
    journal: object = None
    completion: object = None
    store: object = None
    summary: dict | None = None
    members: tuple = ()
    building: threading.Lock = field(default_factory=threading.Lock)


class QuotaFile:
    def __init__(self, registry, stream):
        self.registry, self.stream = registry, stream
        self.high = 0

    def write(self,data):
        end = self.stream.tell() + len(data)
        extra = max(0,end-self.high)
        if extra:
            self.registry.reserve(extra)
            self.high += extra
        n=self.stream.write(data)
        if n != len(data): raise OSError('Incomplete artifact write')
        return n

    def __getattr__(self,name): return getattr(self.stream,name)


class Registry:
    def __init__(self, root=None):
        self.root = Path(root or output_root()).absolute().resolve()
        self.limit = positive_setting('TC1C_ARTIFACT_LIMIT',4096)
        self.ttl = positive_setting('TC1C_ARTIFACT_LINK_TTL',3600)
        self.max_bytes = positive_setting('TC1C_ARTIFACT_MAX_MB',os.environ.get('TC1C_LOG_MAX_MB','1024'))*1024*1024
        self.lock = threading.RLock()
        self.sources = OrderedDict()
        self.logs = {}
        self.tokens = {}
        self.used = 0
        self.spool = None
        self.closed = threading.Event()
        self.sweeper = None

    def _directory(self):
        with self.lock:
            if self.closed.is_set(): fail('artifact_unavailable','Artifact delivery is closing.')
            if self.spool is None:
                import psutil
                parent = self.root/'.http-cache'
                parent.mkdir(parents=True, exist_ok=True)
                if parent.resolve()!=parent or reparse(parent.lstat()):
                    fail('artifact_unavailable','The private artifact directory is unavailable.')
                self._stale(parent, 'testpilot-http-')
                spool=Path(tempfile.mkdtemp(prefix='testpilot-http-',dir=parent))
                try:
                    marker=json.dumps(dict(pid=os.getpid(),created=psutil.Process().create_time(),kind='testpilot-http-1'))
                    with (spool/'owner.json').open('x',encoding='utf8') as stream:
                        if stream.write(marker)!=len(marker):raise OSError('Incomplete spool marker')
                    sweeper=threading.Thread(target=self._sweep,name='testpilot-artifacts',daemon=True)
                    sweeper.start()
                    self.spool,self.sweeper=spool,sweeper
                except BaseException:
                    self._remove_file(spool/'owner.json')
                    try:spool.rmdir()
                    except OSError:pass
                    raise
            return self.spool

    @staticmethod
    def _remove_file(path):
        try:
            if os.name=='nt': os.chmod(path,stat.S_IREAD | stat.S_IWRITE)
            path.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    @classmethod
    def _stale(cls,parent,prefix):
        """Only remove marked, dead, flat private spool directories."""
        import psutil
        for d in parent.glob(prefix+'*'):
            try:
                if reparse(d.lstat()) or d.resolve().parent!=parent or not d.is_dir(): continue
                marker=d/'owner.json'
                if reparse(marker.lstat()) or marker.stat().st_size>4096:continue
                info=json.loads(marker.read_text(encoding='utf8'))
                if info.get('kind')!='testpilot-http-1':continue
                try:
                    p=psutil.Process(info['pid'])
                    if p.is_running() and p.create_time()==info['created']:continue
                except psutil.NoSuchProcess:pass
                paths=list(d.iterdir())
                if any(reparse(p.lstat()) or not p.is_file() or
                       not (p.name=='owner.json' or re.fullmatch(r'[0-9a-f]{40}\.(?:part|artifact)',p.name)) for p in paths):continue
                if not all(cls._remove_file(p) for p in paths if p!=marker):
                    continue
                if list(d.iterdir())==[marker] and cls._remove_file(marker):
                    d.rmdir()
            except (OSError,ValueError,KeyError,TypeError,psutil.Error):continue

    def _sweep(self):
        while not self.closed.wait(min(1.0,self.ttl)):
            with self.lock:self.cleanup()

    def _drop_snapshot(self, source):
        snap=source.snapshot
        if snap is None or snap.readers or source.building.locked():return False
        if snap.token and snap.expires>time.monotonic():return False
        if not self._remove_file(snap.path):return False
        self.used-=snap.info[2]
        if snap.token:self.tokens.pop(snap.token,None)
        source.snapshot=None
        return True

    def cleanup(self):
        now=time.monotonic()
        closing=self.closed.is_set()
        for source in list(self.sources.values()):
            snap=source.snapshot
            if snap is None:continue
            if snap.token and (closing or now>=snap.expires):
                self.tokens.pop(snap.token,None);snap.token=None
            if not snap.token and (closing or not snap.owned_source):
                self._drop_snapshot(source)
        if closing and self.spool is not None:
            try:
                if list(self.spool.iterdir())==[self.spool/'owner.json']:
                    (self.spool/'owner.json').unlink();self.spool.rmdir()
                    self.spool=None
            except OSError:pass

    def _evict(self, *, bytes_needed=False, protected=()):
        referenced={member for src in self.sources.values() for member in src.members}|set(protected)
        for sid,src in list(self.sources.items()):
            if sid in referenced or src.building.locked() or (src.journal is not None and not src.completion.is_set()):continue
            if bytes_needed and src.snapshot is None:continue
            if src.snapshot is not None and not self._drop_snapshot(src):continue
            self.sources.pop(sid)
            if src.logging_id:self.logs.pop(src.logging_id,None)
            return True
        return False

    def _insert(self,source,*,protected=()):
        with self.lock:
            if self.closed.is_set():fail('artifact_unavailable','Artifact delivery is closing.')
            self.cleanup()
            while len(self.sources)>=self.limit:
                if not self._evict(protected=protected):fail('artifact_limit_exceeded','The artifact catalog is full.')
            self.sources[source.id]=source
            if source.logging_id:self.logs[source.logging_id]=source.id
        return source.id

    def reserve(self,count):
        with self.lock:
            self.cleanup()
            if count>self.max_bytes:fail('artifact_limit_exceeded','The temporary artifact storage limit was reached.')
            while self.used+count>self.max_bytes:
                if not self._evict(bytes_needed=True):fail('artifact_limit_exceeded','The temporary artifact storage limit was reached.')
            self.used+=count

    def register_file(self,path,info,digest,owner,name=None):
        path=Path(path).absolute()
        actual=regular(path)
        if path.resolve()!=path or stamp(actual)!=stamp(info):
            fail('artifact_changed','The produced file changed before registration.')
        return self._insert(Source('a'+secrets.token_hex(16),owner,name or path.name,
                                   path=path,info=stamp(info),sha256=digest))

    def register_journal(self,journal):
        src=Source('a'+secrets.token_hex(16),journal.connection_id,'report.zip',kind='journal',
                   path=journal.directory,logging_id=journal.directory.name,journal=journal,
                   completion=journal.completion,store=journal.store)
        return self._insert(src)

    def finish_journal(self,journal):
        with self.lock:
            src=self.sources.get(self.logs.get(journal.directory.name))
            if src is not None:
                src.summary=dict(journal.final_summary or {})
                src.info=journal.completed_identity
                src.sha256=journal.completed_digest
                src.journal=None

    def register_bundle(self,ids,owner):
        with self.lock:
            if any(i not in self.sources for i in ids):fail('artifact_unavailable','A scenario artifact is no longer available.')
            # Protect members during the insertion/eviction of the bundle.
            src=Source('a'+secrets.token_hex(16),owner,'scenario-artifacts.zip',kind='bundle',members=tuple(ids))
            return self._insert(src,protected=ids)

    def _check(self,deadline):
        check_deadline(deadline)
        if self.closed.is_set():fail('artifact_unavailable','Artifact delivery is closing.')

    def _make(self, write, deadline, *, owned=False):
        directory=self._directory()
        part=directory/(secrets.token_hex(20)+'.part')
        final=part.with_suffix('.artifact')
        quota=None
        try:
            with part.open('xb+') as stream:
                quota=QuotaFile(self,stream)
                write(quota,lambda:self._check(deadline))
                stream.flush()
            self._check(deadline)
            info,digest=file_info(part,deadline=deadline)
            if info.st_size!=quota.high:fail('artifact_changed','The temporary artifact has an unexpected size.')
            os.rename(part,final)
            os.chmod(final,stat.S_IREAD)
            return Snapshot(final,stamp(regular(final)),digest,owned_source=owned)
        except BaseException:
            self._remove_file(part);self._remove_file(final)
            if quota is not None:
                with self.lock:
                    self.used-=quota.high
                    if self.closed.is_set():self.cleanup()
            raise

    def publish_copy(self,path,info,digest,owner,name,deadline):
        snap=self._make(lambda out,check:copy_verified(path,stamp(info),digest,out.write,check),deadline,owned=True)
        src=Source('a'+secrets.token_hex(16),owner,name,path=snap.path,info=snap.info,sha256=snap.sha256,snapshot=snap)
        try:
            return self._insert(src)
        except BaseException:
            self._remove_file(snap.path)
            with self.lock:self.used-=snap.info[2]
            raise

    def _journal_manifest(self,src,deadline,*,require_valid=True):
        if src.completion is not None and not src.completion.is_set():
            if src.journal is not None and not src.journal.stopped:
                fail('artifact_log_active','Stop the journal before requesting its files.')
            if not src.completion.wait(max(0,deadline-time.monotonic())):
                fail('artifact_log_finalizing','The journal is still finalizing. Retry the link request.')
        self._check(deadline)
        if src.info is None or src.sha256 is None:
            fail('artifact_unavailable','The completed journal could not be confirmed.')
        marker=src.path/'completed'
        memory=io.BytesIO()
        if src.info[2]>min(self.max_bytes,64*1024*1024):
            fail('artifact_limit_exceeded','The journal manifest is too large.')
        copy_verified(marker,src.info,src.sha256,memory.write,lambda:self._check(deadline))
        try:
            manifest=json.loads(memory.getvalue())
            if (manifest.get('logging_id')!=src.logging_id or manifest.get('format')!='testpilot-retention-1'
                    or require_valid and manifest.get('valid') is not True):raise ValueError()
            members=manifest['files']
            from _call_logging import valid_member
            if not isinstance(members,dict) or any(not valid_member(n) or not isinstance(row,dict) for n,row in members.items()):raise ValueError()
        except (ValueError,KeyError,TypeError):
            fail('artifact_unavailable','The journal manifest could not be confirmed.')
        return {**members,'completed':dict(info=list(src.info),sha256=src.sha256)}

    def _build(self,src,deadline):
        if src.kind=='file':
            return self._make(lambda out,check:copy_verified(src.path,src.info,src.sha256,out.write,check),deadline)
        manifest=self._journal_manifest(src,deadline) if src.kind=='journal' else None
        def archive(out,check):
            with zipfile.ZipFile(out,'w',compression=zipfile.ZIP_DEFLATED,allowZip64=True) as z:
                def member(name,path,info,digest):
                    check()
                    with z.open(name,'w',force_zip64=True) as f:
                        copy_verified(path,tuple(info),digest,f.write,check)
                if src.kind=='journal':
                    for name,row in manifest.items():member(name,src.path/name,row['info'],row['sha256'])
                else:
                    for i,sid in enumerate(src.members,1):
                        with self.lock:entry=self.sources.get(sid)
                        if entry is None:fail('artifact_unavailable','A scenario artifact is no longer available.')
                        member(f'{i:06d}-{Path(entry.name).name}',entry.path,entry.info,entry.sha256)
        if src.kind=='journal':
            with src.store.pin(src.path,deadline):
                return self._make(archive,deadline)
        return self._make(archive,deadline)

    def _pdf_source(self,src,deadline):
        manifest=self._journal_manifest(src,deadline,require_valid=False)
        row=manifest.get('report.pdf')
        if row is None:
            fail('artifact_report_unavailable','The journal has no completed PDF report.',
                 report_errors=(src.summary or {}).get('report_errors',[]))
        path=src.path/'report.pdf'
        with self.lock:
            found=next((s for s in self.sources.values() if s.path==path and s.info==tuple(row['info'])),None)
        if found:return found
        info=regular(path)
        if stamp(info)!=tuple(row['info']):fail('artifact_changed','The PDF report changed.')
        return self.sources[self.register_file(path,info,row['sha256'],src.owner)]

    def link(self,artifact_id,logging_id,report,owner,deadline,url):
        invalid=link_arguments_error(artifact_id,logging_id,report,max(.001,min(3600,deadline-time.monotonic())))
        if invalid:fail(invalid['code'],invalid['error'])
        self._check(deadline)
        with self.lock:
            self.cleanup()
            src=self.sources.get(artifact_id or self.logs.get(logging_id))
            if src is None:fail('artifact_unavailable','The artifact is no longer available.')
            if owner is not None and src.owner!=owner:fail('artifact_unavailable','The artifact does not belong to the addressed connection.')
            self.sources.move_to_end(src.id)
        if report=='pdf':src=self._pdf_source(src,deadline)
        if not src.building.acquire(timeout=max(0,deadline-time.monotonic())):
            fail('artifact_timeout','The artifact is being prepared. Retry the link request.')
        try:
            with self.lock:
                if self.sources.get(src.id) is not src:fail('artifact_unavailable','The artifact is no longer available.')
                snap=src.snapshot
                live_token=snap.token if snap is not None and snap.expires>time.monotonic() else None
            candidate=live_token or secrets.token_urlsafe(32)
            # An unusable request origin must not consume a spool or register
            # an inaccessible capability before the URL is validated.
            download_url=url(candidate)
            if snap is None:
                snap=self._build(src,deadline)
                with self.lock:src.snapshot=snap
            self._check(deadline)
            with self.lock:
                if stamp(regular(snap.path))!=snap.info:fail('artifact_changed','The temporary artifact changed.')
                if not snap.token or snap.expires<=time.monotonic():
                    if live_token is not None:
                        candidate=secrets.token_urlsafe(32)
                        download_url=url(candidate)
                    if snap.token:self.tokens.pop(snap.token,None)
                    snap.token=candidate
                    snap.expires=time.monotonic()+self.ttl
                    snap.expires_at=(datetime.now(timezone.utc)+timedelta(seconds=self.ttl)).isoformat()
                    self.tokens[snap.token]=src.id
                result=dict(ok=True,artifact_id=src.id,filename=src.name,size=snap.info[2],sha256=snap.sha256,
                            download_url=download_url,expires_at=snap.expires_at)
                if src.owner is not None:result['connection_id']=src.owner
                if src.kind=='journal':
                    result['logging_reason']=(src.summary or {}).get('reason')
                    result['complete']=(src.summary or {}).get('complete',False)
                return result
        finally:
            src.building.release()
            if self.closed.is_set():
                with self.lock:self.cleanup()

    def acquire(self,token):
        with self.lock:
            self.cleanup()
            src=self.sources.get(self.tokens.get(token));snap=src.snapshot if src else None
            if self.closed.is_set() or snap is None or token!=snap.token or snap.expires<=time.monotonic():return None
            try:
                if stamp(regular(snap.path))!=snap.info:return None
            except (OSError,ArtifactError):return None
            snap.readers+=1
            return snap,src.name

    def release(self,snap):
        with self.lock:
            snap.readers-=1;self.cleanup()

    def close(self):
        self.closed.set()
        if self.sweeper is not None:self.sweeper.join(2)
        with self.lock:
            self.cleanup()


@contextmanager
def delivery(registry,url):
    token=CURRENT.set((registry,url) if registry is not None else None)
    try:yield
    finally:CURRENT.reset(token)


def current():
    context=CURRENT.get()
    return context[0] if context else None


def attach_file(result,owner,*,info=None,deadline=None):
    registry=current()
    if registry is None:return result
    try:
        path=Path(result['path']).absolute()
        if info is None:info,digest=file_info(path,deadline=deadline)
        else:digest=result['sha256']
        if result.get('size',info.st_size)!=info.st_size or result.get('sha256',digest)!=digest:
            fail('artifact_changed','The produced file changed before registration.')
        result['artifact_id']=registry.register_file(path,info,digest,owner)
    except (ArtifactError,OSError,ValueError,RuntimeError) as exc:
        result['artifact_error']=dict(code=getattr(exc,'code','artifact_unavailable'),error='The file was saved, but its download registration failed.')
    return result


def link(artifact_id,logging_id,report,owner,timeout,deadline=None):
    context=CURRENT.get()
    if context is None:return dict(ok=False,code='artifact_http_unavailable',error='Artifact links require an enabled HTTP MCP server.')
    invalid=link_arguments_error(artifact_id,logging_id,report,timeout)
    if invalid:return invalid
    try:
        registry,url=context
        return registry.link(artifact_id,logging_id,report,owner,min(time.monotonic()+timeout,deadline or float('inf')),url)
    except ArtifactError as exc:return exc.result()
    except (OSError,ValueError,RuntimeError):return dict(ok=False,code='artifact_unavailable',error='The artifact could not be prepared.')


def link_arguments_error(artifact_id,logging_id,report,timeout):
    ids=(artifact_id,logging_id)
    if (sum(x is not None for x in ids)!=1 or any(x is not None and (not isinstance(x,str) or not x) for x in ids)
            or report not in (None,'pdf') or report is not None and logging_id is None):
        return dict(ok=False,code='invalid_arguments',error='Supply exactly one artifact_id or logging_id; report=pdf requires logging_id.')
    if type(timeout) not in (float,int) or not math.isfinite(timeout) or not 0<timeout<=3600:
        return dict(ok=False,code='invalid_arguments',error='timeout must be a positive number at most 3600 seconds.')


def public_url(value):
    parsed=urlsplit(value)
    if (parsed.scheme not in ('http','https') or not parsed.hostname or parsed.port==0 or parsed.username is not None or
            parsed.password is not None or parsed.query or parsed.fragment or re.search(r'[\x00-\x20]',value)):
        raise ValueError('TC1C_HTTP_PUBLIC_URL must be an HTTP(S) service base URL.')
    return value.rstrip('/')
