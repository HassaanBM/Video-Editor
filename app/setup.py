"""First-run setup: ASR model download, tool discovery, health reporting.

Checksum policy, stated plainly: the upstream model releases don't publish
per-file SHA-256 values that I can hardcode honestly. So the first download of
a model records its hash in `models.lock.json`, and every later download of
that same model is verified against the recorded value. That protects you from
a *changed* artifact (the realistic risk for a pinned release URL) but it does
not protect the very first download. The lock file and the hash are both shown
on the health screen so you can compare them against upstream if you want to.
Drop a known hash into `KNOWN_SHA256` and it's enforced from the start.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import tarfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import media
from .config import MODELS_DIR, Settings

LOCK_FILE = MODELS_DIR / "models.lock.json"

MODELS: dict[str, dict] = {
    "zipformer-small-en": {
        "label": "Zipformer small (English)",
        "url": (
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
            "sherpa-onnx-zipformer-small-en-2023-06-26.tar.bz2"
        ),
        "folder": "sherpa-onnx-zipformer-small-en-2023-06-26",
        "approx_mb": 90,
        "note": "Transducer model — gives per-token timestamps, which is why "
                "it's used here instead of a Whisper build.",
    },
    "zipformer-en": {
        "label": "Zipformer (English, larger / more accurate)",
        "url": (
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
            "sherpa-onnx-zipformer-en-2023-06-26.tar.bz2"
        ),
        "folder": "sherpa-onnx-zipformer-en-2023-06-26",
        "approx_mb": 350,
        "note": "Noticeably slower on a low-end CPU. Only worth it if the "
                "small model mis-hears you often.",
    },
}

KNOWN_SHA256: dict[str, str] = {
    # "zipformer-small-en": "<paste upstream hash here to enforce from first run>",
}


class SetupError(RuntimeError):
    pass


@dataclass
class ModelPaths:
    model_id: str
    root: Path
    encoder: Path
    decoder: Path
    joiner: Path
    tokens: Path

    def as_dict(self) -> dict:
        return {
            "model_id": self.model_id,
            "root": str(self.root),
            "encoder": self.encoder.name,
            "decoder": self.decoder.name,
            "joiner": self.joiner.name,
        }


# --------------------------------------------------------------- discovery ---

def _pick(root: Path, stem: str) -> Path | None:
    """Find a model part by prefix, preferring the int8 build.

    Discovery by glob rather than hardcoded filenames: upstream names include
    an epoch/average suffix that differs between releases, and guessing it is
    how this kind of code rots.
    """
    files = sorted(p for p in root.rglob(f"{stem}*.onnx") if p.is_file())
    if not files:
        return None
    int8 = [p for p in files if "int8" in p.name.lower()]
    return (int8 or files)[0]


def locate_model(model_id: str) -> ModelPaths | None:
    spec = MODELS.get(model_id)
    if not spec:
        return None
    root = MODELS_DIR / spec["folder"]
    if not root.is_dir():
        return None
    encoder = _pick(root, "encoder")
    decoder = _pick(root, "decoder")
    joiner = _pick(root, "joiner")
    tokens = next((p for p in root.rglob("tokens.txt") if p.is_file()), None)
    if not all((encoder, decoder, joiner, tokens)):
        return None
    return ModelPaths(model_id, root, encoder, decoder, joiner, tokens)  # type: ignore[arg-type]


def model_ready(model_id: str) -> bool:
    return locate_model(model_id) is not None


# ---------------------------------------------------------------- download ---

def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _load_lock() -> dict:
    if LOCK_FILE.exists():
        try:
            return json.loads(LOCK_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_lock(lock: dict) -> None:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    LOCK_FILE.write_text(json.dumps(lock, indent=2), encoding="utf-8")


_download_lock = threading.Lock()


def download_model(
    model_id: str,
    progress: Callable[[float, str], None] | None = None,
) -> ModelPaths:
    """Fetch and install a model, leaving nothing behind if it goes wrong.

    Everything lands in a scratch folder first and is moved into place only
    once it is complete and verified. A half-extracted model directory is
    worse than no model at all: it looks installed, fails at the moment of
    use, and the failure is nowhere near the cause.
    """
    spec = MODELS.get(model_id)
    if not spec:
        raise SetupError(f"Unknown model: {model_id}")

    # One download at a time. Two jobs racing on the same archive path would
    # interleave their writes and produce a corrupt file.
    with _download_lock:
        existing = locate_model(model_id)
        if existing:
            return existing

        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        archive = MODELS_DIR / f"{spec['folder']}.tar.bz2.part"
        staging = MODELS_DIR / f".staging-{spec['folder']}"
        final = MODELS_DIR / spec["folder"]

        def cleanup() -> None:
            archive.unlink(missing_ok=True)
            shutil.rmtree(staging, ignore_errors=True)

        cleanup()           # anything left by an earlier interrupted attempt
        try:
            if progress:
                progress(0.0, f"Fetching {spec['label']} (~{spec['approx_mb']} MB)")
            try:
                media._download(spec["url"], archive, progress, label=spec["label"])
            except Exception as exc:        # network, DNS, 404 all land here
                raise SetupError(
                    f"Could not download the speech model: {exc}\n\n"
                    f"Check your internet connection and try again, or download "
                    f"{spec['url']} by hand and extract it into {MODELS_DIR}."
                ) from exc

            digest = _sha256(archive)
            lock = _load_lock()
            expected = KNOWN_SHA256.get(model_id) or lock.get(model_id, {}).get("sha256")
            if expected and expected != digest:
                raise SetupError(
                    "Model checksum mismatch — the downloaded file is not the "
                    f"one this install recorded earlier.\nexpected {expected}\n"
                    f"got      {digest}\nNothing was installed."
                )

            if progress:
                progress(0.92, "Extracting the model")
            staging.mkdir(parents=True, exist_ok=True)
            try:
                with tarfile.open(archive, "r:bz2") as tf:
                    # filter="data" blocks path traversal and special files.
                    tf.extractall(staging, filter="data")
            except TypeError:               # Python < 3.12
                with tarfile.open(archive, "r:bz2") as tf:
                    root = staging.resolve()
                    for member in tf.getmembers():
                        if not str((staging / member.name).resolve()).startswith(str(root)):
                            raise SetupError("Refused a tar entry outside the staging dir.")
                    tf.extractall(staging)

            # The archive contains a top-level folder; find the real payload.
            inner = staging / spec["folder"]
            source = inner if inner.is_dir() else staging
            if not any(source.rglob("*.onnx")):
                raise SetupError(
                    "The download extracted but contains no model files. "
                    "The upstream archive may have changed."
                )

            if final.exists():
                shutil.rmtree(final, ignore_errors=True)
            shutil.move(str(source), str(final))

            found = locate_model(model_id)
            if not found:
                shutil.rmtree(final, ignore_errors=True)
                raise SetupError(
                    "The model installed but the encoder, decoder, joiner or "
                    "tokens file is missing from it. Nothing was kept."
                )

            lock[model_id] = {
                "sha256": digest, "url": spec["url"], "folder": spec["folder"],
            }
            _save_lock(lock)
            if progress:
                progress(1.0, "Speech model ready")
            return found
        finally:
            # Runs on success, failure and cancellation alike: a 107 MB
            # archive left in the models folder is pure waste.
            cleanup()


def ensure_model(
    model_id: str,
    progress: Callable[[float, str], None] | None = None,
) -> ModelPaths:
    """The model, downloading it first if this machine does not have it.

    This is what callers should use. Telling someone their recording cannot
    be processed because a file they never asked about is missing is not an
    error, it is an unfinished setup step.
    """
    found = locate_model(model_id)
    if found:
        return found
    return download_model(model_id, progress)


# ------------------------------------------------------------------ health ---

def health(settings: Settings) -> dict:
    from .config import detect_hardware

    hw = detect_hardware(settings.force_low_resource)
    ff = media.find_tool("ffmpeg", settings)
    fp = media.find_tool("ffprobe", settings)
    model = locate_model(settings.model_id)
    lock = _load_lock()

    try:
        import sherpa_onnx  # noqa: F401
        sherpa = {"ok": True, "detail": getattr(sherpa_onnx, "__version__", "installed")}
    except Exception as exc:
        sherpa = {"ok": False, "detail": f"not importable: {exc}"}

    try:
        import yt_dlp  # noqa: F401
        ytdlp = {"ok": True, "detail": getattr(yt_dlp, "__version__", "installed")}
    except Exception as exc:
        ytdlp = {"ok": False, "detail": f"not importable: {exc}"}

    return {
        "hardware": {
            "ram_gb": hw.ram_gb,
            "threads": hw.threads,
            "low_resource": hw.low_resource,
            "asr_threads": hw.asr_threads,
            "encode_preset": hw.encode_preset,
            "summary": hw.summary,
        },
        "checks": [
            {
                "name": "ffmpeg",
                "ok": ff is not None,
                "detail": media.tool_version(ff) if ff else "not found",
                "fix": "download_ffmpeg" if ff is None else "",
            },
            {
                "name": "ffprobe",
                "ok": fp is not None,
                "detail": str(fp) if fp else "not found",
                "fix": "download_ffmpeg" if fp is None else "",
            },
            {
                "name": "sherpa-onnx",
                "ok": sherpa["ok"],
                "detail": sherpa["detail"],
                "fix": "" if sherpa["ok"] else "pip install sherpa-onnx",
            },
            {
                "name": "yt-dlp",
                "ok": ytdlp["ok"],
                "detail": ytdlp["detail"],
                "fix": "" if ytdlp["ok"] else "pip install yt-dlp",
            },
            {
                "name": f"ASR model ({settings.model_id})",
                "ok": model is not None,
                "detail": (
                    f"{model.root.name} — {model.encoder.name}" if model
                    else "not downloaded"
                ),
                "fix": "download_model" if model is None else "",
            },
        ],
        "models": {
            mid: {
                **{k: spec[k] for k in ("label", "approx_mb", "note")},
                "installed": model_ready(mid),
                "sha256": lock.get(mid, {}).get("sha256", ""),
            }
            for mid, spec in MODELS.items()
        },
        "paths": {
            "data_root": str(MODELS_DIR.parent),
            "models": str(MODELS_DIR),
            "output": settings.output_dir,
            "lock_file": str(LOCK_FILE),
        },
    }
