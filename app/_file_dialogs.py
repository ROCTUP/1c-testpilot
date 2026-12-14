"""Native FIFO file-dialog answers and the explicit queue reservation."""
from contextlib import contextmanager
from typing import Annotated
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

import guids as G
import tc1c
import _ui_operations as U


class Answer(BaseModel):
    model_config=ConfigDict(extra='forbid')
    result: StrictBool
    filename: StrictStr | list[StrictStr] | None = None
    filter_index: Annotated[StrictInt,Field(ge=0,le=2147483647)] = 0


Answers=Annotated[list[Answer],Field(min_length=1,max_length=100)]


@contextmanager
def explicit(*, reserve=False):
    token=tc1c.FILE_QUEUE_EXPLICIT.set(True)
    reserving=tc1c.FILE_QUEUE_RESERVE.set(reserve)
    try:
        yield
    finally:
        tc1c.FILE_QUEUE_RESERVE.reset(reserving)
        tc1c.FILE_QUEUE_EXPLICIT.reset(token)


def reserved(client):
    return client is not None and vars(client).get('_explicit_file_queue_reserved') is True


def reserved_error(client):
    if reserved(client):
        return dict(ok=False,code='file_dialog_answer_pending',
                    error='An explicit file-dialog queue may still contain answers. Clear it explicitly before a separate file workflow.',
                    suggested_action='clear_file_dialog_result')
    return None


def validate(action,args):
    args=dict(args)
    single=action=='set_file_dialog_result'
    fields={'result','filename','filter_index','append'} if single else {'answers','append','timeout'}
    if set(args)-fields:
        U.fail('invalid_arguments','Use only the parameters of the selected file-dialog action.')
    append=args.get('append')
    if append is None and not single:append=False
    if type(append) is not bool:
        U.fail('invalid_arguments','append must be a boolean in the explicit file-dialog mode.')
    timeout=30. if single else U.time_value(args.get('timeout'),30.)
    if single:
        answers=[dict(result=True if args.get('result') is None else args['result'],
                    filename=args.get('filename'),filter_index=0 if args.get('filter_index') is None else args['filter_index'])]
    else:
        answers=args.get('answers')
    if type(answers) is not list or not 1<=len(answers)<=100:
        U.fail('invalid_arguments','answers must contain 1..100 objects, one per future dialog.')
    normalized=[];encoded=[];size=0
    for i,item in enumerate(answers):
        if type(item) is not dict or set(item)-{'result','filename','filter_index'} or type(item.get('result')) is not bool:
            U.fail('invalid_arguments','Each answer needs result=true/false and optional filename/filter_index.',invalid_index=i)
        result=item['result'];filename=item.get('filename');index=item.get('filter_index',0)
        if type(index) is not int or not 0<=index<=2147483647:
            U.fail('invalid_arguments','filter_index must be a nonnegative integer.',invalid_index=i)
        if result:
            names=[filename] if isinstance(filename,str) else filename
            if type(names) is not list or not names or any(not isinstance(n,str) or not n or '\0' in n for n in names):
                U.fail('invalid_arguments','A successful answer needs a nonempty filename or list of filenames.',invalid_index=i)
        elif filename is not None or index:
            U.fail('invalid_arguments','Use {"result":false} to cancel a file dialog.',invalid_index=i)
        try:
            middle=tc1c.mk_set_file_dialog_result(result,filename,index)
        except (ValueError,OverflowError,UnicodeError,TypeError) as exc:
            U.fail('invalid_arguments','The answer does not fit the native file-dialog encoding.',invalid_index=i)
        size+=len(middle)
        if size>1024*1024:
            U.fail('invalid_arguments','Encoded file-dialog answers exceed 1 MiB.')
        normalized.append(dict(result=result,filename=filename,filter_index=index))
        encoded.append(middle)
    return (dict(normalized[0],append=append,timeout=timeout) if single else
            dict(answers=normalized,append=append,timeout=timeout)),encoded


def queue_state(c):
    return getattr(c,'_file_dialog_queue','unknown')


def restore(c,before):
    c._file_dialog_queue,flag=before
    c._explicit_file_queue_reserved=flag


def run(scope,action,args,encoded):
    R,c=scope.S,scope.c
    single=action=='set_file_dialog_result'
    out=dict(ok=False,stage='validate',requested_count=len(encoded),prepared_count=0,
             failed_index=None,clear_confirmed=False,replaces_pending=False,
             preparation_uncertain=False,applies_to='next_dialog' if single else 'next_dialogs')
    if single:
        out.update(prepared=False,result=args['result'],filename=args['filename'],filter_index=args['filter_index'])
    before=(queue_state(c),reserved(c))
    possible=False
    try:
        for guid in (G.SET_FILE_DIALOG_RESULT, G.CLEAR_FILE_DIALOG_RESULT) if not args['append'] else (G.SET_FILE_DIALOG_RESULT,):
            if not R._guid_available(c,guid):
                U.fail('unsupported_platform_version','This platform cannot '+
                       ('clear pending file answers; use append=true.' if guid==G.CLEAR_FILE_DIALOG_RESULT else 'prepare a file-dialog answer.'))
        out['stage']='readiness'
        # This is a readiness command, not an attempt to answer an already
        # open native chooser (status 15).
        scope.active(required=False,raw=True)
        with explicit(reserve=True):
            if not args['append']:
                out['stage']='clear'
                count=scope.sent
                try:
                    reply=c.send_cmd(G.CLEAR_FILE_DIALOG_RESULT,None,kind='commit',middle=b'')
                    if not reply.get('ok'):
                        U.fail('file_dialog_reset_failed','The previous queue could not be cleared.')
                except Exception as exc:
                    possible=scope.unknown or scope.sent>count and not isinstance(exc,tc1c.OperationError)
                    if possible:
                        out['clear_confirmed']=out['replaces_pending']=None
                    else:
                        restore(c,before)
                    raise
                c._file_dialog_queue='clean'
                c._explicit_file_queue_reserved=False
                out['clear_confirmed']=out['replaces_pending']=True
            for i,middle in enumerate(encoded):
                out['stage']='set';out['failed_index']=i
                before=(queue_state(c),reserved(c));count=scope.sent
                try:
                    reply=c.send_cmd(G.SET_FILE_DIALOG_RESULT,None,kind='commit',middle=middle,pad=4)
                    if not reply.get('ok'):
                        U.fail('file_dialog_prepare_failed','The file-dialog answer was not confirmed.')
                except Exception as exc:
                    possible=scope.unknown or scope.sent>count and not isinstance(exc,tc1c.OperationError)
                    if not possible:restore(c,before)
                    raise
                c._file_dialog_queue='pending'
                c._explicit_file_queue_reserved=True
                out['prepared_count']+=1
        out.update(ok=True,stage='done',failed_index=None)
        if single:out['prepared']=True
    except Exception as exc:
        if possible:
            c._file_dialog_queue='pending'
            c._explicit_file_queue_reserved=True
            out['preparation_uncertain']=True
        out.update(U.result_error(exc))
    out['queue_state']='unknown' if out['preparation_uncertain'] else queue_state(c)
    return out
