"""Projects, cache, retention and the local job log.

The transcript and envelope are cached by source fingerprint, which is what
makes a second pass over the same recording nearly free — and in Phase 2, what
makes several clips from one 15-minute source cost one transcription instead of
four.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .asr import Word
from .config import (
    CACHE_DIR, LOGS_DIR, PROJECTS_DIR, RETENTION_CHOICES, TEMP_DIR, ensure_dirs,
)

DB_PATH = LOGS_DIR / "softcut.sqlite3"
JSONL_PATH = LOGS_DIR / "jobs.jsonl"


# -------------------------------------------------------------------- clips ---

@dataclass
class Clip:
    """One finished video to come out of a source recording.

    A 15-minute recording yields several of these. Cut decisions stay on the
    project, not here — a stutter you reject is rejected everywhere, because
    it is the same stutter. Only framing, captions and bounds are per clip.
    """

    id: str
    title: str
    start: float
    end: float
    score: float = 0.0
    reason: str = ""
    source: str = "manual"            # llm | local | manual | full
    captions: dict = field(default_factory=dict)
    reframe: dict = field(default_factory=dict)
    music: dict = field(default_factory=dict)
    last_output: str = ""
    exports: dict = field(default_factory=dict)

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["duration"] = round(self.duration, 2)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Clip":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


def new_clip(
    title: str,
    start: float,
    end: float,
    source: str = "manual",
    score: float = 0.0,
    reason: str = "",
    settings=None,
) -> Clip:
    captions = {"enabled": False, "preset": "clean", "size": 1.0, "uppercase": False}
    reframe = {"aspect": "original", "offset": 0.0}
    if settings is not None:
        captions = {
            "enabled": bool(settings.caption_enabled),
            "preset": settings.caption_preset,
            "size": float(settings.caption_size),
            "uppercase": bool(settings.caption_uppercase),
        }
        reframe = {
            "aspect": settings.reframe_aspect,
            "offset": float(settings.reframe_offset),
        }
    return Clip(
        id=uuid.uuid4().hex[:10], title=title, start=round(start, 3),
        end=round(end, 3), score=round(score, 3), reason=reason, source=source,
        captions=captions, reframe=reframe, music={},
    )


# ----------------------------------------------------------------- projects ---

@dataclass
class Project:
    id: str
    title: str
    source_path: str
    source_key: str
    created_at: str
    probe: dict = field(default_factory=dict)
    words: list[dict] = field(default_factory=list)
    options: dict = field(default_factory=dict)
    decisions: dict = field(default_factory=dict)   # proposal_id -> bool
    llm_cuts: list[dict] = field(default_factory=list)   # redundancy spans
    llm_note: str = ""                                   # what the AI pass did
    words_edited: int = 0                                # hand corrections made
    # Your own edits: {"id", "start", "end", "mode"} where mode is "cut" or
    # "keep". They live on the project rather than the clip for the same
    # reason decisions do — a stretch you cut by hand is cut in every clip
    # that contains it, because it is the same stretch of the same recording.
    manual_edits: list[dict] = field(default_factory=list)
    # On-screen overlays, also project-level and also in source seconds: a
    # question card belongs to the moment the question is asked, however many
    # clips happen to contain that moment.
    overlays: list[dict] = field(default_factory=list)
    clip_start: float = 0.0            # legacy single-clip bounds
    clip_end: float = 0.0
    clips: list[dict] = field(default_factory=list)
    wav_path: str = ""
    envelope_path: str = ""
    proxy_path: str = ""
    origin_url: str = ""
    last_output: str = ""

    @property
    def path(self) -> Path:
        return PROJECTS_DIR / f"{self.id}.json"

    @property
    def word_objects(self) -> list[Word]:
        return [Word.from_dict(d) for d in self.words]

    @property
    def media_path(self) -> Path:
        """What the browser should play: the proxy if we needed one."""
        if self.proxy_path and Path(self.proxy_path).exists():
            return Path(self.proxy_path)
        return Path(self.source_path)

    # ---------------------------------------------------------------- clips --
    @property
    def duration(self) -> float:
        return float(self.probe.get("duration", 0.0) or 0.0)

    def clip_objects(self) -> list[Clip]:
        return [Clip.from_dict(c) for c in self.clips]

    def ensure_clips(self, settings=None) -> list[Clip]:
        """Every project has at least one clip: the whole recording.

        This is also the migration path for Phase 1 projects, which stored a
        single clip_start/clip_end pair.
        """
        if not self.clips:
            end = self.clip_end or self.duration
            clip = new_clip(
                self.title, self.clip_start or 0.0, end,
                source="full", reason="The whole recording, cleaned.",
                settings=settings,
            )
            self.clips = [clip.to_dict()]
        return self.clip_objects()

    def get_clip(self, clip_id: str) -> Clip | None:
        for c in self.clips:
            if c.get("id") == clip_id:
                return Clip.from_dict(c)
        return None

    def put_clip(self, clip: Clip) -> None:
        for i, c in enumerate(self.clips):
            if c.get("id") == clip.id:
                self.clips[i] = clip.to_dict()
                return
        self.clips.append(clip.to_dict())

    def drop_clip(self, clip_id: str) -> bool:
        before = len(self.clips)
        self.clips = [c for c in self.clips if c.get("id") != clip_id]
        return len(self.clips) != before

    # -------------------------------------------------------- your own cuts --
    def add_manual(self, start: float, end: float, mode: str = "cut") -> dict:
        """Record a hand-made cut or a protected range.

        Overlapping edits of the same kind are merged rather than stacked: two
        cuts you drew across the same stretch are one cut, and a list that
        grows a duplicate every time you drag is a list nobody can read.
        """
        start, end = round(min(start, end), 3), round(max(start, end), 3)
        mode = "keep" if str(mode) == "keep" else "cut"
        same = [e for e in self.manual_edits if e.get("mode", "cut") == mode]
        rest = [e for e in self.manual_edits if e.get("mode", "cut") != mode]

        overlapping = [
            e for e in same
            if float(e["end"]) >= start - 0.01 and float(e["start"]) <= end + 0.01
        ]
        for e in overlapping:
            start = min(start, round(float(e["start"]), 3))
            end = max(end, round(float(e["end"]), 3))
        kept = [e for e in same if e not in overlapping]

        # The opposite kind loses the overlap: protecting part of a range you
        # cut is how you take a piece of it back, and vice versa.
        trimmed: list[dict] = []
        for e in rest:
            es, ee = float(e["start"]), float(e["end"])
            if ee <= start or es >= end:
                trimmed.append(e)
                continue
            if es < start:
                trimmed.append({**e, "id": e["id"], "start": round(es, 3),
                                "end": round(start, 3)})
            if ee > end:
                trimmed.append({**e, "id": uuid.uuid4().hex[:8],
                                "start": round(end, 3), "end": round(ee, 3)})

        edit = {"id": uuid.uuid4().hex[:8], "start": start, "end": end, "mode": mode}
        self.manual_edits = sorted(
            kept + trimmed + [edit], key=lambda e: float(e["start"])
        )
        return edit

    def drop_manual(self, edit_id: str) -> bool:
        before = len(self.manual_edits)
        self.manual_edits = [
            e for e in self.manual_edits if e.get("id") != edit_id
        ]
        return len(self.manual_edits) != before

    def save(self) -> "Project":
        ensure_dirs()
        self.path.write_text(json.dumps(asdict(self), indent=1), encoding="utf-8")
        return self

    def summary(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "duration": self.probe.get("duration", 0.0),
            "words": len(self.words),
            "words_edited": self.words_edited,
            "manual_edits": len(self.manual_edits),
            "overlays": len(self.overlays),
            "clips": len(self.clips),
            "source_path": self.source_path,
            "origin_url": self.origin_url,
            "last_output": self.last_output,
            "missing_source": not Path(self.source_path).exists(),
        }


def new_project(
    title: str,
    source_path: Path,
    source_key: str,
    origin_url: str = "",
) -> Project:
    return Project(
        id=uuid.uuid4().hex[:12],
        title=title,
        source_path=str(source_path),
        source_key=source_key,
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        origin_url=origin_url,
    )


def load_project(project_id: str) -> Project | None:
    path = PROJECTS_DIR / f"{project_id}.json"
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        known = {k: v for k, v in raw.items() if k in Project.__dataclass_fields__}
        return Project(**known)
    except Exception:
        return None


def list_projects(limit: int = 100) -> list[dict]:
    items: list[tuple[float, dict]] = []
    for path in PROJECTS_DIR.glob("*.json"):
        proj = load_project(path.stem)
        if proj:
            items.append((path.stat().st_mtime, proj.summary()))
    items.sort(key=lambda pair: pair[0], reverse=True)
    return [summary for _, summary in items[:limit]]


def delete_project(project_id: str) -> bool:
    path = PROJECTS_DIR / f"{project_id}.json"
    if path.exists():
        path.unlink()
        return True
    return False


# -------------------------------------------------------------------- cache ---

def cache_paths(source_key: str) -> dict[str, Path]:
    base = CACHE_DIR / source_key
    return {
        "wav": base.with_suffix(".16k.wav"),
        "envelope": base.with_suffix(".env.npy"),
        "words": base.with_suffix(".words.json"),
        "thumb": base.with_suffix(".jpg"),
        "proxy": base.with_suffix(".proxy.mp4"),
    }


# Bump whenever transcription or word-grouping changes, so cached transcripts
# from an older algorithm are rebuilt instead of silently reused.
TRANSCRIPT_CACHE_VERSION = 2


def save_words_cache(source_key: str, words: list[Word]) -> None:
    ensure_dirs()
    path = cache_paths(source_key)["words"]
    path.write_text(
        json.dumps(
            {"v": TRANSCRIPT_CACHE_VERSION, "words": [w.to_dict() for w in words]},
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )


def load_words_cache(source_key: str) -> list[Word] | None:
    path = cache_paths(source_key)["words"]
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("v") != TRANSCRIPT_CACHE_VERSION:
            return None
        return [Word.from_dict(d) for d in raw.get("words", [])]
    except Exception:
        return None


def dir_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            continue
    return total


def cache_report() -> dict:
    return {
        "cache_bytes": dir_size(CACHE_DIR),
        "temp_bytes": dir_size(TEMP_DIR),
        "total_bytes": dir_size(CACHE_DIR) + dir_size(TEMP_DIR),
    }


def clear_cache(
    retention: str = "never",
    cap_gb: float = 10.0,
    force: bool = False,
    grace_seconds: int = 3600,
) -> dict:
    """Delete cache and temp files by age, then by size cap.

    Never touches projects, models or your output folder. Files written in the
    last hour are left alone unless `force`, so cleanup can't pull the rug out
    from under a job that is still running.
    """
    ensure_dirs()
    days = RETENTION_CHOICES.get(retention, 0)
    now = time.time()
    removed_bytes = 0
    removed_files = 0

    candidates: list[tuple[float, int, Path]] = []
    for root in (CACHE_DIR, TEMP_DIR):
        for p in root.rglob("*"):
            try:
                if not p.is_file():
                    continue
                st = p.stat()
            except OSError:
                continue
            if not force and now - st.st_mtime < grace_seconds:
                continue
            candidates.append((st.st_mtime, st.st_size, p))

    def drop(path: Path, size: int) -> None:
        nonlocal removed_bytes, removed_files
        try:
            path.unlink()
            removed_bytes += size
            removed_files += 1
        except OSError:
            pass

    survivors: list[tuple[float, int, Path]] = []
    for mtime, size, path in candidates:
        if force or (days and (now - mtime) > days * 86400):
            drop(path, size)
        else:
            survivors.append((mtime, size, path))

    cap_bytes = int(cap_gb * (1024 ** 3))
    survivors.sort(key=lambda row: row[0])        # oldest first
    current = sum(size for _, size, _ in survivors)
    for mtime, size, path in survivors:
        if current <= cap_bytes:
            break
        drop(path, size)
        current -= size

    # Clean up now-empty directories.
    for root in (CACHE_DIR, TEMP_DIR):
        for p in sorted(root.rglob("*"), reverse=True):
            if p.is_dir():
                try:
                    p.rmdir()
                except OSError:
                    pass

    return {
        "removed_files": removed_files,
        "removed_bytes": removed_bytes,
        "remaining": cache_report(),
    }


# ---------------------------------------------------------------------- log ---

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT,
    project_id TEXT,
    title TEXT,
    started_at TEXT,
    finished_at TEXT,
    status TEXT,
    source_duration REAL,
    output_duration REAL,
    removed_seconds REAL,
    cuts INTEGER,
    accepted INTEGER,
    rejected INTEGER,
    model TEXT,
    elapsed REAL,
    error TEXT,
    detail TEXT
);
"""


def _connect() -> sqlite3.Connection:
    ensure_dirs()
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    return conn


def log_job(record: dict) -> None:
    """Append to SQLite (queryable) and JSONL (durable, human-readable)."""
    cols = [
        "id", "kind", "project_id", "title", "started_at", "finished_at",
        "status", "source_duration", "output_duration", "removed_seconds",
        "cuts", "accepted", "rejected", "model", "elapsed", "error", "detail",
    ]
    row = {c: record.get(c) for c in cols}
    if isinstance(row.get("detail"), (dict, list)):
        row["detail"] = json.dumps(row["detail"], separators=(",", ":"))
    try:
        with _connect() as conn:
            conn.execute(
                f"INSERT OR REPLACE INTO jobs ({','.join(cols)}) "
                f"VALUES ({','.join('?' * len(cols))})",
                [row[c] for c in cols],
            )
    except Exception:
        pass
    try:
        ensure_dirs()
        with open(JSONL_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
    except Exception:
        pass


def recent_jobs(limit: int = 50) -> list[dict]:
    try:
        with _connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception:
        return []


def sync_log(sync_dir: str, limit: int = 5000) -> str:
    """Refresh the CSV in a folder the user's cloud drive already syncs.

    This is the deliberate answer to "connect it to Google Sheets or Excel".
    A direct Sheets integration means OAuth, a token to refresh, a consent
    screen and a feature that breaks the moment you are offline — all of which
    fight the two things this app promises. Pointing at a synced folder gets
    the same spreadsheet, opens in either tool, and keeps working on a plane.
    """
    if not sync_dir:
        return ""
    try:
        dst = Path(sync_dir).expanduser()
        dst.mkdir(parents=True, exist_ok=True)
        return str(export_csv(dst / "softcut-log.csv", limit))
    except Exception:
        return ""        # a missing drive must never fail a render


def export_csv(dst: Path, limit: int = 5000) -> Path:
    import csv

    rows = recent_jobs(limit)
    dst.parent.mkdir(parents=True, exist_ok=True)
    fields = list(rows[0].keys()) if rows else ["id", "kind", "status"]
    with open(dst, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return dst
