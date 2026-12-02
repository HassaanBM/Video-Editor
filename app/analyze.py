"""The local rules engine — the baseline brain.

Free, offline, deterministic, and fast enough to re-run on every toggle change
(a few milliseconds for a 15-minute transcript). Transcription is the expensive
step and it is cached, so the whole analysis is re-derived from scratch whenever
you move a slider rather than being patched in place.

Proposal IDs are derived from kind + timestamp so your keep/cut decisions
survive a re-analysis after you change an option.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Iterable

from .asr import Word
from .audio import Envelope
from .config import AGGRESSIVENESS, Settings

# Fillers that are only fillers in the right acoustic context. "I like it" must
# never lose its verb, so these need an adjacent pause to count.
CONDITIONAL_FILLERS = {"like", "actually", "basically", "literally", "right", "so"}

# If one of these precedes "like", it is doing grammatical work.
LIKE_GUARDS = {
    "i", "you", "we", "they", "he", "she", "it", "to", "would", "wouldn't",
    "do", "don't", "does", "doesn't", "did", "didn't", "really", "just",
    "something", "anything", "looks", "look", "sounds", "sound", "feels", "feel",
}

PAUSE_CANDIDATE_MIN_S = 0.40     # proposals generated from here; UI filters up
BREATH_MIN_S = 0.12
BREATH_MAX_S = 0.70


@dataclass
class Proposal:
    id: str
    kind: str                # repeat | phrase_repeat | stutter | filler | pause | breath | mumble
    action: str              # cut | shorten | flag
    start: float
    end: float
    text: str
    context: str
    risk: str                # low | medium | high
    enabled: bool
    words: list[int] = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["duration"] = round(self.duration, 3)
        return d


@dataclass
class AnalyzeOptions:
    cut_repeats: bool = True
    cut_phrase_repeats: bool = True
    cut_stutters: bool = True
    cut_fillers: bool = True
    filler_words: list[str] = field(default_factory=list)
    protected_words: list[str] = field(default_factory=list)
    trim_edges: bool = True
    trim_dead_air: bool = False
    pause_threshold_ms: int = 700
    pause_floor_ms: int = 350
    cut_breaths: bool = False
    flag_mumbles: bool = True
    aggressiveness: str = "balanced"
    # Derived from the aggressiveness preset:
    repeat_max_gap_s: float = 0.60
    min_phrase_len: int = 2
    filler_needs_pause: bool = True
    clarity_cut: float = 0.30

    @classmethod
    def from_settings(cls, s: Settings, overrides: dict | None = None) -> "AnalyzeOptions":
        overrides = overrides or {}
        level = str(overrides.get("aggressiveness", s.aggressiveness))
        preset = AGGRESSIVENESS.get(level, AGGRESSIVENESS["balanced"])
        opts = cls(
            cut_repeats=s.cut_repeats,
            cut_phrase_repeats=s.cut_phrase_repeats,
            cut_stutters=s.cut_stutters,
            cut_fillers=s.cut_fillers,
            filler_words=list(s.filler_words),
            protected_words=list(s.protected_words),
            trim_edges=s.trim_edges,
            trim_dead_air=s.trim_dead_air,
            pause_threshold_ms=int(s.pause_threshold_ms),
            pause_floor_ms=int(s.pause_floor_ms),
            cut_breaths=s.cut_breaths,
            flag_mumbles=s.flag_mumbles,
            aggressiveness=level,
            repeat_max_gap_s=float(preset["repeat_max_gap_s"]),
            min_phrase_len=int(preset["min_phrase_len"]),
            filler_needs_pause=bool(preset["filler_needs_pause"]),
            clarity_cut=float(preset["clarity_cut"]),
        )
        for key, value in overrides.items():
            if key == "aggressiveness":
                continue
            if hasattr(opts, key) and value is not None:
                setattr(opts, key, value)
        return opts

    def to_dict(self) -> dict:
        return asdict(self)


# ------------------------------------------------------------------ helpers ---

def _pid(kind: str, start: float) -> str:
    return f"{kind}:{int(round(start * 1000))}"


def _context(words: list[Word], lo: int, hi: int, span: int = 4) -> str:
    before = " ".join(w.text for w in words[max(0, lo - span):lo])
    inside = " ".join(w.text for w in words[lo:hi + 1])
    after = " ".join(w.text for w in words[hi + 1:hi + 1 + span])
    return f"{before} [{inside}] {after}".strip()


def _risk(env: Envelope, start: float, end: float) -> str:
    """How likely this seam is to be audible.

    Both edges in quiet air is a clean join. An edge landing inside voiced
    speech means the join sits mid-breath, where even a good crossfade can be
    heard — those get badged so you can audition them specifically.
    """
    edges = [env.is_speech(start - 0.02), env.is_speech(end + 0.02)]
    if not any(edges):
        return "low"
    return "high" if all(edges) else "medium"


def _phrase_list(raw: Iterable[str]) -> tuple[list[list[str]], set[str]]:
    multi, single = [], set()
    for item in raw:
        parts = str(item).lower().split()
        if len(parts) > 1:
            multi.append(parts)
        elif parts:
            single.add(parts[0])
    multi.sort(key=len, reverse=True)
    return multi, single


# -------------------------------------------------------------------- rules ---

def analyze(
    words: list[Word],
    env: Envelope,
    opts: AnalyzeOptions,
    decisions: dict[str, bool] | None = None,
) -> list[Proposal]:
    decisions = decisions or {}
    proposals: list[Proposal] = []
    claimed: set[int] = set()        # word indices already covered by a cut
    n = len(words)

    def claim(lo: int, hi: int) -> None:
        claimed.update(range(lo, hi + 1))

    def free(lo: int, hi: int) -> bool:
        return not any(i in claimed for i in range(lo, hi + 1))

    def add(p: Proposal) -> None:
        p.enabled = decisions.get(p.id, p.enabled)
        proposals.append(p)

    # 1. Phrase repeats and false starts -------------------------------------
    # "We should— we need to look" : the abandoned attempt goes, the final one
    # stays, because the last attempt is the one the speaker meant.
    if opts.cut_phrase_repeats:
        i = 0
        max_k = 6
        while i < n:
            matched = False
            for k in range(min(max_k, (n - i) // 2), opts.min_phrase_len - 1, -1):
                first = [w.norm for w in words[i:i + k]]
                for skip in range(0, 4):
                    j = i + k + skip
                    if j + k > n:
                        break
                    if [w.norm for w in words[j:j + k]] != first:
                        continue
                    gap = words[j].start - words[i + k - 1].end
                    if gap > opts.repeat_max_gap_s + 0.6:
                        continue
                    lo, hi = i, j - 1
                    if not free(lo, hi):
                        continue
                    start, end = words[lo].start, words[j].start
                    add(Proposal(
                        id=_pid("phrase_repeat", start),
                        kind="phrase_repeat", action="cut",
                        start=start, end=end,
                        text=" ".join(w.text for w in words[lo:hi + 1]),
                        context=_context(words, lo, hi),
                        risk=_risk(env, start, end), enabled=True,
                        words=list(range(lo, hi + 1)),
                        meta={"kept": " ".join(w.text for w in words[j:j + k])},
                    ))
                    claim(lo, hi)
                    i = j
                    matched = True
                    break
                if matched:
                    break
            if not matched:
                i += 1

    # 2. Immediate single-word repeats ---------------------------------------
    if opts.cut_repeats:
        protected = {p.lower() for p in opts.protected_words}
        i = 0
        while i < n - 1:
            run = i
            while (
                run + 1 < n
                and words[run + 1].norm == words[i].norm
                and words[run + 1].start - words[run].end <= opts.repeat_max_gap_s
            ):
                run += 1
            if run > i and words[i].norm not in protected and free(i, run - 1):
                start, end = words[i].start, words[run].start
                add(Proposal(
                    id=_pid("repeat", start),
                    kind="repeat", action="cut",
                    start=start, end=end,
                    text=" ".join(w.text for w in words[i:run]),
                    context=_context(words, i, run),
                    risk=_risk(env, start, end), enabled=True,
                    words=list(range(i, run)),
                    meta={"kept": words[run].text, "copies": run - i + 1},
                ))
                claim(i, run - 1)
                i = run + 1
            else:
                i += 1

    # 3. Stutters -------------------------------------------------------------
    if opts.cut_stutters:
        for i in range(n - 1):
            a, b = words[i], words[i + 1]
            if not free(i, i):
                continue
            short = len(a.norm) <= 3
            prefix = b.norm.startswith(a.norm) and a.norm != b.norm
            rushed = a.duration <= 0.22
            gap = b.start - a.end
            if short and prefix and rushed and gap <= 0.35:
                add(Proposal(
                    id=_pid("stutter", a.start),
                    kind="stutter", action="cut",
                    start=a.start, end=b.start,
                    text=a.text, context=_context(words, i, i),
                    risk=_risk(env, a.start, b.start), enabled=True,
                    words=[i], meta={"kept": b.text},
                ))
                claim(i, i)

    # 4. Fillers --------------------------------------------------------------
    if opts.cut_fillers:
        multi, single = _phrase_list(opts.filler_words)
        i = 0
        while i < n:
            hit_len = 0
            for phrase in multi:
                k = len(phrase)
                if i + k <= n and [w.norm for w in words[i:i + k]] == phrase:
                    hit_len = k
                    break
            if hit_len == 0 and words[i].norm in single:
                hit_len = 1
            if hit_len == 0:
                i += 1
                continue

            lo, hi = i, i + hit_len - 1
            phrase_norm = " ".join(w.norm for w in words[lo:hi + 1])
            gap_before = words[lo].start - words[lo - 1].end if lo > 0 else 1.0
            gap_after = words[hi + 1].start - words[hi].end if hi + 1 < n else 1.0
            pause_adjacent = max(gap_before, gap_after) >= 0.12

            conditional = phrase_norm in CONDITIONAL_FILLERS
            if conditional and phrase_norm == "like" and lo > 0 and words[lo - 1].norm in LIKE_GUARDS:
                i = hi + 1
                continue
            if conditional and opts.filler_needs_pause and not pause_adjacent:
                i = hi + 1
                continue
            if not free(lo, hi):
                i = hi + 1
                continue

            # Swallow the dead space the filler sat in, not just the word.
            start = words[lo].start
            end = words[hi + 1].start if hi + 1 < n else words[hi].end
            add(Proposal(
                id=_pid("filler", start),
                kind="filler", action="cut",
                start=start, end=end,
                text=" ".join(w.text for w in words[lo:hi + 1]),
                context=_context(words, lo, hi),
                risk=_risk(env, start, end),
                # A conditional filler is on by default when it sits next to a
                # pause, or when the preset says a pause isn't required at all
                # — otherwise "tight" would have no effect on fillers, which is
                # the main thing it exists to loosen.
                enabled=(not conditional) or pause_adjacent or not opts.filler_needs_pause,
                words=list(range(lo, hi + 1)),
                meta={"conditional": conditional, "phrase": phrase_norm},
            ))
            claim(lo, hi)
            i = hi + 1

    # 5. Dead air -------------------------------------------------------------
    # Shortened, never deleted: a pause cut to zero reads as robotic even when
    # every word survives. The planner keeps a room-tone floor.
    pause_regions: list[tuple[float, float]] = []
    for i in range(n - 1):
        gap = words[i + 1].start - words[i].end
        if gap < PAUSE_CANDIDATE_MIN_S:
            continue
        start, end = words[i].end, words[i + 1].start
        pause_regions.append((start, end))
        add(Proposal(
            id=_pid("pause", start),
            kind="pause", action="shorten",
            start=start, end=end,
            text=f"{gap:.1f}s pause",
            context=_context(words, i, i + 1, span=3),
            risk="low",
            enabled=opts.trim_dead_air and gap * 1000 >= opts.pause_threshold_ms,
            words=[],
            meta={"gap": round(gap, 3), "floor_ms": opts.pause_floor_ms},
        ))

    # 6. Breaths --------------------------------------------------------------
    if opts.cut_breaths:
        low_db = env.noise_db + 2.0
        high_db = env.threshold_db - 2.0
        for start, end in pause_regions:
            i, j = env.frame(start), env.frame(end)
            run_start = None
            for k in range(i, j):
                breathy = low_db <= env.db[k] <= high_db
                if breathy and run_start is None:
                    run_start = k
                elif not breathy and run_start is not None:
                    dur = (k - run_start) * env.hop_s
                    if BREATH_MIN_S <= dur <= BREATH_MAX_S:
                        bs, be = env.time(run_start), env.time(k)
                        add(Proposal(
                            id=_pid("breath", bs), kind="breath", action="cut",
                            start=bs, end=be, text=f"breath ({dur:.2f}s)",
                            context="", risk="low", enabled=True, words=[],
                            meta={},
                        ))
                    run_start = None

    # 7. Mumbles — flagged only, never cut automatically ----------------------
    if opts.flag_mumbles:
        for i, w in enumerate(words):
            if w.clarity < opts.clarity_cut and w.duration >= 0.05:
                add(Proposal(
                    id=_pid("mumble", w.start), kind="mumble", action="flag",
                    start=w.start, end=w.end, text=w.text,
                    context=_context(words, i, i),
                    risk="high", enabled=False, words=[i],
                    meta={"clarity": w.clarity},
                ))

    proposals.sort(key=lambda p: (p.start, p.kind))
    return proposals


def summarize(proposals: list[Proposal]) -> dict:
    kinds: dict[str, dict] = {}
    for p in proposals:
        bucket = kinds.setdefault(p.kind, {"count": 0, "enabled": 0, "seconds": 0.0})
        bucket["count"] += 1
        if p.enabled and p.action != "flag":
            bucket["enabled"] += 1
            bucket["seconds"] += p.duration
    for bucket in kinds.values():
        bucket["seconds"] = round(bucket["seconds"], 2)
    return kinds
