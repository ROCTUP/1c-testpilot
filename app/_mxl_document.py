"""Semantic MXL projections built by the existing bounded structural reader.

There is no alternate MXL grammar here. Keep saved declarations, values and
resources distinct from a platform-resolved display representation.
"""
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from types import SimpleNamespace
import hashlib
import sys
import time

import _mxl_reader as M
import _reference_common as C
import _check_matching as matching


SECTIONS=('cells','dimensions','merges','formatting','areas','images')
PALETTES={0:'fonts',1:'lines',2:'lines',3:'lines',4:'lines',5:'colors',10:'colors',11:'colors',13:'colors',
          23:'types',24:'formats',25:'controls',35:'pictures'}
KNOWN_STYLE_BITS=frozenset((0,1,2,3,4,5,6,7,8,9,10,11,13,14,15,16,22,23,24,25,26,30,31,32,33,35,36,37,38))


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
            # Native extraction of marked mixed-grid documents shows that
            # rectangular and column names select only the recorded grid.
            # The native output may pad excluded rows with blanks; those are
            # not observations of physical cells in the source document.
            if record['kind']!='rows':grid_filter=grid
            elif grid!=M._ZERO_GUID:
                C.fail('named_area_coverage_unavailable','The named row grid membership is not established.',area_name=name)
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
        self.issues=issues
        self.size_bytes=size
        self.areas=[];self.placements=[];self.aliases=defaultdict(list)
        self._catalog()

    def _catalog(self):
        grids={g.guid:g for g in [self.structure.base,*self.structure.variants]}
        names=self.detail['names'];seen={}
        for name,record in zip(names[1::2],names[2::2]):
            C.check()
            if name in seen:
                if seen[name]!=record:self.issues.add('areas');self.issues.add('images')
                continue
            seen[name]=record
            if isinstance(record,list) and len(record)==3 and record[2]==0 and record[0]==2 and M._natural(record[1]):
                self.aliases[record[1]].append(name);continue
            if (not isinstance(record,list) or len(record)!=3 or record[0]!=1 or record[2]!=0
                    or not isinstance(record[1],list) or len(record[1])!=6):
                self.issues.add('areas');self.issues.add('images');continue
            kind,c1,r1,c2,r2,grid=record[1]
            if type(kind) is not int or kind not in (1,2,3) or not M._guid(grid):self.issues.add('areas');continue
            grid=str(grid).lower();g=grids.get(grid)
            if (g is None or any(type(n) is not int for n in (c1,r1,c2,r2)) or
                (kind in (1,3) and not 0<=r1<=r2<self.structure.height) or
                (kind in (2,3) and not 0<=c1<=c2<g.width) or
                (kind==1 and (c1,c2)!=(-1,-1)) or (kind==2 and (r1,r2)!=(-1,-1))):
                self.issues.add('areas');continue
            self.areas.append(dict(name=name,kind={1:'rows',2:'columns',3:'rectangle'}[kind],grid=grid,
                 row_start=None if kind==2 else r1+1,row_end=None if kind==2 else r2+1,
                 column_start=None if kind==1 else c1+1,column_end=None if kind==1 else c2+1))
        self.areas.sort(key=lambda x:x['name'])
        ids=set()
        for d in self.detail.get('drawings',[]):
            C.check();kind=d[1];drawing_id=d[10]
            if drawing_id in ids:self.issues.add('images');continue
            ids.add(drawing_id)
            if kind!=5:
                if kind==10:self.issues.add('images')
                continue
            c1,r1,x1,y1,c2,r2,x2,y2=d[2:10]
            if min(c1,r1,c2,r2)<0 or r2<r1 or c2<c1:
                self.issues.add('images');continue
            pic=self.picture(d[11])
            if pic is None:self.issues.add('images');continue
            self.placements.append(dict(kind='drawing',names=sorted(self.aliases.get(drawing_id,[])),
                start=address((r1+1,c1+1)),end=address((r2+1,c2+1)),offsets=[x1,y1,x2,y2],offset_unit='1/288 inch',**pic))
        if set(self.aliases)-ids:self.issues.add('images')
        if self.detail.get('background') is not None:
            self.placements.append(dict(kind='background',names=[],**self.detail['background']))
        for cell,record in self.cells.items():
            style=self.detail['style_records'][record['style']]
            if style.get(35):
                pic=self.picture(style[35])
                if pic is None:self.issues.add('images')
                else:self.placements.append(dict(kind='cell',names=[],address=address(cell),**pic))
        for idx in self.row_styles.values():
            if self.detail['style_records'][idx].get(35):self.issues.add('images')
        if any(self.detail['style_records'][i].get(35) for g in grids.values() for i in g.styles):self.issues.add('images')
        if any(cell.note or self.detail['style_records'][cell.style].get(35) for cell in self.detail.get('headers',())):
            self.issues.add('images')
        self.placements.sort(key=lambda x:(x['kind'],tuple(x['names']),x.get('address',x.get('start','')),x['sha256']))

    def picture(self,index):
        pics=self.detail['palettes']['pictures']
        return pics[index-1] if 1<=index<=len(pics) else None

    def area(self,name):
        if 'areas' in self.issues:C.fail('named_areas_unavailable','The complete named-area dictionary could not be verified.')
        for a in self.areas:
            if a['name']==name:return a
        if any(name in names for names in self.aliases.values()):C.fail('named_area_is_drawing','Use get_document_images for a named drawing.')
        C.fail('named_area_not_found','The named area is not present in the saved document.',area_name=name)

    def projection(self,area=None,area_name=None):return Projection(self,area,area_name)

    def span(self,cell):
        result=self.geometry.span(cell[0]-1,cell[1]-1)
        return tuple(x+1 for x in result) if result else None

    def items(self,projection):
        for i,(cell,record) in enumerate(self.cells.items()):
            if i%128==0:C.check()
            if not record['data']:continue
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


def canonical_styles(detail):
    palettes=dict(detail['palettes'],lines=detail['lines'])
    styles=[]
    for index,style in enumerate(detail['style_records']):
        if index%128==0:C.check()
        resolved={}
        for bit,value in style.items():
            if bit in PALETTES:
                name=PALETTES[bit]
                if name=='pictures':
                    value=palettes[name][value-1] if value else None
                    value=value.get('sha256') if value else None
                else:value=palettes[name][value]
            resolved[bit]=canonical(value)
        styles.append(resolved)
    return styles


def stored(cell,style,canon,language):
    if not cell.known:return None
    decorations=tuple((b,canon[b]) for b in (15,22,23,24,25) if b in canon)
    if cell.value is not None:
        tag=cell.value[0]
        if tag not in ('S','N','D','B','#'):return None
        value=C.decimal(cell.value[1]) if tag=='N' else canonical(cell.value[1:])
        return ('typed',tag,value,canonical(cell.localized),canonical(cell.formatted),decorations)
    if cell.localized is not None:
        return ('localized',language,tuple(sorted({k:v for k,v in cell.localized}.items())),canonical(cell.formatted),decorations)
    if style.contains_value:return ('default',decorations)
    return ('empty',)


def read(path,*,budget=128*1024**2,deadline=None,closed=None,pixels=False):
    with M.reader(path,deadline,budget,closed) as r:
        r.detail={'images':True,'pixels':pixels}
        s=M._structure(r)
        detail=r.detail
        styles=canonical_styles(detail)
        r.memory.retain(M._size(styles,deadline,closed))
        geometry=M.MergeGeometry(s,r)
        issues=set();cells={};row_styles={};height=width=0
        if s.inherited_value:issues.add('cells')
        r.p,r.first,r.ended=s.rows_start,False,False
        for _ in range(s.row_count):
            row,style,count=r.index(),r.index(),r.count()
            if style:row_styles[row+1]=style;r.memory.retain(64)
            for _ in range(count):
                col=r.index();cell=M._cell(r.take(),r.version)
                st=s.styles[cell.style];data=bool(cell.mask&18 or st.contains_value);text=None;span=None
                try:data,text=M._presentation(cell,st,s.language)
                except M.Unsupported:data=True
                if data:
                    try:
                        sp=geometry.span(row,col)
                        if sp and sp[:2]!=(row,col):raise M.Unsupported('Cell is covered by another merge.')
                        span=tuple(v+1 for v in sp) if sp else None
                    except M.Unsupported:issues.update(('cells','merges'))
                    height=max(height,span[2] if span else row+1);width=max(width,span[3] if span else col+1)
                if cell.note:issues.add('images')
                if not cell.known or cell.mask&44:issues.add('formatting')
                value=stored(cell,st,styles[cell.style],s.language)
                if cell.style or data:
                    record=dict(data=data,text=text,stored=value,style=cell.style,span=span,formatted=canonical(cell.formatted))
                    r.memory.retain(M._size(record,deadline,closed)+128)
                    cells[(row+1,col+1)]=record
        used=set(row_styles.values())|{c['style'] for c in cells.values()}|{i for g in [s.base,*s.variants] for i in g.styles}
        if any(set(styles[i])-KNOWN_STYLE_BITS for i in used):issues.add('formatting')
        # Header/footer cells and unsupported embedded drawings are not
        # silently treated as an empty image collection.
        for rect in s.ordinary:
            try:geometry._local_span(rect)
            except M.Unsupported:issues.add('merges')
        r.check()
        model=Model(s,detail,geometry,cells,row_styles,styles,(height,width),issues,r.memory.used+2048)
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
    records=[{k:v for k,v in r.items() if k!='pixels_sha256'} for r in records
             if name is None or any(matching.match_name(name,v,budget) for v in ([r['name']] if key=='areas' else r['names']))]
    return catalog_page(records,key,offset=offset,limit=limit,cap=cap,complete=key not in model.issues,total_name=key)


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
    records={('defaults',):dict(enumerate(doc.detail['defaults']))}
    for row,idx in doc.row_styles.items():
        pieces=p.relative_rect((row,1,row,doc.structure.width))
        if pieces:records[('row',pieces[0][0])]=doc.styles[idx]
    for cell,record in doc.cells.items():
        relative=p.relative(cell)
        if relative is not None:
            declarations=dict(doc.styles[record['style']])
            if record.get('formatted') is not None:declarations['inline_text']=record['formatted']
            if declarations:records[('cell',*relative)]=declarations
    # Canonical column declarations per row segment, independent of grid GUIDs.
    by_column=defaultdict(list);mapping=doc.structure.mapping;base=doc.structure.base
    assignments=sorted(mapping.items())
    budget=matching.Budget(C.check)
    for s in p.segments:
        cursor=s.top
        def emit(a,b,g):
            if a>b:return
            for col,idx in g.columns:
                budget.use(pair=True)
                if s.left<=col+1<=s.right and doc.styles[idx]:
                    key=col+2-s.left;start=s.relative_top+a-s.top;end=s.relative_top+b-s.top
                    values=by_column[key];style=doc.styles[idx]
                    if values and values[-1][1]+1==start and values[-1][2]==style:values[-1]=(values[-1][0],end,style)
                    else:values.append((start,end,style))
        for row,g in assignments:
            C.check()
            budget.use(pair=True)
            if row+1<s.top:continue
            if row+1>s.bottom:break
            emit(cursor,row,base);emit(row+1,row+1,g);cursor=row+2
        emit(cursor,s.bottom,base)
    for col,items in by_column.items():
        for top,bottom,style in items:records[('column',top,bottom,col)]=style
    return records


def compare_formatting(a,b,ap,bp,args,d):
    if 'formatting' in a.issues or 'formatting' in b.issues:d.unavailable('formatting_unavailable')
    try:aa,bb=_format_records(a,ap),_format_records(b,bp)
    except matching.Limit:
        d.unavailable('formatting_work_limit');return
    equal=args['comparison_mode']=='equals'
    by_column=defaultdict(list)
    if not equal:
        for key,value in bb.items():
            if key[0]=='column':by_column[key[3]].append((key[1],key[2],value))
        for entries in by_column.values():entries.sort(key=lambda x:x[0])
    for key in sorted(aa.keys()|bb.keys() if equal else aa.keys()):
        C.check();x,y=aa.get(key,{}),bb.get(key,{})
        if not equal and key[0]=='column':
            top,bottom,col=key[1:];cursor=top
            for start,end,value in by_column.get(col,()):
                C.check()
                if end<cursor:continue
                if start>cursor or any(value.get(k)!=v for k,v in x.items()):break
                cursor=end+1
                if cursor>bottom:break
            if cursor<=bottom:d.add('formatting',x,None,location=list(key))
            continue
        if (x!=y if equal else any(k not in y or y[k]!=v for k,v in x.items())):
            d.add('formatting',x,y,location=list(key))
    if equal and ap.shape()!=bp.shape():d.add('formatting_grid',ap.shape(),bp.shape())
    d.compared['formatting']=len(aa)


def _area_records(doc,p):
    result={}
    for a in doc.areas:
        projection=doc.projection(area_name=a['name'])
        relative=tuple(piece for s in projection.segments for piece in p.relative_rect((s.top,s.left,s.bottom,s.right)))
        if relative:
            edges=(None if a['row_start'] is None else a['row_start']-p.bounds[0],
                   None if a['column_start'] is None else a['column_start']-p.bounds[1],
                   None if a['row_end'] is None else a['row_end']-p.bounds[0],
                   None if a['column_end'] is None else a['column_end']-p.bounds[1])
            result[a['name']]=(a['kind'],relative,edges)
    return result


def compare_areas(a,b,ap,bp,args,d):
    if 'areas' in a.issues or 'areas' in b.issues:d.unavailable('named_areas_unavailable');return
    try:aa,bb=_area_records(a,ap),_area_records(b,bp)
    except C.Failure as exc:d.unavailable(exc.code);return
    for key in sorted(aa.keys()|bb.keys() if args['comparison_mode']=='equals' else aa.keys()):
        if aa.get(key)!=bb.get(key):d.add('named_area',aa.get(key),bb.get(key),name=key)
    d.compared['areas']=len(aa)


def _images(doc,p,args):
    ignore=args.get('ignore_images') or ();out=[]
    for r in doc.placements:
        C.check()
        kind=r['kind'];name_set=tuple(r['names']);position=None
        if kind=='cell':
            relative=p.relative(M.coordinates(r['address']))
            if relative is None:continue
            position=relative
        elif kind=='drawing':
            a,b=M.coordinates(r['start']),M.coordinates(r['end'])
            # Keep absolute anchor offsets even if an object crosses the area.
            pieces=p.relative_rect((*a,*b))
            if not pieces and not p.whole:continue
            position=(pieces,tuple(r['offsets']),a[0]-p.bounds[0],a[1]-p.bounds[1],b[0]-p.bounds[0],b[1]-p.bounds[1])
        if any(('name' in i and i['name'] in name_set or 'cell' in i and kind=='cell' and i['cell']==address(position)
                or 'kind' in i and i['kind']==kind) for i in ignore):continue
        digest=r.get('pixels_sha256') if args['image_mode']=='pixels' else r['sha256']
        if args['image_mode']=='pixels' and digest is not None:digest=(r['width'],r['height'],digest)
        if kind=='drawing' and not args['image_positions']:position=None
        out.append((kind,name_set,position,digest))
    return out


def compare_images(a,b,ap,bp,args,d):
    left_complete='images' not in a.issues;right_complete='images' not in b.issues
    if not left_complete or not right_complete:d.unavailable('image_coverage_unavailable')
    aa,bb=_images(a,ap,args),_images(b,bp,args);equal=args['comparison_mode']=='equals'
    pixels_known=all(x[-1] is not None for x in aa+bb)
    if not pixels_known:d.unavailable('image_pixels_unavailable')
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
        if equal and len(x)>=len(y):
            deficit=Counter(v for v in y if v is not None)-Counter(v for v in x if v is not None)
            if left_complete and sum(deficit.values())>x.count(None):
                d.add('image_content',None,dict(placement=key,hashes=list(deficit.items())))
    if equal and left_complete:
        for i,item in enumerate(bb):
            if item[1] and i not in used:d.add('image_added',None,item)
    d.compared['images']=len(aa)


def compare(a,b,args):
    d=C.Differences(args['max_differences'],args['max_value_chars'])
    try:ap=a.projection(args.get('area'),args.get('area_name'))
    except C.Failure as exc:
        if exc.code in ('named_area_not_found','area_not_found'):C.fail('invalid_baseline_area',str(exc))
        raise
    try:bp=b.projection(args.get('area'),args.get('area_name'))
    except C.Failure as exc:
        if exc.code in ('named_area_not_found','area_not_found'):d.add('area',ap.metadata(),None)
        else:d.unavailable(exc.code)
        return d.result()
    for section in args['compare']:
        C.check()
        if section=='dimensions':
            if args.get('area') or args.get('area_name'):x,y=ap.shape(),bp.shape()
            else:x,y=(a.height,a.width),(b.height,b.width)
            if x!=y:d.add('dimensions',x,y)
            d.compared['dimensions']=1
        else:globals()['compare_'+section](a,b,ap,bp,args,d)
    return d.result(expected_dimensions=dict(rows=a.height,columns=a.width,grid_rows=a.structure.height,grid_columns=a.structure.width),
                    actual_dimensions=dict(rows=b.height,columns=b.width,grid_rows=b.structure.height,grid_columns=b.structure.width))
