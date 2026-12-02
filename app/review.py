"""The optional LLM pass over cut proposals.

Two jobs, both conservative by design:

* **Veto** — the model may reject rule proposals that would damage the
  meaning ("the the" that was actually "the", a filler that was load-bearing).
  It is not asked to confirm anything: whatever it doesn't reject stays
  exactly as the rules decided, so a vague or truncated reply can only ever
  make the edit gentler, never more destructive.
* **Redundancy** — spans the rules cannot see: a point made twice in
  different words, an aside that goes nowhere. These arrive switched OFF.
  A wrong 20-second cut is a different order of mistake from a wrong
  0.2-second one, so they wait for you.

Only text is sent. Spans come back as passage indices, never timestamps, so
the model cannot point at a moment that doesn't exist.
"""

from __future__ import annotations

from .analyze import Proposal
from .asr import Word
from .brains import Brain, BrainError
from .config import Settings
from .select import build_passages

MAX_PROPOSALS = 140

SYSTEM = (
    "You review automated edit suggestions for a single-speaker talking-head "
    "video. The transcript comes from speech recognition: no punctuation, "
    "some wrong words. Your job is to protect meaning. You reply with JSON only."
)


def _prompt(proposals: list[Proposal], passages, settings: Settings) -> str:
    lines = []
    for n, p in enumerate(proposals):
        lines.append(f"[{n}] {p.kind}: remove {p.text!r} — context: {p.context}")
    plines = [f"[{p.index}] {p.text}" for p in passages]
    return (
        "Proposed removals:\n" + "\n".join(lines) +
        "\n\nFull transcript, one numbered passage per line:\n" + "\n".join(plines) +
        "\n\nTask 1 — reject any proposed removal that would damage meaning, "
        "cut a real word, or break the sentence. Removing filler, stutters, "
        "repeated words and false starts is wanted and should NOT be "
        "rejected. List only the numbers you reject.\n"
        "Task 2 — find spans where the speaker says the same thing twice in "
        "different words, or wanders into an aside that adds nothing. Give "
        "each as FIRST and LAST passage numbers with a short reason. Be "
        "strict: only clear redundancy, at most 5, never the whole transcript.\n\n"
        'Reply with JSON only: {"reject": [2, 7], "redundant": '
        '[{"first": 11, "last": 13, "reason": "repeats the earlier point"}]}'
    )


def review(
    brain: Brain,
    words: list[Word],
    proposals: list[Proposal],
    settings: Settings,
) -> dict:
    """Returns {'decisions': {id: False}, 'redundant': [...], 'rejected': n}."""
    cuts = [p for p in proposals if p.action == "cut"][:MAX_PROPOSALS]
    passages = build_passages(words)
    if not cuts and not passages:
        return {"decisions": {}, "redundant": [], "rejected": 0}

    data = brain.complete_json(SYSTEM, _prompt(cuts, passages, settings), max_tokens=2000)
    if not isinstance(data, dict):
        raise BrainError("The model's reply was not an object.")

    decisions: dict[str, bool] = {}
    for raw in data.get("reject") or []:
        try:
            idx = int(raw)
        except (TypeError, ValueError):
            continue
        if 0 <= idx < len(cuts):
            decisions[cuts[idx].id] = False

    redundant: list[dict] = []
    last = len(passages) - 1
    for item in (data.get("redundant") or [])[:5]:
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
        total = passages[-1].end - passages[0].start if passages else 0.0
        # Guard against a model that decides the whole video is redundant.
        if end - start < 0.8 or (total and end - start > 0.5 * total):
            continue
        redundant.append({
            "start": round(start, 3),
            "end": round(end, 3),
            "text": passages[first_i].text[:90],
            "reason": str(item.get("reason") or "")[:160],
        })

    return {
        "decisions": decisions,
        "redundant": redundant,
        "rejected": len(decisions),
    }


def as_proposals(redundant: list[dict], env) -> list[Proposal]:
    """Turn stored LLM spans back into reviewable proposals.

    Disabled by default — see the module docstring.
    """
    out: list[Proposal] = []
    for item in redundant:
        start = float(item.get("start", 0.0))
        end = float(item.get("end", 0.0))
        if end <= start:
            continue
        out.append(Proposal(
            id=f"llm:{int(round(start * 1000))}",
            kind="llm_redundant",
            action="cut",
            start=start,
            end=end,
            text=str(item.get("text") or "")[:90],
            context=str(item.get("reason") or ""),
            risk="medium",
            enabled=False,
            words=[],
            meta={"reason": item.get("reason", ""), "seconds": round(end - start, 2)},
        ))
    return out
