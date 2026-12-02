# Softcut — Product & Architecture Plan

> Working name. Easy to change; it appears in one config constant.

**One line:** a local web app that turns a 15-minute talking-head recording into two or three polished short clips, with messy speech removed by soft cuts you approve before anything renders.

**Status:** plan only. No code written yet.

---

## 1. Why this exists

Manual cleanup of your own talking-head footage is the slowest part of publishing. Scrubbing for every "I—I mean", every restart, every two-second dead patch, then hunting for the 2–3 minutes actually worth posting, costs hours per video and the result often *sounds* edited — clipped consonants, airless jump cuts, a robotic rhythm.

Softcut automates the finding, not the deciding. It proposes; you approve; it renders once, cleanly.

Two things make or break it:

1. **The cuts must sound human.** Soft seams, preserved breath, no clipped word-starts. Section 5 is entirely about this.
2. **It must run well on a weak machine.** No GPU, old CPU, 8 GB RAM. Section 7 is entirely about this.

---

## 2. Confirmed decisions

| Decision | Choice |
|---|---|
| Content | Single-speaker talking head |
| Language | English only |
| Input | ~15 min typical; URL (yt-dlp) or local upload |
| Output | 2–3 min max, several candidate clips per run |
| Clip selection | App suggests; you adjust in/out points |
| Approval | Mandatory — cards + preview before any render |
| Preview | Virtual (zero rendering) |
| Cloud AI | Optional accuracy upgrade, never required |
| Offline | Fully functional with local rules only |
| Captions | Minimal and professional, a few variations, instant |
| Reframe | Static crops with manual nudge (no face tracking) |
| Pause / breath / dead-air removal | Per-edit toggles, not fixed behavior |
| Music | Good-to-have; volume, fades, duck, in/out points |
| Hosting | localhost first; LAN later. Layout responsive regardless |
| Target hardware | No GPU, previous-gen CPU, 8 GB RAM |
| **Top priority** | **Efficiency** |

Everything listed here ships in v1. The phases in section 12 are build order, not a reduced scope.

---

## 3. The pipeline

```
 URL ──yt-dlp──┐
               ├─► source file ──ffmpeg──► 16 kHz mono WAV ──► numpy envelope
 local file ───┘                      │
                                      ├─► sherpa-onnx (int8) ──► words + timestamps
                                      │
                       ┌──────────────┴───────────────┐
                       │  LOCAL RULES ENGINE (always) │
                       │  repeats · false starts ·    │
                       │  fillers · stutters ·        │
                       │  dead air · low-confidence   │
                       └──────────────┬───────────────┘
                                      │
                       ┌──────────────┴───────────────┐
                       │  LLM PASS (optional)         │
                       │  · confirm/reject cuts       │
                       │  · score & pick clip windows │
                       └──────────────┬───────────────┘
                                      │
                            clip candidates + cut list
                                      │
                       ┌──────────────┴───────────────┐
                       │  REVIEW UI — you approve     │
                       │  cards · seam audition ·     │
                       │  virtual preview · toggles   │
                       └──────────────┬───────────────┘
                                      │
                            captions · reframe · music
                                      │
                       ┌──────────────┴───────────────┐
                       │  ONE ffmpeg PASS             │
                       └──────────────┬───────────────┘
                                      │
                        MP4 · SRT · FCPXML · EDL · log row
```

### Stage detail

**1. Ingest.** URL goes through yt-dlp (best ≤1080p, mp4 preferred). Local files are **referenced in place, never copied** — saves disk and time on a 15-minute file. Probe with ffprobe for duration, fps, resolution, audio layout, codec.

**2. Prepare.** One ffmpeg call extracts 16 kHz mono PCM. One numpy pass builds an RMS envelope at 10 ms hops plus a noise-floor estimate (10th percentile of frame energy). The envelope drives silence detection, seam placement and room-tone sampling. Both cached by source hash.

**3. Transcribe.** sherpa-onnx offline recognizer, int8 quantized, English-only, word-level timestamps and per-word confidence. Fed in 30-second chunks with 1-second overlap, de-duplicated at the join, so memory stays flat regardless of video length.

**4. Local rules engine** — the baseline brain. Free, offline, deterministic, instant:

- **Immediate repeats** — `I I think`, `so so`, `the the the`. Keeps the last clean instance, cuts the earlier ones.
- **False starts / restatements** — a fragment abandoned and restarted with overlapping leading words (`We should— we need to look at`). Cuts the abandoned fragment.
- **Stutters** — repeated token prefixes (`w- w- what`), detected on prefix similarity plus abnormally short word duration.
- **Fillers** — lexicon with a per-type toggle: `um, uh, er, ah, mm, like, you know, I mean, basically, actually, sort of, kind of, right?`. Context-aware so grammatical uses survive (`I like it` is never a filler).
- **Mumbles** — ASR confidence below threshold **and** RMS below a margin over the noise floor. Flagged for your attention, never auto-cut.
- **Dead air** — silence runs over a threshold. Shortened to a natural floor, not deleted (see 5).
- **Breaths** — short low-RMS events with a high zero-crossing rate inside silence.

Each proposal carries `{type, start, end, text, confidence, risk}`. Aggressiveness presets Light / Balanced / Tight just shift thresholds.

**5. LLM pass** — optional, and the payload is *text only*: words with indices, no audio, no video. A 15-minute transcript is roughly 2k words, so a run costs a fraction of a cent, well inside Gemini's free tier. Two jobs:

- **Cut review** — confirm or reject rule proposals, and catch what rules can't: a rambling aside, a sentence said twice in different words, a dropped thought.
- **Clip scoring** — score each passage on hook strength, self-containedness and payoff, then propose 3–5 windows of 30–180 s with suggested titles.

**Offline fallback** for clip scoring: speech density, pause structure, TF-IDF keyword salience, question→answer patterns, and loudness emphasis. Measurably worse than the LLM, entirely usable, and it means the app never hard-depends on a network.

**6. Review.** Section 4.

**7. Render.** Section 6.

---

## 4. The review experience

Three screens total: **Library → Clip review → Export.**

### Clip candidates
3–5 cards per source: thumbnail, duration, suggested title, a plain-language reason ("self-contained answer, strong opening line"), and a score. Open one, or drag its in/out points on a waveform strip first.

### Inside a clip

**Cut cards**, grouped by type, each showing:
- timestamp and the exact words affected
- surrounding context, with the cut struck through in the transcript
- a mini waveform of the seam
- **Keep / Cut** toggle
- **Audition seam** — plays ~1 s before and after the join so you *hear* the result of that single cut, not the whole clip

Bulk actions per group ("cut all 14 fillers", "keep all pauses"). A "risky seam" badge on any join inside a continuous breath, where even a good crossfade may be audible.

**Toggle panel** — filler types, dead air with a threshold slider, breaths, aggressiveness preset. Flipping a toggle re-derives the cut list from cached analysis in milliseconds. No re-transcription, ever.

**Virtual preview** — the single biggest efficiency win. The browser plays the *original* file through a JS "skip map" of kept ranges, jumping seams on the fly. What you see and hear is what will render, with no proxy, no temp video and no CPU cost. A short JS gain ramp approximates the crossfades; the rendered audio seams will be slightly smoother than the preview, never worse.

### Polish, per clip
- **Captions** — 3–4 ASS presets (Clean, Boxed, Top Bar, Bold Lower-Third). Two lines max, generated from word timestamps, nudgeable position and size. Burned in during the render pass plus a sidecar `.srt`.
- **Reframe** — 9:16 / 1:1 / 4:5 / original, with a manual crop nudge saved per clip and a live frame preview.
- **Music** — your file, with volume, fade in/out, duck depth, where it starts and stops on the timeline, and which part of the track to use. Defaults in section 9.

---

## 4b. Your own edits

The automatic pass is a proposal, not a verdict, and two controls make that
real rather than rhetorical.

**Cut this out.** A range you drew is removed at the boundaries you drew it
at. The seam snapper — which moves a cut up to 120 ms earlier to find the
quietest point of the gap — is deliberately *not* applied: you picked those
edges by eye and ear, and silently moving them is the kind of help nobody
asked for. The only adjustment is a slide to the nearest zero crossing, which
is sub-millisecond and is what stops the join clicking.

**Keep this.** A protected range is carved out of every automatic removal
before the plan is built, so the engine cannot reach inside it. If a protected
range sits at the top or the tail of a clip, the automatic edge trim steps
aside for that end entirely rather than trying to work around it — clamping
was tried and is worse, because it could make protecting one stretch cause a
*longer* trim elsewhere in the same segment, which is the opposite of what the
word "protect" promises.

A cut inside a range you protected wins: that is a change of mind, not a
conflict. Both live on the project rather than the clip, for the same reason
cut decisions do — it is the same stretch of the same recording however many
clips contain it.

## 4c. Crop keyframes

A keyframe is a time plus where the frame should sit at that moment. One holds
the crop still; two or more and it travels between them.

The times you set are positions in the **source** recording, because that is
what you scrubbed to. The crop filter runs after the cuts are concatenated, so
every keyframe is mapped onto the output timeline before it becomes an
expression — otherwise each pan would fire late by however much was removed
before it, and the error would grow through the clip.

The motion is one ffmpeg expression evaluated per frame: a chain of "not there
yet" tests doing linear interpolation, rounded to even pixels so the chroma
planes stay aligned with luma. No tracker, no model, no extra pass — a pan
costs nothing measurable at render time, which matters on the hardware this
targets. Older ffmpeg needs `eval=frame` on the crop filter or the expression
is read once and the pan silently freezes; ffmpeg 9 removed that option and
made expressions per-frame always, so the build on the machine is asked which
world it is in rather than guessed at.

## 5. How the cuts stay human

This is the product's real differentiator, so it is specified rather than left to judgment.

**Seams snap to silence, not to words.** ASR word boundaries are ±50 ms sloppy; cutting there clips consonant onsets, which is exactly what makes AI edits sound bad. Every cut point moves to the lowest-energy trough within a ±120 ms search window, then to the nearest zero crossing inside it.

**Every join crossfades.** 10–20 ms within a sentence, 40–80 ms across a sentence boundary. Never a hard butt join.

**Pauses are shortened, never erased.** A cut never produces a 0 ms gap. A minimum 80–150 ms of room tone is preserved, sampled from the quietest nearby frames so the floor matches. Dead-air trimming brings a 3-second pause down to ~400 ms; it does not delete it. Speech with no breathing room reads as robotic even when every word is intact.

**Video cuts land on frame boundaries.** For a static talking-head shot an invisible audio seam carries the edit; the frame jump is barely perceptible. An optional 2–3 frame dissolve is available for softening, off by default because it costs encode time.

**One loudness normalization pass** (EBU R128 to −14 LUFS) so clips are consistent with each other and across platforms.

---

## 6. Render

A **single ffmpeg pass**, built as one `filter_complex`:

```
trim/atrim per kept range → acrossfade at each seam → concat
  → crop/scale for reframe → subtitles (ASS) burn
  → amix with ducked music (sidechaincompress) → loudnorm
  → H.264 + AAC, CRF 20, preset veryfast, +faststart
```

Why one pass matters on your target hardware: every additional encode of a 3-minute 1080p clip costs roughly a minute of CPU on an 8 GB no-GPU machine. One pass means one minute, not four. Progress comes from `ffmpeg -progress` piped to the UI.

**Exports**
- `MP4` — the finished clip
- `SRT` — sidecar captions
- **FCPXML** — imports into DaVinci Resolve *and* Premiere Pro as an editable timeline, with your cuts intact as real edit points
- **EDL** — the universal fallback
- CapCut takes the MP4 + SRT (it has no project-import format)
- "Open folder" and "Open in…" buttons on the export screen

The FCPXML path matters: it means "edit further in Resolve/Premiere" is a real handoff of an editable timeline, not just a flattened video you have to re-cut.

---

## 7. Efficiency — the top priority

Designed against the floor, not your machine: **no GPU, previous-generation CPU, 8 GB RAM.**

### Dependency discipline
`fastapi`, `uvicorn`, `numpy`, `onnxruntime` (CPU), `sherpa-onnx`, `yt-dlp`, `httpx`, `jinja2`, plus stdlib `sqlite3`. 

**Explicitly excluded:** torch, librosa, scipy, pandas, moviepy, opencv. Each would add hundreds of megabytes and, worse, pull video decoding into Python. Install footprint ≈ 150 MB of packages plus ~60–80 MB of models, against several gigabytes for a torch-based build.

### Memory budget (15-minute source)
| Item | Size |
|---|---|
| 16 kHz mono float32 audio | 57 MB |
| RMS envelope (10 ms hops) | 0.4 MB |
| Transcript + word timings | < 1 MB |
| int8 ASR model resident | ~80 MB |
| FastAPI + Python baseline | ~90 MB |
| **Target peak RSS** | **< 700 MB** |

Under 700 MB means the app coexists with a browser and a few tabs on an 8 GB machine without swapping. Swapping, not raw CPU, is what makes tools like this unusable on low-end hardware.

### Rules
- **Python never decodes video.** All video work is ffmpeg, as a subprocess, streaming.
- **ASR is chunked**, 30 s at a time. Peak RAM is flat in video length — a 2-hour file costs no more than a 15-minute one.
- **One job at a time**, queued. Parallel encodes on a weak CPU finish later than sequential ones and risk swapping.
- **Transcript and envelope cached by source hash.** Clip two, three and four from the same recording are nearly free. This is what makes "several clips per run" cheap rather than 4× the work.
- **Preview renders nothing.** No proxy files, no scrub-cache.
- **Frontend has no build step** — vanilla JS and CSS, a handful of files, works offline with no CDN.
- **Progress via Server-Sent Events** — lighter than websockets, auto-reconnecting, no extra dependency.
- **Clean cancellation** — kills the ffmpeg/ASR subprocess and releases buffers.

### Low-end auto-detection
At startup the app reads core count and total RAM. Under 4 physical cores or under 8 GB it switches to: the smallest ASR model, a coarser 20 ms envelope hop, encode preset `superfast`, and a 1080p output cap. Shown plainly on the health page as "Low-resource mode: on", with a manual override.

### Expected timings
| Machine | 15-min transcribe | 3-min render |
|---|---|---|
| Your i7-1255U | ~2–3 min | ~1 min |
| 8 GB, older i5, no GPU | ~5–7 min | ~2–3 min |

Both one-time per source; every later clip skips transcription entirely.

---

## 8. Setup, folders, retention

### First run
One `run.bat` (and `run.sh`): creates a venv, installs pinned dependencies, starts the server, opens the browser. Then a setup screen downloads what's missing — ffmpeg, the ASR model, yt-dlp — each with a **pinned version and SHA-256 checksum**, visible progress, retry on failure, and a clear error if a download is unavailable. Models land in the user data directory, never in the project folder.

A **health page** lists every dependency with its version and a green/red status, plus a one-click fix for each. The "easy setup" promise fails on the first bad download otherwise, and you need to be able to see *why*.

Your machine already has ffmpeg and Python 3.12.10, so your first run only fetches the ASR model.

### Folders
```
%LOCALAPPDATA%\Softcut\
  models\     downloaded once, never auto-cleared
  cache\      transcripts, envelopes  (safe to clear, costs re-analysis)
  temp\       ffmpeg scratch          (safe to clear anytime)
  projects\   your clip decisions, cut lists, settings
  logs\       JSONL + SQLite
output\       finished videos — you choose the location, never auto-cleared
```

### Retention
Setting with options **daily / every 3 days / weekly / monthly / never**, plus a size cap (default 10 GB) and a "Clear now" button that shows exactly how much it will free before you confirm. Cleanup runs at launch and on a timer. It never touches `output/`, `models/`, or any project currently open.

---

## 9. Music defaults (my call, as asked)

You supply the track. The app gives you:

- **Volume** — a slider, default −20 dB under speech
- **Ducking** — automatic sidechain compression keyed to your voice, default 12 dB of duck with a 200 ms attack and 600 ms release, so music drops under words and swells in gaps without you keyframing anything
- **Fades** — 1.5 s in, 2 s out by default
- **Timeline in/out** — where music starts and stops in the clip; defaults to starting at the first word and ending with the video
- **Track in/out** — which part of the track to use, so you can skip a slow intro
- **Fit** — loop or trim to the clip length, chosen automatically with a manual override

On **pacing**, which was ambiguous: I've read it as the *rhythm of the music against your speech* and implemented it as the duck envelope plus fade lengths above, rather than tempo-stretching the track or beat-syncing cuts. Beat-syncing would force cut points away from the silence troughs that keep edits clean — it would actively fight section 5. If you meant tempo (speeding the track to fit), say so and I'll add it as an explicit control.

---

## 10. Logging

Every job writes a row: source, duration, clips produced, cuts by type, accepted vs rejected ratio, processing time, model used, tokens and cost if a cloud key was active. SQLite for querying, JSONL for durability, CSV/XLSX export always available.

For Google Sheets / Excel, v1 writes to a folder you choose — point it at your OneDrive or Google Drive folder and sync happens for free, with no OAuth, no tokens and no cloud dependency. Direct Sheets API sync is a later addition if you want live append; it's the one part of this that genuinely fights the "easy setup" and "works offline" goals.

---

## 11. Onboarding & API guide

**Walkthrough** on first launch — 5 short steps: what it does, paste or upload, approve the cards, polish, export. Skippable, re-openable from Help, never shown again unless asked.

**API setup page** — step-by-step with clickable links:
1. Open [aistudio.google.com/apikey](https://aistudio.google.com/apikey)
2. Sign in with a Google account
3. Create API key
4. Paste it here
5. Press **Test key** — one tiny call, instant success/failure with a readable reason

Labelled **optional** throughout, with the free-tier limits stated and a visible note that the app works fully without it. Keys are stored in a local config with restrictive file permissions, never written to logs, never sent anywhere but the provider you chose. Claude and Ollama get the same treatment on the same page.

---

## 12. Build order

All of it is v1. This is the order, each phase independently testable.

**Phase 1 — the spine.** Ingest → audio extract → ASR → rules engine → cut cards → virtual preview → single-pass render → MP4. The moment this works, the app is already useful on full-length video.

**Phase 2 — the brains and the polish.** Clip candidate scoring (local, then LLM), the LLM cut-review pass, the API setup page, captions, reframe.

**Phase 3 — the surroundings.** Music, FCPXML/EDL export, logging and CSV, retention settings, health page, onboarding walkthrough, responsive pass down to 380 px.

---

## 13. Honest limits

Worth knowing up front rather than discovering mid-edit:

- **ASR timestamps are ±50 ms.** Mitigated by snapping to silence troughs, not eliminated.
- **Fast or slurred speech will produce misses.** The approval step is the safety net; expect to reject some proposals early while you calibrate the aggressiveness preset.
- **Some mid-breath cuts will be audible** no matter how good the crossfade. These are badged "risky seam" so you can audition them specifically.
- **First transcription of a 15-minute file takes minutes** on a low-end machine. Cached afterwards, so it is a one-time cost per source.
- **yt-dlp breaks whenever sites change.** There's an update button, and failures report clearly instead of hanging.
- **The browser preview approximates crossfades.** The render is smoother than the preview, never rougher.
- **Clip scoring is a matter of taste.** It will propose a window you'd never pick. That's why the in/out points are draggable and the LLM pass is an assistant, not an authority.

---

## 14. Project layout (planned)

```
Video Editor/
  run.bat / run.sh          one-command launch
  requirements.txt          pinned
  PLAN.md                   this file
  app/
    main.py                 FastAPI app, routes, SSE
    config.py               paths, settings, low-resource detection
    setup/                  first-run downloads, checksums, health
    ingest/                 yt-dlp, upload, ffprobe
    audio/                  wav extract, numpy envelope, noise floor
    asr/                    sherpa-onnx chunked recognizer
    analyze/                rules engine (repeats, fillers, pauses, …)
    brains/                 LLM providers: gemini, claude, ollama, offline
    select/                 clip candidate scoring
    cut/                    seam snapping, crossfade planning, cut list
    render/                 filter_complex builder, ffmpeg runner
    captions/               ASS presets
    export/                 fcpxml, edl, srt
    store/                  sqlite, projects, cache, retention
  web/
    index.html  app.js  styles.css      no build step
```
