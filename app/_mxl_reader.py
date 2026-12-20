"""Bounded, structural MXL8 reader and immutable spreadsheet presentation."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import codecs
import base64
import hashlib
import io
import mmap
import re
import struct
import sys
import time

class Unsupported(ValueError):
    pass


class Invalid(ValueError):
    pass


class FramedUnsupported(Unsupported):
    """The complete known container framing was consumed before refusal."""


class PresentationUnavailable(Unsupported):
    """A valid value has no proven displayed text in the file."""


class GeometryUnavailable(Unsupported):
    """The container is framed but its effective merge geometry is ambiguous."""


class Cancelled(RuntimeError):
    pass


def check(deadline, closed=None):
    if closed is not None and closed.is_set():
        raise Cancelled('The export request was cancelled.')
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError('The MXL reading deadline expired.')


_WS = re.compile(rb'\s*')
_ATOM = re.compile(rb'[^,{}]+')
_INTEGER = re.compile(rb'-?[0-9]+\Z')
_DECIMAL = re.compile(r'-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z')
_GUID = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z')
_BASE64 = re.compile(rb'[A-Za-z0-9+/]*={0,2}\Z')
_ADDRESS = re.compile(r'R([1-9]\d*)C([1-9]\d*)\Z')
_HEADER = b'MOXCEL\x00\x08\x00\x01\x00\x0c\x00\xef\xbb\xbf'
_BLOCK = 64 * 1024
_ZERO_GUID = '00000000-0000-0000-0000-000000000000'
_GANTT_GUID = 'e5fdc112-5c84-4a16-9728-72b85692b6e2'
STYLE_PALETTES = {0:'fonts', 1:'lines', 2:'lines', 3:'lines', 4:'lines', 5:'colors',
                  10:'colors', 11:'colors', 13:'colors', 23:'types', 24:'formats',
                  25:'controls', 32:'formats', 34:'masks', 35:'pictures'}


class Atom(str):
    """Unquoted token; do not confuse identifiers with stored display strings."""


class _Binary:
    pass


_BINARY = _Binary()


class Memory:
    def __init__(self, budget):
        self.budget = budget
        self.used = 0

    def retain(self, amount):
        self.used += amount
        if self.used > self.budget:
            raise Unsupported('The MXL model exceeds the snapshot memory budget.')


def _size(value, deadline=None, closed=None):
    """Conservative sizing of our acyclic sparse records, in constant stack space.

    Shared atoms/references may be counted twice. Unlike a generic deep_size
    this does not allocate another set proportional to the number of cells.
    """
    visited = 0
    def measure(item):
        nonlocal visited
        visited += 1
        if visited%128==0:check(deadline,closed)
        total = sys.getsizeof(item)
        if isinstance(item,dict):
            for k,v in item.items():
                total += measure(k)+measure(v)
        elif isinstance(item,(tuple,list)):
            for child in item:
                total += measure(child)
        return total
    check(deadline,closed)
    result = measure(value)
    check(deadline,closed)
    return result


class Reader:
    def __init__(self, source, deadline, budget, closed=None):
        self.source, self.n, self.p = source, len(source), len(_HEADER)
        self.deadline, self.budget, self.closed = deadline, budget, closed
        self.nodes = 0
        self.record_cost = 0
        self.memory = Memory(budget)
        self.detail = None
        self.picture_capture = None
        self.deferred_unsupported = []
        if (self.n < self.p or source[:7] != b'MOXCEL\0'
                or source[13:16] != b'\xef\xbb\xbf'):
            raise Unsupported('Unsupported MOXCEL container version.')
        major, minor, self.version = struct.unpack('<HHH', source[7:13])
        if (major, minor) != (8, 1) or self.version not in (9, 10, 11, 12):
            raise Unsupported('Unsupported MOXCEL container version.')

    def check(self):
        check(self.deadline, self.closed)

    def ws(self):
        self.p = _WS.match(self.source, self.p).end()

    def charge(self, amount):
        self.record_cost += amount
        if self.record_cost + self.memory.used > self.budget:
            raise Unsupported('The MXL record exceeds the available reading budget.')

    def _chunks(self, end):
        while self.p < end:
            self.check()
            stop = min(end, self.p + _BLOCK)
            chunk = self.source[self.p:stop]
            self.p = stop
            yield chunk

    def _binary_values(self, materialize, in_list):
        """A binary atom, or a list of its base64 chunks, without loading it."""
        count, padding = 0, 0
        capture = self.picture_capture
        digest = hashlib.sha256() if capture is not None else None
        remainder=b''
        size=0
        preview=bytearray()
        pixel_bytes=bytearray() if capture is not None and self.detail.get('pixels') else None
        self.p += len(b'#base64:')
        while True:
            m = _ATOM.match(self.source, self.p)
            if m:
                for chunk in self._chunks(m.end()):
                    chunk = chunk.translate(None, b' \t\r\n')
                    if not chunk:
                        continue
                    if not _BASE64.fullmatch(chunk) or padding and chunk.strip(b'='):
                        raise Invalid('Invalid MXL binary resource encoding.')
                    padding += len(chunk) - len(chunk.rstrip(b'='))
                    count += len(chunk)
                    if padding > 2:
                        raise Invalid('Invalid MXL binary resource padding.')
                    if digest is not None:
                        raw=remainder+chunk
                        end=len(raw)//4*4
                        try:data=base64.b64decode(raw[:end],validate=True)
                        except ValueError as exc:raise Invalid('Invalid MXL binary resource.') from exc
                        remainder=raw[end:]
                        digest.update(data);size+=len(data)
                        preview.extend(data[:max(0,65536-len(preview))])
                        if pixel_bytes is not None:
                            # Reserve the compressed resource and decoded raster
                            # jointly; a later pixel hash must not exhaust RAM.
                            if len(pixel_bytes)+len(data)>min(32*1024**2,self.budget-self.memory.used-self.record_cost):
                                pixel_bytes=None
                            else:pixel_bytes.extend(data)
            if not in_list:
                break
            self.ws()
            separator = self.source[self.p:self.p+1]
            self.p += 1
            if separator == b'}':
                break
            if separator != b',':
                raise Invalid('Invalid MXL binary resource delimiter.')
            self.ws()
            if self.source[self.p:self.p+1] in (b'', b'}', b','):
                raise Invalid('Missing MXL binary resource chunk.')
        if count % 4:
            raise Invalid('Invalid MXL binary resource length.')
        if digest is not None:
            if remainder:raise Invalid('Incomplete MXL binary resource.')
            info=dict(size=size,sha256=digest.hexdigest(),content_status='read')
            try:
                from PIL import Image
                with Image.open(io.BytesIO(pixel_bytes if pixel_bytes is not None else preview)) as img:
                    info.update(format=img.format,width=img.width,height=img.height)
                    if pixel_bytes is not None and img.format in ('PNG','JPEG','GIF','BMP','TIFF','WEBP'):
                        limit=min(8000000,max(0,(self.budget-self.memory.used-self.record_cost-len(pixel_bytes)*2)//16))
                        if (not getattr(img,'is_animated',False) and img.width*img.height<=limit):
                            self.check()
                            with img.convert('RGBA') as rgba:
                                info['pixels_sha256']=hashlib.sha256(rgba.tobytes()).hexdigest()
                            self.check()
            except (OSError,ValueError,ImportError,MemoryError,Image.DecompressionBombError if 'Image' in locals() else ValueError):
                pass  # Exact encoded bytes are still verified.
            capture.append(info)
        return _BINARY if materialize else None

    def _string(self, materialize):
        self.p += 1
        parts = [] if materialize else None
        decoder = codecs.getincrementaldecoder('utf-8')('strict')
        try:
            while self.p < self.n:
                self.check()
                stop = min(self.n, self.p + _BLOCK)
                end = self.source.find(b'"', self.p, stop)
                limit = stop if end < 0 else end
                if materialize:
                    self.charge(64 + 4 * (limit-self.p))
                chunk = decoder.decode(self.source[self.p:limit], final=end >= 0)
                if materialize:
                    parts.append(chunk)
                self.p = limit
                if end < 0:
                    continue
                self.p += 1
                if self.source[self.p:self.p+1] != b'"':
                    return ''.join(parts) if materialize else None
                if materialize:
                    self.charge(16)
                    parts.append('"')
                self.p += 1
                decoder.reset()
        except UnicodeError as exc:
            raise Invalid('Invalid UTF-8 in MXL.') from exc
        raise Invalid('Unterminated MXL string.')

    def value(self, materialize=True, depth=0):
        if depth > 80:
            raise Invalid('The MXL nesting is too deep.')
        self.nodes += 1
        if self.nodes % 128 == 0:
            self.check()
        self.ws()
        if self.p >= self.n:
            raise Invalid('The MXL file ended inside a value.')
        b = self.source[self.p]
        if b == 123:
            self.p += 1
            self.ws()
            if self.source[self.p:self.p+8] == b'#base64:':
                return self._binary_values(materialize, True)
            result = [] if materialize else None
            if materialize:
                self.charge(64)
            if self.source[self.p:self.p+1] == b'}':
                self.p += 1
                return result
            while True:
                item = self.value(materialize, depth+1)
                if materialize:
                    result.append(item)
                    self.charge(16)
                self.ws()
                sep = self.source[self.p:self.p+1]
                self.p += 1
                if sep == b'}': return result
                if sep != b',': raise Invalid('Invalid MXL record delimiter.')
        if b == 34:
            return self._string(materialize)
        if self.source[self.p:self.p+8] == b'#base64:':
            return self._binary_values(materialize, False)
        m = _ATOM.match(self.source, self.p)
        if not m: raise Invalid('Missing MXL value.')
        # Unlike a binary resource an atom is one bounded identifier/number.
        # Reject embedded quotes and whitespace rather than accepting two
        # malformed tokens as an arbitrary identifier.
        length = m.end()-self.p
        if length > self.budget//4:
            raise Unsupported('An MXL token is too large.')
        if materialize:
            self.charge(64+4*length)
        elif 64+4*length+self.memory.used+self.record_cost>self.budget:
            raise Unsupported('The MXL token exceeds the available reading budget.')
        raw = self.source[self.p:m.end()].strip()
        self.p = m.end()
        if not raw or re.search(rb'[\s"\x00-\x1f]', raw):
            raise Invalid('Invalid MXL atom.')
        try:
            if _INTEGER.fullmatch(raw):
                # Arbitrary-precision N values and date atoms are not counts.
                # Retain long or zero-padded data as lexemes. Structural
                # integers must separately pass the exact int checks below.
                digits = raw.lstrip(b'-')
                value = (Atom(raw.decode('ascii')) if len(raw)>30 or len(digits)>1 and digits.startswith(b'0')
                         else int(raw))
            else:
                value = Atom(raw.decode('utf-8'))
            return value if materialize else None
        except UnicodeError as exc:
            raise Invalid('Invalid MXL token.') from exc

    def begin(self):
        self.ws()
        if self.source[self.p:self.p+1] != b'{':
            raise Invalid('Missing MXL root.')
        self.p += 1
        self.first = True
        self.ended = False

    def _root_value(self):
        self.record_cost = 0
        if self.ended: raise StopIteration
        self.ws()
        sep = self.source[self.p:self.p+1]
        if sep == b'}':
            self.p += 1
            self.ws()
            if self.p != self.n: raise Invalid('Trailing bytes after MXL root.')
            self.ended = True
            raise StopIteration
        if not self.first:
            if sep != b',': raise Invalid('Invalid MXL root delimiter.')
            self.p += 1
        self.first = False

    def next(self, materialize=True):
        self._root_value()
        return self.value(materialize)

    def take(self, materialize=True):
        try: return self.next(materialize)
        except StopIteration as exc: raise Invalid('The MXL root is incomplete.') from exc

    def record(self, prefix, *, chart=False):
        """Read a record header, consuming and checking its remaining fields."""
        try:
            self._root_value()
        except StopIteration as exc:
            raise Invalid('The MXL root is incomplete.') from exc
        self.ws()
        if self.source[self.p:self.p+1] != b'{':
            raise Invalid('Expected an MXL record.')
        self.p += 1
        self.ws()
        if self.source[self.p:self.p+1] == b'}':
            self.p += 1
            return [], 0
        fields, count = [], 0
        while True:
            keep = count < prefix
            kind = fields[1] if chart and len(fields)>1 else None
            if kind==10 and count==12:
                self._chart_payload(str(fields[11]).lower()==_GANTT_GUID)
                item = None
            elif count>=12 and kind in (5,10):
                item = self.value(True,1)
                if type(item) is not int or (count==13 and item not in ((0,) if kind==10 else (0,1))):
                    raise Invalid('Invalid MXL drawing tail.')
            else:
                item = self.value(keep, 1)
            if keep:
                fields.append(item)
            count += 1
            self.ws()
            separator = self.source[self.p:self.p+1]
            self.p += 1
            if separator == b'}':
                return fields, count
            if separator != b',':
                raise Invalid('Invalid MXL record delimiter.')

    def _chart_mark(self, expected):
        self.ws()
        if self.source[self.p:self.p+1] != expected:
            raise Invalid('Invalid MXL chart delimiter.')
        self.p += 1

    def _chart_payload(self, gantt=False):
        """Known outer chart records; skip only their bounded opaque payload."""
        self._chart_mark(b'{')
        self.ws()
        start = self.p
        if gantt and self.source[self.p:self.p+1] == b'{':
            self.p += 1
            wrapped = self.value(True, 3) == 19
            if wrapped:
                self._chart_mark(b',')
                self._chart_mark(b'{')
                if self.value(True, 4) != 0:
                    raise Unsupported('Unrecognized MXL Gantt data header.')
                self._chart_mark(b',')
                self._chart_data(wrapped=True)
                for _ in range(31):
                    self._chart_mark(b',')
                    self.value(False, 3)
                self._chart_mark(b'}')
                self._chart_mark(b'}')
                return
            self.p = start
        self._chart_data()

    def _chart_data(self, *, wrapped=False):
        if self.value(True,2) != [11]:
            raise Unsupported('Unrecognized MXL chart header.')
        self._chart_mark(b',')
        self._chart_mark(b'{')
        version = self.value(True,3)
        lengths = ({74:{215:204}} if wrapped else
                   {74:{214:203,215:204,245:234,277:266},75:{222:203,289:270}})
        required = {(74,215),(74,245),(74,277),(75,289)}
        if type(version) is not int or version not in lengths:
            raise Unsupported('Unrecognized MXL chart data layout.')
        count = 1
        omitted = []
        while True:
            self.ws()
            separator = self.source[self.p:self.p+1]
            self.p += 1
            if separator == b'}':
                break
            if separator != b',':
                raise Invalid('Invalid MXL chart data delimiter.')
            self.ws()
            # Match both the final record size and the observed omitted
            # slot, not an independently optional token in any chart.
            if self.source[self.p:self.p+1]==b',' and count in lengths[version].values():
                omitted.append(count)
            else:
                self.value(False,3)
            count += 1
            if count>max(lengths[version]):
                raise Unsupported('Unrecognized MXL chart data field count.')
        if (count not in lengths[version] or omitted not in ([],[lengths[version][count]]) or
                (version,count) in required and omitted!=[lengths[version][count]]):
            raise Unsupported('Unrecognized MXL chart data field count.')
        self.ws()
        if self.source[self.p:self.p+1] != b'}':
            raise Invalid('Unexpected MXL chart payload fields.')
        self.p += 1

    def count(self, upper=None):
        v = self.take()
        if type(v) is not int or v < 0 or v > (self.n if upper is None else upper):
            raise Unsupported('Invalid MXL collection count or index.')
        return v

    def index(self):
        # A coordinate is not a collection length: sparse rows/columns
        # can legitimately have indices much larger than the file size.
        v = self.take()
        if type(v) is not int or v < 0:
            raise Unsupported('Invalid MXL coordinate or index.')
        return v

    def finish(self):
        while True:
            try: self.next(False)
            except StopIteration: return


@contextmanager
def reader(path, deadline, budget, closed=None):
    check(deadline, closed)
    with open(path, 'rb') as stream:
        if not stream.read(6) == b'MOXCEL': raise Invalid('Not an MXL file.')
        stream.seek(0)
        with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            r = Reader(data, deadline, budget, closed)
            r.begin()
            yield r


def _retain(r,key,value):
    if r.detail is not None:
        r.memory.retain(_size(value,r.deadline,r.closed)+64)
        r.detail[key]=value


def _natural(value):
    return type(value) is int and value >= 0


def _guid(value):
    return isinstance(value, str) and _GUID.fullmatch(value) is not None


def _text(value):
    return type(value) is str


def _counted(value, width, name):
    if (not isinstance(value, list) or not value or not _natural(value[0])
            or len(value) != 1 + width*value[0]):
        raise Invalid('Invalid MXL ' + name + ' collection.')
    return value


def _localized(value):
    if (not isinstance(value, list) or len(value) < 2 or value[0] != 1
            or not _natural(value[1]) or len(value) != 2+value[1]):
        raise Invalid('Invalid MXL localized string.')
    translations = {}
    for pair in value[2:]:
        if not isinstance(pair, list) or len(pair) != 2 or not all(_text(v) for v in pair):
            raise Invalid('Invalid MXL language/text pair.')
        if pair[0] in translations and translations[pair[0]] != pair[1]:
            raise Unsupported('Ambiguous MXL localized string.')
        translations[pair[0]] = pair[1]
    return value[2:]


def _selected_text(pairs, language):
    if not language:
        return None
    selected = {value for code, value in pairs if code == language}
    # The language table and the translations stored in a cell need not
    # contain the same languages. Missing translation is intentionally empty.
    return next(iter(selected), '') if len(selected) <= 1 else None


def _language(value, version=12):
    if (not isinstance(value, list) or len(value) < 5 or not _text(value[0])
            or not _text(value[1]) or type(value[2]) is not int
            or value[2] not in ((0,1) if version==12 else (1,)) or not _natural(value[3])
            or len(value) != 5 + value[3]*3 or value[-1] != 0
            or not all(_text(v) for v in value[4:-1])):
        raise Unsupported('Unrecognized MXL language settings.')
    declared = value[4:-1:3]
    # Cell translations may contain undeclared locales. The selector itself
    # must however identify a known declared language, or its display text
    # needs a platform witness rather than a guessed empty translation.
    return value[0] if value[0] in declared and len(set(declared))==len(declared) else None


def _typed(value):
    if not isinstance(value, list) or not value or not _text(value[0]):
        raise Invalid('Invalid MXL typed value.')
    tag = value[0]
    if tag == 'U' and len(value) != 1:
        raise Invalid('Invalid MXL undefined value.')
    if tag == 'S' and (len(value) != 2 or not _text(value[1])):
        raise Invalid('Invalid MXL string value.')
    if tag == 'B' and (len(value) != 2 or type(value[1]) is not int or value[1] not in (0,1)):
        raise Invalid('Invalid MXL boolean value.')
    if tag == 'N' and (len(value) != 2 or not (type(value[1]) is int
            or isinstance(value[1], Atom) and _DECIMAL.fullmatch(value[1]))):
        raise Invalid('Invalid MXL decimal value.')
    if tag == 'D':
        raw = str(value[1]) if len(value)==2 and (type(value[1]) is int or isinstance(value[1],Atom)) else ''
        if not re.fullmatch(r'[0-9]{14}',raw):
            raise Invalid('Invalid MXL date value.')
        try:
            datetime(int(raw[:4]),*(int(raw[i:i+2]) for i in range(4,14,2)))
        except ValueError as exc:
            raise Invalid('Invalid MXL date value.') from exc
    if tag == '#' and (len(value) < 2 or not _guid(value[1])):
        raise Invalid('Invalid MXL reference value.')
    return value


@dataclass(slots=True)
class Cell:
    mask: int
    style: int
    value: list | None = None
    localized: list | None = None
    known: bool = True
    max_style: int = 0
    formatted: list | None = None
    note: bool = False
    control: bool = False
    picture_parameter: str | None = None
    note_styles: tuple = ()
    drilldown: list | None = None
    drilldown_parameter: str | None = None
    note_text: list | None = None
    note_drawing: list | None = None


def _cell(cell, version, depth=0):
    if depth > 80:
        raise Invalid('The MXL cell nesting is too deep.')
    if (not isinstance(cell, list) or len(cell) < 2
            or not _natural(cell[0]) or not _natural(cell[1])):
        raise Invalid('Invalid MXL cell record.')
    mask, style = cell[:2]
    result = Cell(mask, style, max_style=style)
    if mask & ~(127 if version==12 else 62):
        # The record boundary is known, but an unknown field can change
        # its data/representation semantics. It is not an empty cell.
        result.known = False
        return result
    pos = 2

    def take():
        nonlocal pos
        if pos >= len(cell):
            raise Invalid('Incomplete MXL cell record.')
        value = cell[pos]
        pos += 1
        return value

    if mask & 1:
        if type(flag := take()) is not int or flag != 1 or take() is not _BINARY:
            raise Invalid('Invalid MXL cell control record.')
        result.control = True
    if mask & 2:
        result.value = _typed(take())
    if mask & 4:
        result.drilldown = _typed(take())
    if mask & 8:
        result.drilldown_parameter = take()
        if not _text(result.drilldown_parameter):
            raise Invalid('Invalid MXL drilldown parameter.')
    if mask & 64:
        result.picture_parameter = take()
        if not _text(result.picture_parameter):
            raise Invalid('Invalid MXL cell picture parameter.')
    if mask & 16:
        result.localized = _localized(take())
    if mask & 32:
        result.note=True
        result.note_text = _localized(take())
        flag = take()
        if type(flag) is not int or flag not in (0,1):
            raise Invalid('Invalid MXL note flag.')
        if flag:
            note = take()
            if not isinstance(note, list) or len(note) < 12 or note[1] != 6:
                raise Unsupported('Unrecognized MXL note drawing.')
            nested = _cell(note[0], version, depth+1)
            result.max_style = max(result.max_style, nested.max_style)
            result.note_styles = (nested.style, *nested.note_styles)
            result.note_drawing = note
    if mask & 16 and version >= 10:
        flag = take()
        if type(flag) is not int or flag not in (0,1):
            raise Invalid('Invalid MXL formatted text flag.')
        if flag:
            formatted = take()
            if (not isinstance(formatted, list) or len(formatted) != 3
                    or formatted[0] != 1 or type(formatted[2]) is not int):
                raise Unsupported('Unrecognized MXL formatted text record.')
            _localized(formatted[1])
            result.formatted=formatted
    if pos != len(cell):
        raise Invalid('Unexpected fields in an MXL cell.')
    return result


@dataclass(frozen=True, slots=True)
class Style:
    contains_value: bool = False
    fill_type: int = 0
    type_index: int | None = None
    format_index: int | None = None
    control_index: int | None = None
    picture_index: int = 0


def _presentation(cell, style, language, template=False):
    if not cell.known:
        raise Unsupported('Unrecognized MXL cell layout.')
    if cell.control:
        return (True if cell.mask & 18 or style.contains_value else None), None
    data = bool(cell.mask & 18 or style.contains_value)
    if not data:
        return False, ''
    # A localized plain string is proven for non-value text cells.
    # A stored S is the exact value of the string/display-text variants
    # observed in exports. Raw typed values/omitted defaults need 1C.
    if style.fill_type not in (0,1,2):
        return data, None
    if cell.value is not None and cell.localized is None and cell.value[0] == 'S':
        return data, cell.value[1].replace('\r\n','\n')
    if cell.localized is not None and cell.value is None and not style.contains_value:
        if template and style.fill_type in (1,2) and any(code=='' for code,_ in cell.localized):
            return data, None
        text = _selected_text(cell.localized, language)
        return data, None if text is None else text.replace('\r\n','\n')
    return data, None


@dataclass(frozen=True, slots=True)
class Grid:
    guid: str
    width: int
    styles: tuple
    boundary_style: int | None = None
    columns: tuple = ()
    format_index: int = 0
    outside: tuple = ()


def _grid(grid, *, detailed=False, version=11, memory=None):
    if (not isinstance(grid, list) or len(grid) < 4 or not _natural(grid[0])
            or not _natural(grid[1]) or version<12 and grid[1]!=0
            or not _guid(grid[2]) or not _natural(grid[3])
            or len(grid) != 4+grid[3]*2):
        raise Unsupported('Unrecognized MXL column grid.')
    last, styles, boundary = (-2 if version==12 else -1), set(), None
    guid=str(grid[2]).lower()
    if memory is not None:
        memory.retain(320+(grid[3]*128 if detailed or version==12 else grid[3]*64))
    columns, outside = [], []
    for i in range(4, len(grid), 2):
        col, style = grid[i:i+2]
        if type(col) is not int or not last < col or not _natural(style):
            raise Invalid('Invalid MXL column grid entries.')
        last = col
        if col<0 or col>=grid[0]:
            # A real multi-grid invoice has a final service style at width.
            # It is not a column and cannot inherit a cell value or picture.
            if version<12 and (col!=grid[0] or not grid[0] or guid==_ZERO_GUID or i+2!=len(grid)):
                raise Invalid('Invalid MXL column grid entries.')
            if col==grid[0]:
                boundary=style
            outside.append((col,style))
        else:
            styles.add(style)
            if detailed:columns.append((col,style))
    return Grid(guid, grid[0], tuple(sorted(styles)), boundary, tuple(columns), grid[1], tuple(outside))


def _names(value, *, footer=False):
    _counted(value, 2, 'footer dictionary' if footer else 'named item')
    # The concluding service dictionary also has numeric keys, for example
    # in an actual multi-grid report. It is not a second named-area table.
    if any(not (_text(name) or footer and _natural(name)) for name in value[1::2]):
        raise Invalid('Invalid MXL named item.')


def _picture(r, *, capture=None):
    previous=r.picture_capture
    if capture is None:
        capture = r.detail is not None and r.detail.get('images')
    captured=[] if capture else None
    r.picture_capture=captured
    try:fields, count = r.record(13)
    finally:r.picture_capture=previous
    if r.version == 9 and count == 8 and fields == [3,0,[0],'',-1,-1,1,0]:
        return None
    if (count not in (9,10,13) or fields[0] != 4 or type(fields[1]) is not int
            or not isinstance(fields[2], list) or not _text(fields[3])
            or any(type(v) is not int for v in fields[4:7]) or not _text(fields[-1])):
        raise Unsupported('Unrecognized MXL picture record.')
    kind, ref, name = fields[1:4]
    if r.version==12 and count==9 and kind in (0,1) and not name and fields[7:]==[0,'']:
        if kind==0 and ref==[0]:
            return None
        if kind==1 and len(ref)==2 and ref[0]==0 and _guid(ref[1]):
            return dict(resource=dict(kind='common_picture',uuid=str(ref[1]).lower()),
                        content_status='unavailable',_parameters=tuple(fields[4:8]))
    if (r.version==12 and count==13 and kind==2 and ref==[0] and name
            and all(type(value) is int for value in fields[7:12])):
        return dict(resource=dict(kind='platform_resource',uri=name,selector=fields[10]),
                    content_status='unavailable',_parameters=tuple(fields[4:12])+ (fields[12],))
    if (count!=10 or r.version==12 and (kind!=3 or ref!=[0] or name or fields[8:10]!=[0,'']) or fields[7]!=[_BINARY]
            or type(fields[8]) is not int):
        raise Unsupported('Unrecognized MXL picture record.')
    if captured is not None:
        if len(captured)!=1:raise Invalid('An MXL picture does not have one binary resource.')
        return dict(captured[0], _parameters=tuple(fields[4:7])+(fields[8],fields[9]))


def _style_fields(record):
    if (not isinstance(record,list) or not record or not _natural(record[0])
            or len(record)!=1+record[0].bit_count()):
        raise Invalid('Invalid MXL style dictionary record.')
    mask = record[0]
    return dict(zip((i for i in range(mask.bit_length()) if mask >> i & 1),record[1:]))


def _tail(r, defaults, cell_styles, drawing_styles):
    """Consume the known metadata and seven counted palettes, in order."""
    names=r.take();_names(names)
    printing_only = r.detail is not None and r.detail.get('printing_only')
    if not printing_only:
        _retain(r,'names',names)
    name, settings, area = r.take(), r.take(), r.take()
    if not _text(name) or not isinstance(settings, list) or not isinstance(area,list) or len(area)!=6:
        raise Unsupported('Unrecognized MXL document metadata.')
    _retain(r,'print_key',name)
    repeats = [r.take() for _ in range(4)]
    repeat_flag = r.take()
    repeat_grid = None
    if r.version==12 and (type(repeat_flag) is not int or repeat_flag not in (0,1)):
        raise Unsupported('Unrecognized MXL repeated column flag.')
    if r.version==12 and repeat_flag==1:
        guid = r.take()
        if not _guid(guid):
            raise Invalid('Invalid MXL repeated column grid.')
        repeat_grid = str(guid).lower()
    reserved_and_colors = [r.take() for _ in range(5)]
    if any(type(value) is not int for value in (*repeats,repeat_flag,*reserved_and_colors)):
        raise Invalid('Invalid MXL metadata flag.')
    _retain(r,'group_and_header_color_slots',reserved_and_colors[1:])
    _retain(r,'print_settings',(settings,area,repeats,repeat_grid))

    styles = []
    style_records=[] if r.detail is not None else None
    refs = {}
    style_count = r.count()
    for number in range(style_count+1):
        values = defaults if number==0 else _style_fields(r.take())
        for bit, index in values.items():
            palette = STYLE_PALETTES.get(bit)
            if (palette is None or bit in (32,34) and r.version<12
                    or bit in (2,3,4) and number in drawing_styles and number not in cell_styles):
                continue
            if not _natural(index):
                raise Invalid('Invalid MXL palette reference.')
            refs[palette] = max(refs.get(palette,-1),index)
        if values.get(22,0) not in (0,1) or not _natural(values.get(15,0)):
            raise Invalid('Invalid MXL cell style flags.')
        bool_bits = (16,32) if r.version<12 else (16,)
        if any(bit in values and (type(values[bit]) is not int or values[bit] not in (0,1)) for bit in bool_bits):
            raise Unsupported('Unrecognized MXL saved style flag.')
        styles.append(Style(values.get(22,0)==1, values.get(15,0),
                            values.get(23),values.get(24),values.get(25),values.get(35,0)))
        if style_records is not None:
            r.memory.retain(_size(values,r.deadline,r.closed)+32)
            style_records.append(values if number else {})
        r.memory.retain(128)
    counts = {'lines': r.line_count}
    palettes={} if r.detail is not None else None
    header_pictures = set()
    if printing_only:
        for cell in r.detail['headers']:
            if 0 < cell.style < len(style_records) and (index:=style_records[cell.style].get(35)):
                header_pictures.add(index)
    for palette in ('fonts','formats','types','controls','colors','pictures'):
        count = counts[palette] = r.count()
        recorded=[] if palettes is not None else None
        for index in range(count):
            if palette == 'pictures':
                picture=_picture(r, capture=index+1 in header_pictures if printing_only else None)
                if recorded is not None:
                    r.memory.retain(_size(picture,r.deadline,r.closed)+32)
                    recorded.append(picture)
                continue
            value = r.take()
            if palette == 'formats':
                _localized(value)
            elif palette == 'controls':
                if not _guid(value):
                    raise Invalid('Invalid MXL control type.')
            elif palette == 'types':
                if (not isinstance(value,list) or not value or value[0]!='Pattern'
                        or any(not isinstance(item,list) or not item or not _text(item[0])
                               for item in value[1:])):
                    raise Unsupported('Unrecognized MXL type description.')
                for item in value[1:]:
                    if item[0]=='#' and (len(item)<2 or not _guid(item[1])):
                        raise Invalid('Invalid MXL reference type.')
                    if item[0]=='N' and (len(item) not in (1,4)
                            or any(not _natural(v) for v in item[1:])):
                        raise Invalid('Invalid MXL number qualifiers.')
                    if item[0]=='S' and (len(item) not in (1,3)
                            or any(not _natural(v) for v in item[1:])):
                        raise Invalid('Invalid MXL string qualifiers.')
                    if item[0]=='D' and (len(item) not in (1,2)
                            or len(item)==2 and not _text(item[1])):
                        raise Invalid('Invalid MXL date qualifiers.')
                    if item[0]=='B' and len(item)!=1:
                        raise Invalid('Invalid MXL boolean type.')
            elif palette == 'fonts':
                if not isinstance(value,list) or len(value)<3 or value[0] not in (6,7,8):
                    # The palette record is counted and already consumed. A
                    # full footer can establish that this revision is complete.
                    r.deferred_unsupported.append('Unrecognized MXL font record.')
            elif palette == 'colors':
                if (not isinstance(value,list) or len(value) not in (3,4)
                        or value[0]!=len(value) or type(value[1]) is not int
                        or not isinstance(value[2],list)):
                    raise Unsupported('Unrecognized MXL color record.')
                payload=value[2]
                if (not payload or type(payload[0]) is not int or len(payload)>2
                        or len(payload)==2 and (value[1]!=3 or not _guid(payload[1]))
                        or len(value)==4 and type(value[3]) is not int):
                    raise Invalid('Invalid MXL color payload.')
            if recorded is not None:
                r.memory.retain(_size(value,r.deadline,r.closed)+32)
                recorded.append(value)
        if palettes is not None:palettes[palette]=recorded
    first, second = r.take(), r.take()
    if first==0 and second==0 and _text(r.take()) and r.take()==0:
        footer = r.take()
        length = 29
    elif r.version==12 and first==1 and second==0:
        footer, reserved, footer_text = r.take(), r.take(), r.take()
        if reserved!=0 or not _text(footer_text):
            raise Unsupported('Unrecognized MXL document footer.')
        length = 30
    else:
        raise Unsupported('Unrecognized MXL document footer.')
    if (not isinstance(footer,list) or len(footer)!=length or footer[0]!=3
            or any(type(value) is not int for value in footer[:4])):
        raise Unsupported('Unrecognized MXL print settings.')
    override_records = r.take()
    _names(override_records,footer=True)
    overrides = {}
    for slot, value in zip(override_records[1::2],override_records[2::2]):
        if not _natural(slot):
            continue
        if (isinstance(value,list) and len(value)==3 and value[:2]==[3,3] and
                isinstance(value[2],list) and len(value[2])==1 and type(value[2][0]) is int):
            if slot>=counts['colors'] or slot in overrides and overrides[slot]!=value:
                raise Invalid('Invalid MXL color palette override.')
        else:
            value = None
        if slot<counts['colors']:
            overrides[slot]=value
    if r.version==12:
        masks = [] if palettes is not None else None
        counts['masks'] = r.count()
        for _ in range(counts['masks']):
            value = r.take()
            _localized(value)
            if masks is not None:
                r.memory.retain(_size(value,r.deadline,r.closed)+32)
                masks.append(value)
        if palettes is not None:
            palettes['masks'] = masks
    if any(index >= counts[name]+(name=='pictures') for name,index in refs.items()):
        raise Invalid('An MXL style refers to a missing palette entry.')
    if r.detail is not None:
        r.detail.update(style_records=style_records,palettes=palettes,version=r.version)
        _retain(r,'color_overrides',overrides)
    for _ in range({9:5,10:5,11:6,12:6}[r.version]):
        flag = r.take()
        if type(flag) is not int or flag not in (0,1):
            raise Unsupported('Unrecognized MXL document footer flag.')
    try:
        r.next(False)
    except StopIteration:
        return styles, counts
    raise Invalid('Unexpected fields after the MXL footer.')


class GridWidths:
    """Minimum grid width in a sparse row interval."""
    def __init__(self, base, mapping):
        self.base=base
        self.rows=tuple(sorted(mapping))
        size=1
        while size<len(self.rows):size*=2
        self.size=size
        self.tree=[None]*(2*size)
        for i,row in enumerate(self.rows):
            self.tree[size+i]=mapping[row]
        for i in range(size-1,0,-1):
            a,b=self.tree[2*i:2*i+2]
            self.tree[i]=b if a is None else a if b is None else min(a,b)

    def minimum(self, first,last):
        l=bisect_left(self.rows,first)
        r=bisect_right(self.rows,last)
        found=self.base if r-l<last-first+1 else None
        l+=self.size;r+=self.size
        while l<r:
            if l&1:
                value=self.tree[l]
                found=value if found is None else min(found,value)
                l+=1
            if r&1:
                r-=1
                value=self.tree[r]
                found=value if found is None else min(found,value)
            l//=2;r//=2
        return found


@dataclass(slots=True)
class Structure:
    language: str | None
    rows_start: int
    row_count: int
    height: int
    width: int
    base: Grid
    variants: list
    mapping: dict
    styles: list
    ordinary: list
    exceptions: dict
    vertical: list
    horizontal: dict
    inherited_value: bool
    template: bool = False


def _groups(r, bound):
    stack = []
    records = [] if r.detail is not None else None
    for _ in range(r.count()):
        record, marker = r.take(), r.take()
        if (not isinstance(record,list) or len(record)!=6 or marker!=-1
                or any(type(x) is not int for x in record[:3]+record[4:])
                or not 0<=record[0]<=record[1]<bound or record[2]<0
                or record[4] not in (0,1) or record[5] not in (0,1,2)):
            raise Invalid('Invalid MXL grouping record.')
        names=_localized(record[3])
        start,end,depth = record[:3]
        if depth>len(stack):
            raise Invalid('Invalid MXL grouping depth.')
        previous = stack[depth] if depth<len(stack) else None
        del stack[depth:]
        if (previous is not None and previous[1]>=start
                or stack and not (stack[-1][0]<=start<=end<=stack[-1][1])):
            raise Invalid('Inconsistent MXL grouping ranges.')
        stack.append((start,end))
        if records is not None:
            group=dict(start=start+1,end=end+1,depth=depth,names=names,closed=bool(record[4]),placement=record[5])
            r.memory.retain(_size(group,r.deadline,r.closed)+64)
            records.append(group)
        if len(stack)*128>r.budget-r.memory.used:
            raise Unsupported('The MXL grouping exceeds the available reading budget.')
    return records


def _structure(r):
    """Parse the complete envelope before interpreting any display values."""
    if [r.take(),r.take(),r.take()] != [8,1,r.version]:
        raise Invalid('The MXL header and root versions differ.')
    languages = r.take()
    language = _language(languages,r.version)
    _retain(r,'language_settings',languages)
    defaults = r.take()
    if r.version<12 and (not isinstance(defaults,list) or len(defaults)!=2 or not all(_natural(v) for v in defaults)):
        raise Unsupported('Unrecognized MXL grid defaults.')
    defaults = _style_fields(defaults)
    _retain(r,'defaults',defaults)
    printing_only = r.detail is not None and r.detail.get('printing_only')
    lines = _counted(r.take(),3,'line')
    r.line_count = lines[0]
    for i in range(1,len(lines),3):
        if lines[i]!=1 or not isinstance(lines[i+1],list) or lines[i+2]!=0:
            raise Unsupported('Unrecognized MXL line record.')
    if r.detail is not None:_retain(r,'lines',[lines[i+1] for i in range(1,len(lines),3)])
    del lines
    background = r.count(1)
    if background:
        picture=_picture(r, capture=False if printing_only else None)
        if not printing_only:
            _retain(r,'background',picture)
    cell_styles, drawing_styles = {0}, set()

    def remember(indexes, used):
        for index in indexes:
            if index not in used:
                r.memory.retain(64)
                used.add(index)

    for _ in range(6):
        cell=_cell(r.take(),r.version)
        remember((cell.style,),cell_styles)
        remember(cell.note_styles,drawing_styles)
        if r.detail is not None:
            r.memory.retain(288+_size((cell.value,cell.localized,cell.formatted,cell.picture_parameter,cell.note_styles,
                                      cell.drilldown,cell.drilldown_parameter,cell.note_text,cell.note_drawing),
                                     r.deadline,r.closed))
            r.detail.setdefault('headers',[]).append(cell)
    mode, step = r.take(), r.take()
    if mode not in ((0,1) if r.version==12 else (0,)) or step not in ((2,3) if r.version==12 else (2,)):
        raise Unsupported('Unrecognized MXL row section.')
    _retain(r,'template_step',step)
    row_count = r.count()
    rows_start = r.p
    last_row = -1
    row_widths = []
    inherited_styles = {0}
    for _ in range(row_count):
        row,style,count = r.index(),r.index(),r.count()
        if row<=last_row:
            raise Invalid('MXL row indexes are not increasing.')
        last_row = row
        remember((style,),inherited_styles)
        remember((style,),cell_styles)
        position = r.p
        last = -1
        for _ in range(count):
            col = r.index()
            if col<=last:
                raise Invalid('MXL column indexes are not increasing.')
            last = col
            cell = _cell(r.take(),r.version)
            remember((cell.style,),cell_styles)
            remember(cell.note_styles,drawing_styles)
        r.memory.retain(192)
        row_widths.append((row,style,count,last+1,position))
    base = _grid(r.take(),detailed=r.detail is not None,version=r.version,memory=r.memory)
    if base.guid!=_ZERO_GUID:
        raise Unsupported('Unrecognized MXL base grid identifier.')
    height = r.index()
    if r.version<12 and last_row>=height:
        raise Invalid('An MXL row lies outside the document height.')
    variants, grids = [],{base.guid:base}
    for _ in range(r.count()):
        variant = _grid(r.take(),detailed=r.detail is not None,version=r.version,memory=r.memory)
        if variant.guid in grids:
            raise Invalid('Duplicate MXL grid identifier.')
        variants.append(variant)
        grids[variant.guid] = variant
    width = max(g.width for g in grids.values())
    mapping = {}
    for _ in range(r.count()):
        row,variant = r.index(),r.index()
        if row>=height or variant>=len(variants) or row in mapping:
            raise Invalid('Invalid MXL row-to-grid mapping.')
        mapping[row] = variants[variant]
        r.memory.retain(160)
    for grid in grids.values():
        remember(grid.styles,inherited_styles)
        remember((grid.format_index,),inherited_styles)
        remember(grid.styles,cell_styles)
        remember((grid.format_index,),cell_styles)
        remember((style for _,style in grid.outside),cell_styles)

    r.index()  # drawing service id/count, not the number of following records
    picture_ref = 0
    drawings=[] if r.detail is not None and not printing_only else None
    for _ in range(r.count()):
        prefix,count = r.record(14,chart=True)
        if (len(prefix)<12 or not _natural(prefix[1])
                or any(type(x) is not int for x in prefix[2:11])):
            raise Invalid('Invalid MXL drawing header.')
        kind = prefix[1]
        if kind not in (1,2,3,5,7,10):
            raise Unsupported('Unrecognized MXL drawing type.')
        if kind in (1,2,3,7) and count!=12 or kind in (5,10) and count!=14:
            raise Unsupported('Unrecognized MXL drawing layout.')
        drawing = _cell(prefix[0],r.version)
        remember((drawing.style,*drawing.note_styles),drawing_styles)
        if kind==5:
            if not _natural(prefix[11]) or not _natural(prefix[12]):
                raise Invalid('Invalid MXL drawing picture reference.')
            picture_ref=max(picture_ref,prefix[11])
        if kind==10 and not _guid(prefix[11]):
            raise Invalid('Invalid MXL chart identifier.')
        if drawings is not None:
            r.memory.retain(_size(prefix,r.deadline,r.closed)+64)
            drawings.append(prefix)
    if drawings is not None:r.detail['drawings']=drawings
    row_groups=_groups(r,height)
    column_groups=_groups(r,width)
    if r.detail is not None:
        r.detail.update(row_groups=row_groups,column_groups=column_groups)
    breaks = []
    if r.version==12:
        count = r.count()
        if r.detail is not None:r.memory.retain(64+count*64)
        for _ in range(count):
            position = r.take()
            if type(position) is not int:
                raise Invalid('Invalid MXL page separator.')
            if r.detail is not None:breaks.append(position)
    if r.detail is not None:r.detail['vertical_breaks']=breaks
    if (r.version<12 and r.take()!=0) or r.take()!=0:
        raise Unsupported('Unrecognized MXL pre-merge sections.')

    ordinary,exceptions,vertical,horizontal = [],{1:[],2:[]},[],{}
    items = _counted(r.take(),1,'merge')
    if items[0]:
        r.memory.retain(256+len(mapping)*128)
        widths = GridWidths(base.width,{row:grid.width for row,grid in mapping.items()})
        for item in items[1:]:
            if not isinstance(item,list) or len(item)!=5 or any(type(v) is not int for v in item):
                raise Invalid('Invalid MXL merge record.')
            c1,r1,c2,r2,flag = item
            if flag not in (0,1,2):
                raise Unsupported('Unrecognized MXL merge flag.')
            if r.version==12 and flag==0 and height<=r1<=r2 and 0<=c1<=c2<width:
                # Platform-resaved layouts can keep merges in unused rows.
                # These rectangles do not intersect the declared grid.
                continue
            if r.version==12 and flag==2 and 0<=r1==r2<height and 0<=c1<=c2:
                # A saved column-merge cancellation can extend past its
                # row's grid. Only its intersection can cancel real cells.
                c2=min(c2,widths.minimum(r1,r2)-1)
            if (not (0<=r1<=r2<height and 0<=c1<=c2<width)
                    or c2>=widths.minimum(r1,r2)):
                raise Invalid('An MXL merged area lies outside its grid.')
            (ordinary if flag==0 else exceptions[flag]).append((r1,c1,r2,c2))
            r.memory.retain(192)
        del widths
        r.memory.used -= 256+len(mapping)*128
    del items
    for item in _counted(r.take(),1,'global row merge')[1:]:
        if (not isinstance(item,list) or len(item)!=5 or any(type(v) is not int for v in item)
                or item[0]!=-1 or item[2]!=-1 or item[4]!=0 or not 0<=item[1]<=item[3]<height):
            raise Invalid('Invalid MXL global row merge.')
        vertical.append((item[1],item[3]))
        r.memory.retain(112)
    for item in _counted(r.take(),1,'global column merge')[1:]:
        if (not isinstance(item,list) or len(item)!=6 or any(type(v) is not int for v in item[:5])
                or item[1]!=-1 or item[3]!=-1 or item[4]!=0 or not _guid(item[5])):
            raise Invalid('Invalid MXL global column merge.')
        guid = str(item[5]).lower()
        if guid not in grids or not 0<=item[0]<=item[2]<grids[guid].width:
            raise Invalid('An MXL global column merge refers to an invalid grid or range.')
        horizontal.setdefault(guid,[]).append((item[0],item[2]))
        r.memory.retain(224)
    styles,counts = _tail(r,defaults,cell_styles,drawing_styles)
    if max(max(cell_styles),max(drawing_styles,default=0))>=len(styles) or picture_ref>counts['pictures']:
        raise Invalid('An MXL record refers to a missing style or picture.')
    for row,row_style,count,cols,position in row_widths:
        grid = mapping.get(row,base)
        outside_row=row>=height
        if not outside_row and cols<=grid.width:
            continue
        if r.version<12:
            raise Invalid('An MXL cell lies outside its row grid.')
        if outside_row and row_style and (styles[row_style].contains_value or
                styles[row_style].control_index is not None or styles[row_style].picture_index):
            raise Invalid('An MXL row with content lies outside the document height.')
        r.p,r.first,r.ended = position,False,False
        for _ in range(count):
            col = r.index()
            if not outside_row and col<grid.width:
                r.next(False)
                continue
            cell = _cell(r.take(),r.version)
            candidates = (styles[i] for i in (0,grid.format_index,row_style,cell.style))
            empty_text = (outside_row and col<grid.width and mode==1 and cell.mask==16
                          and cell.localized==[] and cell.formatted is None)
            if (cell.mask!=0 and not empty_text or
                    any(s.contains_value or s.control_index is not None or s.picture_index for s in candidates)):
                raise Invalid('An MXL cell with content lies outside its row grid.')
    r.memory.used -= 192*len(row_widths)
    if r.deferred_unsupported:raise FramedUnsupported(r.deferred_unsupported[0])
    return Structure(language,rows_start,row_count,height,width,base,variants,mapping,styles,
                     ordinary,exceptions,vertical,horizontal,
                     any(styles[i].contains_value for i in inherited_styles),bool(mode))


def validate_container(path, deadline=None, budget=128*1024**2, closed=None):
    """Structural proof is independent of rendering raw typed values."""
    with reader(path,deadline,budget,closed) as r:
        _structure(r)
        r.check()


class IntervalIndex:
    """Canonical interval tree; query one coordinate and an orthogonal range.

    Rectangles in any canonical bucket all cross its interval. Since merges
    may not overlap, their orthogonal intervals are disjoint in that bucket.
    A point/range query visits O(log M) buckets, not every merge in the sheet.
    """
    def __init__(self, rectangles, axis, deadline=None, closed=None, memory=None):
        self.axis = axis
        check(deadline,closed)
        if memory is not None and rectangles:
            memory.retain(len(rectangles)*(320+64*(2*len(rectangles)).bit_length()))
        self.edges = sorted({v for m in rectangles for v in (m[axis], m[axis+2]+1)})
        self.buckets = {}
        if not self.edges: return
        size = 1
        while size < len(self.edges)-1: size *= 2
        self.base = size
        buckets = defaultdict(list)
        for i, rect in enumerate(rectangles):
            if i%128==0: check(deadline,closed)
            start = bisect_left(self.edges,rect[axis])+size
            end = bisect_left(self.edges,rect[axis+2]+1)+size
            while start < end:
                if start&1: buckets[start].append(rect);start+=1
                if end&1: end-=1;buckets[end].append(rect)
                start//=2;end//=2
        other = 1-axis
        for i,(key, bucket) in enumerate(buckets.items()):
            if i%128==0: check(deadline,closed)
            bucket.sort(key=lambda m:m[other])
            if any(a[other+2] >= b[other] for a,b in zip(bucket,bucket[1:])):
                raise GeometryUnavailable('Overlapping MXL merged areas.')
            self.buckets[key] = (tuple(m[other] for m in bucket), tuple(bucket))

    def query(self, coordinate, lo, hi, deadline=None, closed=None):
        if not self.edges or coordinate < self.edges[0] or coordinate >= self.edges[-1]: return
        k = bisect_right(self.edges,coordinate)-1+self.base
        other = 1-self.axis
        while k:
            pair = self.buckets.get(k)
            if pair:
                starts, spans = pair
                i=max(0,bisect_right(starts,lo)-1)
                while i<len(spans) and starts[i]<=hi:
                    if i%128==0: check(deadline,closed)
                    span=spans[i]
                    if span[other+2]>=lo: yield span
                    i+=1
            k//=2

    def check_overlaps(self, rectangles, deadline, closed=None):
        # Check each starting point against every canonical bucket along its
        # path. A crossing rectangle is detected even in an ancestor bucket.
        for i, m in enumerate(rectangles):
            if i%128==0: check(deadline,closed)
            if any(other != m for other in self.query(m[self.axis], m[1-self.axis],m[3-self.axis],deadline,closed)):
                raise GeometryUnavailable('Overlapping MXL merged areas.')
        if len(set(rectangles)) != len(rectangles): raise GeometryUnavailable('Duplicate MXL merged areas.')


class AxisRanges:
    def __init__(self, ranges):
        self.ranges = tuple(sorted(ranges))
        self.starts = tuple(a for a,_ in self.ranges)
        if any(a[1]>=b[0] for a,b in zip(self.ranges,self.ranges[1:])):
            # The file itself may be valid: 1C can report different anchors
            # for the overlapping definitions. Do not invent a union/span.
            raise GeometryUnavailable('Overlapping MXL global merged ranges.')

    def at(self, coordinate):
        i=bisect_right(self.starts,coordinate)-1
        return self.ranges[i] if i>=0 and self.ranges[i][1]>=coordinate else None

    def intersect(self, first,last):
        i=max(0,bisect_right(self.starts,first)-1)
        while i<len(self.ranges) and self.ranges[i][0]<=last:
            a,b=self.ranges[i]
            if b>=first:
                yield a,b
            i+=1


class Rectangles:
    """Sparse rectangle queries, including ranges, without expanding cells."""
    def __init__(self, rectangles, r):
        self.r = r
        r.memory.retain(len(rectangles)*32)
        self.rectangles = tuple(sorted(rectangles))
        self.starts = tuple(v[0] for v in self.rectangles)
        self.index = IntervalIndex(rectangles,0,r.deadline,r.closed,r.memory)
        self.index.check_overlaps(rectangles,r.deadline,r.closed)

    def point(self,row,col):
        return next(self.index.query(row,col,col,self.r.deadline,self.r.closed),None)

    def intersect(self,rect):
        top,left,bottom,right = rect
        yield from self.index.query(top,left,right,self.r.deadline,self.r.closed)
        start=bisect_right(self.starts,top)
        end=bisect_right(self.starts,bottom)
        for i in range(start,end):
            if i%128==0:
                self.r.check()
            other=self.rectangles[i]
            if other[1]<=right and other[3]>=left:
                yield other


class GridAssignments:
    def __init__(self, structure, r):
        self.r = r
        self.base = structure.base
        self.mapping = structure.mapping
        r.memory.retain(512+len(self.mapping)*192)
        self.rows = tuple(sorted(self.mapping))
        self.by_grid = defaultdict(list)
        for row in self.rows:
            self.by_grid[self.mapping[row].guid].append(row)
        self.widths = GridWidths(self.base.width,{row:grid.width for row,grid in self.mapping.items()})

    def grid(self,row):
        return self.mapping.get(row,self.base).guid

    def count(self,guid,top,bottom):
        if guid is None:
            return bottom-top+1
        if guid==self.base.guid:
            return bottom-top+1-bisect_right(self.rows,bottom)+bisect_left(self.rows,top)
        rows=self.by_grid.get(guid,())
        return bisect_right(rows,bottom)-bisect_left(rows,top)

    def present(self,top,bottom):
        if top == bottom:
            return {self.grid(top)}
        first,last=bisect_left(self.rows,top),bisect_right(self.rows,bottom)
        found=set()
        if last-first<bottom-top+1:
            found.add(self.base.guid)
        if len(self.by_grid) < last-first:
            for i,(guid,rows) in enumerate(self.by_grid.items()):
                if i%128==0: self.r.check()
                if bisect_left(rows,top)<bisect_right(rows,bottom):
                    found.add(guid)
        else:
            for i in range(first,last):
                if i%128==0: self.r.check()
                found.add(self.mapping[self.rows[i]].guid)
        return found


class MergeGeometry:
    def __init__(self, structure, r):
        self.r=r
        self.grids=GridAssignments(structure,r)
        self.local=Rectangles(structure.ordinary,r)
        self.unrow=Rectangles(structure.exceptions[1],r)
        self.uncol=Rectangles(structure.exceptions[2],r)
        self.vertical=AxisRanges(structure.vertical)
        self.horizontal={guid:AxisRanges(ranges) for guid,ranges in structure.horizontal.items()}
        self.no_ranges=AxisRanges(())

    def _covered(self, exclusions, rect, guid=None):
        """Check cancellation of a region by disjoint exceptions, on its grid."""
        t,l,b,h=rect
        required=self.grids.count(guid,t,b)*(h-l+1)
        covered=0
        for a,c,d,e in exclusions.intersect(rect):
            covered+=self.grids.count(guid,max(t,a),min(b,d))*(min(h,e)-max(l,c)+1)
        return covered==required

    def _local_span(self,rect):
        t,l,b,h=rect
        # Local merges may replace global merges only where the corresponding
        # axis is cancelled. Verify the whole rectangle, not only its anchor.
        for a,z in self.vertical.intersect(t,b):
            if not self._covered(self.unrow,(max(t,a),l,min(b,z),h)):
                raise Unsupported('Conflicting local and global MXL row merges.')
        if self.horizontal:
            for guid in self.grids.present(t,b):
                for a,z in self.horizontal.get(guid,self.no_ranges).intersect(l,h):
                    if not self._covered(self.uncol,(t,max(l,a),b,min(h,z)),guid):
                        raise Unsupported('Conflicting local and global MXL column merges.')
        return rect

    def span(self,row,col):
        ordinary=self.local.point(row,col)
        if ordinary is not None:
            return self._local_span(ordinary)
        vrange=self.vertical.at(row)
        hrange=self.horizontal.get(self.grids.grid(row),self.no_ranges).at(col)
        v=vrange if vrange and not self.unrow.point(row,col) else None
        h=hrange if hrange and not self.uncol.point(row,col) else None
        if v is None and h is None:
            return None
        top,bottom=v or (row,row)
        left,right=h or (col,col)
        rect=(top,left,bottom,right)
        if right>=self.grids.widths.minimum(top,bottom):
            raise Unsupported('An effective MXL merge lies outside its grid.')
        if next(self.local.intersect(rect),None) is not None:
            raise Unsupported('Conflicting MXL merged areas.')
        if v:
            if next(self.unrow.intersect(rect),None) is not None:
                raise Unsupported('Inconsistent MXL row merge cancellation.')
        elif vrange and not self._covered(self.unrow,rect):
            raise Unsupported('Inconsistent MXL row merge cancellation.')
        if self.horizontal:
            for guid in self.grids.present(top,bottom):
                candidate=self.horizontal.get(guid,self.no_ranges).at(col)
                if h:
                    if candidate!=h or any(self.grids.count(guid,max(top,x[0]),min(bottom,x[2]))
                                            for x in self.uncol.intersect(rect)):
                        raise Unsupported('Inconsistent MXL column merges across row grids.')
                elif candidate and not self._covered(self.uncol,rect,guid):
                    raise Unsupported('Inconsistent MXL column merge cancellation.')
        return rect if top!=bottom or left!=right else None


class Draft:
    """A structurally proven model whose missing presentations are explicit."""
    def __init__(self,height,width,grid_height,grid_width,rows,merges,pending,budget,deadline=None,closed=None):
        self.height,self.width=height,width
        self.grid_height,self.grid_width=grid_height,grid_width
        self.rows,self.merges,self.pending=rows,merges,tuple(pending)
        self.size_bytes=_size((rows,merges,self.pending),deadline,closed)+512
        if self.size_bytes>budget:
            raise Unsupported('The MXL model exceeds the snapshot memory budget.')

    def finish(self,values=None,deadline=None,budget=128*1024**2,closed=None):
        check(deadline,closed)
        values={} if values is None else values
        if not isinstance(values,dict) or len(values)!=len(self.pending):
            raise PresentationUnavailable('The MXL file has unresolved displayed values.')
        for i,address in enumerate(self.pending):
            if i%128==0:check(deadline,closed)
            if type(values.get(address)) is not str:
                raise PresentationUnavailable('The MXL file has unresolved displayed values.')
        rows=self.rows
        retained=0
        if self.pending:
            retained=self.size_bytes+_size(values,deadline,closed)
            if retained>budget:
                raise PresentationUnavailable('The MXL presentations exceed the snapshot memory budget.')
            # Materialize only the final small sparse rows, not the physical grid.
            rows={}
            work=Memory(budget)
            work.retain(retained)
            for i,(row,cells) in enumerate(self.rows.items()):
                if i%128==0:
                    check(deadline,closed)
                if all(text is not None for _,text in cells):
                    work.retain(96)
                    rows[row]=cells
                    continue
                resolved=[]
                work.retain(128)
                for j,(col,text) in enumerate(cells):
                    if j%128==0:check(deadline,closed)
                    if text is None:
                        text=values[f'R{row}C{col}'].replace('\r\n','\n')
                    if text!='':
                        work.retain(96+sys.getsizeof(text))
                        resolved.append((col,text))
                if resolved:
                    rows[row]=resolved
        return Sheet(self.height,self.width,rows,self.merges,deadline,budget,closed,retained_bytes=retained)


def read_draft(path,deadline=None,budget=128*1024**2,closed=None):
    with reader(path,deadline,budget,closed) as r:
        structure=_structure(r)
        if structure.inherited_value:
            raise Unsupported('Unrecognized inherited MXL cell value style.')
        geometry=MergeGeometry(structure,r)
        # The style dictionaries follow the rows. A second streaming pass
        # avoids retaining all empty styled cells (or a whole token tree).
        r.p,r.first,r.ended=structure.rows_start,False,False
        rows,merges,pending={},[],[]
        height=width=0
        for _ in range(structure.row_count):
            row,style,count=r.index(),r.index(),r.count()
            grid=structure.mapping.get(row,structure.base)
            cells=[]
            for _ in range(count):
                col=r.index()
                cell=_cell(r.take(),r.version)
                if row>=structure.height or col>=grid.width:
                    continue
                data,text=_presentation(cell,structure.styles[cell.style],structure.language,structure.template)
                if data is None:
                    raise Unsupported('MXL data dimensions are unavailable.')
                if not data:
                    continue
                span=geometry.span(row,col)
                if span:
                    if span[:2]!=(row,col):
                        raise Unsupported('MXL data is stored inside another merged area.')
                    merges.append(tuple(v+1 for v in span))
                    r.memory.retain(192)
                height=max(height,(span[2] if span else row)+1)
                width=max(width,(span[3] if span else col)+1)
                if text is None:
                    address=f'R{row+1}C{col+1}'
                    pending.append(address)
                    r.memory.retain(sys.getsizeof(address)+32)
                if text is None or text:
                    cells.append((col+1,text))
                    r.memory.retain(sys.getsizeof(text)+96)
            if cells:
                rows[row+1]=cells
                r.memory.retain(128)
        r.check()
        draft=Draft(height,width,structure.height,structure.width,rows,merges,pending,budget,deadline,closed)
    check(deadline,closed)
    return draft


def read_model(path,deadline=None,budget=128*1024**2,closed=None):
    return read_draft(path,deadline,budget,closed).finish(deadline=deadline,budget=budget,closed=closed)


def coordinates(address):
    m = _ADDRESS.fullmatch(address or '') if isinstance(address, str) else None
    if not m: return None
    return tuple(map(int,m.groups()))


def bounds(area, start_address, max_cells, height, width):
    if type(max_cells) is not int or not 1<=max_cells<=10000:
        raise ValueError('max_cells must be an integer from 1 to 10000')
    top,left,bottom,right=1,1,height,width
    if area is not None:
        if not isinstance(area,str): raise ValueError('area must be a cell or rectangle such as R2C3:R8C5')
        parts=area.split(':')
        first=coordinates(parts[0]);last=coordinates(parts[-1])
        if not first or not last or len(parts)>2 or first[0]>last[0] or first[1]>last[1]:
            raise ValueError('area must be a cell or rectangle such as R2C3:R8C5')
        top,left=first;bottom,right=min(height,last[0]),min(width,last[1])
    start=(top,left) if start_address is None else coordinates(start_address)
    if start is None: raise ValueError('start_address must be a cell address such as R2C1')
    if bottom<top or right<left:
        if start_address is not None and start!=(top,left):
            raise ValueError('start_address is outside the document data bounds')
        return top,left,bottom,right,0,0,0
    if not(top<=start[0]<=bottom and left<=start[1]<=right):
        raise ValueError('start_address is outside the requested area or document data bounds')
    stride=right-left+1
    pos=(start[0]-top)*stride+start[1]-left
    total=(bottom-top+1)*stride
    return top,left,bottom,right,pos,min(total,pos+max_cells),total


class Sheet:
    def __init__(self, height, width, rows, merges, deadline=None, budget=128*1024**2, closed=None, *, retained_bytes=0):
        self.height,self.width=height,width
        self.merges=tuple(merges)
        check(deadline,closed)
        memory=Memory(budget)
        memory.retain(_size((rows,merges),deadline,closed)+retained_bytes+1024)
        all_index=IntervalIndex(merges,0,deadline,closed,memory)
        all_index.check_overlaps(merges,deadline,closed)
        memory.retain(192*len(merges))
        anchor={m[:2]:m for m in merges}
        used={}
        nonempty=[]
        for i,(row,cells) in enumerate(rows.items()):
            if i%128==0:check(deadline,closed)
            cols=[];entries=[]
            memory.retain(256)
            for j,(col,text) in enumerate(cells):
                if j%128==0:check(deadline,closed)
                match=next(all_index.query(row,col,col,deadline,closed),None)
                if match and match[:2]!=(row,col):
                    raise Unsupported('A nonempty MXL cell is covered by another merged area.')
                merge=anchor.get((row,col))
                memory.retain(112)
                entry=(row,col,text,merge)
                cols.append(col);entries.append(entry)
                if merge: nonempty.append(merge)
            used[row]=(tuple(cols),tuple(entries))
        self.rows=used
        memory.retain(32*len(used)+192*len(nonempty))
        self.row_ids=tuple(sorted(used))
        self.anchor_text={(r,c):t for r,(_,entries) in used.items() for _,c,t,m in entries if m}
        self.top_index=IntervalIndex(nonempty,0,deadline,closed,memory)
        self.left_index=IntervalIndex(nonempty,1,deadline,closed,memory)
        self.size_bytes=_size((self.rows,self.row_ids,self.merges,self.anchor_text,
                self.top_index.__dict__,self.left_index.__dict__),deadline,closed)+512
        if self.size_bytes>budget:raise Unsupported('The MXL snapshot exceeds the configured memory budget.')
        check(deadline,closed)

    def page(self,start_address=None,max_cells=1000,area=None,deadline=None,closed=None):
        check(deadline,closed)
        top,left,bottom,right,start,end,total=bounds(area,start_address,max_cells,self.height,self.width)
        out=dict(ok=True,rows=[],complete=end==total,next_address=None,scanned_cells=end-start,
                 nonempty_cells=0,dimensions=dict(rows=self.height,columns=self.width),merged_cells_identified=True)
        if area is not None:out['area']=area
        if not total:return out
        stride=right-left+1
        a,b=divmod(start,stride);u,v=divmod(end-1,stride)
        a+=top;u+=top;b+=left;v+=left
        segments=[(a,b,u,v)] if a==u else [(a,b,a,right),(a+1,left,u-1,right),(u,left,u,v)]
        found={}
        def add(r,c,t,m):
            rr,cc=max(r,top),max(c,left)
            if rr>bottom or cc>right or (m and (m[2]<top or m[3]<left)):return
            i=(rr-top)*stride+cc-left
            if start<=i<end:found[(r,c)]=(i,r,c,t,m)
        for r1,c1,r2,c2 in segments:
            if r1>r2:continue
            check(deadline,closed)
            for j in range(bisect_left(self.row_ids,r1),bisect_right(self.row_ids,r2)):
                row=self.row_ids[j];cols,entries=self.rows[row]
                for entry in entries[bisect_left(cols,c1):bisect_right(cols,c2)]:add(*entry)
            if r1<=top<=r2:
                for m in self.top_index.query(top,c1,c2,deadline,closed):
                    if m[0]<top:add(m[0],m[1],self.anchor_text[m[:2]],m)
            if c1<=left<=c2:
                for m in self.left_index.query(left,r1,r2,deadline,closed):
                    if m[1]<left:add(m[0],m[1],self.anchor_text[m[:2]],m)
        groups={}
        for _,r,c,text,merge in sorted(found.values()):
            cell=dict(address=f'R{r}C{c}',text=text)
            if merge:cell.update(row_span=merge[2]-r+1,column_span=merge[3]-c+1)
            if r not in groups:
                groups[r]=dict(row=r,cells=[]);out['rows'].append(groups[r])
            groups[r]['cells'].append(cell)
        out['nonempty_cells']=len(found)
        if end<total:out['next_address']=f'R{end//stride+top}C{end%stride+left}'
        check(deadline,closed)
        return out
