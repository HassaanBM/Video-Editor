# Softcut — next build

Six things, in the order I'd build them. Each one is usable on its own, so you
can stop or redirect after any of them.

What I took from `9b5932eb…mp4` (11:42, 9 questions) is at the bottom, with the
exact measurements.

---

## 1. Music you can hear, and move  ✅ built

**The problem.** The preview plays the video element. Music is mixed in by
ffmpeg at render time, so the only way to hear whether −20 dB with medium
ducking is right is to spend a minute rendering. And the placement control is
two range sliders stacked on top of each other, which is not a thing you can
aim.

**The fix.**

- A second `<audio>` element in the browser, driven by the same preview clock
  that already skips the cuts. It gets the track from a new
  `GET /api/project/{id}/clip/{cid}/music` (range requests, same as the video).
- Gain is computed in the browser every frame: the volume you set, times the
  fade-in/fade-out envelope, times a duck factor while a word is sounding.
  The word timings are already in the page, so the duck follows your actual
  speech rather than guessing.
- The duck is an approximation of `sidechaincompress`, with the same attack and
  release times, so the *decision* you make in the preview is the right one even
  though the renderer's compressor is the real thing. The preview note will say
  so plainly rather than pretending they are identical.
- Muted automatically while "Play original" is ticked.

**Moving it.** A second lane under the main timeline, on the **output** clock
(the main bar is on the source clock — they are different, and drawing them as
one would be a lie). The music is a block in that lane:

- drag the middle to slide it left and right
- drag either end to trim where it starts or stops
- the numeric readout stays, so you can still be exact

Trade-off I'm making: the preview is a `<audio>` element, so it cannot do a
real sidechain compressor. It will get you to the right settings; it will not
be sample-identical to the render.

---

## 2. Overlays  ✅ built

The main piece. Five kinds, taken from your reference.

### The kinds

| Kind | What it is | Where it sits |
|---|---|---|
| `card` | Full-screen question card. Narrator not visible. | Whole frame |
| `tag` | `Q7` badge + the short question, stays up for the whole answer | A corner |
| `note` | One thin line above the tag — the disclaimer strip | Above the tag |
| `lower_third` | Title + subtitle panel. Your intro and your end card. | A corner |
| `bullets` | Heading plus lines that appear one at a time as you talk | A side or corner |

`bullets` is the "room for answering that fills out" — you give it a heading
and a list, each line gets a time, and they arrive as you reach them.

### How they're drawn

Each overlay is rendered to a transparent PNG in Python and composited by
ffmpeg with `overlay=…:enable='between(t,a,b)'`.

Why not `drawtext`: it cannot wrap a three-line headline, cannot letter-space
the kicker, cannot do a rounded panel or the ghost numeral. Every one of those
is in your reference. Drawing the PNG gives all of it exactly.

Cost: at most one overlay per zone is on screen at a time, and a disabled
`overlay` filter passes the frame through almost free — so a 9-question video
costs roughly three composites per frame, not thirty. I'll measure it on your
machine and put the number in the README rather than claim it.

This needs **Pillow** (~3 MB wheel, no system libraries, CPU only) and two
bundled font weights (Poppins, OFL — about 300 KB, committed to the repo so the
app stays offline and the output is identical on any machine).

### Timing and ordering

- Overlay times are stored in **source** seconds, like everything else, and
  mapped through the cut plan at render time. Same mechanism as the crop
  keyframes.
- Order in the filter graph: cuts → crop → scale → **captions** → **overlays**.
  Overlays last, so a full-screen card covers everything including captions.
- Captions that fall underneath a `card` are dropped rather than hidden, so the
  `.srt` matches what is on screen.

### Captions vs overlays

You're right that they cannot share a zone. So:

- Captions get a real **position** control (bottom / top), not just the existing
  `topbar` preset.
- Every overlay declares its zone. If an overlay's zone collides with the
  caption zone for any part of its life, the UI says so and offers the one-click
  fix ("move captions to the top for this clip").
- No silent auto-moving. It tells you and you decide.

### Getting the text in

Three ways, same as the cuts work now:

1. **By hand** — select a range on the timeline (already possible), then
   *Add overlay*, pick a kind, type the fields.
2. **Find the questions** — a button next to *Find the best bits*. The AI pass
   reads the transcript and comes back with the question list, their timings and
   a short tag for each, and builds the cards and tags for you. You then edit
   them, exactly like the cut cards.
3. **Offline** — the local salience code already finds topic boundaries; it can
   propose the segments and a short label without any key. Worse text, no
   network, still a starting point.

### Preview

The browser shows the **server-rendered PNG** over the video, not a CSS
imitation. One layout engine, so the preview cannot drift from the render.
Preview images are small and cached by a hash of the text and theme.

---

## 3. More than one format per render  ✅ built

Today a clip is one shape. Change:

- Add **16:9** to the shapes (original, 16:9, 9:16, 1:1, 4:5).
- A clip gets an **Also export** list. Tick as many as you want.
- One render job produces one file per format, named `… 9x16.mp4`, `… 1x1.mp4`.
  Overlays and captions are laid out for each shape at its own size — they are
  not scaled copies, so a card headline is readable in 9:16.
- Progress shows a stage per format.

**Assumption I'm making:** the crop offset and keyframes are shared across
formats. They're stored as −1…1 across the available travel, so "30% left"
means the same thing in every shape. Per-format framing is possible later if
sharing turns out to be wrong — say so and I'll do that instead.

---

## 4. Brand folder  ✅ built

A new **Brand** screen in the navigation, backed by `…/Softcut/brand/`:

- logo, favicon, Open Graph image — dropped in, previewed, replaceable
- `brand.json`: app name, tagline, accent colour, card background, font choice
- the app uses them: favicon and OG tags in the page head, logo in the header
- **the overlay theme reads from here too**, so the navy-and-orange from your
  reference is the default, not something hardcoded

Everything ships with a built-in default, so an empty brand folder looks like it
does today.

---

## 5. Custom thumbnail

- Pick an image per clip, or **Use the current frame** to grab what's on screen.
- It is composited as the **first frame** of the render, scaled and padded to the
  output shape, so an upload picks it up automatically.
- Done as an overlay on frame one rather than by prepending a frame: prepending
  shifts audio against video by a frame, overlaying does not change the length
  at all.
- Also embedded as cover art (`attached_pic`) for players that read it.
- Hold length is adjustable if one frame turns out to be too brief for a given
  platform.

---

## 6. README for GitHub

Rewrite `README.md` as the repository front page:

- what it is, in two sentences, and a screenshot
- requirements (Python 3.11+, ffmpeg, 8 GB RAM, no GPU)
- quick start — three commands
- **what it downloads on first launch, and why**: the sherpa-onnx zipformer
  speech model (~90 MB, once, because transcription is local); ffmpeg (~80 MB,
  Windows only, only if it isn't already installed). Nothing else. No account.
- privacy, stated plainly: the video never leaves the machine; only transcript
  *text* is sent anywhere, and only if you add an AI key, and never with Ollama
- the dependency table, with why each one is there and what was deliberately
  left out
- setup for agents: the commands, `selftest.py`, where the code lives
- licence

`PLAN.md` stays as the architecture document; this one is the front door.

---

## Order and rough sizes

| | Piece | Size | Why here |
|---|---|---|---|
| 1 | Music preview + lane | small | You're blocked on it today |
| 2 | Brand folder | small | Overlays theme from it, so it comes first |
| 3 | Overlays | large | The main piece |
| 4 | Multiple formats | medium | Needs overlays to lay out per shape |
| 5 | Thumbnail | small | Independent |
| 6 | README | small | Last, so it describes what's actually there |

Brand moved ahead of overlays because overlays read their colours from it;
doing it the other way round means hardcoding a palette and then unpicking it.

Each piece lands with its own self-test checks and is verified on your own
footage before I move on.

---

## What the reference actually does

Measured from `9b5932eb…mp4`, 1280×720, 11:42, nine questions.

**Palette**

| | |
|---|---|
| Card background | `#0B1729` |
| Accent | `#F48D2A` |
| Headline | `#FFFFFF` |
| Ghost numeral | `#112139` |
| Inactive progress dash | `#2B3651` |
| Panel over video | `#202C3B` at about 88% |

**Question card** (full frame, narrator hidden)

- orange rail down the left of the text block, about 5 px
- kicker `QUESTION 1 OF 9` — accent, uppercase, wide letter-spacing
- headline — white, bold geometric sans, about 8.5% of frame height, wraps to
  three lines, left-aligned
- footer — show name in bold letter-spaced caps, then the tagline in muted grey
- the question number as a giant ghost numeral, bottom right, barely above the
  background
- a progress track of nine dashes at the bottom left; the ones up to and
  including the current question are accent, the rest muted

**Persistent tag** (bottom left, for the whole answer)

- accent square with `Q7` in bold dark text
- dark rounded panel with the short form of the question
- about 5.5% of frame height

**Note strip** — same panel, thinner, one line, directly above the tag. Used
for the legal disclaimer during question 7.

**Lower third** — accent rail on the left, dark panel, title in bold caps,
subtitle underneath. Opens the video (`ASK RIZWAN / Your gas station questions,
answered · Rizwan Shuja`) and closes it (`Got a question? / Drop it in the
comments…`).

**Movement** — the overlays hold still. No sliding or scaling. I'll add a short
fade in and out so they don't pop, and nothing more.
