"""Correcting the transcript by hand.

Speech recognition gets names, jargon and numbers wrong, and those errors
matter in two places: burned-in captions show them to everyone, and the rules
engine can't spot a filler it heard as something else. Both are fixed by
letting you edit the words.

Timings are never invented here. An edited word keeps the span the recogniser
measured; if a correction turns one word into several, the span is divided
between them, which is approximate but stays inside the original word's own
boundaries and so can never push a cut into neighbouring speech.
"""

from __future__ import annotations

import re

from .asr import Word, normalize

MAX_WORDS_PER_EDIT = 12


def _expand(word: Word, text: str) -> list[Word]:
    """Apply new text to a word, splitting if it became several words."""
    parts = [p for p in text.split() if p][:MAX_WORDS_PER_EDIT]
    if not parts:
        return []
    if len(parts) == 1:
        return [Word(
            text=parts[0], norm=normalize(parts[0]),
            start=word.start, end=word.end, clarity=word.clarity,
        )]

    span = max(0.02, word.end - word.start)
    step = span / len(parts)
    out: list[Word] = []
    for i, part in enumerate(parts):
        start = word.start + i * step
        end = word.start + (i + 1) * step if i < len(parts) - 1 else word.end
        out.append(Word(
            text=part, norm=normalize(part),
            start=round(start, 3), end=round(end, 3), clarity=word.clarity,
        ))
    return out


def apply_edits(words: list[Word], edits: list[dict]) -> tuple[list[Word], int]:
    """Apply {index, text} edits. An empty string removes the word.

    Removing is for the phantom words a recogniser emits into silence — it
    takes the word out of the transcript, the captions and the rules, but it
    does not touch the audio. Cutting audio is what the cut cards are for.
    """
    by_index: dict[int, str] = {}
    for e in edits:
        try:
            idx = int(e.get("index"))
        except (TypeError, ValueError):
            continue
        if 0 <= idx < len(words):
            by_index[idx] = str(e.get("text", ""))

    if not by_index:
        return words, 0

    out: list[Word] = []
    changed = 0
    for i, w in enumerate(words):
        if i not in by_index:
            out.append(w)
            continue
        new_text = by_index[i].strip()
        if new_text == w.text:
            out.append(w)
            continue
        changed += 1
        out.extend(_expand(w, new_text))
    return out, changed


def replace_all(
    words: list[Word],
    find: str,
    replace: str,
    match_case: bool = False,
) -> tuple[list[Word], int]:
    """Whole-word find and replace across the transcript.

    Recognition errors are systematic, not random: a model that hears "gas"
    as "guess" does it every single time. Fixing those one at a time is the
    kind of chore that stops people correcting the transcript at all.
    """
    needle = find.strip()
    if not needle:
        return words, 0

    target = normalize(needle)
    if not target:
        return words, 0

    out: list[Word] = []
    count = 0
    for w in words:
        hit = (w.text.strip() == needle) if match_case else (w.norm == target)
        if not hit:
            out.append(w)
            continue
        count += 1
        out.extend(_expand(w, replace.strip()))
    return out, count


def find_occurrences(words: list[Word], find: str, match_case: bool = False) -> int:
    needle = find.strip()
    if not needle:
        return 0
    target = normalize(needle)
    if match_case:
        return sum(1 for w in words if w.text.strip() == needle)
    return sum(1 for w in words if w.norm == target)


def stats(words: list[Word]) -> dict:
    return {
        "words": len(words),
        "characters": sum(len(w.text) for w in words),
        "duration": round(words[-1].end - words[0].start, 2) if words else 0.0,
    }


_WORDISH = re.compile(r"^[\w' -]{0,80}$", re.UNICODE)


def is_safe_text(text: str) -> bool:
    """Keep edits to plain words — no markup, no newlines, nothing exotic."""
    return bool(_WORDISH.match(text or ""))
