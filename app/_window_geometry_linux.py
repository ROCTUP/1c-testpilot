"""X11 main-window geometry, using X-Resource rather than title matching."""
import ctypes
from contextlib import contextmanager
import os
import re

from _screenshots import CaptureError
from _html_desktop import _X11_DISPLAY
from _window_geometry import Native


class XTextProperty(ctypes.Structure):
    _fields_ = [('value', ctypes.c_void_p), ('encoding', ctypes.c_ulong),
                ('format', ctypes.c_int), ('nitems', ctypes.c_ulong)]


@contextmanager
def title_display():
    """libX11 decodes WM_NAME, including legacy COMPOUND_TEXT titles."""
    x11 = ctypes.CDLL('libX11.so.6')
    display_type = ctypes.c_void_p
    strings_type = ctypes.POINTER(ctypes.c_char_p)
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = display_type
    x11.XCloseDisplay.argtypes = [display_type]
    x11.XGetWMName.argtypes = [display_type, ctypes.c_ulong, ctypes.POINTER(XTextProperty)]
    x11.XGetWMName.restype = ctypes.c_int
    x11.Xutf8TextPropertyToTextList.argtypes = [display_type, ctypes.POINTER(XTextProperty),
                                               ctypes.POINTER(strings_type), ctypes.POINTER(ctypes.c_int)]
    x11.Xutf8TextPropertyToTextList.restype = ctypes.c_int
    x11.XFreeStringList.argtypes = [strings_type]
    x11.XFreeStringList.restype = None
    x11.XFree.argtypes = [ctypes.c_void_p]
    display = x11.XOpenDisplay(None)
    if not display:
        raise CaptureError('window_geometry_unavailable', 'Could not open the local X11 display to read the window title.')
    try:
        yield x11, display, strings_type
    finally:
        x11.XCloseDisplay(display)


class Linux(Native):
    title_match_flags = re.IGNORECASE

    def __init__(self,req):
        super().__init__(req)
        if not _X11_DISPLAY.fullmatch(os.environ.get('DISPLAY','')):
            raise CaptureError('window_geometry_unavailable','Use the local client X11 display.')
        from Xlib import X
        from _screenshot_linux import Desktop
        self.X=X
        self.d=Desktop(req['pid'],geometry_only=True)
        try:
            _,rows=self.d.snapshot(all_windows=True,select=False)
            mains=self.candidates(rows)
            if len(mains)!=1:
                raise CaptureError('window_geometry_ambiguous' if mains else 'window_geometry_unavailable',
                                   'Expected exactly one visible native main window.')
            self.w=mains[0]
            self.screen=[self.d.d.screen().width_in_pixels,self.d.d.screen().height_in_pixels]
            self.supported=self.states(self.d.root,'_NET_SUPPORTED')
            wm=self.d.prop(self.d.root,'_NET_SUPPORTING_WM_CHECK')
            self.wm=False
            if wm is not None and len(wm)==1:
                support=self.d.d.create_resource_object('window',int(wm[0]))
                repeat=self.d.prop(support,'_NET_SUPPORTING_WM_CHECK')
                self.wm=repeat is not None and list(repeat)==list(wm)
            self.maxflags={self.atom('_NET_WM_STATE_MAXIMIZED_HORZ'),self.atom('_NET_WM_STATE_MAXIMIZED_VERT')}
            self.identity=[req['pid'],req['created'],os.environ['DISPLAY'],self.w.id]
            restore=req.get('restore')
            if restore and restore.get('identity')==self.identity and not self.wm and req['isolated']:
                if self.rect()==restore.get('filled'):
                    self.restore=restore
        except BaseException:
            self.close()
            raise

    def close(self):
        self.d.d.close()

    def title(self):
        with title_display() as (x11, display, strings_type):
            name, strings, count = XTextProperty(), strings_type(), ctypes.c_int()
            if not x11.XGetWMName(display, self.w.id, ctypes.byref(name)):
                return None
            try:
                status = x11.Xutf8TextPropertyToTextList(display, ctypes.byref(name),
                                                        ctypes.byref(strings), ctypes.byref(count))
                if status < 0 or count.value < 1 or not strings or strings[0] is None:
                    return None
                return strings[0].decode('utf-8')
            finally:
                if strings:
                    x11.XFreeStringList(strings)
                if name.value:
                    x11.XFree(name.value)

    def candidates(self,rows):
        mains=[]
        for row in rows:
            if (row['mapped'] and not row['hidden'] and not row['override']
                    and not row['transient'] and min(row['rect'][2:])>=80 and row['title']):
                window=self.d.d.create_resource_object('window',row['id'])
                kinds=self.states(window,'_NET_WM_WINDOW_TYPE')
                if not kinds or self.atom('_NET_WM_WINDOW_TYPE_NORMAL') in kinds:
                    mains.append(window)
        return mains

    def atom(self,name):
        return self.d.d.intern_atom(name)

    def states(self,w,name):
        value=self.d.prop(w,name)
        return set(map(int,value)) if value is not None else set()

    def rect(self):
        return self.d.window_info(self.w)['rect']

    def read(self,block=False):
        self.check()
        w=self.w
        ids=self.d.d.res_query_client_ids([dict(client=w.id,mask=self.d.res.LocalClientPIDMask)]).ids
        if not any(list(i.value)==[self.req['pid']] for i in ids):
            raise CaptureError('window_geometry_unavailable','The native main window changed.')
        attrs=w.get_attributes()
        states=self.states(w,'_NET_WM_STATE')
        if attrs.map_state!=self.X.IsViewable or attrs.override_redirect or self.states(w,'WM_TRANSIENT_FOR'):
            raise CaptureError('window_geometry_blocked','The main window is not visible.')
        _,rows=self.d.snapshot(all_windows=True,select=False)
        if [item.id for item in self.candidates(rows)]!=[w.id]:
            raise CaptureError('window_geometry_ambiguous','The native main-window selection changed.')
        if block:
            # 1C's native secondary/modal windows may be active even when the
            # main toplevel is still visible.
            if any(r['id']!=w.id and r['mapped'] and not r['hidden'] and not r['override']
                   and r['transient'] and min(r['rect'][2:])>=16 for r in rows):
                raise CaptureError('window_geometry_blocked','The main window is blocked by another client window.')
        rect=self.rect()
        if self.atom('_NET_WM_STATE_FULLSCREEN') in states:
            state='fullscreen'
        elif self.maxflags<=states:
            state='maximized'
        elif self.maxflags&states:
            state='partially_maximized'
        elif not self.wm and self.req['isolated'] and rect==[0,0,*self.screen]:
            state='filled'
        else:
            state='normal'
            self.restore=None
        return dict(x=rect[0],y=rect[1],width=rect[2],height=rect[3],client_width=rect[2],client_height=rect[3],
                    state=state,screen_resolution=self.screen,screen_resolution_configurable=self.req['isolated'])

    def message(self,name,data):
        from Xlib import protocol
        ev=protocol.event.ClientMessage(window=self.w,client_type=self.atom(name),data=(32,data))
        self.d.root.send_event(ev,event_mask=self.X.SubstructureRedirectMask|self.X.SubstructureNotifyMask)
        self.d.d.sync()

    def max_state(self,enabled):
        if not {self.atom('_NET_WM_STATE'),*self.maxflags}<=self.supported:
            raise CaptureError('window_geometry_unsupported','The window manager does not support maximize/restore.')
        self.send(lambda:self.message('_NET_WM_STATE',[int(enabled),*sorted(self.maxflags),1,0]))

    def configure(self,**kw):
        def change():
            self.w.configure(**kw)
            self.d.d.sync()
        self.send(change)

    def change(self,op):
        before=self.before
        state=before['state']
        if op=='resize':
            size=self.req['size']
            pred=lambda v:v['state'] in ('normal','filled') and [v['width'],v['height']]==size
            if pred(before):return self.result(before,True)
            if self.wm and state=='maximized':
                self.max_state(False)
                actual,ok=self.settled(lambda v:v['state']=='normal')
                if not ok:return self.result(actual,False)
            if self.wm and self.atom('_NET_MOVERESIZE_WINDOW') in self.supported:
                self.send(lambda:self.message('_NET_MOVERESIZE_WINDOW',[self.X.StaticGravity|(1<<10)|(1<<11)|(1<<12),0,0,*size]))
            else:self.configure(width=size[0],height=size[1])
            self.restore=None
            actual,ok=self.settled(pred)
            return self.result(actual,ok)
        if self.wm:
            pred=lambda v:v['state']==('maximized' if op=='maximize' else 'normal')
            if pred(before):return self.result(before,True)
            self.max_state(op=='maximize')
            actual,ok=self.settled(pred)
            return self.result(actual,ok)
        if op=='restore' and state=='normal':
            return self.result(before,True)
        if not self.req['isolated']:
            raise CaptureError('window_geometry_unsupported','Maximize/restore requires an EWMH window manager or an owned Xvfb desktop.')
        if op=='maximize':
            if state=='filled':return self.result(before,True)
            restore=dict(identity=self.identity,rect=self.rect(),filled=[0,0,*self.screen])
            self.configure(x=0,y=0,width=self.screen[0],height=self.screen[1])
            actual,ok=self.settled(lambda v:v['state']=='filled')
            self.restore=restore if ok else None
        else:
            if self.restore is None:
                raise CaptureError('window_restore_unavailable','No confirmed previous window size is available.')
            x,y,w,h=self.restore['rect']
            self.configure(x=x,y=y,width=w,height=h)
            actual,ok=self.settled(lambda v:[v[k] for k in ('x','y','width','height')]==[x,y,w,h])
            self.restore=None
        return self.result(actual,ok)
