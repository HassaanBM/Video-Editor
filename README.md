# Softcut

Local-first speech cleanup for talking-head video. Finds repeats, false starts,
stutters, filler and dead air in your own recordings, proposes soft cuts you
approve one by one, and renders the result in a single ffmpeg pass.

Nothing leaves your machine. Nothing runs in the cloud. Your source file is
never modified.

See [PLAN.md](PLAN.md) for the full product and architecture plan, including the
reasoning behind the cut technique and the memory budget.

---

## Running it

**Windows**

```powershell
.\run.bat
```

**macOS / Linux**

```bash
./run.sh
```

The first run creates a virtual environment, installs dependencies, writes
`requirements.lock.txt`, and opens <http://127.0.0.1:8777/> in your browser.

The console window it opens **is** the app — it stays in the foreground while
Softcut runs, prints the address it is serving on, and waits for a keypress
before closing so you can read any error. Close that window, or press Ctrl+C
in it, to stop Softcut. Launching it twice is harmless: the second one notices
the port is taken and says so rather than failing cryptically.

Then open **Setup** and download the speech model (about 90 MB, once). ffmpeg is
detected automatically if it's on your PATH; on Windows there's a download
button if it isn't.

## Using it

1. **Add a video** — paste a link, upload a file, or give the full path to a
   file already on this PC. The path option is the fast one: it reads the file
   in place instead of copying it.
2. **Find the best bits** — turns a long recording into 3–5 candidate clips,
   each with a suggested title and the reason it was picked. Drag the bounds,
   rename them, delete the ones you don't want, or add your own.
3. **Approve the cuts** — each suggestion is a card. *Audition* plays about a
   second either side of the join so you hear the seam before you commit.
   Toggles across the top control which classes of problem are proposed at all.
4. **Make it yours** — the **Brand** screen holds the show name, the tagline,
   the logo, the tab icon, the link preview, the colours the overlays use and
   your own fonts. Everything is previewed with the real renderer, so a colour
   change shows you the actual card rather than a swatch.
5. **Put things on screen** — *Find the questions* splits the recording into
   the questions being answered and builds a full-frame card for each one plus
   a running tag in the corner; or add any of the five kinds by hand. The
   preview shows the real picture, drawn by the renderer, over the video.
6. **Make your own cuts** — drag across the bar under the video to pick a
   range, or press <kbd>I</kbd> and <kbd>O</kbd> while it plays to mark the
   start and the end. *Cut this out* removes it; *Keep this* tells Softcut to
   leave that stretch alone. Your edits appear as chips you can click to
   select again or undo. A cut you make lands exactly where you drew it — the
   seam snapping only ever applies to cuts Softcut proposed itself.
7. **Set the look** — shape (original, 16:9, 9:16, 1:1, 4:5) with a manual
   crop nudge, and captions in four presets. Both are per clip. **Also
   export** ticks as many other shapes as you want: one render writes one file
   per shape, with the overlays and captions laid out again for each rather
   than scaled, so a headline stays readable whichever way round it is.
   The crop can also **move**: put a keyframe at one moment, another further
   along with the frame aimed somewhere else, and it pans between them. Add as
   many as you like, in either direction. The crop rectangle on the preview
   moves with it, so you see the pan before you render.
8. **Add music** (optional) — your own track, with volume, fades, which part
   of the track to use, and how hard it dips under your voice. Drag the block
   in the music lane to move it or trim it, and **you hear it in the preview**
   before anything is rendered: the fades and the ducking are applied live, so
   you can set the level by ear instead of by rendering and listening.
9. **Preview** — plays your original file and skips the cuts live. No rendering,
   no temp video. What you hear is what the export contains, with slightly
   rougher seams than the real crossfades. The player is the browser's own, so
   clicking the picture plays and pauses it and the usual controls are where
   you expect them; **Speed** runs from 0.25× to 4× and the cuts are still
   skipped at every speed.
10. **Render** — one ffmpeg pass does cuts, crossfades, reframing, captions,
   music and loudness. Output lands in your chosen folder with a `.srt`, a
   `.txt` transcript, and an editable timeline. *Timeline only* skips the
   encode entirely when you just want the cuts in another editor.

## Taking it into another editor

Every render also writes, beside the mp4:

| File | Opens in |
|---|---|
| `.fcpxml` | DaVinci Resolve, Premiere Pro ("Final Cut Pro XML") |
| `.edl` | essentially every NLE, as a fallback |
| ` cuts.csv` | a spreadsheet — every keep and cut with timecode |
| `.srt` | anything, including CapCut |

The FCPXML points at your **original file** with each cut as a real edit point,
so the timeline opens with the clips already trimmed and still movable — slide
an edit, pull a handle back, delete a cut. That is the difference between a
handoff and a flattened video you have to re-cut. CapCut has no project import
format, so it gets the mp4 and the `.srt`.

Turn the timeline files off in Setup if you don't want them.

## AI assistance (optional)

Softcut works fully without it. A model sharpens two things: picking which
minutes are worth posting, and double-checking cuts before you approve them.

Setup → AI assistance walks through getting a free key from Google AI Studio,
with a **Test connection** button that lists the models your key can actually
reach, so there is no model name to guess at. Anthropic Claude and local Ollama
work the same way.

If you add a key, the **transcript text** is sent to that provider — never your
audio, video or file paths. A 15-minute recording is roughly 15 KB of text.
Ollama keeps even that on this machine. Keys are stored in their own file, never
in settings, never logged.

The AI is deliberately kept on a short leash: it may *veto* cuts the rules
proposed but is never asked to confirm them, so a confused reply can only make
the edit gentler. Redundancy spans it flags arrive switched **off**, because a
wrong 20-second cut is a different order of mistake from a wrong 0.2-second one.

## What's built so far

**Phase 1 — the spine**

- ingest from URL (yt-dlp) or local file
- 16 kHz mono extraction and a streaming loudness envelope
- chunked offline transcription with word timings (sherpa-onnx, int8, CPU)
- rules engine: repeated words, repeated phrases and false starts, stutters,
  filler words, dead air, breaths, mumble flagging
- silence at the start and end removed by default, driven by word timings
  rather than loudness (a room with a fan in it sits above any sane silence
  threshold), with a guard that pulls the trim back if there is sustained
  loud audio the recogniser may have missed
- seam placement (silence trough + zero crossing), per-junction crossfades,
  room-tone preservation
- review UI with cut cards, seam audition, zero-render preview, live transcript
- single-pass render with EBU R128 loudness normalisation
- health page, model download with checksum locking, cache retention, job log

**Phase 2 — the brains and the polish**

- clip selection: several publishable excerpts from one recording, scored
  locally (TF-IDF salience, speech density, loudness, pause structure) or by a
  model, then edited by you
- optional LLM pass over cut proposals, with provider model discovery
- captions in four presets, burned in and/or as a sidecar `.srt`, timed to the
  *output* timeline
- wide / vertical / square / portrait reframing with a manual crop nudge and a
  live crop overlay on the preview
- several shapes from one render, each laid out for its own frame, with the
  transcript, subtitles and timeline written once rather than once per shape
- crop keyframes: the frame pans between the points you set, as one ffmpeg
  expression rather than a tracker, so it costs nothing at render time
- on-screen overlays — full-frame question cards, corner tags, note strips,
  lower thirds and points that build — drawn as pictures by the same code
  that previews them, so the preview cannot disagree with the export
- all of it folded into the same single render pass

**Phase 3 — the surroundings**

- background music: volume, fades, which part of the track, loop or let it
  end, and ducking under the voice via sidechain compression — keyed off a
  *normalised* copy of the voice, so "medium" means the same dip whether the
  camera recorded loud or quiet
- an audible music preview: the browser applies the same volume, fades and
  duck depth, with the duck figures measured from the real render rather than
  estimated, and re-measured by the self-test so they cannot drift
- a draggable music lane on the finished clip's timeline
- FCPXML, EDL and CSV cut-list export, during a render or on its own
- job log mirrored to a folder your cloud drive already syncs, so it lands in
  Sheets or Excel with no account to connect
- hand editing: drag a range on the timeline (or mark in and out with I and O)
  and either cut it or protect it from the automatic pass
- **Find the questions**: splits the recording into the questions being
  answered and builds the cards and tags, with a model if you have a key and
  from pauses and word salience if you do not
- captions get a real top/bottom position, and the app says when an overlay
  and the captions want the same edge instead of silently moving one
- a **Brand** screen: your show name, tagline, logo, tab icon and link preview,
  the eight colours the overlays are drawn in, and your own fonts. The tab
  icon and the link preview are drawn from your colours until you replace
  them, so there is nothing to set up and nothing to go stale
- the browser's own video controls, with playback speed from 0.25× to 4×
- responsive down to 380 px

All three phases from PLAN.md are built.

## Checking it still works

```powershell
.\.venv\Scripts\python.exe selftest.py
```

Runs the rules engine against a scripted transcript, validates cut plans and
crop geometry, checks captions land on the output timeline, exercises the clip
scorer and the LLM reply parser, verifies the FCPXML lays clips end to end with
the right in-points, and renders three real videos: one 16:9, one vertical with
burned captions, and one with music over a deliberately silent passage — then
measures that the silence actually filled (−91 dBFS to −27 dBFS).

Audio/video sync is checked by counting actual frames and samples rather than
trusting the container's duration field, across plans with 1, 5 and 11 cuts.

## Where things live

| What | Where |
|---|---|
| Models, cache, temp, projects, logs | `%LOCALAPPDATA%\Softcut\` |
| Finished videos | your chosen output folder (default `~\Videos\Softcut`) |
| Settings | `%LOCALAPPDATA%\Softcut\settings.json` |
| Job log | `%LOCALAPPDATA%\Softcut\logs\softcut.sqlite3` + `jobs.jsonl` |

Cache and temp are cleared on the schedule you pick in Setup (daily, 3 days,
weekly, monthly, never) and capped by size. Models, projects and your output
folder are never cleared automatically.

## Notes from real footage

Tested against a 4.6-minute HEVC 10-bit recording from a phone, which is worth
knowing about because it is the awkward case:

- **HEVC/H.265 can't play in a browser**, so Softcut builds a small preview
  copy first. That encode is usually the longest part of the job and has its
  own progress stage. An H.264 source skips it entirely.
- **10-bit sources need the preview forced to 8-bit.** Left alone, x264 copies
  the source's bit depth and produces High 10, which no browser decodes — the
  preview would be a black rectangle.
- **Transcription is fast**: around 45× realtime, so a 15-minute recording is
  transcribed in roughly 20 seconds. The preview copy, not the speech model,
  is what you wait for.
- **The larger model is not automatically better.** On accented speech it
  mis-heard the same domain words as the small one, for 4× the download. Try
  it only if the small model is clearly failing you.
- **Caption text inherits transcription errors.** Read the transcript before
  burning captions in; the `.srt` is editable in any text editor.

## Design constraints

Built for the floor, not for a workstation: **no GPU, previous-generation CPU,
8 GB RAM.**

- numpy + onnxruntime + ffmpeg only. No torch, librosa, scipy, pandas or
  OpenCV — that's the difference between a 150 MB install and several GB.
- Python never decodes video; every frame-level operation is an ffmpeg
  subprocess.
- Audio is never fully loaded. Transcription streams in silence-aligned chunks,
  so peak memory is flat in video length.
- One job at a time. Two parallel encodes on a four-thread CPU finish later than
  the same two run sequentially, and invite swapping on 8 GB.
- The preview renders nothing at all.
