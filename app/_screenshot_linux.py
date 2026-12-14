"""X11/XWayland window capture. Runs only in the bounded screenshot child process."""
import base64
import json
import os
import re
import sys
import time

from _client_process import is_linux_client_process
from _screenshots import CaptureError, validate_options
from _screenshot_image import MAX_PIXELS, html_region, transform, visible_html_region

MAX_WINDOWS = 2048
SETTLE_TIMEOUT = 2.5


def select_windows(windows, focus=None):
    """Choose one main window/dialog and its popup descendants, in stacking order."""
    visible = [w for w in windows if w['mapped'] and not w['hidden']]
    mains = [w for w in visible if not w['override']]
    by_id = {w['id']: w for w in visible}
    anchor = by_id.get(focus)
    seen = set()
    while anchor and anchor['override'] and anchor['id'] not in seen:
        seen.add(anchor['id'])
        anchor = by_id.get(anchor['transient'])
    if not anchor or anchor['override']:
        # A preview/dialog can be above its parent while another application has focus.
        parents = {w['transient'] for w in mains}
        leaves = [w for w in mains if w['id'] not in parents]
        if len(leaves) != 1:
            code = ('screenshot_window_minimized' if not mains and any(w['hidden'] for w in windows)
                    else 'screenshot_window_ambiguous' if mains else 'screenshot_window_unavailable')
            message = {
                'screenshot_window_minimized': 'The client window is minimized or hidden. Restore it before taking a screenshot.',
                'screenshot_window_ambiguous': 'Several client windows are open. Activate the required window and retry.',
                'screenshot_window_unavailable': 'No visible window for this client was found. Check its desktop session and the server DISPLAY/XAUTHORITY.',
            }[code]
            raise CaptureError(code, message)
        anchor = leaves[0]
    selected = [anchor]
    for w in visible:
        if not w['override'] or w['z'] < anchor['z']:
            continue
        owner = w['transient']
        visited = set()
        while owner in by_id and by_id[owner]['override'] and owner not in visited:
            visited.add(owner)
            owner = by_id[owner]['transient']
        # Some toolkit popups lack WM_TRANSIENT_FOR; only accept them with one main.
        if owner == anchor['id'] or (not owner and len(mains) == 1):
            selected.append(w)
    return sorted(selected, key=lambda w: w['z'])


def signature(windows):
    return [(w['id'], tuple(w['rect']), w['hidden'], w['mapped'], w['transient'], w['override'],
             w.get('visual'), w.get('depth'), w.get('title'), w.get('border', 0),
             w.get('parents', [])) for w in windows]


def almost_same(previous, current):
    """Allow only a tiny changing area such as a blinking caret."""
    from PIL import ImageChops
    if previous.size != current.size:
        return False
    box = ImageChops.difference(previous, current).getbbox()
    return box is None or (box[2] - box[0]) * (box[3] - box[1]) <= 64


class Desktop:
    def __init__(self, pid, *, geometry_only=False):
        from Xlib import X, display
        from Xlib.ext import res
        self.X, self.res, self.pid = X, res, pid
        try:
            self.d = display.Display()
        except Exception as exc:
            raise CaptureError('screenshot_desktop_unavailable', 'Cannot access the client desktop. Set DISPLAY and XAUTHORITY for its graphical session.') from exc
        self.root = self.d.screen().root
        if (not geometry_only and not self.d.has_extension('Composite')) or not self.d.has_extension('X-Resource'):
            raise CaptureError('screenshot_capture_unavailable', 'This display does not support identifying and capturing individual client windows.')
        v = self.d.composite_query_version() if not geometry_only else None
        r = self.d.res_query_version()
        if (v is not None and (v.major_version, v.minor_version) < (0, 2)) or (r.server_major, r.server_minor) < (1, 2):
            raise CaptureError('screenshot_capture_unavailable', 'The display extensions are too old for individual client window capture.')
        self.atoms = {}
        self.visuals = {v.visual_id: v for depth in self.d.screen().allowed_depths for v in depth.visuals}

    def prop(self, window, name):
        atom = self.atoms.setdefault(name, self.d.intern_atom(name))
        p = window.get_full_property(atom, self.X.AnyPropertyType)
        return None if p is None else p.value

    def window_info(self, window, attributes=None):
        a = attributes if attributes is not None else window.get_attributes()
        g = window.get_geometry()
        xy = self.root.translate_coords(window, 0, 0)
        return dict(id=window.id, rect=[xy.x, xy.y, g.width, g.height],
                    border=g.border_width, depth=g.depth, visual=a.visual,
                    mapped=a.map_state == self.X.IsViewable)

    def snapshot(self, *, all_windows=False, select=True):
        from Xlib.error import BadWindow
        found, scanned = [], 0
        # Recurse through window-manager frames, but not through a 1C window's controls.
        def walk(parent, depth=0, parents=()):
            nonlocal scanned
            if depth > 16:
                raise CaptureError('screenshot_window_unavailable', 'The desktop window hierarchy is too deep to inspect.')
            for w in parent.query_tree().children:
                scanned += 1
                if scanned > MAX_WINDOWS:
                    raise CaptureError('screenshot_window_unavailable', 'Too many desktop windows to identify the client reliably.')
                try:
                    ids = self.d.res_query_client_ids([dict(client=w.id, mask=self.res.LocalClientPIDMask)]).ids
                    ours = any(list(i.value) == [self.pid] for i in ids)
                    a = w.get_attributes()
                    if not ours:
                        if a.map_state == self.X.IsViewable:
                            walk(w, depth + 1, (self.window_info(w, a),) + parents)
                        continue
                    g = w.get_geometry()
                    if g.depth == 0 or (not all_windows and (g.width < 16 or g.height < 16)):
                        continue
                    xy = self.root.translate_coords(w, 0, 0)
                    wm = self.prop(w, 'WM_STATE')
                    states = self.prop(w, '_NET_WM_STATE')
                    hidden_atom = self.d.intern_atom('_NET_WM_STATE_HIDDEN')
                    transient = self.prop(w, 'WM_TRANSIENT_FOR')
                    title = self.prop(w, '_NET_WM_NAME')
                    if title is None: title = w.get_wm_name() or ''
                    if isinstance(title, bytes): title = title.decode('utf8', errors='replace')
                    found.append(dict(id=w.id, z=scanned, rect=[xy.x, xy.y, g.width, g.height],
                        depth=g.depth, visual=a.visual, override=bool(a.override_redirect),
                        mapped=a.map_state == self.X.IsViewable,
                        hidden=bool((wm is not None and len(wm) and wm[0] == 3)
                                    or (states is not None and hidden_atom in states)),
                        transient=int(transient[0]) if transient is not None and len(transient) else None,
                        title=str(title), border=g.border_width, parents=list(parents)))
                except BadWindow:
                    continue
        walk(self.root)
        focus = self.d.get_input_focus().focus
        focus_id = getattr(focus, 'id', None)
        by_id = {w['id'] for w in found}
        for _ in range(32):
            if focus_id in by_id or focus_id in (None, self.root.id): break
            try:
                focus = self.d.create_resource_object('window', focus_id).query_tree().parent
                focus_id = focus.id
            except BadWindow:
                focus_id = None
                break
        main_windows = [w for w in found if min(w['rect'][2:]) >= 16] if all_windows else found
        selected = select_windows(main_windows, focus_id) if select else []
        return (selected, found) if all_windows else selected

    def child_rectangles(self, anchor):
        root = self.d.create_resource_object('window', anchor)
        pending = list(root.query_tree().children)
        found, seen = [], 0
        while pending:
            seen += 1
            if seen > MAX_WINDOWS:
                raise CaptureError('html_screenshot_geometry_unavailable', 'Too many native controls to verify the HTML area.')
            child = pending.pop()
            attrs = child.get_attributes()
            if attrs.map_state != self.X.IsViewable:
                continue
            data = self.window_info(child, attrs)
            if data['depth'] > 0:
                found.append(outside_border(data))
            pending.extend(child.query_tree().children)
        return found

    def opaque_rectangle(self, data):
        if data['depth'] != 24 or data['parents'] or not self.d.has_extension('SHAPE'):
            return False
        w = self.d.create_resource_object('window', data['id'])
        shape = w.shape_query_extents()
        opacity = self.prop(w, '_NET_WM_WINDOW_OPACITY')
        return (not shape.bounding_shaped and not shape.clip_shaped
                and (opacity is None or list(opacity) == [0xffffffff]))


    def pixels(self, item):
        # A compositor may redirect only the outer window-manager frame. Capture
        # that ancestor's buffer, but read only the pixels belonging to our client.
        chain = self.capture_chain(item)
        for source in chain:
            x, y, width, height = item['rect']
            sx, sy, sw, sh = source['rect']
            if x < sx or y < sy or x + width > sx + sw or y + height > sy + sh:
                continue
            image = self.window_pixels(source, (x - sx, y - sy, width, height))
            if image is not None:
                self.capture_chain(item)
                return image
        raise CaptureError('screenshot_window_unavailable',
                           'The X11 server exposes no image buffer for the client window or its window-manager frames. '
                           'Check the desktop compositor or use desktop="isolated".')

    def capture_chain(self, item):
        window = self.d.create_resource_object('window', item['id'])
        ids = self.d.res_query_client_ids([dict(client=window.id, mask=self.res.LocalClientPIDMask)]).ids
        if not any(list(i.value) == [self.pid] for i in ids):
            raise CaptureError('screenshot_client_changed', 'The captured window no longer belongs to the connected client.')
        expected = [{k: item[k] for k in ('id', 'rect', 'border', 'depth', 'visual', 'mapped')},
                    *item['parents']]
        for entry in expected:
            if window.id == self.root.id or self.window_info(window) != entry or not entry['mapped']:
                raise CaptureError('screenshot_window_changed', 'The client window or its window-manager frame changed during capture. Retry the screenshot.')
            window = window.query_tree().parent
        if window.id != self.root.id:
            raise CaptureError('screenshot_window_changed', 'The client window changed parents during capture. Retry the screenshot.')
        return expected

    def window_pixels(self, item, region):
        from PIL import Image
        visual = self.visuals.get(item['visual'])
        if visual is None or (visual.red_mask, visual.green_mask, visual.blue_mask) != (0xff0000, 0xff00, 0xff):
            raise CaptureError('screenshot_pixel_format_unsupported', 'The client display pixel format is unsupported.')
        w = self.d.create_resource_object('window', item['id'])
        errors = []
        def unavailable(error, request):
            errors.append(error)
            return True
        pixmap = w.composite_name_window_pixmap(onerror=unavailable)
        self.d.sync()
        if errors:
            # NameWindowPixmap is asynchronous; no server pixmap exists on failure.
            pixmap.display.free_resource_id(pixmap.id)
            return None
        try:
            g = pixmap.get_geometry()
            border = item.get('border', 0)
            if [g.width, g.height] != [n + 2 * border for n in item['rect'][2:]]:
                raise CaptureError('screenshot_window_changed', 'The client window changed size during capture. Retry the screenshot.')
            x, y, width, height = region
            if width * height > MAX_PIXELS:
                raise CaptureError('screenshot_too_large', 'The client window is too large to capture.')
            fmt = next(f for f in self.d.display.info.pixmap_formats if f.depth == g.depth)
            if g.depth not in (24, 32) or fmt.bits_per_pixel not in (24, 32):
                raise CaptureError('screenshot_pixel_format_unsupported', 'The client display pixel format is unsupported.')
            r = pixmap.get_image(x + border, y + border, width, height, self.X.ZPixmap, 0xffffffff)
            stride = ((width * fmt.bits_per_pixel + fmt.scanline_pad - 1) // fmt.scanline_pad) * fmt.scanline_pad // 8
            little = self.d.display.info.image_byte_order == self.X.LSBFirst
            if g.depth == 32:
                im = Image.frombytes('RGBA', (width, height), r.data, 'raw', 'BGRA' if little else 'ARGB', stride)
                # XRender buffers contain premultiplied alpha.
                return Image.frombytes('RGBa', im.size, im.tobytes()).convert('RGBA')
            mode = ('BGRX' if little else 'XRGB') if fmt.bits_per_pixel == 32 else ('BGR' if little else 'RGB')
            return Image.frombytes('RGB', (width, height), r.data, 'raw', mode, stride)
        finally:
            pixmap.free()

    def render(self, windows):
        from PIL import Image
        left = min(w['rect'][0] for w in windows)
        top = min(w['rect'][1] for w in windows)
        width = max(w['rect'][0] + w['rect'][2] for w in windows) - left
        height = max(w['rect'][1] + w['rect'][3] for w in windows) - top
        if width * height > MAX_PIXELS:
            raise CaptureError('screenshot_too_large', 'The client windows cover too large an area to capture.')
        canvas = Image.new('RGB', (width, height), '#eeeeee')
        missing = []
        for i, w in enumerate(windows):
            try:
                im = self.pixels(w)
            except Exception as exc:
                if i == 0:
                    if isinstance(exc, CaptureError): raise
                    raise CaptureError('screenshot_window_unavailable', 'X11 could not read the client window image. The window or its window-manager frame may have changed during capture.') from exc
                missing.append(w['id'])
                continue
            canvas.paste(im, (w['rect'][0] - left, w['rect'][1] - top), im if im.mode == 'RGBA' else None)
        return canvas, missing


def outside_border(window):
    x, y, width, height = window['rect']
    b = window['border']
    return x-b, y-b, width+2*b, height+2*b


def capture_linux(request):
    import psutil
    validate_options(request['scale'], request['grid'], request['region'])
    if not os.environ.get('DISPLAY'):
        raise CaptureError('screenshot_desktop_unavailable', 'Set DISPLAY and XAUTHORITY for the client graphical session. Native Wayland capture is not supported.')
    if not re.fullmatch(r'(?:unix/?)?:\d+(?:\.\d+)?', os.environ['DISPLAY']):
        raise CaptureError('screenshot_desktop_unavailable', 'Use the local client DISPLAY (for example :0). Forwarded or remote X displays cannot identify the local client reliably.')
    try:
        process = psutil.Process(request['pid'])
        current = (process.is_running() and process.create_time() == request['created']
                   and is_linux_client_process(process))
    except psutil.Error as exc:
        raise CaptureError('screenshot_client_unavailable',
                           'The connected 1C process is no longer available or cannot be inspected.') from exc
    if not current:
        raise CaptureError('screenshot_client_changed', 'The connected 1C process changed before capture.')
    desktop = Desktop(process.pid)
    try:
        start = time.monotonic()
        # Protocol command completion can precede asynchronous GTK window creation.
        time.sleep(.15)
        proof = request.get('html_proof')
        if proof is not None:
            while time.monotonic() - start < SETTLE_TIMEOUT:
                desktop.d.grab_server()
                try:
                    windows, owned = desktop.snapshot(all_windows=True)
                    if windows[0]['id'] != proof['window']:
                        raise CaptureError('html_screenshot_target_unconfirmed', 'The addressed HTML window changed during capture.')
                    anchor = windows[0]
                    layers = [(rect, False) for rect in desktop.child_rectangles(proof['window'])]
                    layers.extend((outside_border(w), desktop.opaque_rectangle(w))
                                  for w in owned if w['id'] != anchor['id'] and w['mapped']
                                  and not w['hidden'] and w['z'] > anchor['z'])
                    canvas, _ = desktop.render([anchor])
                finally:
                    desktop.d.ungrab_server()
                    desktop.d.sync()
                if signature(desktop.snapshot()[:1]) != signature([anchor]):
                    raise CaptureError('screenshot_window_changed', 'The addressed HTML window changed during capture.')
                calibration = {}
                try:
                    region = html_region(canvas, proof, calibration=calibration)
                except CaptureError as exc:
                    if exc.code != 'html_screenshot_geometry_unavailable':
                        raise
                    time.sleep(.08)
                    continue
                region = visible_html_region(region, anchor['rect'][:2], layers)
                png, meta = transform(canvas, request['scale'], False, region)
                if calibration:
                    meta['html_calibration'] = calibration
                return dict(meta, ok=True, capture_complete=True, overlays=0, source='xcomposite',
                            title=windows[0]['title'], png=base64.b64encode(png).decode('ascii'))
            raise CaptureError('html_screenshot_geometry_unavailable', 'The HTML area could not be verified in this frame.')
        previous, previous_sig, stable_since = None, None, time.monotonic()
        while time.monotonic() - start < SETTLE_TIMEOUT:
            windows = desktop.snapshot()
            canvas, missing = desktop.render(windows)
            after = desktop.snapshot()
            sig = (signature(windows), missing)
            unchanged = signature(windows) == signature(after)
            if not unchanged or sig != previous_sig or previous is None or not almost_same(previous, canvas):
                stable_since = time.monotonic()
            elif time.monotonic() - stable_since >= .2:
                break
            previous, previous_sig = canvas, sig
            time.sleep(.08)
        else:
            raise CaptureError('screenshot_window_changing', 'The client window is still changing. Wait for the current operation to finish and retry.')
        if process.create_time() != request['created'] or not process.is_running():
            raise CaptureError('screenshot_client_changed', 'The connected 1C process changed during capture.')
        png, meta = transform(canvas, request['scale'], request['grid'], request['region'])
        # Check again after PNG encoding; do not return a newly hidden or replaced window.
        if signature(desktop.snapshot()) != signature(windows):
            raise CaptureError('screenshot_window_changed', 'The client window changed during capture. Retry the screenshot.')
        meta.update(ok=True, title=windows[0]['title'], overlays=len(windows)-1,
                    source='xcomposite', capture_complete=not missing)
        if missing:
            meta.update(warning='Some popup windows could not be captured. The image is incomplete.', missing_windows=missing)
        return dict(meta, png=base64.b64encode(png).decode('ascii'))
    finally:
        desktop.d.close()


if __name__ == '__main__':
    try:
        result = capture_linux(json.loads(sys.argv[1]))
    except CaptureError as exc:
        result = dict(ok=False, code=exc.code, error=str(exc))
    except ImportError:
        result = dict(ok=False, code='screenshot_dependency_unavailable', error='Install the project dependencies, including python-xlib and Pillow.')
    except Exception:
        result = dict(ok=False, code='screenshot_failed', error='Linux could not complete screenshot capture.')
    print(json.dumps(result, ensure_ascii=True))
