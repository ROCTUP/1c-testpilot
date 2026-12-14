"""Compare confirmed immutable file revisions, not filenames or SaveAs receipts."""
import csv
import io
import codecs
from collections import Counter
from decimal import Decimal

import _reference_common as C
import _reference_files as Files
import _export_files as F
import _check_matching as M


FORMATS=('auto','binary','text','csv','json','xml','xlsx')
EXTENSIONS={'txt':'text','text':'text','log':'text','csv':'csv','json':'json','xml':'xml','xlsx':'xlsx','mxl':'mxl'}


def format_for(args,left,right):
    fmt=args['format']
    if fmt=='auto':
        a,b=EXTENSIONS.get(F.extension(left.name)),EXTENSIONS.get(F.extension(right.name))
        if a!=b:C.fail('invalid_comparison_format','The file extensions do not establish one format; specify format explicitly.')
        if a=='mxl':C.fail('invalid_comparison_format','Use compare_document for MXL content or format=binary.')
        fmt=a or 'binary'
    validate_options(args,fmt)
    return fmt


def validate_options(args,fmt):
    for prop,allowed in (('encoding',('text','csv')),('normalize_newlines',('text',)),
                         ('delimiter',('csv',)),('ordered',('csv',)),('columns',('csv',))):
        if prop in args['_explicit'] and fmt not in allowed:
            C.fail('invalid_arguments',f'{prop} is not an option for format={fmt}.')
    if fmt in ('text','csv'):
        try:
            codec=codecs.lookup(args['encoding'])
            if not codec._is_text_encoding:raise LookupError
        except (LookupError,TypeError):C.fail('invalid_arguments','Specify a supported text encoding.')


def read_text(copy,encoding,budget):
    if copy.size>budget//4:C.fail('resource_limit','The file exceeds the text comparison memory budget.')
    try:
        # Do not resolve arbitrary Python codec transformations as encodings.
        codec=codecs.lookup(encoding)
        if not codec._is_text_encoding:C.fail('invalid_arguments','Specify a text encoding.')
        with copy.path.open('rb') as f:data=f.read(copy.size+1)
        C.check()
        return data.decode(encoding,errors='strict')
    except (UnicodeError,LookupError,TypeError) as exc:C.fail('invalid_file_format','The text file could not be decoded using the requested encoding.')


def csv_grammar(s,delimiter):
    # Python's csv(strict=True) rejects an unfinished quoted field but also
    # accepts some bare quotes. Validate the exact standard quote grammar.
    state='start';i=0
    while i<len(s):
        if i%4096==0:C.check()
        char=s[i];i+=1
        if state=='quoted':
            if char=='"':state='closed'
            continue
        if state=='closed':
            if char=='"':state='quoted';continue
            if char==delimiter:state='start';continue
            if char in '\r\n':state='start';continue
            C.fail('invalid_file_format','Unexpected text after a quoted CSV value.')
        if char=='"':
            if state!='start':C.fail('invalid_file_format','A quote occurs inside an unquoted CSV value.')
            state='quoted'
        elif char==delimiter or char in '\r\n':state='start'
        else:state='plain'
    if state=='quoted':C.fail('invalid_file_format','The CSV ends inside a quoted field.')


def csv_rows(copy,args,budget):
    value=read_text(copy,args['encoding'],budget);delimiter=args['delimiter']
    csv_grammar(value,delimiter)
    reader=csv.reader(io.StringIO(value,newline=''),delimiter=delimiter,strict=True)
    try:header=next(reader)
    except StopIteration:C.fail('invalid_file_format','A CSV header is required.')
    if not header or any(not x for x in header) or len(set(header))!=len(header):
        C.fail('invalid_file_format','CSV header names must be nonempty and unique.')
    cols=args.get('columns') or header
    if not set(cols)<=set(header):C.fail('invalid_file_format','A requested CSV column is missing.')
    indexes=[header.index(x) for x in cols];rows=[];used=0
    try:
        for row in reader:
            C.check()
            if len(row)!=len(header):C.fail('invalid_file_format','A CSV row has a different number of columns.',row=reader.line_num)
            projected=tuple(row[i] for i in indexes)
            used+=128+sum(64+len(v)*4 for v in projected)
            if used>budget:C.fail('resource_limit','The CSV model exceeds the comparison memory budget.')
            rows.append(projected)
    except csv.Error as exc:C.fail('invalid_file_format','The CSV quoting or field layout is invalid: '+str(exc))
    return cols,rows


def compare_sequence(a,b,d,kind,ordered=True):
    if ordered:
        for i in range(max(len(a),len(b))):
            C.check();x=a[i] if i<len(a) else None;y=b[i] if i<len(b) else None
            if x!=y:d.add(kind,x,y,index=i)
    else:
        x,y=Counter(a),Counter(b)
        for value,n in (x-y).items():C.check();d.add(kind+'_missing',dict(value=value,count=n),None)
        for value,n in (y-x).items():C.check();d.add(kind+'_added',None,dict(value=value,count=n))
    d.compared[kind]=max(len(a),len(b))


def pointer(path,key):return path+'/'+str(key).replace('~','~0').replace('/','~1')


def compare_json(a,b,d,path=''):
    C.check();d.compared['values']=d.compared.get('values',0)+1
    if type(a)!=type(b):d.add('json_type',a,b,path=path);return
    if isinstance(a,dict):
        for key in sorted(a.keys()|b.keys()):
            if key not in a:d.add('json_added',None,b[key],path=pointer(path,key))
            elif key not in b:d.add('json_missing',a[key],None,path=pointer(path,key))
            else:compare_json(a[key],b[key],d,pointer(path,key))
    elif isinstance(a,list):
        for i in range(max(len(a),len(b))):
            if i>=len(a):d.add('json_added',None,b[i],path=pointer(path,i))
            elif i>=len(b):d.add('json_missing',a[i],None,path=pointer(path,i))
            else:compare_json(a[i],b[i],d,pointer(path,i))
    elif a!=b:d.add('json_value',a,b,path=path)


def compare_xml(a,b,d,path='/'):
    C.check();d.compared['elements']=d.compared.get('elements',0)+1
    if a.tag!=b.tag:d.add('xml_element',a.tag,b.tag,path=path)
    for key in sorted(a.attrib.keys()|b.attrib.keys()):
        if a.attrib.get(key)!=b.attrib.get(key):d.add('xml_attribute',a.attrib.get(key),b.attrib.get(key),path=path,name=key)
    for field in ('text','tail'):
        x,y=getattr(a,field) or '',getattr(b,field) or ''
        if x!=y:d.add('xml_'+field,x,y,path=path)
    for i in range(max(len(a),len(b))):
        p=path+str(i)+'/'
        if i>=len(a):d.add('xml_added',None,b[i].tag,path=p)
        elif i>=len(b):d.add('xml_missing',a[i].tag,None,path=p)
        else:compare_xml(a[i],b[i],d,p)


def compare(left,right,args,budget,deadline):
    fmt=format_for(args,left,right)
    if left.origin is not None and left.origin==right.origin:C.fail('same_comparison_file','Use independent actual and baseline files.')
    d=C.Differences(args['max_differences'],args['max_value_chars'])
    try:
        if fmt=='binary':
            d.compared['bytes']=max(left.size,right.size)
            if left.size!=right.size or left.sha256!=right.sha256:
                d.add('binary',dict(size=left.size,sha256=left.sha256),dict(size=right.size,sha256=right.sha256))
        elif fmt=='text':
            a,b=(read_text(x,args['encoding'],budget//2) for x in (left,right))
            if args['normalize_newlines']:a=a.replace('\r\n','\n').replace('\r','\n');b=b.replace('\r\n','\n').replace('\r','\n')
            # Keep final newlines and significant whitespace.
            compare_sequence(a.splitlines(keepends=True),b.splitlines(keepends=True),d,'line')
        elif fmt=='csv':
            ac,a=csv_rows(left,args,budget//2);bc,b=csv_rows(right,args,budget//2)
            if ac!=bc:d.add('csv_header',ac,bc)
            else:compare_sequence(a,b,d,'row',args['ordered'])
        elif fmt=='json':
            def load(copy):
                if copy.size>budget//8:C.fail('resource_limit','The JSON file is too large.')
                return C.json_loads(copy.path.read_bytes(),numeric=True,budget=budget//2)
            compare_json(load(left),load(right),d)
        elif fmt=='xml':
            def load(copy):
                with copy.path.open('rb') as f:return F.xml_tree(f,deadline,budget//2)
            compare_xml(load(left),load(right),d)
        elif fmt=='xlsx':
            work=F.ZipWork(budget);a={};b={}
            if F._zip(left.path,deadline,budget//2,work=work,parts=a)!='xlsx' or F._zip(right.path,deadline,budget//2,work=work,parts=b)!='xlsx':
                C.fail('invalid_file_format','Both input files must be verified XLSX workbooks.')
            for name in sorted(a.keys()|b.keys()):
                C.check()
                if a.get(name)!=b.get(name):d.add('xlsx_part',a.get(name),b.get(name),name=name)
            d.compared['package_parts']=max(len(a),len(b))
    except (F.UnknownFormat,M.Limit) as exc:d.unavailable('resource_or_format_unavailable',error=str(exc))
    except (F.InvalidFormat,csv.Error) as exc:C.fail('invalid_file_format',str(exc))
    extra=dict(format=fmt,baseline_sha256=left.sha256,actual_sha256=right.sha256,
               baseline_size=left.size,actual_size=right.size)
    if fmt=='xlsx':extra['comparison']='package_parts'
    return d.result(**extra)
