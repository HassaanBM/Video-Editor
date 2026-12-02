"""Recurring checks for new source video, run in a background thread.

Stage A: local watch folders. Stage B added channel/playlist links. Stage C
(this update) adds Google Drive folders (see app/drive.py for the OAuth and
the Drive API calls themselves) — all three follow the same source-record
shape, so this module only ever grows a new `_scan_*` function per kind.

Nothing here renders anything. A found item is only ever handed to the same
"analyze" step a manual add goes through — it lands in the Library for
review, same as if you had pasted the link or picked the file yourself.

A channel/playlist can have years of back catalogue, and backfilling all of
it the moment someone pastes the link would not read as "found something
new" to anyone — it would read as the app running away with their hardware.
So the first check of a `channel_link` source only takes attendance: every
video already there is recorded as seen, nothing is analyzed, and only
uploads that show up on a later check count as "new". A `watch_folder` or a
`drive_folder` has no such history problem — each is a folder the user is
already in control of, not an entire channel's back catalogue — so both keep
Stage A's behaviour of processing whatever is there right away.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

from . import drive as drive_mod
from . import ingest
from .config import DATA_ROOT

SCHEDULE_FILE = DATA_ROOT / "schedules.json"
TICK_S = 20.0             # how often the background thread wakes to check
MIN_INTERVAL_S = 60.0     # a source can never be checked more often than this

KINDS = {"watch_folder", "channel_link", "drive_folder"}
# Sources of these kinds take attendance on their first check instead of
# treating everything already there as "new" — see the module docstring.
_BASELINE_KINDS = {"channel_link"}


class ScheduleError(RuntimeError):
    pass


def _load() -> list[dict]:
    if not SCHEDULE_FILE.exists():
        return []
    try:
        return json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def _save(sources: list[dict]) -> None:
    SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
    SCHEDULE_FILE.write_text(json.dumps(sources, indent=2), encoding="utf-8")


def _public(s: dict) -> dict:
    """Everything except the "seen" set, which is bookkeeping, not something
    to show or let anyone edit from the API."""
    return {k: v for k, v in s.items() if k != "seen"}


def list_sources() -> list[dict]:
    return [_public(s) for s in _load()]


def add_source(kind: str, path: str, interval_s: int, label: str = "") -> dict:
    kind = (kind or "").strip()
    if kind not in KINDS:
        raise ScheduleError(f"Unknown source kind: {kind}")

    if kind == "watch_folder":
        folder = Path(str(path).strip().strip('"')).expanduser()
        if not folder.is_dir():
            raise ScheduleError(f"Not a folder: {folder}")
        stored_path, default_label = str(folder), folder.name
    elif kind == "channel_link":
        try:
            url = ingest.validate_url(path)
        except ingest.IngestError as exc:
            raise ScheduleError(str(exc)) from exc
        stored_path, default_label = url, url
    else:  # drive_folder
        try:
            folder_id = drive_mod.extract_folder_id(path)
        except drive_mod.DriveError as exc:
            raise ScheduleError(str(exc)) from exc
        stored_path, default_label = folder_id, "Drive folder"

    sources = _load()
    source = {
        "id": uuid.uuid4().hex[:10],
        "kind": kind,
        "label": (label or default_label).strip() or default_label,
        "path": stored_path,
        "interval_s": max(MIN_INTERVAL_S, int(interval_s)),
        "enabled": True,
        "last_checked_at": 0.0,
        "last_found": 0,
        "last_error": "",
        "created_at": time.time(),
        "seen": [],
    }
    sources.append(source)
    _save(sources)
    return _public(source)


def update_source(source_id: str, **fields) -> dict:
    sources = _load()
    for s in sources:
        if s["id"] == source_id:
            if "enabled" in fields:
                s["enabled"] = bool(fields["enabled"])
            if "interval_s" in fields:
                s["interval_s"] = max(MIN_INTERVAL_S, int(fields["interval_s"]))
            if "label" in fields and str(fields["label"]).strip():
                s["label"] = str(fields["label"]).strip()
            _save(sources)
            return _public(s)
    raise ScheduleError("No such source.")


def remove_source(source_id: str) -> None:
    sources = _load()
    kept = [s for s in sources if s["id"] != source_id]
    if len(kept) == len(sources):
        raise ScheduleError("No such source.")
    _save(kept)


def _scan_watch_folder(source: dict) -> list[Path]:
    folder = Path(source["path"])
    if not folder.is_dir():
        raise ScheduleError(f"Folder no longer exists: {folder}")
    seen = set(source.get("seen", []))
    found = []
    for p in sorted(folder.iterdir()):
        if p.is_file() and ingest.is_supported_media(p) and str(p) not in seen:
            found.append(p)
    return found


def _scan_channel_link(source: dict) -> list[str]:
    try:
        import yt_dlp
    except ImportError as exc:  # pragma: no cover
        raise ScheduleError("yt-dlp is not installed.") from exc

    seen = set(source.get("seen", []))
    opts = {
        "quiet": True, "no_warnings": True, "skip_download": True,
        "extract_flat": "in_playlist",
        # A long-running channel can have thousands of uploads; nothing here
        # ever needs more than a recent slice of them to notice what's new.
        "playlistend": 50,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(source["path"], download=False)
    except Exception as exc:
        raise ScheduleError(f"Could not read that link: {exc}") from exc
    if not info:
        return []

    entries = info.get("entries")
    entries = list(entries) if entries is not None else [info]
    found = []
    for e in entries:
        if not e:
            continue
        url = e.get("webpage_url") or e.get("url") or ""
        if not url and e.get("id"):
            url = f"https://www.youtube.com/watch?v={e['id']}"
        if url and url not in seen:
            found.append(url)
    return found


def _scan_drive_folder(source: dict) -> list[dict]:
    seen = set(source.get("seen", []))
    try:
        files = drive_mod.list_folder_files(source["path"])
    except drive_mod.DriveError as exc:
        raise ScheduleError(str(exc)) from exc
    return [f for f in files if drive_mod.is_video_file(f) and f["id"] not in seen]


def _scan(source: dict) -> list:
    if source["kind"] == "watch_folder":
        return _scan_watch_folder(source)
    if source["kind"] == "channel_link":
        return _scan_channel_link(source)
    if source["kind"] == "drive_folder":
        return _scan_drive_folder(source)
    return []


def _seen_key(source: dict, item: object) -> str:
    # A Drive file's identity is its id, not its (JSON-unstable) dict repr.
    return item["id"] if source["kind"] == "drive_folder" else str(item)


def check_now(source_id: str, on_found: Callable[[dict, object], None]) -> dict:
    """Checks one source immediately, regardless of its interval.

    Used by both the background loop and the Settings screen's "Check now"
    button, so there is exactly one code path that decides what counts as
    new and one place the "seen" bookkeeping is updated.
    """
    sources = _load()
    source = next((s for s in sources if s["id"] == source_id), None)
    if not source:
        raise ScheduleError("No such source.")
    try:
        found = _scan(source)
        is_baseline = source["kind"] in _BASELINE_KINDS and source.get("last_checked_at", 0) == 0
        for item in found:
            if not is_baseline:
                on_found(_public(source), item)
            source.setdefault("seen", []).append(_seen_key(source, item))
        source["last_checked_at"] = time.time()
        source["last_found"] = 0 if is_baseline else len(found)
        source["last_error"] = ""
    except Exception as exc:
        source["last_error"] = str(exc)
        source["last_checked_at"] = time.time()
    _save(sources)
    return _public(source)


class Scheduler:
    """One background thread, woken every TICK_S, that checks whichever
    enabled sources are due.

    Deliberately not one thread per source: these are folder scans and (in a
    later stage) API calls, not CPU work, and staggering them this way means
    a huge or slow-to-reach folder never competes with more than one check
    at a time.
    """

    def __init__(self, on_found: Callable[[dict, object], None]) -> None:
        self._on_found = on_found
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread:
            return
        self._thread = threading.Thread(
            target=self._loop, name="softcut-scheduler", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                pass
            self._stop.wait(TICK_S)

    def _tick(self) -> None:
        now = time.time()
        for source in _load():
            if not source.get("enabled"):
                continue
            due = now - source.get("last_checked_at", 0) >= source.get("interval_s", MIN_INTERVAL_S)
            if due:
                check_now(source["id"], self._on_found)
