"""16 kHz mono extraction, seekable reading, and the loudness envelope.

Memory note: the full audio is never held in RAM. A 15-minute recording is
28 MB as int16, which sounds harmless until you add a browser on an 8 GB
machine. Instead we keep only the envelope (~360 KB) resident and seek into
the cached wav for the few milliseconds of samples a seam refinement needs.
"""

from __future__ import annotations

import json
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

import numpy as np

from . import media
from .config import Settings

SAMPLE_RATE = 16000
EPS = 1e-10


def extract_wav(
    src: Path,
    dst: Path,
    duration: float = 0.0,
    progress: Callable[[float, str], None] | None = None,
    settings: Settings | None = None,
) -> Path:
    """One ffmpeg pass: mono, 16 kHz, signed 16-bit PCM."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    media.run_ffmpeg(
        ["-i", str(src), "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
         "-c:a", "pcm_s16le", str(dst)],
        duration=duration, progress=progress, label="Extracting audio",
        settings=settings,
    )
    return dst


class WavReader:
    """Seekable reader for the extracted 16 kHz mono wav."""

    def __init__(self, path: Path):
        self.path = path
        self._wf = wave.open(str(path), "rb")
        if self._wf.getsampwidth() != 2 or self._wf.getnchannels() != 1:
            self._wf.close()
            raise ValueError("Expected 16-bit mono PCM.")
        self.sample_rate = self._wf.getframerate()
        self.n_frames = self._wf.getnframes()
        self.duration = self.n_frames / float(self.sample_rate or 1)

    def __enter__(self) -> "WavReader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        try:
            self._wf.close()
        except Exception:
            pass

    def read_range(self, start_s: float, end_s: float) -> np.ndarray:
        """Float32 samples in [-1, 1] for the given time range (clamped)."""
        a = max(0, int(start_s * self.sample_rate))
        b = min(self.n_frames, int(end_s * self.sample_rate))
        if b <= a:
            return np.zeros(0, dtype=np.float32)
        self._wf.setpos(a)
        raw = self._wf.readframes(b - a)
        return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0

    def iter_blocks(self, block_frames: int) -> Iterator[np.ndarray]:
        self._wf.setpos(0)
        while True:
            raw = self._wf.readframes(block_frames)
            if not raw:
                return
            yield np.frombuffer(raw, dtype="<i2")


@dataclass
class Envelope:
    """Per-hop RMS in dBFS, plus the levels that define speech and silence."""

    hop_s: float
    db: np.ndarray          # float32, one value per hop
    noise_db: float         # 10th percentile — the room's floor
    speech_db: float        # 85th percentile — typical speech level
    threshold_db: float     # above this counts as speech

    # ------------------------------------------------------------ indexing --
    @property
    def duration(self) -> float:
        return len(self.db) * self.hop_s

    def frame(self, t: float) -> int:
        return int(max(0, min(len(self.db) - 1, round(t / self.hop_s))))

    def time(self, i: int) -> float:
        return i * self.hop_s

    def level(self, t: float) -> float:
        return float(self.db[self.frame(t)]) if len(self.db) else -120.0

    def is_speech(self, t: float) -> bool:
        return self.level(t) >= self.threshold_db

    def mean_db(self, a: float, b: float) -> float:
        i, j = self.frame(a), max(self.frame(a) + 1, self.frame(b))
        seg = self.db[i:j]
        return float(seg.mean()) if seg.size else self.noise_db

    # ------------------------------------------------------------- analysis --
    def clarity(self, a: float, b: float) -> float:
        """0 = at the room floor, 1 = at full speech level.

        This is an *acoustic clarity* proxy, not an ASR confidence score. The
        transducer decoder doesn't expose a usable per-word probability, so a
        mumble is detected by how far the word sits above the noise floor
        combined with how rushed it is. It flags; it never auto-cuts.
        """
        span = max(1.0, self.speech_db - self.noise_db)
        raw = (self.mean_db(a, b) - self.noise_db) / span
        return float(max(0.0, min(1.0, raw)))

    def find_trough(self, t: float, search_s: float) -> float:
        """Quietest moment within +/- search_s of t.

        Cut points land here rather than on an ASR word boundary: those are
        +/-50 ms sloppy, and cutting inside a consonant onset is precisely what
        makes an automated edit sound chopped.
        """
        if not len(self.db):
            return t
        i = self.frame(t)
        half = max(1, int(search_s / self.hop_s))
        lo, hi = max(0, i - half), min(len(self.db), i + half + 1)
        if hi <= lo:
            return t
        return self.time(lo + int(np.argmin(self.db[lo:hi])))

    def silence_runs(self, min_dur: float) -> list[tuple[float, float]]:
        if not len(self.db):
            return []
        quiet = self.db < self.threshold_db
        runs: list[tuple[float, float]] = []
        start: int | None = None
        for i, q in enumerate(quiet):
            if q and start is None:
                start = i
            elif not q and start is not None:
                if (i - start) * self.hop_s >= min_dur:
                    runs.append((self.time(start), self.time(i)))
                start = None
        if start is not None and (len(quiet) - start) * self.hop_s >= min_dur:
            runs.append((self.time(start), self.duration))
        return runs

    # -------------------------------------------------------------- caching --
    def save(self, path: Path) -> None:
        np.save(path, self.db)
        path.with_suffix(".meta.json").write_text(
            json.dumps({
                "hop_s": self.hop_s,
                "noise_db": self.noise_db,
                "speech_db": self.speech_db,
                "threshold_db": self.threshold_db,
            }),
            encoding="utf-8",
        )

    @classmethod
    def load(cls, path: Path) -> "Envelope | None":
        meta_path = path.with_suffix(".meta.json")
        if not (path.exists() and meta_path.exists()):
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            return cls(db=np.load(path), **meta)
        except Exception:
            return None


def build_envelope(
    reader: WavReader,
    hop_ms: int = 10,
    progress: Callable[[float, str], None] | None = None,
) -> Envelope:
    """Streaming RMS envelope. Peak allocation is one block, not the file."""
    hop = max(1, int(reader.sample_rate * hop_ms / 1000))
    block_frames = hop * 2000            # ~20 s at a 10 ms hop
    energies: list[np.ndarray] = []
    seen = 0

    for block in reader.iter_blocks(block_frames):
        usable = (len(block) // hop) * hop
        if usable == 0:
            break
        x = block[:usable].astype(np.float32) / 32768.0
        energies.append((x * x).reshape(-1, hop).mean(axis=1))
        seen += usable
        if progress and reader.n_frames:
            progress(min(1.0, seen / reader.n_frames), "Measuring loudness")

    if not energies:
        return Envelope(hop_ms / 1000.0, np.zeros(0, np.float32), -70.0, -20.0, -45.0)

    power = np.concatenate(energies)
    # 3-tap smoothing: a 10 ms hop alone is twitchy for silence decisions.
    if power.size >= 3:
        kernel = np.ones(3, dtype=np.float32) / 3.0
        power = np.convolve(power, kernel, mode="same")

    db = (10.0 * np.log10(power + EPS)).astype(np.float32)
    noise_db = float(np.percentile(db, 10))
    speech_db = float(np.percentile(db, 85))
    if speech_db - noise_db < 6.0:        # near-silent or heavily compressed
        speech_db = noise_db + 6.0
    threshold_db = noise_db + 0.35 * (speech_db - noise_db)

    return Envelope(
        hop_s=hop / float(reader.sample_rate),
        db=db,
        noise_db=noise_db,
        speech_db=speech_db,
        threshold_db=threshold_db,
    )


def nearest_zero_crossing(reader: WavReader, t: float, window_ms: float = 10.0) -> float:
    """Nudge t to the closest sign change in the 16 kHz mix.

    Worth ~60 microseconds of precision. The crossfade is what actually removes
    a click; this just means the crossfade starts from a cleaner place. Note it
    is a zero crossing of the *downmixed 16 kHz* signal, not of the source's
    own sample rate — exact enough given a 15 ms fade over the top.
    """
    half = window_ms / 2000.0
    samples = reader.read_range(t - half, t + half)
    if samples.size < 4:
        return t
    signs = np.signbit(samples)
    changes = np.flatnonzero(signs[:-1] != signs[1:])
    if changes.size == 0:
        return t
    centre = samples.size // 2
    best = changes[int(np.argmin(np.abs(changes - centre)))]
    return float(t - half + (best + 1) / reader.sample_rate)
