"""Physical-pixel Win32 geometry on the helper's existing desktop."""
import ctypes
from ctypes import wintypes
import win32api
import win32con as C
import win32gui as gui
import win32process

from _screenshots import CaptureError
from _window_geometry import Native


class Windows(Native):
    def __init__(self, req):
        super().__init__(req)
        self.u=ctypes.WinDLL('user32',use_last_error=True)
        self.u.SetProcessDpiAwarenessContext.argtypes=[wintypes.HANDLE]
        self.u.SetProcessDpiAwarenessContext.restype=wintypes.BOOL
        self.u.SetProcessDpiAwarenessContext(wintypes.HANDLE(-4))
        self.u.ShowWindowAsync.argtypes=[wintypes.HWND,ctypes.c_int]
        self.u.ShowWindowAsync.restype=wintypes.BOOL
        self.u.GetDpiForWindow.argtypes=[wintypes.HWND]
        self.u.GetDpiForWindow.restype=wintypes.UINT
        mains=self.candidates()
        if len(mains)!=1:
            raise CaptureError('window_geometry_ambiguous' if mains else 'window_geometry_unavailable',
                               'Expected exactly one visible native main window.')
        self.hwnd,self.thread=mains[0]

    def candidates(self):
        mains=[]
        def collect(hwnd,_):
            tid,pid=win32process.GetWindowThreadProcessId(hwnd)
            if pid!=self.req['pid'] or not gui.IsWindowVisible(hwnd) or gui.GetWindow(hwnd,C.GW_OWNER):
                return
            style=gui.GetWindowLong(hwnd,C.GWL_STYLE)
            if (style&C.WS_CAPTION==C.WS_CAPTION and style&C.WS_THICKFRAME
                    and not gui.GetWindowLong(hwnd,C.GWL_EXSTYLE)&C.WS_EX_TOOLWINDOW):
                mains.append((hwnd,tid))
        gui.EnumWindows(collect,None)
        return mains

    def close(self):
        pass

    def title(self):
        return gui.GetWindowText(self.hwnd) or None

    def read(self,block=False):
        self.check()
        h=self.hwnd
        if self.candidates()!=[(h,self.thread)]:
            raise CaptureError('window_geometry_ambiguous','The native main-window selection changed.')
        if (not gui.IsWindow(h) or tuple(win32process.GetWindowThreadProcessId(h))!=(self.thread,self.req['pid'])
                or not gui.IsWindowVisible(h) or gui.GetWindow(h,C.GW_OWNER)):
            raise CaptureError('window_geometry_unavailable','The native main window changed.')
        icon=gui.IsIconic(h)
        if block:
            if icon or not gui.IsWindowEnabled(h):
                raise CaptureError('window_geometry_blocked','The main window is minimized or blocked by a dialog.')
        x,y,r,b=gui.GetWindowRect(h)
        _,_,cw,ch=gui.GetClientRect(h)
        state='minimized' if icon else 'maximized' if gui.GetWindowPlacement(h)[1]==C.SW_SHOWMAXIMIZED else 'normal'
        monitor=win32api.GetMonitorInfo(win32api.MonitorFromWindow(h,C.MONITOR_DEFAULTTONEAREST))
        mx,my,mr,mb=monitor['Monitor']
        return dict(x=x,y=y,width=r-x,height=b-y,client_width=cw,client_height=ch,state=state,
                    screen_resolution=[mr-mx,mb-my],screen_resolution_configurable=False,
                    dpi=self.u.GetDpiForWindow(h))

    def change(self,op):
        before=self.before
        if op=='maximize':
            desired=lambda v:v['state']=='maximized'
        elif op=='restore':
            desired=lambda v:v['state']=='normal'
        else:
            desired=lambda v:v['state']=='normal' and [v['width'],v['height']]==self.req['size']
        if desired(before):
            return self.result(before,True)
        if op=='resize':
            if before['state']=='maximized':
                self.send(lambda:self.u.ShowWindowAsync(self.hwnd,C.SW_RESTORE))
                actual,ok=self.settled(lambda v:v['state']=='normal')
                if not ok:return self.result(actual,False)
            self.send(lambda:gui.SetWindowPos(self.hwnd,0,0,0,*self.req['size'],
                      C.SWP_NOZORDER|C.SWP_NOACTIVATE|C.SWP_NOMOVE|C.SWP_ASYNCWINDOWPOS))
        else:
            self.send(lambda:self.u.ShowWindowAsync(self.hwnd,C.SW_MAXIMIZE if op=='maximize' else C.SW_RESTORE))
        actual,ok=self.settled(desired)
        # An unchanged rect is not a proven constraint. A changed size equal
        # to the system's maximum tracking dimension is evidence of clamping.
        constrained=False
        if op=='resize' and not ok:
            for name,i,metric in (('width',0,59),('height',1,60)):
                if actual[name]!=before[name] and actual[name]==win32api.GetSystemMetrics(metric)<self.req['size'][i]:
                    constrained=True
        return self.result(actual,ok,constrained=constrained)
