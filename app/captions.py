"""Caption generation: ASS for burn-in, SRT as a sidecar.

Minimal and professional, as asked — four presets, no animated word-pop
karaoke. Everything is derived from the word timings we already have, mapped
onto the *output* timeline, because a word at 7:12 in the recording lands
somewhere else entirely once the cuts before it are gone.

Sizes are expressed as a fraction of frame height, so the same preset looks
right on a 16:9 export and a 9:16 one without being re-tuned.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .asr import Word
from .cutplan import CutPlan

MAX_CUE_S = 4.0
CUE_SPLIT_GAP_S = 0.50
MAX_LINES = 2


@dataclass
class CaptionStyle:
    name: str
    label: str
    note: str
    font: str = "Arial"
    size_frac: float = 0.045      # of frame height
    bold: int = 0
    primary: str = "&H00FFFFFF"   # &HAABBGGRR
    outline_colour: str = "&H00000000"
    back_colour: str = "&H99000000"
    border_style: int = 1         # 1 = outline + shadow, 3 = opaque box
    outline: float = 2.4
    shadow: float = 0.8
    alignment: int = 2            # 2 = bottom centre, 8 = top centre
    margin_v_frac: float = 0.075
    uppercase: bool = False


PRESETS: dict[str, CaptionStyle] = {
    "clean": CaptionStyle(
        name="clean", label="Clean",
        note="White text, thin outline, sits low. Disappears into the video.",
    ),
    "boxed": CaptionStyle(
        name="boxed", label="Boxed",
        note="Solid dark panel behind the words. Survives any background.",
        border_style=3, outline=1.6, shadow=0.0, back_colour="&HB0000000",
    ),
    "topbar": CaptionStyle(
        name="topbar", label="Top bar",
        note="Same panel, pinned to the top — keeps the lower third free.",
        border_style=3, outline=1.6, shadow=0.0, back_colour="&HB0000000",
        alignment=8, margin_v_frac=0.055,
    ),
    "bold": CaptionStyle(
        name="bold", label="Bold",
        note="Heavier and larger with a strong edge. Built for phone screens.",
        bold=-1, size_frac=0.055, outline=3.4, shadow=1.0,
        margin_v_frac=0.09,
    ),
}


@dataclass
class Cue:
    start: float          # output timeline
    end: float
    text: str


def _timestamp_ass(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h:d}:{m:02d}:{s:05.2f}"


def _timestamp_srt(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    ms = int(round((t - int(t)) * 1000))
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _wrap(text: str, max_chars: int) -> str:
    """Balance across at most MAX_LINES lines; ASS uses \\N for a break."""
    words = text.split()
    if not words:
        return ""
    lines: list[str] = [""]
    for w in words:
        candidate = f"{lines[-1]} {w}".strip()
        if len(candidate) <= max_chars or not lines[-1]:
            lines[-1] = candidate
        elif len(lines) < MAX_LINES:
            lines.append(w)
        else:
            lines[-1] = f"{lines[-1]} {w}"
    return "\\N".join(lines)


def build_cues(
    words: list[Word],
    plan: CutPlan,
    max_chars: int,
    uppercase: bool = False,
) -> list[Cue]:
    """Group surviving words into cues on the output timeline."""
    kept = [w for w in words if plan.contains((w.start + w.end) / 2.0)]
    cues: list[Cue] = []
    bucket: list[Word] = []

    def flush() -> None:
        if not bucket:
            return
        text = " ".join(w.text for w in bucket).strip()
        if uppercase:
            text = text.upper()
        start = plan.source_to_output(bucket[0].start)
        end = plan.source_to_output(bucket[-1].end)
        if end - start < 0.35:
            end = start + 0.35
        cues.append(Cue(start=start, end=end, text=_wrap(text, max_chars)))
        bucket.clear()

    for w in kept:
        if bucket:
            gap = w.start - bucket[-1].end
            length = len(" ".join(x.text for x in bucket)) + 1 + len(w.text)
            span = plan.source_to_output(w.end) - plan.source_to_output(bucket[0].start)
            if gap >= CUE_SPLIT_GAP_S or length > max_chars * MAX_LINES or span > MAX_CUE_S:
                flush()
        bucket.append(w)
    flush()

    # Never let one cue run into the next.
    for i in range(len(cues) - 1):
        cues[i].end = min(cues[i].end, cues[i + 1].start - 0.02)
    return [c for c in cues if c.end > c.start and c.text]


def chars_per_line(width: int, font_px: float) -> int:
    """Rough but reliable: average glyph ≈ half the point size."""
    usable = width * 0.88
    return max(14, int(usable / max(8.0, font_px * 0.5)))


POSITIONS = {"bottom": 2, "top": 8}
POSITION_LABELS = {"bottom": "Low in the frame", "top": "Across the top"}


def drop_covered(cues: list[Cue], covered: list[tuple[float, float]]) -> list[Cue]:
    """Remove cues hidden behind a full-frame overlay.

    A card replaces the picture, so a caption underneath it is invisible. The
    alternative — leaving them in — makes the .srt disagree with the video,
    and the .srt is the file people correct by hand.
    """
    if not covered:
        return cues
    kept: list[Cue] = []
    for c in cues:
        span = max(0.001, c.end - c.start)
        hidden = sum(max(0.0, min(c.end, b) - max(c.start, a)) for a, b in covered)
        if hidden / span < 0.5:
            kept.append(c)
    return kept


def write_ass(
    cues: list[Cue],
    style: CaptionStyle,
    width: int,
    height: int,
    path: Path,
    size_mult: float = 1.0,
    position: str = "",
) -> Path:
    font_px = max(14.0, height * style.size_frac * max(0.5, min(2.0, size_mult)))
    # An explicit position wins over the preset's own alignment, so "Bold" can
    # sit at the top and "Top bar" at the bottom. Without this the only way to
    # move captions out of an overlay's way was to change how they look.
    alignment = POSITIONS.get(position, style.alignment)
    margin_frac = style.margin_v_frac
    if position in POSITIONS and alignment != style.alignment:
        margin_frac = 0.055 if alignment == 8 else 0.075
    margin_v = int(height * margin_frac)
    margin_h = int(width * 0.06)

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Soft,{style.font},{font_px:.0f},{style.primary},&H000000FF,{style.outline_colour},{style.back_colour},{style.bold},0,0,0,100,100,0,0,{style.border_style},{style.outline},{style.shadow},{alignment},{margin_h},{margin_h},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    body = "\n".join(
        f"Dialogue: 0,{_timestamp_ass(c.start)},{_timestamp_ass(c.end)},Soft,,0,0,0,,"
        + c.text.replace("{", "(").replace("}", ")")
        for c in cues
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(header + body + "\n", encoding="utf-8")
    return path


def write_srt(cues: list[Cue], path: Path) -> Path:
    blocks = []
    for n, c in enumerate(cues, 1):
        text = c.text.replace("\\N", "\n")
        blocks.append(
            f"{n}\n{_timestamp_srt(c.start)} --> {_timestamp_srt(c.end)}\n{text}\n"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(blocks), encoding="utf-8")
    return path


def preset_list() -> list[dict]:
    return [
        {"name": s.name, "label": s.label, "note": s.note}
        for s in PRESETS.values()
    ]
