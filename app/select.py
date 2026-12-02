"""Choosing which 2–3 minutes of a 15-minute recording are worth posting.

Two scorers with the same output shape:

* `score_local` — speech density, keyword salience, loudness emphasis and
  pause structure. Offline, instant, no key. Blunter than a model but it does
  reliably find the parts where you were talking fastest, loudest and most
  specifically, which is a decent proxy for the parts worth keeping.
* `score_llm` — sends the transcript as numbered passages and asks for
  windows by passage index, never by timestamp, so the model cannot invent a
  time that doesn't exist.

Both return candidates the user then drags, renames or deletes. Neither gets
the last word.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from .asr import Word
from .audio import Envelope
from .brains import Brain, BrainError
from .config import PASSAGE_SPLIT_S, Settings

STOPWORDS = {
    "a", "about", "actually", "all", "also", "am", "an", "and", "any", "are",
    "as", "at", "be", "because", "been", "but", "by", "can", "could", "did",
    "do", "does", "doing", "done", "for", "from", "get", "got", "had", "has",
    "have", "he", "her", "here", "him", "his", "how", "i", "if", "in", "into",
    "is", "it", "its", "just", "know", "like", "make", "me", "more", "most",
    "my", "no", "not", "now", "of", "on", "one", "only", "or", "other", "our",
    "out", "over", "really", "right", "said", "say", "see", "she", "so",
    "some", "something", "than", "that", "the", "their", "them", "then",
    "there", "these", "they", "thing", "things", "think", "this", "those",
    "to", "too", "up", "us", "very", "want", "was", "way", "we", "well",
    "were", "what", "when", "where", "which", "who", "why", "will", "with",
    "would", "you", "your", "yeah", "okay", "ok", "going", "gonna", "lot",
}

HOOK_OPENERS = (
    "here", "the thing", "what i", "the problem", "the point", "let me",
    "imagine", "most people", "everyone", "nobody", "the reason", "three",
    "two", "first", "second", "finally", "the best", "the worst", "my",
    "why", "how", "what", "when", "if you", "you should", "never", "always",
)


@dataclass
class Passage:
    index: int
    start: float
    end: float
    first_word: int
    last_word: int
    text: str
    gap_before: float = 0.0
    gap_after: float = 0.0

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    @property
    def word_count(self) -> int:
        return self.last_word - self.first_word + 1


@dataclass
class Candidate:
    start: float
    end: float
    title: str
    reason: str
    score: float
    source: str
    passages: tuple[int, int] = (0, 0)
    features: dict = field(default_factory=dict)

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


# ---------------------------------------------------------------- passages ---

def build_passages(
    words: list[Word],
    split_s: float = PASSAGE_SPLIT_S,
    max_words: int = 28,
) -> list[Passage]:
    """Break the transcript at pauses — the only sentence signal we have.

    The ASR model emits no punctuation, so a long gap is the best available
    proxy for a sentence boundary. Over-long runs are split on word count so a
    fast talker still gets usable granularity.
    """
    if not words:
        return []

    groups: list[list[int]] = [[0]]
    for i in range(1, len(words)):
        gap = words[i].start - words[i - 1].end
        if gap >= split_s or len(groups[-1]) >= max_words:
            groups.append([i])
        else:
            groups[-1].append(i)

    passages: list[Passage] = []
    for n, idxs in enumerate(groups):
        first, last = idxs[0], idxs[-1]
        passages.append(Passage(
            index=n,
            start=words[first].start,
            end=words[last].end,
            first_word=first,
            last_word=last,
            text=" ".join(words[i].text for i in idxs),
        ))
    for n, p in enumerate(passages):
        p.gap_before = p.start - passages[n - 1].end if n else 2.0
        p.gap_after = passages[n + 1].start - p.end if n + 1 < len(passages) else 2.0
    return passages


# ------------------------------------------------------------ local scorer ---

def _terms(text: str) -> list[str]:
    return [
        t for t in re.findall(r"[a-z']+", text.lower())
        if len(t) > 2 and t not in STOPWORDS
    ]


def _salience(passages: list[Passage]) -> list[float]:
    """TF-IDF-ish: passages using distinctive vocabulary score higher."""
    docs = [_terms(p.text) for p in passages]
    n = max(1, len(docs))
    df: dict[str, int] = {}
    for doc in docs:
        for term in set(doc):
            df[term] = df.get(term, 0) + 1

    scores: list[float] = []
    for doc in docs:
        if not doc:
            scores.append(0.0)
            continue
        total = 0.0
        for term in set(doc):
            tf = doc.count(term) / len(doc)
            idf = math.log(n / (1 + df.get(term, 1))) + 1.0
            total += tf * idf
        scores.append(total)
    top = max(scores) or 1.0
    return [s / top for s in scores]


def _hook(text: str) -> float:
    low = text.lower().strip()
    return 1.0 if any(low.startswith(h) for h in HOOK_OPENERS) else 0.0


def score_local(
    passages: list[Passage],
    words: list[Word],
    env: Envelope,
    settings: Settings,
) -> list[Candidate]:
    if not passages:
        return []

    salience = _salience(passages)
    span = max(1.0, env.speech_db - env.noise_db)
    loud = [
        max(0.0, min(1.0, (env.mean_db(p.start, p.end) - env.noise_db) / span))
        for p in passages
    ]
    density = []
    for p in passages:
        wps = p.word_count / max(0.5, p.duration)
        # 2–4 words/sec is engaged delivery; slower drags, faster is a gabble.
        density.append(max(0.0, min(1.0, (wps - 1.2) / 2.0)))

    target = float(settings.clip_target_s)
    lo, hi = float(settings.clip_min_s), float(settings.clip_max_s)
    total = passages[-1].end - passages[0].start

    # Short recording: there is nothing to choose between.
    if total <= hi:
        return [Candidate(
            start=passages[0].start, end=passages[-1].end,
            title=_title(passages[0].text),
            reason="The whole recording fits inside one clip.",
            score=1.0, source="local", passages=(0, len(passages) - 1),
        )]

    candidates: list[Candidate] = []
    for i, p in enumerate(passages):
        # A clip should begin where the speaker began — after a real breath.
        if i and p.gap_before < 0.45:
            continue
        for j in range(i, len(passages)):
            dur = passages[j].end - p.start
            if dur < lo:
                continue
            if dur > hi:
                break
            body = range(i, j + 1)
            mean_sal = sum(salience[k] for k in body) / len(list(body))
            mean_loud = sum(loud[k] for k in body) / (j - i + 1)
            mean_dens = sum(density[k] for k in body) / (j - i + 1)
            fit = 1.0 - min(1.0, abs(dur - target) / target)
            closes = min(1.0, passages[j].gap_after / 0.9)
            opens = _hook(p.text)

            score = (
                0.34 * mean_sal
                + 0.20 * mean_dens
                + 0.12 * mean_loud
                + 0.16 * fit
                + 0.10 * closes
                + 0.08 * opens
            )
            bits = []
            if opens:
                bits.append("opens on a hook")
            if closes > 0.8:
                bits.append("ends on a clean break")
            if mean_sal > 0.5:
                bits.append("specific, focused vocabulary")
            if mean_dens > 0.6:
                bits.append("energetic delivery")
            candidates.append(Candidate(
                start=p.start, end=passages[j].end,
                title=_title(p.text),
                reason=", ".join(bits).capitalize() or "Reasonable pacing and content.",
                score=round(score, 4), source="local", passages=(i, j),
                features={"salience": round(mean_sal, 3), "density": round(mean_dens, 3)},
            ))

    return _suppress(candidates, settings.clip_count)


def _title(text: str, limit: int = 58) -> str:
    words = text.split()
    title = " ".join(words[:9])
    if len(title) > limit:
        title = title[:limit].rsplit(" ", 1)[0]
    title = title.strip(" ,.;:")
    return (title[:1].upper() + title[1:]) if title else "Untitled clip"


# Clips are published separately, so shared content is wasted work for the
# viewer. A percentage alone is not enough: 10% of a three-minute clip is
# eighteen seconds of the same footage in two videos, so there is also a hard
# ceiling in seconds.
MAX_OVERLAP_FRACTION = 0.10
MAX_OVERLAP_SECONDS = 4.0


def _suppress(candidates: list[Candidate], keep: int) -> list[Candidate]:
    """Greedy non-maximum suppression: best first, drop overlapping windows."""
    chosen: list[Candidate] = []
    for cand in sorted(candidates, key=lambda c: c.score, reverse=True):
        clash = False
        for picked in chosen:
            overlap = min(cand.end, picked.end) - max(cand.start, picked.start)
            allowed = min(
                MAX_OVERLAP_FRACTION * min(cand.duration, picked.duration),
                MAX_OVERLAP_SECONDS,
            )
            if overlap > allowed:
                clash = True
                break
        if not clash:
            chosen.append(cand)
        if len(chosen) >= keep:
            break
    return sorted(chosen, key=lambda c: c.start)


# -------------------------------------------------------------- llm scorer ---

SYSTEM = (
    "You select the strongest self-contained excerpts from a transcript of a "
    "single-speaker talking-head video. The transcript comes from automatic "
    "speech recognition: it has no punctuation, occasional wrong words, and "
    "the speaker's filler and false starts are removed separately. Judge the "
    "ideas, not the typos. You reply with JSON only."
)


def _prompt(passages: list[Passage], settings: Settings) -> str:
    lines = []
    for p in passages:
        mm, ss = divmod(int(p.start), 60)
        lines.append(f"[{p.index}] {mm:02d}:{ss:02d} {p.text}")
    body = "\n".join(lines)
    return (
        f"Transcript, one numbered passage per line:\n\n{body}\n\n"
        f"Pick the {settings.clip_count} strongest excerpts to publish as "
        f"short videos.\n"
        f"Rules:\n"
        f"- Each excerpt must run between {settings.clip_min_s} and "
        f"{settings.clip_max_s} seconds (aim near {settings.clip_target_s}).\n"
        f"- Give the FIRST and LAST passage number. Never invent timestamps.\n"
        f"- Each excerpt must make sense to someone who has not seen the rest: "
        f"it needs a beginning, a point and an ending.\n"
        f"- Start where a thought starts, end where it lands. Do not cut "
        f"mid-argument.\n"
        f"- Excerpts must not overlap.\n"
        f"- title: at most 60 characters, plain and descriptive, no clickbait, "
        f"no emoji.\n"
        f"- reason: at most 120 characters, why this stands alone.\n"
        f"- score: 0 to 1, how strong it is.\n\n"
        f'Reply with JSON only: {{"clips": [{{"first": 0, "last": 4, '
        f'"title": "...", "reason": "...", "score": 0.8}}]}}'
    )


def score_llm(
    passages: list[Passage],
    brain: Brain,
    settings: Settings,
) -> list[Candidate]:
    if not passages:
        return []
    data = brain.complete_json(SYSTEM, _prompt(passages, settings), max_tokens=2000)
    if isinstance(data, list):
        data = {"clips": data}
    raw = data.get("clips") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raise BrainError("The model's reply had no 'clips' list.")

    out: list[Candidate] = []
    last = len(passages) - 1
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            first_i = max(0, min(last, int(item.get("first", 0))))
            last_i = max(0, min(last, int(item.get("last", first_i))))
        except (TypeError, ValueError):
            continue
        if last_i < first_i:
            first_i, last_i = last_i, first_i
        start, end = passages[first_i].start, passages[last_i].end
        if end - start < max(5.0, settings.clip_min_s * 0.5):
            continue
        if end - start > settings.clip_max_s * 1.5:
            continue            # the model ignored the length rule
        out.append(Candidate(
            start=start, end=end,
            title=_title(str(item.get("title") or passages[first_i].text)),
            reason=str(item.get("reason") or "")[:160],
            score=float(item.get("score") or 0.5),
            source="llm", passages=(first_i, last_i),
        ))
    return _suppress(out, settings.clip_count)


# ------------------------------------------------------------------ facade ---

def suggest(
    words: list[Word],
    env: Envelope,
    settings: Settings,
    brain: Brain | None = None,
) -> tuple[list[Candidate], str]:
    """Returns (candidates, how) — `how` names the scorer that actually ran."""
    passages = build_passages(words)
    if brain is not None:
        try:
            picks = score_llm(passages, brain, settings)
            if picks:
                return picks, f"{brain.provider}:{brain.model}"
        except BrainError:
            raise
    return score_local(passages, words, env, settings), "local"
