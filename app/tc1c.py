# -*- coding: utf-8 -*-
"""tc1c — клиент тест-клиента 1С:Предприятие напрямую, без тест-менеджера.

Пайплайн: intro -> при необходимости NTLM -> сессия -> бинарные команды.
Кадры собираются программно (build_frame): голова + ключ + хвост, подстановка GUID сессии.
"""
import socket, re, base64, uuid, struct, time, os, sys
import getpass
import select
import threading
from contextvars import ContextVar
from typing import NamedTuple
if os.name == 'nt':
    import sspi, sspicon, win32security
else:
    sspi = sspicon = win32security = None
from _collection import decode_collection, object_handles, _string_layout
from guids import GET_ACTIVE_WINDOW, SET_FILE_DIALOG_RESULT, CLEAR_FILE_DIALOG_RESULT, GET_PERFORMANCE
import guids as G
import _protocol_stats

PERF_MIDDLE = b'\xe1\x82\xcb\x55'
PERF_CLEAR = b'\xe2\x82\xcb\x55'

TR = bytes.fromhex('6653b2a6')
_WIRE_ESCAPE = bytes.fromhex('6552b1a5')
TOK_GUID = b'671507fd-50a9-4b63-b70e-58b3d364f48f'
SESS_BLOCK = b'3ace6d91-51bb-4344-9388-c8105ad4ad11'
NETWORK_GREETING = bytes.fromhex('53f5c61a7b')
KEEPALIVE = bytes.fromhex('214754b3')
COMMAND_OBSERVERS = ContextVar('command_observers', default=())
REPLY_OBSERVERS = ContextVar('reply_observers', default=())
SCENARIO_WITNESSES = ContextVar('scenario_command_witnesses', default=())
ACTION_PREFLIGHT = ContextVar('action_preflight', default=None)
READ_BUDGETS = ContextVar('observation_read_budgets', default=())
STRICT_COMPOSITION = ContextVar('strict_ui_composition', default=False)
DEFER_TRANSPORT_CLEANUP = ContextVar('defer_transport_cleanup', default=False)
UI_COMPOSITION = ContextVar('ui_composition', default=None)
FILE_QUEUE_EXPLICIT = ContextVar('explicit_file_dialog_command', default=False)
FILE_QUEUE_RESERVE = ContextVar('reserve_file_dialog_queue', default=False)
WINDOW_STARTUP_READ = ContextVar('verified_startup_window_read', default=None)
WINDOW_STARTUP_ERRORS = frozenset({
    'Ошибка подключения к клиенту тестирования. Отсутствует подходящий клиент тестирования.',
    'Cannot connect to the test client. Cannot find a test client with matching version and ID.',
})
_FILE_QUEUE_READ_MOVES = frozenset({G.GOTO_ROW, G.GOTO_FIRST_ROW, G.GOTO_LAST_ROW,
                                  G.GOTO_NEXT_ROW, G.GOTO_PREVIOUS_ROW})


class TemporaryFileAnswerPending(RuntimeError):
    code = 'file_dialog_answer_pending'

    def __init__(self):
        super().__init__('Clear the temporary file dialog answer before another UI action.')

    def result(self):
        return dict(ok=False, code=self.code, error=str(self), suggested_action='clear_file_dialog_result')


class UnsettledAction(ConnectionError):
    """An action phase was possibly accepted without a confirmed commit."""
    def __init__(self):
        super().__init__('A previous UI action is unresolved. Start a new client or reconnect to a proven new session; verify its effect separately.')

    def result(self):
        return dict(ok=False, code='ui_action_unsettled', error=str(self),
                    suggested_action='connect', reconnect_required=True)


def check_composition(client):
    """A verified UI composition must not resume after a lost reply."""
    if client is not None and vars(client).get('_ui_action_unsettled'):
        raise UnsettledAction()
    if not STRICT_COMPOSITION.get():
        return
    if (getattr(client, '_pending', 0) or getattr(client, '_pending_uncertain', False)
            or getattr(client, '_interrupted', False)):
        raise ConnectionError('The previous command reply is unresolved. No further UI command was sent.')
    deadline = getattr(client, '_io_deadline', None)
    if deadline is not None and time.monotonic() >= deadline:
        raise CommandNotSentTimeout('The UI composition deadline expired before sending the next command.')
    scope = UI_COMPOSITION.get()
    if scope is not None:
        scope.guard_transport(client)

# ---------- кодек значений ----------
def decode_exception_message(raw):
    """Read the message following the two GUIDs in a 1C exception reply."""
    if raw[:2] != b'\x43\x95' or not raw.endswith(TR):
        return None
    if raw[18:20] == b'\xc0\x55':
        offset = 36
    elif raw[18:19] == b'\xd5':
        offset = 35
    else:
        return None
    layout = _string_layout(raw, offset)
    if layout is None:
        return None
    header, size, encoding = layout
    if size > 4096 or offset + size > len(raw) - len(TR):
        return None
    try:
        return raw[offset + header:offset + size].decode(encoding)
    except UnicodeDecodeError:
        return None


def enc_int(n):
    if 0 <= n <= 0xff:   return b'\x8b' + struct.pack('<B', n)
    if 0 <= n <= 0xffff: return b'\x8d' + struct.pack('<H', n)
    return b'\x8f' + struct.pack('<i', n)

import datetime as _dt
def enc_date(y, m, d, hh=0, mm=0, ss=0):
    """Дата -> тег f1 + int64 LE (секунды от 0001-01-01)*10000."""
    secs = int((_dt.datetime(y,m,d,hh,mm,ss) - _dt.datetime(1,1,1)).total_seconds())
    return b'\xf1' + (secs*10000).to_bytes(8,'little')
def dec_date(b8):
    """8 байт LE (после тега f1) -> datetime."""
    v = int.from_bytes(b8,'little')//10000
    return _dt.datetime(1,1,1)+_dt.timedelta(seconds=v)
def enc_str(s):
    b = s.encode('utf-16le')       # длина — в кодовых единицах UTF-16, а не в символах
    return b'\xf7' + bytes([len(b) // 2]) + b
def enc_ascii(s): b=s.encode('latin1'); return b'\xda'+bytes([len(b)])+b

def value_size(b, i=0):
    """Сколько байт занимает закодированное значение в кадре, начиная с позиции i.
    Строка: тег + длина + данные, где длина в БАЙТАХ у ASCII (_a len8 / _b len16) и в
    КОДОВЫХ ЕДИНИЦАХ у UTF-16 (_7 len8 / _8 len16, по 2 байта на единицу). Число: 8b/8d/8f,
    дата: f1 + 8. 0 — тег не распознан. Без этого сдвиг курсора по кадру «на глаз» теряет
    следующие элементы коллекции."""
    if i >= len(b):
        return 0
    t = b[i]
    if t == 0x8b: return 2
    if t == 0x8d: return 3
    if t == 0x8f: return 5
    if t == 0xf1: return 9
    layout = _string_layout(b, i)
    return layout[1] if layout else 0

def _plausible_str(s):
    """Правдоподобная строка 1С: почти нет символов CJK-диапазона (>=0x2000). Много таких =
    ложный захват тега строки в бинарных данных (даёт сдвиг потока и «иероглифы»)."""
    if not s:
        return True
    return sum(1 for ch in s if ord(ch) >= 0x2000) <= len(s) * 0.2

def decode_stream(b, start=0):
    i=start; out=[]
    while i < len(b):
        t=b[i]
        if t & 15 in (9, 12) and (layout := _string_layout(b, i)) and i + layout[1] <= len(b):
            prefix, size, encoding = layout
            out.append(('ustr' if encoding == 'utf-16le' else 'str', b[i+prefix:i+size].decode(encoding, 'replace')))
            i += size
        elif t>=0x90 and (t&0x0f)==0x0a and i+1<len(b):      # ASCII1: 9a/ba/da/fa (len8)
            n=b[i+1]; out.append(('str', b[i+2:i+2+n].decode('latin1','replace'))); i+=2+n
        elif t>=0x90 and (t&0x0f)==0x0b and i+2<len(b):     # ASCII2: 9b/bb/db/fb (len16 LE)
            n=struct.unpack_from('<H',b,i+1)[0]; out.append(('str', b[i+3:i+3+n].decode('latin1','replace'))); i+=3+n
        elif t>=0x90 and (t&0x0f)==0x07 and i+1<len(b):     # UTF-16: 97/b7/d7/f7 (len8)
            n=b[i+1]; s=b[i+2:i+2+n*2].decode('utf-16le','replace')
            if _plausible_str(s): out.append(('ustr', s)); i+=2+n*2
            else: out.append(('raw','%02x'%t)); i+=1     # ложный захват тега в бинарных данных
        elif t>=0x90 and (t&0x0f)==0x08 and i+2<len(b):     # UTF-16 длинная: _8 (len16 LE, предв.)
            n=struct.unpack_from('<H',b,i+1)[0]; s=b[i+3:i+3+n*2].decode('utf-16le','replace')
            if _plausible_str(s): out.append(('ustr', s)); i+=3+n*2
            else: out.append(('raw','%02x'%t)); i+=1
        elif t==0x8b and i+1<len(b): out.append(('int', b[i+1])); i+=2
        elif t==0x8d and i+2<len(b): out.append(('int', struct.unpack_from('<H',b,i+1)[0])); i+=3
        elif t==0x8f and i+4<len(b): out.append(('int', struct.unpack_from('<i',b,i+1)[0])); i+=5
        elif t==0xf1 and i+8<len(b):                        # дата: f1 + int64 LE (сек*10000)
            v=int.from_bytes(b[i+1:i+9],'little')//10000
            try:
                import datetime as _d; out.append(('date', str(_d.datetime(1,1,1)+_d.timedelta(seconds=v))))
            except Exception: out.append(('date', v))
            i+=9
        else: out.append(('raw','%02x'%t)); i+=1
    return out

# ---------- программный сборщик кадров ----------
OPCODE_GUID = '102301e1-f311-4cbb-acb2-9dbfa0aeb4bd'
FIX_HEAD = b'\x81\x84\x83\x81\xcb\x53\x81'   # FIX-блок, далее байт a3(действие)/a1(коммит) + cb 23 95

def _enc_key(key):
    """Ключ-получатель, семейство 9_: ASCII (9a<256 / 9b>=256) если строка latin1
    (ключи окон MainFrame[guid]/SecondaryFrame[guid]), иначе UTF-16 (97<256 / 98>=256)
    для ключей с кириллицей (EditField[ПолеТекст] и т.п.)."""
    return _enc_like(0x90, key)

def _percall_guid(per_call):
    """GUID получателя кадра (handle объекта). Мусор ловим здесь: дальше стоит uuid.UUID, и он
    падал ValueError'ом, из которого не видно, какой параметр неверен."""
    if per_call is None:
        return uuid.UUID(str(uuid.uuid4())).bytes_le
    try:
        return uuid.UUID(str(per_call)).bytes_le
    except (ValueError, AttributeError, TypeError):
        raise ValueError('handle: expected the object handle (a GUID) returned by find_objects, '
                         'got %r' % (per_call,))

def build_command(session, counter, method_guid, key, per_call=None, commit=False, result='scalar'):
    """Собрать бинарный командный кадр БЕЗ аргументов (read/no-arg методы).
    Для методов с аргументами обрамление значения метод-специфично (mk_* хелперы).
      session   - GUID сессии (из connect)
      counter   - счётчик команды (int16 LE), инкрементируется
      method_guid - GUID метода из реестра
      commit    - False: кадр действия (хвост 88..a3-контекст); True: коммит (2-й кадр state-команд)
    """
    import struct as _s
    out = bytearray(b'\x41\x95')
    out += uuid.UUID(session).bytes_le
    out += b'\x8d' + _s.pack('<H', counter & 0xffff)
    out += b'\x81\x85\x95'
    out += uuid.UUID(OPCODE_GUID).bytes_le
    out += FIX_HEAD + (b'\xa1' if commit else b'\xa3') + b'\xcb\x23\x95'
    out += uuid.UUID(method_guid).bytes_le
    out += b'\xd5'
    out += _percall_guid(per_call)
    out += _enc_key(key)
    # хвост зависит от типа результата:
    #   'scalar'     — скаляр/булево: 88 81 81 e1 + 3×0x20 (CurrentVisible/Enable/ReadOnly, ToolTip)
    #   'collection' — коллекция: 88 81 81 e0 4b 55 + 4×0x20 (GetContextMenu, GetSelectedRows)
    lead = b'\x81' if commit else b'\x88'
    if result == 'collection':
        out += lead + b'\x81\x81\xe0\x4b\x55\x20\x20\x20\x20'
    else:
        out += lead + b'\x81\x81\xe1\x20\x20\x20'
    out += TR
    return bytes(out)

# ---------- обобщённый программный сборщик кадров ----------
# lead (3 байта) и байт действия (a3/a1) — ДВЕ независимые оси:
#   read     lead 88 81 81, act a3  — геттер без побочного эффекта
#   action   lead 88 82 81, act a3  — мутатор/навигация/ввод (с аргументом или без)
#   read818  lead 81 81 81, act a3  — спец-геттер (GetChoiceListPresentation и родств.)
#   commit   lead 81 81 81, act a1  — 2-й кадр state-команды (коммит)
LEAD = {'read': b'\x88\x81\x81', 'action': b'\x88\x82\x81',
        'read818': b'\x81\x81\x81', 'commit': b'\x81\x81\x81',
        'wait': b'\x88\x81'}   # WaitForDropListGeneration: 2-байтовый lead + int-таймаут в middle

def mk_wait(timeout):
    """Аргумент WaitForDropListGeneration: int8/int16 таймаут + маркер результата e1.
    Идёт после 2-байтового lead 'wait' (88 81): 8b<t8>e1 (<256) / 8d<t16>e1 (иначе)."""
    if type(timeout) is not int or not 0 <= timeout <= 65535:
        raise ValueError('timeout must be an integer from 0 to 65535')
    t = timeout
    return (b'\x8b' + bytes([t]) if t < 256 else b'\x8d' + struct.pack('<H', t)) + b'\xe1'

def _pad_len(middle):
    """Число хвостовых 0x20: 4 при коллекции/списке (e0 4b ..) или суффиксе cb 55, иначе 3."""
    if b'\x4b\x53' in middle or b'\x4b\x55' in middle or b'\x4b\x4e' in middle \
       or middle.endswith(b'\xcb\x55'):
        return 4
    return 3

def build_frame(session, counter, method_guid, key, kind='read', middle=b'', per_call=None, pad=None):
    """Собрать любой командный кадр программно (голова+ключ+хвост).
      kind   - 'read' (геттер 88 81 81 a3) | 'action' (мутатор 88 82 81 a3)
               | 'read818' (спец-геттер 81 81 81 a3) | 'commit' (коммит 81 81 81 a1)
      middle - байты между lead и хвостовыми 0x20: маркер результата (e1/e0 4b 55/e2/cb 55…)
               и/или закодированный аргумент (см. mk_* ниже). Для no-arg read: b'\\xe1' или
               b'\\xe0\\x4b\\x55'. Пусто (b'') = действие без результата/аргумента.
      pad    - переопределить число хвостовых 0x20 (по умолчанию по _pad_len).
    """
    import struct as _s
    commit = (kind == 'commit')
    out = bytearray(b'\x41\x95')
    out += uuid.UUID(session).bytes_le
    # счётчик: натуральная ширина — 8b+int8 (<256) / 8d+int16 (иначе)
    c = counter & 0xffff
    out += (b'\x8b' + bytes([c])) if c < 256 else (b'\x8d' + _s.pack('<H', c))
    out += b'\x81\x85\x95'
    out += uuid.UUID(OPCODE_GUID).bytes_le
    out += FIX_HEAD + (b'\xa1' if commit else b'\xa3') + b'\xcb\x23\x95'
    out += uuid.UUID(method_guid).bytes_le
    out += b'\xd5'
    out += _percall_guid(per_call)
    out += _enc_key(key) if key is not None else b'\x81'   # key=None -> nil-получатель (сессионные команды)
    out += LEAD[kind]
    out += middle
    out += b'\x20' * (pad if pad is not None else _pad_len(middle))
    out += TR
    return bytes(out)

# --- маркеры результата и обёртки аргументов (middle-байты) ---
RES_SCALAR     = b'\xe1'              # скаляр/булево
RES_COLLECTION = b'\xe0\x4b\x55'      # коллекция (ContextMenu, SelectedRows, дети…)
RES_E2         = b'\xe2'              # спец-скаляр (ЗаголовокОтображается, GotoNextItem)
RES_HTML       = b'\xcb\x55'          # суффикс чтения документа (HTML/область)

def mk_input_text(value):
    """Аргумент ВвестиТекст: e0 41 81 81 + значение семейства b_ (ba ASCII / b7 UTF-16)."""
    return b'\xe0\x41\x81\x81' + _enc_like(0xb0, value)

def mk_choice(value):
    """Аргумент выбора из списка/меню/выпадающего (тип аргумента «Строка, Число»):
    строка = ПРЕДСТАВЛЕНИЕ -> e0 4b 53 + значение семейства 9_ (9a ASCII / 97 UTF-16);
    число  = ИНДЕКС (с 0)  -> mk_choice_index (маркер e0 4b 4e + байт 0x81+индекс;
    маркер 4e = число, 53 = строка)."""
    if not isinstance(value, str):
        return mk_choice_index(value)
    return b'\xe0\x4b\x53' + _enc_like(0x90, value)

def mk_goto_value(value):
    """Аргумент ПерейтиКЗначению (полоса регулирования): e0 4b 4e + число (проценты 0..100).
    Маркер 4e (не 53 как у mk_choice)."""
    return b'\xe0\x4b\x4e' + (enc_int(int(value)) if not isinstance(value, str) else _enc_like(0x90, value))

def mk_choice_index(index):
    """Аргумент ВыполнитьВыборИзСписка/ИзМеню (модальный диалог на ТестируемойФорме):
    e0 4b 4e + один байт (0x81 + индекс). Индекс 0 -> 0x81, 1 -> 0x82, ...
    Начиная с 10 число кодируется явным int (8b/8d/8f), как в
    ПерейтиКЗначению (тот же маркер e0 4b 4e)."""
    i = int(index)
    return b'\xe0\x4b\x4e' + (bytes([0x81 + i]) if 0 <= i <= 9 else enc_int(i))

# Типы значений в аргументе «Вложения» ВвестиHTMLДокумента (GUID типов платформы).
_STRUCT_TYPE  = uuid.UUID('4238019d-7e49-4fc9-91db-b6b951d5cf8e').bytes_le
_PICTURE_TYPE = uuid.UUID('87126200-3e98-44e0-b931-ccb1d7edc497').bytes_le
HTML_ATT_PAD = 9        # хвостовых 0x20 у кадра ВвестиHTMLДокумента со вложениями

def _enc_bytes(hi, b):
    """Binary string: _a + u8 / _b + u16 / _c + u64 length."""
    if len(b) < 256:
        return bytes([hi | 0x0a, len(b)]) + b
    width, low = (2, 11) if len(b) <= 65535 else (8, 12)
    return bytes([hi | low]) + len(b).to_bytes(width, 'little') + b

def _enc_collection_count(count):
    """Collection size: compact c1..ca for 0..9, otherwise cb/cd/cf + integer."""
    if count < 10:
        return bytes([0xc1 + count])
    size = enc_int(count)
    return bytes([size[0] | 0x40]) + size[1:]

def mk_attachments(attachments):
    """Аргумент «Вложения» (Структура {имя: Картинка}):
    23 95 + type-GUID структуры + число пар (c1..ca / cb / cd / cf) + пары.
    Пара: <c0|20 20 20 e0> 4b 53 + имя(9_) + eb 23 95 + type-GUID картинки
    + c2 c1 + байты картинки (9a/9b/9c по длине)."""
    out = bytearray(b'\x23\x95' + _STRUCT_TYPE + _enc_collection_count(len(attachments)))
    for i, (name, data) in enumerate(attachments.items()):
        out += (b'\x20\x20\x20\xe0' if i else b'\xc0') + b'\x4b\x53'
        out += _enc_like(0x90, name)
        out += b'\xeb\x23\x95' + _PICTURE_TYPE + b'\xc2\xc1' + _enc_bytes(0x90, bytes(data))
    return bytes(out)

def mk_html(value, attachments=None):
    """Аргумент ВвестиHTML(Документа): значение семейства f_ (fa ASCII / f7 UTF-16) + cb 55.
    attachments ({имя: bytes картинки}) ставится ВМЕСТО хвостового 55 (как ОписаниеСтроки
    в tree-методах); при этом кадру нужен pad=HTML_ATT_PAD."""
    body = _enc_like(0xf0, value)
    if not attachments:
        return body + b'\xcb\x55'
    return body + b'\xcb' + mk_attachments(attachments)

def dec_attachments(middle):
    """Обратный разбор вложений из middle -> {имя: bytes}; {} если их там нет."""
    p = middle.find(b'\xcb\x23\x95' + _STRUCT_TYPE)
    if p < 0:
        return {}
    return _attachment_map(middle, p + 3 + len(_STRUCT_TYPE), strict=False)


def _attachment_map(middle, i, *, strict):
    out = {}
    invalid = None if strict else out
    if i >= len(middle):
        return invalid
    tag = middle[i]
    if 0xc1 <= tag <= 0xca:
        count, i = tag - 0xc1, i + 1
    elif tag in (0xcb, 0xcd, 0xcf):
        width = {0xcb: 1, 0xcd: 2, 0xcf: 4}[tag]
        if i + 1 + width > len(middle):
            return invalid
        count = int.from_bytes(middle[i + 1:i + 1 + width], 'little')
        i += 1 + width
    else:
        return invalid
    mark = b'\x4b\x53'
    for index in range(count):
        if strict:
            separator = b'\xc0' if index == 0 else b'\x20\x20\x20\xe0'
            if not middle.startswith(separator + mark, i):
                return None
            q = i + len(separator)
        else:
            q = middle.find(mark, i)
        if q < 0:
            return invalid
        size, name = _text_at(middle, q + 2, compact=False)
        if not size:
            return invalid
        j = q + 2 + size
        picture = b'\xeb\x23\x95' + _PICTURE_TYPE + b'\xc2\xc1'
        if not middle.startswith(picture, j):
            return invalid
        i = j + len(picture)
        chunks = []
        # 1C returns large pictures as adjacent 9b strings, usually 16 KiB each.
        # Consume whole payloads: marker-like bytes inside an image are not structure.
        while i < len(middle) and middle[i] in (0x9a, 0x9b, 0x9c):
            layout = _string_layout(middle, i)
            if layout is None or i + layout[1] > len(middle):
                return invalid
            prefix, size, _ = layout
            chunks.append(middle[i + prefix:i + size])
            i += size
        if strict and (not chunks or name in out):
            return None
        if chunks:
            out[name] = b''.join(chunks)
    if strict and middle[i:].strip(b' '):
        return None
    return out

def mk_date(year, month, day):
    """Аргумент ПерейтиКДате: f1 + int64 (см. enc_date)."""
    return enc_date(year, month, day)

def mk_order(column):
    """Аргумент УстановитьПорядок: значение семейства f_ (f7 UTF-16 имя колонки)."""
    return _enc_like(0xf0, column)

def mk_area(addr, marker=b'\x81'):
    """Аргумент табличного документа: fa ASCII адрес (R1C1) + маркер 81/82."""
    return _enc_like(0xf0, addr) + marker

def mk_command(name):
    """Аргумент ExecuteCommand: имя команды семейства f_ (f7 UTF-16 / fa ASCII напрямую)."""
    return _enc_like(0xf0, name)

def mk_cell(column):
    """Аргумент GetCellText: e0 4b 55 eb + значение.

    Платформа принимает ИМЯ ЭЛЕМЕНТА либо ИНДЕКС, и это разные типы в кадре:
      строка -> тег 53 + семейство 9_ (97 UTF-16 / 9a ASCII)
      число  -> тег 4e + 0x81+N для малых значений, иначе enc_int
    Тот же маркер числа используют mk_choice_index и mk_goto_value."""
    if isinstance(column, bool):
        raise TypeError('column: expected an element name or an index, got a boolean')
    if isinstance(column, int):
        return b'\xe0\x4b\x55\xeb\x4e' + (bytes([0x81 + column]) if 0 <= column <= 9
                                          else enc_int(column))
    return b'\xe0\x4b\x55\xeb\x53' + _enc_like(0x90, column)

def mk_set_file_dialog_result(result, filename=None, filter_index=0):
    """Аргумент SetFileDialogResult (kind=commit, nil-ключ, pad=4):
      Истина -> e2 <ИндексФильтра> <ЧислоИмён> <имя1 семейства d_> <имя2..N семейства 9_>
      Числа 0..9 — короткий тег 0x81+N; большие — enc_int.
      Ложь   -> e1 81 82 c1 (имя/индекс игнорируются).
    filename: строка (одно имя) либо список/кортеж имён — имитация множественного выбора;
    список из одного имени даёт тот же кадр, что одиночная строка."""
    if not result:
        return b'\xe1\x81\x82\xc1'
    names = [filename or ''] if isinstance(filename, str) or filename is None else list(filename)
    if not names:
        names = ['']
    index = filter_index or 0
    out = b'\xe2' + (bytes([0x81 + index]) if 0 <= index <= 9 else enc_int(index))
    out += bytes([0x81 + len(names)]) if len(names) <= 9 else enc_int(len(names))
    out += _enc_like(0xd0, names[0])                       # первое имя — семейство d_
    for n in names[1:]:
        out += _enc_like(0x90, n)                          # последующие — семейство 9_
    return out

# GUID типа-Соответствия для аргумента ПерейтиКСтроке (константа платформы)
_GOTOROW_MAPTYPE = uuid.UUID('3d48feae-a9c6-4c5a-a099-9eb6477630c6').bytes_le

def mk_row_map(pairs, *, compact_empty_text=False):
    """ОписаниеСтроки (Соответствие {колонка: значение}) из ЛЮБОГО числа пар:
    23 95 + type-GUID + число пар (c1..ca / cb / cd / cf) + пары. Пара: <c0 | 20 e0> 4b 53 + колонка(9_)
    + eb 53 + значение (9_ строка либо 8b/8d/8f число). Ставится ВМЕСТО хвостового 55
    в middle метода (e1 cb 55 -> e1 cb <карта>; e0 4b 55 -> e0 4b <карта>)."""
    out = bytearray(b'\x23\x95' + _GOTOROW_MAPTYPE + _enc_collection_count(len(pairs)))
    for i, (col, val) in enumerate(pairs):
        if compact_empty_text and val == '':
            v = b'\x81'
        else:
            v = enc_int(val) if isinstance(val, int) else _enc_like(0x90, val)
        out += (b'\x20\xe0' if i else b'\xc0') + b'\x4b\x53'
        out += _enc_like(0x90, col) + b'\xeb\x53' + v
    return bytes(out)


def mk_row_desc(column, value):
    """ОписаниеСтроки из одной пары (tree-методы: Развернуть/Свернуть/ВозможноРазвернуть/
    Развернут/ПерейтиНаУровень…)."""
    return mk_row_map([(column, value)])


def mk_tree_middle(base, row_column=None, row_value=None, pairs=None):
    """Middle tree-метода с необязательным ОписаниеСтроки: pairs (список пар) или одна пара
    row_column/row_value заменяют хвостовой 55 в base; без них base возвращается как есть."""
    rows = list(pairs) if pairs else ([(row_column, row_value)] if row_column is not None else [])
    if not rows:
        return base
    assert base.endswith(b'\x55'), 'tree-middle не оканчивается на 55'
    return base[:-1] + mk_row_map(rows)


def tree_row_pad(row_column=None, pairs=None):
    """Соответствие в описании строки добавляет три закрывающих маркера к обычным четырём."""
    return 7 if row_column is not None or pairs else None


GOTOROW_PAD = 7          # хвостовых 0x20 у ПерейтиКСтроке С ОписаниемСтроки (без него — обычный)

def mk_gotorow(column=None, value=None, toggle_selection=False, direction='down', fields=None):
    """Аргумент ПерейтиКСтроке (GotoRow):
    e1 <ПереключитьВыделение> 81 <Направление> cb + <ОписаниеСтроки | 55>.
    ПереключитьВыделение: 81=Ложь(умолч.)/82=Истина. Направление: 82=Вниз(умолч.)/81=Вверх.
    fields — список пар (колонка, значение) для поиска строки; можно одну пару через
    column/value. БЕЗ описания строки (55) метод меняет выделение ТЕКУЩЕЙ строки.
    С описанием кадру нужен pad=GOTOROW_PAD, без него — обычный."""
    tog = 0x82 if toggle_selection else 0x81
    dirb = 0x81 if str(direction).lower() == 'up' else 0x82
    head = bytes([0xe1, tog, 0x81, dirb]) + b'\xcb'
    rows = list(fields) if fields else ([(column, value)] if column is not None else [])
    return head + (mk_row_map(rows) if rows else b'\x55')

def result_end(raw):
    """Boundary before the reply epilogue, or -1 for an unknown/incomplete tail.

    Known layouts: 20 a1 a3 <TR> and 20 a1 a4 91 <8 bytes> <TR>.
    The additional field is opaque. Anchor both layouts to the frame end;
    neither payload text nor bytes inside that field identify the boundary.
    """
    if not raw.endswith(TR):
        return -1
    end = len(raw) - len(TR)
    ordinary = end >= 3 and raw[end - 3:end] == b'\x20\xa1\xa3'
    if end >= 12 and raw[end - 12:end - 8] == b'\x20\xa1\xa4\x91':
        candidate = end - 12
        # Rare ambiguity: the opaque field can end with the ordinary epilogue,
        # or a text value can contain the apparent extended header. Resolve it
        # using the same value boundaries as the frame reader.
        if not ordinary or _binary_frame_end(raw[:candidate]) == (None, candidate):
            return candidate
    if ordinary:
        return end - 3
    return -1


_ANY_RECEIVER = object()


def _reply_status_offset(raw, method_guid=None, *, expected_receiver=_ANY_RECEIVER):
    """Locate the reply body by consuming the envelope, including both binary GUIDs."""
    if not raw.startswith(b'\x42') or not raw.endswith(TR) or len(raw) < 50:
        return None
    size = 1 if 0x81 <= raw[1] <= 0x8a else value_size(raw, 1)
    if not size or raw[1] not in range(0x81, 0x90):
        return None
    p = 1 + size
    if raw[p:p+7] != b'\x84\x83\x81\x83\xcb\x23\x95':
        return None
    p += 7
    if method_guid and raw[p:p+16] != uuid.UUID(method_guid).bytes_le:
        return None
    p += 16
    if raw[p:p+1] != b'\xd5':
        return None
    p += 17
    if raw[p:p+1] not in (b'\x81', b'\x97', b'\x98', b'\x99', b'\x9a', b'\x9b', b'\x9c'):
        return None
    if p + 3 > len(raw) - len(TR):
        return None
    size = 1 if raw[p] == 0x81 else value_size(raw, p)
    if not size or p + size >= len(raw) - 4:
        return None
    if expected_receiver is not _ANY_RECEIVER:
        if raw[p] == 0x81:
            receiver = None
        else:
            layout = _string_layout(raw, p)
            if layout is None or layout[1] != size:
                return None
            header, length, encoding = layout
            try:
                receiver = raw[p+header:p+length].decode(encoding)
            except UnicodeError:
                return None
        if receiver != expected_receiver:
            return None
    return p + size


def decode_operation_status(raw, method_guid=None, *, expected_receiver=_ANY_RECEIVER):
    """Status immediately after the receiver in a complete method-reply envelope.

    A 0x42 frame acknowledges the RPC; its status can still reject the operation.
    Do not search payload text for status bytes: field values may contain any bytes.
    """
    p = _reply_status_offset(raw, method_guid, expected_receiver=expected_receiver)
    if p is None:
        return None
    tag = raw[p]
    if 0x81 <= tag <= 0x8a:
        return tag - 0x81
    widths = {0x8b: 1, 0x8d: 2, 0x8f: 4}
    width = widths.get(tag)
    if width and p + 1 + width <= len(raw) - 4:
        return int.from_bytes(raw[p+1:p+1+width], 'little')
    return None


def _strict_commit_ack(raw):
    """The short, receiver-less commit reply in native 8.3/8.5 captures."""
    if not raw.startswith(b'\x42') or not raw.endswith(TR) or len(raw) < 11:
        return False
    if not 0x81 <= raw[1] < 0x90:
        return False
    size = 1 if raw[1] <= 0x8a else value_size(raw, 1)
    if not size:
        return False
    tail = raw[1+size:-len(TR)]
    return tail == b'\x84\x83\x81\x81\x81\xa3'


def empty_current_form_item(raw):
    """Recognize an explicit absent current item, not a failed object scan."""
    return empty_object_reply(raw, 'cf73f146-1108-428c-b89e-9790567846c4')


def empty_object_reply(raw, method_guid):
    """Recognize the native successful null-object reply for a specific method."""
    p = _reply_status_offset(raw, method_guid)
    end = result_end(raw)
    return p is not None and end >= p and raw[p:end] == b'\x81\x81\x81\xe0\x4b\x55\x20'


class ConnectionFailure(RuntimeError):
    """A failed connection with the endpoint and original failure preserved."""
    def __init__(self, host, port, stage, message, cause=None, attempts=None):
        self.host, self.port, self.stage = host, port, stage
        self.cause, self.attempts = cause, attempts
        super().__init__('%s handshake failed: %s (host=%s, port=%s)' %
                         (stage, message, host, port))

    def result(self):
        out = dict(ok=False, code='connection_failed', error=str(self),
                   host=self.host, port=self.port, stage=self.stage)
        if self.cause is not None:
            out.update(exception_type=type(self.cause).__name__,
                       reason=str(self.cause) or type(self.cause).__name__)
            if getattr(self.cause, 'errno', None) is not None:
                out['errno'] = self.cause.errno
        if self.attempts is not None:
            out['attempts'] = self.attempts
        return out


class CommandNotSentTimeout(TimeoutError):
    """The local deadline expired before any bytes of the command were sent."""


class ResyncError(RuntimeError):
    """A response to an earlier command did not arrive within the resync timeout."""


class UncertainReply(ConnectionError):
    """A frame was consumed, but its correspondence to the request is unknown."""


class ReplyWitness(NamedTuple):
    socket: object
    method: str
    receiver: str | None
    kind: str
    strict: bool
    validator: object = None

    def validate(self, raw):
        if self.validator is not None:
            return self.validator(raw)
        status = decode_operation_status(raw, self.method, expected_receiver=self.receiver)
        if status is not None and result_end(raw) >= 0:
            return {'ok': status == 0, 'status_code': status}
        if self.kind == 'commit' and _strict_commit_ack(raw):
            return {'ok': True}
        if not self.strict and decode_exception_message(raw) is not None:
            return {'ok': False}
        return None


class OperationError(RuntimeError):
    """A complete RPC reply rejected the requested operation."""
    def __init__(self, status, key, *, correlated=False):
        self.status, self.key = status, key
        self.correlated = correlated
        known = {
            7: ('target_unavailable', 'The target element is unavailable. Find it again.'),
            8: ('target_hidden', 'The target element is not visible.'),
            9: ('target_not_interactive', 'The action is unavailable in the current form state. An enabled element can still refuse it; check the command conditions, active window and dialogs.'),
            10: ('unsupported_element_type', 'The test client does not support this action for this element type.'),
            11: ('invalid_element_state', 'The element is not in a state that permits this action.'),
            12: ('value_not_found', 'The requested value is not present in this element.'),
            15: ('client_busy', 'The test client cannot process commands in its current state. Check for an open dialog on the client computer.'),
            17: ('unsupported_receiver', 'The test client does not support this action on this object.'),
        }
        self.code, message = known.get(status, ('client_operation_rejected',
            'The test client rejected this operation (status %d).' % status))
        super().__init__(message)

    def result(self):
        result = {'ok': False, 'target': self.key, 'code': self.code,
                  'error': str(self), 'status_code': self.status}
        if self.status == 15:
            result['recovery'] = ('Use get_active_window to inspect an open system file dialog. '
                                  'If it cannot be addressed, complete or cancel it on the client computer, then retry.')
        return result

# Признак существования объекта-получателя в ответе на кадр ЧТЕНИЯ: байт за 4 позиции до эпилога.
# Это признак НАЛИЧИЯ объекта, а не значение «Ложь»: у скрытого элемента он тоже 0x81.
# Это смещение относится только к CurrentVisible; общий статус операции читается
# отдельно из заголовка ответа функцией decode_operation_status.
TARGET_PRESENT_BYTE = 0x81
TARGET_ABSENT_BYTE  = 0x88

def decode_target_state(raw):
    """Существует ли объект-получатель: 'present' | 'absent' | 'unknown'.

    Применимо только к CurrentVisible: у других read-методов признак лежит иначе либо
    отсутствует. Для неизвестного формата возвращается 'unknown' — состояние, которое нельзя
    подменять ни наличием объекта, ни его отсутствием."""
    ep = result_end(raw)
    if ep < 4:
        return 'unknown'
    b = raw[ep - 4]
    if b == TARGET_PRESENT_BYTE: return 'present'
    if b == TARGET_ABSENT_BYTE:  return 'absent'
    return 'unknown'

def decode_goto_row(raw):
    """Результат ПерейтиКСтроке: True (строка найдена) / False (не найдена) / None (не распознан).

    Отдельная функция, а не ветка decode_bool: тот обслуживает state-геттеры и ожидания, и
    правка его шаблона изменила бы их поведение. Якорь — 'cb 55', результат за 4 байта до него;
    признак приходит в ОБОИХ направлениях поиска, тогда как шаблон decode_bool '81 81 82'
    совпадает только при поиске вниз."""
    end = result_end(raw)
    cb = raw.rfind(b'\xcb\x55', 0, end) if end >= 0 else -1
    if cb < 4:
        return None
    m = raw[cb - 4]
    if m == 0xe2: return True
    if m == 0xe1: return False
    return None

# Имена полей, которыми клиент размечает пункты списка выбора. Ответ приходит четвёрками
# «имя поля, значение, имя поля, значение», поэтому плоский список строк смешивает разметку с
# данными: первый его элемент — имя поля, а не вариант выбора.
CHOICE_FIELDS = ('ПредставлениеДанных', 'ОтображаемыйТекст')

def decode_choice_items(strings):
    """Пункты списка выбора из строк ответа: ([{presentation, text}], status).

    status: 'ok' — пункты распознаны; 'unknown' — разметки нет. Отдельного «распознанная пустота»
    нет намеренно: достоверного признака пустого списка в кадрах не найдено, а обещать различие,
    которого нет, нельзя. Пустой ответ закрытого выпадающего списка — штатный случай 'unknown'."""
    if isinstance(strings, bytes):
        # Both fields are strings; even a numeric presentation uses the compact
        # single-character encoding. A flattened string scan drops that value.
        raw = strings
        if not raw.startswith(b'\x42') or not raw.endswith(TR):
            return [], 'unknown'
        first = b'\xc0\x4b\x53' + _enc_key(CHOICE_FIELDS[0]) + b'\xeb\x53'
        second = b'\x20\xe0\x4b\x53' + _enc_key(CHOICE_FIELDS[1]) + b'\xeb\x53'
        items, start = [], 0
        def value(pos):
            if pos >= len(raw):
                return None
            tag = raw[pos]
            if tag == 0x81:
                return '', pos + 1
            if tag == 0x8b:
                return (chr(raw[pos + 1]), pos + 2) if pos + 1 < len(raw) else None
            size, text = _text_at(raw, pos, compact=False)
            return (text, pos + size) if size else None
        while (pos := raw.find(first, start)) >= 0:
            presentation = value(pos + len(first))
            if presentation is None:
                return [], 'unknown'
            text_pos = presentation[1]
            if raw[text_pos:text_pos + len(second)] != second:
                return [], 'unknown'
            text = value(text_pos + len(second))
            if text is None:
                return [], 'unknown'
            items.append(dict(presentation=presentation[0], text=text[0]))
            start = text[1]
        return (items, 'ok') if items else ([], 'unknown')
    items, cur = [], {}
    i = 0
    while i + 1 < len(strings):
        name, val = strings[i], strings[i + 1]
        if name == CHOICE_FIELDS[0]:
            if cur:
                items.append(cur)
            cur = {'presentation': val, 'text': val}
        elif name == CHOICE_FIELDS[1]:
            if cur:
                cur['text'] = val
        else:
            i += 1
            continue
        i += 2
    if cur:
        items.append(cur)
    return (items, 'ok') if items else ([], 'unknown')

def decode_expanded(raw):
    """Результат Развернут/ВозможноРазвернуть: True / False / None (не распознан).

    Третья раскладка булева ответа: `<результат> cb 55 20 20 ¡£`, результат вплотную перед
    `cb 55`. Ни маркер перед эпилогом (decode_bool), ни `cb-4` (decode_goto_row) сюда не
    подходят — у каждого метода своя длина средней части, поэтому распознаватель отдельный."""
    # Consume the envelope (including GUIDs and receiver text). The boolean is
    # before the echoed criterion; its contents cannot identify this boundary.
    p = _reply_status_offset(raw)
    if p is None or raw[p:p+3] != b'\x81\x81\x81':
        return None
    m = raw[p + 3:p + 4]
    end = result_end(raw)
    if end < p + 4:
        return None
    tail = raw[p + 4:end]
    if tail != b'\xcb\x55\x20' and not (
            tail.startswith(b'\xcb\x23\x95' + _GOTOROW_MAPTYPE)
            and tail.endswith(b'\x20\x20\x20\x20')):
        return None
    if m == b'\xe2': return True
    if m == b'\xe1': return False
    return None

def decode_bool(raw):
    """Булев результат из ОТВЕТА. State-геттеры (CurrentVisible/Enable/ReadOnly/Check/
    ModeIsEdit…) кодируют его МАРКЕРОМ перед эпилогом: e2=Да(True), e1=Нет(False)
   . Иначе — строка Да/Нет (decode_result). None если нет."""
    ep = result_end(raw)
    if ep < 0:
        return None
    r = decode_result(raw)
    if r in ('Да', 'Нет'):
        return r == 'Да'
    if ep > 0:
        m = raw[ep-1]
        if m == 0xe2: return True
        if m == 0xe1: return False
    j = raw.rfind(b'\x81\x81\x82', 0, ep)
    if j >= 4 and raw[j-4:j-1] == b'\x81\x81\x81':
        m = raw[j-1]
        if m == 0xe2: return True
        if m == 0xe1: return False
    return None

def decode_result(raw):
    """Скалярный результат из ОТВЕТА (op 0x42): значение, чей конец совпадает с эпилогом
    ответа. Кодирование варьируется (e0 41 81 81 b7… или f7… напрямую), но
    значение всегда прилегает к эпилогу. Возвращает str/int (Да/Нет — как строку) или None.
    Устойчивее эвристики extract_strings для чтения возврата read-методов."""
    end = result_end(raw)
    if end < 0:
        return None
    for pos in range(end - 2, max(end - 2200, 20), -1):
        t = raw[pos]; hi = t & 0xf0; lo = t & 0x0f
        try:
            if hi in (0x90, 0xb0, 0xd0, 0xf0):
                if lo == 0x0a and pos + 2 + raw[pos+1] == end:            return raw[pos+2:end].decode('latin1')
                if lo == 0x07 and pos + 2 + raw[pos+1]*2 == end:          return raw[pos+2:end].decode('utf-16le')
                if lo == 0x0b and pos + 3 + struct.unpack_from('<H', raw, pos+1)[0] == end:   return raw[pos+3:end].decode('latin1')
                if lo == 0x08 and pos + 3 + struct.unpack_from('<H', raw, pos+1)[0]*2 == end: return raw[pos+3:end].decode('utf-16le')
            if t == 0x8b and pos + 2 == end: return raw[pos+1]
            if t == 0x8d and pos + 3 == end: return struct.unpack_from('<H', raw, pos+1)[0]
            if t == 0x8f and pos + 5 == end: return struct.unpack_from('<i', raw, pos+1)[0]
        except Exception:
            pass
    return None

# ---------- программное рукопожатие соединения ----------
# SCOM-кадр рукопожатия (intro/NTLM) — текстовый; отличается только base64-токеном в
# блоке 671507fd. Фикс-GUID структуры:
_SCOM_A = 'ae135932-4f94-44df-92c1-c91f15a92848'
_SCOM_B = 'd450256e-76cf-4404-b8ae-056edd642053'
# ФИКСИРОВАННЫЕ идентификаторы клиента TestController (
# НЕ случайные; тест-клиент их проверяет, случайные -> «Сеанс завершён администратором»).
_SCOM_CONN = 'e23134a2-14ff-4160-ba5f-ccef04e3786f'
_SCOM_SUB  = '7f58f27d-5ad8-43a1-aa1e-c982f41bed5c'

def build_scom(conn_guid, num, sub_guid, pc, token_b64, version):
    """Текстовый SCOM-кадр рукопожатия. token_b64 — base64 (bytes/str) токена в блоке
    671507fd: для intro — тикет V8IntroTicketReq, для NTLM — SSPI-токен."""
    if isinstance(token_b64, bytes):
        token_b64 = token_b64.decode('ascii')
    txt = ('{0,%s,%d,4,%s,0,1,11,0,\r\n'
           '{"S","TestClient:TestClient"},0,\r\n'
           '{"#",%s,\r\n{1,%s}\r\n},0,\r\n'
           '{"S","TestController"},0,\r\n'
           '{"S","%s"},2,\r\n'
           '{"#",%s,\r\n{%s}\r\n},1,0,\r\n'
           '{"S","%s"},0,\r\n{"S","1ru"},0,\r\n{"S","1ru_RU"},0,\r\n'
           '{"#",%s,\r\n{1,00000000-0000-0000-0000-000000000000}\r\n},1}'
           ) % (conn_guid, num, sub_guid, _SCOM_A, _SCOM_B, pc, TOK_GUID.decode(), token_b64, version, _SCOM_A)
    return b'\xef\xbb\xbf' + txt.encode('utf-8') + TR

def _handshake_username():
    try:
        return getpass.getuser()
    except (ImportError, OSError):
        if os.name != 'nt':
            raise
        import win32api
        return win32api.GetUserName()


def intro_ticket(user, pc):
    """Тикет V8IntroTicketReq: 'V8IntroTicketReq' + len16LE + '<user>@<pc>' + 0x00."""
    s = ('%s@%s' % (user, pc)).encode('utf-8')
    return b'V8IntroTicketReq' + struct.pack('<H', len(s)) + s + b'\x00'

_ANONYMOUS_NTLM_FLAGS = 0x00080205  # Unicode, request target, NTLM, extended session security

def _anonymous_ntlm_negotiate():
    """MS-NLMP anonymous connection; no account, password, signing or sealing requested."""
    return b'NTLMSSP\x00' + struct.pack('<II', 1, _ANONYMOUS_NTLM_FLAGS) + b'\x00' * 16

def _anonymous_ntlm_authenticate(challenge):
    """MS-NLMP anonymous response: one zero LM byte, empty NT/account/session-key fields.

    Only used without SSPI. It succeeds only when the test client allows anonymous
    authentication; the session response remains authoritative. No credentials are guessed.
    """
    if not 48 <= len(challenge) <= 65536 or challenge[:12] != b'NTLMSSP\x00\x02\x00\x00\x00':
        raise ConnectionError('The test client returned an invalid NTLM challenge.')
    for pos in (12, 40):
        length, maximum, offset = struct.unpack_from('<HHI', challenge, pos)
        if maximum < length or (length and (offset < 48 or offset + length > len(challenge))):
            raise ConnectionError('The test client returned an invalid NTLM challenge.')
    flags = struct.unpack_from('<I', challenge, 20)[0]
    if flags & 0x201 != 0x201:
        raise ConnectionError('The test client does not support the requested NTLM exchange.')
    flags = (flags & _ANONYMOUS_NTLM_FLAGS) | 0x800  # NTLMSSP_ANONYMOUS
    return (b'NTLMSSP\x00' + struct.pack('<I', 3) + struct.pack('<HHI', 1, 1, 64)
            + b'\x00' * 40 + struct.pack('<I', flags) + b'\x00')

def _network_key():
    from cryptography.hazmat.primitives.asymmetric import rsa
    return rsa.generate_private_key(public_exponent=65537, key_size=1024)

def build_network_preamble(key=None):
    """Native mode-n negotiation. Only a fresh public RSA key is sent."""
    if key is None:
        key = _network_key()
    public = key.public_key().public_numbers()
    modulus = public.n.to_bytes((public.n.bit_length() + 7) // 8, 'big')
    exponent = public.e.to_bytes((public.e.bit_length() + 7) // 8, 'big')
    body = (b'\xef\xbb\xbf"n",\r\n{#base64:' + base64.b64encode(modulus) +
            b'},\r\n{#base64:' + base64.b64encode(exponent) + b'}')
    return struct.pack('<H', len(body)) + body

def _decode_network_intro(key, preamble, frame):
    """Unwrap the native RSA/3DES intro reply; key material stays in this call."""
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, modes
    from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
    try:
        encoded = re.fullmatch(rb'\xef\xbb\xbf\{#base64:([A-Za-z0-9+/=\r\n]+)\}', preamble)
        if not encoded:
            raise ValueError('invalid RSA envelope')
        encrypted = base64.b64decode(re.sub(rb'\s', b'', encoded[1]), validate=True)
        secret = key.decrypt(encrypted, padding.PKCS1v15())
        if len(secret) < 2 or int.from_bytes(secret[:2], 'little') != len(secret) - 2:
            raise ValueError('invalid negotiation length')
        part = rb'\{#base64:([A-Za-z0-9+/=\r\n]+)\}'
        params = re.fullmatch(rb'\xef\xbb\xbf"n",\s*' + part + rb',\s*' + part + rb',\s*' + part, secret[2:])
        if not params:
            raise ValueError('unsupported network negotiation')
        secret_key, receive_iv, send_iv = [base64.b64decode(re.sub(rb'\s', b'', v), validate=True) for v in params.groups()]
        if [len(secret_key), len(receive_iv), len(send_iv)] != [24, 8, 8]:
            raise ValueError('invalid network key lengths')
        if not frame.endswith(TR) or len(frame) <= len(TR):
            raise ValueError('incomplete encrypted intro')
        cipher = Cipher(TripleDES(secret_key), modes.CBC(receive_iv)).decryptor()
        plain = cipher.update(frame[:-len(TR)]) + cipher.finalize()
        # Native framing uses a final padding length, with arbitrary preceding pad bytes.
        # It is not uniform PKCS padding: preceding padding bytes can be random.
        if not plain or not 1 <= plain[-1] <= 8:
            raise ValueError('invalid encrypted intro padding')
        plain = plain[:-plain[-1]]
        if not plain.startswith(b'\xef\xbb\xbf{1,'):
            raise ValueError('invalid decrypted intro')
        return plain + TR
    except Exception:
        # Do not expose negotiated key material or provider diagnostics in MCP errors.
        raise ConnectionError('Could not decode the test-client network handshake.') from None

def _intro_attach_frames(session, counter):
    """Text bootstrap used by native clients when intro directly supplies a session."""
    head = '{0,%s,%d,4,%s,0,3,2,0,\r\n{"S",""},2,\r\n'
    bodies = [
        '{"#",bee47c3e-36bd-4926-8daf-71e22243feb0,\r\n'
        '{f853502e-f7cd-41f8-835f-10d65e948d14,"",0,0,0},\r\n'
        '{69801339-b3c5-40a4-8f7a-ae4dd660ef92,0,0}\r\n}\r\n}',
        '{"#",0d854d55-8a06-49ee-9e29-2f8d0e7a9f0e,\r\n'
        '{0f86fc63-d235-4360-97aa-88b5b64631c2,"",7,0,0},\r\n'
        '{\r\n{"U"}\r\n}\r\n}\r\n}',
    ]
    return [b'\xef\xbb\xbf' + ((head % (session, counter+i, OPCODE_GUID)) + body).encode('utf8') + TR
            for i, body in enumerate(bodies)]

def _valid_direct_attach_reply(reply):
    """The extended acknowledgement carries one extra eight-byte Base64 field."""
    if not reply.startswith(b'\xef\xbb\xbf{1,') or not reply.endswith(TR):
        return False
    body = reply[:-len(TR)]
    if body.endswith(b'},0},2'):
        return True
    head, _, encoded = body.rpartition(b',')
    if not head.endswith(b'},0},3') or len(encoded) != 12:
        return False
    try:
        value = base64.b64decode(encoded, validate=True)
    except ValueError:
        return False
    return len(value) == 8 and base64.b64encode(value) == encoded

def build_session_frame(sess, num):
    """Кадр установки сессии: {0,<sess>,<num>,1,<opcode-GUID>}."""
    return b'\xef\xbb\xbf' + ('{0,%s,%d,1,%s}' % (sess, num, OPCODE_GUID)).encode('utf-8') + TR

# attach — фикс-кадр рукопожатия с нетипичным заголовком (85 95 вместо 81 85 95);
# хранится байтовой константой в коде, подставляется текущая сессия.
_ATTACH = bytes.fromhex(
    '41950d6cf8136348ce4fa17c5442fc5818078d18588595e101231011f3bb4cacb29dbfa0ae'
    'b4bd81848381cb5381a3cb23953e7ce4bebd3626498daf71e22243feb0d58cef77c65626424'
    '3b752a03d53bcbde681818181f5a287a5072cb2ec44b10e36c7bd2452b581812020206653b2a6')
_ATTACH_SESS = '13f86c0d-4863-4fce-a17c-5442fc581807'

def build_attach(sess):
    """Кадр attach рукопожатия с подставленной живой сессией."""
    return _ATTACH.replace(uuid.UUID(_ATTACH_SESS).bytes_le, uuid.UUID(sess).bytes_le)

# Ключ проверяется целиком (см. _collection._KEY_RE): префиксная проверка принимала
# ложный тег строки и уводила сканер мимо следующего реального объекта.
_KEY_RE = re.compile(r'^[A-Za-z][A-Za-z0-9]*\[[0-9a-fA-F-]{36}\]'
                     r'(\.[A-Za-z][A-Za-z0-9]*(\[[^\[\]]*\])?)*$')


def validate_address(key, handle=None):
    """Отказать до отправки: неверный адрес платформа часто принимает как пустое действие."""
    if key is not None:
        if not isinstance(key, str) or not _KEY_RE.fullmatch(key) or any(ord(ch) < 32 for ch in key):
            raise ValueError('invalid key: use the complete element address returned by find_objects or get_child_objects')
        # Имена обычных элементов произвольны; идентификаторы окон и форм — UUID.
        ids = [key.split('[', 1)[1].split(']', 1)[0]]
        ids += re.findall(r'\.ManagedForm\[([^\]]*)\]', key)
        try:
            for value in ids:
                uuid.UUID(value)
        except ValueError:
            raise ValueError('invalid key: the window or form identifier is not valid') from None
    if handle is not None:
        try:
            if not isinstance(handle, str): raise ValueError()
            uuid.UUID(handle)
        except ValueError:
            raise ValueError('invalid handle: use the handle returned with this element') from None

def _perf_number_at(raw, i):
    """Read one numeric metric; never search subsequent fields for digits."""
    if i >= len(raw):
        return 0, None
    tag = raw[i]
    if 0x81 <= tag <= 0x8a:
        return 1, tag - 0x81
    fmt = {0x8b: '<B', 0x8d: '<H', 0x8f: '<i'}.get(tag)
    if fmt:
        size = 1 + struct.calcsize(fmt)
        return (size, struct.unpack_from(fmt, raw, i + 1)[0]) if i + size <= len(raw) else (0, None)
    # Decimal numbers in native performance replies: 96 1a <byte count> <ASCII>.
    if raw[i:i+2] == b'\x96\x1a' and i + 3 <= len(raw):
        size = 3 + raw[i + 2]
        if i + size <= len(raw):
            value = raw[i + 3:i + size]
            if re.fullmatch(rb'[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?', value):
                return size, float(value) if b'.' in value or b'e' in value.lower() else int(value)
            return size, None
    return 0, None


def parse_perf(raw):
    """{имя: значение} для GetAccumulatedPerformanceIndicators.
    Запись счётчика: 53 97 <len8> <utf16-имя> eb 4e <значение>.
    Значение: компактное целое, 8b/8d/8f либо 96 1a + длина + ASCII-десятичное."""
    res = {}; i = _reply_status_offset(raw) or 0; mk = bytes([0x53, 0x97])
    while True:
        p = raw.find(mk, i)
        if p < 0:
            break
        size, name = _text_at(raw, p + 1, compact=False)
        i = p + 1 + max(size, 1)
        if size and raw[i:i+2] == b'\xeb\x4e':
            size, val = _perf_number_at(raw, i + 2)
            i += 2 + size
            if all(0x20 <= ord(c) < 0x500 for c in name):
                res[name] = val
    return res

def extract_object_keys(raw):
    """Найти ключи объектов Класс[guid][.суффикс] — тег-based скан строк, длина из тега:
    короткие (ASCII 9a/ba/da/fa, UTF-16 97/b7/d7/f7) и ДЛИННЫЕ формы len16
    (ASCII 9b/bb/db/fb, UTF-16 98/b8/d8/f8) — длинные ключи приходят у вложенных элементов."""
    keys=[]; i=0; n=len(raw)
    while i < n-1:
        adv, s = _text_at(raw, i, compact=False)
        # доверяем длине тега только если это валидный ключ; иначе тег ложный -> +1
        if s is not None and _KEY_RE.match(s):
            if s not in keys: keys.append(s)
            i += adv
        else:
            i += 1
    return keys



def replace_ascii_str(frame, old, new):
    """Заменить строку old на new в кадре. old ищется как ASCII (теги 9a/ba/da/fa).
    new: если укладывается в Latin-1 — та же ASCII-кодировка; иначе UTF-16
    (низкий ниббл тега меняется a->7, длина = число символов). old/new — python-строки."""
    ob = old.encode('latin1')
    for tag in (0x9a, 0xba, 0xda, 0xfa):
        pat = bytes([tag, len(ob)]) + ob
        i = frame.find(pat)
        if i < 0:
            continue
        try:
            nb = new.encode('latin1')
            repl = bytes([tag, len(nb)]) + nb                      # ASCII (тот же тег)
        except UnicodeEncodeError:
            nb = new.encode('utf-16le')
            repl = bytes([(tag & 0xf0) | 0x07, len(nb) // 2]) + nb  # UTF-16 (тег *7), длина в к.е.
        return frame[:i] + repl + frame[i+len(pat):]
    raise ValueError('string not found in the frame')



def extract_uilog(raw):
    """Read the length-delimited XML after the UILog Finish result, independent of alignment."""
    import xml.etree.ElementTree as ET
    p = _reply_status_offset(raw)
    if p is None or not raw.startswith(b'\x81\x81\x81\xe5', p):
        return None
    p += 4
    size, text = _text_at(raw, p, compact=False)
    if not size or p + size != result_end(raw):
        return None
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None
    return text if root.tag.rsplit('}', 1)[-1] == 'uilog' else None

def extract_strings(raw, min_len=1):
    """Все строки-значения из кадра. Сканируем КАЖДУЮ позицию (+1), чтобы ложный
    тег перед значением не «съедал» реальную строку. Возможны наложения/дубли."""
    end = result_end(raw) if raw.startswith(b'\x42') else -1
    if end >= 0:
        raw = raw[:end]
    out=[]; i=0; n=len(raw)
    while i<n-1:
        _, s = _text_at(raw, i, compact=False)
        # \t \n \r — законные символы данных: HTML-документ, многострочный текст поля,
        # записанный uilog. Их запрет выбрасывал ВЕСЬ документ, а не лишний символ.
        if s and len(s)>=min_len and all(ch in '\t\n\r' or ord(ch)>=0x20 for ch in s):
            out.append(s)
        i+=1
    return out

_PAIR_MARK = b'\xeb\x53'      # разделитель пары Соответствия: <ключ 9_> eb 53 <значение>
_ROW_MARK  = b'\xc0\x4b'      # начало Соответствия (одной строки таблицы)

def _str_ending_at(raw, q, window=600):
    """Строка или компактный символ, заканчивающиеся РОВНО в q (ключ пары перед eb53).
    Берём самую длинную правдоподобную — короткие совпадения обычно ложные (байт-мусор)."""
    best = None
    for p in range(max(0, q - window), q - 1):
        tg = raw[p]; ln = raw[p + 1]
        s = None
        if tg in (0x9a, 0xba, 0xda, 0xfa) and p + 2 + ln == q:
            s = raw[p + 2:q].decode('latin1', 'replace')
        elif tg in (0x97, 0xb7, 0xd7, 0xf7) and p + 2 + ln * 2 == q:
            s = raw[p + 2:q].decode('utf-16le', 'replace')
        elif tg == 0x8b and p + 2 == q:
            s = chr(ln)
        if s and _plausible_str(s) and (best is None or len(s) > len(best)):
            best = s
    return best

def _value_at(raw, i, *, text=False):
    """Значение пары Соответствия, начиная с позиции i: строка/число/дата или ''
    (пусто/Неопределено кодируется одиночным 81 — его НЕЛЬЗЯ терять, иначе колонки
    и значения разъезжаются). Режем РОВНО по объявленной длине значения: длина ячейки
    ничем не ограничена, а обрезка буфера дала бы префикс вместо полного текста."""
    size, value = _text_at(raw, i, compact=text)
    if size:
        return value
    n = value_size(raw, i)
    toks = decode_stream(raw[i:i + n] if n else raw[i:i + 16])
    if not toks:
        return ''
    kind, val = toks[0]
    if kind in ('str', 'ustr'):
        return val
    if kind in ('int', 'date'):
        return str(val)
    return ''                      # raw-маркер (81 = пусто и т.п.)


def _text_at(raw, i, *, compact=True):
    """Decode a length-delimited text value at a known boundary, without content heuristics."""
    if i >= len(raw):
        return 0, None
    tag = raw[i]
    if compact and tag == 0x8b and i + 2 <= len(raw):
        return 2, chr(raw[i + 1])
    layout = _string_layout(raw, i)
    if layout is None:
        return 0, None
    prefix, size, encoding = layout
    if i + size > len(raw):
        return 0, None
    try:
        value = raw[i + prefix:i + size].decode(encoding)
    except UnicodeDecodeError:
        return 0, None
    return size, value


def decode_field_text(raw, *, property_value=False):
    """Text at the known scalar reply boundary, without filtering its contents.

    Empty/unavailable scalar markers remain for the caller's element-type checks.
    Consume the envelope first so UUID bytes and the echoed key cannot become data.
    """
    p = _reply_status_offset(raw)
    prefix = b'\x81\x81\x81' + (b'\xe0\x4b\x53' if property_value else b'')
    end = result_end(raw)
    if property_value:
        if end < 1 or raw[end - 1] != 0x20:
            return None
        end -= 1
    if p is None or end < p or not raw.startswith(prefix, p):
        return None
    p += len(prefix)
    size, text = _text_at(raw, p)
    return text if size and p + size == end else None


def decode_state_presentation(raw, *, expected_receiver=_ANY_RECEIVER):
    """Decode the observed StatePresentation object, or explicit Undefined.

    Unknown layouts are different from Undefined. The trailing flags in the
    Taxi-interface reply are not a proven encoding of the 8.5 UI properties.
    """
    from guids import GET_STATE_PRESENTATION
    p = _reply_status_offset(raw, GET_STATE_PRESENTATION, expected_receiver=expected_receiver)
    end = result_end(raw)
    if p is None or end < p or decode_operation_status(
            raw, GET_STATE_PRESENTATION, expected_receiver=expected_receiver) != 0:
        raise ValueError('Unrecognized state-presentation reply.')
    body = raw[p:end]
    if body == b'\x81\x81\x81\xe1':
        return None
    if len(body) < 19 or not body.startswith(b'\x81\x81\x81\xe2') or body[4] not in (0x81, 0x82):
        raise ValueError('Unrecognized StatePresentation object.')
    visible = body[4] == 0x82
    i = 5
    if body[i] == 0x81:
        i += 1
        value = ''
    else:
        n, value = _text_at(body, i)
        if not n:
            raise ValueError('Unrecognized StatePresentation text.')
        i += n
    if i >= len(body) or body[i] not in (0x81, 0x82):
        raise ValueError('Unrecognized StatePresentation display mode.')
    mode = 'obsolete' if body[i] == 0x82 else 'none'
    i += 1
    if body[i:i+3] == b'\xc5\x81\xc1':
        picture = None
        i += 3
    elif body[i:i+4] == b'\xc5\x82\xc1\x95' and i + 20 <= len(body):
        picture = str(uuid.UUID(bytes_le=body[i+4:i+20]))
        i += 20
    else:
        raise ValueError('Unrecognized StatePresentation picture.')
    tail = body[i:]
    if (len(tail) != 9 or tail[:5] != b'\xa1\x8c\x01\x8c\x01' or tail[-1] != 0x20
            or any(b not in (0x81, 0x82) for b in tail[5:8])):
        raise ValueError('Unrecognized StatePresentation suffix.')
    return dict(visible=visible, text=value, additional_show_mode=mode, picture_ref=picture)


def decode_html(raw):
    """The HTML value follows the reply status; the attachment map follows the text."""
    p = _reply_status_offset(raw)
    if p is None or not raw.startswith(b'\x81\x81\x81', p):
        return None
    p += 3
    size, value = _text_at(raw, p)
    return value if size and raw.startswith(b'\xcb', p + size) else None


def decode_html_attachments(raw):
    """Return the complete named-picture map, or None for an unreadable map."""
    p = _reply_status_offset(raw)
    if p is None or not raw.startswith(b'\x81\x81\x81', p): return None
    size, _ = _text_at(raw, p + 3)
    end = result_end(raw)
    if not size or end < p + 3 + size: return None
    data = raw[p + 3 + size:end]
    if data.rstrip(b' ') == b'\xcb\x55': return {}
    prefix = b'\xcb\x23\x95' + _STRUCT_TYPE
    if not data.startswith(prefix) or len(data) <= len(prefix): return None
    return _attachment_map(data, len(prefix), strict=True)


def decode_user_messages(raw, *, expected_receiver=_ANY_RECEIVER):
    """Read the fixed array returned by GetUserMessageTexts, preserving every string."""
    from guids import GET_USER_MESSAGE_TEXTS
    p = _reply_status_offset(raw, GET_USER_MESSAGE_TEXTS, expected_receiver=expected_receiver)
    prefix = b'\x81\x81\x81\xe0\x4b\x23\x95' + uuid.UUID('4500381b-db30-4a10-9db4-990038032acf').bytes_le
    if p is None or not raw.startswith(prefix, p):
        return None
    p += len(prefix)
    if p >= len(raw):
        return None
    tag = raw[p]
    if 0xc1 <= tag <= 0xca:
        count, p = tag - 0xc1, p + 1
    elif tag in (0xcb, 0xcd, 0xcf):
        width = {0xcb: 1, 0xcd: 2, 0xcf: 4}[tag]
        if p + 1 + width > len(raw):
            return None
        count = int.from_bytes(raw[p + 1:p + 1 + width], 'little')
        p += 1 + width
    else:
        return None
    if count > len(raw):
        return None
    messages = []
    for index in range(count):
        if not raw.startswith(b'\xcb\x53' if index == 0 else b'\xeb\x53', p):
            return None
        p += 2
        if raw[p:p + 1] == b'\x81':
            size, text = 1, ''
        else:
            size, text = _text_at(raw, p)
        if not size:
            return None
        messages.append(text)
        p += size
    end = result_end(raw)
    if end < p or raw[p:end] not in (b'', b' ', b'  ', b'   '):
        return None
    return messages


def decode_cell_text(raw):
    """GetCellText returns text before the echoed column; compact bytes are characters."""
    ep = result_end(raw)
    if ep < 0:
        return False, None
    marker = b'\x81\x81\x81\xe0\x4b\x53'
    start = 0
    while True:
        p = raw.find(marker, start)
        if p < 0:
            return False, None
        start = p + 1
        p += len(marker)
        try:
            size = 1 if raw[p] == 0x81 else value_size(raw, p)
            q = p + size
            if not size or raw[q:q + 2] != b'\xeb\x53':
                continue
            column_size = value_size(raw, q + 2)
            if not column_size:
                continue
            end = q + 2 + column_size
            if end + 1 != ep or raw[end:ep] != b'\x20':
                continue
            if raw[p] == 0x81:
                return True, None
            if raw[p] == 0x8b and size == 2:
                return True, chr(raw[p + 1])
            size, value = _text_at(raw, p)
            if size and p + size == q:
                return True, value
        except (IndexError, ValueError, struct.error):
            continue


def decode_area_text_result(raw, area):
    """Read area text after its echoed address or current-area marker, up to the frame end.
    This position contains data, so Unicode and key-like text must not be filtered.
    Return (recognized, text); an explicit empty value differs from an unknown layout.
    """
    end = result_end(raw)
    if not raw.startswith(b'\x42') or end < 0:
        return False, None
    marker = b'\x81\x81\x81' + (_enc_like(0xf0, area) if area else b'\xe1')
    start = 0
    while True:
        p = raw.find(marker, start)
        if p < 0:
            return False, None
        start = p + 1
        p += len(marker)
        if p >= end:
            continue
        tag = raw[p]
        if tag == 0x81 and p + 1 == end:
            # An ordinary empty area reply contains the address and the null
            # value marker. Do not let a heuristic scan of GUID bytes invent text.
            return True, None
        if tag == 0x8b and p + 2 == end:
            return True, chr(raw[p + 1])
        size, value = _text_at(raw, p)
        if size and p + size == end:
            return True, value


def decode_area_text(raw, area):
    return decode_area_text_result(raw, area)[1]



def decode_rows(raw):
    """Ответ ПолучитьВыделенныеСтроки -> [{колонка: значение}] (по Соответствию на строку).
    Разбор ПО СТРУКТУРЕ: строку открывает c0 4b, внутри пары <колонка> eb 53 <значение>.
    Так пустые и нестроковые значения сохраняют своё место (попарное «склеивание» подряд
    идущих строк давало заголовок соседней колонки вместо пустого значения)."""
    # A complete native collection may contain physical rows with zero text
    # pairs (for example a table consisting entirely of pictures). Preserve
    # those maps only when the actual collection structure confirms them.
    cardinality = None
    if raw.startswith(b'\x42'):
        for current in (False, True):
            try:
                return decode_complete_rows(raw, current=current)
            except ValueError:
                pass
        from guids import GET_SELECTED_ROWS, GET_CURRENT_ROW
        start = _reply_status_offset(raw,GET_SELECTED_ROWS)
        array = b'\x81\x81\x81\xe0\x4b\x23\x95' + uuid.UUID('4500381b-db30-4a10-9db4-990038032acf').bytes_le
        if start is not None and raw.startswith(array,start):
            p=start+len(array)
            end=result_end(raw)
            if p>=end:
                raise ValueError('Cannot read table rows: missing collection count')
            tag=raw[p]
            if 0xc1<=tag<=0xca:
                cardinality=tag-0xc1
            else:
                width={0xcb:1,0xcd:2,0xcf:4}.get(tag)
                if not width or p+1+width>end:
                    raise ValueError('Cannot read table rows: invalid collection count')
                cardinality=int.from_bytes(raw[p+1:p+1+width],'little')
        current_start=_reply_status_offset(raw,GET_CURRENT_ROW)
        map_prefix=b'\x81\x81\x81\xe0\x4b\x23\x95'+uuid.UUID('3d48feae-a9c6-4c5a-a099-9eb6477630c6').bytes_le
        if current_start is not None and raw.startswith(map_prefix,current_start):
            cardinality=1
    # A receiver UUID can contain row markers and apparently valid text lengths.
    # Consume the envelope first; never scan its GUIDs or echoed object address.
    i = _reply_status_offset(raw) if raw.startswith(b'\x42') else 0
    if i is None:
        raise ValueError('Cannot read table rows: unrecognized reply envelope')
    end = result_end(raw) if raw.startswith(b'\x42') else -1
    if end >= 0:
        raw = raw[:end]
    rows = []; row = None
    while i < len(raw):
        # Collection/type identifiers in the body are binary GUID values too.
        if raw.startswith(b'\x23\x95', i):
            i += 18
            continue
        if raw.startswith(_ROW_MARK, i):
            if row:
                rows.append(row)
            row = {}; i += len(_ROW_MARK)
            continue
        size, col = _text_at(raw, i)
        if size:
            q = i + size
            if row is not None and raw.startswith(_PAIR_MARK, q):
                p = q + len(_PAIR_MARK)
                if p >= len(raw):
                    break
                try:
                    n = value_size(raw, p) or 1
                except IndexError:
                    break
                if p + n > len(raw):
                    break
                row[col] = _value_at(raw, p, text=True)
                i = p + n
            else:
                i = q
        else:
            i += 1
    if row:
        rows.append(row)
    # The older value-encoding fallback cannot turn a declared collection
    # with missing or undecodable maps into a shorter one.
    if cardinality is not None and len(rows)!=cardinality:
        raise ValueError('Cannot read table rows: the decoded count disagrees with the collection')
    return rows


def decode_complete_rows(raw, *, choices=False, current=False, expected_receiver=_ANY_RECEIVER,
                         value_markers=None):
    """Strict array-of-maps reader for decisions requiring complete coverage.

    Consume the declared array and map counts, all value boundaries and closing
    markers. Unknown layouts, duplicate keys and incomplete values are not empty
    collections. The ordinary display readers deliberately retain their lenient
    contract.
    """
    from guids import GET_CHOICE_LIST, GET_SELECTED_ROWS, GET_CURRENT_ROW
    guid = GET_CURRENT_ROW if current else GET_CHOICE_LIST if choices else GET_SELECTED_ROWS
    start, end = _reply_status_offset(raw, guid, expected_receiver=expected_receiver), result_end(raw)
    if start is None or end <= start:
        raise ValueError('Unrecognized collection reply')
    body = raw[start:end]
    p = 0

    def take(value):
        nonlocal p
        if not body.startswith(value, p):
            raise ValueError('Unexpected collection layout')
        p += len(value)

    def count():
        nonlocal p
        if p >= len(body):
            raise ValueError('Missing collection count')
        tag = body[p]
        p += 1
        if 0xc1 <= tag <= 0xca:
            return tag - 0xc1
        width = {0xcb: 1, 0xcd: 2, 0xcf: 4}.get(tag)
        if width is None or p + width > len(body):
            raise ValueError('Invalid collection count')
        result = int.from_bytes(body[p:p + width], 'little')
        p += width
        return result

    def string():
        nonlocal p
        if body[p:p+1] == b'\x81':
            p += 1
            return ''
        size, value = _text_at(body, p)
        if not size:
            raise ValueError('Collection value is not displayed text')
        p += size
        return value

    if current and body == b'\x81\x81\x81\xe0\x4b\x55\x20':
        return []
    take(b'\x81\x81\x81' + (b'\xe2\xcb' if choices else b'\xe0\x4b'))
    if current:
        n=1
    else:
        take(b'\x23\x95' + uuid.UUID('4500381b-db30-4a10-9db4-990038032acf').bytes_le)
        n = count()
    if n > len(body):
        raise ValueError('Impossible collection size')
    rows = []
    map_type = uuid.UUID('4238019d-7e49-4fc9-91db-b6b951d5cf8e' if choices else
                         '3d48feae-a9c6-4c5a-a099-9eb6477630c6').bytes_le
    for i in range(n):
        take((b'' if current else b'\xcb' if not i else b'\xeb') + b'\x23\x95' + map_type)
        m = count()
        if (choices and not m) or m > len(body):
            raise ValueError('Invalid row size')
        row = {}
        for j in range(m):
            take((b'\xc0' if not j else b'\x20\xe0') + b'\x4b\x53')
            name = string()
            take(b'\xeb\x53')
            if name in row:
                raise ValueError('Duplicate column in row')
            if value_markers is not None and body[p:p+1] == b'\x81':
                value_markers.add((i, name))
            row[name] = string()
        take(b'\x20\x20\x20' if m else b'\x20')
        if choices and set(row) != set(CHOICE_FIELDS):
            raise ValueError('Unknown choice-list item')
        rows.append(row)
    take(b'\x20' if current else b'\x20\x20' if not n else b'\x20\x20\x20')
    if p != len(body):
        raise ValueError('Unconsumed collection data')
    if choices:
        return [dict(zip(('presentation', 'text'), (r[k] for k in CHOICE_FIELDS))) for r in rows]
    return rows


def empty_current_row(raw, receiver):
    """Positive evidence of no current row (native 8.5 GetCurrentRow)."""
    from guids import GET_CURRENT_ROW
    start = _reply_status_offset(raw, GET_CURRENT_ROW, expected_receiver=receiver)
    end = result_end(raw)
    return start is not None and end > start and raw[start:end] == b'\x81\x81\x81\xe0\x4b\x55\x20'

def is_byteswapped_ascii(s):
    """True, если строка — это ASCII/латиница, декодированная со СДВИГОМ на 1 байт
    (артефакт посимвольного скана extract_strings): почти каждый символ имеет вид
    0xXX00, где XX — печатный ASCII-байт (напр. '['=0x5B -> 0x5B00='嬀'). Реальная
    кириллица (0x0410..) сюда не попадает: у неё младший байт ненулевой."""
    if not s:
        return False
    hits = sum(1 for ch in s if (ord(ch) & 0x00FF) == 0 and 0x20 <= (ord(ch) >> 8) <= 0x7E)
    return hits >= max(3, len(s) * 0.5)

def is_cjk_garble(s):
    """True, если строка в основном символы CJK-диапазона (>=0x2000) — артефакт неверного
    декода (ASCII/UTF-16 прочитаны со сдвигом). В деловых данных 1С таких символов нет."""
    return bool(s) and sum(1 for ch in s if ord(ch) >= 0x2000) > len(s) * 0.2

_KEY_LIKE = re.compile(r'[A-Za-z][A-Za-z0-9]*\[')   # Class[ — так начинается сегмент ключа кадра

def is_key_like(s):
    """Похоже на ключ кадра (SecondaryFrame[..].EditField[Имя]) или на обрывок скана.
    Само по себе наличие '[' признаком не является: скобки — обычный символ данных
    («Цена [руб.]»), и отбрасывать такие значения нельзя."""
    if '[' not in s:
        return False
    return bool(_KEY_LIKE.search(s)) or ']' not in s.split('[', 1)[1]

_ONE_BYTE_TAGS = (0x8b, 0xab, 0xcb, 0xeb)   # семейство «значение в один байт»

def decode_tail_byte(raw, pad):
    """Компактная форма значения: <тег семейства> <байт> <pad байт 0x20> <хвост ответа>.
    Возвращает САМ БАЙТ либо None, если формы нет. Что он означает — число (размер области)
    или символ (текст) — решает читатель, а не декодер: одна и та же форма встречается в обоих
    смыслах. Позиция фиксированная; сканировать кадр этой формой нельзя — байт тега часто
    встречается в шуме и даёт сотни ложных значений.
    `pad` обязателен и приходит от вызывающего: сколько байт 0x20 стоит перед завершением —
    свойство ВИДА ОТВЕТА, а не значения, и у одной команды это число не меняется. Определять
    добивку по числу подряд идущих 0x20 нельзя: байт значения сам может равняться 0x20 либо
    совпасть с байтом тега, и тогда добивка выдаётся за значение. pad=0 формой не считается —
    такой ответ не встречается."""
    end = result_end(raw) + 1  # Include the first padding byte of the epilogue.
    if not pad or pad < 0 or end < 2 + pad:
        return None
    if any(b != 0x20 for b in raw[end - pad:end]):
        return None
    return raw[end - 1 - pad] if raw[end - 2 - pad] in _ONE_BYTE_TAGS else None

def clean_strings(raw, min_len=1):
    """extract_strings без байт-перевёрнутого мусора, без CJK-мусора (неверный декод) и без
    C1-управляющих (0x80..0x9F — их нет в текстах 1С, только у обрывков посимвольного скана).
    Печатные символы Latin-1 (é, неразрывный пробел) — обычные данные, не мусор.
    Годится для КОРОТКИХ значений в шумном кадре; для чтения документа целиком не подходит —
    там содержимое законно содержит и скобки, и иероглифы (см. tc_get_html)."""
    return [x for x in extract_strings(raw, min_len)
            if not is_key_like(x) and not is_byteswapped_ascii(x) and not is_cjk_garble(x)
            and not any(0x80 <= ord(ch) <= 0x9F for ch in x)]

def replace_str(frame, old, new):
    """Заменить строку old->new, ищет и ASCII (9a/ba/da/fa), и UTF-16 (97/b7/d7/f7).
    Кодировка new выбирается по содержимому (Latin-1 -> ASCII, иначе UTF-16),
    старший ниббл тега сохраняется."""
    # ASCII-поиск
    try:
        ob = old.encode('latin1')
        for tag in (0x9a, 0xba, 0xda, 0xfa):
            i = frame.find(bytes([tag, len(ob)]) + ob)
            if i >= 0:
                return frame[:i] + _enc_like(tag, new) + frame[i+2+len(ob):]
    except UnicodeEncodeError:
        pass
    # UTF-16-поиск
    ou = old.encode('utf-16le')
    for tag in (0x97, 0xb7, 0xd7, 0xf7):
        i = frame.find(bytes([tag, len(old)]) + ou)
        if i >= 0:
            return frame[:i] + _enc_like(tag, new) + frame[i+2+len(ou):]
    raise ValueError('string not found in the frame')

def _enc_like(tag, new):
    """Закодировать new с тем же старшим ниблом тега. Тип по содержимому:
    ASCII (_a/_b/_c), иначе UTF-16 (_7/_8/_9); длина занимает 1, 2 или 8 байт LE."""
    hi = tag & 0xf0
    try:
        return _enc_bytes(hi, new.encode('latin1'))
    except UnicodeEncodeError:
        nb = new.encode('utf-16le')
        n = len(nb) // 2            # длина В КОДОВЫХ ЕДИНИЦАХ UTF-16: у символов вне BMP
        if n < 256:                 # их две на символ, и len(строки) дал бы вдвое меньше
            return bytes([hi | 0x07, n]) + nb
        width, low = (2, 8) if n <= 65535 else (8, 9)
        return bytes([hi | low]) + n.to_bytes(width, 'little') + nb

_FIXBLK = bytes.fromhex('81848381cb5381a3cb2395')


def _escape_frame(raw):
    """Escape reserved wire sequences, leaving the final trailer unchanged."""
    return (raw[:-len(TR)].replace(_WIRE_ESCAPE, _WIRE_ESCAPE * 2)
            .replace(TR, _WIRE_ESCAPE + TR) + TR)


def _unescape_buffer(raw, start, decoded, escapes):
    """Append complete wire values; retain a partial escape for the next receive.

    Escape positions map decoded frame ends back to offsets in the wire buffer.
    """
    while start < len(raw):
        p = raw.find(_WIRE_ESCAPE, start)
        if p < 0:
            end = len(raw)
            for tail in range(min(3, end - start), 0, -1):
                if _WIRE_ESCAPE.startswith(raw[end - tail:]):
                    end -= tail
                    break
            decoded.extend(raw[start:end])
            return end
        decoded.extend(raw[start:p])
        if len(raw) < p + 8:
            return p
        following = raw[p + 4:p + 8]
        if following in (TR, _WIRE_ESCAPE):
            escapes.append(len(decoded))
            decoded.extend(following)
            start = p + 8
        else:
            decoded.extend(_WIRE_ESCAPE)
            start = p + 4
    return start


def _binary_frame_end(raw, start=1):
    """Find a trailer at a value boundary, returning (end, resume position).

    Lengths delimit text/binary strings, GUIDs and fixed-width values. Their payload
    bytes cannot be delimiters or tags. A resume position may point beyond the
    buffered bytes when a value's payload is still arriving.
    """
    i = start
    while i < len(raw):
        if raw.startswith(TR, i):
            return i + len(TR), i
        if len(raw) - i < len(TR) and TR.startswith(raw[i:]):
            return None, i
        tag = raw[i]
        low, high = tag & 15, tag & 0xf0
        size = 1
        if tag in (0xc0, 0xe0):         # type descriptor: c0/e0 55 + 16-byte GUID
            if i + 1 >= len(raw):
                return None, i
            if raw[i + 1] == 0x55:
                size = 18
        elif high in (0x90, 0xb0, 0xd0, 0xf0):
            if low == 5:                 # binary GUID
                size = 17
            elif low == 1:               # date
                size = 9
            elif low in (7, 8, 9, 10, 11, 12):
                width = {7: 1, 8: 2, 9: 8, 10: 1, 11: 2, 12: 8}[low]
                if i + 1 + width > len(raw):
                    return None, i
                count = int.from_bytes(raw[i + 1:i + 1 + width], 'little')
                size = 1 + width + count * (2 if low < 10 else 1)
            elif low == 6:               # decimal in its length-delimited ASCII representation
                if i + 1 >= len(raw):
                    return None, i
                if raw[i + 1] == 0x1a:
                    if i + 2 >= len(raw):
                        return None, i
                    size = 3 + raw[i + 2]
        elif high in (0x80, 0xa0, 0xc0, 0xe0) and low in (11, 13, 15):
            # The upper bits vary with position; eb <n> is also a byte value.
            # Its payload (including 95, a GUID tag elsewhere) is never a tag.
            size = {11: 2, 13: 3, 15: 5}[low]
        i += size
    return None, i
def _percall_pos(frame):
    p = frame.find(_FIXBLK)
    if p < 0: return None
    pos = p + len(_FIXBLK) + 16 + 1   # +метод GUID(16) +d5(1)
    return pos if pos + 16 <= len(frame) else None
def _set_percall(frame, guid_le):
    """Поставить GUID (16б bytes_le) в позицию per-call/хендла объекта."""
    pos = _percall_pos(frame)
    return frame if pos is None else frame[:pos] + guid_le + frame[pos+16:]

# ---------- клиент ----------
class TestClient:
    def __init__(self, host='127.0.0.1', port=1538):
        self.host=host; self.port=port; self.sess=None; self.s=None; self._buf=b''
        self._counter=100      # счётчик команд (int16 LE); значение не валидируется жёстко
        self.platform_version=None   # версия платформы для intro (по умолч. CAP_VER)
        self._max_action_time=None   # локальная настройка Set/GetMaxActionExecutionTime (без кадра)
        self._pending=0              # сколько ответов не дождались (таймаут): поток кадров сдвинут
        self._pending_replies = []
        self._pending_uncertain = False
        self._transport_epoch = 0
        self._performance_reset_generation = 0
        self._track=None             # если список — сюда пишутся GUIDʼы отправленных команд (для контроля записи сценария)
        self._direct_session = False
        self._first_binary = False
        self._io_deadline = None
        self._window_retry_until = None
        self._interrupted = False
        self._send_lock = threading.Lock()
        self._close_lock = threading.RLock()
        self._keepalive_stop = None
        self._keepalive_thread = None
        self._on_transport_lost = None
        self._html_response_lock = threading.Lock()
        self._html_response_request_lock = threading.RLock()
        self._html_response_epoch = 0
        self._html_response_closing = False

    RECV_TIMEOUT = 30            # базовый таймаут ожидания ответа на команду, с
    CONNECT_TIMEOUT = 10         # ожидание кадров рукопожатия (retries × это время до отказа)
    RESYNC_TIMEOUT = 3           # ожидание запоздавших ответов после таймаута, с
    KEEPALIVE_INTERVAL = 5       # интервал поддержания соединения, с

    def _keepalive_loop(self, sock, stop, send_lock, interval):
        # This is a transport marker, without TR, a counter or a reply. In
        # particular, never read here: replies belong to the command reader.
        while not stop.wait(interval):
            if not send_lock.acquire(blocking=False):
                continue            # a command is already sending data
            try:
                if stop.is_set():
                    return
                # Do not change the socket timeout: a command may be receiving
                # its reply concurrently. Only send the four bytes when writable.
                if select.select([], [sock], [], 0)[1]:
                    sock.sendall(KEEPALIVE)
            except (OSError, ValueError):
                # Wake the command reader, but leave its buffers, pending replies
                # and callbacks alone. Never close a replacement connection.
                stop.set()
                try: sock.shutdown(socket.SHUT_RDWR)
                except OSError: pass
                sock.close()
                if self.s is sock:
                    self._invalidate_html_response(sock)
                    self._revoke_html_desktop()
                    self._clear_html_static_pages()
                    self._clear_html_points()
                if self._on_transport_lost is not None:
                    self._on_transport_lost()
                return
            finally:
                send_lock.release()

    def _start_keepalive(self):
        if self._keepalive_thread is not None and self._keepalive_thread.is_alive():
            return
        stop = self._keepalive_stop = threading.Event()
        thread = self._keepalive_thread = threading.Thread(
            target=self._keepalive_loop,
            args=(self.s, stop, self._send_lock, self.KEEPALIVE_INTERVAL),
            name='tc1c-keepalive', daemon=True)
        thread.start()

    def _io_timeout(self, timeout):
        deadline = self._io_deadline
        scope = UI_COMPOSITION.get()
        if scope is not None:
            deadline = scope.deadline if deadline is None else min(deadline, scope.deadline)
        if deadline is None:
            return timeout
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Test-client startup deadline expired.')
        return remaining if timeout is None else min(timeout, remaining)

    def _handshake_send(self, data):
        with self._send_lock:
            self.s.settimeout(self._io_timeout(self.CONNECT_TIMEOUT))
            self.s.sendall(data)

    def _recv_timeout(self):
        """Таймаут ожидания ответа. По умолчанию RECV_TIMEOUT; если задан max_action_time
        (SetMaxActionExecutionTime) — ровно он, т.к. ответ приходит по завершении действия,
        и контракт метода — ограничить действие ИМЕННО этим временем. 0 -> без ограничения."""
        mat = self._max_action_time
        if mat is None:
            return self.RECV_TIMEOUT
        return None if mat <= 0 else float(mat)

    def _read_frame(self, timeout, *, binary=None):
        """Прочитать ОДИН кадр (до трейлера TR). timeout: секунды или None (без ограничения).
        При таймауте недочитанное остаётся в self._buf. При EOF/обрыве соединение закрывается."""
        self._require_socket()
        deadline = None if timeout is None else time.monotonic() + timeout
        scan = 1
        processed, decoded, escapes = 0, bytearray(), []
        try:
            while True:
                is_binary = self._buf[:1] in (b'A', b'B', b'C') if binary is None else binary
                if is_binary:
                    processed = _unescape_buffer(self._buf, processed, decoded, escapes)
                    end, scan = _binary_frame_end(decoded, scan)
                else:
                    j = self._buf.find(TR)
                    end = j + len(TR) if j >= 0 else None
                if end is not None:
                    consumed = end + 4 * sum(p < end for p in escapes) if is_binary else end
                    out = bytes(decoded[:end]) if is_binary else self._buf[:end]
                    self._buf = self._buf[consumed:]
                    return out
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise socket.timeout('Timed out waiting for a complete test-client response.')
                sock = self.s
                sock.settimeout(self._io_timeout(remaining))
                meter = _protocol_stats.active(self, sock)
                d = sock.recv(65536)
                if not d:
                    size = len(self._buf)
                    raise ConnectionError('The test client closed the connection before a complete response '
                                          'was received (%d bytes received). Reconnect with '
                                          'tc_session(action="connect").' % size)
                if meter is not None:
                    meter.bytes_received += len(d)
                self._buf+=d
        except socket.timeout:
            raise                   # the remaining bytes may still arrive; preserve the buffer
        except OSError:
            self._transport_failed()  # EOF/reset is final for this socket.
            raise

    def _require_socket(self):
        if self._interrupted:
            raise ConnectionError('The connection was forcibly disconnected. The outcome of the interrupted action may be unknown.')
        if self.s is None:
            raise ConnectionError('The test-client connection is closed. Reconnect with tc_session(action="connect").')
        if self._pending_uncertain:
            raise UncertainReply('The native reply cannot be associated with its request. Reconnect before continuing.')

    def _recv(self, timeout=0, *, binary=None):
        """timeout: 0 — политика по умолчанию (_recv_timeout), None — без ограничения,
        число — секунды (для методов с собственным ожиданием, напр. WaitFor…)."""
        try:
            return self._read_frame(self._recv_timeout() if timeout == 0 else timeout, binary=binary)
        except socket.timeout:
            # Ответ на эту команду ещё придёт и ляжет в поток. Сверки «ответ↔запрос» в
            # протоколе нет, поэтому следующая команда прочитала бы ЧУЖОЙ кадр — помечаем
            # долг, его выберет _resync перед отправкой следующей команды.
            self._pending += 1
            raise

    def known_pending(self):
        return (not self._pending_uncertain and len(self._pending_replies) == self._pending
                and all(w.socket is self.s for w in self._pending_replies))

    def _uncertain_reply(self):
        self._pending_uncertain = True
        self._pending = 0
        self._pending_replies.clear()
        return UncertainReply('The native reply does not confirm the addressed command. Reconnect before continuing.')

    def drain_pending(self, deadline=None, *, require_known=False):
        """Read only already-sent replies, retaining partial frames on timeout.

        The caller owns the command reader. Low-level legacy _recv debts still
        use the old automatic drain; explicit recovery requires witnesses.
        """
        self._require_socket()
        if require_known and not self.known_pending():
            raise UncertainReply('The outstanding native request cannot be identified. Reconnect before continuing.')
        recovered = []
        while self._pending:
            witness = self._pending_replies[0] if self.known_pending() else None
            timeout = self.RESYNC_TIMEOUT if deadline is None else deadline - time.monotonic()
            if timeout <= 0:
                raise socket.timeout('Timed out waiting for a late test-client response.')
            try:
                reply = self._read_frame(timeout)
                try:
                    verdict = witness.validate(reply) if witness is not None else None
                except Exception as exc:
                    raise self._uncertain_reply() from exc
                if witness is not None and verdict is None:
                    raise self._uncertain_reply()
            except (OSError, ValueError) as exc:
                exc.recovered_replies = len(recovered)
                raise
            self._pending -= 1
            if witness is not None:
                self._pending_replies.pop(0)
            recovered.append((witness, verdict))
            # A composite operation may need the late status before sending its next frame.
            callback = vars(self).pop('_pending_reply_callback', None)
            vars(self).pop('_pending_reply_owner', None)
            if callback is not None:
                try:
                    callback(reply)
                except Exception as exc:
                    failure = self._uncertain_reply()
                    failure.recovered_replies = len(recovered)
                    raise failure from exc
        return recovered

    def _resync(self):
        """Preserve the short automatic resync policy for ordinary actions."""
        try:
            self.drain_pending()
        except socket.timeout:
            recovery = ('call wait_client_ready to wait for the reply, or tc_disconnect and tc_connect if recovery fails'
                        if self.known_pending() else 'call tc_disconnect and tc_connect')
            raise ResyncError('the connection desynchronised after a timeout: %d answer(s) to '
                              'earlier commands were never received — %s' % (self._pending, recovery)) from None

    def _set_tok(self, tpl, tok):
        return re.subn(TOK_GUID+rb',\s*\{[^}]*\}', TOK_GUID+b',\r\n{'+base64.b64encode(tok)+b'}\r\n', tpl)[0]
    def _get_tok(self, fr):
        m=re.search(TOK_GUID+rb',\s*\{([A-Za-z0-9+/=]*)\}', fr)
        return base64.b64decode(m.group(1)) if (m and m.group(1)) else b''

    def _check_handshake_reply(self, frame, stage):
        """SCOM error envelopes are not NTLM tokens, on any handshake stage."""
        body = frame[:-len(TR)] if frame.endswith(TR) else frame
        if body.startswith(NETWORK_GREETING):
            body = body[len(NETWORK_GREETING):]
        text = body.decode('utf-8-sig', 'replace')
        if re.match(r'^\{2,[0-9a-fA-F-]{36},', text):
            messages = re.findall(r'"((?:[^"]|"")*)"', text)
            message = next((s.replace('""', '"') for s in messages if s), 'The test client rejected the handshake.')
            self.close()
            raise ConnectionFailure(self.host, self.port, stage, message)
        return frame

    def _handshake_reply(self, stage):
        return self._check_handshake_reply(self._recv(self.CONNECT_TIMEOUT), stage)

    # версия платформы по умолчанию для intro-тикета; переопределяется через self.platform_version
    DEFAULT_VER = '8.3.27.1859'

    def _read_exact(self, size):
        """Read a network preamble component, retaining any coalesced SCOM bytes."""
        self._require_socket()
        while len(self._buf) < size:
            self.s.settimeout(self._io_timeout(self.CONNECT_TIMEOUT))
            data = self.s.recv(65536)
            if not data:
                raise ConnectionError('The test client closed the connection during network negotiation.')
            self._buf += data
        result, self._buf = self._buf[:size], self._buf[size:]
        return result

    def _network_intro(self, frame):
        """Reconnect after the peer explicitly requests network negotiation.

        A plain SCOM intro sent to this listener produces GREETING + TR and closes
        that stream. Reconnect and negotiate the network preamble. Detecting
        the response avoids guessing from host names, IP addresses or short waits.
        """
        self.close()
        self._install_socket(socket.create_connection((self.host, self.port), timeout=self._io_timeout(5)))
        self.s.settimeout(self._io_timeout(self.CONNECT_TIMEOUT))
        try:
            if self._read_exact(len(NETWORK_GREETING)) != NETWORK_GREETING:
                raise ConnectionError('Unexpected test-client network greeting.')
            key = _network_key()
            self._handshake_send(build_network_preamble(key) + frame)
            size = int.from_bytes(self._read_exact(2), 'little')
            if not 16 <= size <= 4096:
                raise ConnectionError('Invalid test-client network preamble length.')
            preamble = self._read_exact(size)
            if not re.fullmatch(rb'\xef\xbb\xbf\{#base64:[A-Za-z0-9+/=\r\n]+\}', preamble):
                raise ConnectionError('Invalid test-client network preamble.')
            return _decode_network_intro(key, preamble, self._recv(self.CONNECT_TIMEOUT, binary=False))
        except Exception:
            self.close()
            raise

    def connect(self, retries=20):
        """Рукопожатие строится программно (build_scom/intro_ticket/build_session_frame):
        intro -> при необходимости NTLM -> установка сессии."""
        self.close()
        # Closing can interrupt a bound HTML request without waiting for it.
        # Establish a replacement transport only after that request exits.
        with self._html_response_request_lock:
            if ((vars(self).get('_service_pending') or {}).get('mode') == 'html_dom'
                    or (vars(self).get('_service_pending') or {}).get('purpose') == 'diagnostic_read'):
                self._service_pending = None
            vars(self).pop('_html_pending_stamp', None)
            return self._connect_session(retries)

    def _install_socket(self, sock):
        with self._html_response_lock:
            self.s = sock
            self._transport_epoch += 1
            self._html_response_closing = False

    def _connect_session(self, retries):
        self._interrupted = False
        pc = (os.environ.get('COMPUTERNAME') or socket.gethostname()).strip()
        user = _handshake_username()
        ver = self.platform_version or self.DEFAULT_VER
        conn_guid = _SCOM_CONN; sub_guid = _SCOM_SUB   # ФИКСИРОВАННЫЕ (не случайные!)
        num = [22548]
        def _scom(tok):
            n = num[0]; num[0] += 1
            return build_scom(conn_guid, n, sub_guid, pc, base64.b64encode(tok), ver)
        last_error = None
        stage = 'connect'
        for attempt in range(retries):
            try:
                stage = 'connect'
                self._install_socket(socket.create_connection((self.host,self.port),timeout=self._io_timeout(5)))
                stage = 'intro'
                self._buf=b''; self._pending=0      # новый сокет — прошлый поток кадров не в счёт
                self._direct_session=False; self._first_binary=False
                self._handshake_send(_scom(intro_ticket(user, pc))); ack=self._recv(self.CONNECT_TIMEOUT)
                if ack == NETWORK_GREETING + TR:
                    num[0] = 22548
                    ack = self._network_intro(_scom(intro_ticket(user, pc)))
                self._check_handshake_reply(ack, 'intro')
                if TR in ack and len(ack)>100: break
                last_error = ConnectionError('Unexpected intro response (%d bytes).' % len(ack))
                self.close()
            except OSError as exc:
                last_error = exc
                self.close()
                num[0]=22548
            if attempt + 1 < retries:
                time.sleep(self._io_timeout(1))
        else:
            reason = (type(last_error).__name__ + ': ' + (str(last_error) or 'No response received.')) if last_error else 'No connection attempts were made.'
            raise ConnectionFailure(self.host, self.port, stage, reason,
                                    last_error, retries) from last_error
        # The peer may supply a session in intro (native Linux client), or require NTLM.
        self._direct_session = bool(re.search(SESS_BLOCK+rb',\s*\{([0-9a-f-]{36})\}', ack))
        auth = ack
        if not self._direct_session:
            if sspi is None:
                try:
                    self._handshake_send(_scom(_anonymous_ntlm_negotiate()))
                    challenge = self._get_tok(self._handshake_reply('authentication'))
                    self._handshake_send(_scom(_anonymous_ntlm_authenticate(challenge)))
                    auth = self._handshake_reply('authentication')
                except Exception:
                    self.close()
                    raise
            else:
                ca=sspi.ClientAuth('NTLM', scflags=sspicon.ISC_REQ_CONFIDENTIALITY|sspicon.ISC_REQ_INTEGRITY|
                               sspicon.ISC_REQ_REPLAY_DETECT|sspicon.ISC_REQ_SEQUENCE_DETECT)
                ib=None
                for _ in range(3):
                    err,out=ca.authorize(ib); self._handshake_send(_scom(out[0].Buffer)); auth=self._handshake_reply('authentication')
                    if err==0: break
                    ch=self._get_tok(auth); sb=win32security.PySecBufferDescType()
                    bb=win32security.PySecBufferType(len(ch),sspicon.SECBUFFER_TOKEN); bb.Buffer=ch; sb.append(bb); ib=sb
        session = re.search(SESS_BLOCK+rb',\s*\{([0-9a-f-]{36})\}', auth)
        if not session:
            self.close()
            raise ConnectionError('The test client did not grant a session. Anonymous authentication may be '
                                  'disabled; try a Windows MCP server.' if sspi is None else
                                  'The test client did not grant a session after authentication.')
        self.sess=session.group(1).decode()
        # установка сессии (программный кадр)
        self._handshake_send(build_session_frame(self.sess, num[0])); self._handshake_reply('session')
        if self._direct_session:self._counter = num[0]
        return self.sess

    def attach(self):
        """Отправить кадр attach рукопожатия (программный, с текущей сессией)."""
        if self._direct_session:
            try:
                for frame in _intro_attach_frames(self.sess, self._counter + 1):
                    self._handshake_send(frame)
                    reply = self._check_handshake_reply(self._recv(), 'attach')
                    if not _valid_direct_attach_reply(reply):
                        raise ConnectionError('The test client rejected session initialization.')
                    self._counter += 1
                self._first_binary = True
                self._start_keepalive()
                return reply
            except Exception:
                self.close()
                raise
        self._handshake_send(build_attach(self.sess))
        reply = self._check_handshake_reply(self._recv(), 'attach')
        self._start_keepalive()
        return reply

    def send_cmd(self, method_guid, key, kind='read', middle=b'', handle=None, per_call=None, pad=None,
                 timeout=0, *, decode_values=True, send_before=None, reply_validator=None):
        preflight = ACTION_PREFLIGHT.get()
        if preflight is not None:
            preflight(self, kind)
        for check in READ_BUDGETS.get():
            check(self)
        scope = UI_COMPOSITION.get()
        call = scope.command(self, method_guid, key, kind, middle, handle) if scope is not None else None
        try:
            result = self._send_cmd(method_guid, key, kind, middle, handle, per_call, pad,
                timeout, decode_values=decode_values, send_before=send_before, reply_validator=reply_validator)
        except BaseException as exc:
            for witness in SCENARIO_WITNESSES.get():
                witness.finished(self, method_guid, key, kind, error=exc)
            if call is not None:
                scope.command_finished(call, error=exc)
            raise
        for witness in SCENARIO_WITNESSES.get():
            witness.finished(self, method_guid, key, kind, result=result)
        if call is not None:
            scope.command_finished(call, result=result)
            if hasattr(scope, 'observe_native'):
                scope.observe_native(method_guid, key, kind, middle, result)
        pages = vars(self).get('_find_pages')
        if pages is not None:
            pages.observe_native(method_guid, key, kind, middle, result)
        registry = vars(self).get('_object_handles')
        if hasattr(registry, 'observe_native'):
            registry.observe_native(method_guid, key, kind, middle, result)
        for observe in REPLY_OBSERVERS.get():
            observe(self, method_guid, key, kind, middle, result)
        return result

    def _send_cmd(self, method_guid, key, kind='read', middle=b'', handle=None, per_call=None, pad=None,
                  timeout=0, *, decode_values=True, send_before=None, reply_validator=None):
        """Построить командный кадр программно (build_frame) и отправить.
        Сессия и счётчик подставляются автоматически; handle — дескриптор объекта-получателя
        (ставится в позицию per-call); pad — переопределение хвостовых 0x20 (GotoRow=7, SFDR=4);
        timeout — ожидание ответа (0 = по умолчанию/max_action_time, см. _recv).
        Возвращает разобранный ответ."""
        file_command = method_guid in (SET_FILE_DIALOG_RESULT, CLEAR_FILE_DIALOG_RESULT)
        protected_queue = vars(self).get('_explicit_file_queue_reserved') is True
        if vars(self).get('_temporary_open_file_answer'):
            observes = kind in ('read', 'read818', 'wait') and method_guid not in _FILE_QUEUE_READ_MOVES
            clears = method_guid == CLEAR_FILE_DIALOG_RESULT and FILE_QUEUE_EXPLICIT.get()
            if not (observes or clears):
                raise TemporaryFileAnswerPending()
        if file_command and protected_queue and not FILE_QUEUE_EXPLICIT.get():
            raise RuntimeError('An explicit file-dialog queue may still contain answers. Clear it explicitly before a separate file workflow.')
        strict_file_command = file_command and (protected_queue or FILE_QUEUE_RESERVE.get())
        if getattr(self, '_pending_uncertain', False):
            self._require_socket()
        check_composition(self)
        guard = getattr(self, '_command_guard', None)
        if guard is not None:
            guard(method_guid, key)
        check_composition(self)
        validate_address(key, handle)
        self._require_socket()
        if self._pending:
            self._resync()          # выбросить запоздавшие ответы, иначе прочитаем чужой кадр
        def send_budget(value):
            value = self._io_timeout(value)
            if send_before is not None:
                left = send_before - time.monotonic()
                if left <= 0:
                    raise TimeoutError('The command admission deadline expired.')
                value = left if value is None else min(value, left)
            return value
        # A local deadline before sending is not a broken socket or a partial request.
        # Check it before consuming the counter and first-frame marker too.
        try:
            send_timeout = send_budget(self._recv_timeout() if timeout == 0 else timeout)
        except TimeoutError as exc:
            raise CommandNotSentTimeout(str(exc)) from exc
        if not self._send_lock.acquire(timeout=-1 if send_timeout is None else send_timeout):
            raise CommandNotSentTimeout('Timed out waiting to send a test-client command.')
        try:
            self._require_socket()
            check_composition(self)
            try:
                send_timeout = send_budget(send_timeout)
            except TimeoutError as exc:
                raise CommandNotSentTimeout(str(exc)) from exc
            counter = (self._counter + 1) & 0xffff
            fr = build_frame(self.sess, counter, method_guid, key,
                             kind=kind, middle=middle, per_call=per_call or handle, pad=pad)
            if self._first_binary:
                # The first binary request declares the opcode; later requests reuse it.
                pos = 20 if counter < 256 else 21
                fr = fr[:pos] + fr[pos+1:]
            try:
                send_timeout = send_budget(send_timeout)
            except TimeoutError as exc:
                raise CommandNotSentTimeout(str(exc)) from exc
            # A scope or observer may reject this frame locally. Such a
            # refusal is not a socket error and must not consume the next
            # counter/first-frame marker or tear down the connection.
            for observer in COMMAND_OBSERVERS.get():
                observer(self, method_guid, key, kind)
            for witness in SCENARIO_WITNESSES.get():
                witness.prepare(self, method_guid, key, kind)
            try:
                send_timeout = send_budget(send_timeout)
            except TimeoutError as exc:
                raise CommandNotSentTimeout(str(exc)) from exc
            try:
                # The previous receive may have left a short deadline on the socket.
                self.s.settimeout(send_timeout)
            except OSError:
                self._transport_failed()
                raise
            scope = UI_COMPOSITION.get()
            if scope is not None:
                scope.command_sending(self)
            self._counter = counter
            self._first_binary = False
            if file_command and FILE_QUEUE_RESERVE.get():
                self._explicit_file_queue_reserved = True
                self._file_dialog_queue = 'pending'
            if method_guid == SET_FILE_DIALOG_RESULT:
                self._file_dialog_queue = 'pending'
            if method_guid == GET_PERFORMANCE and middle == PERF_CLEAR:
                # The platform may reset counters even if its answer is lost.
                self._performance_reset_generation += 1
            try:
                sock = self.s
                meter = _protocol_stats.active(self, sock)
                for witness in SCENARIO_WITNESSES.get():
                    witness.sending(self, method_guid, key, kind)
                sock.sendall(_escape_frame(fr))
                if meter is not None:
                    meter.requests += 1
            except OSError:
                if hasattr(self._track,'uncertain'):self._track.uncertain(method_guid)
                self._transport_failed()
                raise
        finally:
            self._send_lock.release()
        witness = ReplyWitness(self.s, method_guid, key, kind, STRICT_COMPOSITION.get() or strict_file_command, reply_validator)
        try:
            r=self._recv(timeout)
        except socket.timeout:
            if self.s is witness.socket and self._pending == 1:
                self._pending_replies = [witness]
            if hasattr(self._track,'uncertain'):self._track.uncertain(method_guid)
            raise
        except Exception:
            if hasattr(self._track,'uncertain'):self._track.uncertain(method_guid)
            raise
        if reply_validator is not None:
            try:
                verdict = reply_validator(r)
            except Exception as exc:
                raise self._uncertain_reply() from exc
            if verdict is None:
                raise self._uncertain_reply()
            if self._track is not None and verdict['ok']:
                self._track.append((method_guid, key, middle, kind))
            return {'opcode': r[0], 'ok': verdict['ok'], 'raw': r, 'verdict': verdict}
        if witness.strict:
            status = decode_operation_status(r, method_guid, expected_receiver=key)
            if not (status is not None and result_end(r) >= 0 or
                    kind == 'commit' and _strict_commit_ack(r)):
                startup = WINDOW_STARTUP_READ.get()
                if (method_guid == GET_ACTIVE_WINDOW and kind == 'read' and key is None and startup
                        and startup[0] is self and time.monotonic() < startup[1]
                        and decode_exception_message(r) in WINDOW_STARTUP_ERRORS):
                    return {'opcode': r[0], 'ok': False, 'raw': r}
                # A complete frame is not necessarily the reply to the
                # requested method. Do not let a diagnostic fallback continue
                # editing or issue the paired commit after an unknown reply.
                if hasattr(self._track,'uncertain'):self._track.uncertain(method_guid)
                raise self._uncertain_reply()
        else:
            status = decode_operation_status(r, method_guid)
        if status not in (None, 0):
            # Standalone file-answer commits have no preceding action phase.
            # Their correlated negative status is a known refusal, not a lost effect.
            if kind=='commit' and not file_command and hasattr(self._track,'uncertain'):self._track.uncertain(method_guid)
            correlated = (result_end(r) >= 0 and
                          (witness.strict or decode_operation_status(r, method_guid, expected_receiver=key) == status))
            if status == 7 and correlated and key:
                history = getattr(vars(self).get('_object_handles'), '_action_history', None)
                if history is not None:
                    history.drop_address(key)
            raise OperationError(status, key, correlated=correlated)
        if method_guid == CLEAR_FILE_DIALOG_RESULT and r[0] == 0x42:
            self._file_dialog_queue = 'clean'
            self._explicit_file_queue_reserved = False
            self._temporary_open_file_answer = None
        if method_guid == GET_ACTIVE_WINDOW and r[0] == 0x42:
            self._window_retry_until = None
        if self._track is not None and r[0]==0x42:
            self._track.append((method_guid, key, middle, kind))
        reply = {'opcode': r[0], 'ok': r[0]==0x42, 'raw': r}
        if decode_values:
            end = result_end(r)
            reply['values'] = decode_stream(r[:end if end >= 0 else -4], 21)
        return reply

    def interrupt(self):
        """Wake a blocked socket operation without changing worker-owned protocol state."""
        self._interrupted = True
        self._invalidate_html_response()
        self._clear_html_static_pages()
        self._clear_html_points()
        self._revoke_html_desktop()
        self._close_html_inspector()
        if self._keepalive_stop is not None:
            self._keepalive_stop.set()
        sock = self.s
        if sock is not None:
            try: sock.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            # On Windows shutdown alone need not wake a blocking recv. Keep self.s
            # pointing at this (now closed) object until the owning worker unwinds.
            sock.close()

    def _close_html_inspector(self):
        sock = getattr(self, '_html_inspector_socket', None)
        if sock is not None:
            try: sock.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            sock.close()

    def _clear_html_static_pages(self):
        pages = vars(self).pop('_html_static_pages', None)
        if pages is not None:
            pages.remove_client(self)

    def _invalidate_html_response(self, sock=None):
        # Independent of the pool/connection locks: forced disconnect may
        # interrupt an active worker while holding the pool lock.
        with self._html_response_lock:
            if sock is None or self.s is sock:
                self._html_response_closing = True
                self._html_response_epoch += 1
                vars(self).pop('_html_response_refs', None)
                vars(self).pop('_html_context_store', None)
                vars(self).pop('_html_snapshots', None)
                diagnostics=sys.modules.get('_diagnostic_reads')
                if diagnostics is not None:
                    diagnostics.drop_transport(self)

    def _clear_html_points(self):
        frames = vars(self).pop('_html_point_frames', None)
        if frames is not None:
            frames.remove_client(self)
        vars(self).pop('_html_point_receipts', None)

    def _revoke_html_desktop(self):
        lease = getattr(self, '_html_desktop_lease', None)
        if lease is not None:
            try:
                lease.revoke()
            except OSError:
                pass  # The native worker also enforces its original deadline.

    def _transport_failed(self):
        if not DEFER_TRANSPORT_CLEANUP.get():
            self.close()
        else:
            # An explicit readiness deadline bounds transport work, not an
            # unrelated HTML/file lease lock. Invalidate the real socket now;
            # ancillary cleanup of that retired generation can finish later.
            sock = self.s
            self.s = None
            self.sess = None
            self._transport_epoch += 1
            epoch = self._transport_epoch
            self._html_response_closing = True
            self._buf = b''
            self._pending = 0
            self._pending_replies.clear()
            self._pending_uncertain = False
            if self._keepalive_stop is not None:
                self._keepalive_stop.set()
            if sock is not None:
                try: sock.shutdown(socket.SHUT_RDWR)
                except OSError: pass
                try: sock.close()
                except OSError: pass

            def finish():
                with self._close_lock:
                    # A synchronous close/connect may have already retired
                    # this generation. Never close a replacement transport.
                    if self._transport_epoch == epoch and self.s is None:
                        self._close_impl()
            try:
                threading.Thread(target=finish, daemon=True, name='tc1c-close-retired').start()
            except RuntimeError:
                # Still disconnected; the next explicit close/connect can
                # finish ancillary cleanup if a new thread is unavailable.
                pass
        if self._on_transport_lost is not None:
            self._on_transport_lost()

    def close(self):
        with self._close_lock:
            self._close_impl()

    def _close_impl(self):
        self._selection_type_session = None
        self._list_settings_editor = None
        vars(self).pop('_list_settings_generation', None)
        for name in ('_pending_text_input', '_pending_text_value', '_pending_text_choice', '_pending_text_owner'):
            vars(self).pop(name, None)
        self._invalidate_html_response()
        self._revoke_html_desktop()
        self._close_html_inspector()
        if self._keepalive_stop is not None:
            self._keepalive_stop.set()
            if self.s is not None:
                try: self.s.shutdown(socket.SHUT_RDWR)
                except OSError: pass
        try: self.s.close()
        except Exception: pass
        thread = self._keepalive_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1)
        self._keepalive_thread = None
        self._keepalive_stop = None
        self.s = None
        self._clear_html_static_pages()
        self._clear_html_points()
        self.sess = None
        self._buf = b''
        self._pending = 0
        self._pending_replies.clear()
        self._pending_uncertain = False
        self._transport_epoch += 1
        vars(self).pop('_pending_reply_callback', None)
        vars(self).pop('_pending_reply_owner', None)
        if vars(self).get('_html_downloads'):
            from _html_documents import disconnect
            disconnect(self)
        vars(self).pop('_html_pages', None)
        vars(self).pop('_html_file_receipts', None)
        vars(self).pop('_html_file_picker_pending', None)
        vars(self).pop('_html_desktop_socket', None)
        vars(self).pop('_command_catalogues', None)
        vars(self).pop('_command_main_window', None)
        self._direct_session = False
        self._first_binary = False
        vars(self).pop('_html_namespace', None)
        vars(self).pop('_html_retired_sessions', None)
        vars(self).pop('_testpilot_service', None)
        vars(self).pop('_html_service_seen', None)

if __name__=='__main__':
    import sys, io
    sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding='utf-8',errors='replace')
    port=int(sys.argv[1]) if len(sys.argv)>1 else 1538
    import guids as G
    c=TestClient('127.0.0.1', port); print('сессия:', c.connect())  # рукопожатие программно
    c.attach()                                    # attach (программный кадр)
    r=c.send_cmd(G.GET_ACTIVE_WINDOW, None, kind='read', middle=RES_COLLECTION)  # GetActiveWindow (программно)
    print('GetActiveWindow ok=%s' % r['ok'])
    for k,v in r['values']:
        if k in ('str','ustr'): print('   %s: %s' % (k,v))
    c.close()
