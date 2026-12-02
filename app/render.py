"""One ffmpeg pass: trim, crossfade, concat, normalize, encode.

Why one pass matters on the hardware this targets: each extra encode of a
3-minute 1080p clip costs roughly a minute of CPU on an 8 GB machine with no
GPU. Building the whole edit as a single filter graph means one minute, not
four.

The audio/video sync trick is in `build_filter_complex`: video segments are a
hard concat, while audio segments are crossfaded. A crossfade normally
*shortens* the result by the fade length, which would drift audio against
video on every cut. So each audio segment's tail is extended into the region
being removed by exactly the fade length, and the fade eats the extension.
Total audio length then equals total video length, exactly.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from . import media, music
from .config import LOUDNESS_TARGET_LUFS, Hardware, Settings
from .cutplan import CutPlan
from .music import MusicConfig


def build_filter_complex(
    plan: CutPlan,
    has_audio: bool,
    source_duration: float,
    scale_height: int | None = None,
    normalize_loudness: bool = True,
    crop: tuple[int, int, int | str, int | str] | None = None,
    out_size: tuple[int, int] | None = None,
    subtitle_file: str = "",
    music_cfg: "MusicConfig | None" = None,
    music_input: int = 1,
    crop_eval: bool = False,
    music_key_db: float = 0.0,
    overlays: list | None = None,
    overlay_input: int = 1,
) -> tuple[str, list[str]]:
    """Return (filter_complex, output map arguments).

    Order matters: cuts, then reframe, then scale, then captions. Captions go
    last so their size is measured against the final frame — burn them before
    a 9:16 crop and they get cropped too.
    """
    kept = plan.kept
    if not kept:
        raise ValueError("Nothing to render — every segment was cut.")

    n = len(kept)
    parts: list[str] = []

    for i, (s, e) in enumerate(kept):
        parts.append(
            f"[0:v]trim=start={s:.6f}:end={e:.6f},setpts=PTS-STARTPTS[v{i}]"
        )

    if n == 1:
        vlast = "v0"
    else:
        vins = "".join(f"[v{i}]" for i in range(n))
        parts.append(f"{vins}concat=n={n}:v=1:a=0[vcat]")
        vlast = "vcat"

    if crop:
        cw, ch, cx, cy = crop
        if isinstance(cx, str) or isinstance(cy, str):
            # A keyframed pan. Two things matter here:
            #  * single quotes — the expressions contain commas, and a bare
            #    comma inside a filtergraph starts the next filter. Quoting
            #    the option value is the documented escape, and it survives
            #    being handed straight to the OS with no shell in between.
            #  * eval — older ffmpeg evaluates crop's x/y once at startup
            #    unless told `eval=frame`, which would freeze the pan on its
            #    first value. ffmpeg 9 dropped the option and made expressions
            #    per-frame always, so passing it there is a hard error. The
            #    caller asks this build which world it is in; see
            #    media.filter_supports.
            ev = ":eval=frame" if crop_eval else ""
            parts.append(
                f"[{vlast}]crop=w={cw}:h={ch}:x='{cx}':y='{cy}'{ev}[vcrop]"
            )
        else:
            parts.append(f"[{vlast}]crop={cw}:{ch}:{cx}:{cy}[vcrop]")
        vlast = "vcrop"

    if out_size:
        parts.append(f"[{vlast}]scale={out_size[0]}:{out_size[1]}:flags=bicubic[vscaled]")
        vlast = "vscaled"
    elif scale_height:
        parts.append(f"[{vlast}]scale=-2:{scale_height}:flags=bicubic[vscaled]")
        vlast = "vscaled"

    if subtitle_file:
        # Bare filename: ffmpeg runs with cwd set to the file's directory.
        parts.append(f"[{vlast}]subtitles={subtitle_file}[vsub]")
        vlast = "vsub"

    # Overlays go on last, after the captions, so a full-frame question card
    # covers everything including them. The other way round would burn caption
    # text on top of a card that is meant to replace the picture entirely.
    #
    # Each overlay is a single still, which ffmpeg decodes once and holds, and
    # `enable` decides when it is drawn. A disabled overlay filter passes the
    # frame through, so a video with thirty overlays still only composites the
    # two or three that are actually on screen at any moment.
    for oi, inst in enumerate(overlays or []):
        label = f"vov{oi}"
        parts.append(
            f"[{vlast}][{overlay_input + oi}:v]"
            f"overlay=x={inst.x}:y={inst.y}:"
            f"enable='between(t\\,{inst.start:.3f}\\,{inst.end:.3f})'[{label}]"
        )
        vlast = label

    parts.append(f"[{vlast}]format=yuv420p[vout]")

    maps = ["-map", "[vout]"]

    if has_audio:
        for i, (s, e) in enumerate(kept):
            extend = plan.xfades[i] if i < n - 1 else 0.0
            end = min(e + extend, source_duration)
            parts.append(
                f"[0:a]atrim=start={s:.6f}:end={end:.6f},asetpts=PTS-STARTPTS[a{i}]"
            )

        cur = "a0"
        for i in range(1, n):
            d = plan.xfades[i - 1]
            nxt = f"ax{i}"
            # qsin keeps constant power across the fade, so the join doesn't dip.
            parts.append(
                f"[{cur}][a{i}]acrossfade=d={d:.6f}:c1=qsin:c2=qsin[{nxt}]"
            )
            cur = nxt

        # Music goes in before loudness normalisation so the final level is
        # measured on the finished mix, not on the voice alone.
        if music_cfg is not None and music_cfg.active:
            music_parts, cur = music.build_chain(
                music_cfg, plan.output_duration, cur, music_input,
                key_db=music_key_db,
            )
            parts.extend(music_parts)

        if normalize_loudness:
            parts.append(
                f"[{cur}]loudnorm=I={LOUDNESS_TARGET_LUFS}:TP=-1.5:LRA=11,"
                f"aresample=48000[aout]"
            )
        else:
            parts.append(f"[{cur}]aresample=48000[aout]")
        maps += ["-map", "[aout]"]

    return ";".join(parts), maps


def render(
    source: Path,
    plan: CutPlan,
    out_path: Path,
    probe: media.Probe,
    hardware: Hardware,
    settings: Settings | None = None,
    progress: Callable[[float, str], None] | None = None,
    cancel: Callable[[], bool] | None = None,
    normalize_loudness: bool = True,
    crop: tuple[int, int, int | str, int | str] | None = None,
    out_size: tuple[int, int] | None = None,
    subtitle_path: Path | None = None,
    music_cfg: MusicConfig | None = None,
    music_key_db: float = 0.0,
    overlays: list | None = None,
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)

    scale_height = None
    if not out_size and probe.height and probe.height > hardware.max_output_height:
        scale_height = hardware.max_output_height

    # Input order decides the stream indexes the filter graph refers to: the
    # source is 0, music (when there is any) is 1, and the overlay stills
    # follow. Worked out before the graph is built, because the graph names
    # those indexes.
    has_music = bool(music_cfg is not None and music_cfg.active and probe.has_audio)
    overlay_input = 2 if has_music else 1

    fc, maps = build_filter_complex(
        plan,
        has_audio=probe.has_audio,
        source_duration=probe.duration or plan.source_duration,
        scale_height=scale_height,
        normalize_loudness=normalize_loudness,
        crop=crop,
        out_size=out_size,
        subtitle_file=subtitle_path.name if subtitle_path else "",
        music_cfg=music_cfg,
        music_input=1,
        music_key_db=music_key_db,
        overlays=overlays,
        overlay_input=overlay_input,
        crop_eval=(
            bool(crop)
            and (isinstance(crop[2], str) or isinstance(crop[3], str))
            and media.filter_supports("crop", "eval", settings)
        ),
    )

    args = ["-i", str(source)]
    if has_music:
        args += music.input_args(music_cfg)
    for inst in (overlays or []):
        args += ["-i", str(inst.path)]
    args += [
        "-filter_complex", fc,
        *maps,
        "-c:v", "libx264",
        "-preset", hardware.encode_preset,
        "-crf", "20",
    ]
    if 10.0 <= probe.fps <= 120.0:
        # Force CFR output: trim+concat on a variable-frame-rate source (phone
        # and screen recordings especially) otherwise produces drifting
        # timestamps that some editors read as stutter.
        args += ["-r", f"{probe.fps:g}"]
    if probe.has_audio:
        args += ["-c:a", "aac", "-b:a", "160k"]
    else:
        args += ["-an"]
    args += ["-movflags", "+faststart", str(out_path)]

    media.run_ffmpeg(
        args,
        duration=plan.output_duration,
        progress=progress,
        label="Rendering",
        settings=settings,
        cancel=cancel,
        cwd=subtitle_path.parent if subtitle_path else None,
    )
    return out_path


def write_transcript(
    words: list,
    plan: CutPlan,
    out_path: Path,
) -> Path:
    """Plain-text transcript of what survived, on the output timeline.

    Captions and SRT come in Phase 2; this exists so you can check what the
    edit actually kept without scrubbing the video.
    """
    kept_ranges = plan.kept
    lines: list[str] = []
    offset = 0.0
    for (s, e) in kept_ranges:
        chunk = [w.text for w in words if w.start >= s and w.end <= e]
        if chunk:
            stamp = f"[{int(offset // 60):02d}:{int(offset % 60):02d}]"
            lines.append(f"{stamp} {' '.join(chunk)}")
        offset += e - s
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path
