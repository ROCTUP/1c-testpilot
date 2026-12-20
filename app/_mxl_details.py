"""Saved MXL properties shared by export reads and comparisons."""

import re

import _mxl_reader as M
import _reference_common as C


SECTIONS = ('values', 'notes', 'drilldowns', 'drawings', 'layout', 'formatting', 'printing')
TEXT_SECTIONS = ('notes', 'drawings', 'layout', 'printing')
GLOBAL_SECTIONS = frozenset(('layout', 'printing'))
CELL_SECTIONS = frozenset(('values', 'notes', 'drilldowns'))

_ARRAY = '51e7a0d2-530b-11d4-b98a-008048da3034'
_STRUCTURE = '4238019d-7e49-4fc9-91db-b6b951d5cf8e'
_REFERENCE = re.compile(r'[0-9]+:[0-9a-fA-F]{32}\Z')


def translations(pairs):
    return dict(sorted(pairs))


def content(cell):
    result = {}
    if cell.localized is not None:
        result['texts'] = translations(cell.localized)
    if cell.formatted is not None:
        result['markup'] = translations(cell.formatted[1][2:])
        result['markup_kind'] = cell.formatted[2]
    if cell.value is not None:
        result['value'] = value(cell.value)
    if cell.drilldown_parameter is not None:
        result['drilldown_parameter'] = cell.drilldown_parameter
    return result


def has_binary(value):
    return value is M._BINARY or isinstance(value, list) and any(map(has_binary, value))


def value(raw):
    """Describe a stored literal, never reconstruct a platform default."""
    C.check()
    tag = raw[0]
    if tag == 'U':
        return dict(type='undefined')
    if tag == 'S':
        return dict(type='string', value=raw[1])
    if tag == 'N':
        return dict(type='number', value=C.decimal(raw[1]))
    if tag == 'B':
        return dict(type='boolean', value=bool(raw[1]))
    if tag == 'D':
        digits = str(raw[1])
        return dict(type='date', value=f'{digits[:4]}-{digits[4:6]}-{digits[6:8]}T'
                                       f'{digits[8:10]}:{digits[10:12]}:{digits[12:]}')
    if tag != '#':
        return dict(type='unknown', tag=tag, available=False)
    guid = str(raw[1]).lower()
    payload = raw[2] if len(raw) == 3 else None
    if isinstance(payload, M.Atom) and _REFERENCE.fullmatch(payload):
        return dict(type='reference', type_id=guid, token=str(payload).lower())
    if guid in (_ARRAY, _STRUCTURE):
        try:
            if guid == _ARRAY:
                M._counted(payload, 1, 'array')
                return dict(type='array', values=[value(M._typed(item)) for item in payload[1:]])
            M._counted(payload, 1, 'structure')
            entries = {}
            names = set()
            for entry in payload[1:]:
                if not isinstance(entry,list) or len(entry)!=2:
                    raise M.Invalid('Unrecognized MXL structure entry.')
                key,item=entry
                key = M._typed(key)
                if key[0] != 'S' or not key[1] or key[1].casefold() in names:
                    raise M.Invalid('Unrecognized MXL structure key.')
                names.add(key[1].casefold())
                entries[key[1]] = value(M._typed(item))
            return dict(type='structure', values=dict(sorted(entries.items())))
        except M.Invalid:
            return dict(type='array' if guid==_ARRAY else 'structure',available=False)
    return dict(type='unknown', type_id=guid, available=False)


def type_pattern(record):
    result = []
    for item in record[1:]:
        tag, *qualifiers = item
        if tag == '#':
            guid=qualifiers[0]
            if isinstance(guid, tuple) and len(guid)==2 and guid[0]=='atom':guid=guid[1]
            entry=dict(type='reference',type_id=str(guid).lower())
            if len(qualifiers)>1:entry.update(available=False,qualifiers=qualifiers[1:])
            result.append(entry)
        elif tag in ('S', 'N', 'D', 'B'):
            entry = dict(type={'S':'string', 'N':'number', 'D':'date', 'B':'boolean'}[tag])
            if qualifiers:
                if tag == 'S' and qualifiers[1] in (0, 1):
                    entry.update(length=qualifiers[0], fixed=qualifiers[1] == 0)
                elif tag == 'N' and qualifiers[2] in (0, 1):
                    entry.update(digits=qualifiers[0], fraction_digits=qualifiers[1], nonnegative=bool(qualifiers[2]))
                elif tag == 'D' and qualifiers[0] in ('D', 'T'):
                    entry['part'] = {'D':'date', 'T':'time'}[qualifiers[0]]
                else:
                    entry.update(available=False, qualifiers=qualifiers)
            result.append(entry)
        else:
            result.append(dict(type='unknown', tag=tag, available=False))
    return result


def color(saved):
    if saved is None:
        return dict(available=False)
    record, override = saved
    kind, parts = record[1:3]
    if kind == 0 and len(parts) == 1 and 0 <= parts[0] <= 0xffffff:
        number = parts[0]
        code = f'#{number & 255:02X}{number >> 8 & 255:02X}{number >> 16:02X}'
        result = dict(kind='rgb', rgb=code)
    elif kind == 3 and len(parts) == 2:
        atom = parts[1]
        result = dict(kind='style', style_id=atom[1] if isinstance(atom, tuple) else str(atom))
    elif kind in (1, 2, 3, 4) and len(parts) == 1:
        result = dict(kind={1:'system', 2:'web', 3:'style', 4:'auto'}[kind], code=parts[0])
    else:
        return dict(available=False, saved_kind=kind)
    if override:
        result['style_override'] = override[2][0]
    if len(record) == 4:
        result['saved_parameter'] = record[3]
    return result


_STYLE_NAMES = (
    'font', 'left_border', 'top_border', 'right_border', 'bottom_border', 'border_color',
    'row_height', 'column_width', 'horizontal_alignment', 'vertical_alignment', 'text_color',
    'background_color', 'pattern', 'pattern_color', 'text_placement', 'fill_type', 'protected',
    'hidden', 'text_orientation', 'details_use', 'by_selected_columns', 'mark_negatives',
    'contains_value', 'value_type', 'number_format', 'control_type', 'hyperlink', None,
    'auto_mark_incomplete', 'mark_incomplete', 'indent', 'auto_indent', 'edit_format',
    'column_size_change', 'mask', 'picture', 'picture_horizontal_alignment',
    'picture_vertical_alignment', 'picture_size_mode', 'text_position', 'auto_width_calculation',
    'width_weight_factor', 'left_margin', 'top_margin', 'right_margin', 'bottom_margin',
)
_ALIGNMENT = {0:'left', 2:'right', 4:'justify', 5:'auto', 6:'center'}
_VERTICAL = {0:'top', 8:'bottom', 24:'center'}
_ENUM_STYLE = {
    8:_ALIGNMENT, 9:_VERTICAL, 14:{0:'auto', 1:'cut', 2:'block', 3:'wrap'},
    15:{0:'text', 1:'parameter', 2:'template'},
    19:{0:'cell', 1:'row', 2:'without_processing'}, 33:{0:'normal', 1:'quick_change'},
    36:_ALIGNMENT, 37:_VERTICAL, 38:{0:'real_size', 1:'stretch', 2:'proportionally', 4:'auto_size', 7:'by_font_size'},
    39:{0:'left', 1:'right', 2:'top', 3:'bottom', 4:'on_top', 5:'auto'},
}


def style_property(bit, drawing=False):
    if drawing and bit in (1, 2, 3, 4):
        return {1:'border', 2:'border_sides', 3:'drawing_flag_3', 4:'print'}[bit]
    if isinstance(bit, int):
        return (_STYLE_NAMES[bit] if 0 <= bit < len(_STYLE_NAMES) else None) or f'style_bit_{bit}'
    return bit


def font(record):
    version, kind, mask, *fields = record
    if kind == 0 and (version, len(record)) in ((6, 18), (7, 19)):
        result = dict(kind='absolute', name=record[16], height_tenths_pt=record[3], weight=record[7],
                      italic=bool(record[8]), underline=bool(record[9]), strikeout=bool(record[10]))
        if version == 7:
            result['scale_percent'] = record[18]
        return result
    if version != 7 or kind not in (1, 2, 3) or type(mask) is not int or len(fields) < 2:
        return dict(kind='unknown', saved_record=record, available=False)
    result = dict(kind={1:'system', 2:'style', 3:'auto'}[kind], scale_percent=fields[-1])
    if kind != 3:
        result['base'] = fields.pop(0)
    names = ('name', 'height_tenths_pt', 'weight', 'italic', 'underline', 'strikeout')
    explicit = [name for bit, name in enumerate(names) if mask & (1 << bit)]
    if len(fields) != len(explicit)+2 or mask & ~575 or fields[-2] != 1:
        return dict(kind=result['kind'], saved_record=record, available=False)
    result.update(zip(explicit, fields[:-2]))
    return result


def style_value(bit, saved, drawing=False):
    if saved is None:
        return dict(available=False)
    if drawing and bit == 2:
        return [name for i, name in enumerate(('left', 'top', 'right', 'bottom')) if saved & (1 << i)]
    if bit == 16 or drawing and bit == 4:
        return saved == 0
    if bit in (17, 20, 21, 22, 26, 28, 29, 40):
        return bool(saved)
    if bit == 0:
        return font(saved)
    if bit in (5, 10, 11, 13):
        return color(saved)
    if bit in (24, 32, 34):
        return translations(saved)
    if bit == 23:
        return type_pattern(saved)
    if bit in (1, 2, 3, 4) and len(saved) == 8:
        mode = 'drawing' if drawing else 'cell'
        styles = (('none', 'solid', 'dashed', 'dotted', 'dash_dotted', 'dash_dotted_dotted') if drawing else
                  ('none', 'solid', 'dotted', 'double', 'thin_dashed', 'thick_dashed', 'large_dashed'))
        code = saved[3]
        result = dict(kind=mode, style_code=code, width=saved[4], gap=bool(saved[7]))
        if type(code) is int and 0 <= code < len(styles):
            result['style'] = styles[code]
        return result
    if bit in _ENUM_STYLE:
        return _ENUM_STYLE[bit].get(saved, saved)
    return saved


def style(values, *, drawing=False):
    return {style_property(bit,drawing):style_value(bit,saved,drawing) for bit,saved in values.items()}


def unknown(value):
    if isinstance(value, dict):
        return value.get('available') is False or any(map(unknown, value.values()))
    if isinstance(value, (tuple,list)):
        return any(map(unknown,value))
    return False


def relation(left, right, exact):
    """True for proved matches, False for a difference, None for uncertainty."""
    C.check()
    if isinstance(left, dict) and isinstance(right, dict):
        left_unknown=left.get('available') is False
        right_unknown=right.get('available') is False
        uncertain=left_unknown or right_unknown
        keys=left.keys()|right.keys() if exact else left.keys()
        if uncertain:keys=keys-{'available','reason'}
        for key in keys:
            if key=='type' and (left_unknown and left.get(key)=='unknown' or right_unknown and right.get(key)=='unknown'):
                continue
            if key not in left or key not in right:
                if key not in left and left_unknown or key not in right and right_unknown:
                    continue
                return False
            child=relation(left[key],right[key],exact)
            if child is False:return False
            uncertain=uncertain or child is None
        return None if uncertain else True
    if isinstance(left,(tuple,list)) and isinstance(right,(tuple,list)):
        if len(left)!=len(right):return False
        uncertain=False
        for a,b in zip(left,right):
            child=relation(a,b,exact)
            if child is False:return False
            uncertain=uncertain or child is None
        return None if uncertain else True
    if unknown(left) or unknown(right):return None
    return left==right
