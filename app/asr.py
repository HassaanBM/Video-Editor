"""Chunked offline transcription with per-word timings.

Why a transducer (zipformer) rather than a Whisper build: transducers emit a
timestamp per token, which is what the whole edit depends on. Whisper-style
models in sherpa-onnx give you accurate text and no usable word timings, which
would leave nothing to cut against.

Chunking is driven by silence, not by a fixed clock, so a chunk boundary never
lands mid-word and no overlap/de-duplication pass is needed. Peak memory is one
chunk of audio (~1.5 MB), flat in video length.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass
from typing import Callable

import numpy as np

from .audio import SAMPLE_RATE, Envelope, WavReader
from .setup import ModelPaths

SP_MARK = "▁"          # SentencePiece word-start marker
_PUNCT = re.compile(r"[^\w']+", re.UNICODE)
SENTENCE_HINT_S = 0.60      # a gap this long reads as a new sentence


def _is_word_start(token: str) -> bool:
    """Does this BPE token begin a new word?

    sherpa-onnx hands back the SentencePiece marker already converted to a
    leading space, so " DA" starts a word and "TA" continues it. Checking only
    for U+2581 silently treats every subword as its own word, which turns
    "carefully" into "CA RE FUL LY" and breaks every rule downstream.
    """
    return token[:1] in (SP_MARK, " ")


def _strip_mark(token: str) -> str:
    return token[1:] if _is_word_start(token) else token


class AsrError(RuntimeError):
    pass


@dataclass
class Word:
    text: str
    norm: str
    start: float
    end: float
    clarity: float

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Word":
        return cls(
            text=d["text"], norm=d["norm"],
            start=float(d["start"]), end=float(d["end"]),
            clarity=float(d.get("clarity", 1.0)),
        )


def normalize(token: str) -> str:
    t = unicodedata.normalize("NFKC", token).replace(SP_MARK, "")
    t = t.replace("’", "'").replace("ʼ", "'")
    return _PUNCT.sub("", t.lower()).strip("'")


# ----------------------------------------------------------------- chunking ---

def plan_chunks(
    env: Envelope,
    duration: float,
    target_s: float = 25.0,
    hard_cap_s: float = 40.0,
    min_silence_s: float = 0.20,
) -> list[tuple[float, float]]:
    """Split on silence near each target boundary; hard-split if speech is
    genuinely continuous for 40 seconds (rare, and the cost is one possibly
    clipped word at the seam)."""
    if duration <= target_s:
        return [(0.0, duration)]

    midpoints = [(a + b) / 2.0 for a, b in env.silence_runs(min_silence_s)]
    chunks: list[tuple[float, float]] = []
    start = 0.0

    while start < duration - 0.05:
        ideal, limit = start + target_s, min(start + hard_cap_s, duration)
        cand = next((p for p in midpoints if ideal <= p <= limit), None)
        if cand is None:
            earlier = [p for p in midpoints if start + 5.0 < p <= limit]
            cand = earlier[-1] if earlier else limit
        end = min(max(cand, start + 1.0), duration)
        chunks.append((start, end))
        start = end

    if chunks and duration - chunks[-1][1] > 0.05:
        chunks[-1] = (chunks[-1][0], duration)
    return chunks


# ------------------------------------------------------------- recognition ---

def _load_recognizer(model: ModelPaths, num_threads: int):
    try:
        import sherpa_onnx
    except ImportError as exc:
        raise AsrError(
            "sherpa-onnx is not installed. Run: pip install sherpa-onnx"
        ) from exc
    try:
        return sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(model.encoder),
            decoder=str(model.decoder),
            joiner=str(model.joiner),
            tokens=str(model.tokens),
            num_threads=num_threads,
            sample_rate=SAMPLE_RATE,
            feature_dim=80,
            decoding_method="greedy_search",
        )
    except Exception as exc:
        raise AsrError(
            f"Could not load the ASR model from {model.root}: {exc}"
        ) from exc


def _decode(recognizer, samples: np.ndarray):
    stream = recognizer.create_stream()
    stream.accept_waveform(SAMPLE_RATE, samples)
    if hasattr(recognizer, "decode_stream"):
        recognizer.decode_stream(stream)
    else:  # older builds only expose the batch form
        recognizer.decode_streams([stream])
    return stream.result


def _refine_end(env: Envelope, start: float, limit: float) -> float:
    """Where the word's energy actually stops.

    The decoder gives token *start* times only, so a word's end has to be
    inferred. Using the next word's start would fold every pause into the
    preceding word and make dead-air detection impossible — so we walk the
    envelope forward to the first sustained drop below the speech threshold.
    """
    floor = max(start + 0.04, 0.0)
    if limit <= floor:
        return limit
    i, j = env.frame(floor), env.frame(limit)
    quiet_needed = max(1, int(0.03 / env.hop_s))
    run = 0
    for k in range(i, max(i + 1, j)):
        if env.db[k] < env.threshold_db:
            run += 1
            if run >= quiet_needed:
                return env.time(k - run + 1)
        else:
            run = 0
    return limit


def _group_words(
    tokens: list[str],
    stamps: list[float],
    offset: float,
    chunk_end: float,
    env: Envelope,
) -> list[Word]:
    if not tokens or not stamps or len(tokens) != len(stamps):
        return []

    marked = any(_is_word_start(t) for t in tokens)
    groups: list[list] = []                   # [raw text, start time]

    if marked:
        for tok, ts in zip(tokens, stamps):
            if _is_word_start(tok) or not groups:
                groups.append([_strip_mark(tok), ts])
            elif not groups[-1][0]:
                # The previous token was a bare separator; this is where the
                # word really starts.
                groups[-1][0] = tok
                groups[-1][1] = ts
            else:
                groups[-1][0] += tok
    else:
        # Character- or word-level token set: treat every non-blank token as a
        # word. Slightly over-segments, which the rules tolerate.
        for tok, ts in zip(tokens, stamps):
            if tok.strip():
                groups.append([tok, ts])

    words: list[Word] = []
    for idx, (raw, ts) in enumerate(groups):
        start = offset + float(ts)
        next_start = offset + float(groups[idx + 1][1]) if idx + 1 < len(groups) else chunk_end
        end = _refine_end(env, start, max(start + 0.04, min(next_start, chunk_end)))
        norm = normalize(raw)
        if not norm:
            continue
        words.append(Word(
            text=raw.strip(),
            norm=norm,
            start=round(start, 3),
            end=round(end, 3),
            clarity=round(env.clarity(start, end), 3),
        ))
    return words


def transcribe(
    model: ModelPaths,
    reader: WavReader,
    env: Envelope,
    num_threads: int = 2,
    progress: Callable[[float, str], None] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> list[Word]:
    recognizer = _load_recognizer(model, num_threads)
    chunks = plan_chunks(env, reader.duration)
    words: list[Word] = []

    for n, (start, end) in enumerate(chunks):
        if cancel and cancel():
            raise AsrError("Cancelled.")
        samples = reader.read_range(start, end)
        if samples.size < SAMPLE_RATE // 10:
            continue
        result = _decode(recognizer, samples)
        tokens = list(getattr(result, "tokens", []) or [])
        stamps = [float(t) for t in (getattr(result, "timestamps", []) or [])]
        words.extend(_group_words(tokens, stamps, start, end, env))
        del samples
        if progress:
            progress((n + 1) / len(chunks),
                     f"Transcribing — {int(end)}s of {int(reader.duration)}s")

    words.sort(key=lambda w: w.start)
    prettify_case(words)
    return words


def prettify_case(words: list[Word]) -> None:
    """Make the transcript readable.

    This model is trained on uppercase text and emits no punctuation, so any
    casing shown in the UI is ours either way — ALL CAPS just reads as
    shouting. Only `text` changes; `norm` drives the rules and stays
    case-insensitive.
    """
    for i, w in enumerate(words):
        text = w.text.lower()
        if text == "i" or text.startswith("i'"):
            text = "I" + text[1:]
        new_sentence = i == 0 or (w.start - words[i - 1].end) >= SENTENCE_HINT_S
        if new_sentence and text:
            text = text[0].upper() + text[1:]
        w.text = text


def transcript_text(words: list[Word]) -> str:
    return " ".join(w.text for w in words)
