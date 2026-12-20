"""Lossless, bounded table projection of a spreadsheet document.

The physical source is authoritative. Header, row layout and total roles are
interpretations, never replacements for the original anchors and geometry.
"""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import re
from types import SimpleNamespace

import guids as G
import tc1c
import _check_observation as O
import _mxl_document as D
import _mxl_reader as M
import _reference_common as C


VERSION=1
NUMBER=re.compile(r'^[-+]?\d[\d\s\u00a0]*(?:[,.]\d+)?(?:\s*%)?$')
TOTAL=re.compile(r'^(?:Итого|Всего|Total|Subtotal)(?:\s|:|$)',re.I)


def address(cell):return D.address(cell)


def rect_text(rect):return address(rect[:2])+':'+address(rect[2:])


def contains(rect,cell):return rect[0]<=cell[0]<=rect[2] and rect[1]<=cell[1]<=rect[3]


def span_of(doc,cell):
    try:return doc.span(cell)
    except M.Unsupported:return None


def intersects_projection(projection,rect):return next(projection.pieces(rect),None) is not None


def intervals(values):
    out=[]
    for a,b in sorted(values):
        if out and a<=out[-1][1]+1:out[-1]=(out[-1][0],max(b,out[-1][1]))
        else:out.append((a,b))
    return out


def grid_signature(doc,row):
    g=doc.structure.mapping.get(row-1,doc.structure.base)
    return _grid_widths(doc,g)


def _grid_widths(doc,grid):
    if not hasattr(doc,'styles'):return (grid.width,)
    defaults=doc.detail['canonical_defaults']
    default=defaults.get(7)
    changes=[]
    if 7 in defaults and default is None:
        C.fail('document_bounds_unavailable','The default column width is unavailable.')
    for col,idx in grid.columns:
        C.check()
        style=doc.styles[idx]
        if 7 not in style:
            continue
        if style[7] is None:
            C.fail('document_bounds_unavailable','A saved column width is unavailable.')
        if style[7]!=default:
            changes.append((col,style[7]))
    return grid.width,default,tuple(changes)


def groups(doc):
    out=[]
    for axis in ('row','column'):
        for g in doc.detail.get(axis+'_groups',()) or ():
            out.append(dict(axis=axis,start=g['start'],end=g['end'],depth=g['depth'],
                            name=M._selected_text(g['names'],doc.structure.language),closed=g['closed'],placement=g['placement']))
    return out


def anchor_records(doc,projection):
    for i,(cell,record) in enumerate(doc.cells.items()):
        if i%128==0:C.check()
        if record['data'] and intersects_projection(projection,record['span'] or (*cell,*cell)):
            yield cell,record


@dataclass(frozen=True)
class Table:
    area: tuple
    header: tuple
    source: str
    title: str | None = None
    title_cell: tuple | None = None

    @property
    def id(self):return 't'+address(self.area[:2])


class PageOverflow(Exception):
    def __init__(self,required):self.required=required


class OutputBudget:
    """A compact-JSON lower bound, before constructing a large response."""
    def __init__(self,limit):self.limit=limit;self.used=0
    def add(self,fragment):
        self.used+=len(C.encoded(fragment))
        if self.used>self.limit:raise PageOverflow(self.used)


def explicit_table(doc,projection,header):
    h=D.rectangle(header);a=projection.bounds
    if (a[0],a[1],a[3])!=(h[0],h[1],h[3]) or h[2]>a[2] or len(projection.segments)!=1:
        C.fail('invalid_area','header_area must start at the top and cover the full width of one rectangular selected area.')
    low,high=getattr(doc,'data_min',(doc.height,doc.width))[0],getattr(doc,'data_max',(doc.height,doc.width))[0]
    if h[2]>high or h[3]>doc.structure.width:
        C.fail('invalid_area','The requested header is outside the document data bounds.')
    if h[2]>low:
        C.fail('document_bounds_unavailable','The available observations cannot establish the header data bounds.')
    signature=grid_signature(doc,a[0])
    mapped=0
    for r,g in doc.structure.mapping.items():
        if a[0]<=r+1<=a[2]:
            mapped+=1
            if grid_signature(doc,r+1)!=signature:
                C.fail('invalid_area','The selected table crosses different physical column grids.')
    if mapped<a[2]-a[0]+1:
        base=_grid_widths(doc,doc.structure.base)
        if base!=signature:
            C.fail('invalid_area','The selected table crosses different physical column grids.')
    return Table(a,h,'explicit')


def infer_tables(doc,projection):
    """Use actual border/grid bands; native has fewer structural witnesses."""
    by_row=defaultdict(list);borders=defaultdict(list);native=not hasattr(doc,'styles')
    for i,(cell,v) in enumerate(doc.cells.items()):
        if i%128==0:C.check()
        r,c=cell;span=v['span'] or (r,c,r,c)
        if projection.rank(cell) is None:continue
        if v['data'] and (v['text'] is None or v['text']!=''):by_row[r].append((c,v))
        if not native and any(k in doc.styles[v['style']] for k in (1,2,3,4)):
            p=next(projection.pieces(span),None)
            if p:borders[r].append((p[1],p[3]))
    if native:
        # A merged title alone is not a table. Require several anchors or
        # a multi-column header participating in a repeated physical band.
        for r,cells in by_row.items():
            if len(cells)>=2:borders[r]=[(c,(v['span'] or (r,c,r,c))[3]) for c,v in cells]
    runs=[]
    for r,cols in sorted(borders.items()):
        sig=grid_signature(doc,r)
        if runs and runs[-1][1]==r-1 and runs[-1][2]==sig:runs[-1][1]=r;runs[-1][3].extend(cols)
        else:runs.append([r,r,sig,list(cols)])
    result=[];gs=groups(doc)
    for top,bottom,sig,cols in runs:
        C.check()
        # Do not join unrelated horizontal bands across an unobserved gap.
        # The weaker native geometry may leave a sparse band unresolved;
        # those cells remain available in the physical/raw representation.
        bands=intervals(cols)
        for left,right in bands:
            rows={r:[(c,v) for c,v in by_row.get(r,()) if left<=c<=right] for r in range(top,bottom+1)}
            rows={r:v for r,v in rows.items() if v}
            if not rows or top not in rows:continue
            if native and (bottom==top or right==left):continue
            first_numeric=next((r for r,v in rows.items() if any(x['text'] and NUMBER.fullmatch(x['text'].strip()) for _,x in v)),None)
            first_styles={v.get('style') for _,v in rows[top]}
            transition=next((r for r,v in rows.items() if r>top and not ({x.get('style') for _,x in v}&first_styles)),None)
            group_heads=[g['start']-1 for g in gs if g['axis']=='row' and g['placement']==1 and top<g['start']-1<=bottom]
            if group_heads:header=min(group_heads)-1
            elif first_numeric is not None and first_numeric>top:header=first_numeric-1
            elif transition is not None:header=transition-1
            elif bottom==top and not native:header=top
            else:continue
            area=(top,left,bottom,right);h=(top,left,header,right)
            if not top<=header<=bottom:continue
            # If a boundary cuts a merged data anchor, a semantic table is
            # uncertain. Keep its exact physical values instead.
            split=False
            for r,items in rows.items():
                for c,v in items:
                    span=v['span']
                    if span and (span[3]>right or span[1]<left or span[2]>bottom or span[0]<top or span[0]<=header<span[2]):split=True;break
                if split:break
            if split:continue
            title=None;title_cell=None
            for r in range(top-1,max(0,top-4),-1):
                anchors=[(c,x['text']) for c,x in by_row.get(r,()) if left<=c<=right and x['text']]
                if len(anchors)==1:
                    title_cell=(r,anchors[0][0]);title=anchors[0][1];break
                if anchors:break
            result.append(Table(area,h,'inferred',title,title_cell))
    # Vertical runs are disjoint by construction, as are the horizontal
    # bands inside each run. No quadratic second intersection pass.
    C.check()
    return result


class Projection:
    def __init__(self,doc,projection,tables,limit,source,*,native_explicit=False,header_cells=0):
        self.doc,self.p,self.tables,self.limit=doc,projection,tables,limit
        self.source=source;self.native_explicit=native_explicit;self.header_cells=header_cells
        self.groups=groups(doc);self.metadata={}
        self.inline_limit=max(256,min(16384,limit//5))

    def text(self,cell,text,truncated,budget=None):
        if text is None:return None
        if len(text.encode('utf8'))<=self.inline_limit:return text
        addr=address(cell)
        record=dict(address=addr,text_truncated=True,text_preview=text[:min(500,self.inline_limit//8)],
                                      text_length=len(text),text_sha256=hashlib.sha256(text.encode('utf8')).hexdigest())
        if budget is not None and addr not in truncated:budget.add(record)
        truncated[addr]=record
        return None

    def table_metadata(self,t):
        a=t.area;h=t.header
        budget=OutputBudget(self.limit)
        if (h[2]-h[0]+1)*(h[3]-h[1]+1)>max(10000,self.limit//8):
            C.fail('table_page_too_large','The table header is too large; select a smaller area or increase max_response_bytes.')
        if a[3]-a[1]+1>self.limit//16:C.fail('table_page_too_large','The table columns cannot fit in the response budget.')
        truncated={};headers=[];header_spans=set();matrix=[];unknown=[];geometry_ok=True
        for r in range(h[0],h[2]+1):
            line=[];cells=[]
            for c in range(h[1],h[3]+1):
                C.check();cell=(r,c)
                try:span=self.doc.span(cell)
                except M.Unsupported:span=None;geometry_ok=False
                anchor=span[:2] if span else cell
                rec=self.doc.cells.get(anchor);v=rec['text'] if rec and rec['data'] is not False else None if 'cells' in self.doc.issues else ''
                if span:header_spans.add(span)
                shown=self.text(anchor,v,truncated,budget)
                if shown is None and address(anchor) not in truncated:unknown.append(address(anchor))
                line.append((anchor,shown))
                if anchor==cell and (shown not in ('',None) or shown is None or span):
                    item=dict(address=address(cell),text=shown);budget.add(item);cells.append(item)
            matrix.append(line)
            if cells:headers.append(dict(row=r,cells=cells))
        # A multi-level grouping can have alternative label rows rather
        # than nested column titles. Preserve both and their level mapping.
        relevant=[g for g in self.groups if g['axis']=='row' and a[0]<=g['start']<=g['end']<=a[2]]
        levels=max((g['depth']+1 for g in relevant),default=0)
        layouts=[];descriptive_end=None;layout_shapes={}
        # In a grouped DCS report the first header lines can describe
        # different levels of rows, rather than parent/child column names.
        # A shared resource heading can itself have a top horizontal merge
        # ("Quantity") and vertical leaf merges in the lower lines. It need
        # not use a single anchor across all of the header lines.
        if levels>=2 and len(matrix)==levels+1 and relevant and all(g['placement']==1 for g in relevant):
            suffix=len(matrix[0])
            while suffix and matrix[-1][suffix-1][0]==matrix[-2][suffix-1][0] and matrix[-1][suffix-1][1]:
                suffix-=1
            if 0<suffix<len(matrix[0]) and any(
                    len({row[c][0] for row in matrix})==len(matrix) and len({row[c][1] for row in matrix})>1
                    for c in range(suffix)):
                descriptive_end=h[1]+suffix-1
                def signature(row):
                    return self.description_shape(row,h[1],descriptive_end)
                shapes={i:signature(h[0]+i) for i in range(len(matrix))}
                witnesses=set()
                for r in {h[2]+1,*[g['start'] for g in relevant]}:
                    C.check()
                    level=max((g['depth']+1 for g in relevant if g['start']<=r<=g['end']),default=0)
                    if h[2]<r<=a[2] and signature(r)==shapes.get(level):
                        witnesses.add(level)
                if witnesses==set(shapes) and None not in shapes.values():
                    layout_shapes=shapes
                    for i,row in enumerate(matrix):
                        labels={}
                        for c in range(h[1],h[3]+1):
                            anchor,label=row[c-h[1]]
                            if c<=descriptive_end:
                                labels['c'+str(c)]=label if anchor==(h[0]+i,c) else None
                            else:labels['c'+str(c)]=matrix[-1][c-h[1]][1]
                        layouts.append(dict(id=i,level=i,header_row=h[0]+i,**labels))
                        budget.add(layouts[-1])
                else:descriptive_end=None
        columns=[]
        for c in range(h[1],h[3]+1):
            seen=set();labels=[]
            for row in matrix:
                cell,v=row[c-h[1]]
                if cell not in seen and v:seen.add(cell);labels.append(v)
            if not (layouts and c<=descriptive_end) and sum(len(v.encode('utf8')) for v in labels)>self.limit:
                raise PageOverflow(sum(len(v.encode('utf8')) for v in labels))
            title=None if layouts and c<=descriptive_end else ' / '.join(labels) or None
            column=dict(id='c'+str(c),column=c,title=title);budget.add(column);columns.append(column)
        title=self.text(t.title_cell,t.title,truncated,budget) if t.title_cell else t.title
        meta=dict(table_id=t.id,title=title,area=rect_text(a),header_area=rect_text(h),header_source=t.source,
                  columns=columns,header_rows=headers,row_layouts=layouts,total_body_row_count=a[2]-h[2])
        if t.title_cell is not None and title is None and t.title is not None:
            meta['title_address']=address(t.title_cell)
        return meta,header_spans,truncated,unknown,relevant,geometry_ok,descriptive_end,layout_shapes

    def description_shape(self,row,left,right):
        shape=[]
        for c in range(left,right+1):
            span=span_of(self.doc,(row,c))
            if span and (span[0]!=row or span[2]!=row or span[1]<left or span[3]>right):return None
            shape.append((span[1],span[3]) if span else (c,c))
        return tuple(shape)

    def make_page(self,start,end,scanned):
        doc,p=self.doc,self.p
        budget=OutputBudget(self.limit)
        # All selected ranks are bounded by max_cells. Avoid materializing
        # the full sparse grid or asking the model for an unbounded range.
        physical=[];row_bounds={};spans=set();unknown={};truncated={};raw=defaultdict(list)
        unavailable_ranges=[];geometry_ok='merges' not in doc.issues
        for rank in range(start,end):
            if rank%128==0:C.check()
            cell=p.at(rank);physical.append(cell)
            r,c=cell
            old=row_bounds.get(r)
            row_bounds[r]=(min(old[0],c),max(old[1],c)) if old else (c,c)
            try:span=doc.span(cell)
            except M.Unsupported:span=None;geometry_ok=False
            if span:spans.add(span)
        touched=[];page_rows=sorted(row_bounds);covered={}
        for i,t in enumerate(self.tables):
            if i%128==0:C.check()
            a=t.area
            rows=[r for r in page_rows[bisect_left(page_rows,a[0]):bisect_right(page_rows,a[2])]
                  if row_bounds[r][0]<=a[3] and row_bounds[r][1]>=a[1]]
            if rows or self.native_explicit:
                touched.append((i,rows))
                for r in rows:
                    for c in range(max(a[1],row_bounds[r][0]),min(a[3],row_bounds[r][1])+1):
                        covered[r,c]=a
        # Header text is metadata (repeated with its original coordinates),
        # not a duplicate data row on every page.
        tables=[]
        for i,visible_rows in touched:
            C.check()
            if i not in self.metadata:self.metadata[i]=self.table_metadata(self.tables[i])
            t=self.tables[i];meta,hsp,htr,hunknown,rg,hgeometry,descriptive_end,layout_shapes=self.metadata[i]
            budget.add(meta)
            geometry_ok &= hgeometry
            spans.update(hsp);truncated.update(htr)
            for addr in hunknown:unknown[addr]=dict(address=addr,reason='presentation_unavailable')
            out=dict(meta,rows=[],totals=[]);tables.append(out)
            rows=[r for r in visible_rows if r>t.header[2]]
            for r in rows:
                level=max((g['depth']+1 for g in rg if g['start']<=r<=g['end']),default=0) if rg else None
                actual={};has_total=False
                for c in range(t.area[1],t.area[3]+1):
                    cell=(r,c);span=span_of(doc,cell)
                    if span and span[:2]!=cell:v=None
                    else:
                        rec=doc.cells.get(cell)
                        v=rec['text'] if rec and rec['data'] is not False else None if 'cells' in doc.issues else ''
                        if v is None:unknown[address(cell)]=dict(address=address(cell),reason='presentation_unavailable')
                        v=self.text(cell,v,truncated,budget)
                    if isinstance(v,str) and TOTAL.match(v.strip()):has_total=True
                    budget.add(v)
                    actual['c'+str(c)]=v
                total=has_total and (r==t.area[2] or any(g['end']==r or g['end']+1==r for g in rg))
                kind='total_candidate' if total and r==t.area[2] else 'subtotal_candidate' if total else 'unclassified'
                layout=level if (level in layout_shapes and self.description_shape(r,t.area[1],descriptive_end)==layout_shapes[level]) else None
                row=dict(source_row=r,level=level,layout_id=layout,kind=kind,**actual)
                out['totals' if total else 'rows'].append(row)
            out['body_row_count']=len(out['rows'])+len(out['totals'])
        # An explicit native page repeats the header but does not include it
        # in the advancing ranks. Its external merge anchors must nevertheless
        # be delivered at the first intersection, even for a header-only area.
        ranks=range(self.header_cells) if self.native_explicit and start==self.header_cells else ()
        emitted=set()
        for rank in (*ranks,*range(start,end)):
            cell=p.at(rank)
            span=span_of(doc,cell);anchor=span[:2] if span else cell
            if span:
                first=next(p.pieces(span),None)
                if first is None or p.rank(first[:2])!=rank:continue
            area=covered.get(cell)
            if self.native_explicit and area is None and self.tables and contains(self.tables[0].area,cell):
                area=self.tables[0].area
            if anchor in emitted or area is not None and contains(area,anchor):continue
            record=doc.cells.get(anchor)
            if not record or record['data'] is False:
                if not span or anchor==cell:continue
                value=None if 'cells' in doc.issues else ''
            else:value=record['text']
            if value=='' and not span:continue
            if value is None:unknown[address(anchor)]=dict(address=address(anchor),reason='presentation_unavailable')
            item=dict(address=address(anchor),text=self.text(anchor,value,truncated,budget))
            if span:
                inter=next(p.pieces(span),None)
                item.update(row_span=span[2]-span[0]+1,column_span=span[3]-span[1]+1,intersection=rect_text(inter))
            emitted.add(anchor)
            budget.add(item)
            raw[anchor[0]].append(item)
        if 'cells' in doc.issues:
            # Inherited cells are not a sparse collection of known blanks.
            unavailable_ranges.append(dict(area=rect_text(p.bounds),reason='cell_coverage_unavailable'))
        if not geometry_ok:unavailable_ranges.append(dict(area=rect_text(p.bounds),reason='merge_geometry_unavailable'))
        merges=[dict(address=address(s[:2]),row_span=s[2]-s[0]+1,column_span=s[3]-s[1]+1) for s in sorted(spans)]
        coordinates={axis:sorted({c[n] for c in physical}|{self.tables[i].header[n] for i,_ in touched})
                     for axis,n in (('row',0),('column',1))}
        relevant_groups=[]
        for i,g in enumerate(self.groups):
            if i%128==0:C.check()
            values=coordinates[g['axis']];n=bisect_left(values,g['start'])
            if n<len(values) and values[n]<=g['end']:relevant_groups.append(g)
        page_ok=not unknown and not truncated and not unavailable_ranges
        full=(start==self.header_cells if self.native_explicit else start==0) and end==p.total
        result=dict(ok=True,complete=end==p.total,has_more=end<p.total,next_address=address(p.at(end)) if end<p.total else None,
                    dimensions=dict(rows=doc.height,columns=doc.width),resolved_area=p.metadata(),
                    page_cells=end-start,scanned_cells=scanned,header_cells=self.header_cells,
                    page_coverage_complete=page_ok,coverage_complete=True if full and page_ok else False if not page_ok else None,
                    merged_cells_identified=geometry_ok,structure_status=('explicit' if self.tables and all(t.source=='explicit' for t in self.tables) else
                        'inferred' if self.tables else 'unresolved'),tables=tables,groups=relevant_groups,merges=merges,
                    raw_rows=[dict(row=r,cells=c) for r,c in sorted(raw.items())],unavailable_cells=list(unknown.values()),
                    unavailable_ranges=unavailable_ranges,truncated_cells=list(truncated.values()))
        return dict(self.source,**result)

    def page(self,start_address,max_cells,*,scanned=None):
        p=self.p
        start=self.header_cells if self.native_explicit and start_address is None else 0 if start_address is None else p.rank(M.coordinates(start_address) or (0,0))
        if start is None or start<self.header_cells or start<p.total and p.relative(p.at(start))[1]!=1:
            C.fail('invalid_arguments','start_address must be the beginning of a selected physical row.')
        limit=min(p.total,start+max_cells)
        ends=[start]
        cursor=start
        while cursor<limit:
            cell=p.at(cursor);seg=p.segments[bisect_right(p.starts,cell[0])-1]
            cursor+=seg.width
            if cursor>limit:break
            ends.append(cursor)
        if start<p.total and len(ends)==1:
            C.fail('table_page_too_large','max_cells cannot hold one complete physical row.',required_cells=seg.width+self.header_cells)
        def build(n):
            return self.make_page(start,ends[n],scanned if scanned is not None else ends[n]-start)
        def measured(n):
            try:
                result=build(n)
                required=max(C.payload_size(result),C.payload_size(result,toon=True))+512
                return result if required<=self.limit else None,required
            except PageOverflow as exc:return None,exc.required+512
            except C.Failure as exc:
                if exc.code!='table_page_too_large':raise
                return None,getattr(exc,'details',{}).get('required_bytes',self.limit+1)
        # Start with a whole row and grow geometrically. Never materialize
        # the caller's entire max_cells range merely to discard most of it.
        n=1 if start<p.total else 0;cap=len(ends)-1
        best,required=measured(n)
        if best is None:C.fail('table_page_too_large','One physical row or its table metadata does not fit in max_response_bytes.',required_bytes=required)
        low=n
        while low<cap:
            high=min(cap,max(low+1,low*2));candidate,_=measured(high)
            if candidate is None:break
            best=candidate;low=high
        else:return best
        # Find the largest complete row prefix below the proven upper bound.
        lo,hi=low+1,high-1
        while lo<=hi:
            mid=(lo+hi)//2;candidate,_=measured(mid)
            if candidate is None:hi=mid-1
            else:best=candidate;lo=mid+1
        return best


def projection_id(source,p,tables,header_digest=None):
    witness=dict(version=VERSION,source=source,area=p.bounds,name=p.name,shape=[(s.top,s.left,s.bottom,s.right) for s in p.segments],
                 tables=[(t.area,t.header,t.source) for t in tables],header_digest=header_digest)
    return 'tp'+hashlib.sha256(C.encoded(witness)).hexdigest()[:40]


def export_page(doc,args,source):
    p=doc.projection(args.get('area'),args.get('area_name'))
    tables=[explicit_table(doc,p,args['header_area'])] if args.get('header_area') else infer_tables(doc,p)
    pid=projection_id((source['export_id'],source['source_sha256']),p,tables)
    if args.get('projection_id') is not None and args['projection_id']!=pid:
        C.fail('restart_required','The document source, area or table projection changed; restart reading.')
    return Projection(doc,p,tables,args['max_response_bytes'],dict(source,projection_id=pid)).page(args.get('start_address'),args['max_cells'])


class NativeModel:
    def __init__(self,height,width):
        self.height,self.width=height,width;self.cells={};self.spans=[];self.issues=set()
        self.structure=SimpleNamespace(height=height,width=width,base=SimpleNamespace(guid=M._ZERO_GUID,width=width,columns=()),
                                       mapping={},language=None)
        self.detail={};self.header_issues=set()

    def span(self,cell):
        return next((s for s in self.spans if contains(s,cell)),None)


def exact_area(reader,obj,guid,cell):
    name=address(cell);raw=reader.native(guid,obj,middle=tc1c.mk_area(name))
    data=O.body(raw,guid,obj['key']);marker=b'\x81\x81\x81'+tc1c._enc_like(0xf0,name)
    if not data.startswith(marker):C.fail('cell_value_unavailable','The native area reply did not identify the requested address.')
    payload=data[len(marker):]
    if payload==b'\x81':return None
    if len(payload)==2 and payload[0]==0x8b:return chr(payload[1])
    size,value=tc1c._text_at(payload,0)
    if not size or size!=len(payload):
        C.fail('cell_value_unavailable','The native area value has an unknown reply layout.')
    return value


def bounds(reader,obj):
    result=[]
    for guid in (G.GET_DOC_AREA_VERTICAL_SIZE,G.GET_DOC_AREA_HORIZONTAL_SIZE):
        raw=reader.native(guid,obj);body=O.body(raw,guid,obj['key'])
        if not body.startswith(b'\x81\x81\x81'):
            C.fail('document_bounds_unavailable','The native size reply has an unknown envelope.')
        payload=body[3:]
        if len(payload)==1 and 0xe1<=payload[0]<=0xea:value=payload[0]-0xe1
        elif payload and payload[0] in (0xeb,0xed,0xef) and len(payload)=={0xeb:2,0xed:3,0xef:5}[payload[0]]:
            value=int.from_bytes(payload[1:],'little',signed=payload[0]==0xef)
        else:C.fail('document_bounds_unavailable','The exact native document size could not be decoded.')
        if value<0:C.fail('document_bounds_unavailable','The document returned a negative size.')
        result.append(value)
    return tuple(result)


def verify_live_target(S,c,key,handle):
    import _element_observation as E
    import time
    deadline=getattr(c,'_io_deadline',None)
    seconds=min(30,deadline-time.monotonic()) if deadline is not None else 30
    with E.observing(S,c,'read_document',budget=E.ReadBudget(c,seconds=max(.001,seconds))) as reader:
        obj=reader.lookup(key,handle)
        if obj.get('type')!='SpreadsheetDocumentField':C.fail('unsupported_element_type','Address a spreadsheet document field.')
        reader.require_current_form(reader.form_for(obj))
        if reader.state(obj,'visible').value is not True:C.fail('target_hidden','The spreadsheet document is not visibly available.')
        reader.verify()


def readiness(S,c,key,handle,*,verify_target=False):
    if verify_target:verify_live_target(S,c,key,handle)
    if not S._guid_available(c,G.GET_STATE_PRESENTATION):return None
    import _field_batches as B
    import _checks
    _checks.pending(c)
    obj=S._ref_live_object(c,key)
    if not obj or not handle or (obj.get('handle') or '').lower()!=handle.lower() or obj.get('type')!='SpreadsheetDocumentField':
        C.fail('ref_unavailable','The original spreadsheet document field is no longer available.')
    S._code_execution.guard(c,G.GET_STATE_PRESENTATION,key)
    try:
        result=c.send_cmd(G.GET_STATE_PRESENTATION,key,handle=handle,kind='read',middle=S.RS)
        B.require_result(result)
    except tc1c.OperationError as exc:
        if exc.status not in (8,10,12,13,17):raise
        return None
    _checks.pending(c)
    try:value=tc1c.decode_state_presentation(result['raw'],expected_receiver=key)
    except (ValueError,KeyError):
        C.fail('document_state_unavailable','The native document state could not be decoded.')
    state=dict(state_status='absent' if value is None else 'present',**(value or {}))
    if state.get('additional_show_mode')=='obsolete':
        C.fail('report_not_ready','The report result is obsolete. Form the report before reading its result.',report_state=state)
    return state


def native_page(S,c,args,deadline,closed):
    import time
    import _element_observation as E
    import _snapshots
    budget=E.ReadBudget(c,seconds=max(.001,deadline-time.monotonic()))
    with E.observing(S,c,'read_document',budget=budget) as reader:
        obj=reader.lookup(args['key'],args['handle'])
        if obj.get('type')!='SpreadsheetDocumentField':C.fail('unsupported_element_type','Address a spreadsheet document field.')
        form=reader.form_for(obj);reader.require_current_form(form)
        if reader.state(obj,'visible').value is not True:C.fail('target_hidden','The spreadsheet document is not visibly available.')
        before=readiness(S,c,obj['key'],obj['handle'])
        height,width=bounds(reader,obj);doc=NativeModel(height,width)
        geometry=bool(S._guid_available(c,G.INCLUDED_IN_MERGED_AREA))
        if not geometry:doc.issues.add('merges')
        wanted=args.get('area');header=args.get('header_area');actual_area=wanted
        if wanted:
            rect=D.rectangle(wanted)
            if rect[0]>height or rect[1]>width:C.fail('invalid_area','The selected area is outside the live document.')
            if not geometry:C.fail('unsupported_platform_version','Native area reading requires merged-cell geometry on 1C 8.3.25 or later.')
            rect=(rect[0],rect[1],min(rect[2],height),min(rect[3],width));actual_area=rect_text(rect)
        p=D.Projection(doc,actual_area,None)
        explicit=bool(header);header_cells=0
        if explicit:
            tables=[explicit_table(doc,p,header)]
            h=tables[0].header;header_cells=(h[2]-h[0]+1)*(h[3]-h[1]+1)
            if header_cells>args['max_cells'] or p.total>header_cells and args['max_cells']-header_cells<p.width:
                C.fail('table_region_too_large','max_cells must hold the header and one complete body row.',
                       required_cells=header_cells+(p.width if p.total>header_cells else 0))
            start=header_cells if args.get('start_address') is None else p.rank(M.coordinates(args['start_address']) or (0,0))
            if start is None or start<header_cells or start<p.total and p.relative(p.at(start))[1]!=1:
                C.fail('invalid_arguments','start_address must be the beginning of a body row.')
            end=min(p.total,start+((args['max_cells']-header_cells)//max(p.width,1))*p.width)
            ranks=(*range(header_cells),*range(start,end))
        else:
            if p.total>args['max_cells']:
                C.fail('table_region_too_large','Automatic native table analysis needs the entire bounded area; use export or an explicit header_area.',required_cells=p.total)
            ranks=range(p.total);tables=None
        allocated=0;memory=S._document_export_storage().memory_bytes
        for rank in ranks:
            C.check();cell=p.at(rank)
            if doc.span(cell):continue
            span=None
            if geometry:
                try:value=exact_area(reader,obj,G.INCLUDED_IN_MERGED_AREA,cell)
                except tc1c.OperationError as exc:
                    if exc.status not in (8,10,11,12,13,17):raise
                    doc.issues.add('merges')
                    if explicit and rank<header_cells:doc.header_issues.add('merges')
                    value=None
                if value:
                    span=D.rectangle(value)
                    if (not contains(span,cell) or span[2]>height or span[3]>width or
                            any(D.intersects(span,s) and s!=span for s in doc.spans) or
                            any(contains(span,pos) and record['span']!=span for pos,record in doc.cells.items())):
                        C.fail('merge_geometry_unavailable','Native merged-cell ranges are inconsistent.')
                    doc.spans.append(span)
            anchor=span[:2] if span else cell
            if anchor not in doc.cells:
                try:value=exact_area(reader,obj,G.GET_AREA_TEXT,anchor);value='' if value is None else value
                except tc1c.OperationError as exc:
                    if exc.status not in (8,10,11,12,13,17):raise
                    value=None
                record=dict(data=True,text=value,span=span)
                allocated+=M._size(record)+128
                if allocated>memory:C.fail('resource_limit','The native document projection exceeds its reading memory budget.')
                doc.cells[anchor]=record
        if bounds(reader,obj)!=(height,width):C.fail('restart_required','The live document dimensions changed during reading.')
        try:after=readiness(S,c,obj['key'],obj['handle'])
        except C.Failure as exc:
            if exc.code=='report_not_ready':C.fail('restart_required','The report became obsolete during reading.')
            raise
        if before is not None and after is not None and before!=after:
            C.fail('restart_required','The report state changed during reading.')
        reader.verify()
        if tables is None:tables=infer_tables(doc,p)
        # A new capture of the complete bounded model is needed for native
        # auto continuation. Explicit mode binds only the re-read header.
        selected=[(cell,rec['text'],rec['span']) for cell,rec in sorted(doc.cells.items()) if not explicit or intersects_projection_header(tables[0].header,cell,rec)]
        digest=hashlib.sha256(C.encoded((selected,sorted(s for s in doc.spans if not explicit or D.intersects(s,tables[0].header)),
                                        sorted(doc.header_issues if explicit else doc.issues)))).hexdigest()
        owner,generation,_=_snapshots.identity(S)
        pid=projection_id((owner,generation,obj['key'],obj['handle']),p,tables,digest)
        if args.get('projection_id') is not None and pid!=args['projection_id']:
            C.fail('restart_required','The live document source or projection changed; start a new read.')
        source=dict(read_mode='native',projection_id=pid,report_state=before)
        if wanted:source['requested_area']=wanted
        return Projection(doc,p,tables,args['max_response_bytes'],source,native_explicit=explicit,header_cells=header_cells).page(
            args.get('start_address'),args['max_cells']-header_cells if explicit else args['max_cells'],scanned=len(ranks))


def intersects_projection_header(header,cell,rec):
    return D.intersects(header,rec['span'] or (*cell,*cell))
