"""On-screen overlays: question cards, tags, notes, lower thirds, bullets.

Drawn as transparent PNGs here and composited by ffmpeg, rather than built out
of `drawtext` and `drawbox`. That decision is worth stating plainly, because
the ffmpeg-only route looks cheaper until you try it: drawtext cannot wrap a
three-line headline, cannot letter-space a kicker, cannot round a corner and
cannot put a giant ghost numeral behind the text. Every one of those is in the
edit this is modelled on. Drawing the pixels gives all of it exactly, costs one
small PNG per overlay, and puts the layout somewhere it can be unit-tested.

Timing is in SOURCE seconds, like cut decisions and crop keyframes, and mapped
onto the output timeline at render time. An overlay pinned to a sentence has to
survive the cuts made before that sentence.

Sizes are proportional: type is scaled from the frame WIDTH (which is what
decides whether a headline wraps to two lines or five) and placement from the
frame HEIGHT. That is why the same card reads correctly as 16:9 and as 9:16
without a second set of numbers.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from PIL import Image, ImageDraw, ImageFont

from . import brand as brand_mod

# ------------------------------------------------------------------- model ---

KIND_LABELS = {
    "card": "Question card",
    "tag": "Question tag",
    "note": "Note strip",
    "lower_third": "Lower third",
    "bullets": "Points that build",
}

KIND_NOTES = {
    "card": "Fills the frame, so the speaker is not visible. Use it to put a "
            "question up before the answer.",
    "tag": "A small badge and one line, low in the corner. Stays up for the "
           "whole answer so a late arrival knows what is being answered.",
    "note": "One thin line above the tag. Disclaimers, dates, caveats.",
    "lower_third": "Name and subtitle panel. Opens and closes a video.",
    "bullets": "A heading and points that appear one at a time as you reach "
               "them.",
}

ZONES = ["bottom-left", "bottom-right", "top-left", "top-right"]
ZONE_LABELS = {
    "bottom-left": "Bottom left",
    "bottom-right": "Bottom right",
    "top-left": "Top left",
    "top-right": "Top right",
}

# Which vertical band a kind sits in, counting up from the frame edge, so a
# note and a tag in the same corner stack instead of overlapping.
BANDS = {"tag": 0, "note": 1, "lower_third": 0, "bullets": 0}

MAX_TEXT = 300
MAX_ITEMS = 8
MAX_OVERLAYS = 60


@dataclass
class Overlay:
    id: str
    kind: str
    start: float                      # source seconds
    end: float
    zone: str = "bottom-left"
    auto: bool = False
    fields: dict = field(default_factory=dict)

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["label"] = KIND_LABELS.get(self.kind, self.kind)
        d["full_frame"] = self.kind == "card"
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Overlay":
        known = {k: v for k, v in (d or {}).items()
                 if k in cls.__dataclass_fields__}
        return cls(**known)


def _text(v, limit: int = MAX_TEXT) -> str:
    return str(v if v is not None else "").replace("\r", "").strip()[:limit]


def clean(raw) -> list[dict]:
    """Sanitise the overlay list coming from the browser or a model."""
    out: list[dict] = []
    for item in (raw or [])[:MAX_OVERLAYS]:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind", ""))
        if kind not in KIND_LABELS:
            continue
        try:
            start = max(0.0, float(item.get("start", 0.0)))
            end = max(0.0, float(item.get("end", 0.0)))
        except (TypeError, ValueError):
            continue
        if end < start:
            start, end = end, start
        if end - start < 0.05:
            end = start + 0.05
        zone = str(item.get("zone", "bottom-left"))
        if zone not in ZONES:
            zone = "bottom-left"

        f = item.get("fields") or {}
        fields: dict = {}
        if kind == "card":
            fields["headline"] = _text(f.get("headline"))
            fields["kicker"] = _text(f.get("kicker"), 60)
            fields["brand"] = _text(f.get("brand"), 40)
            fields["tagline"] = _text(f.get("tagline"), 90)
            fields["index"] = max(0, min(99, int(f.get("index") or 0)))
            fields["total"] = max(0, min(99, int(f.get("total") or 0)))
        elif kind == "tag":
            fields["badge"] = _text(f.get("badge"), 6)
            fields["text"] = _text(f.get("text"), 120)
        elif kind == "note":
            fields["text"] = _text(f.get("text"), 160)
        elif kind == "lower_third":
            fields["title"] = _text(f.get("title"), 60)
            fields["subtitle"] = _text(f.get("subtitle"), 140)
        elif kind == "bullets":
            fields["heading"] = _text(f.get("heading"), 80)
            items = []
            for it in (f.get("items") or [])[:MAX_ITEMS]:
                if isinstance(it, str):
                    items.append({"text": _text(it, 120), "at": 0.0})
                    continue
                if not isinstance(it, dict):
                    continue
                try:
                    at = max(0.0, float(it.get("at", 0.0)))
                except (TypeError, ValueError):
                    at = 0.0
                text = _text(it.get("text"), 120)
                if text:
                    items.append({"text": text, "at": round(at, 3)})
            items.sort(key=lambda i: i["at"])
            fields["items"] = items

        out.append({
            "id": str(item.get("id") or uuid.uuid4().hex[:8])[:16],
            "kind": kind,
            "start": round(start, 3),
            "end": round(end, 3),
            "zone": zone,
            # True when the "find the questions" pass made it. Rerunning that
            # pass replaces its own work and leaves anything you wrote alone.
            "auto": bool(item.get("auto")),
            "fields": fields,
        })
    out.sort(key=lambda o: (o["start"], o["kind"]))
    return out


def kinds() -> list[dict]:
    return [
        {"kind": k, "label": KIND_LABELS[k], "note": KIND_NOTES[k],
         "full_frame": k == "card"}
        for k in KIND_LABELS
    ]


def zones() -> list[dict]:
    return [{"zone": z, "label": ZONE_LABELS[z]} for z in ZONES]


# --------------------------------------------------------------- the canvas ---

def _rgba(hex_colour: str, alpha: float = 1.0) -> tuple[int, int, int, int]:
    h = str(hex_colour or "#000000").lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except (ValueError, IndexError):
        r = g = b = 0
    return r, g, b, max(0, min(255, int(round(alpha * 255))))


class _Type:
    """Font loading and the letter-spacing Pillow does not have."""

    def __init__(self, theme: dict):
        self._cache: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}
        self._paths = {w: brand_mod.font_path(w)
                       for w in ("bold", "semibold", "medium", "regular")}
        self.theme = theme

    def font(self, weight: str, size: int):
        size = max(6, int(size))
        key = (weight, size)
        if key not in self._cache:
            path = self._paths.get(weight) or ""
            try:
                self._cache[key] = (ImageFont.truetype(path, size) if path
                                    else ImageFont.load_default(size))
            except Exception:
                self._cache[key] = ImageFont.load_default(size)
        return self._cache[key]

    def width(self, text: str, font, tracking: float = 0.0) -> float:
        if not text:
            return 0.0
        if tracking <= 0:
            return font.getlength(text)
        return sum(font.getlength(c) for c in text) + tracking * (len(text) - 1)

    def draw(self, d: ImageDraw.ImageDraw, xy, text: str, font, fill,
             tracking: float = 0.0) -> float:
        """Draw text, optionally letter-spaced. Returns the width drawn.

        Pillow has no tracking, and the kickers in this design lean on it
        heavily — `QUESTION 1 OF 9` set solid reads as a different thing
        entirely — so wide-spaced runs are drawn a character at a time.
        """
        x, y = xy
        if tracking <= 0:
            d.text((x, y), text, font=font, fill=fill)
            return font.getlength(text)
        for ch in text:
            d.text((x, y), ch, font=font, fill=fill)
            x += font.getlength(ch) + tracking
        return x - xy[0] - (tracking if text else 0)

    def wrap(self, text: str, font, max_w: float) -> list[str]:
        words = (text or "").split()
        if not words:
            return []
        lines: list[str] = []
        line = words[0]
        for w in words[1:]:
            trial = f"{line} {w}"
            if font.getlength(trial) <= max_w:
                line = trial
            else:
                lines.append(line)
                line = w
        lines.append(line)
        return lines


def _fit(text: str, font, max_w: float) -> str:
    """Shorten text with an ellipsis so a corner panel cannot run off screen.

    A tag line that is comfortable at 16:9 is most of the frame at 9:16, and a
    panel wider than the picture is worse than a shortened one.
    """
    if not text or font.getlength(text) <= max_w:
        return text
    cut = text
    while cut and font.getlength(cut + "…") > max_w:
        cut = cut[:-1]
    cut = cut.rstrip(" ,;:-")
    return (cut + "…") if cut else text[:1]


def _rounded(d: ImageDraw.ImageDraw, box, radius: float, fill) -> None:
    x0, y0, x1, y1 = box
    r = max(0, min(radius, (x1 - x0) / 2, (y1 - y0) / 2))
    d.rounded_rectangle([x0, y0, x1, y1], radius=r, fill=fill)


# ------------------------------------------------------------------ drawing ---

@dataclass
class Drawn:
    """A rendered overlay: the image, and where it goes on the frame."""
    image: Image.Image
    x: int
    y: int


def _panel_metrics(w: int, h: int) -> dict:
    return {
        "margin_x": 0.035 * w,
        "margin_y": 0.045 * h,
        "band": 0.067 * h,          # one tag's height plus the gap above it
        "radius": 0.011 * h,
        "pad_x": 0.016 * w,
    }


def _place(kind: str, zone: str, w: int, h: int, pw: int, ph: int) -> tuple[int, int]:
    m = _panel_metrics(w, h)
    band = BANDS.get(kind, 0)
    x = m["margin_x"] if zone.endswith("left") else w - m["margin_x"] - pw
    if zone.startswith("bottom"):
        y = h - m["margin_y"] - ph - band * m["band"]
    else:
        y = m["margin_y"] + band * m["band"]
    return int(round(x)), int(round(y))


def _draw_card(ov: Overlay, t: _Type, theme: dict, w: int, h: int) -> Drawn:
    img = Image.new("RGBA", (w, h), _rgba(theme["card_bg"], 1.0))
    d = ImageDraw.Draw(img)
    f = ov.fields

    pad_x = 0.080 * w
    rail_w = max(3, int(round(0.0045 * w)))
    text_x = pad_x + rail_w + 0.030 * w
    # The right margin is wide on purpose. A headline that runs the full width
    # of a 16:9 frame is a long measure to read in the two seconds a card is
    # up, and it leaves nowhere for the ghost numeral to sit.
    max_w = w - text_x - 0.175 * w

    # Type is sized from the width, because width is what decides whether a
    # headline wraps to two lines or five. But a 9:16 frame is the same width
    # as a 1:1 one and twice as tall, and type that suits the square leaves the
    # tall frame looking like a card someone forgot to finish — so the scale
    # leans on how tall the frame is relative to its width.
    aspect = max(0.5, min(1.9, h / max(1, w)))
    scale = 0.80 + 0.36 * aspect              # 1.00 at 16:9, 1.44 at 9:16
    k_size = max(10, int(0.0172 * w * scale))
    h_size = max(16, int(0.0480 * w * scale))
    f_size = max(9, int(0.0172 * w * scale))

    kicker = f.get("kicker") or ""
    if not kicker and f.get("index"):
        kicker = (f"QUESTION {f['index']} OF {f['total']}" if f.get("total")
                  else f"QUESTION {f['index']}")
    kicker = kicker.upper()

    k_font = t.font("semibold", k_size)
    h_font = t.font("bold", h_size)
    f_bold = t.font("bold", f_size)
    f_med = t.font("medium", f_size)

    lines = t.wrap(f.get("headline", ""), h_font, max_w)
    line_h = h_size * 1.18
    gap_kh = 0.030 * w
    gap_hf = 0.042 * w

    k_h = k_size * 1.25 if kicker else 0.0
    foot = bool(f.get("brand") or f.get("tagline"))
    f_h = f_size * 1.25 if foot else 0.0
    block_h = k_h + (gap_kh if kicker else 0) + len(lines) * line_h \
        + (gap_hf if foot else 0) + f_h
    top = max(0.06 * h, (h - block_h) / 2)

    # The giant number goes down first so everything else sits on top of it.
    numeral = str(f.get("index") or "")
    if numeral:
        # Tied to the width as well as the height, or a 9:16 card gets a digit
        # the size of the whole frame. Positioned so it runs off the bottom
        # edge rather than sitting on it, which is what stops it reading as
        # content and lets it stay background.
        n_size = int(0.72 * min(h, w * 1.15))
        n_font = t.font("bold", n_size)
        nw = n_font.getlength(numeral)
        d.text((w - 0.055 * w - nw, h * 1.05 - 0.95 * n_size),
               numeral, font=n_font, fill=_rgba(theme["ghost"], 1.0))

    d.rectangle([pad_x, top, pad_x + rail_w, top + block_h],
                fill=_rgba(theme["accent"], 1.0))

    y = top
    if kicker:
        t.draw(d, (text_x, y), kicker, k_font, _rgba(theme["accent"], 1.0),
               tracking=k_size * 0.18)
        y += k_h + gap_kh
    for line in lines:
        d.text((text_x, y), line, font=h_font, fill=_rgba(theme["ink"], 1.0))
        y += line_h
    if foot:
        y += gap_hf
        x = text_x
        if f.get("brand"):
            x += t.draw(d, (x, y), f["brand"].upper(), f_bold,
                        _rgba(theme["ink"], 1.0), tracking=f_size * 0.16)
            x += 0.022 * w
        if f.get("tagline"):
            d.text((x, y), f["tagline"], font=f_med,
                   fill=_rgba(theme["muted"], 1.0))

    total = int(f.get("total") or 0)
    if total > 1:
        index = max(1, min(total, int(f.get("index") or 1)))
        dash_w, dash_h = 0.022 * w, max(2.0, 0.006 * h)
        gap = 0.012 * w
        dash_y = min(top + block_h + 0.080 * h, h - 0.055 * h)
        for i in range(total):
            x0 = pad_x + i * (dash_w + gap)
            if x0 + dash_w > w - pad_x:
                break
            colour = theme["accent"] if i < index else theme["dim"]
            _rounded(d, [x0, dash_y, x0 + dash_w, dash_y + dash_h],
                     dash_h / 2, _rgba(colour, 1.0))

    return Drawn(img, 0, 0)


def _draw_tag(ov: Overlay, t: _Type, theme: dict, w: int, h: int) -> Drawn:
    m = _panel_metrics(w, h)
    f = ov.fields
    badge = (f.get("badge") or "").upper()
    text = f.get("text") or ""

    # Panel height comes from the frame height and the type comes from the
    # panel, not from the frame width. Mixing the two is what made a tag that
    # looked right at 16:9 come out with half-size text at 4:5 — the pill grew
    # with the frame and the words in it did not.
    height = int(round(0.055 * h))
    t_size = max(9, int(0.52 * height))
    b_size = max(9, int(0.52 * height))
    t_font = t.font("semibold", t_size)
    b_font = t.font("bold", b_size)

    badge_w = int(round(max(height, b_font.getlength(badge) + 0.020 * w))) if badge else 0
    pad = m["pad_x"]
    text = _fit(text, t_font, 0.86 * w - badge_w - pad * 2)
    text_w = int(round(t.width(text, t_font))) if text else 0
    panel_w = int(round(badge_w + (pad + text_w + pad if text else 0)))
    panel_w = max(panel_w, height)

    img = Image.new("RGBA", (panel_w, height), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    radius = m["radius"]
    _rounded(d, [0, 0, panel_w, height], radius,
             _rgba(theme["panel_bg"], theme["panel_alpha"]))
    if badge:
        # The badge is square-ish with the panel's rounding only on its outer
        # corners, which is what makes it read as attached rather than stuck on.
        _rounded(d, [0, 0, badge_w + radius, height], radius,
                 _rgba(theme["accent"], 1.0))
        d.rectangle([badge_w, 0, badge_w + radius, height],
                    fill=_rgba(theme["accent"], 1.0))
        bw = b_font.getlength(badge)
        bb = b_font.getbbox(badge)
        d.text(((badge_w - bw) / 2, (height - (bb[3] - bb[1])) / 2 - bb[1]),
               badge, font=b_font, fill=_rgba(theme["accent_ink"], 1.0))
    if text:
        tb = t_font.getbbox(text)
        d.text((badge_w + pad, (height - (tb[3] - tb[1])) / 2 - tb[1]),
               text, font=t_font, fill=_rgba(theme["ink"], 1.0))

    x, y = _place("tag", ov.zone, w, h, panel_w, height)
    return Drawn(img, x, y)


def _draw_note(ov: Overlay, t: _Type, theme: dict, w: int, h: int) -> Drawn:
    m = _panel_metrics(w, h)
    text = ov.fields.get("text") or ""
    height = int(round(0.040 * h))
    size = max(8, int(0.56 * height))
    font = t.font("medium", size)
    pad = m["pad_x"] * 0.8
    text = _fit(text, font, 0.86 * w - pad * 2)
    panel_w = int(round(font.getlength(text) + pad * 2))

    img = Image.new("RGBA", (max(panel_w, 8), height), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    _rounded(d, [0, 0, panel_w, height], m["radius"] * 0.8,
             _rgba(theme["panel_bg"], theme["panel_alpha"]))
    tb = font.getbbox(text)
    d.text((pad, (height - (tb[3] - tb[1])) / 2 - tb[1]), text, font=font,
           fill=_rgba(theme["ink"], 1.0))

    x, y = _place("note", ov.zone, w, h, panel_w, height)
    return Drawn(img, x, y)


def _draw_lower_third(ov: Overlay, t: _Type, theme: dict, w: int, h: int) -> Drawn:
    m = _panel_metrics(w, h)
    f = ov.fields
    title = (f.get("title") or "").upper()
    sub = f.get("subtitle") or ""

    rail_w = max(3, int(round(0.0045 * w)))
    pad_x = 0.024 * w
    pad_y = 0.022 * h
    t_size = max(12, int(0.047 * h))
    s_size = max(9, int(0.031 * h))
    t_font = t.font("bold", t_size)
    s_font = t.font("medium", s_size)

    t_w = t.width(title, t_font, tracking=t_size * 0.08)
    s_w = s_font.getlength(sub)
    panel_w = int(round(rail_w + pad_x + max(t_w, s_w) + pad_x))
    panel_w = min(panel_w, int(0.80 * w))
    gap = 0.010 * h
    panel_h = int(round(pad_y + t_size * 1.2 + (gap + s_size * 1.3 if sub else 0)
                        + pad_y))

    img = Image.new("RGBA", (panel_w, panel_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, panel_w, panel_h],
                fill=_rgba(theme["panel_bg"], theme["panel_alpha"]))
    d.rectangle([0, 0, rail_w, panel_h], fill=_rgba(theme["accent"], 1.0))

    y = pad_y
    if title:
        t.draw(d, (rail_w + pad_x, y), title, t_font, _rgba(theme["ink"], 1.0),
               tracking=t_size * 0.08)
        y += t_size * 1.2 + gap
    if sub:
        d.text((rail_w + pad_x, y), sub, font=s_font,
               fill=_rgba(theme["ink"], 0.82))

    x, y0 = _place("lower_third", ov.zone, w, h, panel_w, panel_h)
    return Drawn(img, x, y0)


def _draw_bullets(ov: Overlay, t: _Type, theme: dict, w: int, h: int,
                  shown: int) -> Drawn:
    m = _panel_metrics(w, h)
    f = ov.fields
    heading = f.get("heading") or ""
    items = (f.get("items") or [])[:shown]

    rail_w = max(3, int(round(0.0045 * w)))
    pad_x = 0.022 * w
    pad_y = 0.020 * h
    h_size = max(10, int(0.030 * h))
    i_size = max(9, int(0.026 * h))
    h_font = t.font("bold", h_size)
    i_font = t.font("medium", i_size)
    max_text = 0.42 * w

    head_lines = t.wrap(heading, h_font, max_text) if heading else []
    item_lines = [t.wrap(it["text"], i_font, max_text - 0.022 * w) for it in items]

    widths = [h_font.getlength(ln) for ln in head_lines]
    widths += [i_font.getlength(ln) + 0.022 * w
               for group in item_lines for ln in group]
    body_w = max(widths) if widths else 0.0
    panel_w = int(round(rail_w + pad_x + body_w + pad_x))

    item_gap = 0.013 * h
    panel_h = pad_y * 2
    if head_lines:
        panel_h += len(head_lines) * h_size * 1.25 + item_gap
    for group in item_lines:
        panel_h += len(group) * i_size * 1.3 + item_gap
    if item_lines:
        panel_h -= item_gap
    panel_h = int(round(panel_h))

    img = Image.new("RGBA", (max(panel_w, 8), max(panel_h, 8)), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    _rounded(d, [0, 0, panel_w, panel_h], m["radius"],
             _rgba(theme["panel_bg"], theme["panel_alpha"]))
    d.rectangle([0, 0, rail_w, panel_h], fill=_rgba(theme["accent"], 1.0))

    y = pad_y
    for line in head_lines:
        d.text((rail_w + pad_x, y), line, font=h_font,
               fill=_rgba(theme["ink"], 1.0))
        y += h_size * 1.25
    if head_lines:
        y += item_gap
    dot_r = max(2.5, 0.0055 * h)
    for group in item_lines:
        cy = y + i_size * 0.70          # centred on the x-height, not the em
        d.ellipse([rail_w + pad_x, cy - dot_r, rail_w + pad_x + dot_r * 2,
                   cy + dot_r], fill=_rgba(theme["accent"], 1.0))
        for line in group:
            d.text((rail_w + pad_x + 0.022 * w, y), line, font=i_font,
                   fill=_rgba(theme["ink"], 0.92))
            y += i_size * 1.3
        y += item_gap

    x, y0 = _place("bullets", ov.zone, w, h, panel_w, panel_h)
    return Drawn(img, x, y0)


def render(ov: Overlay, theme: dict, w: int, h: int, shown: int = 99) -> Drawn:
    t = _Type(theme)
    if ov.kind == "card":
        return _draw_card(ov, t, theme, w, h)
    if ov.kind == "tag":
        return _draw_tag(ov, t, theme, w, h)
    if ov.kind == "note":
        return _draw_note(ov, t, theme, w, h)
    if ov.kind == "lower_third":
        return _draw_lower_third(ov, t, theme, w, h)
    if ov.kind == "bullets":
        return _draw_bullets(ov, t, theme, w, h, shown)
    raise ValueError(f"Unknown overlay kind: {ov.kind}")


# --------------------------------------------------------------- scheduling ---

@dataclass
class Instance:
    """One PNG and the window it is on screen for, on the OUTPUT timeline."""
    path: Path
    x: int
    y: int
    start: float
    end: float
    full_frame: bool


def _fingerprint(ov: Overlay, theme: dict, w: int, h: int, shown: int) -> str:
    blob = json.dumps(
        {"k": ov.kind, "z": ov.zone, "f": ov.fields, "t": theme,
         "w": w, "h": h, "n": shown},
        sort_keys=True, default=str,
    )
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def schedule(
    overlays: list[dict],
    out_dir: Path,
    width: int,
    height: int,
    theme: dict | None = None,
    map_time: Callable[[float], float] | None = None,
    clip_bounds: tuple[float, float] | None = None,
) -> list[Instance]:
    """Render every overlay and place it on the output timeline.

    A `bullets` overlay becomes several instances, one per revealed state,
    because each extra point is a different picture.
    """
    theme = theme or brand_mod.load()
    out_dir.mkdir(parents=True, exist_ok=True)
    lo, hi = clip_bounds or (0.0, float("inf"))
    mapped = map_time or (lambda t: t)
    made: list[Instance] = []

    for raw in clean(overlays):
        ov = Overlay.from_dict(raw)
        if ov.end <= lo or ov.start >= hi:
            continue                      # belongs to a different clip
        start = max(ov.start, lo)
        end = min(ov.end, hi)

        if ov.kind == "bullets":
            items = ov.fields.get("items") or []
            # One state per reveal: the heading alone, then each point added.
            marks = [start] + [max(start, min(end, start + float(i["at"])))
                               for i in items]
            states = []
            for n in range(len(marks)):
                s = marks[n]
                e = marks[n + 1] if n + 1 < len(marks) else end
                if e - s > 0.04:
                    states.append((n, s, e))
            if not states:
                states = [(len(items), start, end)]
        else:
            states = [(99, start, end)]

        for shown, s, e in states:
            drawn = render(ov, theme, width, height, shown=shown)
            name = f"{ov.id}-{_fingerprint(ov, theme, width, height, shown)}.png"
            path = out_dir / name
            if not path.exists():
                drawn.image.save(path, "PNG", optimize=True)
            made.append(Instance(
                path=path, x=drawn.x, y=drawn.y,
                start=round(float(mapped(s)), 3),
                end=round(float(mapped(e)), 3),
                full_frame=(ov.kind == "card"),
            ))

    made = [i for i in made if i.end - i.start > 0.02]
    made.sort(key=lambda i: i.start)
    return made


def covered_windows(instances: list[Instance]) -> list[tuple[float, float]]:
    """Output windows where a full-frame card hides everything underneath.

    Captions falling inside one of these are dropped rather than drawn behind
    the card, so the sidecar .srt matches what is actually on screen.
    """
    return [(i.start, i.end) for i in instances if i.full_frame]
