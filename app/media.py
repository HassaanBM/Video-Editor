"""ffmpeg / ffprobe discovery, probing and progress-reporting execution.

Python never decodes video in this app. Every frame-level operation is an
ffmpeg subprocess, streaming, so peak memory is flat in video length.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence
from urllib.request import Request, urlopen

from .config import TOOLS_DIR, Settings

# Stable "latest" build URL. Only used when ffmpeg is not already on PATH.
FFMPEG_WIN_URL = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
    "ffmpeg-master-latest-win64-gpl.zip"
)

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


class MediaError(RuntimeError):
    pass


# --------------------------------------------------------------- discovery ---

def _candidates(name: str, settings: Settings | None) -> Iterable[Path]:
    exe = f"{name}.exe" if os.name == "nt" else name
    if settings and settings.ffmpeg_path:
        p = Path(settings.ffmpeg_path)
        yield (p.parent / exe) if p.suffix else (p / exe)
    found = shutil.which(name)
    if found:
        yield Path(found)
    yield TOOLS_DIR / "bin" / exe


def find_tool(name: str, settings: Settings | None = None) -> Path | None:
    for c in _candidates(name, settings):
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


def ffmpeg_path(settings: Settings | None = None) -> Path:
    p = find_tool("ffmpeg", settings)
    if not p:
        raise MediaError(
            "ffmpeg not found. Open the Setup screen to download it, or set its "
            "path in Settings."
        )
    return p


def ffprobe_path(settings: Settings | None = None) -> Path:
    p = find_tool("ffprobe", settings)
    if not p:
        raise MediaError("ffprobe not found (it ships alongside ffmpeg).")
    return p


def tool_version(path: Path) -> str:
    try:
        out = subprocess.run(
            [str(path), "-version"], capture_output=True, text=True,
            timeout=15, creationflags=_NO_WINDOW,
        ).stdout
        return out.splitlines()[0].strip() if out else "unknown"
    except Exception as exc:
        return f"error: {exc}"


_filter_options: dict[str, set[str]] = {}


def filter_options(name: str, settings: Settings | None = None) -> set[str]:
    """Which options this machine's ffmpeg accepts on a given filter.

    Asked rather than assumed because filter options come and go between
    releases, and guessing wrong fails in both directions. `crop` is the case
    that forced this: for years it carried an `eval` option defaulting to
    "evaluate once at startup", so an animated crop had to pass `eval=frame`
    or it would silently freeze on the first frame's value. ffmpeg 9 removed
    the option and made every crop expression per-frame — now passing it is a
    hard error ("Option not found") and omitting it is correct.

    Cached per process: it is one subprocess call and the answer cannot change
    while the app is running.
    """
    key = name.lower()
    if key in _filter_options:
        return _filter_options[key]
    opts: set[str] = set()
    try:
        out = subprocess.run(
            [str(ffmpeg_path(settings)), "-hide_banner", "-h", f"filter={name}"],
            capture_output=True, text=True, timeout=20, creationflags=_NO_WINDOW,
        ).stdout or ""
        for line in out.splitlines():
            # "   out_w   <string>  ..FV.....T. set the width ..."
            if not line.startswith("   ") or line.startswith("    "):
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[1].startswith("<"):
                opts.add(parts[0])
    except Exception:
        opts = set()
    _filter_options[key] = opts
    return opts


def filter_supports(name: str, option: str, settings: Settings | None = None) -> bool:
    return option in filter_options(name, settings)


def download_ffmpeg(progress: Callable[[float, str], None] | None = None) -> Path:
    """Fetch a static ffmpeg build into the app's tools dir (Windows only).

    On macOS/Linux we don't guess at builds — the user installs it with their
    package manager, which is both safer and smaller.
    """
    if os.name != "nt":
        raise MediaError(
            "Install ffmpeg with your package manager, e.g. "
            "`brew install ffmpeg` or `sudo apt install ffmpeg`."
        )
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    archive = TOOLS_DIR / "ffmpeg-win64.zip"
    _download(FFMPEG_WIN_URL, archive, progress, label="ffmpeg")

    bin_dir = TOOLS_DIR / "bin"
    bin_dir.mkdir(exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        for member in zf.namelist():
            name = Path(member).name
            if name.lower() in {"ffmpeg.exe", "ffprobe.exe"}:
                with zf.open(member) as src, open(bin_dir / name, "wb") as dst:
                    shutil.copyfileobj(src, dst, length=1 << 20)
    archive.unlink(missing_ok=True)
    if not (bin_dir / "ffmpeg.exe").is_file():
        raise MediaError("Downloaded archive did not contain ffmpeg.exe.")
    return bin_dir / "ffmpeg.exe"


def _download(
    url: str,
    dst: Path,
    progress: Callable[[float, str], None] | None,
    label: str = "file",
) -> None:
    req = Request(url, headers={"User-Agent": "Softcut/0.1 (+local app)"})
    tmp = dst.with_suffix(dst.suffix + ".part")
    with urlopen(req, timeout=60) as resp, open(tmp, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if progress:
                pct = (done / total) if total else 0.0
                mb = done / (1024 * 1024)
                progress(pct, f"Downloading {label} — {mb:.0f} MB")
    tmp.replace(dst)


# ------------------------------------------------------------------- probe ---

@dataclass
class Probe:
    path: str
    duration: float
    width: int
    height: int
    fps: float
    video_codec: str
    audio_codec: str
    has_audio: bool
    size_bytes: int

    @property
    def browser_playable(self) -> bool:
        """Can a <video> element play this directly?

        Matters because the preview plays the *original* file — if the browser
        can't decode it, we need a one-off proxy instead.
        """
        return (
            self.video_codec in {"h264", "vp8", "vp9", "av1"}
            and (not self.has_audio or self.audio_codec in {"aac", "mp3", "opus", "vorbis", "flac"})
        )

    def to_dict(self) -> dict:
        d = self.__dict__.copy()
        d["browser_playable"] = self.browser_playable
        return d


def _fraction(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            den_f = float(den)
            return float(num) / den_f if den_f else 0.0
        return float(value)
    except (ValueError, ZeroDivisionError):
        return 0.0


def probe(path: Path, settings: Settings | None = None) -> Probe:
    cmd = [
        str(ffprobe_path(settings)), "-v", "error",
        "-print_format", "json", "-show_format", "-show_streams", str(path),
    ]
    res = subprocess.run(
        cmd, capture_output=True, text=True, timeout=120, creationflags=_NO_WINDOW
    )
    if res.returncode != 0:
        raise MediaError(f"Could not read this file: {res.stderr.strip()[:400]}")
    data = json.loads(res.stdout or "{}")
    streams = data.get("streams", [])
    fmt = data.get("format", {})
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = float(fmt.get("duration") or video.get("duration") or 0.0)
    fps = _fraction(video.get("avg_frame_rate")) or _fraction(video.get("r_frame_rate")) or 30.0
    return Probe(
        path=str(path),
        duration=duration,
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        fps=round(fps, 3),
        video_codec=str(video.get("codec_name") or ""),
        audio_codec=str((audio or {}).get("codec_name") or ""),
        has_audio=audio is not None,
        size_bytes=int(fmt.get("size") or (path.stat().st_size if path.exists() else 0)),
    )


# ----------------------------------------------------------------- running ---

def run_ffmpeg(
    args: Sequence[str],
    duration: float = 0.0,
    progress: Callable[[float, str], None] | None = None,
    label: str = "Processing",
    settings: Settings | None = None,
    cancel: Callable[[], bool] | None = None,
    cwd: Path | None = None,
) -> None:
    """Run ffmpeg, streaming `-progress` back as a 0..1 fraction.

    `cancel` is polled so a long encode can be stopped from the UI without
    leaving an orphaned process behind.
    """
    # Global options go before the inputs: putting them after the output file
    # is ambiguous for ffmpeg's positional parser.
    cmd = [
        str(ffmpeg_path(settings)), "-hide_banner", "-loglevel", "error",
        "-nostdin", "-y", "-progress", "pipe:1", "-nostats", *args,
    ]
    # stderr is merged into stdout deliberately: reading it only after the
    # process exits can deadlock when ffmpeg fills the pipe with errors.
    # cwd matters for the subtitles filter: passing a bare filename from the
    # right directory sidesteps Windows path escaping inside filtergraphs,
    # where "C:\x" has to become "C\:/x" and one missed backslash is a
    # mysterious failure.
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1, creationflags=_NO_WINDOW,
        cwd=str(cwd) if cwd else None,
    )
    tail: list[str] = []
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if cancel and cancel():
                proc.kill()
                raise MediaError("Cancelled.")
            line = line.strip()
            if not line:
                continue
            # Only out_time_us. ffmpeg also emits out_time_ms, but despite the
            # name its value is in MICROseconds — reading it as milliseconds
            # reports a 278-second file as 278,000 seconds done.
            if line.startswith("out_time_us="):
                if duration > 0 and progress:
                    try:
                        secs = int(line.split("=", 1)[1]) / 1_000_000
                    except ValueError:
                        continue
                    pct = max(0.0, min(1.0, secs / duration))
                    progress(pct, f"{label} — {secs:0.0f}s of {duration:0.0f}s")
            elif "=" not in line or not line.split("=", 1)[0].islower():
                tail.append(line)
                del tail[:-40]
    finally:
        if proc.poll() is None:
            proc.wait()
    if proc.returncode != 0:
        raise MediaError(f"ffmpeg failed: {' / '.join(tail)[:600] or 'no output'}")


def extract_thumbnail(src: Path, dst: Path, at: float, settings: Settings | None = None) -> bool:
    try:
        run_ffmpeg(
            ["-ss", f"{max(0.0, at):.3f}", "-i", str(src), "-frames:v", "1",
             "-vf", "scale=480:-2", str(dst)],
            settings=settings,
        )
        return dst.exists()
    except MediaError:
        return False


def make_proxy(
    src: Path,
    dst: Path,
    duration: float,
    progress: Callable[[float, str], None] | None = None,
    settings: Settings | None = None,
) -> None:
    """Small browser-playable copy, only for sources the browser can't decode.

    Deliberately cheap and ugly: it exists so the preview and seam audition
    work, never for output.
    """
    # -pix_fmt yuv420p is not optional. A 10-bit source (any modern iPhone,
    # most mirrorless cameras) makes x264 emit High 10 / yuv420p10le, which no
    # browser can decode — so the preview, the one feature this file exists
    # for, would play as a black rectangle.
    run_ffmpeg(
        ["-i", str(src),
         "-vf", "scale=-2:480:flags=fast_bilinear",
         "-c:v", "libx264", "-preset", "ultrafast", "-crf", "32",
         "-pix_fmt", "yuv420p", "-profile:v", "main",
         "-c:a", "aac", "-b:a", "96k", "-ac", "2",
         "-movflags", "+faststart", str(dst)],
        duration=duration, progress=progress, label="Preparing preview",
        settings=settings,
    )
