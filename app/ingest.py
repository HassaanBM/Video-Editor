"""Getting video in: a URL via yt-dlp, or a local file.

Local files are referenced in place, never copied. Copying a 15-minute
recording costs time and a second copy on disk for no benefit.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Callable

from .config import TEMP_DIR

# Anything ffmpeg will open. Being generous here costs nothing: ffprobe is
# what actually decides, and it gives a clear error for a file it can't read.
# Being stingy means telling someone their own camera's footage is
# "unsupported" when it would have worked fine.
VIDEO_SUFFIXES = {
    # common containers
    ".mp4", ".m4v", ".mov", ".qt", ".mkv", ".webm", ".avi", ".wmv", ".asf",
    ".flv", ".f4v", ".ogv", ".ogx", ".3gp", ".3g2", ".divx", ".rm", ".rmvb",
    ".vob", ".mpg", ".mpeg", ".mpe", ".m1v", ".m2v", ".mp2", ".mpv",
    # camera, phone and broadcast
    ".mts", ".m2ts", ".ts", ".mxf", ".dv", ".dav", ".insv", ".lrv", ".braw",
    ".r3d", ".avchd", ".m2p", ".mod", ".tod",
    # screen capture and animation
    ".gif", ".apng", ".y4m",
    # audio-only (cleaning a podcast is the same job without pictures)
    ".mp3", ".wav", ".m4a", ".m4b", ".aac", ".flac", ".ogg", ".oga", ".opus",
    ".wma", ".aiff", ".aif", ".aifc", ".caf", ".amr", ".ape", ".wv", ".mka",
    ".ac3", ".dts", ".au", ".ra",
}

# What the file picker advertises. Listing extensions explicitly matters on
# Windows: `accept="video/*"` filters by the MIME type the OS has registered,
# and a machine with no mapping for .MOV simply hides every QuickTime file —
# which looks exactly like the app refusing to pick the video up.
PICKER_ACCEPT = ",".join(sorted(VIDEO_SUFFIXES)) + ",video/*,audio/*"


class IngestError(RuntimeError):
    pass


def source_key(path: Path) -> str:
    """Fast, stable cache key for a media file.

    Hashing a multi-gigabyte file to decide whether we already transcribed it
    would defeat the point of caching, so this fingerprints size, mtime and the
    first and last megabyte. Different content with an identical fingerprint is
    not a realistic case for files coming off a camera or a downloader.
    """
    st = path.stat()
    h = hashlib.sha256()
    h.update(str(st.st_size).encode())
    h.update(str(int(st.st_mtime)).encode())
    h.update(path.name.encode("utf-8", "ignore"))
    chunk = 1 << 20
    with open(path, "rb") as fh:
        h.update(fh.read(chunk))
        if st.st_size > chunk * 2:
            fh.seek(-chunk, 2)
            h.update(fh.read(chunk))
    return h.hexdigest()[:20]


def is_supported_media(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_SUFFIXES


def validate_url(url: str) -> str:
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise IngestError("Enter a full http(s) link.")
    if len(url) > 2000:
        raise IngestError("That link is implausibly long.")
    return url


def download_url(
    url: str,
    progress: Callable[[float, str], None] | None = None,
    max_height: int = 1080,
) -> Path:
    """Download with yt-dlp, preferring a browser-playable H.264/AAC mp4.

    The preview plays the source file directly in a <video> element, so taking
    a VP9/Opus webm here would force a proxy encode later. Asking for mp4 up
    front is free.
    """
    try:
        import yt_dlp
    except ImportError as exc:  # pragma: no cover
        raise IngestError("yt-dlp is not installed.") from exc

    url = validate_url(url)
    out_dir = TEMP_DIR / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)

    def hook(d: dict) -> None:
        if not progress:
            return
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            pct = (done / total) if total else 0.0
            progress(pct, f"Downloading — {done / 1048576:.0f} MB")
        elif d.get("status") == "finished":
            progress(1.0, "Download finished, merging")

    opts = {
        "format": (
            f"bv*[height<={max_height}][vcodec^=avc1]+ba[acodec^=mp4a]/"
            f"b[height<={max_height}][ext=mp4]/"
            f"bv*[height<={max_height}]+ba/b"
        ),
        "merge_output_format": "mp4",
        "outtmpl": str(out_dir / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [hook],
        "retries": 3,
        "nocheckcertificate": False,
    }

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as exc:
        raise IngestError(
            f"Download failed: {exc}\n\nIf this site recently changed, update "
            "yt-dlp from the Setup screen."
        ) from exc

    if info is None:
        raise IngestError("yt-dlp returned nothing for that link.")

    requested = (info.get("requested_downloads") or [{}])[0]
    candidate = requested.get("filepath") or requested.get("_filename")
    if candidate and Path(candidate).exists():
        return Path(candidate)

    stem = out_dir / str(info.get("id") or "download")
    for suffix in (".mp4", ".mkv", ".webm", ".m4a"):
        p = stem.with_suffix(suffix)
        if p.exists():
            return p

    matches = sorted(out_dir.glob(f"{info.get('id')}*"))
    if matches:
        return matches[0]
    raise IngestError("Download finished but the output file could not be located.")


def title_from_path(path: Path) -> str:
    name = path.stem.replace("_", " ").replace("-", " ").strip()
    return (name[:80] or "Untitled").title()
