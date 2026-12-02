"""Finding what the speaker is actually talking about, and turning it into
on-screen overlays.

A talking head answering questions has structure the transcript knows about
and the video does not show. This module recovers that structure — where each
question starts, what it is, and a short form of it — and turns it into a
question card and a running tag.

Two ways in, same output: a model reading the transcript, which is much better
at phrasing a question in six words, and a local pass over pauses and word
salience, which is worse but needs no key and no network. The local one is not
a stub: it is what runs when you have no key, so it has to be usable.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from .asr import Word
from .brains import Brain, BrainError
from .config import Settings
from .select import Passage, build_passages

# A question answered in under this is usually a false split — an aside, or the
# speaker restating the question before answering it.
MIN_SEGMENT_S = 20.0
MAX_QUESTIONS = 20

# How long a question card sits over the picture. The audio keeps running
# underneath, which is what the reference edit does: the card is a title for
# the answer, not a pause in it.
CARD_SECONDS = 2.6


@dataclass
class Segment:
    index: int
    start: float
    end: float
    question: str
    short: str

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


def _tidy(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return (cut or text[:limit]).rstrip(" ,;:-") + "…"


def _sentence_case(text: str) -> str:
    text = text.strip()
    if not text:
        return text
    return text[0].upper() + text[1:]


# ------------------------------------------------------------------- local ---

STOP_OPENERS = {
    "so", "and", "but", "now", "well", "okay", "ok", "right", "then", "also",
    "because", "which", "that", "this", "there", "they", "you", "it", "we",
}


def _short_from(text: str, limit: int = 56) -> str:
    """A tag line from a passage, trimmed to something a corner can hold."""
    words = text.split()
    while words and words[0].lower() in STOP_OPENERS:
        words.pop(0)
    return _tidy(_sentence_case(" ".join(words)), limit)


def find_local(
    passages: list[Passage],
    duration: float,
    want: int = 0,
) -> list[Segment]:
    """Split the transcript at its biggest pauses.

    The only structural signal available without a model is silence, and a
    speaker moving to the next question leaves a longer gap than one carrying
    on with the same thought. Crude, and honestly worse than the model — but
    it runs with no key, no network and no waiting.
    """
    if not passages:
        return []
    if want <= 0:
        want = max(2, min(MAX_QUESTIONS, int(duration // 90) or 2))

    # Candidate boundaries, biggest pause first, keeping segments apart.
    gaps = sorted(
        ((p.gap_before, i) for i, p in enumerate(passages) if i > 0),
        reverse=True,
    )
    first_start = passages[0].start
    last_end = passages[-1].end
    cuts: list[int] = []
    for gap, i in gaps:
        if len(cuts) >= want - 1:
            break
        if gap < 0.45:
            break
        start_t = passages[i].start
        # The ends count as boundaries too. Without this a long pause two
        # seconds in produced a "segment" one word long, which then became a
        # full-screen card that flashed up for a twentieth of a second.
        if start_t - first_start < MIN_SEGMENT_S:
            continue
        if last_end - start_t < MIN_SEGMENT_S:
            continue
        if all(abs(start_t - passages[c].start) >= MIN_SEGMENT_S for c in cuts):
            cuts.append(i)
    cuts.sort()

    bounds = [0] + cuts + [len(passages)]
    out: list[Segment] = []
    for n in range(len(bounds) - 1):
        lo, hi = bounds[n], bounds[n + 1]
        if lo >= hi:
            continue
        # Built from the opening fourteen words rather than the first passage:
        # a passage can be a single "So", and labelling a two-minute answer
        # "So" helps nobody.
        head_words: list[str] = []
        for p in passages[lo:hi]:
            head_words.extend(p.text.split())
            if len(head_words) >= 14:
                break
        head = " ".join(head_words[:14])
        out.append(Segment(
            index=len(out) + 1,
            start=passages[lo].start,
            end=passages[hi - 1].end,
            question=_tidy(_sentence_case(head), 120),
            short=_short_from(head),
        ))
    return out


# --------------------------------------------------------------------- LLM ---

SYSTEM = (
    "You read a transcript of a single-speaker talking-head video and work out "
    "which question each stretch of it answers. The transcript comes from "
    "automatic speech recognition: no punctuation, occasional wrong words, and "
    "no speaker labels. Judge the ideas, not the typos. You reply with JSON "
    "only."
)


def _prompt(passages: list[Passage], want: int) -> str:
    lines = []
    for p in passages:
        mm, ss = divmod(int(p.start), 60)
        lines.append(f"[{p.index}] {mm:02d}:{ss:02d} {p.text}")
    body = "\n".join(lines)
    return (
        f"Transcript, one numbered passage per line:\n\n{body}\n\n"
        f"Split this into the questions the speaker is answering — about "
        f"{want}, fewer if the material does not support it.\n"
        f"Rules:\n"
        f"- Give the FIRST and LAST passage number of each answer. Never "
        f"invent timestamps or passage numbers.\n"
        f"- Answers must not overlap and must run in order.\n"
        f"- question: the question being answered, written out as a viewer "
        f"would ask it. At most 110 characters. End with a question mark.\n"
        f"- short: the same question in at most 52 characters, for a small "
        f"tag in the corner of the screen. No trailing full stop.\n"
        f"- Use the speaker's own words and subject matter. Do not invent "
        f"claims, numbers or dates that are not in the transcript.\n"
        f"- Skip greetings, sign-offs and housekeeping.\n\n"
        f'Reply with JSON only: {{"questions": [{{"first": 0, "last": 9, '
        f'"question": "...?", "short": "..."}}]}}'
    )


def find_llm(passages: list[Passage], brain: Brain, want: int) -> list[Segment]:
    if not passages:
        return []
    data = brain.complete_json(SYSTEM, _prompt(passages, want))
    rows = data.get("questions") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise BrainError("The model did not return a question list.")

    out: list[Segment] = []
    last_end = -1
    for row in rows[:MAX_QUESTIONS]:
        if not isinstance(row, dict):
            continue
        try:
            first = int(row.get("first"))
            last = int(row.get("last"))
        except (TypeError, ValueError):
            continue
        first = max(0, min(first, len(passages) - 1))
        last = max(first, min(last, len(passages) - 1))
        if first <= last_end:                 # the model overlapped; trust order
            first = last_end + 1
        if first > last:
            continue
        question = _tidy(_sentence_case(row.get("question") or ""), 110)
        short = _tidy(_sentence_case(row.get("short") or question), 52)
        if not question:
            continue
        out.append(Segment(
            index=len(out) + 1,
            start=passages[first].start,
            end=passages[last].end,
            question=question,
            short=short,
        ))
        last_end = last
    return out


def find(
    words: list[Word],
    settings: Settings,
    brain: Brain | None,
    duration: float,
    want: int = 0,
) -> tuple[list[Segment], str]:
    passages = build_passages(words)
    if not passages:
        return [], "no transcript"
    target = want or max(2, min(MAX_QUESTIONS, int(duration // 90) or 2))
    if brain is not None:
        found = find_llm(passages, brain, target)
        if found:
            return found, brain.provider
    return find_local(passages, duration, target), "local"


# ---------------------------------------------------------------- overlays ---

def to_overlays(
    segments: list[Segment],
    show_name: str = "",
    tagline: str = "",
    zone: str = "bottom-left",
    card_seconds: float = CARD_SECONDS,
) -> list[dict]:
    """A question card and a running tag for every answer.

    The card sits over the first couple of seconds of the answer rather than
    being inserted before it, because inserting would mean adding time that is
    not in the recording — the audio carries on underneath, which is what the
    edit this is modelled on does too.
    """
    # A card needs room to be read. Anything shorter than this is not a
    # section of the video, it is a gap the splitter got wrong.
    segments = [s for s in segments if s.duration >= 4.0]
    total = len(segments)
    out: list[dict] = []
    for seg in segments:
        card_end = min(seg.end, seg.start + max(0.8, min(card_seconds,
                                                         seg.duration * 0.4)))
        out.append({
            "id": uuid.uuid4().hex[:8],
            "kind": "card",
            "start": round(seg.start, 3),
            "end": round(card_end, 3),
            "zone": zone,
            "fields": {
                "headline": seg.question,
                "index": seg.index,
                "total": total,
                "brand": show_name,
                "tagline": tagline,
            },
        })
        if seg.end - card_end > 1.0:
            out.append({
                "id": uuid.uuid4().hex[:8],
                "kind": "tag",
                "start": round(card_end, 3),
                "end": round(seg.end, 3),
                "zone": zone,
                "fields": {"badge": f"Q{seg.index}", "text": seg.short},
            })
    return out
