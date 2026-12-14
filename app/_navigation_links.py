"""Offline conversion of ordinary 1C reference UUIDs and navigation links."""
import re
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import UUID


ACTIONS = frozenset({'convert_to_navigation_link', 'convert_from_navigation_link'})
_TYPES = {
    'Catalog': 'Справочник',
    'Document': 'Документ',
    'BusinessProcess': 'БизнесПроцесс',
    'Task': 'Задача',
    'ExchangePlan': 'ПланОбмена',
    'ChartOfAccounts': 'ПланСчетов',
    'ChartOfCharacteristicTypes': 'ПланВидовХарактеристик',
    'ChartOfCalculationTypes': 'ПланВидовРасчета',
}
_KINDS = {k.casefold(): v for k, v in _TYPES.items()}
_KINDS.update({v.casefold(): v for v in _TYPES.values()})
_UUID = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
_REF = re.compile(r'[0-9a-fA-F]{32}')
_BAD_ESCAPE = re.compile(r'%(?![0-9a-fA-F]{2})')
_PREFIX = 'e1cib/data/'


def failure(code, message):
    return dict(ok=False, code=code, error=message)


def _metadata(value):
    if not isinstance(value, str):
        raise ValueError
    kind, sep, name = value.partition('.')
    if not sep or kind.casefold() not in _KINDS or not name.isidentifier():
        raise ValueError
    return _KINDS[kind.casefold()] + '.' + name


def to_link(metadata, uuid):
    try:
        metadata = _metadata(metadata)
    except ValueError:
        return failure('invalid_metadata', 'Use the full metadata name of a UUID-backed object, e.g. Catalog.Partners.')
    if isinstance(uuid, str) and uuid.startswith('{') and uuid.endswith('}'):
        uuid = uuid[1:-1]
    if not isinstance(uuid, str) or not _UUID.fullmatch(uuid):
        return failure('invalid_uuid', 'Supply a UUID in 8-4-4-4-12 hexadecimal form.')
    a, b, c, d, e = str(UUID(uuid)).split('-')
    return dict(ok=True, navigation_link=f'{_PREFIX}{metadata}?ref={d}{e}{c}{b}{a}')


def _decode_component(value):
    if _BAD_ESCAPE.search(value):
        raise ValueError
    decoded = unquote(value, encoding='utf-8', errors='strict')
    if any(ord(ch) < 32 or 127 <= ord(ch) < 160 for ch in decoded):
        raise ValueError
    return decoded


def _link_parts(value):
    if not isinstance(value, str):
        raise ValueError
    # Do not let urlsplit silently remove internal newlines/control characters.
    value = value.strip()
    if not value or any(ord(ch) < 32 or 127 <= ord(ch) < 160 for ch in value):
        raise ValueError
    if value.startswith('e1c://'):
        outer = urlsplit(value)
        if (not outer.netloc or not outer.path.strip('/') or not outer.fragment
                or any(ch.isspace() for ch in outer.netloc) or _BAD_ESCAPE.search(value)):
            raise ValueError
        # Check the encoding of the external base, but do not resolve it.
        _decode_component(outer.netloc)
        _decode_component(outer.path)
        _decode_component(outer.query)
        value = outer.fragment
    if not value.startswith(_PREFIX) or '#' in value or _BAD_ESCAPE.search(value) or any(ch.isspace() for ch in value):
        raise ValueError
    link = urlsplit(value)
    if link.scheme or link.netloc:
        raise ValueError
    metadata = _metadata(_decode_component(link.path[len(_PREFIX):]))
    pairs = parse_qsl(link.query, keep_blank_values=True, strict_parsing=True,
                      encoding='utf-8', errors='strict')
    if any(not key or any(ord(ch) < 32 or 127 <= ord(ch) < 160 for ch in key + val)
           for key, val in pairs):
        raise ValueError
    refs = [val for key, val in pairs if key == 'ref']
    if len(refs) != 1 or not _REF.fullmatch(refs[0]):
        raise ValueError
    return metadata, refs[0]


def from_link(navigation_link):
    try:
        metadata, ref = _link_parts(navigation_link)
        uuid = UUID('-'.join((ref[24:32], ref[20:24], ref[16:20], ref[:4], ref[4:16])))
    except (ValueError, UnicodeError):
        return failure('invalid_navigation_link', 'Use a 1C e1cib/data link (or an external e1c:// link) with one 32-digit ref.')
    return dict(ok=True, metadata=metadata, uuid=str(uuid))


def dispatch(action, arguments):
    """The same raw-argument contract for all entry points, before routing/I/O."""
    if arguments.get('connection_id') is not None:
        return failure('invalid_connection_id', 'Navigation link conversion does not select a connection; omit connection_id.')
    params = ('metadata', 'uuid') if action == 'convert_to_navigation_link' else ('navigation_link',)
    supplied = {k for k, v in arguments.items() if k != 'action' and v is not None}
    missing = [k for k in params if k not in supplied]
    unexpected = sorted(supplied.difference(params))
    if missing or unexpected:
        return dict(failure('invalid_arguments', 'Use only the required parameters of this offline conversion.'),
                    missing_parameters=missing, unexpected_parameters=unexpected)
    if action == 'convert_to_navigation_link':
        return to_link(arguments['metadata'], arguments['uuid'])
    return from_link(arguments['navigation_link'])
