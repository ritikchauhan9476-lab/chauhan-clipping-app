"""Scenes of a movie: where the picture changes to a new shot (a hard cut in the movie).

Used by two switches (Scenes tab, Simple Edit / AI Clipping / Viral Clips, and the Auto Short panel):
  * Fade transition at every scene change - the picture dips to black (or white) and comes back; the sound is never
    touched. Short scenes (2-3 s flashes) get no transition.
  * Position of every scene - each scene can be moved left / right in the frame (for example the speaker on the left
    in one shot and on the right in the next one, both in a 9:16 crop).

Finding the scenes needs the whole range decoded once (small picture, fast decoding, several pieces at once); what was
found is kept on disk, so a range is never scanned twice."""
import bisect
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading

import engine as E

CACHE = os.path.join(tempfile.gettempdir(), "chauhan_scene_cache")
SENS = {"Low (only big changes)": 0.45, "Normal": 0.30, "High (every small change)": 0.20}
TYPES = ("Fade through black", "Fade through white")
MIN_GAP = 0.40                  # two cuts closer than this are one cut (flash frames)
_locks = {}
_glock = threading.Lock()
_mem = {}


def threshold(s):
    return SENS.get(str(s.get("scene_sens", "Normal")), 0.30)


def _key(movie, thr):
    try:
        st = os.stat(movie)
        tag = f"{os.path.abspath(movie)}|{st.st_size}|{int(st.st_mtime)}|{thr:.2f}"
    except OSError:
        tag = f"{movie}|{thr:.2f}"
    return hashlib.md5(tag.encode("utf-8", "ignore")).hexdigest()[:20]


def _load(movie, thr):
    k = _key(movie, thr)
    if k in _mem:
        return _mem[k]
    d = {"spans": [], "cuts": []}
    try:
        with open(os.path.join(CACHE, k + ".json"), encoding="utf-8") as f:
            j = json.load(f)
        d = {"spans": [list(map(float, x)) for x in j.get("spans", [])], "cuts": sorted(map(float, j.get("cuts", [])))}
    except Exception:
        pass
    _mem[k] = d
    return d


def _save(movie, thr, d):
    k = _key(movie, thr)
    _mem[k] = d
    try:
        os.makedirs(CACHE, exist_ok=True)
        tmp = os.path.join(CACHE, k + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f)
        os.replace(tmp, os.path.join(CACHE, k + ".json"))
    except OSError:
        pass


def _merge_spans(spans):
    out = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1] + 0.05:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _missing(spans, a, b):
    """Parts of [a, b] not scanned yet."""
    out, cur = [], a
    for x, y in _merge_spans(spans):
        if y <= cur or x >= b:
            continue
        if x > cur + 0.05:
            out.append([cur, x])
        cur = max(cur, y)
    if b > cur + 0.05:
        out.append([cur, b])
    return out


def _clean(cuts):
    out = []
    for t in sorted(cuts):
        if not out or t - out[-1] >= MIN_GAP:
            out.append(round(t, 3))
    return out


def _scan(movie, a, b, thr, hw, stop=None):
    """Cut times (movie time) inside [a, b] - one ffmpeg run."""
    cmd = ["ffmpeg", "-nostdin", "-v", "info", "-hide_banner"]
    if hw:
        cmd += ["-hwaccel", "auto"]
    cmd += ["-skip_loop_filter", "all", "-flags2", "fast", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", movie,
            "-an", "-sn", "-dn", "-vf",
            f"scale=160:-2:flags=fast_bilinear,select='gt(scene\\,{thr:.2f})',showinfo", "-f", "null", "-"]
    p = subprocess.Popen(cmd, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, creationflags=E.NOWIN)
    cuts = []
    for line in p.stderr:
        if stop and stop():
            p.kill()
            break
        m = re.search(rb"Parsed_showinfo.*?pts_time:\s*([0-9.]+)", line)
        if m:
            t = a + float(m.group(1))
            if a + 0.05 < t < b - 0.02:
                cuts.append(t)
    p.wait()
    return p.returncode == 0, cuts


def _lock(movie):
    with _glock:
        return _locks.setdefault(os.path.abspath(movie), threading.Lock())


def ensure(movie, a, b, thr=0.30, log=None, progress=None, stop=None):
    """Makes sure the scenes of [a, b] are known (scans only what is missing). Returns every known cut in [a, b]."""
    a, b = max(0.0, float(a)), float(b)
    with _lock(movie):
        d = _load(movie, thr)
        todo = _missing(d["spans"], a, b)
        total = sum(y - x for x, y in todo)
        if total > 0.05:
            if log and total > 20:
                log(f"Finding the scenes of {total / 60:.1f} min of the movie (once) ...")
            # several pieces at the same time (a long range takes a while on one core)
            n = max(1, min(4, (os.cpu_count() or 2) // 2, int(total // 30) or 1))
            pieces = []
            for x, y in todo:
                k = max(1, round(n * (y - x) / total))
                step = (y - x) / k
                pieces += [[x + i * step, min(y, x + (i + 1) * step + 0.5)] for i in range(k)]
            res, done = {}, [0.0]
            sem = threading.Semaphore(n)

            def work(i, x, y):
                with sem:
                    if stop and stop():
                        return
                    ok, cuts = _scan(movie, x, y, thr, True, stop)
                    if not ok and not (stop and stop()):
                        ok, cuts = _scan(movie, x, y, thr, False, stop)
                    res[i] = (ok, cuts)
                    done[0] += y - x
                    if progress:
                        try:
                            progress(min(1.0, done[0] / total))
                        except Exception:
                            pass
            th = [threading.Thread(target=work, args=(i, x, y), daemon=True) for i, (x, y) in enumerate(pieces)]
            for t in th:
                t.start()
            for t in th:
                t.join()
            if stop and stop():
                return known(movie, a, b, thr)
            new = list(d["cuts"])
            spans = list(d["spans"])
            for i, (x, y) in enumerate(pieces):
                ok, cuts = res.get(i, (False, []))
                if ok:
                    new += cuts
                    spans.append([x, y])
            d = {"spans": _merge_spans(spans), "cuts": _clean(new)}
            _save(movie, thr, d)
        return [t for t in d["cuts"] if a < t < b]


def known(movie, a, b, thr=0.30):
    """Cuts already found in [a, b] (no scanning: the player and the still picture use this)."""
    if not movie:
        return []
    d = _load(movie, thr)
    return [t for t in d["cuts"] if a < t < b]


def scanned(movie, a, b, thr=0.30):
    """True when all of [a, b] was scanned."""
    return not _missing(_load(movie, thr)["spans"], float(a), float(b))


def all_cuts(movie, thr=0.30):
    return list(_load(movie, thr)["cuts"])


# ------------------------------------------------------------------ the scene at a time, its position
def movie_key(movie):
    return os.path.normcase(os.path.abspath(movie)) if movie else ""


def scene_start(cuts, t):
    """Start of the scene that shows at movie time t (0.0 for the first scene)."""
    i = bisect.bisect_right(cuts, t + 1e-4) - 1
    return cuts[i] if i >= 0 else 0.0


def scene_bounds(cuts, t, dur):
    i = bisect.bisect_right(cuts, t + 1e-4) - 1
    a = cuts[i] if i >= 0 else 0.0
    b = cuts[i + 1] if i + 1 < len(cuts) else dur
    return a, b, i + 1          # index 0 = first scene


def tkey(t):
    return f"{float(t):.2f}"


def positions(s, movie):
    """{scene start key: left-right %} of this movie."""
    sx = s.get("scene_x") or {}
    return sx.get(movie_key(movie)) or {}


def x_for(s, movie, cuts, t):
    """Left-right % of the scene at movie time t (the main 'Move left-right' when the scene was not moved)."""
    pos = positions(s, movie)
    v = pos.get(tkey(scene_start(cuts, t)))
    return float(s.get("crop_x", 50)) if v is None else float(v)


def x_at(s, movie, t):
    """For the still picture: the left-right % at movie time t, or None when per-scene position is off."""
    if not s.get("scene_on") or not positions(s, movie):
        return None
    thr = threshold(s)
    cuts = known(movie, t - 3600 * 6, t + 3600 * 6, thr)
    return x_for(s, movie, cuts, t)


# ------------------------------------------------------------------ the clip's timeline
def clip_timeline(cuts, start, dur, pieces=None):
    """Scene changes as the viewer sees them in one exported clip.
    Returns (changes, segs): changes = clip times where a new scene starts (cuts inside a piece, and joins of two
    pieces from different scenes); segs = [(clip_t0, movie time inside that scene)] for every stretch of one scene."""
    changes, segs = [], []
    if not pieces:
        pieces = [(start, dur)]
    acc = 0.0
    prev_scene = None
    for a, d in pieces:
        b = a + d
        sc0 = scene_start(cuts, a + 0.02)
        if prev_scene is not None and sc0 != prev_scene and acc > 0:
            changes.append(acc)
        segs.append((acc, a + 0.02))
        for c in cuts:
            if a + 0.02 < c < b - 0.02:
                changes.append(acc + (c - a))
                segs.append((acc + (c - a), c + 0.01))
        prev_scene = scene_start(cuts, b - 0.02)
        acc += d
    return sorted(set(round(c, 3) for c in changes)), segs


def keep_long(changes, total, min_len):
    """Only the scene changes between two scenes that are both at least min_len seconds long (no transition on
    the quick 2-3 s cuts)."""
    out = []
    bounds = [0.0] + list(changes) + [total]
    for i, c in enumerate(changes):
        if c - bounds[i] >= min_len and bounds[i + 2] - c >= min_len:
            out.append(c)
    return out


def fade_filter(s, changes):
    """One eq filter: the picture dips to black / white around every change (eq with a time expression - cheap,
    nothing is added or removed, so the sound stays exactly in place)."""
    if not changes:
        return None
    h = max(0.05, min(2.0, float(s.get("trans_sec", 0.6) or 0.6)) / 2.0)
    terms = "*".join(f"clip(abs(t-{c:.3f})/{h:.3f},0,1)" for c in changes)
    f = f"({terms})"
    white = str(s.get("trans_type", TYPES[0])).endswith("white")
    br = f"(1-{f})*0.5" if white else f"-(1-{f})*0.5"
    return f"eq=eval=frame:contrast='{f}':brightness='{br}':saturation='{f}'"


def x_expr(segs, xs_px):
    """Crop x as a time expression: one value for every stretch (segs [(clip_t0, ...)] with the x px of each).
    A flat sum of steps (no deep nesting, so hundreds of scenes are fine). Returns (expression, changes_with_time)."""
    pts = []
    for (t0, _), x in zip(segs, xs_px):
        if pts and pts[-1][1] == x:
            continue
        pts.append((t0, int(x)))
    if not pts:
        return "0", False
    if len(pts) == 1:
        return str(pts[0][1]), False
    e = str(pts[0][1])
    for i in range(1, len(pts)):
        dx = pts[i][1] - pts[i - 1][1]
        e += f"{'+' if dx >= 0 else '-'}{abs(dx)}*gte(t,{pts[i][0] - 0.004:.3f})"
    return e, True


def fade_amount(s, changes, t):
    """0..1 how far the picture has dipped at clip time t (still picture)."""
    h = max(0.05, float(s.get("trans_sec", 0.6) or 0.6) / 2.0)
    f = 1.0
    for c in changes:
        f *= min(1.0, abs(t - c) / h)
    return 1.0 - f
