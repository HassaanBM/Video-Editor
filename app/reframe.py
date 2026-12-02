"""Vertical and square reframing: a static crop, or a crop that pans.

Static crops, chosen deliberately over face tracking: tracking costs a model,
CPU time and an extra dependency on a machine that has none to spare, and for
a talking head who stays roughly put, a crop you set once and nudge by hand is
both faster and more predictable. You can see exactly what you'll get.

Keyframes are the one concession to movement, and they are hand-placed for the
same reason: you scrub to a moment, say where the frame should sit there, and
the crop travels between the points you set. No tracker, no guessing, no CPU
cost at all - the motion is one ffmpeg expression evaluated per frame.

Crop geometry is computed in Python from the known source dimensions wherever
it can be - fewer escaping surprises, and the numbers end up in the job log
where you can read them. Only the moving axis becomes an expression, and only
when there is motion to express.
"""

from __future__ import annotations

from typing import Callable

ASPECTS: dict[str, tuple[int, int] | None] = {
    "original": None,
    "16:9": (16, 9),
    "9:16": (9, 16),
    "1:1": (1, 1),
    "4:5": (4, 5),
}

LABELS = {
    "original": "Original",
    "16:9": "Wide 16:9",
    "9:16": "Vertical 9:16",
    "1:1": "Square 1:1",
    "4:5": "Portrait 4:5",
}

# Short names for files, because a colon is not allowed in one.
FILE_TAGS = {
    "original": "", "16:9": "16x9", "9:16": "9x16", "1:1": "1x1", "4:5": "4x5",
}

# Standard output sizes. Two tiers, picked from the source and the machine:
# upscaling a 405-pixel-wide crop to 1080 looks soft and costs real CPU.
SIZES = {
    "16:9": {"high": (1920, 1080), "low": (1280, 720)},
    "9:16": {"high": (1080, 1920), "low": (720, 1280)},
    "1:1": {"high": (1080, 1080), "low": (720, 720)},
    "4:5": {"high": (1080, 1350), "low": (720, 900)},
}

# A pan needs a handful of points, not a curve editor. The cap exists so a
# runaway client cannot hand ffmpeg a 40 kB nested expression.
MAX_KEYS = 40

# Two keyframes closer together than this are the same moment as far as a pan
# is concerned, and dividing by the gap between them would be meaningless.
MIN_KEY_GAP_S = 0.04


def _even(n: float) -> int:
    v = int(round(n))
    return v - (v % 2)


def output_size(
    aspect: str,
    src_w: int,
    src_h: int,
    low_resource: bool = False,
) -> tuple[int, int] | None:
    if aspect not in SIZES or not src_w or not src_h:
        return None
    # How much vertical resolution actually survives the crop, not how much
    # the source had. A 1080x1920 phone video cropped to 16:9 keeps a band
    # 608 pixels tall, and calling that "high" because the file is 1920 tall
    # would blow it up to 1080 and call the result HD.
    box = crop_box(aspect, src_w, src_h, 0.0)
    available = box[1] if box else src_h
    tier = "low" if (low_resource or available <= 720) else "high"
    return SIZES[aspect][tier]


def crop_box(
    aspect: str,
    src_w: int,
    src_h: int,
    offset: float = 0.0,
) -> tuple[int, int, int, int] | None:
    """Return (w, h, x, y) for the crop, or None when no crop is needed."""
    ratio = ASPECTS.get(aspect)
    if not ratio or not src_w or not src_h:
        return None
    target = ratio[0] / ratio[1]
    source = src_w / src_h
    offset = max(-1.0, min(1.0, float(offset)))

    if abs(source - target) < 0.001:
        return None

    if source > target:                       # too wide: crop the sides
        cw = _even(src_h * target)
        ch = _even(src_h)
        slack_px = max(0, src_w - cw)
        x = _even(slack_px / 2 * (1.0 + offset))
        y = 0
    else:                                     # too tall: crop top/bottom
        cw = _even(src_w)
        ch = _even(src_w / target)
        slack_px = max(0, src_h - ch)
        x = 0
        y = _even(slack_px / 2 * (1.0 + offset))

    cw = max(2, min(cw, _even(src_w)))
    ch = max(2, min(ch, _even(src_h)))
    x = max(0, min(x, src_w - cw))
    y = max(0, min(y, src_h - ch))
    return cw, ch, x, y


def slack(aspect: str, src_w: int, src_h: int) -> tuple[int, int]:
    """How many pixels the crop can travel, horizontally and vertically.

    Exactly one of the two is non-zero for any real crop: a 16:9 frame cropped
    to 9:16 can only move sideways, and a square source cropped to 4:5 can
    only move up and down. The UI uses this to pick the words on the nudge
    control, and to redraw the crop frame between keyframes without a round
    trip to the server on every video frame.
    """
    box = crop_box(aspect, src_w, src_h, 0.0)
    if not box:
        return 0, 0
    cw, ch, _, _ = box
    return max(0, _even(src_w) - cw), max(0, _even(src_h) - ch)


# ---------------------------------------------------------------- keyframes ---

def clean_keys(keys) -> list[dict]:
    """Sanitise keyframes arriving from the browser or an old project file.

    Sorted by time, offsets clamped to the travel range, and two at the same
    instant collapsed to the later one - the same thing that happens on a
    timeline when you drop a second marker on top of the first.
    """
    out: list[dict] = []
    for k in (keys or []):
        try:
            t = max(0.0, float(k["t"]))
            off = max(-1.0, min(1.0, float(k.get("offset", 0.0))))
        except (TypeError, ValueError, KeyError, AttributeError, IndexError):
            continue
        out.append({"t": round(t, 3), "offset": round(off, 4)})
    out.sort(key=lambda k: k["t"])

    deduped: list[dict] = []
    for k in out:
        if deduped and k["t"] - deduped[-1]["t"] < MIN_KEY_GAP_S:
            deduped[-1] = k
        else:
            deduped.append(k)
    return deduped[:MAX_KEYS]


def offset_at(keys: list[dict], t: float, fallback: float = 0.0) -> float:
    """The offset a pan sits at, at time `t`. Mirrors the browser preview."""
    keys = clean_keys(keys)
    if not keys:
        return fallback
    if t <= keys[0]["t"]:
        return float(keys[0]["offset"])
    if t >= keys[-1]["t"]:
        return float(keys[-1]["offset"])
    for a, b in zip(keys, keys[1:]):
        if t < b["t"]:
            span = max(MIN_KEY_GAP_S, b["t"] - a["t"])
            frac = (t - a["t"]) / span
            return float(a["offset"] + (b["offset"] - a["offset"]) * frac)
    return float(keys[-1]["offset"])


def _piecewise(times: list[float], values: list[int]) -> str:
    """Linear interpolation over `times` as one ffmpeg expression.

    Built from the tail inwards, so the nesting reads as a chain of "not there
    yet" tests: before the first keyframe the value is held, between two it is
    interpolated, after the last it is held again. ffmpeg's own lerp() would
    be shorter but only exists in newer builds, and this has to run against
    whatever ffmpeg is on the machine.
    """
    expr = f"{values[-1]}"
    for i in range(len(times) - 2, -1, -1):
        t0, t1 = times[i], times[i + 1]
        v0, v1 = values[i], values[i + 1]
        span = max(MIN_KEY_GAP_S, t1 - t0)
        seg = f"({v0}+({v1}-{v0})*(t-{t0:.3f})/{span:.3f})"
        expr = f"if(lt(t,{t1:.3f}),{seg},{expr})"
    return f"if(lt(t,{times[0]:.3f}),{values[0]},{expr})"


def _even_expr(expr: str) -> str:
    # Chroma planes are half resolution, so an odd crop origin shifts colour
    # against luma by half a pixel. Rounding the pan to even pixels costs
    # nothing anyone can see and keeps the planes aligned.
    return f"2*floor(({expr})/2)"


def motion_crop(
    aspect: str,
    src_w: int,
    src_h: int,
    keys: list[dict],
    map_time: Callable[[float], float] | None = None,
) -> tuple[int, int, int | str, int | str] | None:
    """(w, h, x, y) for the crop, where x or y may be an ffmpeg expression.

    Keyframe times are positions in the SOURCE recording, because that is what
    you scrubbed to. The crop filter runs *after* the cuts are concatenated,
    so every keyframe is mapped onto the output timeline first - otherwise
    each pan would fire late by however much was removed before it, and the
    error would grow through the clip.
    """
    keys = clean_keys(keys)
    if not keys:
        return None
    if len(keys) == 1:
        return crop_box(aspect, src_w, src_h, keys[0]["offset"])

    base = crop_box(aspect, src_w, src_h, 0.0)
    if not base:
        return None
    cw, ch, cx, cy = base
    sx, sy = slack(aspect, src_w, src_h)
    if sx <= 0 and sy <= 0:
        return base

    points: list[tuple[float, int, int]] = []
    for k in keys:
        box = crop_box(aspect, src_w, src_h, k["offset"])
        if not box:
            return None
        t = float(k["t"]) if map_time is None else float(map_time(float(k["t"])))
        points.append((max(0.0, t), box[2], box[3]))
    points.sort(key=lambda p: p[0])

    # Several keyframes can collapse onto one output instant once the cuts
    # between them are removed. The last one wins, as it does on the timeline.
    merged: list[tuple[float, int, int]] = []
    for p in points:
        if merged and p[0] - merged[-1][0] < MIN_KEY_GAP_S:
            merged[-1] = p
        else:
            merged.append(p)
    if len(merged) < 2:
        return crop_box(aspect, src_w, src_h, keys[-1]["offset"])

    times = [p[0] for p in merged]
    if sx > 0:
        return cw, ch, _even_expr(_piecewise(times, [p[1] for p in merged])), cy
    return cw, ch, cx, _even_expr(_piecewise(times, [p[2] for p in merged]))


def resolve_crop(
    aspect: str,
    src_w: int,
    src_h: int,
    offset: float = 0.0,
    keys: list[dict] | None = None,
    map_time: Callable[[float], float] | None = None,
) -> tuple[int, int, int | str, int | str] | None:
    """The one entry point the render path uses: keyframes if any, else static."""
    if clean_keys(keys):
        return motion_crop(aspect, src_w, src_h, keys or [], map_time)
    return crop_box(aspect, src_w, src_h, offset)


def is_animated(crop) -> bool:
    return bool(crop) and (isinstance(crop[2], str) or isinstance(crop[3], str))


# ------------------------------------------------------------------ describe ---

def describe(
    aspect: str,
    src_w: int,
    src_h: int,
    offset: float,
    low: bool,
    keys: list[dict] | None = None,
    also: list[str] | None = None,
) -> dict:
    keys = clean_keys(keys)
    # The still frame the UI draws its crop rectangle from. With a pan, that
    # is wherever the pan begins; the browser moves it from there itself.
    base_offset = keys[0]["offset"] if keys else offset
    box = crop_box(aspect, src_w, src_h, base_offset)
    size = output_size(aspect, src_w, src_h, low)
    sx, sy = slack(aspect, src_w, src_h)
    return {
        "aspect": aspect,
        "label": LABELS.get(aspect, aspect),
        "crop": list(box) if box else None,
        "output": list(size) if size else [src_w, src_h],
        "nudgeable": bool(box) and (box[0] < src_w or box[1] < src_h),
        "slack": [sx, sy],
        "axis": "x" if sx > 0 else ("y" if sy > 0 else ""),
        "keys": keys,
        "animated": len(keys) > 1,
        "also": clean_also(also, aspect),
        "also_sizes": {
            a: list(output_size(a, src_w, src_h, low) or (src_w, src_h))
            for a in clean_also(also, aspect)
        },
    }


def file_tag(aspect: str) -> str:
    return FILE_TAGS.get(aspect, aspect.replace(":", "x"))


def clean_also(also, primary: str = "") -> list[str]:
    """The extra shapes to export alongside the main one.

    De-duplicated, in a fixed order, and never including the shape already
    being rendered — exporting the same frame twice under two names is not a
    thing anyone wants and would double the render time to do it.
    """
    wanted = []
    for a in (also or []):
        a = str(a)
        if a in ASPECTS and a != primary and a not in wanted:
            wanted.append(a)
    return [a for a in ASPECTS if a in wanted]


def options() -> list[dict]:
    return [{"aspect": a, "label": LABELS[a], "tag": FILE_TAGS[a]}
            for a in ASPECTS]
