"""Background music: placement, fades and ducking under the voice.

On ducking, honestly: this uses ffmpeg's `sidechaincompress`, keyed on your
voice track, which is the standard way and sounds right. What it does *not*
give is an exact number of decibels — a compressor's gain reduction depends on
how loud the input actually is, so "duck by exactly 12 dB" would be a number
invented for the UI. So the control is three named strengths instead, and the
one exact control (music volume) is exact.

Everything else is precise: where the music starts and stops on the timeline,
which part of the track is used, and how long the fades are.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path

AUDIO_SUFFIXES = {
    ".mp3", ".wav", ".m4a", ".m4b", ".aac", ".flac", ".ogg", ".oga", ".opus",
    ".wma", ".aiff", ".aif", ".aifc", ".caf", ".amr", ".ape", ".wv", ".mka",
    ".ac3", ".dts", ".au",
}

# See ingest.PICKER_ACCEPT — naming the extensions keeps Windows from hiding
# files whose type it has no MIME mapping for.
PICKER_ACCEPT = ",".join(sorted(AUDIO_SUFFIXES)) + ",audio/*"

# The sidechain key is normalised to this level before it reaches the
# compressor. This is not a refinement, it is what makes the thresholds below
# mean anything at all: they are absolute levels, and how loud your camera
# happened to record is not a creative decision. Measured on a real phone
# recording the voice sat at -30 dBFS, well under even the "strong" threshold,
# so every strength ducked by exactly nothing. Only the key is touched — the
# voice you hear is untouched, and loudnorm still has the last word.
KEY_TARGET_DBFS = -16.0

# threshold is linear (0..1), attack/release in ms. A slowish attack lets the
# music dip under a sentence rather than flinching at every consonant.
#
# `preview_db` is how far the music actually drops under speech, measured
# against a key at KEY_TARGET_DBFS — not calculated from the ratio, measured by
# rendering it. The browser preview copies this number, and selftest.py
# re-measures it so the two cannot drift apart.
DUCK_STRENGTHS = {
    "none": None,
    "gentle": {"threshold": 0.12, "ratio": 4, "attack": 120, "release": 700,
               "preview_db": 3.2},
    "medium": {"threshold": 0.06, "ratio": 9, "attack": 100, "release": 600,
               "preview_db": 9.1},
    "strong": {"threshold": 0.03, "ratio": 16, "attack": 80, "release": 500,
               "preview_db": 15.3},
}

DUCK_LABELS = {
    "none": "No ducking — music stays at one level",
    "gentle": "Gentle — about 3 dB under your voice; stays present",
    "medium": "Medium — about 9 dB under your voice; a clear dip",
    "strong": "Strong — about 15 dB under your voice; gets out of the way",
}


@dataclass
class MusicConfig:
    path: str = ""
    volume_db: float = -20.0      # relative to the track's own level
    duck: str = "medium"
    fade_in: float = 1.5
    fade_out: float = 2.0
    start_at: float = 0.0         # seconds into the finished clip
    end_at: float = 0.0           # 0 = run to the end of the clip
    track_in: float = 0.0         # seconds into the music file
    fit: str = "loop"             # loop | trim

    @classmethod
    def from_dict(cls, d: dict | None) -> "MusicConfig":
        d = d or {}
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        cfg = cls(**known)
        cfg.volume_db = max(-60.0, min(6.0, float(cfg.volume_db)))
        cfg.fade_in = max(0.0, min(15.0, float(cfg.fade_in)))
        cfg.fade_out = max(0.0, min(15.0, float(cfg.fade_out)))
        cfg.start_at = max(0.0, float(cfg.start_at))
        cfg.end_at = max(0.0, float(cfg.end_at))
        cfg.track_in = max(0.0, float(cfg.track_in))
        if cfg.duck not in DUCK_STRENGTHS:
            cfg.duck = "medium"
        if cfg.fit not in ("loop", "trim"):
            cfg.fit = "loop"
        return cfg

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def active(self) -> bool:
        return bool(self.path) and Path(self.path).exists()

    def window(self, output_duration: float) -> tuple[float, float]:
        """(start, end) on the output timeline, clamped to the clip."""
        start = min(self.start_at, max(0.0, output_duration - 0.1))
        end = self.end_at if self.end_at > 0 else output_duration
        end = min(end, output_duration)
        if end <= start:
            end = output_duration
        return start, end


def is_supported(path: Path) -> bool:
    return path.suffix.lower() in AUDIO_SUFFIXES


def input_args(cfg: MusicConfig) -> list[str]:
    """ffmpeg input arguments for the music file.

    Looping is done at the input with -stream_loop rather than with the aloop
    filter: aloop works in samples and needs the whole thing buffered, which is
    exactly what we don't want on an 8 GB machine.
    """
    args: list[str] = []
    if cfg.fit == "loop":
        args += ["-stream_loop", "-1"]
    args += ["-i", str(cfg.path)]
    return args


def key_gain_db(speech_db: float | None) -> float:
    """How much to lift (or drop) the sidechain key so ducking is consistent.

    `speech_db` is the speech percentile from the loudness envelope the
    analysis already built, so this costs nothing to know.
    """
    if speech_db is None or not (-90.0 < float(speech_db) < 0.0):
        return 0.0
    return round(max(-24.0, min(36.0, KEY_TARGET_DBFS - float(speech_db))), 2)


def build_chain(
    cfg: MusicConfig,
    output_duration: float,
    voice_label: str,
    music_input: int = 1,
    key_db: float = 0.0,
) -> tuple[list[str], str]:
    """Filter-graph fragment mixing ducked music under the voice.

    Returns (filter parts, label of the mixed output).
    """
    start, end = cfg.window(output_duration)
    span = max(0.1, end - start)
    fade_in = min(cfg.fade_in, span / 2)
    fade_out = min(cfg.fade_out, span / 2)
    start_ms = int(round(start * 1000))
    duck = DUCK_STRENGTHS.get(cfg.duck)

    parts: list[str] = []

    # Split the voice: one copy to mix, one to key the compressor. Only the
    # key copy is normalised — the voice you hear is never touched here.
    if duck:
        parts.append(f"[{voice_label}]asplit=2[vmain][vkeyraw]")
        parts.append(f"[vkeyraw]volume={key_db:.2f}dB[vkey]")
        main, key = "vmain", "vkey"
    else:
        main, key = voice_label, ""

    chain = [
        f"atrim=start={cfg.track_in:.3f}:end={cfg.track_in + span:.3f}",
        "asetpts=PTS-STARTPTS",
        "aresample=48000",
        f"volume={cfg.volume_db:.2f}dB",
    ]
    if fade_in > 0.01:
        chain.append(f"afade=t=in:st=0:d={fade_in:.3f}")
    if fade_out > 0.01:
        chain.append(f"afade=t=out:st={span - fade_out:.3f}:d={fade_out:.3f}")
    if start_ms > 0:
        chain.append(f"adelay={start_ms}|{start_ms}")
    # Pad to the full clip length so the mix never ends early.
    chain.append("apad")
    chain.append(f"atrim=0:{output_duration:.3f}")
    chain.append("asetpts=PTS-STARTPTS")
    parts.append(f"[{music_input}:a]" + ",".join(chain) + "[music]")

    if duck:
        parts.append(
            f"[music][{key}]sidechaincompress="
            f"threshold={duck['threshold']}:ratio={duck['ratio']}:"
            f"attack={duck['attack']}:release={duck['release']}:"
            f"makeup=1:level_sc=1[ducked]"
        )
        bed = "ducked"
    else:
        bed = "music"

    # normalize=0 keeps the voice at its own level instead of halving it,
    # which is what amix does by default and why so many mixes sound thin.
    parts.append(
        f"[{main}][{bed}]amix=inputs=2:duration=first:"
        f"dropout_transition=0:normalize=0[mixed]"
    )
    return parts, "mixed"


def describe(cfg: MusicConfig, output_duration: float) -> dict:
    start, end = cfg.window(output_duration)
    spec = DUCK_STRENGTHS.get(cfg.duck) or {}
    return {
        **cfg.to_dict(),
        "active": cfg.active,
        "name": Path(cfg.path).name if cfg.path else "",
        "window": [round(start, 2), round(end, 2)],
        "duck_label": DUCK_LABELS.get(cfg.duck, ""),
        # What the preview needs to imitate the renderer's compressor: how far
        # the music drops under speech, and how quickly it gets there and back.
        "duck_db": float(spec.get("preview_db", 0.0)),
        "duck_attack": float(spec.get("attack", 100)) / 1000.0,
        "duck_release": float(spec.get("release", 600)) / 1000.0,
        "missing": bool(cfg.path) and not Path(cfg.path).exists(),
    }


def strengths() -> list[dict]:
    return [{"name": k, "label": DUCK_LABELS[k]} for k in DUCK_STRENGTHS]
