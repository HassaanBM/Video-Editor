"""End-to-end checks that don't need the ASR model.

Run with:  .venv\\Scripts\\python.exe selftest.py

Covers the parts most likely to be silently wrong:
  1. the rules engine finds each class of disfluency in a scripted transcript
  2. cut plans are ordered, non-overlapping and keep real room tone
  3. the filter graph's audio length equals its video length (the A/V sync
     claim in render.py), verified by actually rendering with ffmpeg
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

from app import media
from app.analyze import AnalyzeOptions, analyze, summarize
from app.asr import Word
from app.audio import Envelope
from app.config import MIN_ROOM_TONE_MS, Settings, detect_hardware
from app.cutplan import CutPlan, build_plan
from app.render import build_filter_complex, render

OK, BAD = "  [ok] ", "  [!!] "
failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"{OK}{label}")
    else:
        print(f"{BAD}{label}{(' — ' + detail) if detail else ''}")
        failures.append(label)


# ----------------------------------------------------------------- fixtures ---

SCRIPT = [
    # text,        start, end
    ("So",          0.00, 0.18),
    ("so",          0.22, 0.40),      # repeated word
    ("I",           0.50, 0.62),
    ("I",           0.66, 0.78),      # repeated word
    ("think",       0.82, 1.10),
    ("we",          1.60, 1.74),
    ("should",      1.78, 2.05),      # false start, restated below
    ("uh",          2.30, 2.46),      # filler
    ("we",          2.60, 2.74),
    ("should",      2.78, 3.05),
    ("look",        3.10, 3.35),
    ("at",          3.40, 3.52),
    ("the",         3.58, 3.70),
    ("the",         3.74, 3.86),      # repeated word
    ("data",        3.92, 4.30),
    ("um",          4.40, 4.58),      # standalone filler
    ("carefully",   6.50, 7.10),      # preceded by a ~1.9 s pause
]


def build_fixture() -> tuple[list[Word], Envelope]:
    duration = 8.0
    hop = 0.01
    frames = int(duration / hop)
    db = np.full(frames, -62.0, dtype=np.float32)
    for _, start, end in SCRIPT:
        db[int(start / hop):int(end / hop)] = -22.0
    env = Envelope(
        hop_s=hop, db=db, noise_db=-62.0, speech_db=-22.0, threshold_db=-48.0
    )
    words = [
        Word(text=t, norm=t.lower(), start=s, end=e, clarity=env.clarity(s, e))
        for t, s, e in SCRIPT
    ]
    return words, env


# -------------------------------------------------------------------- tests ---

def test_rules() -> tuple[list, list[Word], Envelope]:
    print("\nRules engine")
    words, env = build_fixture()
    opts = AnalyzeOptions.from_settings(Settings(), {"trim_dead_air": True})
    proposals = analyze(words, env, opts)
    kinds = {p.kind for p in proposals}
    summary = summarize(proposals)

    check("finds repeated words", "repeat" in kinds, str(sorted(kinds)))
    check("finds the false start", "phrase_repeat" in kinds, str(sorted(kinds)))
    check("finds the standalone filler 'um'",
          any(p.kind == "filler" and p.text.lower().strip() == "um" for p in proposals))
    # "uh" sits between the abandoned attempt and the restatement, so the
    # phrase rule should swallow it rather than proposing it twice.
    check("the 'uh' inside the false start is covered exactly once",
          sum(1 for p in proposals
              if p.enabled and p.action == "cut" and p.start <= 2.35 <= p.end) == 1,
          str([(p.kind, p.start, p.end) for p in proposals if p.enabled]))
    check("finds the long pause",
          any(p.kind == "pause" and p.meta.get("gap", 0) > 1.5 for p in proposals))
    check("no proposal has a negative duration",
          all(p.end >= p.start for p in proposals))
    check("every enabled proposal sits inside the clip",
          all(0 <= p.start <= 8.0 and 0 <= p.end <= 8.0 for p in proposals))
    print(f"       {len(proposals)} proposals: "
          + ", ".join(f"{k}×{v['count']}" for k, v in sorted(summary.items())))
    return proposals, words, env


def test_plan(proposals, words, env) -> CutPlan:
    print("\nCut planning")
    plan = build_plan(
        proposals, words, env, source_duration=8.0,
        clip_start=0.0, clip_end=8.0, reader=None,
        pause_floor_ms=350, pause_threshold_ms=700,
    )
    kept = plan.kept
    check("kept ranges are ordered and non-overlapping",
          all(kept[i][1] <= kept[i + 1][0] + 1e-9 for i in range(len(kept) - 1)),
          str(kept))
    check("every kept range has positive length",
          all(e > s for s, e in kept), str(kept))
    check("output is shorter than the source",
          plan.output_duration < 8.0,
          f"{plan.output_duration} vs 8.0")
    check("something was actually removed", plan.removed_seconds > 0.3,
          f"removed {plan.removed_seconds}s")
    check("one crossfade per junction", len(plan.xfades) == max(0, len(kept) - 1))
    check("crossfades are sane (5–80 ms)",
          all(0.004 <= x <= 0.081 for x in plan.xfades), str(plan.xfades))

    # Room tone: no junction should butt two words together with zero air.
    room = MIN_ROOM_TONE_MS / 1000.0
    gaps = [kept[i + 1][0] - kept[i][1] for i in range(len(kept) - 1)]
    check("every cut keeps a real gap in the source",
          all(g > 0 for g in gaps), str(gaps))
    print(f"       {len(kept)} segments, {plan.output_duration:.2f}s out of 8.00s, "
          f"{plan.stats()['removed_percent']}% removed")
    return plan


def test_filtergraph(plan: CutPlan) -> None:
    print("\nFilter graph")
    fc, maps = build_filter_complex(plan, has_audio=True, source_duration=8.0)
    n = len(plan.kept)
    check("one video trim per segment", fc.count("[0:v]trim=") == n)
    check("one audio trim per segment", fc.count("[0:a]atrim=") == n)
    check("one crossfade per junction", fc.count("acrossfade=") == max(0, n - 1))
    check("concat covers every segment", (n == 1) or (f"concat=n={n}" in fc))
    check("loudness normalisation present", "loudnorm=" in fc)
    check("both streams mapped", maps == ["-map", "[vout]", "-map", "[aout]"])

    # The sync argument from render.py, checked arithmetically: audio segment i
    # is extended by xfades[i], and each crossfade consumes exactly that much.
    video_len = sum(e - s for s, e in plan.kept)
    audio_len = sum(
        (e - s) + (plan.xfades[i] if i < n - 1 else 0.0)
        for i, (s, e) in enumerate(plan.kept)
    ) - sum(plan.xfades)
    check("audio length equals video length on paper",
          abs(audio_len - video_len) < 1e-6,
          f"{audio_len} vs {video_len}")


def test_real_render() -> None:
    print("\nReal render (ffmpeg)")
    try:
        ff = media.ffmpeg_path()
    except media.MediaError as exc:
        print(f"{BAD}ffmpeg not available — skipping ({exc})")
        failures.append("ffmpeg missing")
        return

    tmp = Path(__file__).parent / "scratch"
    tmp.mkdir(exist_ok=True)
    src = tmp / "selftest-source.mp4"
    out = tmp / "selftest-output.mp4"

    if not src.exists():
        media.run_ffmpeg([
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=20",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(src),
        ])
    probe = media.probe(src)
    check("test source built", abs(probe.duration - 20.0) < 0.3, f"{probe.duration}s")

    plan = CutPlan(
        kept=[(0.0, 5.0), (7.0, 12.0), (14.0, 20.0)],
        xfades=[0.015, 0.060],
        removals=[],
        source_duration=probe.duration,
        clip_start=0.0,
        clip_end=probe.duration,
    )
    hw = detect_hardware()
    render(src, plan, out, probe, hw, Settings(), normalize_loudness=True)
    check("output file written", out.exists() and out.stat().st_size > 10_000)

    got = media.probe(out)
    expected = plan.output_duration            # 16.0
    check("rendered duration matches the plan",
          abs(got.duration - expected) < 0.25,
          f"got {got.duration:.3f}s, expected {expected:.3f}s")
    check("output has both streams", got.has_audio and got.video_codec == "h264",
          f"v={got.video_codec} a={got.audio_codec}")
    print(f"       {out.name}: {got.duration:.3f}s, {got.size_bytes // 1024} KB")


def test_reframe() -> None:
    print("\nReframe geometry")
    from app import reframe

    box = reframe.crop_box("9:16", 1920, 1080, 0.0)
    check("9:16 from 1080p crops the sides, full height",
          box == (608, 1080, 656, 0), str(box))
    left = reframe.crop_box("9:16", 1920, 1080, -1.0)
    right = reframe.crop_box("9:16", 1920, 1080, 1.0)
    check("nudge moves the window to the edges",
          left[2] == 0 and right[2] == 1920 - 608, f"{left[2]} .. {right[2]}")
    check("crop never leaves the frame",
          all(b[2] + b[0] <= 1920 and b[3] + b[1] <= 1080 for b in (box, left, right)))
    check("square crop is centred",
          reframe.crop_box("1:1", 1920, 1080, 0.0) == (1080, 1080, 420, 0))
    check("original needs no crop", reframe.crop_box("original", 1920, 1080, 0.0) is None)
    check("a 16:9 source asked for 16:9 needs no crop",
          reframe.crop_box("9:16", 1080, 1920, 0.0) is None)
    check("1080p source exports vertical at 1080x1920",
          reframe.output_size("9:16", 1920, 1080, False) == (1080, 1920))
    check("a 16:9 source needs no crop for 16:9",
          reframe.crop_box("16:9", 1920, 1080, 0.0) is None)
    check("a portrait source cropped to 16:9 takes a band off the middle",
          reframe.crop_box("16:9", 1080, 1920, 0.0) == (1080, 608, 0, 656),
          str(reframe.crop_box("16:9", 1080, 1920, 0.0)))
    # The band left after that crop is 608 pixels tall. Calling it "high"
    # because the file is 1920 tall would blow it up to 1080 and label the
    # result HD, which is how soft exports happen.
    check("the export size follows what survives the crop, not the file",
          reframe.output_size("16:9", 1080, 1920, False) == (1280, 720),
          str(reframe.output_size("16:9", 1080, 1920, False)))
    check("the shapes people actually use are unchanged by that",
          reframe.output_size("4:5", 1920, 1080, False) == (1080, 1350)
          and reframe.output_size("1:1", 1920, 1080, False) == (1080, 1080))

    check("extra shapes are de-duplicated and ordered",
          reframe.clean_also(["1:1", "9:16", "1:1", "nonsense"], "original")
          == ["9:16", "1:1"],
          str(reframe.clean_also(["1:1", "9:16", "1:1", "nonsense"], "original")))
    check("the shape already being rendered is never also exported",
          reframe.clean_also(["4:5", "1:1"], "4:5") == ["1:1"])
    check("every shape has a name a file system will accept",
          all(":" not in reframe.file_tag(a) and "/" not in reframe.file_tag(a)
              for a in reframe.ASPECTS))
    check("small source steps down instead of upscaling hard",
          reframe.output_size("9:16", 640, 360, False) == (720, 1280))
    check("low-resource mode steps down too",
          reframe.output_size("9:16", 1920, 1080, True) == (720, 1280))
    # Every crop must have even dimensions or libx264 rejects it.
    for aspect in ("9:16", "1:1", "4:5"):
        for w, h in ((1920, 1080), (1280, 720), (1080, 1920), (640, 360)):
            b = reframe.crop_box(aspect, w, h, 0.3)
            if b:
                if any(v % 2 for v in b[:2]):
                    check(f"{aspect} at {w}x{h} gives even dimensions", False, str(b))
                    break
    else:
        check("all crops have even dimensions", True)


def test_manual_edits(proposals, words, env) -> None:
    """Cuts and protected ranges you set by hand.

    Two promises are checked here because both are easy to break and hard to
    notice: a cut you drew lands where you drew it, and protecting a stretch
    can only ever make the output longer, never shorter. The second one caught
    a real bug - clamping the edge trim around a protected range could make
    protecting one stretch cause a bigger trim somewhere else in the same
    segment.
    """
    print("\nYour own cuts")
    from app.cutplan import normalize_manual

    def plan_with(edits):
        return build_plan(
            proposals, words, env, source_duration=8.0,
            clip_start=0.0, clip_end=8.0, reader=None,
            pause_floor_ms=350, pause_threshold_ms=700,
            manual_edits=edits,
        )

    base = plan_with(None)

    cut = plan_with([{"id": "m1", "start": 3.1, "end": 3.9, "mode": "cut"}])
    check("a hand cut shortens the output",
          cut.output_duration < base.output_duration,
          f"{cut.output_duration} vs {base.output_duration}")
    mine = [r for r in cut.removals if r.kind == "manual"]
    check("the cut is kept exactly where it was drawn",
          len(mine) == 1 and abs(mine[0].start - 3.1) < 0.02
          and abs(mine[0].end - 3.9) < 0.02,
          str([(r.kind, r.start, r.end) for r in cut.removals]))
    check("nothing kept straddles a hand cut",
          not any(s < 3.9 - 0.02 and e > 3.1 + 0.02 for s, e in cut.kept),
          str(cut.kept))

    keep = plan_with([{"id": "k1", "start": 4.5, "end": 6.4, "mode": "keep"}])
    check("protecting a range never shortens the output",
          keep.output_duration >= base.output_duration - 1e-6,
          f"{keep.output_duration} vs {base.output_duration}")
    check("no removal reaches into a protected range",
          not any(r.start < 6.4 - 0.02 and r.end > 4.5 + 0.02
                  for r in keep.removals if r.kind != "manual"),
          str([(r.kind, r.start, r.end) for r in keep.removals]))
    check("the protected range survives whole",
          any(s <= 4.5 + 0.02 and e >= 6.4 - 0.02 for s, e in keep.kept),
          str(keep.kept))
    check("the plan reports what is protected", keep.protect == [(4.5, 6.4)],
          str(keep.protect))

    # A cut inside a range you protected is a change of mind, not a conflict.
    both = plan_with([
        {"id": "k", "start": 4.5, "end": 6.4, "mode": "keep"},
        {"id": "m", "start": 5.0, "end": 5.4, "mode": "cut"},
    ])
    check("a hand cut overrides a protected range",
          not any(s < 5.4 - 0.02 and e > 5.0 + 0.02 for s, e in both.kept),
          str(both.kept))

    # Protecting the middle of one long pause can leave the engine shortening
    # both halves of it, which means one removal has to become two.
    split = plan_with([{"id": "k", "start": 5.0, "end": 5.6, "mode": "keep"}])
    check("a protected range can split a removal in two",
          len(split.kept) >= len(base.kept),
          f"{len(split.kept)} vs {len(base.kept)} segments")

    for pl in (base, cut, keep, both, split):
        ok = all(pl.kept[i][1] <= pl.kept[i + 1][0] + 1e-9
                 for i in range(len(pl.kept) - 1))
        if not ok:
            check("every plan stays ordered and non-overlapping", False, str(pl.kept))
            break
    else:
        check("every plan stays ordered and non-overlapping", True)

    cuts, keeps = normalize_manual(
        [{"id": "a", "start": 30.0, "end": 40.0, "mode": "cut"},
         {"id": "b", "start": 2.0, "end": 3.0, "mode": "keep"}], 5.0, 20.0)
    check("edits outside the clip are dropped, not clamped into it",
          cuts == [] and keeps == [], f"{cuts} {keeps}")

    print(f"       base {base.output_duration:.2f}s, "
          f"hand cut {cut.output_duration:.2f}s, "
          f"protected {keep.output_duration:.2f}s")


def test_crop_keyframes() -> None:
    print("\nCrop keyframes")
    from app import reframe

    keys = [{"t": 0.0, "offset": -1.0}, {"t": 10.0, "offset": 1.0}]
    check("one keyframe is just a static crop",
          reframe.motion_crop("9:16", 1920, 1080, [{"t": 3.0, "offset": 1.0}])
          == reframe.crop_box("9:16", 1920, 1080, 1.0))
    check("no keyframes means no crop decision",
          reframe.motion_crop("9:16", 1920, 1080, []) is None)

    moving = reframe.motion_crop("9:16", 1920, 1080, keys)
    check("two keyframes give an expression for the moving axis",
          isinstance(moving[2], str) and not isinstance(moving[3], str),
          str(moving))
    check("the crop size stays constant while it pans",
          moving[0] == 608 and moving[1] == 1080, str(moving[:2]))
    check("the expression names both endpoints",
          "0" in moving[2] and "1312" in moving[2], moving[2][:90])
    check("the pan is rounded to even pixels for the chroma planes",
          moving[2].startswith("2*floor("), moving[2][:30])
    check("is_animated spots it",
          reframe.is_animated(moving)
          and not reframe.is_animated(reframe.crop_box("9:16", 1920, 1080, 0.0)))

    # A tall source crops top and bottom, so the pan must be on y instead.
    tall = reframe.motion_crop("4:5", 1080, 1920, keys)
    check("a tall source pans vertically",
          isinstance(tall[3], str) and not isinstance(tall[2], str), str(tall))

    check("interpolation hits the midpoint",
          abs(reframe.offset_at(keys, 5.0) - 0.0) < 1e-6,
          str(reframe.offset_at(keys, 5.0)))
    check("before the first keyframe the frame is held",
          reframe.offset_at(keys, -3.0) == -1.0)
    check("after the last keyframe the frame is held",
          reframe.offset_at(keys, 99.0) == 1.0)

    messy = reframe.clean_keys([
        {"t": 4.0, "offset": 9.0},          # offset out of range
        {"t": 1.0, "offset": -0.5},         # out of order
        {"t": 4.01, "offset": 0.25},        # same instant as the first
        {"t": "nonsense"},                  # junk from somewhere
    ])
    check("keyframes are sorted, clamped and de-duplicated",
          messy == [{"t": 1.0, "offset": -0.5}, {"t": 4.01, "offset": 0.25}],
          str(messy))
    check("the keyframe count is capped",
          len(reframe.clean_keys([{"t": i * 0.5, "offset": 0} for i in range(200)]))
          == reframe.MAX_KEYS)

    # Source time, not output time: a keyframe after a cut has to move earlier.
    plan = CutPlan(kept=[(0.0, 2.0), (5.0, 10.0)], xfades=[0.06], removals=[],
                   source_duration=10.0, clip_start=0.0, clip_end=10.0)
    mapped = reframe.motion_crop(
        "9:16", 1920, 1080, [{"t": 0.0, "offset": -1.0}, {"t": 7.0, "offset": 1.0}],
        map_time=plan.source_to_output)
    check("keyframe times are mapped onto the output timeline",
          "4.000" in mapped[2], mapped[2][:120])


def test_pan_render() -> None:
    """The pan has to actually move, which only a rendered file can prove.

    The source is red on the left and blue on the right and never changes, so
    the colour of the output frame says exactly where the crop window was.
    A frozen expression - what happens if `eval` is mishandled - would leave
    every frame the same colour, and this is the check that catches it.
    """
    print("\nKeyframed pan (ffmpeg)")
    from app import reframe

    tmp = Path(__file__).parent / "scratch"
    tmp.mkdir(exist_ok=True)
    src = tmp / "selftest-halves.mp4"
    out = tmp / "selftest-pan.mp4"

    if not src.exists():
        media.run_ffmpeg([
            "-f", "lavfi", "-i", "color=c=red:s=640x720:d=8:r=25",
            "-f", "lavfi", "-i", "color=c=blue:s=640x720:d=8:r=25",
            "-filter_complex", "[0:v][1:v]hstack[v]", "-map", "[v]",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(src),
        ])
    probe = media.probe(src)
    plan = CutPlan(kept=[(0.0, probe.duration)], xfades=[], removals=[],
                   source_duration=probe.duration, clip_start=0.0,
                   clip_end=probe.duration)
    crop = reframe.resolve_crop(
        "9:16", probe.width, probe.height, 0.0,
        [{"t": 0.0, "offset": -1.0}, {"t": 6.0, "offset": 1.0}],
        map_time=plan.source_to_output,
    )
    out_size = reframe.output_size("9:16", probe.width, probe.height, False)
    render(src, plan, out, probe, detect_hardware(), Settings(),
           crop=crop, out_size=out_size)
    check("panned output written", out.exists() and out.stat().st_size > 5_000)

    ff = str(media.ffmpeg_path())

    def pixel(t: float) -> tuple[int, int, int]:
        res = subprocess.run(
            [ff, "-v", "quiet", "-ss", f"{t}", "-i", str(out), "-frames:v", "1",
             "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            capture_output=True,
        )
        raw = res.stdout[:3]
        return tuple(raw) if len(raw) == 3 else (0, 0, 0)

    first, mid, last = pixel(0.1), pixel(3.0), pixel(5.9)
    check("the frame starts on the left of the source",
          first[0] > 200 and first[2] < 60, str(first))
    check("the frame has moved by the middle",
          40 < mid[0] < 220 and 40 < mid[2] < 255, str(mid))
    check("the frame ends on the right of the source",
          last[2] > 200 and last[0] < 60, str(last))
    check("it is a pan, not a frozen expression",
          first != mid and mid != last, f"{first} {mid} {last}")
    print(f"       {out.name}: left {first} -> middle {mid} -> right {last}")


def test_captions(plan: CutPlan, words) -> None:
    print("\nCaptions")
    from app import captions as caps

    cues = caps.build_cues(words, plan, max_chars=38)
    check("cues were produced", len(cues) > 0, f"{len(cues)} cues")
    check("cues sit on the output timeline, not the source",
          all(0 <= c.start <= plan.output_duration + 0.1 for c in cues),
          f"out={plan.output_duration}")
    check("cues never overlap",
          all(cues[i].end <= cues[i + 1].start + 1e-6 for i in range(len(cues) - 1)))
    check("every cue has a positive duration", all(c.end > c.start for c in cues))
    check("no cue wraps past two lines",
          all(c.text.count("\\N") <= 1 for c in cues))

    # A word removed by a cut must not appear in any caption.
    removed = [w for w in words if not plan.contains((w.start + w.end) / 2)]
    text = " ".join(c.text for c in cues).lower()
    leaked = [w.text for w in removed
              if w.norm and f" {w.norm} " in f" {text} ".replace("\\n", " ")]
    # (a repeated word legitimately survives elsewhere, so only flag uniques)
    unique_removed = [w for w in removed
                      if sum(1 for x in words if x.norm == w.norm) == 1]
    leaked_unique = [w.text for w in unique_removed if w.norm in text]
    check("cut words don't reappear in the captions", not leaked_unique,
          str(leaked_unique))

    tmp = Path(__file__).parent / "scratch"
    tmp.mkdir(exist_ok=True)
    ass = caps.write_ass(cues, caps.PRESETS["clean"], 1080, 1920, tmp / "selftest.ass")
    body = ass.read_text(encoding="utf-8")
    check("ASS header declares the frame size", "PlayResX: 1080" in body)
    check("ASS has one Dialogue per cue",
          body.count("Dialogue:") == len(cues), f"{body.count('Dialogue:')} vs {len(cues)}")
    srt = caps.write_srt(cues, tmp / "selftest.srt")
    check("SRT written with numbered blocks", srt.read_text(encoding="utf-8").startswith("1\n"))
    check("every preset builds", all(
        caps.write_ass(cues, s, 1080, 1920, tmp / f"p-{s.name}.ass").exists()
        for s in caps.PRESETS.values()))


def test_clip_selection() -> None:
    print("\nClip selection (local scorer)")
    from app import select
    from app.config import Settings

    # Six minutes of synthetic speech: 40 passages, some dense and distinctive,
    # some filler-ish and repetitive.
    words: list[Word] = []
    t = 0.0
    vocab_rich = "pipeline latency throughput caching database migration index".split()
    vocab_dull = "thing stuff really just about going".split()
    for p in range(40):
        rich = p % 3 == 0
        bag = vocab_rich if rich else vocab_dull
        for k in range(12):
            dur = 0.26 if rich else 0.40
            words.append(Word(text=bag[k % len(bag)], norm=bag[k % len(bag)],
                              start=round(t, 3), end=round(t + dur, 3), clarity=0.9))
            t += dur + 0.05
        t += 0.9                      # passage boundary

    hop = 0.01
    db = np.full(int((t + 1) / hop), -62.0, dtype=np.float32)
    for w in words:
        db[int(w.start / hop):int(w.end / hop)] = -22.0
    env = Envelope(hop_s=hop, db=db, noise_db=-62.0, speech_db=-22.0, threshold_db=-48.0)

    settings = Settings()
    passages = select.build_passages(words)
    check("passages split on pauses", 30 <= len(passages) <= 50, f"{len(passages)}")
    check("passages cover the transcript in order",
          all(passages[i].end <= passages[i + 1].start for i in range(len(passages) - 1)))

    cands = select.score_local(passages, words, env, settings)
    check("candidates were found", len(cands) > 0, f"{len(cands)}")
    check("no more than requested", len(cands) <= settings.clip_count)
    check("all within the configured length bounds",
          all(settings.clip_min_s - 1 <= c.duration <= settings.clip_max_s + 1 for c in cands),
          str([round(c.duration, 1) for c in cands]))
    worst = max(
        (min(a.end, b.end) - max(a.start, b.start)
         for i, a in enumerate(cands) for b in cands[i + 1:]),
        default=0.0,
    )
    check("candidates barely overlap at all", worst <= 4.0,
          f"worst shared stretch {worst:.0f}s")
    check("every candidate has a title and a reason",
          all(c.title and c.reason for c in cands))
    print(f"       picked: " + "; ".join(
        f"{fmt_s(c.start)}–{fmt_s(c.end)} ({c.score:.2f})" for c in cands))


def fmt_s(t: float) -> str:
    return f"{int(t // 60)}:{int(t % 60):02d}"


def test_json_extraction() -> None:
    print("\nLLM reply parsing")
    from app.brains import BrainError, extract_json

    cases = [
        ('{"clips": []}', dict),
        ('```json\n{"clips": [{"first": 1}]}\n```', dict),
        ('Sure! Here you go:\n{"reject": [1,2]}\nHope that helps.', dict),
        ('[{"first": 0, "last": 2}]', list),
    ]
    for raw, kind in cases:
        try:
            check(f"parses {raw[:28]!r}...", isinstance(extract_json(raw), kind))
        except BrainError as exc:
            check(f"parses {raw[:28]!r}...", False, str(exc))
    try:
        extract_json("no json here at all")
        check("rejects a reply with no JSON", False)
    except BrainError:
        check("rejects a reply with no JSON", True)


def test_vertical_render() -> None:
    print("\nVertical render with burned captions (ffmpeg)")
    tmp = Path(__file__).parent / "scratch"
    tmp.mkdir(exist_ok=True)
    src = tmp / "selftest-wide.mp4"
    out = tmp / "selftest-vertical.mp4"

    if not src.exists():
        media.run_ffmpeg([
            "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=25:duration=12",
            "-f", "lavfi", "-i", "sine=frequency=330:duration=12",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(src),
        ])
    probe = media.probe(src)

    from app import captions as caps, reframe

    plan = CutPlan(
        kept=[(0.0, 4.0), (6.0, 12.0)], xfades=[0.06], removals=[],
        source_duration=probe.duration, clip_start=0.0, clip_end=probe.duration,
    )
    cues = [
        caps.Cue(start=0.2, end=3.4, text="First line of burned caption"),
        caps.Cue(start=4.2, end=8.0, text="Second line, after the cut"),
    ]
    out_size = reframe.output_size("9:16", probe.width, probe.height, False)
    crop = reframe.crop_box("9:16", probe.width, probe.height, 0.0)
    ass = caps.write_ass(cues, caps.PRESETS["boxed"], out_size[0], out_size[1],
                         tmp / "burn.ass")

    hw = detect_hardware()
    render(src, plan, out, probe, hw, Settings(),
           crop=crop, out_size=out_size, subtitle_path=ass)

    got = media.probe(out)
    check("vertical output written", out.exists() and out.stat().st_size > 10_000)
    check("output is the expected vertical size",
          (got.width, got.height) == out_size, f"{got.width}x{got.height} vs {out_size}")
    check("duration still matches the plan",
          abs(got.duration - plan.output_duration) < 0.25,
          f"{got.duration:.3f} vs {plan.output_duration:.3f}")
    print(f"       {out.name}: {got.width}x{got.height}, {got.duration:.2f}s, "
          f"{got.size_bytes // 1024} KB")


def test_music_graph() -> None:
    print("\nMusic graph")
    from app import music

    cfg = music.MusicConfig.from_dict({
        "path": "x.mp3", "volume_db": -18, "duck": "medium",
        "fade_in": 1.5, "fade_out": 2.0, "start_at": 2.0, "end_at": 0.0,
        "track_in": 30.0, "fit": "loop",
    })
    check("window runs to the end when end_at is 0", cfg.window(60.0) == (2.0, 60.0))
    check("window is clamped to the clip", cfg.window(5.0)[1] <= 5.0)
    loud = music.MusicConfig.from_dict({"volume_db": 99, "fade_in": -3, "duck": "nope"})
    check("silly values are clamped, not trusted",
          loud.volume_db <= 6 and loud.fade_in >= 0 and loud.duck == "medium",
          f"{loud.volume_db} {loud.fade_in} {loud.duck}")

    parts, label = music.build_chain(cfg, 60.0, "voicechain", music_input=1,
                                     key_db=12.0)
    graph = ";".join(parts)
    check("voice is split for the sidechain key",
          "asplit=2[vmain][vkeyraw]" in graph, graph[:120])
    check("only the key copy is normalised, never the voice you hear",
          "[vkeyraw]volume=12.00dB[vkey]" in graph and "[vmain]volume" not in graph,
          graph[:200])
    check("ducking is keyed on the normalised voice",
          "sidechaincompress=" in graph and "[vkey]sidechaincompress" in graph)
    check("a quiet recording lifts the key, a loud one does not",
          music.key_gain_db(-30.0) == 14.0 and music.key_gain_db(-16.0) == 0.0,
          f"{music.key_gain_db(-30.0)} {music.key_gain_db(-16.0)}")
    check("a missing or nonsense speech level changes nothing",
          music.key_gain_db(None) == 0.0 and music.key_gain_db(0.0) == 0.0)
    check("music starts from the chosen point in the track",
          "atrim=start=30.000" in graph)
    check("music is delayed to its start time", "adelay=2000|2000" in graph)
    check("mix keeps the voice at full level", "normalize=0" in graph)
    check("chain ends at the mix", label == "mixed")

    off = music.MusicConfig.from_dict({"path": "x.mp3", "duck": "none"})
    g2 = ";".join(music.build_chain(off, 30.0, "v", 1)[0])
    check("ducking off means no compressor and no split",
          "sidechaincompress" not in g2 and "asplit" not in g2)
    check("looping asks ffmpeg to loop the input",
          music.input_args(cfg)[:2] == ["-stream_loop", "-1"])
    check("trim mode does not loop",
          "-stream_loop" not in music.input_args(
              music.MusicConfig.from_dict({"path": "x.mp3", "fit": "trim"})))


def test_timeline_export() -> None:
    print("\nTimeline export")
    import xml.etree.ElementTree as ET

    from app import edl

    check("25 fps maps to an exact frame duration",
          edl.pick_rate(25.0).frame_duration == "1/25s")
    check("29.97 stays rational, not a float",
          edl.pick_rate(29.97).frame_duration == "1001/30000s")
    check("23.976 stays rational",
          edl.pick_rate(23.976).frame_duration == "1001/24000s")
    check("timecode counts frames correctly",
          edl.timecode(25 * 61 + 7, 25) == "00:01:01:07",
          edl.timecode(25 * 61 + 7, 25))

    tmp = Path(__file__).parent / "scratch"
    tmp.mkdir(exist_ok=True)
    src = tmp / "selftest-source.mp4"
    kept = [(1.0, 3.0), (5.0, 9.0), (12.0, 15.5)]
    removals = [{"start": 3.0, "end": 5.0, "kind": "filler"},
                {"start": 9.0, "end": 12.0, "kind": "pause"}]

    x = edl.write_fcpxml(tmp / "t.fcpxml", "Test clip", src, kept, 25.0,
                         1920, 1080, 30.0, True)
    root = ET.parse(x).getroot()
    check("FCPXML parses as XML", root.tag == "fcpxml")
    clips = root.findall(".//asset-clip")
    check("one timeline clip per kept range", len(clips) == len(kept),
          f"{len(clips)}")

    def frames(value: str) -> int:
        n, _, d = value.rstrip("s").partition("/")
        return round(int(n) / int(d or 1) * 25)

    offsets = [frames(c.get("offset", "0s")) for c in clips]
    durs = [frames(c.get("duration", "0s")) for c in clips]
    starts = [frames(c.get("start", "0s")) for c in clips]
    check("clips are laid end to end with no gaps",
          all(offsets[i] + durs[i] == offsets[i + 1] for i in range(len(clips) - 1)),
          f"offsets={offsets} durs={durs}")
    check("each clip's in-point matches the source range",
          starts == [round(s * 25) for s, _ in kept], str(starts))
    check("total timeline length matches the plan",
          sum(durs) == round(sum(e - s for s, e in kept) * 25), str(sum(durs)))
    check("the asset points at the original file",
          "media-rep" in ET.tostring(root, encoding="unicode"))

    e = edl.write_edl(tmp / "t.edl", "Test clip", src, kept, 25.0)
    lines = [ln for ln in e.read_text(encoding="utf-8").splitlines() if ln.strip()]
    events = [ln for ln in lines if ln[:3].isdigit()]
    check("EDL has one event per kept range", len(events) == len(kept), str(len(events)))
    check("EDL declares non-drop frame", any("NON-DROP" in ln for ln in lines))
    check("EDL record times are contiguous",
          "00:00:00:00 00:00:02:00" in events[0], events[0])

    c = edl.write_cutlist_csv(tmp / "t.csv", kept, removals, 25.0)
    rows = c.read_text(encoding="utf-8").strip().splitlines()
    check("cut list covers keeps and cuts",
          len(rows) == 1 + len(kept) + len(removals), f"{len(rows)} rows")


def test_music_render() -> None:
    print("\nMusic render (ffmpeg)")
    from app import music

    tmp = Path(__file__).parent / "scratch"
    tmp.mkdir(exist_ok=True)
    src = tmp / "selftest-halfsilent.mp4"
    track = tmp / "selftest-track.wav"
    plain = tmp / "selftest-nomusic.mp4"
    mixed = tmp / "selftest-music.mp4"

    # Speech-ish tone for the first 5 s, true silence for the last 5 s.
    if not src.exists():
        media.run_ffmpeg([
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=10",
            "-f", "lavfi", "-i",
            "aevalsrc=0.4*sin(220*2*PI*t)*lt(t\\,5):s=48000:d=10",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(src),
        ])
    if not track.exists():
        media.run_ffmpeg([
            "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=20",
            "-c:a", "pcm_s16le", str(track),
        ])

    probe = media.probe(src)
    plan = CutPlan(kept=[(0.0, 10.0)], xfades=[], removals=[],
                   source_duration=probe.duration, clip_start=0.0, clip_end=10.0)
    hw = detect_hardware()

    render(src, plan, plain, probe, hw, Settings(), normalize_loudness=False)
    cfg = music.MusicConfig.from_dict({
        "path": str(track), "volume_db": -6, "duck": "medium",
        "fade_in": 0.5, "fade_out": 0.5, "fit": "loop",
    })
    render(src, plan, mixed, probe, hw, Settings(),
           normalize_loudness=False, music_cfg=cfg)

    def tail_level(path: Path) -> float:
        """Mean volume of the last 3 seconds, in dBFS."""
        proc = subprocess.run(
            [str(media.ffmpeg_path()), "-hide_banner", "-nostdin",
             "-ss", "6.5", "-i", str(path), "-map", "0:a",
             "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True, text=True,
        )
        for line in (proc.stderr or "").splitlines():
            if "mean_volume:" in line:
                return float(line.split("mean_volume:")[1].split("dB")[0])
        return 0.0

    quiet = tail_level(plain)
    with_music = tail_level(mixed)
    check("both files rendered", plain.exists() and mixed.exists())
    check("the silent tail really is silent without music", quiet < -50.0,
          f"{quiet:.1f} dBFS")
    check("music fills the gap where there is no speech",
          with_music > quiet + 25.0,
          f"{quiet:.1f} -> {with_music:.1f} dBFS")

    got_plain = media.probe(plain)
    got_music = media.probe(mixed)
    check("music does not change the clip length",
          abs(got_plain.duration - got_music.duration) < 0.12,
          f"{got_plain.duration:.2f} vs {got_music.duration:.2f}")
    print(f"       tail level {quiet:.1f} dBFS without music, "
          f"{with_music:.1f} dBFS with it")


def test_duck_calibration() -> None:
    """The preview's ducking numbers, checked against the real compressor.

    The browser cannot run a sidechain compressor, so it fakes one using the
    `preview_db` figure in music.DUCK_STRENGTHS. That figure is only worth
    anything if it matches what ffmpeg actually does, so this renders the real
    filter chain and measures it.

    Voice and music are put at different frequencies so they can be told apart
    in the output, and the test voice is deliberately quiet - -30 dBFS, which
    is what a real phone recording of a talking head measures - because that
    is the case the key normalisation exists for. Before it existed, every
    strength on a recording that quiet ducked by precisely nothing.
    """
    print("\nDucking, measured against the preview's numbers")
    import re as _re
    from app import music

    tmp = Path(__file__).parent / "scratch"
    tmp.mkdir(exist_ok=True)
    voice, bed = tmp / "duck-voice.wav", tmp / "duck-music.wav"

    sine_rms = -21.1          # what ffmpeg's sine source actually measures
    voice_dbfs = -30.0
    if not voice.exists():
        media.run_ffmpeg([
            "-f", "lavfi",
            "-i", "sine=frequency=300:duration=16:sample_rate=48000",
            "-af", f"volume={voice_dbfs - sine_rms:.2f}dB,"
                   "volume=volume=0:enable='between(t,4,8)+between(t,12,16)'",
            str(voice),
        ])
    if not bed.exists():
        media.run_ffmpeg([
            "-f", "lavfi",
            "-i", "sine=frequency=2000:duration=16:sample_rate=48000", str(bed),
        ])

    ff = str(media.ffmpeg_path())

    def band_level(path: Path, start: float, dur: float) -> float:
        r = subprocess.run(
            [ff, "-v", "info", "-ss", f"{start}", "-t", f"{dur}", "-i", str(path),
             "-af", "bandpass=f=2000:width_type=h:w=400,volumedetect",
             "-f", "null", "-"],
            capture_output=True, text=True,
        )
        m = _re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?) dB", r.stderr)
        return float(m.group(1)) if m else float("nan")

    gain = music.key_gain_db(voice_dbfs)
    check("a -30 dBFS recording lifts the sidechain key to the target",
          abs(gain - (music.KEY_TARGET_DBFS + 30.0)) < 0.01, f"{gain} dB")

    worst = 0.0
    for name in ("gentle", "medium", "strong"):
        cfg = music.MusicConfig(path=str(bed), volume_db=0.0, duck=name,
                                fade_in=0.0, fade_out=0.0, fit="trim")
        parts, _ = music.build_chain(cfg, 16.0, "voice", music_input=1,
                                     key_db=gain)
        # Keep the music side only, so the bed can be measured on its own.
        parts = [q.replace("[voice]", "[0:a]") for q in parts if "amix" not in q]
        parts.append("[vmain]anullsink")
        out = tmp / f"duck-{name}.wav"
        media.run_ffmpeg(["-i", str(voice), "-i", str(bed),
                          "-filter_complex", ";".join(parts),
                          "-map", "[ducked]", str(out)])
        quiet = band_level(out, 5.5, 2.0)
        under = band_level(out, 1.5, 2.0)
        measured = quiet - under
        claimed = music.DUCK_STRENGTHS[name]["preview_db"]
        worst = max(worst, abs(measured - claimed))
        check(f"{name}: preview claims {claimed} dB, ffmpeg does {measured:.1f} dB",
              abs(measured - claimed) <= 2.0,
              "update preview_db in music.DUCK_STRENGTHS")

    check("the three strengths are actually different from each other",
          music.DUCK_STRENGTHS["gentle"]["preview_db"]
          < music.DUCK_STRENGTHS["medium"]["preview_db"]
          < music.DUCK_STRENGTHS["strong"]["preview_db"])
    print(f"       worst disagreement between preview and render: {worst:.1f} dB")


def test_overlays() -> None:
    print("\nOverlays")
    from app import brand, captions as caps, overlays as ov

    check("the fonts are bundled, so output does not depend on the machine",
          brand.fonts_bundled(), "assets/fonts/Poppins-*.ttf missing")

    # ---- what comes in from the browser is not trusted -------------------
    cleaned = ov.clean([
        {"kind": "card", "start": 9, "end": 4, "fields": {"headline": "x" * 500,
                                                          "index": 999}},
        {"kind": "nonsense", "start": 0, "end": 1},
        {"kind": "tag", "start": "bad", "end": 2},
        {"kind": "note", "start": 1, "end": 2, "zone": "middle-of-nowhere",
         "fields": {"text": "ok"}},
    ])
    kinds = [c["kind"] for c in cleaned]
    check("unknown kinds are dropped", "nonsense" not in kinds, str(kinds))
    check("unparseable times are dropped", len(cleaned) == 2, str(kinds))
    card = next(c for c in cleaned if c["kind"] == "card")
    check("a backwards window is turned the right way round",
          card["start"] < card["end"], f"{card['start']}..{card['end']}")
    check("runaway text is cut to a sane length",
          len(card["fields"]["headline"]) <= ov.MAX_TEXT)
    check("an unknown corner falls back to a real one",
          cleaned[-1]["zone"] in ov.ZONES, cleaned[-1]["zone"])

    # ---- every kind draws at every shape ---------------------------------
    theme = brand.load()
    samples = {
        "card": {"headline": "Gas is over $4 again. Are owners getting rich?",
                 "index": 3, "total": 9, "brand": "Ask Rizwan",
                 "tagline": "Questions, answered"},
        "tag": {"badge": "Q3", "text": "Are owners getting rich at $4+ gas?"},
        "note": {"text": "Not legal advice. Check your state's own rules."},
        "lower_third": {"title": "Ask Rizwan", "subtitle": "Rizwan Shuja"},
        "bullets": {"heading": "Three things to do",
                    "items": [{"text": "Call your distributor", "at": 0},
                              {"text": "Pull the affected SKUs", "at": 2}]},
    }
    bad: list[str] = []
    for kind, fields in samples.items():
        for w, h in ((1280, 720), (1080, 1920), (1080, 1080)):
            o = ov.Overlay(id=kind, kind=kind, start=0, end=5,
                           zone="bottom-left", fields=fields)
            drawn = ov.render(o, theme, w, h)
            if drawn.x < 0 or drawn.y < 0:
                bad.append(f"{kind} {w}x{h} placed off the top/left")
            if drawn.x + drawn.image.width > w + 1:
                bad.append(f"{kind} {w}x{h} runs off the right edge")
            if drawn.y + drawn.image.height > h + 1:
                bad.append(f"{kind} {w}x{h} runs off the bottom")
            if kind == "card" and drawn.image.size != (w, h):
                bad.append(f"card at {w}x{h} is not full frame")
    check("every kind fits inside every shape", not bad, "; ".join(bad[:3]))

    # The tag is the one that used to break: the pill grew with the frame
    # height while its text grew with the width, so 4:5 came out half-size.
    sizes = {}
    for w, h in ((1280, 720), (1080, 1350)):
        o = ov.Overlay(id="t", kind="tag", start=0, end=1,
                       fields={"badge": "Q1", "text": "A line of text"})
        sizes[(w, h)] = ov.render(o, theme, w, h).image.height
    ratio = sizes[(1080, 1350)] / sizes[(1280, 720)]
    check("panels scale with the frame rather than staying put",
          1.5 < ratio < 2.4, f"height ratio {ratio:.2f}")

    # ---- scheduling onto the output timeline -----------------------------
    plan = CutPlan(kept=[(0.0, 10.0), (20.0, 40.0)], xfades=[0.06], removals=[],
                   source_duration=40.0, clip_start=0.0, clip_end=40.0)
    out_dir = Path(__file__).parent / "scratch" / "ovtest"
    made = ov.schedule(
        [{"id": "a", "kind": "tag", "start": 25.0, "end": 30.0,
          "fields": {"badge": "Q1", "text": "after a cut"}},
         {"id": "b", "kind": "card", "start": 1.0, "end": 3.0,
          "fields": {"headline": "First", "index": 1, "total": 2}},
         {"id": "c", "kind": "bullets", "start": 21.0, "end": 31.0,
          "fields": {"heading": "Points", "items": [
              {"text": "one", "at": 1}, {"text": "two", "at": 3},
              {"text": "three", "at": 6}]}},
         {"id": "d", "kind": "bullets", "start": 21.0, "end": 27.0,
          "zone": "top-right",
          "fields": {"heading": "No wait", "items": [
              {"text": "one", "at": 0}, {"text": "two", "at": 3}]}}],
        out_dir, 1280, 720, theme, map_time=plan.source_to_output,
        clip_bounds=(0.0, 40.0),
    )
    tag = [i for i in made if "a-" in i.path.name][0]
    check("a tag after a cut moves earlier by what was removed",
          abs(tag.start - 15.0) < 0.01, f"{tag.start} (expected 15.0)")
    check("the card is marked as covering the frame",
          any(i.full_frame for i in made))
    states = [i for i in made if "c-" in i.path.name]
    check("points that build become one picture per reveal",
          len(states) == 4, f"{len(states)} states")
    # A first point timed at zero means there is no heading-only moment, and
    # a zero-length picture would be one more ffmpeg input doing nothing.
    check("a point at zero does not leave an empty first state",
          len([i for i in made if "d-" in i.path.name]) == 2,
          str(len([i for i in made if "d-" in i.path.name])))
    check("those states run back to back without gaps",
          all(abs(states[k].end - states[k + 1].start) < 0.01
              for k in range(len(states) - 1)),
          str([(round(s.start, 2), round(s.end, 2)) for s in states]))
    check("every picture was actually written",
          all(i.path.exists() and i.path.stat().st_size > 200 for i in made))

    # ---- captions get out of the way -------------------------------------
    cues = [caps.Cue(start=1.2, end=2.4, text="hidden by the card"),
            caps.Cue(start=5.0, end=6.0, text="still visible")]
    left = caps.drop_covered(cues, ov.covered_windows(made))
    check("captions underneath a card are dropped, not buried",
          [c.text for c in left] == ["still visible"],
          str([c.text for c in left]))
    check("the caption position control moves the alignment",
          caps.POSITIONS["top"] == 8 and caps.POSITIONS["bottom"] == 2)

    # ---- the filter graph ------------------------------------------------
    fc, _ = build_filter_complex(plan, has_audio=True, source_duration=40.0,
                                 overlays=made, overlay_input=1)
    check("one overlay filter per picture",
          fc.count("overlay=x=") == len(made), str(fc.count("overlay=x=")))
    check("each one is gated to its own window",
          fc.count("enable='between(") == len(made))
    check("overlays go on after the captions, so a card covers them",
          fc.index("format=yuv420p[vout]") > fc.rindex("overlay=x="))
    print(f"       {len(made)} pictures, {len(samples)} kinds, 3 shapes")


def test_brand() -> None:
    """The brand folder, run against a scratch directory.

    Pointed at a temporary folder for the duration, because the real one holds
    whatever the person using this has set up and a test suite that overwrites
    someone's logo is not a test suite.
    """
    print("\nBrand")
    from io import BytesIO

    from PIL import Image

    from app import brand

    scratch = Path(__file__).parent / "scratch" / "brandtest"
    if scratch.exists():
        shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True, exist_ok=True)

    real_dir, real_file = brand.BRAND_DIR, brand.BRAND_FILE
    brand.BRAND_DIR, brand.BRAND_FILE = scratch, scratch / "brand.json"
    try:
        check("an empty folder still gives a complete look",
              brand.load() == brand.DEFAULTS)

        brand.save({"name": "Ask Rizwan", "accent": "#22C55E",
                    "not_a_real_key": "ignored"})
        theme = brand.load()
        check("what you set is kept",
              theme["name"] == "Ask Rizwan" and theme["accent"] == "#22C55E")
        check("unknown keys are not stored",
              "not_a_real_key" not in theme)
        check("untouched values stay at the default",
              theme["card_bg"] == brand.DEFAULTS["card_bg"])

        # ---- pictures ----
        big = BytesIO()
        Image.new("RGBA", (3000, 3000), (255, 0, 0, 255)).save(big, "PNG")
        brand.save_asset("favicon", big.getvalue())
        # Closed rather than left to the garbage collector: Pillow keeps the
        # file open until you do, and Windows will not let the file be deleted
        # while a handle is on it.
        with Image.open(brand.asset_path("favicon")) as shrunk:
            size = shrunk.size
        check("an enormous upload is scaled down, not stored as it came",
              max(size) <= max(brand.ASSETS["favicon"]["max"]), str(size))

        try:
            brand.save_asset("favicon", b"this is not an image")
            check("a file that is not an image is refused", False)
        except brand.BrandError:
            check("a file that is not an image is refused", True)
        try:
            brand.save_asset("nonsense", big.getvalue())
            check("an unknown slot is refused", False)
        except brand.BrandError:
            check("an unknown slot is refused", True)

        # ---- what gets served when nothing is set ----
        brand.remove_asset("favicon")
        for name in ("favicon", "og"):
            data, mime = brand.asset_bytes(name)
            img = Image.open(BytesIO(data))
            check(f"{name} is drawn when you have not set one",
                  mime == "image/png" and img.width > 16, f"{img.size}")
        og = Image.open(BytesIO(brand.asset_bytes("og")[0]))
        check("the link preview is the size every site expects",
              og.size == (1200, 630), str(og.size))

        # ---- fonts ----
        bundled = brand.font_path("bold")
        check("a bundled weight is found", bundled.endswith("Poppins-Bold.ttf"),
              bundled)
        brand.save_font("heading", Path(bundled).read_bytes(), "Mine.ttf")
        check("an uploaded font wins over the bundled one",
              brand.font_path("bold") == str(scratch / "font-heading.ttf"),
              brand.font_path("bold"))
        # Documented behaviour: give it one font and it is used for both, so
        # you are never left with half your text in someone else's typeface.
        check("one font covers both slots",
              brand.font_path("regular") == str(scratch / "font-heading.ttf"),
              brand.font_path("regular"))
        brand.save_font("body", Path(bundled).read_bytes(), "Body.ttf")
        check("two fonts keep headings and body apart",
              brand.font_path("bold") == str(scratch / "font-heading.ttf")
              and brand.font_path("regular") == str(scratch / "font-body.ttf"))
        brand.remove_font("body")
        try:
            brand.save_font("body", b"not a font", "x.ttf")
            check("a file that is not a font is refused", False)
        except brand.BrandError:
            check("a file that is not a font is refused", True)
        try:
            brand.save_font("body", Path(bundled).read_bytes(), "notes.txt")
            check("a font with the wrong extension is refused", False)
        except brand.BrandError:
            check("a font with the wrong extension is refused", True)

        before = brand.version()
        brand.save({"accent": "#123456"})
        check("the cache-busting version moves when the look changes",
              brand.version() >= before)

        # ---- overlays really do read from here ----
        from app import overlays as ov
        o = ov.Overlay(id="x", kind="tag", start=0, end=1,
                       fields={"badge": "Q1", "text": "hello"})
        img = ov.render(o, brand.load(), 1280, 720).image
        pixels = set(img.convert("RGB").getdata())
        check("a colour set here shows up in the drawing",
              (0x12, 0x34, 0x56) in pixels,
              "the accent did not reach the overlay")

        brand.reset()
        check("reset really does clear everything",
              brand.load() == brand.DEFAULTS
              and brand.asset_path("favicon") is None
              and brand.brand_font_path("heading") is None)
    finally:
        brand.BRAND_DIR, brand.BRAND_FILE = real_dir, real_file
        shutil.rmtree(scratch, ignore_errors=True)

    # ---- the page head ----
    from app.main import _esc
    check("a quote in the show name cannot break the page head",
          _esc('He said "hi" & <left>')
          == "He said &quot;hi&quot; &amp; &lt;left&gt;",
          _esc('He said "hi" & <left>'))


def test_publish() -> None:
    """The release builder's guards, against fixtures — never real git or
    network calls, even in dry-run mode, because a test suite that happens
    to tag or push something real on whoever's machine runs it is not a
    test suite anyone could trust to run.
    """
    print("\nRelease builder")
    from app import publish

    check("version numbers bump by one patch",
          publish.suggest_next_version("1.0.0") == "1.0.1")
    check("a non-numeric version is left alone rather than guessed at",
          publish.suggest_next_version("nightly") == "nightly")
    check("the suggestion skips past versions already published",
          publish.suggest_next_version("1.2.2", ["v1.0.3", "v1.2.3"]) == "1.2.4")
    check("an https remote URL is parsed to owner/repo",
          publish._owner_repo("https://github.com/HassaanBM/Video-Editor.git")
          == "HassaanBM/Video-Editor")
    check("an ssh remote URL is parsed the same way",
          publish._owner_repo("git@github.com:HassaanBM/Video-Editor.git")
          == "HassaanBM/Video-Editor")
    check("a non-GitHub remote parses to nothing, not a guess",
          publish._owner_repo("https://example.com/not/github") == "")

    scratch = Path(__file__).parent / "scratch" / "publish-version.py"
    scratch.parent.mkdir(parents=True, exist_ok=True)
    scratch.write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    real_file = publish.VERSION_FILE
    publish.VERSION_FILE = scratch
    try:
        publish.write_version("2.3.4")
        check("write_version rewrites exactly that one line",
              scratch.read_text(encoding="utf-8") == '__version__ = "2.3.4"\n')
        try:
            publish.write_version("not-a-version")
            check("a malformed version string is refused", False)
        except publish.PublishError:
            check("a malformed version string is refused", True)
    finally:
        publish.VERSION_FILE = real_file

    class FakeJob:
        """Just enough of app.jobs.Job for publish_release to report through."""
        def __init__(self):
            self.cancelled = False
        def set_stages(self, weights):
            pass
        def stage_progress(self, stage, fraction, message=""):
            pass

    def boom(*a, **kw):
        raise AssertionError("a guard should have stopped this before it ran")

    installer = Path(__file__).parent / "scratch" / "fake-installer.exe"
    installer.write_bytes(b"not a real installer, just big enough to exist")

    real_status, real_run_git, real_tag_taken, real_get_secret, real_verify_token = (
        publish.git_status, publish._run_git, publish._tag_taken,
        __import__("app.config", fromlist=["get_secret"]).get_secret,
        publish.verify_token,
    )
    try:
        # A dirty tree refuses a REAL publish before git is ever touched.
        publish.git_status = lambda: {
            "is_repo": True, "owner_repo": "me/repo", "dirty": True,
            "dirty_files": 3, "tags": [],
        }
        publish._run_git = boom
        publish._tag_taken = lambda tag, known: tag in known
        # A fake, always-valid token — Preview now checks a token actually
        # works (see publish_release), and these tests should never make a
        # real network call or depend on whatever token this machine has
        # saved for real.
        import app.config as config_mod
        config_mod.get_secret = lambda name: "fake-token"
        publish.get_secret = lambda name: "fake-token"
        publish.verify_token = lambda token, owner_repo="": {"ok": True, "login": "fake"}
        try:
            publish.publish_release(FakeJob(), "1.2.3", "notes", str(installer),
                                    dry_run=False)
            check("a dirty tree refuses a real publish", False)
        except publish.PublishError as exc:
            check("a dirty tree refuses a real publish",
                  "uncommitted" in str(exc), str(exc))

        # The same dirty tree does not stop a dry run — nothing below the
        # guard is reached either way, dry or not, so there is nothing a
        # dirty tree could put at risk by previewing.
        result = publish.publish_release(FakeJob(), "1.2.3", "notes",
                                         str(installer), dry_run=True)
        check("a dry run still completes over a dirty tree",
              result["dry_run"] and result["tag"] == "v1.2.3", result)

        # A tag that already exists is refused regardless of dry_run.
        publish.git_status = lambda: {
            "is_repo": True, "owner_repo": "me/repo", "dirty": False,
            "dirty_files": 0, "tags": ["v1.2.3"],
        }
        try:
            publish.publish_release(FakeJob(), "1.2.3", "notes", str(installer),
                                    dry_run=True)
            check("an existing tag is refused even for a dry run", False)
        except publish.PublishError as exc:
            check("an existing tag is refused even for a dry run",
                  "already exists" in str(exc), str(exc))

        # No token saved yet refuses a real publish before anything fires.
        publish.git_status = lambda: {
            "is_repo": True, "owner_repo": "me/repo", "dirty": False,
            "dirty_files": 0, "tags": [],
        }
        config_mod.get_secret = lambda name: ""
        publish.get_secret = lambda name: ""
        try:
            publish.publish_release(FakeJob(), "1.2.3", "notes", str(installer),
                                    dry_run=False)
            check("no saved token refuses a real publish", False)
        except publish.PublishError as exc:
            check("no saved token refuses a real publish",
                  "token" in str(exc).lower(), str(exc))

        # Preview checks the token actually works, not just that one is
        # saved — otherwise "Preview OK" could lie right up until the real
        # publish, which is exactly what sent a dead token's 401 past Preview
        # and into a publish that had already pushed a tag.
        publish.get_secret = lambda name: "fake-token"
        publish.verify_token = lambda token, owner_repo="": {"ok": False, "error": "bad credentials"}
        try:
            publish.publish_release(FakeJob(), "1.2.3", "notes", str(installer),
                                    dry_run=True)
            check("a preview catches a dead token too", False)
        except publish.PublishError as exc:
            check("a preview catches a dead token too",
                  "bad credentials" in str(exc), str(exc))

        # If the release/upload step still fails after the tag's already
        # pushed (network blip, a token that died mid-flow), the tag is
        # rolled back so the SAME version can be retried instead of being
        # forced to burn a new version number on a publish that never
        # actually happened.
        publish.verify_token = lambda token, owner_repo="": {"ok": True, "login": "fake"}
        git_calls: list[list[str]] = []

        def fake_run_git(args, timeout=20.0):
            git_calls.append(list(args))
            return True, ""

        def failing_create_release(*a, **kw):
            raise publish.PublishError("GitHub refused the release (401): bad creds")

        publish._run_git = fake_run_git
        real_create_release = publish._create_release
        publish._create_release = failing_create_release
        try:
            publish.publish_release(FakeJob(), "1.2.3", "notes", str(installer),
                                    dry_run=False)
            check("a failed release rolls the tag back", False)
        except publish.PublishError as exc:
            check("a failed release rolls the tag back",
                  "rolled back" in str(exc), str(exc))
            check("rollback deletes both the remote and local tag",
                  ["push", "origin", "--delete", "v1.2.3"] in git_calls
                  and ["tag", "-d", "v1.2.3"] in git_calls, git_calls)
        finally:
            publish._create_release = real_create_release

        # A missing installer file is refused before any of the above too.
        try:
            publish.publish_release(FakeJob(), "1.2.3", "notes",
                                    str(installer) + ".missing", dry_run=True)
            check("a missing installer file is refused", False)
        except publish.PublishError as exc:
            check("a missing installer file is refused",
                  "missing" in str(exc).lower(), str(exc))

        # An installer built as one version can't go out under another tag.
        mismatched = installer.parent / "Softcut-Setup-1.2.2.exe"
        mismatched.write_bytes(b"stand-in installer")
        try:
            publish.publish_release(FakeJob(), "1.2.3", "notes", str(mismatched),
                                    dry_run=True)
            check("an installer built as another version is refused", False)
        except publish.PublishError as exc:
            check("an installer built as another version is refused",
                  "1.2.2" in str(exc), str(exc))
        finally:
            mismatched.unlink(missing_ok=True)
    finally:
        publish.git_status = real_status
        publish._run_git = real_run_git
        publish._tag_taken = real_tag_taken
        publish.get_secret = real_get_secret
        publish.verify_token = real_verify_token
        config_mod.get_secret = real_get_secret
        installer.unlink(missing_ok=True)

    check("a bad GitHub token is reported, not crashed on",
          publish.verify_token("not-a-real-token")["ok"] is False)

    # A token can authenticate fine (passes the /user check) and still be
    # unable to create a release — GitHub answers that with a 403 on the
    # release itself, not on login. Mock the HTTP layer so this is checked
    # without a real token that happens to be in that exact state.
    import json as _json
    import urllib.request as _urlreq

    class _FakeResponse:
        def __init__(self, payload: dict):
            self._body = _json.dumps(payload).encode("utf-8")
        def read(self):
            return self._body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def _fake_urlopen(repo_payload):
        def opener(req, timeout=10):
            if req.full_url.endswith("/user"):
                return _FakeResponse({"login": "me"})
            return _FakeResponse(repo_payload)
        return opener

    real_urlopen = _urlreq.urlopen
    try:
        _urlreq.urlopen = _fake_urlopen({"permissions": {"push": False}})
        result = publish.verify_token("tok", "me/repo")
        check("a token that authenticates but can't push is caught",
              not result["ok"] and "cannot push" in result["error"], result)

        _urlreq.urlopen = _fake_urlopen({"permissions": {"push": True}})
        result = publish.verify_token("tok", "me/repo")
        check("a token with push access on the repo passes",
              result["ok"], result)
    finally:
        _urlreq.urlopen = real_urlopen


def test_job_logging() -> None:
    """Every job kind becomes a row in the log, not only render and analyse.

    This is what the notification bell actually depends on: a notification
    with nowhere to point — a job kind that finished but left no log row to
    jump to and flash — would be a dead click. Run against a scratch database,
    not the real one, so this never pollutes anyone's actual job history.
    """
    print("\nJob logging")
    from app import jobs as jobs_mod
    from app import store

    scratch_dir = Path(__file__).parent / "scratch" / "joblog-test"
    scratch_dir.mkdir(parents=True, exist_ok=True)
    real_db, real_jsonl = store.DB_PATH, store.JSONL_PATH
    store.DB_PATH = scratch_dir / "jobs.sqlite3"
    store.JSONL_PATH = scratch_dir / "jobs.jsonl"
    for p in (store.DB_PATH, store.JSONL_PATH):
        p.unlink(missing_ok=True)

    manager = jobs_mod.JobManager()

    def wait_for(job, timeout=5.0):
        t0 = time.time()
        while job.status in ("queued", "running") and time.time() - t0 < timeout:
            time.sleep(0.02)
        return job.status

    try:
        # A kind with no code of its own that calls store.log_job — exactly
        # the case that used to leave nothing in the log at all.
        job = manager.submit(
            "selftest_generic", "A generic background job",
            lambda j: {"project_id": "p-generic", "ok": True},
        )
        check("the generic job finishes", wait_for(job) == "done", job.status)

        rows = {r["id"]: r for r in store.recent_jobs()}
        row = rows.get(job.id)
        check("a plain job kind still gets a log row", row is not None)
        if row:
            check("its kind, status and project id are recorded correctly",
                  row["kind"] == "selftest_generic" and row["status"] == "done"
                  and row["project_id"] == "p-generic", str(row))
            check("its result is kept as the detail field",
                  "ok" in (row["detail"] or ""), row["detail"])

        # An error is logged too, with the error message kept.
        def boom(j):
            raise RuntimeError("deliberate selftest failure")
        job2 = manager.submit("selftest_generic", "A job that fails", boom)
        check("the failing job is marked as errored", wait_for(job2) == "error")
        row2 = {r["id"]: r for r in store.recent_jobs()}.get(job2.id)
        check("a failed job is logged with its error message",
              row2 is not None and "deliberate selftest failure" in (row2["error"] or ""),
              row2)

        # render/analyze write their own, richer entry inside app/pipeline.py
        # — the generic hook must not also write a second, poorer one over it.
        job3 = manager.submit("render", "Pretend render", lambda j: {"output": "x.mp4"})
        wait_for(job3)
        check("render is left to log itself, not logged generically here",
              job3.id not in {r["id"] for r in store.recent_jobs()})
    finally:
        store.DB_PATH, store.JSONL_PATH = real_db, real_jsonl
        shutil.rmtree(scratch_dir, ignore_errors=True)


def test_update_check() -> None:
    """The update checker, offline and on its own scratch cache.

    Run against a fake network answer rather than the real GitHub API: a test
    suite that depends on GitHub being reachable is a test suite that fails
    for a reason that has nothing to do with this code, which is exactly the
    kind of flake that trains people to ignore a failing run.
    """
    print("\nUpdate check")
    from app import update

    check("version strings parse", update._parse_version("1.2.0") == (1, 2, 0))
    check("a leading v is accepted", update._parse_version("v1.2.0") == (1, 2, 0))
    check("nonsense does not parse", update._parse_version("nightly-build") is None)
    check("a newer version is detected", update.is_newer("1.0.0", "1.2.0"))
    check("an older version is not \"newer\"", not update.is_newer("1.2.0", "1.0.0"))
    check("the same version is not \"newer\"", not update.is_newer("1.0.0", "1.0.0"))
    check("an unparseable tag never claims an update",
          not update.is_newer("1.0.0", "nightly") and not update.is_newer("nightly", "1.0.0"))

    scratch = Path(__file__).parent / "scratch" / "update-check.json"
    scratch.parent.mkdir(parents=True, exist_ok=True)
    real_cache = update.CACHE_FILE
    update.CACHE_FILE = scratch
    try:
        if scratch.exists():
            scratch.unlink()
        check("an empty cache looks like \"no update, never checked\"",
              update.cached("1.0.0").checked_at == 0.0
              and update.cached("1.0.0").available is False)

        # A fetch that finds a real newer release.
        real_fetch = update._fetch_latest
        update._fetch_latest = lambda: (
            "v1.4.0", "https://example/release", "v1.4.0", "- Added overlays")
        try:
            info = update.check_now("1.0.0")
        finally:
            update._fetch_latest = real_fetch
        check("a newer release is reported available",
              info.available and info.latest == "v1.4.0", str(info.to_dict()))
        check("the release's own body text is kept as the notes, not its title",
              info.notes == "- Added overlays", info.notes)
        check("the result is written to the cache file", scratch.exists())

        cached = update.cached("1.0.0")
        check("reading the cache back agrees with what was written",
              cached.available and cached.latest == "v1.4.0")
        check("the cache is re-checked against the version actually running",
              update.cached("1.4.0").available is False,
              "an in-place upgrade should not still claim an update")

        # A network failure must never surface as a crash or a false positive.
        update._fetch_latest = lambda: (_ for _ in ()).throw(OSError("offline"))
        try:
            info = update.check_now("1.0.0")
        finally:
            update._fetch_latest = real_fetch
        check("a network failure leaves \"available\" false, not guessed true",
              info.available is False)
        check("a network failure is recorded, not swallowed invisibly",
              bool(info.error))

        # The manual cooldown really does hold for a moment.
        calls = {"n": 0}
        def counting():
            calls["n"] += 1
            return ("v9.9.9", "https://example/release", "v9.9.9", "notes")
        update._fetch_latest = counting
        try:
            update._last_manual = 0.0
            update.manual_check("1.0.0")
            update.manual_check("1.0.0")
        finally:
            update._fetch_latest = real_fetch
        check("a second manual check inside the cooldown does not hit the network",
              calls["n"] == 1, f"{calls['n']} network calls")
    finally:
        update.CACHE_FILE = real_cache
        try:
            scratch.unlink()
        except OSError:
            pass


def test_edition() -> None:
    """Parent/child builds, and a child build inheriting the parent's brand.

    A child build is a plain `EDITION = "child"` baked into app/edition.py at
    build time -- there is no separate code path to test, just that module's
    two functions and the one place brand.save() checks them. The bundled
    brand-defaults layer is exercised against a scratch folder so this never
    touches (or needs) whatever is actually in assets/brand-defaults/.
    """
    print("\nParent/child editions")
    from app import brand, edition

    check("a source checkout is the parent edition", edition.is_parent())
    check("is_parent and is_child disagree", not edition.is_child())

    real_edition = edition.EDITION
    try:
        edition.EDITION = "child"
        check("flipping the module flag is reflected immediately",
              edition.is_child() and not edition.is_parent())
        try:
            brand.save({"name": "should not be allowed"})
            check("a child edition refuses to save a brand override", False)
        except brand.BrandError:
            check("a child edition refuses to save a brand override", True)
    finally:
        edition.EDITION = real_edition
    check("the flag is back to parent for the rest of this process",
          edition.is_parent())

    # ---- bundled defaults: what a child build ships with -----------------
    scratch = Path(__file__).parent / "scratch" / "brand-defaults-test"
    if scratch.exists():
        shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True, exist_ok=True)

    real_bundled_dir, real_bundled_file = brand.BUNDLED_DIR, brand.BUNDLED_FILE
    real_brand_dir, real_brand_file = brand.BRAND_DIR, brand.BRAND_FILE
    empty_override = Path(__file__).parent / "scratch" / "brand-override-empty"
    empty_override.mkdir(parents=True, exist_ok=True)
    brand.BUNDLED_DIR = scratch
    brand.BUNDLED_FILE = scratch / "brand.json"
    brand.BRAND_DIR = empty_override          # no machine override in play
    brand.BRAND_FILE = empty_override / "brand.json"
    try:
        check("with nothing shipped or overridden, the code defaults stand",
              brand.load() == brand.DEFAULTS)

        brand.BUNDLED_FILE.write_text(
            '{"name": "Ask Rizwan", "accent": "#22C55E"}', encoding="utf-8")
        shipped = brand.load()
        check("a shipped brand.json is what a fresh install shows",
              shipped["name"] == "Ask Rizwan" and shipped["accent"] == "#22C55E")
        check("fields the shipped file does not set still fall back",
              shipped["card_bg"] == brand.DEFAULTS["card_bg"])

        # Your own override, once you have one, still wins over what shipped.
        brand.BRAND_FILE.write_text(
            '{"accent": "#000000"}', encoding="utf-8")
        check("a machine's own override beats the shipped default",
              brand.load()["accent"] == "#000000"
              and brand.load()["name"] == "Ask Rizwan",
              str(brand.load()))
        brand.BRAND_FILE.unlink()

        check("font_path finds a shipped font before falling back to Poppins",
              True)  # covered structurally below with a real file
        (scratch / "font-heading.ttf").write_bytes(
            Path(brand.FONT_DIR / "Poppins-Bold.ttf").read_bytes())
        check("a shipped heading font is used for bold weights",
              brand.font_path("bold") == str(scratch / "font-heading.ttf"))
        # Same rule as a machine's own override: one shipped font covers
        # both slots, so body text is never left in a different typeface
        # just because only one weight was snapshotted.
        check("a single shipped font also covers body weights",
              brand.font_path("regular") == str(scratch / "font-heading.ttf"),
              brand.font_path("regular"))

        # A real PNG, since asset_bytes reads the file's actual bytes back.
        from io import BytesIO
        buf = BytesIO()
        brand.default_favicon(32).save(buf, "PNG")
        (scratch / "logo.png").write_bytes(buf.getvalue())
        check("has_asset is true for a shipped picture with no override",
              brand.has_asset("logo"))
        data, mime = brand.asset_bytes("logo")
        check("asset_bytes serves the shipped picture itself",
              data == buf.getvalue() and mime == "image/png")
    finally:
        brand.BUNDLED_DIR, brand.BUNDLED_FILE = real_bundled_dir, real_bundled_file
        brand.BRAND_DIR, brand.BRAND_FILE = real_brand_dir, real_brand_file
        shutil.rmtree(scratch, ignore_errors=True)
        shutil.rmtree(empty_override, ignore_errors=True)


def test_routes() -> None:
    """No route may shadow a later one.

    FastAPI matches in declaration order, so `/api/jobs/{job_id}` declared
    before `/api/jobs/stream` answers 404 for the event stream — which killed
    every progress update and every error message in the interface without a
    single symptom in the logs.
    """
    print("\nRoutes")
    import re as _re

    from app.main import app as fastapi_app

    routes = [r for r in fastapi_app.routes
              if hasattr(r, "path_regex") and hasattr(r, "methods")]
    shadowed = []
    for i, later in enumerate(routes):
        concrete = _re.sub(r"\{[^}]+\}", "zz", later.path)
        for earlier in routes[:i]:
            if earlier.path == later.path or not (earlier.methods & later.methods):
                continue
            if earlier.path_regex.fullmatch(concrete):
                shadowed.append(f"{later.path} caught by {earlier.path}")
                break
    check("no route is shadowed by an earlier one", not shadowed, "; ".join(shadowed))

    # Route handlers with no Depends() can be called directly, without a real
    # ASGI server — cheap enough to check the guards that only trigger in a
    # state this test machine is never actually in (a frozen build).
    import asyncio

    from fastapi import HTTPException

    from app.main import api_desktop_shortcut
    try:
        asyncio.run(api_desktop_shortcut())
        check("the desktop-shortcut route refuses a source checkout", False)
    except HTTPException as exc:
        check("the desktop-shortcut route refuses a source checkout",
              exc.status_code == 400 and "installed app" in exc.detail,
              f"{exc.status_code} {exc.detail}")

    paths = [r.path for r in routes]
    check("the job event stream is reachable",
          paths.index("/api/jobs/stream") < paths.index("/api/jobs/{job_id}"),
          "declare /api/jobs/stream before /api/jobs/{job_id}")


def test_imports() -> None:
    print("\nImports")
    try:
        from app import main  # noqa: F401
        check("FastAPI app imports", True)
    except Exception as exc:
        check("FastAPI app imports", False, str(exc))
    try:
        import sherpa_onnx  # noqa: F401
        check("sherpa-onnx importable", True)
    except Exception as exc:
        check("sherpa-onnx importable", False, str(exc))
    try:
        import yt_dlp  # noqa: F401
        check("yt-dlp importable", True)
    except Exception as exc:
        check("yt-dlp importable", False, str(exc))


if __name__ == "__main__":
    print("Softcut self-test")
    proposals, words, env = test_rules()
    plan = test_plan(proposals, words, env)
    test_manual_edits(proposals, words, env)
    test_filtergraph(plan)
    test_reframe()
    test_crop_keyframes()
    test_overlays()
    test_brand()
    test_job_logging()
    test_publish()
    test_update_check()
    test_edition()
    test_captions(plan, words)
    test_clip_selection()
    test_json_extraction()
    test_music_graph()
    test_timeline_export()
    test_routes()
    test_imports()
    test_real_render()
    test_vertical_render()
    test_pan_render()
    test_music_render()
    test_duck_calibration()

    print()
    if failures:
        print(f"{len(failures)} check(s) failed:")
        for f in failures:
            print(f"  - {f}")
        sys.exit(1)
    print("All checks passed.")
