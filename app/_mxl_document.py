"""Semantic MXL projections built by the existing bounded structural reader.

There is no alternate MXL grammar here. Keep saved declarations, values and
resources distinct from a platform-resolved display representation.
"""
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import pairwise
from types import SimpleNamespace
import hashlib
import sys
import time

import _mxl_reader as M
import _mxl_details as X
import _reference_common as C
import _check_matching as matching


DEFAULT_SECTIONS=('cells','dimensions','merges','areas','images')
SECTIONS=('cells','dimensions','merges','formatting','areas','images','printing','notes','drilldowns','drawings','layout')
KNOWN_STYLE_BITS=frozenset(range(46))-{27}
_BOOLEAN_STYLE_BITS={16,17,20,21,22,26,28,40}


def canonical(value):
    if isinstance(value,M.Atom):return ('atom',str(value))
    if value is M._BINARY:return ('binary',)
    if isinstance(value,list):return tuple(canonical(v) for v in value)
    if isinstance(value,dict):return tuple(sorted((k,canonical(v)) for k,v in value.items()))
    return value


def address(cell):return f'R{cell[0]}C{cell[1]}'


def rectangle(value):
    if type(value) is not str:C.fail('invalid_arguments','Area must be a cell or rectangular address.')
    parts=value.split(':')
    if len(parts)>2:C.fail('invalid_arguments','Area must be R1C1 or R1C1:R2C2.')
    a=M.coordinates(parts[0]);b=M.coordinates(parts[-1])
    if a is None or b is None or a[0]>b[0] or a[1]>b[1]:
        C.fail('invalid_arguments','Area must be R1C1 or R1C1:R2C2.')
    return (*a,*b)


def intersects(a,b):return a[0]<=b[2] and b[0]<=a[2] and a[1]<=b[3] and b[1]<=a[3]


def intersection(a,b):
    if intersects(a,b):return (max(a[0],b[0]),max(a[1],b[1]),min(a[2],b[2]),min(a[3],b[3]))
    return None


@dataclass(frozen=True)
class Segment:
    top:int
    bottom:int
    left:int
    right:int
    relative_top:int
    offset:int

    @property
    def width(self):return self.right-self.left+1
    @property
    def size(self):return (self.bottom-self.top+1)*self.width


class Projection:
    """Sparse contiguous row ranges with their actual admissible column widths."""
    def __init__(self,doc,area=None,name=None):
        if area is not None and name is not None:C.fail('invalid_arguments','Use area or area_name, not both.')
        self.doc=doc;self.name=name
        self.definition=None
        self.whole=area is None and name is None
        grid_filter=None
        if name is not None:
            record=doc.area(name);self.definition=record
            top=record.get('row_start') or 1;bottom=record.get('row_end') or doc.structure.height
            left=record.get('column_start') or 1;right=record.get('column_end') or doc.structure.width
            grid=record['grid']
            # Column and rectangle names select their grid. Native row-area
            # extraction includes every requested row, across column sets.
            if record['kind']!='rows':grid_filter=grid
        elif area is not None:
            top,left,bottom,right=rectangle(area)
            if bottom>doc.structure.height or right>doc.structure.width:
                C.fail('area_not_found','The requested area is outside the saved document.')
        else:top,left,bottom,right=1,1,doc.structure.height,doc.structure.width
        self.bounds=(top,left,bottom,right)
        self.segments=[];self.total=0;self.rows=0
        cursor=top
        def add(a,b,g):
            if a>b:return
            if grid_filter is not None and g.guid!=grid_filter:return
            end=min(right,g.width)
            if area is not None and end!=right:
                C.fail('area_not_found','The requested coordinates are outside a row grid.')
            if end<left:return
            if self.segments and (previous:=self.segments[-1]).bottom+1==a and previous.left==left and previous.right==end:
                self.segments[-1]=Segment(previous.top,b,left,end,previous.relative_top,previous.offset)
            else:self.segments.append(Segment(a,b,left,end,self.rows+1,self.total))
            self.rows+=b-a+1;self.total+=(b-a+1)*(end-left+1)
        for index,(r,g) in enumerate(sorted(doc.structure.mapping.items())):
            if index%128==0:C.check()
            row=r+1
            if row<top:continue
            if row>bottom:break
            add(cursor,row-1,doc.structure.base);add(row,row,g);cursor=row+1
        add(cursor,bottom,doc.structure.base)
        self.starts=[s.top for s in self.segments]
        self.offsets=[s.offset for s in self.segments]
        self.relative_starts=[s.relative_top for s in self.segments]
        self.width=max((s.width for s in self.segments),default=0)

    def shape(self):
        shape=[]
        for s in self.segments:
            n=s.bottom-s.top+1
            if shape and shape[-1][1]==s.width:shape[-1][0]+=n
            else:shape.append([n,s.width])
        return shape

    def rank(self,cell):
        row,col=cell;i=bisect_right(self.starts,row)-1
        if i<0:return None
        s=self.segments[i]
        if row>s.bottom or not s.left<=col<=s.right:return None
        return s.offset+(row-s.top)*s.width+col-s.left

    def at(self,rank):
        if not 0<=rank<self.total:return None
        s=self.segments[bisect_right(self.offsets,rank)-1]
        r,c=divmod(rank-s.offset,s.width)
        return s.top+r,s.left+c

    def relative(self,cell):
        row,col=cell;i=bisect_right(self.starts,row)-1
        if i<0:return None
        s=self.segments[i]
        if row>s.bottom or not s.left<=col<=s.right:return None
        return s.relative_top+row-s.top,col-s.left+1

    def absolute(self,cell):
        row,col=cell;i=bisect_right(self.relative_starts,row)-1
        if i<0:return None
        s=self.segments[i];actual=s.top+row-s.relative_top
        if actual>s.bottom or not 1<=col<=s.width:return None
        return actual,s.left+col-1

    def pieces(self,rect):
        start=max(0,bisect_right(self.starts,rect[0])-1)
        for i in range(start,len(self.segments)):
            s=self.segments[i]
            if s.top>rect[2]:break
            piece=intersection(rect,(s.top,s.left,s.bottom,s.right))
            if piece is not None:yield piece

    def relative_rect(self,rect):
        out=[]
        for p in self.pieces(rect):
            a=self.relative(p[:2]);b=self.relative(p[2:])
            if out and out[-1][2]+1==a[0] and out[-1][1]==a[1] and out[-1][3]==b[1]:
                out[-1]=(out[-1][0],a[1],b[0],b[1])
            else:out.append((*a,*b))
        return tuple(out)

    def metadata(self):
        shape=self.shape()
        result=dict(area_name=self.name,bounds=list(self.bounds),rows=self.rows,columns=self.width,shape=shape[:32])
        if self.definition is not None:result.update(kind=self.definition['kind'],grid=self.definition['grid'])
        if len(shape)>32:result.update(shape_truncated=True,shape_segment_count=len(shape),shape_sha256=hashlib.sha256(C.encoded(shape)).hexdigest())
        return result


class Model:
    def __init__(self,structure,detail,geometry,cells,row_styles,styles,dims,issues,size):
        self.structure,self.detail,self.geometry=structure,detail,geometry
        self.cells,self.row_styles,self.styles=cells,row_styles,styles
        self.height,self.width=dims
        self.data_min=dims
        self.data_max=dims
        self.issues=issues
        self.size_bytes=size
        self.areas=[];self.placements=[];self.aliases=defaultdict(list)
        self.unknown_areas=set()
        self._catalog()

    def _catalog(self):
        grids={g.guid:g for g in [self.structure.base,*self.structure.variants]}
        names=self.detail['names'];seen={}
        conflicts=set();conflicting_ids=set()

        def drawing_id(record):
            if isinstance(record,list) and len(record)==3 and record[0]==2 and record[2]==0 and M._natural(record[1]):
                return record[1]
            return None

        for name,record in zip(names[1::2],names[2::2]):
            C.check()
            ident=drawing_id(record)
            if name in seen:
                if seen[name]!=record:
                    self.unknown_areas.add(name)
                    self.issues.update(('areas','images'))
                    ids={drawing_id(seen[name]),ident}-{None}
                    if ids:
                        conflicts.add(name)
                        conflicting_ids.update(ids)
                continue
            seen[name]=record
            if ident is not None:
                self.aliases[ident].append(name);continue
            if (not isinstance(record,list) or len(record)!=3 or record[0]!=1 or record[2]!=0
                    or not isinstance(record[1],list) or len(record[1])!=6):
                self.unknown_areas.add(name)
                self.issues.update(('areas','images'))
                continue
            kind,c1,r1,c2,r2,grid=record[1]
            if (type(kind) is not int or kind not in (1,2,3) or not M._guid(grid)
                    or any(type(n) is not int for n in (c1,r1,c2,r2))):
                self.unknown_areas.add(name)
                self.issues.add('areas')
                continue
            grid=str(grid).lower();g=grids.get(grid)
            if (g is None or
                (kind in (1,3) and not 0<=r1<=r2<self.structure.height) or
                (kind in (2,3) and not 0<=c1<=c2<g.width) or
                (kind==1 and (c1,c2)!=(-1,-1)) or (kind==2 and (r1,r2)!=(-1,-1))):
                self.unknown_areas.add(name)
                self.issues.add('areas')
            self.areas.append(dict(name=name,kind={1:'rows',2:'columns',3:'rectangle'}[kind],grid=grid,
                 row_start=None if kind==2 else r1+1,row_end=None if kind==2 else r2+1,
                 column_start=None if kind==1 else c1+1,column_end=None if kind==1 else c2+1))
        self.areas.sort(key=lambda x:x['name'])
        for area in self.areas:
            if area['name'] in self.unknown_areas:
                area.update(available=False,reason='named_area_coverage_unavailable')
        drawings=self.detail.get('drawings',())
        drawing_counts=Counter(d[10] for d in drawings)
        self.ambiguous_drawings={ident for ident,count in drawing_counts.items() if count>1}
        self.ambiguous_alias_drawings=conflicting_ids
        orphaned=set(self.aliases)-drawing_counts.keys()
        self.ambiguous_drawing_names=conflicts|{name for ident in self.ambiguous_drawings|orphaned
                                               for name in self.aliases.get(ident,())}
        self.unknown_areas.update(self.ambiguous_drawing_names)
        if self.ambiguous_drawings or self.ambiguous_drawing_names:self.issues.add('images')
        if conflicts:
            for ident in conflicting_ids:
                if ident in self.aliases:self.aliases[ident]=[name for name in self.aliases[ident] if name not in conflicts]
        for d in drawings:
            C.check();kind=d[1];drawing_id=d[10]
            if drawing_id in self.ambiguous_drawings:continue
            if kind!=5:
                if kind==10:self.issues.add('images')
                continue
            c1,r1,x1,y1,c2,r2,x2,y2=d[2:10]
            if min(c1,r1,c2,r2)<0 or r2<r1 or c2<c1:
                self.issues.add('images');continue
            pic=self.picture(d[11])
            if pic is None:continue
            self.placements.append(dict(kind='drawing',names=sorted(self.aliases.get(drawing_id,[])),
                start=address((r1+1,c1+1)),end=address((r2+1,c2+1)),offsets=[x1,y1,x2,y2],offset_unit='1/288 inch',**pic))
        if self.detail.get('background') is not None:
            self.placements.append(dict(kind='background',names=[],**self.detail['background']))
        for cell,record in self.cells.items():
            style=self.detail['style_records'][record['style']]
            if style.get(35):
                pic=self.picture(style[35])
                if pic is not None:self.placements.append(dict(kind='cell',names=[],address=address(cell),**pic))
            if record.get('note_picture'):
                pic=self.picture(record['note_picture'])
                if pic is not None:self.placements.append(dict(kind='note',names=[],address=address(cell),**pic))
        def has_picture(style):
            return self.picture(style.get(35,0)) is not None
        style_records=self.detail['style_records']
        inherited=set(self.row_styles.values())
        inherited.update(i for g in grids.values() for i in (*g.styles,g.format_index))
        if has_picture(self.detail['defaults']) or any(has_picture(style_records[i]) for i in inherited):
            self.issues.add('images')
        if any(has_picture(style_records[idx]) for cell in self.detail.get('headers',())
               for idx in (cell.style,*cell.note_styles)) or any(
               cell.note_drawing and not _known_note_drawing(cell.note_drawing) for cell in self.detail.get('headers',())):
            self.issues.add('images')
        self.placements.sort(key=lambda x:(x['kind'],tuple(x['names']),x.get('address',x.get('start','')),
                                           x.get('sha256',''),str(x.get('resource',''))))

    def picture(self,index):
        pics=self.detail['palettes']['pictures']
        return pics[index-1] if 1<=index<=len(pics) else None

    def area(self,name):
        if name in self.unknown_areas:
            C.fail('named_area_coverage_unavailable','The geometry of this named area could not be verified.',area_name=name)
        for a in self.areas:
            if a['name']==name:return a
        if any(name in names for names in self.aliases.values()):
            C.fail('named_area_is_drawing','This name identifies a drawing. Image resources are listed by get_document_images.')
        C.fail('named_area_not_found','The named area is not present in the saved document.',area_name=name)

    def projection(self,area=None,area_name=None):return Projection(self,area,area_name)

    def span(self,cell):
        result=self.geometry.span(cell[0]-1,cell[1]-1)
        return tuple(x+1 for x in result) if result else None

    def items(self,projection):
        for i,(cell,record) in enumerate(self.cells.items()):
            if i%128==0:C.check()
            if record['data'] is False:continue
            span=record['span']
            if span:
                pieces=list(projection.pieces(span))
                if not pieces:continue
                start=pieces[0][:2]
            elif projection.rank(cell) is not None:start=cell
            else:continue
            yield projection.rank(start),projection.relative(start),cell,record

    def with_presentations(self,values):
        # Never mutate an already published observation. Copies share only
        # immutable declarations and resource summaries.
        changed={}
        for cell,record in self.cells.items():
            value=values.get(address(cell))
            if record['text'] is None and type(value) is str:
                changed[cell]=dict(record,text=value.replace('\r\n','\n'))
        if not changed:return self
        import copy
        result=copy.copy(self);result.cells=dict(self.cells);result.cells.update(changed)
        result.size_bytes=self.size_bytes+M._size(changed)+len(self.cells)*64
        return result

    def pending(self,projection):return tuple(address(cell) for _,_,cell,r in self.items(projection) if r['text'] is None)

    def page(self,start_address=None,max_cells=1000,area=None,area_name=None,*,limit=C.DEFAULT_RESPONSE,query=None):
        projection=self.projection(area,area_name)
        start=0 if start_address is None else projection.rank(M.coordinates(start_address) or (0,0))
        if start is None:C.fail('invalid_arguments','start_address is outside the selected document area.')
        end=min(projection.total,start+max_cells)
        out=dict(ok=True,complete=end==projection.total,coverage_complete='cells' not in self.issues,
            next_address=None,has_more=end<projection.total,scanned_cells=end-start,nonempty_cells=0,
            dimensions=dict(rows=self.height,columns=self.width),resolved_area=projection.metadata(),
            unavailable_cells=[],unknown_cell_count=0,merged_cells_identified='merges' not in self.issues)
        entries=[]
        for rank,relative,cell,record in self.items(projection):
            if start<=rank<end:entries.append((rank,cell,record))
        rows=[];matches=[];unknown=[];used=0;stop=end
        # Address order is stable, even when an anchor is outside the area.
        for rank,cell,record in sorted(entries,key=lambda x:(x[0],x[1])):
            text=record['text'];span=record['span'];is_unknown=text is None
            if text=='':continue
            if query is not None and not is_unknown:
                wanted,mode,sensitive=query;v=text if sensitive else text.casefold();w=wanted if sensitive else wanted.casefold()
                if (w in v if mode=='contains' else w==v) is False:continue
            entry=dict(address=address(cell))
            if span:entry.update(row_span=span[2]-span[0]+1,column_span=span[3]-span[1]+1)
            if is_unknown:entry['reason']='presentation_unavailable'
            else:entry['text']=text
            if query is not None and not is_unknown:entry.update(row=cell[0],column=cell[1])
            cost=max(C.payload_size(entry),C.payload_size(entry,toon=True))+128
            ceiling=max(1024,limit-2048-C.payload_size(out))
            if cost>ceiling and not is_unknown:
                entry.pop('text');entry.update(text_preview=text[:min(500,ceiling//16)],text_truncated=True,text_length=len(text),text_sha256=hashlib.sha256(text.encode('utf8')).hexdigest())
                cost=max(C.payload_size(entry),C.payload_size(entry,toon=True))+128
            if used and used+cost>ceiling:
                stop=rank;break
            used+=cost
            if is_unknown:unknown.append(entry)
            elif query is not None:matches.append(entry)
            else:
                if not rows or rows[-1]['row']!=cell[0]:rows.append(dict(row=cell[0],cells=[]))
                rows[-1]['cells'].append(entry)
        out.update(complete=stop==projection.total,has_more=stop<projection.total,
                   next_address=address(projection.at(stop)) if stop<projection.total else None,
                   scanned_cells=stop-start,unavailable_cells=unknown,unknown_cell_count=None if 'cells' in self.issues else len(unknown),
                   coverage_complete=out['coverage_complete'] and not unknown)
        if query is None:out.update(rows=rows,nonempty_cells=sum(len(r['cells']) for r in rows))
        else:out.update(matches=matches,match_count=len(matches),nonempty_cells=len(matches))
        return out


def saved_picture(picture):
    if picture is None:
        return ('empty',)
    if 'resource' in picture:
        return ('reference',canonical(picture['resource']),picture.get('_parameters',()))
    if 'sha256' in picture:
        return ('embedded',picture['sha256'],picture.get('_parameters',()))
    return None


def _palette_value(detail,palette,index):
    palettes = detail['palettes']
    if palette=='pictures':
        return saved_picture(palettes[palette][index-1] if index else None)
    if palette=='lines':
        return canonical(detail['lines'][index]) if type(index) is int and 0<=index<len(detail['lines']) else None
    if palette=='colors':
        override=detail['color_overrides'].get(index,())
        value=palettes[palette][index]
        # 8.5 round-trips the 8.3 RGB/style forms with a repeated color kind.
        if len(value)==4 and value[1] in (0,3) and value[3]==value[1]:value=[3,*value[1:3]]
        return None if override is None else canonical([value,override])
    value=palettes[palette][index]
    # The same absolute fonts in native 8.3 and 8.5 exports differ only here.
    if palette=='fonts' and len(value)==20 and value[:2]==[8,0] and value[-1]==0:
        value=[7,*value[1:-1]]
    if palette in ('formats','masks'):
        return tuple(sorted({tuple(pair) for pair in value[2:]}))
    return canonical(value)


def canonical_style(detail, style, *, drawing=False, cache=None, reader=None):
    """Use None for a property we saw but cannot interpret in this role."""
    if reader is not None:
        reader.memory.retain(96+64*len(style))
    resolved = {}
    for bit, value in style.items():
        palette = M.STYLE_PALETTES.get(bit)
        if bit not in KNOWN_STYLE_BITS or bit in (32,34) and detail['version']<12:
            resolved[bit] = None
        elif drawing and bit in (2,3,4):
            limit = {2:15,4:1}.get(bit)
            resolved[bit] = value if limit is not None and type(value) is int and 0<=value<=limit else None
        elif palette is not None and type(value) is not int:
            resolved[bit] = None
        elif palette is not None:
            key=palette,value
            if cache is not None and key in cache:
                resolved[bit]=cache[key]
                continue
            item=_palette_value(detail,palette,value)
            if reader is not None:
                reader.memory.retain(96+M._size(item,reader.deadline,reader.closed))
            if cache is not None:cache[key]=item
            resolved[bit]=item
        elif bit==7:
            resolved[bit] = (value+32768)%65536-32768 if type(value) is int else None
        elif (type(value) is not int or bit in _BOOLEAN_STYLE_BITS and value not in (0,1)
              or bit==29 and value!=0 or bit in X._ENUM_STYLE and value not in X._ENUM_STYLE[bit]):
            resolved[bit] = None
        else:
            resolved[bit] = canonical(value)
    return resolved


def stored(cell,style,canon,language):
    if not cell.known or cell.control:return None
    decorations=tuple((b,canon[b]) for b in (15,22,23,24,25) if b in canon)
    if cell.value is not None:
        tag=cell.value[0]
        if tag not in ('S','N','D','B','#','U') or X.has_binary(cell.value):return None
        if tag=='N':
            value=C.decimal(cell.value[1])
        elif tag=='#':
            typed=X.value(cell.value)
            if typed['type']=='unknown':value=canonical(cell.value[1:])
            elif X.unknown(typed):return None
            else:value=canonical(typed)
        else:value=canonical(cell.value[1:])
        return ('typed',tag,value,canonical(cell.localized),canonical(cell.formatted),decorations)
    if cell.localized is not None:
        return ('localized',language,tuple(sorted({k:v for k,v in cell.localized}.items())),canonical(cell.formatted),decorations)
    if style.contains_value:return ('default',decorations)
    return ('empty',)


def _known_note_drawing(record):
    return len(record)==12 and all(type(value) is int for value in record[2:]) and record[11] in (0,1)


def _position(record):
    c1,r1,x1,y1,c2,r2,x2,y2=record[2:10]
    return dict(start=address((r1+1,c1+1)),end=address((r2+1,c2+1)),
                offsets=[x1,y1,x2,y2],offset_unit='1/288 inch')


def _note(cell,detail):
    item=dict(texts=X.translations(cell.note_text))
    drawing=cell.note_drawing
    if drawing is None:return item
    if not _known_note_drawing(drawing):
        item['drawing']=dict(available=False,reason='note_drawing_unavailable')
        return item
    head=M._cell(drawing[0],detail['version'])
    style=canonical_style(detail,detail['style_records'][head.style],drawing=True)
    inner=dict(_position(drawing),auto_size=bool(drawing[11]),formatting=X.style(style,drawing=True),**X.content(head))
    if not head.known or head.control or head.note or head.drilldown is not None:
        inner.update(available=False,reason='note_drawing_unavailable')
    item['drawing']=inner
    return item


def _cell_details(cell,detail,style,sections):
    if not cell.known:return {s:dict(available=False,reason='cell_record_unavailable') for s in sections}
    result={}
    if 'notes' in sections and cell.note:
        result['notes']=_note(cell,detail)
    if 'drilldowns' in sections and (cell.drilldown is not None or cell.drilldown_parameter is not None):
        item={}
        if cell.drilldown is not None:item['value']=X.value(cell.drilldown)
        if cell.drilldown_parameter is not None:item['parameter']=cell.drilldown_parameter
        result['drilldowns']=item
    if 'values' in sections and (cell.value is not None or cell.localized is not None or style.contains_value or cell.control):
        item=X.content(cell)
        item.pop('drilldown_parameter',None)
        if cell.control:
            item.update(available=False,reason='control_value_unavailable')
            if style.control_index is not None:
                item['control_type']=str(detail['palettes']['controls'][style.control_index])
        elif cell.value is None and style.contains_value:
            item['state']='default'
        if style.type_index is not None:
            item['value_type']=X.type_pattern(detail['palettes']['types'][style.type_index])
        if style.fill_type in (1,2) and cell.localized and '' in item.get('texts',{}):
            item['parameter' if style.fill_type==1 else 'template']=item['texts']['']
        result['values']=item
    return result


def _layout_records(structure,detail,reader=None):
    languages=detail['language_settings']
    result={}
    def retain(key,item):
        if reader is not None:reader.memory.retain(64+M._size((key,item),reader.deadline,reader.closed))
        result[key]=item
    retain(('document',),dict(template=structure.template,step='without_move' if detail['template_step']==3 else 'default',
                             current_language=languages[0],default_language=languages[1],grid_rows=structure.height,
                             grid_columns=structure.width,base_columns=structure.base.width))
    for code,name,description in zip(languages[4:-1:3],languages[5:-1:3],languages[6:-1:3]):
        key=('language',code)
        item=dict(language=code,name=name,description=description)
        retain(key,dict(language=code,available=False) if key in result else item)
    # The geometry is independent of the order and local GUIDs of the grids.
    pending=None
    def band(start,end,width,grid):
        nonlocal pending
        if start>end:return
        if pending and pending[1]+1==start and pending[2:]==(width,grid):
            pending=(pending[0],end,width,grid)
            return
        if pending:retain_band(pending)
        pending=(start,end,width,grid)

    def retain_band(value):
        first,last,width,grid=value
        retain(('grid',first,last),dict(row_start=first,row_end=last,columns=width,grid=grid))

    start=1;number_by_guid={structure.base.guid:0}
    for row,grid in sorted(structure.mapping.items()):
        C.check();row+=1
        number=number_by_guid.setdefault(grid.guid,len(number_by_guid))
        band(start,row-1,structure.base.width,0)
        band(row,row,grid.width,number)
        start=row+1
    band(start,structure.height,structure.base.width,0)
    if pending:retain_band(pending)
    for axis in ('row','column'):
        for group in detail[axis+'_groups']:
            C.check()
            start,end,depth=(group[k] for k in ('start','end','depth'))
            retain(('group',axis,start,end,depth),dict(axis=axis,start=start,end=end,depth=depth,
                    texts=X.translations(group['names']),closed=group['closed'],placement=group['placement']))
    colors=detail['palettes']['colors']
    for i,slot in enumerate(detail['group_and_header_color_slots'],1):
        saved=_palette_value(detail,'colors',slot) if 0<=slot<len(colors) else None
        retain(('group_and_header_color',i),dict(position=i,color=X.color(saved)))
    if detail['vertical_breaks']:
        retain(('vertical_separators',),dict(positions=detail['vertical_breaks']))
    return result


def _metadata_view(r,structure,sections,geometry_error=None):
    model=SimpleNamespace(structure=SimpleNamespace(height=structure.height,width=structure.width),
                          height=None,width=None,geometry_error=geometry_error,
                          loaded_sections=sections,has_cells=False)
    if 'printing' in sections:
        model.printing=printing_records(structure,r.detail,reader=r)
        r.memory.retain(M._size((model.printing[0],tuple(model.printing[1])),r.deadline,r.closed))
    if 'layout' in sections:
        model.layout=_layout_records(structure,r.detail,reader=r)
    model.size_bytes=r.memory.used+1024
    if model.size_bytes>r.budget:raise M.Unsupported('The extended MXL model exceeds the memory budget.')
    return model


def read(path,*,budget=128*1024**2,deadline=None,closed=None,pixels=False,printing_only=False,
         keep_printing=False,keep_areas=False,sections=()):
    requested=frozenset(('printing',) if printing_only else sections)
    global_sections=requested & X.GLOBAL_SECTIONS
    if keep_printing:global_sections=global_sections|{'printing'}
    metadata_only=bool(requested) and requested <= X.GLOBAL_SECTIONS
    with M.reader(path,deadline,budget,closed) as r:
        r.detail={'images':not metadata_only,'pixels':pixels,'printing_only':metadata_only}
        s=M._structure(r)
        detail=r.detail
        if metadata_only:
            return _metadata_view(r,s,global_sections)
        try:
            geometry=M.MergeGeometry(s,r)
        except M.GeometryUnavailable as exc:
            if keep_areas:
                # Named areas and row-to-grid assignments have been verified
                # by the structural pass even when merges are ambiguous.
                model=Model(s,detail,None,{},{},[],(None,None),{'cells','merges','images','formatting'},r.memory.used)
                model.loaded_sections=global_sections|{'areas'}
                model.has_cells=False
                if 'layout' in global_sections:
                    model.layout=_layout_records(s,detail,reader=r)
                    model.size_bytes=r.memory.used
                model.size_bytes+=M._size((model.areas,model.placements),deadline,closed)
                if model.size_bytes>budget:raise M.Unsupported('The extended MXL model exceeds the memory budget.')
                model.geometry_error=str(exc)
                return model
            if global_sections:return _metadata_view(r,s,global_sections,str(exc))
            raise
        styles=[];cache={}
        for index,style in enumerate(detail['style_records']):
            if index%128==0:r.check()
            styles.append(canonical_style(detail,style,cache=cache,reader=r))
        detail['canonical_defaults']=canonical_style(detail,detail['defaults'],cache=cache,reader=r)
        detail['drawing_formats']={idx:canonical_style(detail,detail['style_records'][idx],drawing=True,cache=cache,reader=r)
                                   for idx in {d[0][1] for d in detail['drawings']}}
        issues=set();cells={};row_styles={};height=width=0
        detail_sections=requested & X.CELL_SECTIONS
        maybe_height=maybe_width=0
        if s.inherited_value:
            issues.add('cells')
            maybe_height,maybe_width=s.height,s.width
        outside_cells={};outside_rows={}
        r.p,r.first,r.ended=s.rows_start,False,False
        for _ in range(s.row_count):
            row,style,count=r.index(),r.index(),r.count()
            grid=s.mapping.get(row,s.base)
            if style:
                records=outside_rows if row>=s.height else row_styles
                records[row+1]=style
                r.memory.retain(64)
            for _ in range(count):
                col=r.index();cell=M._cell(r.take(),r.version)
                if row>=s.height or col>=grid.width:
                    if cell.style:
                        r.memory.retain(128)
                        outside_cells[(row+1,col+1)]=cell.style
                    continue
                st=s.styles[cell.style];text=None;span=None
                try:data,text=M._presentation(cell,st,s.language,s.template)
                except M.Unsupported:data=None
                if data is not False:
                    try:
                        sp=geometry.span(row,col)
                        if sp and sp[:2]!=(row,col):raise M.Unsupported('Cell is covered by another merge.')
                        span=tuple(v+1 for v in sp) if sp else None
                    except M.Unsupported:
                        issues.update(('cells','merges'))
                        maybe_height,maybe_width=s.height,s.width
                    end_row,end_col=span[2:] if span else (row+1,col+1)
                    if data is None:
                        maybe_height=max(maybe_height,end_row);maybe_width=max(maybe_width,end_col)
                    else:
                        height=max(height,end_row);width=max(width,end_col)
                note_picture=0
                if cell.note_drawing:
                    note_picture=detail['style_records'][cell.note_styles[0]].get(35,0)
                    if not _known_note_drawing(cell.note_drawing):issues.add('images')
                value=stored(cell,st,styles[cell.style],s.language)
                if cell.style or data is not False or cell.picture_parameter is not None or cell.mask&44 or detail_sections and st.contains_value:
                    record=dict(data=data,text=text,stored=value,style=cell.style,span=span,formatted=canonical(cell.formatted))
                    if cell.control or not cell.known or cell.note_drawing and not _known_note_drawing(cell.note_drawing):
                        record['formatting_unknown']=True
                    if cell.picture_parameter is not None:
                        record['picture_parameter']=cell.picture_parameter
                    if note_picture:record['note_picture']=note_picture
                    if detail_sections:
                        observations=_cell_details(cell,detail,st,detail_sections)
                        if observations:
                            record['details']=observations
                            if span is None:
                                try:
                                    anchor=geometry.span(row,col)
                                    if anchor:record['detail_span']=tuple(v+1 for v in anchor)
                                except M.Unsupported:
                                    record['detail_span_unknown']=True
                    r.memory.retain(M._size(record,deadline,closed)+128)
                    cells[(row+1,col+1)]=record
        detail['outside_cells']=outside_cells
        detail['outside_rows']=outside_rows
        # Header/footer cells and unsupported embedded drawings are not
        # silently treated as an empty image collection.
        for rect in s.ordinary:
            try:geometry._local_span(rect)
            except M.Unsupported:issues.add('merges')
        r.check()
        layout=_layout_records(s,detail,reader=r) if 'layout' in global_sections else None
        model=Model(s,detail,geometry,cells,row_styles,styles,(height,width),issues,r.memory.used+2048)
        model.has_cells=True
        model.loaded_sections=frozenset(SECTIONS)-{'notes','drilldowns','layout'}|detail_sections
        if layout is not None:
            model.layout=layout
            model.loaded_sections=model.loaded_sections|{'layout'}
        model.data_max=(max(height,maybe_height),max(width,maybe_width))
        model.height=height if height==model.data_max[0] else None
        model.width=width if width==model.data_max[1] else None
        model.size_bytes+=M._size((model.areas,model.placements),deadline,closed)
        if model.size_bytes>budget:raise M.Unsupported('The extended MXL model exceeds the memory budget.')
        # Geometry uses only bounded metadata after the mmap is closed.
        # Do not retain a source-backed Reader or an expired capture deadline.
        r.source=None;r.deadline=None;r.closed=None
        r.check=lambda:C.check()
        return model


def catalog_page(entries,kind,*,offset,limit,cap,complete,total_name):
    if offset>len(entries):C.fail('invalid_arguments','offset is outside the saved catalog.')
    out=dict(ok=True,complete=complete,total_count=len(entries) if complete else None,offset=offset,next_offset=None)
    result=[];used=0
    for i,item in enumerate(entries[offset:offset+limit],offset):
        C.check()
        cost=max(C.payload_size(item),C.payload_size(item,toon=True))+64
        ceiling=cap-1536
        if cost>ceiling:
            names=item.get('names') or [item.get('name','')]
            item=dict(index=i,item_omitted=True,name_preview=str(names[0])[:200],
                      name_sha256=hashlib.sha256(C.encoded(names)).hexdigest())
            cost=C.payload_size(item)+64
        if used and used+cost>ceiling:break
        result.append(item);used+=cost
    end=offset+len(result)
    out.update({kind:result,'next_offset':end if end<len(entries) else None})
    if not complete:out['observed_count']=len(entries)
    return out


def catalog(model,action,name,offset,limit,cap):
    key='areas' if action=='get_document_areas' else 'images'
    budget=matching.Budget()
    records=model.areas if key=='areas' else model.placements
    # Pixel digests belong only to optional matching internals.
    records=[{k:v for k,v in r.items() if k not in ('pixels_sha256','_parameters')} for r in records
             if name is None or any(matching.match_name(name,v,budget) for v in ([r['name']] if key=='areas' else r['names']))]
    return catalog_page(records,key,offset=offset,limit=limit,cap=cap,complete=key not in model.issues,total_name=key)


def _printing_items(doc):
    values,unknown=doc.printing if hasattr(doc,'printing') else printing_records(doc.structure,doc.detail,doc.styles or None)
    for key in sorted(values.keys()|unknown):
        C.check()
        if key in unknown:
            yield dict(property=key,available=False,reason='printing_property_unavailable')
            continue
        value=values[key]
        item=dict(property=key)
        if key.endswith('.text'):
            item.update(language=value[0],texts=dict(value[1]))
        elif key=='print_area':
            kind,c1,r1,c2,r2,members=value
            item.update(kind={1:'rows',2:'columns',3:'rectangle'}[kind],
                        row_start=r1+1 if r1>=0 else None,row_end=r2+1 if r2>=0 else None,
                        column_start=c1+1 if c1>=0 else None,column_end=c2+1 if c2>=0 else None)
            if members:item['row_ranges']=members
        elif key.startswith('repeat_'):
            item.update(start=value[0],end=value[1])
            if len(value)>2:item['row_ranges']=value[2]
        elif '.format.' in key:
            item.update(property=key.rsplit('.',1)[0]+'.'+X.style_property(int(key.rsplit('.',1)[1])),
                        value=X.style_value(int(key.rsplit('.',1)[1]),value))
        else:item['value']=value
        yield item


def _formatting_items(doc,p):
    records,bands=_format_records(doc,p)
    for identity,style in sorted(records.items()):
        C.check();role,*position=identity
        item=dict(kind=role,properties=X.style(style))
        if role=='row':item['row']=p.absolute((position[0],1))[0]
        elif role=='outside_row':item['row']=position[0]
        elif role=='cell':item['address']=address(p.absolute(position))
        elif role=='outside_cell':item['address']=address(position)
        if style:yield item
    for (role,column),entries in sorted(bands.items()):
        for start,end,style in entries:
            first=max(0,bisect_right(p.relative_starts,start)-1)
            for index in range(first,len(p.segments)):
                C.check()
                segment=p.segments[index]
                if segment.relative_top>end:break
                lo=max(start,segment.relative_top)
                hi=min(end,segment.relative_top+segment.bottom-segment.top)
                if lo>hi:continue
                item=dict(kind=role,row_start=segment.top+lo-segment.relative_top,
                          row_end=segment.top+hi-segment.relative_top,properties=X.style(style))
                if role=='column':item['column']=segment.left+column-1
                elif role=='outside':item['column']=column
                yield item
    for record,names,_ in _drawing_locations(doc,p):
        yield dict(kind='drawing',names=names,**_position(record),properties=X.style(_drawing_style(doc,record),drawing=True))


def _detail_rows(doc,section,args):
    if section=='layout':
        layout=doc.layout if hasattr(doc,'layout') else _layout_records(doc.structure,doc.detail)
        for key,item in sorted(layout.items()):yield dict(kind=key[0],**item)
    elif section=='printing':
        yield from _printing_items(doc)
    else:
        p=doc.projection(args.get('area'),args.get('area_name'))
        if section in X.CELL_SECTIONS:
            for _,cell,_,item in _cell_detail_items(doc,p,section):yield dict(address=address(cell),**item)
        elif section=='formatting':
            yield from _formatting_items(doc,p)
        elif section=='drawings':
            for record,names,location in sorted(_drawing_locations(doc,p),key=lambda x:(x[2][1],x[0][1],x[1])):
                kind=location[0]
                item=dict(kind=_DRAWING_KINDS[kind],names=names,**_position(record),**_drawing_content(doc,record))
                item['formatting']=X.style(_drawing_style(doc,record),drawing=True)
                if kind==5:
                    picture=doc.picture(record[11])
                    if picture is not None:item['image']={k:v for k,v in picture.items() if not k.startswith('_') and k!='pixels_sha256'}
                if kind==10:
                    item.update(kind='gantt' if str(record[11]).lower()==_GANTT else 'chart',
                                chart_type=str(record[11]).lower(),payload=dict(available=False))
                if record[10] in doc.ambiguous_drawings:item.update(available=False,reason='drawing_identity_unavailable')
                elif record[10] in doc.ambiguous_alias_drawings:item.update(available=False,reason='drawing_name_unavailable')
                yield item


def _search_detail(item,wanted,exact,case_sensitive):
    texts=list(item.get('texts',{}).items())
    nested=item.get('drawing',{})
    texts.extend(nested.get('texts',{}).items())
    for part in (item,nested):
        if 'property' in part and not part['property'].endswith('.value'):continue
        value=part.get('value')
        if isinstance(value,dict) and value.get('type')=='string':texts.append(('',value['value']))
    languages=set()
    for lang,text in texts:
        C.check()
        candidate=text if case_sensitive else text.casefold()
        matched=candidate==wanted if exact else wanted in candidate
        if matched:languages.add(lang)
    return sorted(languages)


def _detail_unavailable(item,section,query):
    if not query:return X.unknown(item)
    if section=='layout':return item.get('kind')=='group' and item.get('available') is False
    if section=='printing':
        name=item['property']
        return item.get('available') is False and (name in _HEADERS or name.endswith(('.text','.content','.value')))
    if section=='notes':return item.get('available') is False or item.get('drawing',{}).get('available') is False
    return item.get('available') is False


def detail_page(doc,args,*,query=False):
    section=args['section'];offset=args['offset'];limit=args['limit'];cap=args['max_response_bytes']
    if section not in doc.loaded_sections:
        C.fail('document_section_unavailable','The saved document section could not be read.',section=section)
    if section not in X.GLOBAL_SECTIONS and not doc.has_cells:
        C.fail('merge_geometry_unavailable','The saved document geometry could not be verified.',section=section)
    key='matches' if query else 'items'
    page=[];observed=used=0;unavailable=[];incomplete=False
    if section=='drawings' and doc.ambiguous_drawing_names:
        incomplete=True
        unavailable.append(dict(reason='drawing_name_unavailable',names=sorted(doc.ambiguous_drawing_names)[:20]))
    searched=args['text'] if query else None
    if query and not args['case_sensitive']:searched=searched.casefold()
    try:
        for item in _detail_rows(doc,section,args):
            C.check()
            if _detail_unavailable(item,section,query):
                incomplete=True
                if len(unavailable)<20:
                    location={k:item[k] for k in ('address','kind','start','property') if k in item}
                    unavailable.append(dict(reason=item.get('reason','saved_property_unavailable'),**location))
            if query:
                languages=_search_detail(item,searched,args['match']=='exact',args['case_sensitive'])
                if not languages:continue
                item=dict(item,matched_languages=languages)
            rank=observed;observed+=1
            if rank<offset or rank!=offset+len(page) or len(page)>=limit:continue
            ceiling=cap-2048
            item=C.jsonable(item)
            cost=max(C.payload_size(item),C.payload_size(item,toon=True))+96
            if cost>ceiling:
                reduced=C.preview(item,max(32,min(200,ceiling//16)))
                reduced=dict(reduced,item_truncated=True)
                cost=max(C.payload_size(reduced),C.payload_size(reduced,toon=True))+96
                if cost>ceiling:
                    payload=C.encoded(item)
                    reduced={k:item[k] for k in ('address','kind','start','property') if k in item}
                    reduced.update(item_truncated=True,value_length=len(payload),
                                   value_sha256=hashlib.sha256(payload).hexdigest())
                    cost=max(C.payload_size(reduced),C.payload_size(reduced,toon=True))+96
                item=reduced
            if cost+used>ceiling:continue
            page.append(item);used+=cost
    except matching.Limit:
        incomplete=True
        unavailable.append(dict(reason='formatting_work_limit'))
    if offset>observed:C.fail('invalid_arguments','offset is outside the saved document section.')
    if not page and offset<observed:
        C.fail('response_budget_exceeded','The selected page exceeds the response budget.')
    end=offset+len(page)
    result=dict(ok=True,section=section,complete=not incomplete,offset=offset,
                next_offset=end if end<observed else None,total_count=None if incomplete else observed,**{key:page})
    if query:result['match_count']=len(page)
    if incomplete:result.update(observed_count=observed,unavailable=unavailable)
    return result


def _area_masks(doc,projection,names,*,expected):
    masks=[];missing=[]
    for name in names or ():
        try:p=doc.projection(area_name=name)
        except C.Failure as exc:
            if exc.code=='named_area_not_found' and not expected:missing.append(name);continue
            if expected and exc.code=='named_area_not_found':C.fail('invalid_baseline_area','An ignored or numeric named area is absent.',area_name=name)
            raise
        for s in p.segments:
            masks.extend(projection.relative_rect((s.top,s.left,s.bottom,s.right)))
    return masks,missing


def baseline_projection(doc,args):
    """Validate expected named/coordinate selectors before live SaveAs."""
    try:
        p=doc.projection(args.get('area'),args.get('area_name'))
        _area_masks(doc,p,args.get('ignore_areas'),expected=True)
        used=[];rules=[]
        for rule in args.get('numeric_rules') or ():
            C.check()
            rects=[rectangle(rule['area'])] if 'area' in rule else _area_masks(doc,p,[rule['area_name']],expected=True)[0]
            if not rects:C.fail('invalid_baseline_area','A numeric area does not intersect the selected projection.')
            if any(intersects(a,b) for a in rects for b in used):
                C.fail('invalid_arguments','Numeric rules must not overlap.')
            used.extend(rects);rules.append(rects)
        if len(rules)>1:
            for _,relative,cell,record in doc.items(p):
                C.check()
                if sum(_mask_contains(rects,relative,doc,p,cell,record) for rects in rules)>1:
                    C.fail('invalid_arguments','Multiple numeric rules address one merged value.')
        return p
    except C.Failure as exc:
        if exc.code in ('named_area_not_found','area_not_found'):
            C.fail('invalid_baseline_area',str(exc),**exc.details)
        raise


def _relative_items(doc,p):
    return {relative:(cell,value) for _,relative,cell,value in doc.items(p)}


def _mask_contains(masks,relative,doc,p,cell,value):
    span=value.get('span') if value else None
    if span:
        return any(intersects(piece,mask) for piece in p.relative_rect(span) for mask in masks)
    point=(*relative,*relative)
    return any(intersects(point,mask) for mask in masks)


def _cell_detail_items(doc,p,section):
    for cell,record in doc.cells.items():
        C.check()
        item=record.get('details',{}).get(section)
        if item is None:continue
        span=record.get('detail_span') or record['span']
        start=cell
        if span:
            first=next(p.pieces(span),None)
            if first is None:continue
            start=first[:2]
        relative=p.relative(start)
        if record.get('detail_span_unknown'):
            item=dict(item,available=False,reason='merge_geometry_unavailable')
        if relative is None:
            # A damaged span may extend into this projection even when its
            # declared cell is outside it. Report uncertainty at that cell.
            if record.get('detail_span_unknown'):yield None,cell,span,item
            continue
        yield (*relative,cell[0]-start[0],cell[1]-start[1]),cell,span,item


def _property_diff(section,left,right,exact,d,**location):
    if left is None or right is None:
        d.add(section,left,right,**location)
        return
    keys=left.keys()|right.keys() if exact else left.keys()
    if left.get('available') is False or right.get('available') is False:
        d.unavailable('saved_property_unavailable',section=section,**location)
        keys=left.keys()&right.keys()
    for key in sorted(keys-{'available','reason'}):
        C.check()
        a,b=left.get(key),right.get(key)
        eq=X.relation(a,b,exact) if key in left and key in right else False
        if eq is False:d.add(section,a,b,property=key,**location)
        elif eq is None:d.unavailable('saved_property_unavailable',section=section,property=key,**location)


def _compare_cell_details(a,b,ap,bp,args,d,section):
    if section not in a.loaded_sections or section not in b.loaded_sections:
        d.unavailable('document_section_unavailable',section=section)
        return
    masks=[rectangle(v) for v in args.get('ignore_cells') or ()]
    masks.extend(_area_masks(a,ap,args.get('ignore_areas'),expected=True)[0])
    try:extra,missing=_area_masks(b,bp,args.get('ignore_areas'),expected=False)
    except C.Failure as exc:d.unavailable(exc.code,section=section);return
    masks.extend(extra)

    def collect(doc,p):
        items={}
        ambiguous=False
        for key,cell,span,item in _cell_detail_items(doc,p,section):
            if key is None:
                ambiguous=True
                d.unavailable('merge_geometry_unavailable',section=section,address=address(cell))
                continue
            if not _mask_contains(masks,key[:2],doc,p,cell,dict(span=span)):
                items[key]=(cell,item)
        return items,ambiguous

    left,unknown_a=collect(a,ap)
    right,unknown_b=collect(b,bp)
    exact=args['comparison_mode']=='equals'
    for key in sorted(left.keys()|right.keys() if exact else left.keys()):
        C.check()
        ac,av=left.get(key,(None,None));bc,bv=right.get(key,(None,None))
        loc=dict(address=address(key[:2]),expected_address=address(ac) if ac else None,
                 actual_address=address(bc) if bc else None)
        if (av is None and unknown_a or bv is None and unknown_b or
            av is None and bv.get('available') is False or bv is None and av.get('available') is False):
            d.unavailable('saved_property_unavailable',section=section,**loc)
            continue
        _property_diff(section,av,bv,exact,d,**loc)
    d.compared[section]=len(left)
    if missing:d.compared['ignored_areas_missing']=missing


def compare_notes(a,b,ap,bp,args,d):
    _compare_cell_details(a,b,ap,bp,args,d,'notes')


def compare_drilldowns(a,b,ap,bp,args,d):
    _compare_cell_details(a,b,ap,bp,args,d,'drilldowns')


def compare_layout(a,b,ap,bp,args,d):
    left=a.layout if hasattr(a,'layout') else _layout_records(a.structure,a.detail)
    right=b.layout if hasattr(b,'layout') else _layout_records(b.structure,b.detail)
    exact=args['comparison_mode']=='equals'
    for key in sorted(left.keys()|right.keys() if exact else left.keys()):
        C.check()
        _property_diff('layout',left.get(key),right.get(key),exact,d,location=list(key))
    d.compared['layout']=len(left)


def _numeric_value(a,b,rule,mode):
    tolerance=rule['tolerance'];sep=rule.get('decimal_separator','auto')
    if mode=='presentation':
        aa=C.numeric_text(a,sep);bb=C.numeric_text(b,sep)
    elif a[0]==b[0]=='typed' and a[1]==b[1]=='N' and a[3:]==b[3:]:
        aa,bb=a[2],b[2]
    elif a[0]==b[0]=='typed' and a[1]==b[1]=='S' and a[3:]==b[3:]:
        aa=C.numeric_text(a[2][0],sep);bb=C.numeric_text(b[2][0],sep)
    elif a[0]==b[0]=='localized' and a[1]==b[1] and a[1] and a[3:]==b[3:] and a[3] is None:
        aa,bb=dict(a[2]),dict(b[2]);lang=a[1]
        av,bv=aa.pop(lang,None),bb.pop(lang,None)
        if aa!=bb:return False
        aa,bb=C.numeric_text(av,sep),C.numeric_text(bv,sep)
    else:return False
    return None if aa is None or bb is None else C.within(aa,bb,tolerance)


def compare_cells(a,b,ap,bp,args,d):
    aa,bb=_relative_items(a,ap),_relative_items(b,bp)
    masks=[rectangle(v) for v in args.get('ignore_cells') or ()]
    am,_=_area_masks(a,ap,args.get('ignore_areas'),expected=True)
    try:bm,missing=_area_masks(b,bp,args.get('ignore_areas'),expected=False)
    except C.Failure as exc:
        d.unavailable(exc.code);return
    masks.extend(am);masks.extend(bm)
    rules=[]
    for rule in args.get('numeric_rules') or ():
        if 'area' in rule:rects=[rectangle(rule['area'])]
        else:
            rects,_=_area_masks(a,ap,[rule['area_name']],expected=True)
            try:final,missing_numeric=_area_masks(b,bp,[rule['area_name']],expected=False)
            except C.Failure as exc:
                d.unavailable(exc.code);return
            if missing_numeric or rects!=final:
                d.unavailable('numeric_area_changed',area_name=rule['area_name']);return
        if any(intersects(x,y) for x in rects for old,_ in rules for y in old):
            C.fail('invalid_arguments','Numeric rules must not overlap.')
        rules.append((rects,rule))
    mode=args['cell_mode'];equal=args['comparison_mode']=='equals'
    keys=aa.keys()|bb.keys() if equal else aa.keys()
    if 'cells' in a.issues or 'cells' in b.issues:d.unavailable('cell_coverage_unavailable')
    count=0
    for relative in sorted(keys):
        C.check();ac,av=aa.get(relative,(ap.absolute(relative),None));bc,bv=bb.get(relative,(bp.absolute(relative),None))
        if (_mask_contains(masks,relative,a,ap,ac,av) or _mask_contains(masks,relative,b,bp,bc,bv)):continue
        if av is None and ac is not None and 'cells' in a.issues or bv is None and bc is not None and 'cells' in b.issues:
            d.unavailable('cell_coverage_unavailable',address=address(relative));continue
        if mode=='stored':
            left=av['stored'] if av else ('empty',);right=bv['stored'] if bv else ('empty',)
        else:left=av['text'] if av else '';right=bv['text'] if bv else ''
        if left is None or right is None:
            d.unavailable('cell_value_unavailable',address=address(relative));continue
        count+=1
        matched=left==right
        applicable=[rule for rects,rule in rules if _mask_contains(rects,relative,a,ap,ac,av) or _mask_contains(rects,relative,b,bp,bc,bv)]
        if len(applicable)>1:C.fail('invalid_arguments','Multiple numeric rules address one merged value.')
        if applicable and not matched:
            matched=_numeric_value(left,right,applicable[0],mode)
        if matched is None:d.unavailable('numeric_value_unavailable',address=address(relative))
        elif not matched or ac is None or bc is None:
            d.add('cell',left,right,address=address(relative),expected_address=address(ac) if ac else None,
                  actual_address=address(bc) if bc else None)
    d.compared['cells']=count
    if missing:d.compared['ignored_areas_missing']=missing


def _relative_span(p,span):
    first=next(p.pieces(span),None)
    if first is None:return ()
    return (tuple(p.relative_rect(span)),(span[0]-first[0],span[1]-first[1]),
            (span[2]-span[0]+1,span[3]-span[1]+1))


def _merge_records(doc,p):
    return {_relative_span(p,tuple(x+1 for x in r)) for r in doc.structure.ordinary if next(p.pieces(tuple(x+1 for x in r)),None) is not None}


def _breaks(doc,p):
    nr={1,p.rows+1};nc={1,p.width+1}
    def add(rect):
        for t,l,b,r in p.relative_rect(rect):nr.update((t,b+1));nc.update((l,r+1))
    for s in p.segments:
        nr.update((s.relative_top,s.relative_top+s.bottom-s.top+1));nc.add(s.width+1)
    x=doc.structure
    for rect in [*x.ordinary,*x.exceptions[1],*x.exceptions[2]]:add(tuple(v+1 for v in rect))
    for t,b in x.vertical:add((t+1,1,b+1,x.width))
    # Grid assignments are themselves break points, even where two grids
    # share a width but have different whole-column merges.
    for row in x.mapping:
        add((row+1,1,row+1,x.width))
    for ranges in x.horizontal.values():
        for l,r in ranges:add((1,l+1,x.height,r+1))
    return nr,nc


def _effective(doc,p,relative):
    actual=p.absolute(relative)
    if actual is None:return None
    span=doc.span(actual)
    if span is None:return ()
    return _relative_span(p,span)


def compare_merges(a,b,ap,bp,args,d):
    equal=args['comparison_mode']=='equals'
    if 'merges' in a.issues or 'merges' in b.issues:d.unavailable('merge_geometry_unavailable');return
    if not (a.structure.vertical or b.structure.vertical or a.structure.horizontal or b.structure.horizontal):
        aa,bb=_merge_records(a,ap),_merge_records(b,bp)
        for value in sorted(aa-bb):d.add('merge',value,None)
        if equal:
            for value in sorted(bb-aa):d.add('merge',None,value)
        d.compared['merges']=len(aa);return
    # Overlay sparse boundaries rather than walking the dense physical grid.
    ar,ac=_breaks(a,ap);br,bc=_breaks(b,bp);rows=sorted(ar|br);cols=sorted(ac|bc)
    budget=matching.Budget();count=0
    try:
        for t,z in zip(rows,rows[1:]):
            for l,w in zip(cols,cols[1:]):
                for cell in {(t,l),(t,w-1),(z-1,l),(z-1,w-1)}:
                    C.check();budget.use(pair=True)
                    x,y=_effective(a,ap,cell),_effective(b,bp,cell)
                    if x in (None,()) and y in (None,()):continue
                    if x in (None,()) and not equal:continue
                    count+=1
                    if x!=y:d.add('merge',x,y,address=address(cell))
    except (M.Unsupported,matching.Limit) as exc:
        d.unavailable('merge_geometry_unavailable',error=str(exc))
    d.compared['merges']=count


def _format_records(doc,p):
    records={('defaults',):doc.detail['canonical_defaults']}
    for row,idx in doc.row_styles.items():
        pieces=p.relative_rect((row,1,row,doc.structure.width))
        if pieces:records[('row',pieces[0][0])]=doc.styles[idx]
    for cell,record in doc.cells.items():
        relative=p.relative(cell)
        if relative is not None:
            declarations=dict(doc.styles[record['style']])
            if record.get('formatted') is not None:declarations['inline_text']=record['formatted']
            if 'picture_parameter' in record:declarations['picture_parameter']=record['picture_parameter']
            if record.get('formatting_unknown'):declarations['cell_record']=None
            if declarations:records[('cell',*relative)]=declarations
    # Canonical column declarations per row segment, independent of grid GUIDs.
    bands=defaultdict(list);mapping=doc.structure.mapping;base=doc.structure.base
    assignments=sorted(mapping.items())
    budget=matching.Budget(C.check)
    for s in p.segments:
        cursor=s.top
        def emit(a,b,g):
            if a>b:return
            start=s.relative_top+a-s.top;end=s.relative_top+b-s.top
            def emit_style(entries,style):
                if entries and entries[-1][1]+1==start and entries[-1][2]==style:
                    entries[-1]=(entries[-1][0],end,style)
                else:
                    entries.append((start,end,style))
            if g.format_index and doc.styles[g.format_index]:
                emit_style(bands['grid',0],doc.styles[g.format_index])
            for col,idx in g.columns:
                budget.use(pair=True)
                if s.left<=col+1<=s.right and doc.styles[idx]:
                    emit_style(bands['column',col+2-s.left],doc.styles[idx])
            if p.whole:
                for col,idx in g.outside:
                    budget.use(pair=True)
                    if doc.styles[idx]:
                        emit_style(bands['outside',col+1],doc.styles[idx])
        for row,g in assignments:
            C.check()
            budget.use(pair=True)
            if row+1<s.top:continue
            if row+1>s.bottom:break
            emit(cursor,row,base);emit(row+1,row+1,g);cursor=row+2
        emit(cursor,s.bottom,base)
    if p.whole:
        for row,idx in doc.detail['outside_rows'].items():
            if doc.styles[idx]:records[('outside_row',row)]=doc.styles[idx]
        for cell,idx in doc.detail['outside_cells'].items():
            if doc.styles[idx]:records[('outside_cell',*cell)]=doc.styles[idx]
    return records,bands


def _properties_differ(expected, actual, exact, d):
    keys = expected.keys()|actual.keys() if exact else expected.keys()
    differs = False
    for key in keys:
        if key in expected and expected[key] is None or key in actual and actual[key] is None:
            d.unavailable('formatting_property_unavailable',property=key)
            continue
        if key not in actual or key not in expected or expected[key]!=actual[key]:
            differs = True
    return differs


def _compare_format_bands(left,right,equal,d):
    work=matching.Budget(C.check)
    for role,column in sorted(left.keys()|right.keys() if equal else left.keys()):
        a,b=left.get((role,column),()),right.get((role,column),())
        edges=sorted({edge for bands in (a,b) for top,bottom,_ in bands for edge in (top,bottom+1)})
        ia=ib=0
        for top,end in pairwise(edges):
            work.use(pair=True)
            while ia<len(a) and a[ia][1]<top:ia+=1
            while ib<len(b) and b[ib][1]<top:ib+=1
            x=a[ia][2] if ia<len(a) and a[ia][0]<=top else {}
            y=b[ib][2] if ib<len(b) and b[ib][0]<=top else {}
            if _properties_differ(x,y,equal,d):
                d.add('formatting',x,y,location=[role,top,end-1,column])


def _drawing_formats(doc,p):
    groups=defaultdict(list);named=[];ambiguous=set()
    for record,names,(kind,placement) in _drawing_locations(doc,p):
        if record[10] in doc.ambiguous_drawings or record[10] in doc.ambiguous_alias_drawings and not names:
            ambiguous.add((kind,names or placement))
            continue
        style=_drawing_style(doc,record)
        if names:
            named.append((kind,names,style))
        else:
            groups[(kind,placement)].append(style)
    return groups,named,ambiguous


def _drawing_style(doc,record):
    style=dict(doc.detail['drawing_formats'][record[0][1]])
    if record[1]==5:
        style['size_mode']=record[12] if record[12] in (0,1,2,3,4,7) else None
    if record[1]!=10:
        style['auto_size']=record[-1] if record[-1] in (0,1) else None
    head=M._cell(record[0],doc.detail['version'])
    if head.formatted is not None:style['inline_text']=canonical(head.formatted)
    if not head.known or head.control or head.note:style['drawing_record']=None
    return style


_DRAWING_KINDS={1:'line',2:'rectangle',3:'text',5:'picture',7:'ellipse',10:'chart'}
_GANTT='e5fdc112-5c84-4a16-9728-72b85692b6e2'


def _drawing_locations(doc,p):
    for record in doc.detail['drawings']:
        C.check()
        _,kind,c1,r1,x1,y1,c2,r2,x2,y2,ident=record[:11]
        bounds=(min(r1,r2)+1,min(c1,c2)+1,max(r1,r2)+1,max(c1,c2)+1)
        if not p.whole and next(p.pieces(bounds),None) is None:continue
        placement=(r1+1-p.bounds[0],c1+1-p.bounds[1],r2+1-p.bounds[0],c2+1-p.bounds[1],x1,y1,x2,y2)
        yield record,tuple(sorted(doc.aliases.get(ident,()))),(kind,placement)


def _drawing_content(doc,record):
    head=M._cell(record[0],doc.detail['version'])
    result=X.content(head)
    # Inline markup belongs to formatting. Text is still independently known.
    result.pop('markup',None);result.pop('markup_kind',None)
    if head.drilldown is not None:result['drilldown']=X.value(head.drilldown)
    if head.picture_parameter is not None:result['picture_parameter']=head.picture_parameter
    if not head.known or head.control or head.note:
        result.update(available=False,reason='drawing_record_unavailable')
    return result


def _drawing_entries(doc,p,args):
    sections=args['compare']
    joint_images='images' in sections and args.get('image_positions',True)
    grouped=defaultdict(list);named=[];ambiguous=set()
    for record,names,location in _drawing_locations(doc,p):
        kind,placement=location
        if record[10] in doc.ambiguous_drawings or record[10] in doc.ambiguous_alias_drawings and not names:
            if not names:ambiguous.add(location)
            continue
        values={}
        if 'drawings' in sections:
            part=dict(kind=_DRAWING_KINDS[kind],position=placement,**_drawing_content(doc,record))
            if kind==10:
                part.update(chart_type=str(record[11]).lower(),payload=dict(available=False))
            values['drawings']=part
        if 'formatting' in sections:
            values['formatting']={X.style_property(bit,True):v if v is not None else dict(available=False)
                                  for bit,v in _drawing_style(doc,record).items()}
        if joint_images and kind==5 and not any(i.get('name') in names for i in args.get('ignore_images') or ()):
            picture=doc.picture(record[11])
            if picture is not None:
                resource=_image_digest(picture,args['image_mode'])
                values['images']=dict(position=placement,resource=resource if resource is not None else dict(available=False))
        if names:named.append((names,kind,values,_position(record)))
        else:grouped[location].append(values)
    return named,grouped,ambiguous


def _compare_joint_drawings(a,b,ap,bp,args,d):
    ln,lg,lu=_drawing_entries(a,ap,args)
    rn,rg,ru=_drawing_entries(b,bp,args)
    exact=args['comparison_mode']=='equals'
    unavailable='drawing_properties_unavailable'
    names_unknown=a.unknown_areas|b.unknown_areas|a.ambiguous_drawing_names|b.ambiguous_drawing_names
    used=set()
    indices={name:i for i,(names,*_) in enumerate(rn) for name in names}

    def paired(left,right,**location):
        for section in left.keys()|right.keys() if exact else left.keys():
            kind={'drawings':'drawing','formatting':'drawing_formatting','images':'image'}[section]
            _property_diff(kind,left.get(section),right.get(section),exact,d,**location)

    for names,kind,left,position in ln:
        C.check()
        if names_unknown.intersection(names):
            d.unavailable(unavailable,names=names)
            continue
        ids={indices.get(name) for name in names}
        if len(ids)!=1 or None in ids or next(iter(ids)) in used:
            d.add('drawing',left,None,names=names,expected_position=position)
            continue
        i=next(iter(ids));used.add(i)
        other_names,other_kind,right,other_position=rn[i]
        loc=dict(names=names,expected_position=position,actual_position=other_position)
        if kind!=other_kind or exact and names!=other_names:
            d.add('drawing',dict(kind=kind,names=names),dict(kind=other_kind,names=other_names),**loc)
        paired(left,right,**loc)
    for names in names_unknown:
        # An aliased drawing with an ambiguous internal id may never reach ln/rn.
        if names in a.ambiguous_drawing_names or exact and names in b.ambiguous_drawing_names:
            d.unavailable(unavailable,names=[names])
    if exact:
        for i,(names,_,right,position) in enumerate(rn):
            if i not in used:
                if names_unknown.intersection(names):d.unavailable(unavailable,names=names)
                else:d.add('drawing',None,right,names=names,actual_position=position)

    work=matching.Budget(C.check)
    for location in sorted(set(lg)|set(rg)|lu|ru if exact else set(lg)|lu):
        C.check()
        if location in lu or location in ru:
            d.unavailable(unavailable,location=location)
            continue
        left,right=lg.get(location,()),rg.get(location,())
        if len(left)>len(right) or exact and len(left)!=len(right):
            d.add('drawing',left,right,location=location)
            continue
        if len(left)==len(right)==1:
            paired(left[0],right[0],location=location)
            continue
        proved=[];possible=[]
        for item in left:
            yes=[];maybe=[]
            for i,other in enumerate(right):
                work.use(pair=True)
                relation=X.relation(item,other,exact)
                if relation is not False:maybe.append(i)
                if relation is True:yes.append(i)
            proved.append(yes);possible.append(maybe)
        if -1 not in matching._matching(proved,len(right),work):continue
        if -1 in matching._matching(possible,len(right),work):
            d.add('drawing',left,right,location=location)
        else:d.unavailable(unavailable,location=location)
    if 'drawings' in args['compare']:
        d.compared['drawings']=len(ln)+sum(map(len,lg.values()))
    if 'images' in args['compare'] and args.get('image_positions',True):
        image_count=sum('images' in entry[2] for entry in ln)
        image_count+=sum('images' in item for group in lg.values() for item in group)
        d.compared['images']=d.compared.get('images',0)+image_count


def _named_drawing_formats(a,b,left,right,equal,d):
    indices={name:i for i,(_,names,_) in enumerate(right) for name in names}
    uncertain=a.unknown_areas|b.unknown_areas|a.ambiguous_drawing_names|b.ambiguous_drawing_names
    used=set()
    for kind,names,style in left:
        C.check()
        if uncertain.intersection(names):
            d.unavailable('drawing_formatting_unavailable',names=names)
            continue
        ids={indices.get(name) for name in names}
        if len(ids)!=1 or None in ids:
            d.add('drawing_formatting',style,None,names=names)
            continue
        index=next(iter(ids))
        other_kind,other_names,other_style=right[index]
        if index in used or kind!=other_kind or equal and names!=other_names or _properties_differ(style,other_style,equal,d):
            d.add('drawing_formatting',style,other_style,names=names)
        used.add(index)
    if equal:
        for i,(_,names,style) in enumerate(right):
            C.check()
            if i not in used:
                if uncertain.intersection(names):
                    d.unavailable('drawing_formatting_unavailable',names=names)
                else:
                    d.add('drawing_formatting',None,style,names=names)


def _style_match(a,b,equal):
    unknown=False
    keys=a.keys()|b.keys() if equal else a.keys()
    for key in keys:
        if key in a and a[key] is None or key in b and b[key] is None:
            unknown=True
        elif a.get(key)!=b.get(key):
            return False
    return None if unknown else True


def _compare_drawing_formats(a,b,ap,bp,equal,d):
    aa,an,ax=_drawing_formats(a,ap)
    bb,bn,bx=_drawing_formats(b,bp)
    _named_drawing_formats(a,b,an,bn,equal,d)
    ambiguous=ax|bx
    for location in ambiguous:
        d.unavailable('drawing_formatting_unavailable',location=location)
    work=matching.Budget(C.check)
    for key in aa.keys()|bb.keys() if equal else aa.keys():
        if key in ambiguous:continue
        x,y=aa.get(key,()),bb.get(key,())
        if len(x)>len(y) or equal and len(x)!=len(y):
            d.add('drawing_formatting',x,y,location=key)
            continue
        if len(x)==len(y)==1:
            if _properties_differ(x[0],y[0],equal,d):
                d.add('drawing_formatting',x,y,location=key)
            continue
        # A local drawing id cannot disambiguate same-location copies.
        left=Counter(frozenset(style.items()) for style in x)
        right=Counter(frozenset(style.items()) for style in y)
        if equal and all(None not in style.values() for style in (*x,*y)):
            if left!=right:
                d.add('drawing_formatting',x,y,location=key)
            continue
        if not equal and left<=right and all(None not in style.values() for style in x):
            continue
        proved=[];possible=[]
        for style in x:
            a_edges=[];b_edges=[]
            for i,other in enumerate(y):
                work.use(pair=True)
                relation=_style_match(style,other,equal)
                if relation is not False:b_edges.append(i)
                if relation is True:a_edges.append(i)
            proved.append(a_edges);possible.append(b_edges)
        if -1 not in matching._matching(proved,len(y),work):
            continue
        if -1 in matching._matching(possible,len(y),work):
            d.add('drawing_formatting',x,y,location=key)
        else:
            d.unavailable('drawing_formatting_unavailable',location=key)


def compare_formatting(a,b,ap,bp,args,d,*,include_drawings=True):
    if 'formatting' in a.issues or 'formatting' in b.issues:d.unavailable('formatting_unavailable')
    try:
        aa,ab=_format_records(a,ap)
        bb,bbands=_format_records(b,bp)
    except matching.Limit:
        d.unavailable('formatting_work_limit');return
    equal=args['comparison_mode']=='equals'
    for key in sorted(aa.keys()|bb.keys() if equal else aa.keys()):
        C.check();x,y=aa.get(key,{}),bb.get(key,{})
        if _properties_differ(x,y,equal,d):
            d.add('formatting',x,y,location=list(key))
    if equal and ap.shape()!=bp.shape():d.add('formatting_grid',ap.shape(),bp.shape())
    d.compared['formatting']=len(aa)+sum(map(len,ab.values()))
    try:
        _compare_format_bands(ab,bbands,equal,d)
        if include_drawings:_compare_drawing_formats(a,b,ap,bp,equal,d)
    except matching.Limit:d.unavailable('formatting_work_limit')


def _area_records(doc,p):
    result={name:None for name in doc.unknown_areas}
    for a in doc.areas:
        name=a['name']
        if name in doc.unknown_areas:continue
        projection=doc.projection(area_name=name)
        relative=tuple(piece for s in projection.segments for piece in p.relative_rect((s.top,s.left,s.bottom,s.right)))
        if relative or p.whole:
            edges=(None if a['row_start'] is None else a['row_start']-p.bounds[0],
                   None if a['column_start'] is None else a['column_start']-p.bounds[1],
                   None if a['row_end'] is None else a['row_end']-p.bounds[0],
                   None if a['column_end'] is None else a['column_end']-p.bounds[1])
            result[name]=(a['kind'],relative,edges)
    return result


def compare_areas(a,b,ap,bp,args,d):
    try:aa,bb=_area_records(a,ap),_area_records(b,bp)
    except C.Failure as exc:d.unavailable(exc.code);return
    for key in sorted(aa.keys()|bb.keys() if args['comparison_mode']=='equals' else aa.keys()):
        if key in a.unknown_areas or key in b.unknown_areas:
            d.unavailable('named_area_coverage_unavailable',name=key)
            continue
        if aa.get(key)!=bb.get(key):d.add('named_area',aa.get(key),bb.get(key),name=key)
    d.compared['areas']=len(aa)


def _image_digest(picture,mode):
    if mode=='stored':return saved_picture(picture)
    if mode=='pixels':
        digest=picture.get('pixels_sha256')
        return (picture['width'],picture['height'],digest) if digest is not None else None
    return picture.get('sha256')


def _images(doc,p,args,*,include_drawings=True):
    ignore=args.get('ignore_images') or ();out=[]
    for r in doc.placements:
        C.check()
        kind=r['kind'];name_set=tuple(r['names']);position=None
        if kind in ('cell','note'):
            relative=p.relative(M.coordinates(r['address']))
            if relative is None:continue
            position=relative
        elif kind=='drawing':
            if not include_drawings:continue
            a,b=M.coordinates(r['start']),M.coordinates(r['end'])
            # Keep absolute anchor offsets even if an object crosses the area.
            pieces=p.relative_rect((*a,*b))
            if not pieces and not p.whole:continue
            position=(pieces,tuple(r['offsets']),a[0]-p.bounds[0],a[1]-p.bounds[1],b[0]-p.bounds[0],b[1]-p.bounds[1])
        if any(('name' in i and i['name'] in name_set or 'cell' in i and kind in ('cell','note') and i['cell']==address(position)
                or 'kind' in i and i['kind']==kind) for i in ignore):continue
        digest=_image_digest(r,args['image_mode'])
        if kind=='drawing' and not args['image_positions']:position=None
        out.append((kind,name_set,position,digest))
    return out


def compare_images(a,b,ap,bp,args,d,*,include_drawings=True):
    left_complete='images' not in a.issues;right_complete='images' not in b.issues
    if not left_complete or not right_complete:d.unavailable('image_coverage_unavailable')
    aa,bb=(_images(doc,p,args,include_drawings=include_drawings) for doc,p in ((a,ap),(b,bp)))
    equal=args['comparison_mode']=='equals'
    unavailable={'bytes':'image_bytes_unavailable','pixels':'image_pixels_unavailable',
                 'stored':'image_resource_unavailable'}[args['image_mode']]
    if equal and any(x[-1] is None for x in aa+bb):d.unavailable(unavailable)
    # Named aliases are unique per placement. Unnamed placements are
    # compared as multisets; no digest/index is a cross-file object ID.
    used=set();actual_names={name:i for i,x in enumerate(bb) for name in x[1]}
    for item in aa:
        if not item[1]:continue
        ids={actual_names.get(n) for n in item[1]}
        if len(ids)!=1 or None in ids:
            if right_complete:d.add('image',item,None)
            continue
        idx=next(iter(ids));actual=bb[idx]
        if idx in used:
            if right_complete:d.add('image_missing',item,None)
            continue
        used.add(idx)
        if not equal and (item[-1] is None or actual[-1] is None):
            d.unavailable(unavailable)
        if (item[0]!=actual[0] or equal and item[1]!=actual[1] or item[2]!=actual[2]
                or item[-1] is not None and actual[-1] is not None and item[-1]!=actual[-1]):d.add('image',item,actual)
    # Presence, role and location are known even when one resource cannot
    # be decoded. Unknown pixels can satisfy at most one member of their
    # own placement group, not conceal a missing unrelated placement.
    left,right=defaultdict(list),defaultdict(list)
    for item in aa:
        if not item[1]:left[item[:-1]].append(item[-1])
    for item in bb:
        if not item[1]:right[item[:-1]].append(item[-1])
    for key in left.keys()|right.keys():
        C.check();x,y=left[key],right[key]
        if right_complete and len(x)>len(y):
            d.add('image_missing',dict(placement=key,count=len(x)-len(y)),None)
        if equal and left_complete and len(y)>len(x):
            d.add('image_added',None,dict(placement=key,count=len(y)-len(x)))
        if len(y)>=len(x):
            deficit=Counter(v for v in x if v is not None)-Counter(v for v in y if v is not None)
            if right_complete and sum(deficit.values())>y.count(None):
                d.add('image_content',dict(placement=key,hashes=list(deficit.items())),None)
            elif not equal and (deficit or None in x):
                d.unavailable(unavailable)
        if equal and len(x)>=len(y):
            deficit=Counter(v for v in y if v is not None)-Counter(v for v in x if v is not None)
            if left_complete and sum(deficit.values())>x.count(None):
                d.add('image_content',None,dict(placement=key,hashes=list(deficit.items())))
    if equal and left_complete:
        for i,item in enumerate(bb):
            if item[1] and i not in used:d.add('image_added',None,item)
    d.compared['images']=len(aa)


_PAGE_SETTINGS={0:'paper',1:'orientation',2:'scale',3:'collate',4:'copies',5:'pages_per_sheet',
                6:'top_margin',7:'left_margin',8:'bottom_margin',9:'right_margin',10:'header_size',
                11:'footer_size',12:'fit_to_page',13:'black_and_white',14:'printer_name',15:'paper_source',
                16:'paper_width',17:'paper_height',19:'duplex',20:'page_placement_alternation',21:'first_page_number'}
_PAGE_DEFAULTS={'settings.page_placement_alternation':0}
_HEADERS=('left_header','left_footer','center_header','center_footer','right_header','right_footer')


def _print_area(structure,area):
    kind,c1,r1,c2,r2,grid = area
    if not M._guid(grid) or any(type(v) is not int for v in area[:5]):
        return None
    grid=str(grid).lower()
    if kind==0:
        return () if (c1,r1,c2,r2,grid)==(-1,-1,-1,-1,M._ZERO_GUID) else None
    if (kind not in (1,2,3) or (not 0<=c1<=c2 if kind in (2,3) else (c1,c2)!=(-1,-1))
            or (not 0<=r1<=r2 if kind in (1,3) else (r1,r2)!=(-1,-1))):
        return None
    members=()
    if grid!=M._ZERO_GUID:
        if all(g.guid!=grid for g in structure.variants):
            return None
        members=[]
        for row,g in sorted(structure.mapping.items()):
            C.check()
            if g.guid==grid and (kind==2 or r1<=row<=r2):
                if members and members[-1][1]==row:
                    members[-1]=(members[-1][0],row+1)
                else:
                    members.append((row+1,row+1))
        if not members:
            return None
        members=tuple(members)
    return (kind,c1,r1,c2,r2,members)


def printing_records(structure,detail,styles=None,reader=None):
    settings, area, repeats, repeat_grid = detail['print_settings']
    values, unknown = {}, set()
    if (len(settings)==1 and isinstance(items:=settings[0],list) and len(items)>=2 and items[0]==0
            and M._natural(items[1]) and len(items)==2+items[1]*2):
        seen=set()
        for key, entry in zip(items[2::2],items[3::2]):
            C.check()
            if not M._natural(key):
                unknown.add('settings')
                continue
            name='settings.'+_PAGE_SETTINGS.get(key,str(key))
            if (key in seen or key not in _PAGE_SETTINGS or not isinstance(entry,list) or len(entry)!=2
                    or not M._text(entry[0])):
                unknown.add(name)
                values.pop(name,None)
            elif entry[0]=='S' and key in (0,14) and M._text(entry[1]):
                values[name]=entry[1]
            elif entry[0]=='N' and key!=14 and (type(entry[1]) is int or
                    isinstance(entry[1],M.Atom) and M._DECIMAL.fullmatch(entry[1])):
                try:
                    number=C.decimal(entry[1])
                    if key in (3,12,13) and number not in (0,1) or key==1 and number not in (1,2):
                        unknown.add(name)
                    else:
                        values[name]=number
                except C.Failure:
                    unknown.add(name)
            else:
                unknown.add(name)
            seen.add(key)
    else:
        unknown.add('settings')
    area=_print_area(structure,area)
    if area is None:unknown.add('print_area')
    elif area:values['print_area']=area
    for kind,(first,last) in zip(('repeat_rows','repeat_columns'),(repeats[:2],repeats[2:])):
        if (first,last)==(0,0):continue
        if not 0<=first<last:
            unknown.add(kind)
        elif kind=='repeat_columns' and repeat_grid is None:
            unknown.add(kind)
        elif kind=='repeat_columns' and repeat_grid!=M._ZERO_GUID:
            grid_area=_print_area(structure,(2,first,-1,last-1,-1,repeat_grid))
            if grid_area is None:unknown.add(kind)
            else:values[kind]=(first+1,last,grid_area[-1])
        else:
            values[kind]=(first+1,last)
    if detail['vertical_breaks']:
        values['vertical_breaks']=tuple(detail['vertical_breaks'])
    cache={}
    for side,cell in zip(_HEADERS,detail['headers']):
        if not cell.known:
            unknown.add(side)
            continue
        if cell.control:
            unknown.add(side+'.content')
        if cell.localized is not None:
            values[side+'.text']=(structure.language,tuple(sorted({tuple(pair) for pair in cell.localized})))
        if cell.formatted is not None:
            values[side+'.formatted']=canonical(cell.formatted)
        if cell.value is not None:
            try:
                typed=X.value(cell.value)
                if X.unknown(typed):unknown.add(side+'.value')
                else:values[side+'.value']=typed
            except C.Failure:
                unknown.add(side+'.value')
        if cell.picture_parameter is not None:
            values[side+'.picture_parameter']=cell.picture_parameter
        if cell.drilldown is not None:
            values[side+'.drilldown']=X.value(cell.drilldown)
        if cell.drilldown_parameter is not None:
            values[side+'.drilldown_parameter']=cell.drilldown_parameter
        if cell.note:values[side+'.note']=_note(cell,detail)
        style=styles[cell.style] if styles is not None else canonical_style(detail,detail['style_records'][cell.style],cache=cache,reader=reader)
        for bit,value in style.items():
            key=f'{side}.format.{bit}'
            if value is None:unknown.add(key)
            else:values[key]=value
    return values,unknown


def compare_printing(a,b,ap,bp,args,d):
    aa,unknown_a=a.printing if hasattr(a,'printing') else printing_records(a.structure,a.detail,a.styles or None)
    bb,unknown_b=b.printing if hasattr(b,'printing') else printing_records(b.structure,b.detail,b.styles or None)
    equal=args['comparison_mode']=='equals'
    required=aa.keys()|bb.keys() if equal else aa.keys()
    unknown=set(unknown_a)
    relevant=required|{field.split('.',1)[0] for field in required}
    unknown.update(k for k in unknown_b if equal or k in relevant)
    for key in sorted(unknown):
        d.unavailable('printing_property_unavailable',property=key)
    for key in sorted(required):
        C.check()
        if key in unknown or key.split('.',1)[0] in unknown:
            # A malformed aggregate can hide an undeclared property but
            # independently observed values still prove a difference.
            if key in unknown or key not in aa or key not in bb:continue
        default=_PAGE_DEFAULTS.get(key)
        x,y=aa.get(key,default),bb.get(key,default)
        relation=X.relation(x,y,equal)
        if relation is False:
            d.add('printing',x,y,property=key)
        elif relation is None:d.unavailable('printing_property_unavailable',property=key)
    d.compared['printing']=len(aa)


def _compare_dimensions(a,b,ap,bp,args,d):
    if args.get('area') or args.get('area_name'):
        if ap.shape()!=bp.shape():d.add('dimensions',ap.shape(),bp.shape())
    else:
        x,y=(a.height,a.width),(b.height,b.width)
        if None in (*x,*y):
            d.unavailable('document_dimensions_unavailable')
        if any(lo>hi for lo,hi in zip(a.data_min,b.data_max)) or any(lo>hi for lo,hi in zip(b.data_min,a.data_max)):
            d.add('dimensions',x,y)
    d.compared['dimensions']=1


def compare(a,b,args):
    d=C.Differences(args['max_differences'],args['max_value_chars'])
    ap=bp=None
    geometry_error=getattr(a,'geometry_error',None) or getattr(b,'geometry_error',None)
    requested=set(args['compare'])
    if requested-X.GLOBAL_SECTIONS and hasattr(a,'projection'):
        try:ap=a.projection(args.get('area'),args.get('area_name'))
        except C.Failure as exc:
            if exc.code in ('named_area_not_found','area_not_found'):C.fail('invalid_baseline_area',str(exc))
            raise
        if hasattr(b,'projection'):
            try:bp=b.projection(args.get('area'),args.get('area_name'))
            except C.Failure as exc:
                if exc.code in ('named_area_not_found','area_not_found'):d.add('area',ap.metadata(),None)
                else:d.unavailable(exc.code)
                if not requested & X.GLOBAL_SECTIONS:return d.result()
    joint_drawings=('drawings' in requested or {'formatting','images'}<=requested and args.get('image_positions',True))
    for section in args['compare']:
        C.check()
        if geometry_error and section not in X.GLOBAL_SECTIONS and section!='areas':
            d.unavailable('merge_geometry_unavailable',section=section,error=geometry_error)
            continue
        if section in X.GLOBAL_SECTIONS or ap is not None and bp is not None:
            if section=='drawings':continue
            callback=_compare_dimensions if section=='dimensions' else globals()['compare_'+section]
            if section=='formatting':callback(a,b,ap,bp,args,d,include_drawings=not joint_drawings)
            elif section=='images':callback(a,b,ap,bp,args,d,include_drawings=not joint_drawings or not args.get('image_positions',True))
            else:callback(a,b,ap,bp,args,d)
        elif not geometry_error and not d.count and not d.unknown:
            d.unavailable('document_section_unavailable',section=section)
    if joint_drawings and not geometry_error and ap is not None and bp is not None:
        try:_compare_joint_drawings(a,b,ap,bp,args,d)
        except matching.Limit:d.unavailable('drawing_matching_work_limit')
    return d.result(expected_dimensions=dict(rows=a.height,columns=a.width,grid_rows=a.structure.height,grid_columns=a.structure.width),
                    actual_dimensions=dict(rows=b.height,columns=b.width,grid_rows=b.structure.height,grid_columns=b.structure.width))
