"""The orchestration layer: ingest -> analyse, and approve -> render.

Everything expensive is cached by source fingerprint, so re-analysis after a
toggle change costs milliseconds and a second pass over the same recording
skips transcription entirely.
"""

from __future__ import annotations

import time
from pathlib import Path

from . import analyze as rules
from . import (
    asr, brand, brains, captions as caps, edl, ingest, media, music,
    overlays as overlays_mod, reframe, render as render_mod, review, select,
    segments as segments_mod, setup as setup_mod, store,
)
from .audio import Envelope, WavReader, build_envelope, extract_wav
from .config import TEMP_DIR, Hardware, Settings, ensure_dirs
from .cutplan import CutPlan, build_plan
from .jobs import Job


class PipelineError(RuntimeError):
    pass


# ------------------------------------------------------------ ingest + ASR ---

def ingest_and_analyze(
    job: Job,
    settings: Settings,
    hardware: Hardware,
    url: str = "",
    path: Path | None = None,
) -> dict:
    ensure_dirs()
    started = time.time()
    job.set_stages({
        "download": 0.25 if url else 0.0,
        "probe": 0.02,
        "audio": 0.12,
        "envelope": 0.06,
        "transcribe": 0.50,
        "analyze": 0.05,
    })

    def cancelled() -> bool:
        return job.cancelled

    # 1. Get the file -------------------------------------------------------
    if url:
        job.stage_progress("download", 0.0, "Starting download")
        source = ingest.download_url(
            url,
            progress=lambda f, m: job.stage_progress("download", f, m),
            max_height=hardware.max_output_height,
        )
    elif path:
        source = Path(path)
    else:
        raise PipelineError("Nothing to ingest.")

    if not source.exists():
        raise PipelineError(f"Source file not found: {source}")

    # 2. Probe --------------------------------------------------------------
    job.stage_progress("probe", 0.2, "Reading file details")
    probe = media.probe(source, settings)
    if probe.duration <= 0.2:
        raise PipelineError("That file has no usable duration.")
    if not probe.has_audio:
        raise PipelineError("That file has no audio track, so there is nothing to clean.")

    key = ingest.source_key(source)
    paths = store.cache_paths(key)
    job.stage_progress("probe", 1.0, f"{probe.duration/60:.1f} min, {probe.width}x{probe.height}")

    # Work out everything this job will have to do before starting, so the
    # progress bar is honest from the first second instead of re-scaling.
    cached_words = store.load_words_cache(key)
    needs_proxy = not probe.browser_playable and not paths["proxy"].exists()
    needs_model = cached_words is None and setup_mod.locate_model(settings.model_id) is None

    weights = {
        "download": 0.20 if url else 0.0,
        "model": 0.30 if needs_model else 0.0,
        "probe": 0.01,
        "audio": 0.09,
        "envelope": 0.04,
        "transcribe": 0.0 if cached_words else 0.36,
        "preview": 0.26 if needs_proxy else 0.0,
        "analyze": 0.04,
    }
    job.set_stages({k: v for k, v in weights.items() if v > 0 or k == "probe"})

    # The speech model is fetched here rather than demanded of the user. A
    # missing one-time download is an unfinished setup step, not a failure to
    # report back — this is the whole reason the job used to die at this point.
    if needs_model:
        job.stage_progress(
            "model", 0.0,
            "Getting the speech model — about 90 MB, once on this computer",
        )
        try:
            setup_mod.ensure_model(
                settings.model_id,
                progress=lambda f, m: job.stage_progress("model", f, m),
            )
        except setup_mod.SetupError as exc:
            raise PipelineError(str(exc)) from exc
        if cancelled():
            raise PipelineError("Cancelled.")

    # 3. 16 kHz mono audio --------------------------------------------------
    if not paths["wav"].exists():
        extract_wav(
            source, paths["wav"], duration=probe.duration,
            progress=lambda f, m: job.stage_progress("audio", f, m),
            settings=settings,
        )
    else:
        job.stage_progress("audio", 1.0, "Reusing cached audio")

    if cancelled():
        raise PipelineError("Cancelled.")

    # 4. Loudness envelope --------------------------------------------------
    env = Envelope.load(paths["envelope"])
    with WavReader(paths["wav"]) as reader:
        if env is None or abs(env.duration - reader.duration) > 1.0:
            env = build_envelope(
                reader, hop_ms=hardware.envelope_hop_ms,
                progress=lambda f, m: job.stage_progress("envelope", f, m),
            )
            env.save(paths["envelope"])
        else:
            job.stage_progress("envelope", 1.0, "Reusing cached loudness map")

        if cancelled():
            raise PipelineError("Cancelled.")

        # 5. Transcribe -----------------------------------------------------
        words = cached_words
        if words:
            job.stage_progress("transcribe", 1.0, f"Reusing cached transcript ({len(words)} words)")
        else:
            # Already downloaded above when it was missing; returns at once.
            model = setup_mod.ensure_model(settings.model_id)
            words = asr.transcribe(
                model, reader, env,
                num_threads=hardware.asr_threads,
                progress=lambda f, m: job.stage_progress("transcribe", f, m),
                cancel=cancelled,
            )
            if not words:
                raise PipelineError(
                    "No speech was recognised. Check that the recording has "
                    "audible English speech."
                )
            store.save_words_cache(key, words)

    # 6. Thumbnail and, only if needed, a preview proxy ---------------------
    # A quarter in, capped at 30s: the opening seconds of a real recording are
    # usually the speaker still settling, which makes a poor thumbnail.
    media.extract_thumbnail(
        source, paths["thumb"],
        at=max(0.3, min(probe.duration * 0.25, 30.0)),
        settings=settings,
    )

    proxy_path = ""
    if not probe.browser_playable:
        if not paths["proxy"].exists():
            job.stage_progress(
                "preview", 0.0,
                f"Building a preview copy — {probe.video_codec.upper()} can't "
                f"play in a browser",
            )
            media.make_proxy(
                source, paths["proxy"], probe.duration,
                progress=lambda f, m: job.stage_progress("preview", f, m),
                settings=settings,
            )
        proxy_path = str(paths["proxy"])
        job.stage_progress("preview", 1.0, "Preview ready")

    # 7. Rules ---------------------------------------------------------------
    job.stage_progress("analyze", 0.4, "Finding messy speech")
    project = store.new_project(
        title=ingest.title_from_path(source),
        source_path=source,
        source_key=key,
        origin_url=url,
    )
    project.probe = probe.to_dict()
    project.words = [w.to_dict() for w in words]
    project.clip_start = 0.0
    project.clip_end = probe.duration
    project.wav_path = str(paths["wav"])
    project.envelope_path = str(paths["envelope"])
    project.proxy_path = proxy_path

    opts = rules.AnalyzeOptions.from_settings(settings)
    project.options = opts.to_dict()
    proposals = rules.analyze(words, env, opts)
    project.ensure_clips(settings)      # start with one clip: the whole thing
    project.save()

    job.stage_progress("analyze", 1.0, f"{len(proposals)} suggestions")

    store.log_job({
        "id": job.id, "kind": "analyze", "project_id": project.id,
        "title": project.title, "started_at": project.created_at,
        "finished_at": None, "status": "done",
        "source_duration": probe.duration, "output_duration": None,
        "removed_seconds": None, "cuts": len(proposals),
        "accepted": None, "rejected": None,
        "model": settings.model_id, "elapsed": round(time.time() - started, 2),
        "error": None, "detail": rules.summarize(proposals),
    })

    return {"project_id": project.id, "proposals": len(proposals)}


# ------------------------------------------------------------- re-analysis ---

def load_envelope(project: store.Project) -> Envelope:
    env = Envelope.load(Path(project.envelope_path)) if project.envelope_path else None
    if env is not None:
        return env
    # Cache was cleared: rebuild from the wav if it survived, else give up
    # cleanly so the UI can offer a re-analysis.
    wav = Path(project.wav_path)
    if wav.exists():
        with WavReader(wav) as reader:
            env = build_envelope(reader)
            env.save(Path(project.envelope_path or store.cache_paths(project.source_key)["envelope"]))
            return env
    raise PipelineError(
        "The cached loudness map for this project was cleared. Re-run the "
        "analysis to rebuild it."
    )


def analyze_project(
    project: store.Project,
    settings: Settings,
    overrides: dict | None = None,
    clip: store.Clip | None = None,
) -> tuple[list[rules.Proposal], CutPlan, rules.AnalyzeOptions]:
    """Re-derive proposals and the cut plan with the current options.

    Fast enough (single-digit milliseconds for a 15-minute transcript) that the
    UI re-runs it on every toggle rather than patching state in place.

    Cut decisions live on the project, not the clip: a stutter you rejected is
    rejected in every clip that contains it, because it is the same stutter.
    The clip only scopes which stretch of the timeline gets planned.
    """
    env = load_envelope(project)
    words = project.word_objects
    opts = rules.AnalyzeOptions.from_settings(settings, overrides)
    proposals = rules.analyze(words, env, opts, decisions=project.decisions)

    # Spans the optional AI pass found. They arrive switched off; a stored
    # decision can switch them on.
    for extra in review.as_proposals(project.llm_cuts, env):
        extra.enabled = project.decisions.get(extra.id, extra.enabled)
        proposals.append(extra)
    proposals.sort(key=lambda p: (p.start, p.kind))

    duration = project.duration
    start = clip.start if clip else (project.clip_start or 0.0)
    end = clip.end if clip else (project.clip_end or duration)

    wav = Path(project.wav_path)
    reader = None
    try:
        if wav.exists():
            reader = WavReader(wav)
        plan = build_plan(
            proposals, words, env,
            source_duration=duration,
            clip_start=start,
            clip_end=end or duration,
            reader=reader,
            pause_floor_ms=opts.pause_floor_ms,
            pause_threshold_ms=opts.pause_threshold_ms,
            fps=float(project.probe.get("fps", 0.0) or 0.0),
            trim_edges=opts.trim_edges,
            manual_edits=project.manual_edits,
        )
    finally:
        if reader is not None:
            reader.close()

    return proposals, plan, opts


# ------------------------------------------------------------------ render ---

def run_render(
    job: Job,
    project: store.Project,
    settings: Settings,
    hardware: Hardware,
    overrides: dict | None = None,
    normalize_loudness: bool = True,
    clip: store.Clip | None = None,
) -> dict:
    started = time.time()
    source = Path(project.source_path)
    if not source.exists():
        raise PipelineError(f"The source file has moved or been deleted: {source}")

    clip = clip or project.ensure_clips(settings)[0]

    # Every shape asked for, the main one first. They share one cut plan and
    # one set of decisions — only the framing, the overlay layout and the
    # caption size differ — so this is one job with several encodes rather
    # than several jobs doing the same analysis over again.
    aspect = str((clip.reframe or {}).get("aspect", "original"))
    extras = reframe.clean_also((clip.reframe or {}).get("also"), aspect)
    formats = [aspect] + extras

    stages: dict[str, float] = {"plan": 0.05}
    for i in range(len(formats)):
        stages[f"render{i}"] = 0.90 / len(formats)
    stages["finish"] = 0.05
    job.set_stages(stages)
    job.stage_progress("plan", 0.3, "Building the cut plan")

    proposals, plan, opts = analyze_project(project, settings, overrides, clip=clip)
    if not plan.kept:
        raise PipelineError("Every segment was cut — nothing left to render.")

    probe = media.Probe(
        path=project.source_path,
        duration=float(project.probe.get("duration", 0.0)),
        width=int(project.probe.get("width", 0)),
        height=int(project.probe.get("height", 0)),
        fps=float(project.probe.get("fps", 30.0)),
        video_codec=str(project.probe.get("video_codec", "")),
        audio_codec=str(project.probe.get("audio_codec", "")),
        has_audio=bool(project.probe.get("has_audio", True)),
        size_bytes=int(project.probe.get("size_bytes", 0)),
    )

    out_dir = Path(settings.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    safe_title = "".join(
        c for c in (clip.title or project.title) if c.isalnum() or c in " -_"
    ).strip()[:50]

    # ---- music, shared by every shape ------------------------------------
    music_cfg = music.MusicConfig.from_dict(clip.music)
    if music_cfg.path and not music_cfg.active:
        raise PipelineError(
            f"The music file is missing: {music_cfg.path}. Pick it again or "
            "turn music off for this clip."
        )

    # The compressor that ducks the music keys off the voice, and its
    # thresholds are absolute. The speech level from the loudness envelope —
    # already measured, free to read — normalises the key so "medium" means
    # the same dip on a quiet phone recording as on a loud one.
    music_key_db = 0.0
    if music_cfg.active and music_cfg.duck != "none":
        try:
            music_key_db = music.key_gain_db(load_envelope(project).speech_db)
        except Exception:
            music_key_db = 0.0

    offset = float((clip.reframe or {}).get("offset", 0.0))
    keys = (clip.reframe or {}).get("keys") or []
    cap_cfg = clip.captions or {}
    theme = brand.load()
    work = TEMP_DIR / "render" / clip.id
    work.mkdir(parents=True, exist_ok=True)

    def frame_for(shape: str) -> tuple:
        """Crop, export size and final frame for one shape."""
        # Keyframe times are source times; the crop filter sees output time.
        crop = reframe.resolve_crop(
            shape, probe.width, probe.height, offset, keys,
            map_time=plan.source_to_output,
        )
        out_size = reframe.output_size(
            shape, probe.width, probe.height, hardware.low_resource)
        fw, fh = (out_size or (probe.width, probe.height))
        if not out_size and probe.height > hardware.max_output_height and probe.height:
            fh = hardware.max_output_height
            fw = int(round(probe.width * fh / probe.height / 2) * 2)
        return crop, out_size, fw, fh

    def dress(shape: str, fw: int, fh: int, tag: str) -> tuple:
        """Overlays and captions, laid out for this shape's own frame.

        Not scaled copies of the main shape's: a headline that fills three
        lines at 16:9 fills five at 9:16, and a caption sized for one is
        unreadable on the other. Both are rebuilt per shape, which is most of
        why this is worth doing inside the app rather than by exporting once
        and letting something else crop it.
        """
        instances: list = []
        if project.overlays:
            instances = overlays_mod.schedule(
                project.overlays, work / f"overlays-{tag}", fw, fh,
                theme=theme, map_time=plan.source_to_output,
                clip_bounds=(clip.start, clip.end),
            )
        hidden = overlays_mod.covered_windows(instances)

        shape_cues: list = []
        style = caps.PRESETS.get(str(cap_cfg.get("preset", "clean")),
                                 caps.PRESETS["clean"])
        if cap_cfg.get("enabled") or settings.write_srt:
            size_mult = float(cap_cfg.get("size", 1.0) or 1.0)
            font_px = max(14.0, fh * style.size_frac * size_mult)
            shape_cues = caps.build_cues(
                project.word_objects, plan,
                max_chars=caps.chars_per_line(fw, font_px),
                uppercase=bool(cap_cfg.get("uppercase")),
            )
            shape_cues = caps.drop_covered(shape_cues, hidden)
        ass = None
        if cap_cfg.get("enabled") and shape_cues:
            ass = caps.write_ass(
                shape_cues, style, fw, fh, work / f"captions-{tag}.ass",
                size_mult=float(cap_cfg.get("size", 1.0) or 1.0),
                position=str(cap_cfg.get("position", "")),
            )
        return instances, hidden, shape_cues, ass

    # ---- one encode per shape --------------------------------------------
    outputs: list[dict] = []
    cues: list = []
    covered: list = []
    overlay_instances: list = []
    final_w, final_h = probe.width, probe.height
    out_path = None

    for i, shape in enumerate(formats):
        if job.cancelled:
            raise PipelineError("Cancelled.")
        stage = f"render{i}"
        tag = reframe.file_tag(shape) or "original"
        label = reframe.LABELS.get(shape, shape)
        # Only tagged when there is more than one, so a single render keeps
        # the plain name it has always had.
        suffix = f" {tag}" if len(formats) > 1 else ""
        path = out_dir / f"{safe_title or 'clip'} - softcut {stamp}{suffix}.mp4"

        crop, out_size, fw, fh = frame_for(shape)
        job.stage_progress(stage, 0.0, f"{label}: laying out overlays")
        instances, hidden, shape_cues, ass = dress(shape, fw, fh, tag)

        job.stage_progress(stage, 0.02, f"Encoding {label} at {fw}x{fh}")
        render_mod.render(
            source, plan, path, probe, hardware, settings,
            progress=(lambda f, m, st=stage, lb=label:
                      job.stage_progress(st, max(0.02, f), f"{lb} — {m}")),
            cancel=lambda: job.cancelled,
            normalize_loudness=normalize_loudness,
            crop=crop, out_size=out_size, subtitle_path=ass,
            music_cfg=music_cfg if music_cfg.active else None,
            music_key_db=music_key_db,
            overlays=instances,
        )
        outputs.append({"aspect": shape, "label": label, "path": str(path),
                        "frame": [fw, fh]})
        if i == 0:
            # The main shape is the one the sidecar files belong to.
            out_path, final_w, final_h = path, fw, fh
            cues, covered, overlay_instances = shape_cues, hidden, instances

    job.stage_progress("finish", 0.4, "Writing transcript and captions")
    # Written once and named without a shape: the transcript, the subtitles
    # and the cut list are the same edit whichever way round the frame is, and
    # a folder holding three identical .txt files is just mess. The subtitle
    # line breaks follow the main shape, since that is the only thing about
    # them a frame size can change.
    sidecar = out_dir / f"{safe_title or 'clip'} - softcut {stamp}.mp4"
    transcript_path = sidecar.with_suffix(".txt")
    try:
        render_mod.write_transcript(project.word_objects, plan, transcript_path)
    except Exception:
        transcript_path = None  # type: ignore[assignment]

    if settings.write_srt and cues:
        try:
            srt_path = caps.write_srt(cues, sidecar.with_suffix(".srt"))
        except Exception:
            srt_path = None

    # Editable timeline for Resolve / Premiere, against the ORIGINAL file —
    # the whole point is that the cuts arrive as edit points you can still
    # move, not baked into a flattened render.
    exports: dict = {}
    if settings.write_timeline:
        job.stage_progress("finish", 0.7, "Writing the editable timeline")
        exports = edl.export_all(
            out_dir=sidecar.parent,
            stem=sidecar.stem,
            title=clip.title or project.title,
            source=source,
            kept=plan.kept,
            removals=[
                {"start": r.start, "end": r.end, "kind": r.kind}
                for r in plan.removals
            ],
            fps=probe.fps,
            width=probe.width,
            height=probe.height,
            source_duration=probe.duration,
            has_audio=probe.has_audio,
        )
    clip.exports = exports
    clip.last_output = str(out_path)
    project.put_clip(clip)
    project.last_output = str(out_path)
    project.save()

    stats = plan.stats()
    enabled = [p for p in proposals if p.enabled and p.action != "flag"]
    rejected = [p for p in proposals if not p.enabled and p.action != "flag"]
    store.log_job({
        "id": job.id, "kind": "render", "project_id": project.id,
        "title": project.title,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "status": "done",
        "source_duration": stats["source_duration"],
        "output_duration": stats["output_duration"],
        "removed_seconds": stats["removed_seconds"],
        "cuts": stats["cuts"],
        "accepted": len(enabled), "rejected": len(rejected),
        "model": settings.model_id,
        "elapsed": round(time.time() - started, 2),
        "error": None,
        "detail": {
            "by_kind": rules.summarize(proposals),
            "output": str(out_path),
            "clip": clip.title,
            "aspect": aspect,
            "also": extras,
            "outputs": [o["path"] for o in outputs],
            "captions": bool(cap_cfg.get("enabled")),
            "frame": [final_w, final_h],
            "crop_keyframes": len(reframe.clean_keys(keys)),
            "overlays": len(overlay_instances),
            "captions_hidden_by_cards": len(covered),
            "manual_cuts": stats.get("manual_cuts", 0),
            "protected": stats.get("protected", 0),
        },
    })

    job.stage_progress("finish", 1.0, "Done")
    store.sync_log(settings.log_sync_dir)

    return {
        "output": str(out_path),
        "outputs": outputs,
        "transcript": str(transcript_path) if transcript_path else "",
        "srt": str(srt_path) if srt_path else "",
        "exports": exports,
        "clip_id": clip.id,
        "frame": [final_w, final_h],
        "music": bool(music_cfg.active),
        "stats": stats,
    }


# ------------------------------------------------- clip selection + AI pass ---

def run_suggest_clips(
    job: Job,
    project: store.Project,
    settings: Settings,
    use_ai: bool = True,
) -> dict:
    """Propose 3–5 publishable excerpts from the recording."""
    job.set_stages({"prepare": 0.15, "score": 0.85})
    job.stage_progress("prepare", 0.5, "Reading the transcript")
    env = load_envelope(project)
    words = project.word_objects
    if not words:
        raise PipelineError("This project has no transcript yet.")

    brain = brains.make_brain(settings) if use_ai else None
    job.stage_progress(
        "score", 0.1,
        f"Scoring with {brain.provider}" if brain else "Scoring locally",
    )

    try:
        candidates, how = select.suggest(words, env, settings, brain)
    except brains.BrainError as exc:
        # Never fail the whole job because a key expired — fall back and say so.
        job.stage_progress("score", 0.6, f"AI unavailable ({exc}); scoring locally")
        candidates, how = select.suggest(words, env, settings, None)
        how = f"local (AI failed: {exc})"

    if not candidates:
        raise PipelineError(
            "No clip candidates found. The recording may be shorter than the "
            "minimum clip length in Settings."
        )

    existing_manual = [c for c in project.clip_objects() if c.source == "manual"]
    project.clips = [c.to_dict() for c in existing_manual]
    for cand in candidates:
        project.put_clip(store.new_clip(
            title=cand.title, start=cand.start, end=cand.end,
            source=cand.source, score=cand.score, reason=cand.reason,
            settings=settings,
        ))
    project.save()

    job.stage_progress("score", 1.0, f"{len(candidates)} clips suggested")
    return {
        "project_id": project.id,
        "clips": len(candidates),
        "scored_by": how,
    }


def run_find_questions(
    job: Job,
    project: store.Project,
    settings: Settings,
    use_ai: bool = True,
) -> dict:
    """Work out what is being answered, and build the cards and tags for it.

    Replaces overlays this pass created before, and leaves anything you added
    or edited by hand alone — rerunning it must never quietly delete your work.
    """
    job.set_stages({"read": 0.2, "find": 0.8})
    job.stage_progress("read", 0.5, "Reading the transcript")
    words = project.word_objects
    if not words:
        raise PipelineError("This project has no transcript yet.")

    brain = brains.make_brain(settings) if use_ai else None
    job.stage_progress(
        "find", 0.15,
        f"Asking {brain.provider} what the questions are" if brain
        else "Finding the questions locally",
    )

    theme = brand.load()
    try:
        segments, how = segments_mod.find(words, settings, brain, project.duration)
    except brains.BrainError as exc:
        job.stage_progress("find", 0.6, f"AI unavailable ({exc}); finding locally")
        segments, _ = segments_mod.find(words, settings, None, project.duration)
        how = f"local (AI failed: {exc})"

    if not segments:
        raise PipelineError(
            "Nothing to split into questions — the transcript is too short."
        )

    made = segments_mod.to_overlays(
        segments, show_name=theme.get("name", ""), tagline=theme.get("tagline", ""),
    )
    # Your own overlays survive; the ones this made last time do not.
    mine = [o for o in (project.overlays or []) if not o.get("auto")]
    for o in made:
        o["auto"] = True
    project.overlays = overlays_mod.clean(mine + made)
    project.save()

    job.stage_progress("find", 1.0, f"{len(segments)} questions found")
    return {
        "project_id": project.id,
        "questions": len(segments),
        "overlays": len(project.overlays),
        "found_by": how,
    }


def run_ai_review(
    job: Job,
    project: store.Project,
    settings: Settings,
    overrides: dict | None = None,
) -> dict:
    """Ask the model to veto bad cuts and point out redundant stretches."""
    job.set_stages({"prepare": 0.2, "ask": 0.8})
    brain = brains.make_brain(settings)
    if brain is None:
        raise PipelineError(
            "No AI provider is set up. Open Setup → AI assistance to add a "
            "free Google AI Studio key, or keep using local rules only."
        )

    job.stage_progress("prepare", 0.5, "Collecting the suggestions")
    proposals, _plan, _opts = analyze_project(project, settings, overrides)

    job.stage_progress("ask", 0.2, f"Asking {brain.provider} ({brain.model})")
    try:
        result = review.review(brain, project.word_objects, proposals, settings)
    except brains.BrainError as exc:
        raise PipelineError(f"The AI pass failed: {exc}") from exc

    project.decisions.update(result["decisions"])
    project.llm_cuts = result["redundant"]
    project.llm_note = (
        f"{brain.provider}:{brain.model} vetoed {result['rejected']} cut(s) and "
        f"flagged {len(result['redundant'])} redundant stretch(es)."
    )
    project.save()

    job.stage_progress("ask", 1.0, project.llm_note)
    return {
        "project_id": project.id,
        "rejected": result["rejected"],
        "redundant": len(result["redundant"]),
        "note": project.llm_note,
    }
