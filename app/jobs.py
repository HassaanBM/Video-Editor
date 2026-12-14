"""A single-worker job queue with Server-Sent Events progress.

One job at a time, deliberately. Two parallel ffmpeg encodes on a four-thread
CPU finish later than the same two run back to back, and on an 8 GB machine
they invite swapping. The queue is the efficiency policy, not a limitation.
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from . import store

MAX_REMEMBERED = 60
PUBLISH_INTERVAL = 0.2          # seconds; progress spam costs more than it tells

# These two job kinds already write their own, richer log entry from inside
# app/pipeline.py (cut counts, durations, the works) before they return. Every
# other kind gets a plain one here instead, so a notification always has
# somewhere to point: "every finished job is a row in the log" is the whole
# point of wiring notifications to it, and that was not true before this —
# clip-finding, the AI review pass, a model download, none of them left a
# trace anywhere you could click back to.
_SELF_LOGGED_KINDS = {"analyze", "render"}


@dataclass
class Job:
    id: str
    kind: str
    title: str
    status: str = "queued"       # queued | running | done | error | cancelled
    progress: float = 0.0
    stage: str = ""
    message: str = ""
    result: dict = field(default_factory=dict)
    error: str = ""
    created: float = field(default_factory=time.time)
    started: float = 0.0
    finished: float = 0.0
    cancel_requested: bool = False
    _manager: "JobManager | None" = None
    _last_publish: float = 0.0

    # Stage weighting so the bar reflects wall-clock, not step count.
    _weights: dict = field(default_factory=dict)

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "status": self.status,
            "progress": round(self.progress, 4),
            "stage": self.stage,
            "message": self.message,
            "result": self.result,
            "error": self.error,
            "elapsed": round((self.finished or time.time()) - (self.started or self.created), 2),
        }

    # ------------------------------------------------------------ reporting --
    def set_stages(self, weights: dict[str, float]) -> None:
        total = sum(weights.values()) or 1.0
        self._weights = {k: v / total for k, v in weights.items()}
        self._stage_order = list(weights.keys())

    def stage_progress(self, stage: str, fraction: float, message: str = "") -> None:
        """Report progress within a weighted stage."""
        if not self._weights:
            self.report(fraction, message, stage)
            return
        before = 0.0
        for name in getattr(self, "_stage_order", []):
            if name == stage:
                break
            before += self._weights.get(name, 0.0)
        span = self._weights.get(stage, 0.0)
        self.report(before + span * max(0.0, min(1.0, fraction)), message, stage)

    def report(self, progress: float, message: str = "", stage: str = "") -> None:
        self.progress = max(0.0, min(1.0, progress))
        if message:
            self.message = message
        if stage:
            self.stage = stage
        now = time.time()
        if now - self._last_publish >= PUBLISH_INTERVAL:
            self._last_publish = now
            self.publish()

    def publish(self) -> None:
        if self._manager:
            self._manager.broadcast(self)

    @property
    def cancelled(self) -> bool:
        return self.cancel_requested


class JobManager:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._order: list[str] = []
        self._queue: "queue.Queue[tuple[Job, Callable[[Job], dict]]]" = queue.Queue()
        self._subscribers: set[asyncio.Queue] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()
        self._worker = threading.Thread(target=self._run, name="softcut-worker", daemon=True)
        self._worker.start()

    # ------------------------------------------------------------- plumbing --
    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def broadcast(self, job: Job) -> None:
        if not self._loop or not self._subscribers:
            return
        payload = job.snapshot()

        def deliver() -> None:
            for q in list(self._subscribers):
                try:
                    q.put_nowait(payload)
                except asyncio.QueueFull:
                    pass

        try:
            self._loop.call_soon_threadsafe(deliver)
        except RuntimeError:
            pass

    def close_streams(self) -> None:
        """Ends every open progress stream (a `None` tells it to stop).

        Safe from any thread. Used when quitting: a stream never ends on its
        own, so the server would otherwise sit out its shutdown timeout and
        print a cancelled-task traceback on the way out.
        """
        if not self._loop:
            return

        def deliver() -> None:
            for q in list(self._subscribers):
                try:
                    q.put_nowait(None)
                except asyncio.QueueFull:
                    pass

        try:
            self._loop.call_soon_threadsafe(deliver)
        except RuntimeError:
            pass

    # ----------------------------------------------------------------- api ---
    def submit(self, kind: str, title: str, fn: Callable[[Job], dict]) -> Job:
        job = Job(id=uuid.uuid4().hex[:12], kind=kind, title=title)
        job._manager = self
        with self._lock:
            self._jobs[job.id] = job
            self._order.append(job.id)
            while len(self._order) > MAX_REMEMBERED:
                old = self._order.pop(0)
                self._jobs.pop(old, None)
        self._queue.put((job, fn))
        job.publish()
        return job

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def active(self) -> list[dict]:
        return [
            j.snapshot() for j in self._jobs.values()
            if j.status in {"queued", "running"}
        ]

    def cancel(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if not job or job.status in {"done", "error", "cancelled"}:
            return False
        job.cancel_requested = True
        if job.status == "queued":
            job.status = "cancelled"
            job.finished = time.time()
            job.publish()
        return True

    # -------------------------------------------------------------- worker ---
    def _run(self) -> None:
        while True:
            job, fn = self._queue.get()
            if job.cancel_requested:
                job.status = "cancelled"
                job.finished = time.time()
                job.publish()
                continue
            job.status = "running"
            job.started = time.time()
            job.publish()
            try:
                job.result = fn(job) or {}
                job.status = "cancelled" if job.cancel_requested else "done"
                job.progress = 1.0
                if job.status == "done":
                    job.message = job.message or "Finished"
            except Exception as exc:
                job.status = "cancelled" if job.cancel_requested else "error"
                job.error = str(exc) or exc.__class__.__name__
                job.message = job.error
                try:
                    traceback.print_exc()
                except Exception:
                    # A Windows console in a legacy code page raises on any
                    # non-ASCII character in the message. Losing the traceback
                    # is survivable; losing the worker thread — and with it
                    # every future job — is not.
                    pass
            finally:
                job.finished = time.time()
                if job.kind not in _SELF_LOGGED_KINDS:
                    self._log_generic(job)
                job.publish()

    @staticmethod
    def _log_generic(job: "Job") -> None:
        """A plain log row for a job kind that does not write its own.

        Never allowed to take the worker thread down with it — a logging
        failure is a missing row, not a reason every future job should also
        fail to run.
        """
        try:
            when = job.started or job.created
            store.log_job({
                "id": job.id, "kind": job.kind,
                "project_id": (job.result or {}).get("project_id"),
                "title": job.title,
                "started_at": datetime.fromtimestamp(when).isoformat(timespec="seconds"),
                "finished_at": datetime.fromtimestamp(job.finished).isoformat(timespec="seconds"),
                "status": job.status,
                "source_duration": None, "output_duration": None,
                "removed_seconds": None, "cuts": None,
                "accepted": None, "rejected": None, "model": None,
                "elapsed": round(job.finished - when, 2),
                "error": job.error or None,
                "detail": job.result or {},
            })
        except Exception:
            pass
