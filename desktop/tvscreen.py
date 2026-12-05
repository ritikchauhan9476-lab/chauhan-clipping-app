"""TV screen setup: the video plays inside the green screen of a photo (a room with a TV, a gaming monitor, a cinema,
a billboard ...). The green screen is found in the photo by itself; only that one green area becomes the window for
the video (other green things in the photo - plants, a green wall light - stay), its edges are made soft and the green
glow on the edges is removed. The video is fitted into the screen (fill / fit / stretch), and can be made bigger or
smaller and moved. Works in the preview, Play and every export (Simple Edit, AI Clipping, Viral Clips, Auto Short)."""
import hashlib
import os
import tempfile

import numpy as np
from PIL import Image, ImageFilter, ImageEnhance

import engine as E

SETUP_DIR = os.path.join(E.BASE, "tv_setups")
CACHE = os.path.join(tempfile.gettempdir(), "chauhan_tv_cache")
FITS = ("Fill the screen", "Whole video (fit)", "Stretch")
VERSION = 3


def setups():
    """Built-in setups: [(name, path)]."""
    out = []
    try:
        for f in sorted(os.listdir(SETUP_DIR)):
            if f.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                out.append((os.path.splitext(f)[0], os.path.join(SETUP_DIR, f)))
    except OSError:
        pass
    return out


def resolve(bg):
    """'builtin:Name' or a file path -> a file path ('' when missing)."""
    bg = str(bg or "")
    if bg.startswith("builtin:"):
        name = bg[8:]
        for n, p in setups():
            if n == name:
                return p
        return ""
    return bg if os.path.isfile(bg) else ""


def greenness(a):
    """0..1: how much each pixel is 'screen green' (a: float RGB 0-1)."""
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    k = (g - np.maximum(r, b) - 0.10) / 0.22
    return np.clip(k, 0, 1) * (g > 0.30)


def screen_mask(a):
    """The biggest green area (the screen), with small specks inside it filled. Returns a bool mask."""
    k = greenness(a)
    m = (k > 0.5).astype(np.uint8)
    if not m.any():
        return None
    try:
        import cv2
        n, lab, stats, _ = cv2.connectedComponentsWithStats(m, 8)
        if n <= 1:
            return None
        big = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        comp = (lab == big).astype(np.uint8)
        comp = cv2.morphologyEx(comp, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
        # fill holes: everything not reachable from the border
        inv = (1 - comp).astype(np.uint8)
        h, w = inv.shape
        ff = inv.copy()
        mask = np.zeros((h + 2, w + 2), np.uint8)
        cv2.floodFill(ff, mask, (0, 0), 2)
        comp = np.where(ff == 1, 1, comp)
        return comp.astype(bool)
    except Exception:
        ys, xs = np.nonzero(m)
        out = np.zeros(m.shape, bool)
        out[ys.min():ys.max() + 1, xs.min():xs.max() + 1] = m[ys.min():ys.max() + 1, xs.min():xs.max() + 1] > 0
        return out


def _alpha(img):
    """RGBA of the setup: the screen is see-through, soft edges, no green fringe."""
    a = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
    comp = screen_mask(a)
    if comp is None:
        raise ValueError("no green screen was found in this picture")
    k = greenness(a)
    near = np.asarray(Image.fromarray((comp * 255).astype(np.uint8)).filter(ImageFilter.MaxFilter(7)),
                      dtype=np.float32) / 255.0
    hole = np.maximum(comp.astype(np.float32), np.clip(k * 1.6, 0, 1) * near)
    hole = np.asarray(Image.fromarray((hole * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(1.0)),
                      dtype=np.float32) / 255.0
    alpha = 1.0 - np.clip(hole, 0, 1)
    # green spill on the edge: green no higher than the other two colours
    edge = (near > 0) & (alpha > 0.02)
    g = a[..., 1]
    a[..., 1] = np.where(edge, np.minimum(g, np.maximum(a[..., 0], a[..., 2]) * 1.05), g)
    a = a * (alpha[..., None] > 0.01)
    rgba = np.dstack([a, alpha]) * 255
    ys, xs = np.nonzero(comp)
    box = (xs.min(), ys.min(), xs.max() + 1, ys.max() + 1)
    return Image.fromarray(np.clip(rgba, 0, 255).astype(np.uint8), "RGBA"), box


def prepare(bg, OW, OH):
    """The setup picture for an OW x OH frame: (png path with the see-through screen, screen box (x, y, w, h) px).
    Cached, so it is made once."""
    path = resolve(bg)
    if not path:
        raise FileNotFoundError("the TV setup picture was not found")
    key = hashlib.md5(f"{path}|{os.path.getmtime(path)}|{OW}x{OH}|{VERSION}".encode()).hexdigest()[:16]
    os.makedirs(CACHE, exist_ok=True)
    png = os.path.join(CACHE, key + ".png")
    meta = png + ".box"
    if os.path.isfile(png) and os.path.isfile(meta):
        try:
            box = tuple(int(v) for v in open(meta).read().split(","))
            return png, box
        except Exception:
            pass
    src = Image.open(path)
    src.load()
    rgba, (x0, y0, x1, y1) = _alpha(src)
    w, h = rgba.size
    # cover the frame, centred on the screen; if that would cut the screen, fit the picture and blur the rest
    k = max(OW / w, OH / h)
    cx, cy = (x0 + x1) / 2 * k, (y0 + y1) / 2 * k
    left = min(max(0.0, cx - OW / 2), w * k - OW)
    top = min(max(0.0, cy - OH / 2), h * k - OH)
    fits = x0 * k - left >= 0 and x1 * k - left <= OW and y0 * k - top >= 0 and y1 * k - top <= OH
    if fits:
        big = rgba.resize((max(OW, round(w * k)), max(OH, round(h * k))), Image.LANCZOS)
        canvas = big.crop((round(left), round(top), round(left) + OW, round(top) + OH))
        bx, by = x0 * k - round(left), y0 * k - round(top)
        bw, bh = (x1 - x0) * k, (y1 - y0) * k
    else:
        k2 = min(OW / w, OH / h)
        blur = src.convert("RGB").resize((max(OW, round(w * k)), max(OH, round(h * k))), Image.BILINEAR)
        blur = blur.crop((0, 0, OW, OH)).filter(ImageFilter.GaussianBlur(max(8, OW // 30)))
        blur = ImageEnhance.Brightness(blur).enhance(0.5).convert("RGBA")
        fg = rgba.resize((max(2, round(w * k2)), max(2, round(h * k2))), Image.LANCZOS)
        ox, oy = (OW - fg.width) // 2, (OH - fg.height) // 2
        # the fill is solid; only the screen of the picture is see-through
        canvas = blur.copy()
        canvas.paste(fg, (ox, oy))
        bx, by, bw, bh = ox + x0 * k2, oy + y0 * k2, (x1 - x0) * k2, (y1 - y0) * k2
    canvas.save(png)
    box = (int(round(bx)), int(round(by)), int(round(bw)), int(round(bh)))
    with open(meta, "w") as f:
        f.write(",".join(str(v) for v in box))
    return png, box


def video_box(s, box, OW, OH):
    """Where the video goes: the screen box, made bigger / smaller (tv_scale %) and moved (tv_x / tv_y % of the
    frame)."""
    x, y, w, h = box
    sc = max(0.2, float(s.get("tv_scale", 100.0)) / 100.0)
    bw, bh = max(16, E.ev(w * sc)), max(16, E.ev(h * sc))
    cx = x + w / 2 + float(s.get("tv_x", 0.0)) / 100.0 * OW
    cy = y + h / 2 + float(s.get("tv_y", 0.0)) / 100.0 * OH
    return int(round(cx - bw / 2)), int(round(cy - bh / 2)), bw, bh


def active(s):
    return bool(s.get("tv_on")) and bool(resolve(s.get("tv_bg")))


# ------------------------------------------------------------------ preview (PIL)
def compose_img(src, s, W, H):
    """Still preview: the (coloured, cropped) video picture inside the setup, W x H."""
    png, box = prepare(s["tv_bg"], W, H)
    bx, by, bw, bh = video_box(s, box, W, H)
    fit = s.get("tv_fit") or FITS[0]
    v = src.convert("RGB")
    if fit == FITS[2]:
        v = v.resize((bw, bh), Image.BILINEAR)
        pos = (bx, by)
    elif fit == FITS[1]:
        k = min(bw / v.width, bh / v.height)
        v = v.resize((max(1, round(v.width * k)), max(1, round(v.height * k))), Image.BILINEAR)
        pos = (bx + (bw - v.width) // 2, by + (bh - v.height) // 2)
    else:
        k = max(bw / v.width, bh / v.height)
        v = v.resize((max(bw, round(v.width * k)), max(bh, round(v.height * k))), Image.BILINEAR)
        l, t = (v.width - bw) // 2, (v.height - bh) // 2
        v = v.crop((l, t, l + bw, t + bh))
        pos = (bx, by)
    canvas = Image.new("RGB", (W, H), (0, 0, 0))
    canvas.paste(v, pos)
    canvas = canvas.convert("RGBA")
    canvas.alpha_composite(Image.open(png).convert("RGBA"))
    return canvas.convert("RGB")


# ------------------------------------------------------------------ export / Play (FFmpeg)
def filters(s, OW, OH, cur, newlab, add_input, fl, sw, sh):
    """Graph lines: the video (label cur, sw x sh) inside the setup. Returns the new label."""
    png, box = prepare(s["tv_bg"], OW, OH)
    bx, by, bw, bh = video_box(s, box, OW, OH)
    fit = s.get("tv_fit") or FITS[0]
    if fit == FITS[2]:
        chain = f"scale={bw}:{bh}:flags=lanczos"
    elif fit == FITS[1]:
        chain = (f"scale={bw}:{bh}:force_original_aspect_ratio=decrease:flags=lanczos,"
                 f"pad={bw}:{bh}:(ow-iw)/2:(oh-ih)/2:black")
    else:
        chain = f"scale={bw}:{bh}:force_original_aspect_ratio=increase:flags=lanczos,crop={bw}:{bh}"
    # the part of the video box inside the frame
    vx0, vy0 = max(0, bx), max(0, by)
    vx1, vy1 = min(OW, bx + bw), min(OH, by + bh)
    if vx1 - vx0 < 2 or vy1 - vy0 < 2:
        chain += f",crop=2:2:0:0"
        vx0, vy0, cw, chh = 0, 0, 2, 2
    else:
        cw, chh = (vx1 - vx0) // 2 * 2, (vy1 - vy0) // 2 * 2
        if (cw, chh) != (bw, bh):
            chain += f",crop={cw}:{chh}:{vx0 - bx}:{vy0 - by}"
    chain += f",setsar=1,pad={OW}:{OH}:{vx0}:{vy0}:black"
    lab = newlab()
    fl.append(f"{cur}{chain}{lab}")
    i = add_input(["-loop", "1", "-i", png])
    n = lab[2:-1]
    fl.append(f"[{i}:v:0]format=rgba[tvk{n}]")
    out = newlab()
    fl.append(f"{lab}[tvk{n}]overlay=0:0:shortest=1:format=auto,setsar=1{out}")
    return out
