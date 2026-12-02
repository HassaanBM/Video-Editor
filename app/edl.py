"""Editable-timeline export: FCPXML, CMX3600 EDL and a plain cut list.

This is what makes "edit it further in Resolve or Premiere" a real handoff
rather than a flattened video you have to re-cut. FCPXML carries every cut as
a genuine edit point against your original file, so the timeline opens with
the clips already trimmed and in order — you can slide an edit, extend a
handle, or throw a cut away.

Both Resolve and Premiere read FCPXML (Premiere lists it as "Final Cut Pro
XML"). EDL is the lowest common denominator for everything else. CapCut has no
project import format, so it gets the rendered MP4 and the SRT.

All times are rounded to whole frames, because that is what both formats
require and what an NLE will do to them anyway.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape

# Standard frame durations as exact rationals. Broadcast rates are 1000/1001
# of their nominal value and must stay rational — 29.97 as a float accumulates
# error over a long timeline.
STANDARD_RATES: list[tuple[float, tuple[int, int]]] = [
    (23.976, (1001, 24000)),
    (24.0, (1, 24)),
    (25.0, (1, 25)),
    (29.97, (1001, 30000)),
    (30.0, (1, 30)),
    (48.0, (1, 48)),
    (50.0, (1, 50)),
    (59.94, (1001, 60000)),
    (60.0, (1, 60)),
]


@dataclass
class Rate:
    num: int          # frame duration numerator
    den: int          # frame duration denominator
    fps: float        # nominal, for timecode maths

    @property
    def frame_duration(self) -> str:
        return f"{self.num}/{self.den}s"

    def frames(self, seconds: float) -> int:
        return int(round(seconds * self.den / self.num))

    def time(self, seconds: float) -> str:
        return f"{self.frames(seconds) * self.num}/{self.den}s"

    def frame_time(self, frames: int) -> str:
        return f"{frames * self.num}/{self.den}s"


def pick_rate(fps: float) -> Rate:
    if fps <= 0:
        fps = 25.0
    best = min(STANDARD_RATES, key=lambda r: abs(r[0] - fps))
    if abs(best[0] - fps) > 0.75:          # something unusual: use it as-is
        den = int(round(fps * 1000))
        return Rate(num=1000, den=den, fps=fps)
    return Rate(num=best[1][0], den=best[1][1], fps=best[0])


def timecode(frames: int, fps: float) -> str:
    """Non-drop HH:MM:SS:FF."""
    rate = int(round(fps)) or 25
    frames = max(0, int(frames))
    h, rem = divmod(frames, rate * 3600)
    m, rem = divmod(rem, rate * 60)
    s, f = divmod(rem, rate)
    return f"{h:02d}:{m:02d}:{s:02d}:{f:02d}"


def file_url(path: Path) -> str:
    resolved = str(Path(path).resolve()).replace("\\", "/")
    if len(resolved) > 1 and resolved[1] == ":":      # C:/...
        resolved = "/" + resolved
    return "file://" + quote(resolved)


# ----------------------------------------------------------------- FCPXML ---

def write_fcpxml(
    dst: Path,
    title: str,
    source: Path,
    kept: list[tuple[float, float]],
    fps: float,
    width: int,
    height: int,
    source_duration: float,
    has_audio: bool = True,
) -> Path:
    rate = pick_rate(fps)
    asset_frames = max(1, rate.frames(source_duration))
    safe_title = escape(title or source.stem)

    clips: list[str] = []
    offset_frames = 0
    for n, (start, end) in enumerate(kept, 1):
        in_f = rate.frames(start)
        dur_f = max(1, rate.frames(end) - in_f)
        clips.append(
            f'          <asset-clip ref="r2" name="{safe_title} {n}" '
            f'offset="{rate.frame_time(offset_frames)}" '
            f'start="{rate.frame_time(in_f)}" '
            f'duration="{rate.frame_time(dur_f)}" '
            f'format="r1" tcFormat="NDF"/>'
        )
        offset_frames += dur_f

    audio_attrs = (
        ' hasAudio="1" audioSources="1" audioChannels="2" audioRate="48000"'
        if has_audio else ""
    )
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.9">
  <resources>
    <format id="r1" name="SoftcutFormat" frameDuration="{rate.frame_duration}"
            width="{max(2, width)}" height="{max(2, height)}"
            colorSpace="1-1-1 (Rec. 709)"/>
    <asset id="r2" name="{escape(source.stem)}" start="0s"
           duration="{rate.frame_time(asset_frames)}" hasVideo="1"
           format="r1"{audio_attrs}>
      <media-rep kind="original-media" src="{escape(file_url(source))}"/>
    </asset>
  </resources>
  <library>
    <event name="Softcut">
      <project name="{safe_title}">
        <sequence format="r1" duration="{rate.frame_time(offset_frames)}"
                  tcStart="0s" tcFormat="NDF" audioLayout="stereo" audioRate="48k">
          <spine>
{chr(10).join(clips)}
          </spine>
        </sequence>
      </project>
    </event>
  </library>
</fcpxml>
"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(xml, encoding="utf-8")
    return dst


# -------------------------------------------------------------------- EDL ---

def write_edl(
    dst: Path,
    title: str,
    source: Path,
    kept: list[tuple[float, float]],
    fps: float,
) -> Path:
    rate = int(round(fps)) or 25
    lines = [f"TITLE: {title or source.stem}", "FCM: NON-DROP FRAME", ""]
    record = 0
    reel = (source.stem.upper().replace(" ", "")[:8] or "AX").ljust(8)[:8]

    for n, (start, end) in enumerate(kept, 1):
        src_in = int(round(start * rate))
        src_out = int(round(end * rate))
        dur = max(1, src_out - src_in)
        rec_in, rec_out = record, record + dur
        lines.append(
            f"{n:03d}  {reel} AA/V  C        "
            f"{timecode(src_in, rate)} {timecode(src_out, rate)} "
            f"{timecode(rec_in, rate)} {timecode(rec_out, rate)}"
        )
        lines.append(f"* FROM CLIP NAME: {source.name}")
        lines.append("")
        record = rec_out

    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("\n".join(lines), encoding="utf-8")
    return dst


# --------------------------------------------------------------- cut list ---

def write_cutlist_csv(
    dst: Path,
    kept: list[tuple[float, float]],
    removals: list[dict],
    fps: float,
) -> Path:
    rate = int(round(fps)) or 25
    dst.parent.mkdir(parents=True, exist_ok=True)
    with open(dst, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["kind", "n", "source_in", "source_out", "timeline_in",
                    "timeline_out", "seconds", "note"])
        offset = 0.0
        for n, (start, end) in enumerate(kept, 1):
            w.writerow([
                "keep", n, timecode(round(start * rate), rate),
                timecode(round(end * rate), rate),
                timecode(round(offset * rate), rate),
                timecode(round((offset + end - start) * rate), rate),
                round(end - start, 3), "",
            ])
            offset += end - start
        for n, r in enumerate(removals, 1):
            w.writerow([
                "cut", n, timecode(round(r["start"] * rate), rate),
                timecode(round(r["end"] * rate), rate), "", "",
                round(r["end"] - r["start"], 3), r.get("kind", ""),
            ])
    return dst


def export_all(
    out_dir: Path,
    stem: str,
    title: str,
    source: Path,
    kept: list[tuple[float, float]],
    removals: list[dict],
    fps: float,
    width: int,
    height: int,
    source_duration: float,
    has_audio: bool = True,
) -> dict[str, str]:
    """Write all three and report what landed where."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, str] = {}
    try:
        written["fcpxml"] = str(write_fcpxml(
            out_dir / f"{stem}.fcpxml", title, source, kept, fps,
            width, height, source_duration, has_audio,
        ))
    except Exception as exc:
        written["fcpxml_error"] = str(exc)
    try:
        written["edl"] = str(write_edl(out_dir / f"{stem}.edl", title, source, kept, fps))
    except Exception as exc:
        written["edl_error"] = str(exc)
    try:
        written["cutlist"] = str(write_cutlist_csv(
            out_dir / f"{stem} cuts.csv", kept, removals, fps,
        ))
    except Exception as exc:
        written["cutlist_error"] = str(exc)
    return written
