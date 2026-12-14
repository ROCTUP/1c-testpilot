"""Verification of the actual bytes written by a native spreadsheet Save As."""
import hashlib
import codecs
from html.parser import HTMLParser
import json
import ntpath
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
import struct
import subprocess
import sys
import time
import zipfile
import xml.etree.ElementTree as ET
from xml.parsers import expat

import _mxl_reader as mxl


class Unavailable(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code, self.details = code, details

    def result(self):
        return dict(ok=False, code=self.code, error=str(self), **self.details)


class InvalidFormat(ValueError):
    pass


class UnknownFormat(ValueError):
    pass


class CompleteUnsupportedFormat(UnknownFormat):
    pass


def check(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError('The export verification deadline expired.')


def absolute(filename):
    if not isinstance(filename,str) or not filename or '\0' in filename:return False
    drive, tail=ntpath.splitdrive(filename)
    return bool(filename.startswith('/') or drive and tail.startswith(('/', '\\')))


def extension(filename):
    # Names belong to the client, not the manager's OS. A dot in a Windows
    # directory is not an extension of a subsequent POSIX-looking filename.
    return posixpath.splitext(re.split(r'[/\\]',filename)[-1])[1].lstrip('.').lower()


def identity(st):
    # atime, ACL/ctime and other access metadata do not prove new writing.
    return dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime=st.st_mtime_ns)


def observation(path):
    try: st=path.stat()
    except FileNotFoundError:return dict(exists=False)
    if not stat.S_ISREG(st.st_mode):raise Unavailable('export_file_unavailable','The destination is not an ordinary file.')
    return dict(exists=True,**identity(st))


def capture(path, *, target=None, deadline=None, max_bytes=None):
    """ Read a single stable, ordinary file; hash exactly the captured bytes."""
    before=observation(path)
    if not before['exists']:return before
    if max_bytes is not None and before['size']>max_bytes:
        raise Unavailable('resource_limit','The exported file exceeds the reserved temporary file quota.')
    flags=os.O_RDONLY|getattr(os,'O_BINARY',0)|getattr(os,'O_NONBLOCK',0)
    digest=hashlib.sha256();size=0
    fd=os.open(path,flags)
    try:
        with os.fdopen(fd,'rb') as stream:
            fd=None
            fst=os.fstat(stream.fileno())
            if not stat.S_ISREG(fst.st_mode) or dict(exists=True,**identity(fst))!=before:
                raise BlockingIOError('The file changed before reading.')
            output=open(target,'wb') if target is not None else None
            try:
                while True:
                    check(deadline)
                    data=stream.read(1024*1024)
                    if not data:break
                    size+=len(data);digest.update(data)
                    if size>before['size']:raise BlockingIOError('The file grew during reading.')
                    if output:output.write(data)
            finally:
                if output:output.close()
            if size!=before['size'] or dict(exists=True,**identity(os.fstat(stream.fileno())))!=before:
                raise BlockingIOError('The file changed during reading.')
    finally:
        if fd is not None:os.close(fd)
    if observation(path)!=before:raise BlockingIOError('The file was replaced during reading.')
    return dict(before,sha256=digest.hexdigest())


def updated(before, after):
    if not after.get('exists'):return False
    if before.get('exists') is False:return True
    if before.get('exists') is not True:return False
    if any(k in before and k in after and before[k]!=after[k] for k in ('dev','ino','size','mtime')):return True
    return bool(before.get('sha256') and after.get('sha256') and before['sha256']!=after['sha256'])


def resolve_path(filename,pid,created):
    import psutil
    process=psutil.Process(pid)
    if not process.is_running() or process.create_time()!=created:
        raise Unavailable('client_filesystem_unavailable','The local 1C process changed.')
    if sys.platform=='linux':
        if not posixpath.isabs(filename):raise Unavailable('client_filesystem_unavailable','Use an absolute path on the client.')
        from _external_opens import _namespace_path
        root=Path('/proc')/str(pid)/'root'
        mount=Path('/proc')/str(pid)/'ns/mnt'
        root_id=root.stat();mount_id=mount.stat()
        namespace=f'linux:{root_id.st_dev}:{root_id.st_ino}:{mount_id.st_dev}:{mount_id.st_ino}'
        path=_namespace_path(root,PurePosixPath(filename))
        # Canonical logical path inside this root, not the shim or manager CWD.
        key='/'+str(path.relative_to(root)).replace(os.sep,'/')
    elif sys.platform=='win32':
        import ctypes
        from ctypes import wintypes
        if not absolute(filename) or filename.startswith(('\\\\.\\','\\\\?\\')):
            raise Unavailable('client_filesystem_unavailable','Use an ordinary absolute client file path.')
        if process.username().casefold()!=psutil.Process().username().casefold():
            raise Unavailable('client_filesystem_unavailable','The client uses a different filesystem user.')
        kernel=ctypes.windll.kernel32
        a,b=wintypes.DWORD(),wintypes.DWORD()
        if (not kernel.ProcessIdToSessionId(pid,ctypes.byref(a)) or
                not kernel.ProcessIdToSessionId(os.getpid(),ctypes.byref(b)) or a.value!=b.value):
            raise Unavailable('client_filesystem_unavailable','The client uses a different Windows session.')
        drive,tail=ntpath.splitdrive(filename)
        if not drive or not tail.startswith(('/', '\\')):raise Unavailable('client_filesystem_unavailable','Use a drive or UNC path.')
        if not drive.startswith(('\\\\','//')):
            # A per-user mapped or substituted letter is not evidence of a
            # shared filesystem namespace. Ordinary local volumes are.
            buf=ctypes.create_unicode_buffer(32768)
            if not kernel.QueryDosDeviceW(drive,buf,len(buf)) or not buf.value.startswith('\\Device\\HarddiskVolume'):
                raise Unavailable('client_filesystem_unavailable','The drive mapping cannot be verified in the client.')
        path=Path(filename).resolve(strict=False);key=ntpath.normcase(str(path))
        namespace='windows'
    elif sys.platform=='darwin':
        if not posixpath.isabs(filename) or process.username()!=psutil.Process().username():
            raise Unavailable('client_filesystem_unavailable','The client filesystem could not be identified.')
        path=Path(filename).resolve(strict=False);namespace='darwin';key=str(path)
    else:raise Unavailable('client_filesystem_unavailable','Client filesystem verification is unavailable on this OS.')
    if not process.is_running() or process.create_time()!=created:
        raise Unavailable('client_filesystem_unavailable','The local 1C process changed.')
    return path,namespace,key


class _XMLShape:
    """Validate all XML syntax, retaining only the requested path witness."""
    def __init__(self, path):
        self.path = path
        self.stack = []
        self.found = False

    def start(self, tag, attrs):
        self.stack.append(tag)
        if len(self.stack) > 256:
            raise UnknownFormat('Export XML nesting exceeds the verification limit.')
        if self.stack == self.path:
            self.found = True

    def end(self, tag):
        self.stack.pop()

    def data(self, data):
        pass

    def close(self):
        return self.found


def xml_tree(stream,deadline,budget,*,shape=None,on_bytes=None):
    """Safe XML parser independent of source encoding and entity spelling."""
    target=_XMLShape(shape) if shape is not None else ET.TreeBuilder()
    parser=expat.ParserCreate(namespace_separator='}')
    depth=nodes=used=0
    def name(value):return '{'+value if '}' in value else value
    def forbidden(*args):raise InvalidFormat('An export XML contains a DTD or entity declaration.')
    def start(tag,attrs):
        nonlocal depth,nodes,used
        depth+=1;nodes+=1;used+=192+len(tag)*4+sum(len(k)*4+len(v)*4+64 for k,v in attrs.items())
        if depth>256 or nodes>1000000 or shape is None and used>budget:raise UnknownFormat('The XML comparison memory limit was exceeded.')
        target.start(name(tag),{name(k):v for k,v in attrs.items()})
    def end(tag):
        nonlocal depth
        target.end(name(tag));depth-=1
    def text(value):
        nonlocal used
        used+=len(value)*4
        if shape is None and used>budget:raise UnknownFormat('The XML comparison memory limit was exceeded.')
        target.data(value)
    parser.StartElementHandler=start;parser.EndElementHandler=end;parser.CharacterDataHandler=text
    parser.StartDoctypeDeclHandler=forbidden;parser.EntityDeclHandler=forbidden;parser.ExternalEntityRefHandler=forbidden
    try:
        while True:
            check(deadline);data=stream.read(65536)
            if not data:break
            if on_bytes:on_bytes(data)
            parser.Parse(data,False)
        parser.Parse(b'',True)
        return target.close()
    except expat.ExpatError as exc:raise InvalidFormat('The exported XML is incomplete or invalid.') from exc


def _xml(archive, name, deadline, budget, *, shape=None, work=None, digests=None):
    """Read XML structurally, with no entities and bounded parse memory."""
    # Relationships and workbook metadata need their trees. Content parts
    # need only an exact path witness and can be read without retaining cells.
    if shape is None and archive.getinfo(name).file_size > budget//16:
        raise UnknownFormat('The export metadata exceeds the verification memory limit.')
    digest=hashlib.sha256();size=0
    def consume(data):
        nonlocal size
        size+=len(data);digest.update(data)
        if work:work.consume(len(data))
        if size>archive.getinfo(name).file_size:raise InvalidFormat('The ZIP member grew while decoding.')
    with archive.open(name) as f:
        result=xml_tree(f,deadline,budget,shape=shape,on_bytes=consume)
    if size!=archive.getinfo(name).file_size:raise InvalidFormat('The ZIP member is truncated.')
    if digests is not None:digests[name]=(size,digest.hexdigest())
    return result


_REL='http://schemas.openxmlformats.org/package/2006/relationships'
_OFFICE_REL='http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
_TYPES='http://schemas.openxmlformats.org/package/2006/content-types'
_EXCEL='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
_WORD='http://schemas.openxmlformats.org/wordprocessingml/2006/main'
_ODF='urn:oasis:names:tc:opendocument:xmlns:office:1.0'
_MANIFEST='urn:oasis:names:tc:opendocument:xmlns:manifest:1.0'
_ODS_MIME='application/vnd.oasis.opendocument.spreadsheet'


def _tag(ns,name):return '{'+ns+'}'+name


def _part(base,target):
    if not isinstance(target,str) or not target or '\\' in target or ':' in target or '?' in target or '#' in target:
        raise InvalidFormat('Invalid package relationship target.')
    value=posixpath.normpath(target.lstrip('/') if target.startswith('/') else posixpath.join(base,target))
    if value.startswith('../') or value in ('..','.') or value.startswith('/'):
        raise InvalidFormat('Invalid package part path.')
    return value


class ZipWork:
    def __init__(self,budget):self.budget=budget;self.declared=0;self.actual=0
    def reserve(self,count):
        self.declared+=count
        if self.declared>self.budget:raise UnknownFormat('The total expanded ZIP size exceeds the verification limit.')
    def consume(self,count):
        self.actual+=count
        if self.actual>self.budget:raise UnknownFormat('The total ZIP decoding work exceeds the verification limit.')


def zip_preflight(path,deadline,budget):
    """Bound the central directory before ZipFile materializes its entries."""
    with open(path,'rb') as f:
        f.seek(0,2);length=f.tell();first=max(0,length-65557);f.seek(first);tail=f.read()
        pos=tail.rfind(b'PK\x05\x06')
        if pos<0 or pos+22>len(tail):raise InvalidFormat('The ZIP end record is missing.')
        _,disk,cd_disk,disk_count,count,size,offset,comment=struct.unpack_from('<4s4H2LH',tail,pos)
        eocd=first+pos
        if pos+22+comment!=len(tail) or disk or cd_disk or disk_count!=count:
            raise InvalidFormat('Invalid ZIP end record or multidisk archive.')
        end=eocd
        if count==65535 or size==0xffffffff or offset==0xffffffff:
            if eocd<20:raise InvalidFormat('Missing ZIP64 locator.')
            f.seek(eocd-20);sig,loc_disk,zpos,disks=struct.unpack('<4sLQL',f.read(20))
            if sig!=b'PK\x06\x07' or loc_disk!=0 or disks!=1 or zpos+56>eocd-20:
                raise InvalidFormat('Invalid ZIP64 locator.')
            f.seek(zpos);header=f.read(56)
            sig,record_len,_,_,disk,cd_disk,one,count,size,offset=struct.unpack('<4sQ2H2L4Q',header)
            if sig!=b'PK\x06\x06' or record_len<44 or zpos+12+record_len!=eocd-20 or disk or cd_disk or one!=count:
                raise InvalidFormat('Invalid ZIP64 central directory.')
            end=zpos
        if size>budget//4 or count>budget//512:
            raise UnknownFormat('The ZIP central directory exceeds the verification memory limit.')
        if offset+size!=end or offset>length:raise InvalidFormat('Invalid ZIP central-directory bounds.')
        f.seek(offset);remaining=size;seen=0
        while remaining:
            check(deadline)
            if remaining<46:raise InvalidFormat('Truncated ZIP directory entry.')
            rec=f.read(46)
            if len(rec)!=46 or rec[:4]!=b'PK\x01\x02':raise InvalidFormat('Invalid ZIP directory entry.')
            n,x,c=struct.unpack_from('<HHH',rec,28);skip=n+x+c
            if not n or skip+46>remaining:raise InvalidFormat('Invalid ZIP directory entry lengths.')
            seen+=1;remaining-=46+skip
            if seen>count or seen*512+size>budget:raise UnknownFormat('The ZIP directory exceeds the verification memory limit.')
            f.seek(skip,1)
        if seen!=count:raise InvalidFormat('Inconsistent ZIP entry count.')


def _zip(path,deadline,budget,*,work=None,parts=None):
    work=work or ZipWork(budget)
    zip_preflight(path,deadline,budget)
    try:
        with zipfile.ZipFile(path) as z:
            names=set(z.namelist())
            if len(names)!=len(z.infolist()):raise InvalidFormat('Duplicate ZIP parts.')
            if any(i.flag_bits&1 for i in z.infolist()):raise InvalidFormat('Encrypted ZIP members are unsupported.')
            work.reserve(sum(i.file_size for i in z.infolist()))
            cache={};digests={}
            def xml(name,shape=None):
                key=(name,tuple(shape) if shape else None)
                if key not in cache:cache[key]=_xml(z,name,deadline,budget,shape=shape,work=work,digests=digests)
                return cache[key]
            if {'_rels/.rels','[Content_Types].xml'}<=names:
                root=xml('_rels/.rels');types=xml('[Content_Types].xml')
                if root.tag!=_tag(_REL,'Relationships') or types.tag!=_tag(_TYPES,'Types'):
                    raise InvalidFormat('Invalid package relationships or content types.')
                main=[e for e in root if e.tag==_tag(_REL,'Relationship') and e.get('Type')==_OFFICE_REL+'officeDocument']
                if len(main)!=1 or main[0].get('TargetMode','Internal')!='Internal':raise UnknownFormat('No unique main Office document.')
                part=_part('',main[0].get('Target'))
                overrides=[e.get('ContentType') for e in types if e.tag==_tag(_TYPES,'Override') and e.get('PartName')=='/'+part]
                if len(overrides)!=1 or part not in names:raise InvalidFormat('The main Office part is missing.')
                mime=overrides[0]
                if mime=='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml':
                    document=xml(part)
                    if document.tag!=_tag(_EXCEL,'workbook'):raise InvalidFormat('Invalid workbook root.')
                    relpath=posixpath.join(posixpath.dirname(part),'_rels',posixpath.basename(part)+'.rels')
                    rels=xml(relpath)
                    if rels.tag!=_tag(_REL,'Relationships'):raise InvalidFormat('Invalid workbook relationships.')
                    links={e.get('Id'):e for e in rels if e.tag==_tag(_REL,'Relationship')}
                    if len(links)!=sum(e.tag==_tag(_REL,'Relationship') for e in rels):raise InvalidFormat('Duplicate workbook relationship ID.')
                    sheets=document.findall('./'+_tag(_EXCEL,'sheets')+'/'+_tag(_EXCEL,'sheet'))
                    if not sheets:raise InvalidFormat('The workbook has no sheets.')
                    for sheet in sheets:
                        rel=links.get(sheet.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'))
                        if rel is None or rel.get('TargetMode','Internal')!='Internal' or rel.get('Type')!=_OFFICE_REL+'worksheet':
                            raise InvalidFormat('A workbook sheet has no internal worksheet.')
                        sheet_part=_part(posixpath.dirname(part),rel.get('Target'))
                        if sheet_part not in names or not xml(sheet_part,shape=[_tag(_EXCEL,'worksheet')]):
                            raise InvalidFormat('A worksheet is missing or invalid.')
                    fmt='xlsx'
                elif mime=='application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml':
                    if not xml(part,shape=[_tag(_WORD,'document'),_tag(_WORD,'body')]):
                        raise InvalidFormat('The Word document has no body.')
                    fmt='docx'
                else:raise UnknownFormat('The main Office document type is not a supported export.')
            elif {'META-INF/manifest.xml','content.xml'}<=names:
                manifest=xml('META-INF/manifest.xml')
                roots=[e.get(_tag(_MANIFEST,'media-type')) for e in manifest if e.tag==_tag(_MANIFEST,'file-entry') and e.get(_tag(_MANIFEST,'full-path'))=='/']
                if roots!=[_ODS_MIME]:raise UnknownFormat('The root ODF document is not a spreadsheet.')
                if 'mimetype' in names:
                    if z.getinfo('mimetype').file_size!=len(_ODS_MIME):raise InvalidFormat('Conflicting ODF MIME type.')
                    value=z.read('mimetype');work.consume(len(value))
                    if value!=_ODS_MIME.encode():raise InvalidFormat('Conflicting ODF MIME type.')
                    digests['mimetype']=(len(value),hashlib.sha256(value).hexdigest())
                if not xml('content.xml',shape=[_tag(_ODF,'document-content'),_tag(_ODF,'body'),_tag(_ODF,'spreadsheet')]):
                    raise InvalidFormat('The ODF document has no spreadsheet body.')
                fmt='ods'
            else:raise UnknownFormat('Unknown ZIP export type.')
            # Stream every entry to EOF for CRC/short-read validation, without
            # extracting archive paths into the filesystem.
            for info in z.infolist():
                check(deadline)
                if info.filename in digests:continue
                if info.is_dir():
                    if info.file_size:raise InvalidFormat('A ZIP directory contains unexpected data.')
                    continue
                digest=hashlib.sha256();size=0
                with z.open(info) as f:
                    while True:
                        check(deadline);block=f.read(65536)
                        if not block:break
                        size+=len(block);work.consume(len(block));digest.update(block)
                        if size>info.file_size:raise InvalidFormat('The ZIP member size changed.')
                if size!=info.file_size:raise InvalidFormat('The ZIP member size differs from its header.')
                digests[info.filename]=(size,digest.hexdigest())
            if parts is not None:parts.update(digests)
            return fmt
    except (zipfile.BadZipFile,ET.ParseError,KeyError,EOFError,RuntimeError) as exc:
        raise InvalidFormat('The exported ZIP document is incomplete or invalid.') from exc


_END=0xFFFFFFFE
_FREE=0xFFFFFFFF


def _xls(path,deadline,budget):
    """Read root CFB Workbook stream, including real MiniFAT exports."""
    with open(path,'rb') as f:
        header=f.read(512)
        if len(header)!=512 or header[:8]!=bytes.fromhex('d0cf11e0a1b11ae1') or header[28:30]!=b'\xfe\xff':
            raise InvalidFormat('Invalid Compound File header.')
        u16=lambda p:struct.unpack_from('<H',header,p)[0]
        u32=lambda p:struct.unpack_from('<I',header,p)[0]
        shift,mini_shift=u16(30),u16(32)
        if shift not in (9,12) or mini_shift!=6:raise InvalidFormat('Unsupported Compound File sector sizes.')
        ss=1<<shift;ms=1<<mini_shift
        f.seek(0,2);length=f.tell()
        if length%ss or length<ss*2:raise InvalidFormat('Truncated Compound File.')
        total=length//ss-1
        if total*80 > budget:
            raise UnknownFormat('The compound-file allocation tables exceed the verification memory limit.')
        def sector(i):
            check(deadline)
            if not 0<=i<total:raise InvalidFormat('Compound File sector out of bounds.')
            f.seek((i+1)*ss);data=f.read(ss)
            if len(data)!=ss:raise InvalidFormat('Truncated Compound File sector.')
            return data
        def ints(data):return struct.unpack('<'+'I'*(len(data)//4),data)
        fat_ids=[x for x in ints(header[76:512]) if x!=_FREE]
        nxt=u32(68);seen=set()
        for _ in range(u32(72)):
            if nxt in seen or len(seen)>=total:raise InvalidFormat('Cyclic DIFAT.')
            seen.add(nxt);v=ints(sector(nxt));fat_ids.extend(x for x in v[:-1] if x!=_FREE);nxt=v[-1]
        if len(fat_ids)!=u32(44) or len(set(fat_ids))!=len(fat_ids) or not fat_ids or len(fat_ids)>total:
            raise InvalidFormat('Invalid Compound File FAT.')
        fat=[]
        for i in fat_ids:fat.extend(ints(sector(i)))
        def chain(first,table,count=None,limit=total):
            seen=set();out=[];n=first
            while n!=_END:
                if not 0<=n<min(limit,len(table)) or n in seen or len(out)>=limit:
                    raise InvalidFormat('Invalid Compound File allocation chain.')
                check(deadline);seen.add(n);out.append(n);n=table[n]
                if count is not None and len(out)>count:raise InvalidFormat('Oversized Compound File chain.')
            if count is not None and len(out)!=count:raise InvalidFormat('Truncated Compound File chain.')
            return out
        directory=b''.join(sector(i) for i in chain(u32(48),fat))
        entries=[directory[i:i+128] for i in range(0,len(directory),128)]
        def entry(i):
            if not 0<=i<len(entries):raise InvalidFormat('Invalid Compound File directory link.')
            d=entries[i];n=struct.unpack_from('<H',d,64)[0]
            if n<2 or n>64 or n%2 or d[n-2:n]!=b'\0\0':raise InvalidFormat('Invalid Compound File directory name.')
            return (d[:n-2].decode('utf-16-le'),d[66],*struct.unpack_from('<III',d,68),
                    struct.unpack_from('<I',d,116)[0],struct.unpack_from('<Q',d,120)[0])
        root=entry(0)
        if root[1]!=5:raise InvalidFormat('Missing Compound File root storage.')
        work=[root[4]];seen=set();match=[]
        while work:
            i=work.pop()
            if i==_FREE:continue
            if i in seen:raise InvalidFormat('Cyclic Compound File directory.')
            seen.add(i);e=entry(i);work.extend(e[2:4])
            if e[0] in ('Workbook','Book') and e[1]==2:match.append(e)
        if len(match)!=1:raise UnknownFormat('No unique root Workbook stream.')
        first,size=match[0][5:7]
        if size<8 or size>length:raise InvalidFormat('Invalid workbook stream size.')
        if size<u32(56):
            mini_fat=[]
            for i in chain(u32(60),fat,u32(64)):mini_fat.extend(ints(sector(i)))
            mini_stream=chain(root[5],fat,(root[6]+ss-1)//ss)
            minis=chain(first,mini_fat,(size+ms-1)//ms,limit=(root[6]+ms-1)//ms)
            if not minis or any(i*ms+min(ms,size-j*ms)>root[6] for j,i in enumerate(minis)):
                raise InvalidFormat('Workbook MiniFAT chain is out of bounds.')
            offset=minis[0]*ms;head=sector(mini_stream[offset//ss])[offset%ss:offset%ss+8]
        else:
            sectors=chain(first,fat,(size+ss-1)//ss);head=sector(sectors[0])[:8]
        if len(head)!=8:raise InvalidFormat('Truncated workbook header.')
        kind,count,version,typ=struct.unpack('<HHHH',head)
        if kind!=0x0809 or count<4 or count+4>size or version not in (0x0500,0x0600) or typ!=5:
            raise InvalidFormat('The Workbook stream has no BIFF Workbook Globals header.')
        return 'xls'


def _pdf(path, length, tail, deadline, budget):
    marker=re.search(rb'startxref\s+(\d+)\s+%%EOF\s*\Z',tail)
    if not marker or len(marker[1])>20 or not 0<int(marker[1])<length:
        raise InvalidFormat('Incomplete PDF.')
    offset=int(marker[1])
    with open(path,'rb') as stream:
        stream.seek(offset)
        first=stream.readline(128).strip()
        if first!=b'xref':
            # A different XRef representation is not proof of corruption,
            # but it is not the native table structure validated here.
            if re.fullmatch(rb'\d+\s+\d+\s+obj',first):
                raise UnknownFormat('The PDF cross-reference stream is not supported by this verifier.')
            raise InvalidFormat('Invalid PDF cross-reference offset.')
        entries={}
        objects=0
        while True:
            check(deadline)
            line=stream.readline(128).strip()
            if line==b'trailer':break
            subsection=re.fullmatch(rb'(\d{1,12})\s+(\d{1,12})',line)
            if subsection is None:raise InvalidFormat('Invalid PDF cross-reference subsection.')
            start,count=map(int,subsection.groups())
            if count<1 or count>(length-offset)//16 or (objects+count)*128>budget:
                raise UnknownFormat('PDF cross-reference table exceeds the verification limit.')
            objects+=count
            for n in range(start,start+count):
                check(deadline)
                entry=re.fullmatch(rb'(\d{10})\s+(\d{5})\s+([nf])',stream.readline(64).strip())
                if entry is None or n in entries:raise InvalidFormat('Invalid PDF cross-reference entry.')
                position,generation=int(entry[1]),int(entry[2])
                if entry[3]==b'n' and not 0<position<offset:
                    raise InvalidFormat('PDF object position is out of bounds.')
                entries[n]=(position,generation,entry[3])
        trailer=stream.read(min(65536,length-stream.tell()))
        size=re.search(rb'/Size\s+(\d+)\b',trailer)
        root=re.search(rb'/Root\s+(\d+)\s+(\d+)\s+R\b',trailer)
        if (not entries or not size or not root or not trailer.lstrip().startswith(b'<<')
                or not re.search(rb'>>\s*startxref\s+\d+\s+%%EOF\s*\Z',trailer)
                or int(size[1])<=max(entries)):
            raise InvalidFormat('The PDF trailer has no valid root reference.')
        def read_object(number,generation):
            value=entries.get(number)
            if not value or value[1:]!=(generation,b'n'):
                raise InvalidFormat('A referenced PDF object is missing.')
            stream.seek(value[0])
            data=stream.read(4096)
            obj_header=rb'%d\s+%d\s+obj\b'%(number,generation)
            if not re.match(obj_header,data):
                raise InvalidFormat('A PDF object does not match its cross-reference.')
            return data.split(b'endobj',1)[0]
        catalog=read_object(int(root[1]),int(root[2]))
        pages=re.search(rb'/Pages\s+(\d+)\s+(\d+)\s+R\b',catalog)
        if not re.search(rb'/Type\s*/Catalog\b',catalog) or pages is None:
            raise InvalidFormat('The PDF root is not a document catalogue.')
        if not re.search(rb'/Type\s*/Pages\b',read_object(int(pages[1]),int(pages[2]))):
            raise InvalidFormat('The PDF page tree is missing.')
        for number,(position,generation,status) in entries.items():
            if status==b'n':
                check(deadline)
                stream.seek(position)
                if not re.match(rb'%d\s+%d\s+obj\b'%(number,generation),stream.read(64)):
                    raise InvalidFormat('A PDF cross-reference does not point to its object.')
    return 'pdf'


class _TableHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.body=False
        self.tables=0
        self.complete_table=False

    def handle_starttag(self, tag, attrs):
        if tag=='body':self.body=True
        if tag=='table' and self.body:self.tables+=1

    def handle_endtag(self, tag):
        if tag=='table' and self.tables:
            self.tables-=1
            if not self.tables:self.complete_table=True
        if tag=='body':self.body=False


def _html(path,encoding,deadline,budget):
    parser=_TableHTML()
    decoder=codecs.getincrementaldecoder(encoding)(errors='strict')
    with open(path,'rb') as stream:
        while True:
            check(deadline)
            chunk=stream.read(65536)
            if not chunk:break
            parser.feed(decoder.decode(chunk))
            if len(parser.rawdata)>budget//4:
                raise UnknownFormat('The export HTML token exceeds the verification memory limit.')
        parser.feed(decoder.decode(b'',final=True))
        parser.close()
    if not parser.complete_table or parser.tables:
        raise UnknownFormat('No complete spreadsheet table was established in the HTML document.')
    return 'html'


def detect(path,deadline=None,budget=128*1024**2,closed=None):
    check(deadline)
    with open(path,'rb') as f:
        head=f.read(4096);f.seek(0,2);length=f.tell();f.seek(max(0,length-65536));tail=f.read()
    if not length:
        raise InvalidFormat('The saved file is empty.')
    if head.startswith(b'MOXCEL'):
        try:mxl.validate_container(path,deadline,budget,closed)
        except mxl.FramedUnsupported as exc:raise CompleteUnsupportedFormat(str(exc)) from exc
        except mxl.Unsupported as exc:raise UnknownFormat(str(exc)) from exc
        except mxl.Invalid as exc:raise InvalidFormat(str(exc)) from exc
        return 'mxl'
    if head.startswith(b'PK'):
        return _zip(path,deadline,budget)
    if head.startswith(bytes.fromhex('d0cf11e0a1b11ae1')):
        try:return _xls(path,deadline,budget)
        except (UnicodeError,IndexError,struct.error) as exc:raise InvalidFormat('Invalid Compound File structure.') from exc
    if head.startswith(b'%PDF-'):
        return _pdf(path,length,tail,deadline,budget)
    encoding='utf-8-sig'
    if head.startswith(b'\xff\xfe'):encoding='utf-16-le'
    elif head.startswith(b'\xfe\xff'):encoding='utf-16-be'
    try:
        a=head.decode(encoding,errors='replace').lstrip('\ufeff \r\n\t')
        # Align UTF-16 tail to its code units.
        b=tail[(length-len(tail))%2 if encoding.startswith('utf-16') else 0:].decode(encoding,errors='replace')
    except UnicodeError:raise UnknownFormat('Unknown export format.') from None
    if re.match(r'(?:<!DOCTYPE\s+html[^>]*>\s*)?<html\b',a,re.I):
        if not re.search(r'</html\s*>\s*\Z',b,re.I):raise InvalidFormat('Incomplete HTML export.')
        try:return _html(path,encoding,deadline,budget)
        except UnicodeError as exc:raise InvalidFormat('Invalid HTML encoding.') from exc
    raise UnknownFormat('Unknown export format.')


def verify_format(path,expected,deadline=None,budget=128*1024**2,closed=None):
    if expected is None:return dict(format_verified=None)
    try:actual=detect(path,deadline,budget,closed)
    except CompleteUnsupportedFormat as exc:return dict(format_verified=None,code='export_format_unverified',
                    format_state='unsupported_complete',error=str(exc))
    except InvalidFormat as exc:return dict(format_verified=False,code='export_format_unverified',error=str(exc))
    except UnknownFormat as exc:return dict(format_verified=None,code='export_format_unverified',error=str(exc))
    if actual!=expected:
        return dict(format_verified=False,actual_format=actual,code='export_format_mismatch',error='The saved file has a different format.')
    return dict(format_verified=True)


def verify_local(request):
    deadline=request['deadline'];baseline=request['baseline'];expected=request.get('format');last=None
    last_failure=None;seen_new=False;inaccessible=False;last_proof=None;observations=0
    checked_digest=None;checked_format=None
    while True:
        if time.monotonic()>=deadline:
            if inaccessible or not observations:
                return dict(last_proof or {},ok=False,file_verified=True if last_proof else None,format_verified=None,
                            code='export_verification_unavailable',error='The exported file became unreadable during verification.')
            return last_failure or dict(ok=False,file_verified=False,format_verified=None,
                code='export_file_not_updated' if baseline.get('exists') else 'export_file_unavailable',
                error='No new readable file was established before the deadline.')
        path,namespace,key=resolve_path(request['filename'],request['pid'],request['created'])
        if (namespace,key)!=tuple(request['location']):raise Unavailable('export_verification_unavailable','The client file location changed.')
        try:
            obs=observation(path)
            observations+=1
            inaccessible=False
            if obs!=last:
                last_failure=None
            if obs.get('exists') and obs==last:
                after=capture(path,target=request['copy'],deadline=deadline,max_bytes=request.get('max_capture_bytes'))
                if updated(baseline,after):
                    seen_new=True
                    last_proof=dict(file_verified=True,file_size=after['size'],file_status='replaced' if baseline.get('exists') else 'created')
                    if checked_digest!=after['sha256']:
                        checked_format=verify_format(request['copy'],expected,deadline,request['budget'])
                        checked_digest=after['sha256']
                    info=dict(last_proof,**checked_format)
                    if observation(path)==obs:
                        if not info.get('code'):
                            if request.get('proof_digest'):info['_capture_sha256']=after['sha256']
                            return dict(ok=True,**info)
                        last_failure=dict(ok=False,**info)
                        if info['code']=='export_format_mismatch' or info.get('format_state')=='unsupported_complete':return last_failure
            last=obs
        except PermissionError:
            inaccessible=True
            last=None
        except (FileNotFoundError,BlockingIOError):
            last=None
            last_failure=None
        except TimeoutError:
            return dict(last_proof or {},ok=False,file_verified=True if seen_new else None,format_verified=None,
                        code='export_verification_unavailable',error='The file verification expired.')
        time.sleep(min(.05,max(0,deadline-time.monotonic())))


def local_worker(request):
    if request['op']=='verify':return verify_local(request)
    path,namespace,key=resolve_path(request['filename'],request['pid'],request['created'])
    if request['op']=='resolve':
        return dict(ok=True,location=[namespace,key])
    if request['op']=='prepare':
        if not path.parent.is_dir():return dict(ok=False,code='export_file_unavailable',error='The destination directory does not exist.')
        return dict(ok=True,location=[namespace,key],baseline=capture(path,deadline=request['deadline']))
    raise ValueError('Unknown file worker operation.')


def worker(request,deadline,closed=None):
    seconds=deadline-time.monotonic()
    if seconds<=0:raise TimeoutError('The file verification deadline expired.')
    # The worker gets the same monotonic clock, with a small allowance to
    # terminate and serialize its final status before the parent deadline.
    request={**request,'deadline':deadline-min(.2,seconds*.1)}
    try:
        payload=json.dumps(request).encode('utf8')
        command=[sys.executable,__file__]
        flags=getattr(subprocess,'CREATE_NO_WINDOW',0)
        if closed is None:
            p=subprocess.run(command,input=payload,capture_output=True,timeout=seconds,creationflags=flags)
            output = p.stdout
        else:
            mxl.check(deadline,closed)
            # Only this private verification worker may be terminated. No
            # client-side UI operation or user file is interrupted or removed.
            with subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                  creationflags=flags) as p:
                try:
                    while True:
                        mxl.check(deadline,closed)
                        try:
                            output,_=p.communicate(input=payload,timeout=min(.1,max(.001,deadline-time.monotonic())))
                            break
                        except subprocess.TimeoutExpired:
                            payload=None
                except BaseException:
                    p.kill()
                    p.communicate()
                    raise
        if p.returncode:raise Unavailable('export_verification_unavailable','The file verification process did not finish.')
        return json.loads(output)
    except subprocess.TimeoutExpired as exc:raise TimeoutError('The file verification deadline expired.') from exc


if __name__=='__main__':
    try:result=local_worker(json.load(sys.stdin))
    except Unavailable as exc:result=exc.result()
    except (OSError,ValueError,RuntimeError) as exc:
        result=dict(ok=False,code='export_verification_unavailable',error=str(exc) or 'The filesystem is unavailable.')
    sys.stdout.buffer.write(json.dumps(result,ensure_ascii=False).encode('utf8'))
