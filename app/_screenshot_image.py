"""Shared image scaling, region and grid rendering."""
import io
from _screenshots import CaptureError, MAX_PNG_BYTES

MAX_PIXELS = 24_000_000


def _mask(image, rgb):
    from PIL import Image, ImageChops
    r, g, b = ImageChops.difference(image, Image.new('RGB', image.size, tuple(rgb))).split()
    return ImageChops.lighter(r, ImageChops.lighter(g, b)).point(lambda n: 255 if n == 0 else 0)


def _visual_error():
    return CaptureError('html_screenshot_geometry_unavailable',
                        'The HTML area could not be verified in this frame. Make the field or element fully visible and retry.')


def html_region(image, proof, *, calibration=None):
    """Use only witnesses painted in the original frame, then exclude their pixels."""
    from PIL import Image, ImageChops

    image = image.convert('RGB')
    strips = {}
    for edge, color in zip(('top', 'right', 'bottom', 'left'), proof['edges']):
        mask = _mask(image, color)
        box = mask.getbbox()
        if box:
            w, h = box[2]-box[0], box[3]-box[1]
            short, long = (h, w) if edge in ('top', 'bottom') else (w, h)
            if short > max(1, round(proof['dpr'])) + 1 or long < 8 or mask.histogram()[255] != w*h:
                raise _visual_error()
            strips[edge] = box
    horizontal = [strips[k] for k in ('top', 'bottom') if k in strips]
    vertical = [strips[k] for k in ('left', 'right') if k in strips]
    if not horizontal or not vertical:
        raise _visual_error()
    outer = [min(b[0] for b in strips.values()), min(b[1] for b in strips.values()),
             max(b[2] for b in strips.values()), max(b[3] for b in strips.values())]
    if (any(b[0] > outer[0] + 2 or b[2] < outer[2] - 2 for b in horizontal)
            or any(b[1] > outer[1] + 2 or b[3] < outer[3] - 2 for b in vertical)):
        raise _visual_error()
    l, t, r, b = outer
    width, height = proof['viewport']
    scale = proof['dpr']
    if r-l > width*scale + 2 or b-t > height*scale + 2:
        raise _visual_error()
    for i, edge in enumerate(('left', 'top', 'right', 'bottom')):
        if edge in strips:
            edge_box = strips[edge]
            if edge_box[i] != outer[i]:
                raise _visual_error()
    viewport = [strips.get('left', (0, 0, l, 0))[2], strips.get('top', (0, 0, 0, t))[3],
                strips.get('right', (r, 0, 0, 0))[0], strips.get('bottom', (0, b, 0, 0))[1]]
    if 'outline' not in proof:
        box = viewport
    else:
        mask = _mask(image, proof['outline'])
        bounds = mask.getbbox()
        if bounds is None:
            raise _visual_error()
        ring = mask.crop(bounds)
        rw, rh = ring.size
        row = ring.crop((0, rh//2, rw, rh//2+1)).tobytes()
        col = ring.crop((rw//2, 0, rw//2+1, rh)).tobytes()
        left, right = len(row)-len(row.lstrip(b'\xff')), len(row)-len(row.rstrip(b'\xff'))
        top, bottom = len(col)-len(col.lstrip(b'\xff')), len(col)-len(col.rstrip(b'\xff'))
        if (not (left or right) or not (top or bottom) or left+right >= rw or top+bottom >= rh
                or max(left, right, top, bottom) > max(2, round(scale*2)) + 1):
            raise _visual_error()
        ring_expected = Image.new('L', (rw, rh), 255)
        ring_expected.paste(0, (left, top, rw-right, rh-bottom))
        if ImageChops.difference(ring, ring_expected).getbbox():
            raise _visual_error()
        element_box = [bounds[0]+left, bounds[1]+top, bounds[2]-right, bounds[3]-bottom]
        ew, eh = proof['element']
        if (element_box[2]-element_box[0] > ew*scale+2 or element_box[3]-element_box[1] > eh*scale+2):
            raise _visual_error()
        box = [max(element_box[0], viewport[0]), max(element_box[1], viewport[1]),
               min(element_box[2], viewport[2]), min(element_box[3], viewport[3])]
    x, y, x2, y2 = box
    if x2 <= x or y2 <= y:
        raise CaptureError('target_hidden', 'The HTML area is outside the visible viewport.')
    if (calibration is not None and len(strips) == 4
            and abs(r-l-width*scale) <= 2 and abs(b-t-height*scale) <= 2):
        calibration.update(origin=[l, t], scale=[(r-l)/width, (b-t)/height], viewport=[width, height])
    return [x, y, x2-x, y2-y]


def visible_html_region(region, origin, occluders):
    """Keep a single rectangular remainder when a verified opaque layer clips an edge."""
    from PIL import Image

    dx, dy = origin
    left, top, width, height = region
    x1, y1 = left + dx, top + dy
    known, unknown = [], []
    for (x, y, w, h), opaque in occluders:
        l, t, r, b = max(x-x1, 0), max(y-y1, 0), min(x+w-x1, width), min(y+h-y1, height)
        if l < r and t < b:
            (known if opaque else unknown).append((l, t, r, b))
    bounds = (0, 0, width, height)
    if known:
        uncovered = Image.new('L', (width, height), 255)
        for covered in known:
            uncovered.paste(0, covered)
        bounds = uncovered.getbbox()
        if bounds is None:
            raise CaptureError('target_hidden', 'Native windows cover the HTML area completely.')
        l, t, r, b = bounds
        if uncovered.histogram()[255] != (r-l)*(b-t):
            raise _visual_error()
    l, t, r, b = bounds
    if any(max(l, x) < min(r, x2) and max(t, y) < min(b, y2) for x, y, x2, y2 in unknown):
        raise _visual_error()
    return [left+l, top+t, r-l, b-t]


def transform(image, scale, grid, region):
    from PIL import Image, ImageDraw, ImageFont
    original = image.size
    x, y, w, h = region or [0, 0, *original]
    if x + w > original[0] or y + h > original[1]:
        raise CaptureError('invalid_screenshot_region', 'region extends beyond the screenshot. Use its original_width and original_height.')
    image = image.crop((x, y, x + w, y + h))
    image = image.resize((max(1, w * scale // 100), max(1, h * scale // 100)), Image.Resampling.LANCZOS)
    if grid:
        draw = ImageDraw.Draw(image)
        font_size = max(8, 11 + int(11 * (max(image.size) - 1000) / 2000))
        try:
            font = ImageFont.truetype('arial.ttf', font_size)
        except OSError:
            font = ImageFont.load_default()
        labels = []
        for coord in range((x // 100 + 1) * 100, x + w, 100):
            px = (coord - x) * image.width // w
            draw.line((px, 0, px, image.height), fill='#ff5050')
            labels.append((px + 2, 2, str(coord)))
        for coord in range((y // 100 + 1) * 100, y + h, 100):
            py = (coord - y) * image.height // h
            draw.line((0, py, image.width, py), fill='#ff5050')
            labels.append((2, py + 2, str(coord)))
        # Paint labels last so grid lines cannot cross their opaque backgrounds.
        for left, top, label in labels:
            bounds = draw.textbbox((0, 0), label, font=font)
            label_width, label_height = bounds[2] - bounds[0], bounds[3] - bounds[1]
            left = max(0, min(left, image.width - label_width - 4))
            top = max(0, min(top, image.height - label_height - 4))
            draw.rectangle((left, top, left + label_width + 3, top + label_height + 3), fill='black')
            draw.text((left + 2 - bounds[0], top + 2 - bounds[1]), label, fill='#ffff64', font=font)
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    png = buffer.getvalue()
    if len(png) > MAX_PNG_BYTES:
        raise CaptureError('screenshot_too_large', 'The image is too large. Reduce scale or request a smaller region.')
    return png, dict(width=image.width, height=image.height, original_width=original[0],
                     original_height=original[1], region=[x, y, w, h], scale=scale, grid=grid)

