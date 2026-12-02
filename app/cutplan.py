"""Turning approved proposals into kept ranges, seams and crossfades.

This module is where "sounds human" is actually implemented. Three rules do
most of the work:

1. A seam lands in the quietest point of the gap it sits in, not on the ASR
   word boundary (those are +/-50 ms sloppy, and cutting into a consonant
   onset is what makes automated edits sound chopped).
2. A seam can only ever move *earlier*, into silence that was already going to
   be removed. It can never grow into speech you chose to keep.
3. A cut never produces a zero-length gap. At least MIN_ROOM_TONE_MS of real
   room tone survives next to the following word, so the result breathes.

Your own edits override all three. A range you marked to cut is removed at the
boundaries you set, not at the ones the snapper would prefer: you picked them
by eye and ear, and silently moving a seam 120 ms from where you put it is the
kind of help nobody asked for. A range you marked to protect is carved out of
every automatic removal before the plan is built, so the engine cannot reach
inside it. Rule 1 still applies to everything the engine proposed by itself.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field

from .analyze import Proposal
from .asr import Word
from .audio import Envelope, WavReader, nearest_zero_crossing
from .config import (
    MIN_KEPT_MS, MIN_ROOM_TONE_MS, SEAM_SEARCH_MS, SENTENCE_GAP_S,
    XFADE_INTRA_MS, XFADE_SENTENCE_MS,
)


@dataclass
class Removal:
    start: float
    end: float
    kind: str
    proposal_id: str

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class CutPlan:
    kept: list[tuple[float, float]] = field(default_factory=list)
    xfades: list[float] = field(default_factory=list)      # len(kept) - 1
    removals: list[Removal] = field(default_factory=list)
    protect: list[tuple[float, float]] = field(default_factory=list)
    source_duration: float = 0.0
    clip_start: float = 0.0
    clip_end: float = 0.0
    edge_trimmed: float = 0.0

    @property
    def output_duration(self) -> float:
        return round(sum(e - s for s, e in self.kept), 3)

    @property
    def removed_seconds(self) -> float:
        return round(max(0.0, (self.clip_end - self.clip_start) - self.output_duration), 3)

    def stats(self) -> dict:
        span = max(0.001, self.clip_end - self.clip_start)
        return {
            "source_duration": round(self.source_duration, 3),
            "clip_start": round(self.clip_start, 3),
            "clip_end": round(self.clip_end, 3),
            "output_duration": self.output_duration,
            "removed_seconds": self.removed_seconds,
            "removed_percent": round(100.0 * self.removed_seconds / span, 1),
            "cuts": len(self.removals),
            "segments": len(self.kept),
            "edge_trimmed": round(self.edge_trimmed, 2),
            "manual_cuts": sum(1 for r in self.removals if r.kind in ("manual", "mixed")),
            "protected": len(self.protect),
        }

    def source_to_output(self, t: float) -> float:
        """Map a time in the source onto the rendered timeline.

        Captions need this: a word at 7:12 in the recording lands somewhere
        quite different once everything before it has been trimmed.
        """
        acc = 0.0
        for s, e in self.kept:
            if t < s:
                return acc
            if t <= e:
                return acc + (t - s)
            acc += e - s
        return acc

    def contains(self, t: float) -> bool:
        return any(s <= t <= e for s, e in self.kept)

    def to_dict(self) -> dict:
        return {
            "kept": [[round(s, 3), round(e, 3)] for s, e in self.kept],
            "xfades": [round(x, 4) for x in self.xfades],
            "removals": [
                {"start": round(r.start, 3), "end": round(r.end, 3),
                 "kind": r.kind, "id": r.proposal_id}
                for r in self.removals
            ],
            "protect": [[round(s, 3), round(e, 3)] for s, e in self.protect],
            "stats": self.stats(),
        }


# ----------------------------------------------------------------- snapping ---

class _Neighbours:
    """Fast lookup of the kept word boundaries around a time."""

    def __init__(self, words: list[Word]):
        self.starts = [w.start for w in words]
        self.ends = [w.end for w in words]

    def prev_end(self, t: float, floor: float) -> float:
        i = bisect_right(self.ends, t) - 1
        return max(floor, self.ends[i]) if i >= 0 else floor

    def next_start(self, t: float, ceil: float) -> float:
        i = bisect_left(self.starts, t)
        return min(ceil, self.starts[i]) if i < len(self.starts) else ceil


def _snap_cut(
    removal: Removal,
    env: Envelope,
    neighbours: _Neighbours,
    reader: WavReader | None,
    bounds: tuple[float, float],
) -> Removal:
    search = SEAM_SEARCH_MS / 1000.0
    lo_bound, hi_bound = bounds

    # Left edge: hunt backwards into the silence that precedes the removal.
    left_floor = max(lo_bound, neighbours.prev_end(removal.start, lo_bound),
                     removal.start - search)
    start = removal.start
    if left_floor < removal.start:
        mid = (left_floor + removal.start) / 2.0
        start = env.find_trough(mid, (removal.start - left_floor) / 2.0)
        start = min(max(start, left_floor), removal.start)

    # Right edge: only ever moves earlier, so kept speech is never clipped.
    right_floor = max(start, removal.end - search)
    end = removal.end
    if right_floor < removal.end:
        mid = (right_floor + removal.end) / 2.0
        end = env.find_trough(mid, (removal.end - right_floor) / 2.0)
        end = min(max(end, right_floor), removal.end)

    # Keep real room tone next to the following word.
    room = MIN_ROOM_TONE_MS / 1000.0
    if end - start > room + 0.02 and not env.is_speech(end - room / 2):
        end -= room

    if reader is not None:
        start = nearest_zero_crossing(reader, start)
        end = nearest_zero_crossing(reader, end)

    start = min(max(start, lo_bound), hi_bound)
    end = min(max(end, start), hi_bound)
    return Removal(start, end, removal.kind, removal.proposal_id)


def _snap_pause(
    removal: Removal,
    env: Envelope,
    reader: WavReader | None,
    bounds: tuple[float, float],
) -> Removal:
    """Pauses are already inside silence; both edges can move freely in it."""
    search = min(SEAM_SEARCH_MS / 1000.0, removal.duration / 3.0)
    start, end = removal.start, removal.end
    if search > 0.005:
        start = env.find_trough(start, search)
        end = env.find_trough(end, search)
        if end <= start:
            start, end = removal.start, removal.end
    if reader is not None:
        start = nearest_zero_crossing(reader, start)
        end = nearest_zero_crossing(reader, end)
    lo, hi = bounds
    start = min(max(start, lo), hi)
    end = min(max(end, start), hi)
    return Removal(start, end, removal.kind, removal.proposal_id)


def _snap_manual(
    removal: Removal,
    reader: WavReader | None,
    bounds: tuple[float, float],
) -> Removal:
    """A cut you made yourself, honoured where you put it.

    No trough hunting: the edges you chose are the edges. The only adjustment
    is a sub-millisecond slide to the nearest zero crossing, which cannot move
    the seam anywhere you would notice and is what stops a cut from clicking.
    """
    lo, hi = bounds
    start, end = removal.start, removal.end
    if reader is not None:
        start = nearest_zero_crossing(reader, start)
        end = nearest_zero_crossing(reader, end)
    start = min(max(start, lo), hi)
    end = min(max(end, start), hi)
    return Removal(start, end, removal.kind, removal.proposal_id)


def merge_ranges(
    ranges: list[tuple[float, float]], touch: float = 0.0
) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for s, e in sorted(ranges):
        if out and s - out[-1][1] <= touch:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def normalize_manual(
    edits, lo: float, hi: float
) -> tuple[list[Removal], list[tuple[float, float]]]:
    """Split your own edits into removals and protected ranges.

    Both are clipped to the clip's bounds, so an edit made against the whole
    recording does not leak into a 30-second clip taken from the middle of it.
    """
    cuts: list[Removal] = []
    keeps: list[tuple[float, float]] = []
    for e in (edits or []):
        try:
            s = float(e["start"])
            t = float(e["end"])
        except (TypeError, ValueError, KeyError, AttributeError, IndexError):
            continue
        if t < s:
            s, t = t, s
        s = min(max(s, lo), hi)
        t = min(max(t, lo), hi)
        if t - s <= 0.01:
            continue
        if str(e.get("mode", "cut")) == "keep":
            keeps.append((s, t))
        else:
            cuts.append(Removal(s, t, "manual", str(e.get("id") or "manual")))
    cuts.sort(key=lambda r: r.start)
    return cuts, merge_ranges(keeps, touch=0.0)


def _touches(ranges: list[tuple[float, float]], s: float, e: float) -> bool:
    return any(rs < e and re > s for rs, re in ranges)


def _subtract(removal: Removal, protect: list[tuple[float, float]]) -> list[Removal]:
    """What is left of an automatic removal once protected ranges are carved out.

    One removal can become two: protect the middle of a long pause and the
    engine may still shorten both halves of it.
    """
    pieces = [(removal.start, removal.end)]
    for ps, pe in protect:
        nxt: list[tuple[float, float]] = []
        for s, e in pieces:
            if pe <= s or ps >= e:
                nxt.append((s, e))
                continue
            if s < ps:
                nxt.append((s, min(ps, e)))
            if e > pe:
                nxt.append((max(pe, s), e))
        pieces = nxt
    return [
        Removal(s, e, removal.kind, removal.proposal_id)
        for s, e in pieces if e - s > 0.005
    ]


EDGE_HEADROOM_S = 0.25


def _first_speech(env: Envelope, start: float, end: float, min_run: float = 0.06):
    i, j = env.frame(start), env.frame(end)
    need = max(1, int(min_run / env.hop_s))
    run = 0
    for k in range(i, max(i + 1, j)):
        if env.db[k] >= env.threshold_db:
            run += 1
            if run >= need:
                return env.time(k - run + 1)
        else:
            run = 0
    return None


def _last_speech(env: Envelope, start: float, end: float, min_run: float = 0.06):
    i, j = env.frame(start), env.frame(end)
    need = max(1, int(min_run / env.hop_s))
    run = 0
    for k in range(max(i + 1, j) - 1, i - 1, -1):
        if env.db[k] >= env.threshold_db:
            run += 1
            if run >= need:
                return env.time(k + run)
        else:
            run = 0
    return None


ISOLATED_WORD_GAP_S = 1.5       # a lone word this far from any other is noise
# How long loud audio must persist before the edge trim treats it as speech
# the recogniser missed. Half a second catches a door, a chair or the speaker
# reaching for the stop button and refuses to trim a silent tail because of
# it. Spoken sentences hold energy far longer than any of those.
LOUD_RUN_S = 1.2


def _sustained_run(
    env: Envelope, start: float, end: float, level_db: float, min_run: float
) -> float | None:
    """Earliest time in [start, end] with `min_run` seconds above `level_db`."""
    i, j = env.frame(start), env.frame(end)
    need = max(1, int(min_run / env.hop_s))
    run = 0
    for k in range(i, max(i + 1, j)):
        if env.db[k] >= level_db:
            run += 1
            if run >= need:
                return env.time(k - run + 1)
        else:
            run = 0
    return None


def _sustained_run_end(
    env: Envelope, start: float, end: float, level_db: float, min_run: float
) -> float | None:
    """End time of the LAST sustained run above `level_db` in the range."""
    i, j = env.frame(start), env.frame(end)
    need = max(1, int(min_run / env.hop_s))
    run = 0
    for k in range(max(i + 1, j) - 1, i - 1, -1):
        if env.db[k] >= level_db:
            run += 1
            if run >= need:
                return env.time(k + run)
        else:
            run = 0
    return None


def _speech_bounds(words: list[Word], lo: float, hi: float) -> tuple[float, float] | None:
    """First and last word that belong to a run of actual talking.

    Leading and trailing singletons are skipped: a recogniser given eleven
    seconds of room tone will often emit one short word in it, and treating
    that as the start of the content defeats the whole trim.
    """
    inside = [w for w in words if w.end > lo and w.start < hi]
    if not inside:
        return None
    if len(inside) == 1:
        return inside[0].start, inside[0].end

    first = inside[0]
    for i in range(len(inside) - 1):
        if inside[i + 1].start - inside[i].end <= ISOLATED_WORD_GAP_S:
            first = inside[i]
            break
    last = inside[-1]
    for i in range(len(inside) - 1, 0, -1):
        if inside[i].start - inside[i - 1].end <= ISOLATED_WORD_GAP_S:
            last = inside[i]
            break
    return max(first.start, lo), min(last.end, hi)


def _trim_edges(
    kept: list[tuple[float, float]],
    env: Envelope,
    words: list[Word],
    headroom: float = EDGE_HEADROOM_S,
    protect: list[tuple[float, float]] | None = None,
) -> tuple[list[tuple[float, float]], float]:
    """Drop dead air before the first word and after the last.

    A real recording begins with the speaker reaching away from the record
    button and ends the same way — this one opened with eleven seconds of
    nothing and ended with fifteen. That is not a pause inside a thought, it
    is the top and tail, and it should go without being asked.

    Driven by word timings rather than by loudness: a room with a fan in it
    sits above any sane silence threshold, so an energy-based trim gives up
    after a second. A loudness guard still applies in the other direction —
    if there is sustained *loud* audio in the stretch about to be removed,
    the recogniser probably missed a sentence, so the trim is pulled back.
    """
    if not kept:
        return kept, 0.0
    bounds = _speech_bounds(words, kept[0][0], kept[-1][1])
    if bounds is None:
        return kept, 0.0

    speech_start, speech_end = bounds
    loud_db = env.noise_db + 0.6 * (env.speech_db - env.noise_db)
    trimmed = 0.0
    min_kept = MIN_KEPT_MS / 1000.0
    protect = protect or []

    # A protected range at the top or the tail is you saying, in as many
    # words, "leave this end alone" — a held beat before the first line, a
    # look to camera after the last one. So the automatic trim steps aside for
    # that end entirely rather than trying to work around the range. Clamping
    # instead of yielding was tried and is worse: it can make protecting one
    # stretch cause a *longer* trim somewhere else in the same segment, which
    # is the opposite of what the word "protect" promises.
    head_s, head_e = kept[0]
    new_s = max(head_s, speech_start - headroom)
    if _touches(protect, head_s, head_e):
        new_s = head_s
    if new_s - head_s > 0.4:
        missed = _sustained_run(env, head_s, new_s, loud_db, LOUD_RUN_S)
        if missed is not None:
            new_s = max(head_s, min(new_s, missed - headroom))
        if new_s - head_s > 0.4 and head_e - new_s >= min_kept:
            trimmed += new_s - head_s
            kept[0] = (new_s, head_e)

    tail_s, tail_e = kept[-1]
    new_e = min(tail_e, speech_end + headroom)
    if _touches(protect, tail_s, tail_e):
        new_e = tail_e
    if tail_e - new_e > 0.4:
        # Pull back only as far as the missed audio actually reaches, rather
        # than abandoning the trim entirely over one late noise.
        missed = _sustained_run_end(env, new_e, tail_e, loud_db, LOUD_RUN_S)
        if missed is not None:
            new_e = min(tail_e, max(new_e, missed + headroom))
        if tail_e - new_e > 0.4 and new_e - tail_s >= min_kept:
            trimmed += tail_e - new_e
            kept[-1] = (tail_s, new_e)

    return kept, trimmed


MIN_XFADE_S = 0.005

# Note on output length, measured rather than assumed:
#
# Audio and video come out sample-exact — a direct frame-and-sample count over
# plans with 1, 5 and 11 cuts shows 0 ms difference when the plan lands on
# frame boundaries. When it doesn't, the container reports up to ~100 ms
# between the two streams: the video quantises down to a whole frame while AAC
# quantises up to a whole audio frame and adds encoder priming. That is tail
# padding, not drift — it does not grow with length or cut count.
#
# Snapping the plan's total to an exact frame multiple was tried and made it
# worse: ffmpeg's `trim` treats `end` as exclusive, so a boundary landing
# exactly on a frame drops that frame. Getting it truly exact would mean
# aligning every segment edge to the frame grid, which would drag seams off
# the silence troughs they are carefully placed in — a real audible cost to
# fix an inaudible one.


def _assign_xfades(
    kept: list[tuple[float, float]],
    removals: list[Removal],
) -> tuple[list[tuple[float, float]], list[float], list[Removal]]:
    """Pick a crossfade for every junction, dropping junctions too small to
    fade cleanly.

    If a gap cannot host even a 5 ms fade, the removal was not worth a seam:
    the two kept segments are rejoined and the removal is dropped. That keeps
    the render graph uniform — every junction gets a real crossfade — instead
    of mixing faded and butt joins, which is where clicks come from.
    """
    while True:
        xfades: list[float] = []
        collapse_at: int | None = None
        for i in range(len(kept) - 1):
            gap_len = kept[i + 1][0] - kept[i][1]
            want = (XFADE_SENTENCE_MS if gap_len >= SENTENCE_GAP_S
                    else XFADE_INTRA_MS) / 1000.0
            limit = min(
                gap_len * 0.8,
                (kept[i][1] - kept[i][0]) * 0.4,
                (kept[i + 1][1] - kept[i + 1][0]) * 0.4,
            )
            if limit < MIN_XFADE_S:
                collapse_at = i
                break
            xfades.append(min(want, limit))

        if collapse_at is None:
            return kept, xfades, removals

        lo, hi = kept[collapse_at], kept[collapse_at + 1]
        dropped = (lo[1], hi[0])
        kept = kept[:collapse_at] + [(lo[0], hi[1])] + kept[collapse_at + 2:]
        removals = [
            r for r in removals
            if not (abs(r.start - dropped[0]) < 1e-6 and abs(r.end - dropped[1]) < 1e-6)
        ]


# ------------------------------------------------------------------ planning ---

def build_plan(
    proposals: list[Proposal],
    words: list[Word],
    env: Envelope,
    source_duration: float,
    clip_start: float = 0.0,
    clip_end: float | None = None,
    reader: WavReader | None = None,
    pause_floor_ms: int | None = None,
    pause_threshold_ms: int | None = None,
    fps: float = 0.0,
    trim_edges: bool = True,
    manual_edits: list[dict] | None = None,
) -> CutPlan:
    clip_end = source_duration if clip_end is None else min(clip_end, source_duration)
    clip_start = max(0.0, min(clip_start, clip_end))
    bounds = (clip_start, clip_end)
    neighbours = _Neighbours(words)
    manual_cuts, protect = normalize_manual(manual_edits, clip_start, clip_end)

    raw: list[Removal] = []
    for p in proposals:
        if not p.enabled or p.action == "flag":
            continue
        if p.end <= clip_start or p.start >= clip_end:
            continue

        if p.action == "shorten":
            gap = float(p.meta.get("gap", p.duration))
            floor = (pause_floor_ms if pause_floor_ms is not None
                     else int(p.meta.get("floor_ms", 350))) / 1000.0
            if pause_threshold_ms is not None and gap * 1000.0 < pause_threshold_ms:
                continue
            if gap <= floor + 0.02:
                continue
            remove_len = gap - floor
            r_start = p.start + floor / 2.0
            r = Removal(r_start, r_start + remove_len, p.kind, p.id)
            raw.append(_snap_pause(r, env, reader, bounds))
        else:
            r = Removal(max(p.start, clip_start), min(p.end, clip_end), p.kind, p.id)
            if r.duration <= 0.005:
                continue
            raw.append(_snap_cut(r, env, neighbours, reader, bounds))

    raw = [r for r in raw if r.duration > 0.005]

    # Protected ranges are carved out of the engine's own removals before
    # anything else happens, so nothing downstream has to know about them.
    if protect:
        carved: list[Removal] = []
        for r in raw:
            carved.extend(_subtract(r, protect))
        raw = carved

    # Your own cuts go in last and are not subject to protection — marking a
    # range to cut after protecting it is a change of mind, not a conflict.
    for r in manual_cuts:
        snapped = _snap_manual(r, reader, bounds)
        if snapped.duration > 0.005:
            raw.append(snapped)

    raw.sort(key=lambda r: r.start)

    # Merge overlaps and near-touching removals (a 60 ms island between two
    # cuts is not worth a second seam).
    merged: list[Removal] = []
    for r in raw:
        if merged and r.start - merged[-1].end <= 0.06:
            prev = merged[-1]
            if prev.kind == r.kind:
                kind = prev.kind
            elif "manual" in (prev.kind, r.kind):
                # Absorbing an automatic cut into one of yours leaves it yours
                # as far as the timeline is concerned — you are the reason the
                # seam is there, and removing your edit should remove it.
                kind = "manual"
            else:
                kind = "mixed"
            merged[-1] = Removal(prev.start, max(prev.end, r.end), kind, prev.proposal_id)
        else:
            merged.append(r)

    # Complement -> kept ranges.
    kept: list[tuple[float, float]] = []
    cursor = clip_start
    for r in merged:
        if r.start > cursor:
            kept.append((cursor, r.start))
        cursor = max(cursor, r.end)
    if cursor < clip_end:
        kept.append((cursor, clip_end))

    # Absorb slivers: a 40 ms surviving fragment is a click, not content.
    min_kept = MIN_KEPT_MS / 1000.0
    cleaned: list[tuple[float, float]] = []
    for seg in kept:
        if seg[1] - seg[0] < min_kept:
            continue
        cleaned.append(seg)
    kept = cleaned or ([(clip_start, clip_end)] if clip_end > clip_start else [])

    edge_trimmed = 0.0
    if trim_edges:
        kept, edge_trimmed = _trim_edges(kept, env, words, protect=protect)

    # Crossfade per junction. The audio tail is extended into the removed
    # region by the fade length so the crossfade has material to work with
    # *without* shortening the timeline — shortening it would desync audio
    # from video, since the video side is a hard concat.
    kept, xfades, merged = _assign_xfades(kept, merged)

    return CutPlan(
        kept=kept, xfades=xfades, removals=merged, protect=protect,
        source_duration=source_duration,
        clip_start=clip_start, clip_end=clip_end,
        edge_trimmed=edge_trimmed,
    )
