"""FastAPI app: routes, range-served media, SSE progress, and the launcher.

Binds to 127.0.0.1 by default. LAN access is a later, opt-in step — exposing a
local tool on a shared network is a decision, not a default.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Iterator

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse,
)
from fastapi.staticfiles import StaticFiles

from . import analyze as rules
from . import (
    brains, brand, captions as caps, drive as drive_mod, edl, ingest, media,
    music, overlays as overlays_mod, pipeline, publish, reframe,
    scheduler as scheduler_mod, setup as setup_mod, store, transcript, update,
)
from . import edition as edition_mod
from .version import __version__ as APP_VERSION
from .config import (
    DATA_ROOT, FROZEN, MUSIC_DIR, Settings, TEMP_DIR, WEB_DIR, detect_hardware,
    ensure_dirs, save_secret,
)
from .jobs import JobManager

manager = JobManager()


def _on_scheduled_found(source: dict, item: object) -> None:
    if isinstance(item, Path):
        label = item.name

        def work(job):
            return pipeline.ingest_and_analyze(job, state.settings, state.hardware, path=item)

    elif isinstance(item, dict):  # a Google Drive file descriptor: {id, name, ...}
        label = item.get("name", item.get("id", "file"))

        def work(job):
            job.report(0.02, f"Downloading {label} from Google Drive…")
            local_path = drive_mod.download_file(
                item["id"], label,
                progress=lambda f, m: job.report(f * 0.2, m),
            )
            return pipeline.ingest_and_analyze(
                job, state.settings, state.hardware, path=local_path
            )

    else:
        label = str(item)

        def work(job):
            return pipeline.ingest_and_analyze(job, state.settings, state.hardware, url=label)

    manager.submit("analyze", f"{label} (scheduled: {source['label']})", work)


scheduler = scheduler_mod.Scheduler(_on_scheduled_found)


class State:
    def __init__(self) -> None:
        self.settings = Settings.load()
        self.hardware = detect_hardware(self.settings.force_low_resource)

    def reload(self) -> None:
        self.hardware = detect_hardware(self.settings.force_low_resource)


state = State()


# ------------------------------------------------------------------ startup ---

@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_dirs()
    manager.set_loop(asyncio.get_running_loop())
    # Retention runs at launch, as promised, and never touches output/models.
    try:
        store.clear_cache(state.settings.retention, state.settings.cache_cap_gb)
    except Exception:
        pass

    # First launch on this computer: fetch the speech model now, in the
    # background, instead of waiting for the user to hit a wall with their
    # first recording. This is the "tools download on first run" promise.
    if setup_mod.locate_model(state.settings.model_id) is None:
        def fetch_model(job):
            found = setup_mod.ensure_model(
                state.settings.model_id,
                progress=lambda f, m: job.report(f, m, "download"),
            )
            return {"model": found.as_dict(), "first_run": True}

        manager.submit("setup_model", "Getting the speech model (one time)", fetch_model)

    # Never blocks startup and never touches the network if a recent check is
    # already cached -- see app/update.py for the full policy (no force
    # upgrades, silent on any failure, including no internet at all). The
    # "automatic" toggle only gates THIS call; a manual "Check now" click
    # always goes through api_update_check below regardless of it.
    if state.settings.auto_update_enabled:
        update.background_check(APP_VERSION)

    scheduler.start()

    yield

    scheduler.stop()


app = FastAPI(title="Softcut", docs_url=None, redoc_url=None, lifespan=lifespan)


if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


def _esc(text: str) -> str:
    """Escape for an HTML attribute. The name and tagline are yours to type,
    and typing a quotation mark into them must not break the page."""
    return (str(text or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _asset_stamp() -> str:
    """A token that changes whenever the stylesheet or the script does.

    Appended to the asset URLs below so the browser cannot serve yesterday's
    JavaScript against today's HTML. Without it, an update to the app leaves
    anyone who still has the page cached with a half-old interface and no way
    to tell — they would have to know to hold shift while reloading, which is
    not a thing a local app should ever ask of anyone.
    """
    newest = 0.0
    for name in ("styles.css", "app.js"):
        try:
            newest = max(newest, (WEB_DIR / name).stat().st_mtime)
        except OSError:
            pass
    return str(int(newest))


def _page(name: str) -> HTMLResponse:
    page = WEB_DIR / name
    if not page.exists():
        return HTMLResponse(f"<h1>web/{name} is missing</h1>", status_code=500)
    html = page.read_text(encoding="utf-8")
    stamp = _asset_stamp()
    html = (html.replace("/static/styles.css", f"/static/styles.css?v={stamp}")
                .replace("/static/app.js", f"/static/app.js?v={stamp}"))

    # The brand head block is injected rather than written into the file,
    # because the name, the tagline and the pictures live in the data folder
    # and can change while the app is running.
    theme = brand.load()
    bv = brand.version()
    title = theme.get("name") or "Softcut"
    tagline = theme.get("tagline") or "Clean up messy speech, softly."
    head = (
        f'<link rel="icon" type="image/png" '
        f'href="/api/brand/asset/favicon.png?v={bv}">\n'
        f'<link rel="apple-touch-icon" '
        f'href="/api/brand/asset/favicon.png?v={bv}">\n'
        f'<meta name="description" content="{_esc(tagline)}">\n'
        f'<meta property="og:type" content="website">\n'
        f'<meta property="og:title" content="{_esc(title)}">\n'
        f'<meta property="og:description" content="{_esc(tagline)}">\n'
        f'<meta property="og:image" content="/api/brand/asset/og.png?v={bv}">\n'
        f'<meta name="twitter:card" content="summary_large_image">\n'
        f'<meta name="theme-color" content="{_esc(theme.get("card_bg", "#0B1729"))}">\n'
    )
    html = html.replace("</head>", head + "</head>", 1)
    # No-store on the HTML itself: it is the one file that has to be fresh,
    # because it carries the stamp that refreshes everything else.
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return _page("index.html")


def _require_parent() -> None:
    """Refuses a request that only the parent build is allowed to make.

    Brand editing and the Design gallery are how the look gets decided, not
    how it is shown — a child build still reads the brand (its favicon, its
    logo, its overlay colours all come from the same `brand.load()` everyone
    else uses) but it never gets to change it. That is the whole point of a
    child following the parent's guardrails.
    """
    if not edition_mod.is_parent():
        raise HTTPException(
            403, "This build follows its publisher's brand and design — "
                 "there is nothing to edit here."
        )


@app.get("/components", response_class=HTMLResponse)
async def components() -> HTMLResponse:
    """Every UI component on one page, rendered by the app's own stylesheet."""
    _require_parent()
    return _page("components.html")


# -------------------------------------------------------------------- state ---

@app.get("/api/state")
async def api_state() -> JSONResponse:
    return JSONResponse({
        "version": APP_VERSION,
        "update": update.cached(APP_VERSION).to_dict(),
        "settings": state.settings.__dict__,
        "hardware": state.hardware.__dict__,
        "health": setup_mod.health(state.settings),
        "projects": store.list_projects(),
        "cache": store.cache_report(),
        "jobs": manager.active(),
        "data_root": str(DATA_ROOT),
        "ai": brains.describe(state.settings),
        "caption_presets": caps.preset_list(),
        "caption_positions": [
            {"name": k, "label": caps.POSITION_LABELS[k]} for k in caps.POSITIONS
        ],
        "overlay_kinds": overlays_mod.kinds(),
        "overlay_zones": overlays_mod.zones(),
        "brand": brand.load(),
        "brand_logo": brand.has_asset("logo"),
        "brand_v": brand.version(),
        "edition": edition_mod.EDITION,
        "is_parent": edition_mod.is_parent(),
        "frozen": FROZEN,
        "reframe_options": reframe.options(),
        "duck_strengths": music.strengths(),
        "music_library": music_library(),
        "accept": {
            "media": ingest.PICKER_ACCEPT,
            "music": music.PICKER_ACCEPT,
        },
    })


def music_library() -> list[dict]:
    try:
        return sorted(
            ({"name": p.name, "path": str(p)} for p in MUSIC_DIR.iterdir()
             if p.is_file() and music.is_supported(p)),
            key=lambda m: m["name"].lower(),
        )
    except OSError:
        return []


@app.post("/api/settings")
async def api_settings(payload: dict) -> JSONResponse:
    changed = []
    for key, value in (payload or {}).items():
        if key in Settings.__dataclass_fields__ and value is not None:
            setattr(state.settings, key, value)
            changed.append(key)
    state.settings.save()
    state.reload()
    return JSONResponse({"ok": True, "changed": changed,
                         "settings": state.settings.__dict__})


@app.get("/api/health")
async def api_health() -> JSONResponse:
    return JSONResponse(setup_mod.health(state.settings))


# -------------------------------------------------------------------- setup ---

def _ps_quote(value: str) -> str:
    """PowerShell single-quoted literal: only `'` needs escaping, as `''`."""
    return "'" + str(value).replace("'", "''") + "'"


@app.post("/api/desktop-shortcut")
async def api_desktop_shortcut() -> JSONResponse:
    """A Start-Menu-free way in: a .lnk on the Desktop pointing at this exe.

    Only makes sense for an installed build — a source checkout has no single
    .exe to point a shortcut at, it's `.venv\\Scripts\\python.exe -m app.main`,
    which is not a thing anyone wants to double-click.

    Built with PowerShell's WScript.Shell COM object rather than a pip
    dependency (pywin32 or winshell) that exists for this one file format and
    nothing else this app needs — every Windows machine already has
    PowerShell, so this adds nothing to the install.
    """
    if not FROZEN:
        raise HTTPException(
            400, "A desktop shortcut needs the installed app, not a source "
                 "checkout — there is no single .exe yet to point it at."
        )
    if os.name != "nt":
        raise HTTPException(400, "Desktop shortcuts are Windows-only for now.")

    exe = Path(sys.executable)
    desktop = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"
    if not desktop.is_dir():
        raise HTTPException(404, f"No Desktop folder found at {desktop}.")
    link = desktop / f"{(brand.load().get('name') or 'Softcut').strip()}.lnk"

    script = (
        "$s = New-Object -ComObject WScript.Shell; "
        f"$sc = $s.CreateShortcut({_ps_quote(str(link))}); "
        f"$sc.TargetPath = {_ps_quote(str(exe))}; "
        f"$sc.WorkingDirectory = {_ps_quote(str(exe.parent))}; "
        f"$sc.IconLocation = {_ps_quote(str(exe) + ',0')}; "
        "$sc.Save()"
    )
    no_window = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            check=True, capture_output=True, timeout=15, creationflags=no_window,
        )
    except Exception as exc:
        detail = getattr(exc, "stderr", b"")
        detail = detail.decode("utf-8", "replace")[:300] if isinstance(detail, bytes) else str(exc)
        raise HTTPException(500, f"Could not create the shortcut: {detail or exc}")
    return JSONResponse({"ok": True, "path": str(link)})


@app.post("/api/update/check")
async def api_update_check() -> JSONResponse:
    info = await asyncio.get_running_loop().run_in_executor(
        None, update.manual_check, APP_VERSION
    )
    return JSONResponse(info.to_dict())


# -------------------------------------------------------- publish (parent) ---

@app.get("/api/publish/status")
async def api_publish_status() -> JSONResponse:
    _require_parent()
    return JSONResponse(publish.describe())


@app.post("/api/publish/token")
async def api_publish_token(payload: dict) -> JSONResponse:
    """Verifies a GitHub token against GitHub itself before saving it.

    Never read back out over the API — the same rule /api/ai/key follows.
    """
    _require_parent()
    token = str((payload or {}).get("token", "")).strip()
    if not token:
        raise HTTPException(400, "Paste a token first.")
    owner_repo = publish.git_status().get("owner_repo", "")
    result = publish.verify_token(token, owner_repo)
    if result.get("ok"):
        publish.set_token(token)
    return JSONResponse(result)


@app.post("/api/publish/build")
async def api_publish_build(payload: dict | None = None) -> JSONResponse:
    _require_parent()
    version = str((payload or {}).get("version", "") or "").strip()

    def work(job):
        return publish.build_child(job, version)

    job = manager.submit("publish_build", f"Build v{version}" if version else "Build",
                         work)
    return JSONResponse({"job_id": job.id})


@app.post("/api/publish/release")
async def api_publish_release(payload: dict) -> JSONResponse:
    _require_parent()
    version = str((payload or {}).get("version", "")).strip()
    notes = str((payload or {}).get("notes", "") or "")
    installer_path = str((payload or {}).get("installer_path", "") or "")
    dry_run = bool((payload or {}).get("dry_run", True))
    if not installer_path:
        raise HTTPException(400, "Build an installer first.")

    def work(job):
        return publish.publish_release(job, version, notes, installer_path,
                                       dry_run=dry_run)

    label = f"Preview publish v{version}" if dry_run else f"Publish v{version}"
    job = manager.submit("publish_release", label, work)
    return JSONResponse({"job_id": job.id})


# ---------------------------------------------------------- scheduled jobs ---

@app.get("/api/schedule")
async def api_schedule_list() -> JSONResponse:
    return JSONResponse({"sources": scheduler_mod.list_sources(),
                         "kinds": sorted(scheduler_mod.KINDS)})


@app.post("/api/schedule")
async def api_schedule_add(payload: dict) -> JSONResponse:
    try:
        source = scheduler_mod.add_source(
            kind=str((payload or {}).get("kind", "watch_folder")),
            path=str((payload or {}).get("path", "")),
            interval_s=int((payload or {}).get("interval_s", 900)),
            label=str((payload or {}).get("label", "")),
        )
    except scheduler_mod.ScheduleError as exc:
        raise HTTPException(400, str(exc))
    return JSONResponse(source)


@app.post("/api/schedule/{source_id}")
async def api_schedule_update(source_id: str, payload: dict) -> JSONResponse:
    try:
        source = scheduler_mod.update_source(source_id, **(payload or {}))
    except scheduler_mod.ScheduleError as exc:
        raise HTTPException(404, str(exc))
    return JSONResponse(source)


@app.post("/api/schedule/{source_id}/delete")
async def api_schedule_delete(source_id: str) -> JSONResponse:
    try:
        scheduler_mod.remove_source(source_id)
    except scheduler_mod.ScheduleError as exc:
        raise HTTPException(404, str(exc))
    return JSONResponse({"ok": True})


@app.post("/api/schedule/{source_id}/check")
async def api_schedule_check(source_id: str) -> JSONResponse:
    try:
        source = await asyncio.get_running_loop().run_in_executor(
            None, scheduler_mod.check_now, source_id, _on_scheduled_found
        )
    except scheduler_mod.ScheduleError as exc:
        raise HTTPException(404, str(exc))
    return JSONResponse(source)


# ------------------------------------------------------------- Google Drive ---

@app.get("/api/drive/status")
async def api_drive_status() -> JSONResponse:
    return JSONResponse(drive_mod.describe())


@app.post("/api/drive/connect")
async def api_drive_connect() -> JSONResponse:
    def work(job):
        return drive_mod.connect(
            progress=lambda m: job.report(0.5, m),
            should_cancel=lambda: job.cancelled,
        )

    job = manager.submit("drive_connect", "Connect Google Drive", work)
    return JSONResponse({"job_id": job.id})


@app.post("/api/drive/disconnect")
async def api_drive_disconnect() -> JSONResponse:
    drive_mod.disconnect()
    return JSONResponse(drive_mod.describe())


@app.post("/api/setup/model")
async def api_setup_model(payload: dict | None = None) -> JSONResponse:
    model_id = (payload or {}).get("model_id") or state.settings.model_id
    if model_id not in setup_mod.MODELS:
        raise HTTPException(400, f"Unknown model: {model_id}")

    def work(job):
        found = setup_mod.download_model(
            model_id, progress=lambda f, m: job.report(f, m, "download")
        )
        return {"model": found.as_dict()}

    job = manager.submit("setup_model", f"Download {model_id}", work)
    return JSONResponse({"job_id": job.id})


@app.post("/api/setup/ffmpeg")
async def api_setup_ffmpeg() -> JSONResponse:
    def work(job):
        path = media.download_ffmpeg(progress=lambda f, m: job.report(f, m, "download"))
        return {"ffmpeg": str(path)}

    job = manager.submit("setup_ffmpeg", "Download ffmpeg", work)
    return JSONResponse({"job_id": job.id})


# ------------------------------------------------------------ AI assistance ---

@app.post("/api/ai/provider")
async def api_ai_provider(payload: dict) -> JSONResponse:
    provider = str((payload or {}).get("provider", "offline"))
    if provider not in brains.PROVIDERS:
        raise HTTPException(400, f"Unknown provider: {provider}")
    state.settings.llm_provider = provider
    if "model" in (payload or {}):
        state.settings.llm_model = str(payload["model"] or "")
    if payload.get("ollama_url"):
        state.settings.ollama_url = str(payload["ollama_url"])
    state.settings.save()
    return JSONResponse(brains.describe(state.settings))


@app.post("/api/ai/key")
async def api_ai_key(payload: dict) -> JSONResponse:
    """Store an API key. The key is never read back out over the API."""
    provider = str((payload or {}).get("provider", ""))
    name = brains.key_name(provider)
    if not name:
        raise HTTPException(400, "That provider does not take a key.")
    save_secret(name, str((payload or {}).get("key", "")).strip())
    return JSONResponse(brains.describe(state.settings))


@app.post("/api/ai/test")
async def api_ai_test(payload: dict | None = None) -> JSONResponse:
    provider = str((payload or {}).get("provider", "") or state.settings.llm_provider)
    model = str((payload or {}).get("model", "") or "")

    def work(job):
        job.report(0.3, "Asking the provider what it offers", "test")
        result = brains.test_connection(state.settings, provider, model)
        if result.get("ok") and result.get("model") and not state.settings.llm_model:
            state.settings.llm_model = result["model"]
            state.settings.save()
        job.report(1.0, "Connected" if result.get("ok") else "Failed", "test")
        return result

    job = manager.submit("ai_test", f"Test {provider}", work)
    return JSONResponse({"job_id": job.id})


# ------------------------------------------------------------------- ingest ---

@app.post("/api/ingest/url")
async def api_ingest_url(payload: dict) -> JSONResponse:
    url = (payload or {}).get("url", "")
    try:
        url = ingest.validate_url(url)
    except ingest.IngestError as exc:
        raise HTTPException(400, str(exc))

    def work(job):
        return pipeline.ingest_and_analyze(job, state.settings, state.hardware, url=url)

    job = manager.submit("analyze", url[:70], work)
    return JSONResponse({"job_id": job.id})


@app.post("/api/ingest/path")
async def api_ingest_path(payload: dict) -> JSONResponse:
    raw = (payload or {}).get("path", "").strip().strip('"')
    path = Path(raw).expanduser()
    if not raw:
        raise HTTPException(400, "Enter a file path.")
    if not path.exists() or not path.is_file():
        raise HTTPException(400, f"No file at: {path}")
    if not ingest.is_supported_media(path):
        raise HTTPException(400, f"Unsupported file type: {path.suffix}")

    def work(job):
        return pipeline.ingest_and_analyze(job, state.settings, state.hardware, path=path)

    job = manager.submit("analyze", path.name, work)
    return JSONResponse({"job_id": job.id})


@app.post("/api/ingest/upload")
async def api_ingest_upload(file: UploadFile = File(...)) -> JSONResponse:
    ensure_dirs()
    dest_dir = TEMP_DIR / "uploads"
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = Path(file.filename or "upload.mp4").name
    dest = dest_dir / f"{int(time.time())}-{name}"
    if not ingest.is_supported_media(dest):
        raise HTTPException(400, f"Unsupported file type: {dest.suffix}")

    with open(dest, "wb") as out:
        while True:
            chunk = await file.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
    await file.close()

    def work(job):
        return pipeline.ingest_and_analyze(job, state.settings, state.hardware, path=dest)

    job = manager.submit("analyze", name, work)
    return JSONResponse({"job_id": job.id, "stored": str(dest)})


# ----------------------------------------------------------------- projects ---

def _project_or_404(project_id: str) -> store.Project:
    project = store.load_project(project_id)
    if not project:
        raise HTTPException(404, "Project not found.")
    return project


def _project_payload(
    project: store.Project,
    overrides: dict | None = None,
    clip_id: str = "",
) -> dict:
    had = len(project.clips)
    clips = project.ensure_clips(state.settings)
    if len(project.clips) != had:
        project.save()

    clip = (project.get_clip(clip_id) if clip_id else None) or clips[0]
    proposals, plan, opts = pipeline.analyze_project(
        project, state.settings, overrides, clip=clip
    )
    probe = project.probe
    return {
        "project": project.summary(),
        "probe": probe,
        "options": opts.to_dict(),
        "clips": [c.to_dict() for c in clips],
        "clip": clip.to_dict(),
        "reframe": reframe.describe(
            str((clip.reframe or {}).get("aspect", "original")),
            int(probe.get("width", 0) or 0),
            int(probe.get("height", 0) or 0),
            float((clip.reframe or {}).get("offset", 0.0)),
            state.hardware.low_resource,
            (clip.reframe or {}).get("keys") or [],
            (clip.reframe or {}).get("also") or [],
        ),
        "manual_edits": project.manual_edits,
        "overlays": project.overlays,
        "music": music.describe(
            music.MusicConfig.from_dict(clip.music), plan.output_duration
        ),
        "llm_note": project.llm_note,
        "proposals": [p.to_dict() for p in proposals],
        "summary": rules.summarize(proposals),
        "plan": plan.to_dict(),
        "words": project.words,
        "media_url": f"/api/project/{project.id}/media",
        "is_proxy": bool(project.proxy_path),
    }


@app.get("/api/projects")
async def api_projects() -> JSONResponse:
    return JSONResponse({"projects": store.list_projects()})


@app.get("/api/project/{project_id}")
async def api_project(project_id: str, clip: str = "") -> JSONResponse:
    project = _project_or_404(project_id)
    try:
        # The project's stored options, same as every other route uses. Leaving
        # them out here meant a project opened with the *default* settings and
        # then jumped to its own saved ones the moment you touched any control
        # — the duration, the cut count and the percentage all changed for no
        # reason you could see.
        return JSONResponse(_project_payload(project, project.options or None, clip))
    except pipeline.PipelineError as exc:
        raise HTTPException(409, str(exc))


@app.post("/api/project/{project_id}/rename")
async def api_project_rename(project_id: str, payload: dict) -> JSONResponse:
    project = _project_or_404(project_id)
    title = str((payload or {}).get("title", "")).strip()[:90]
    if not title:
        raise HTTPException(400, "Enter a title.")
    old_title = project.title
    # A clip still carrying the video's own name (the common case: nobody
    # has renamed it specifically) renames along with it, so the export
    # filename — clip.title or project.title — follows the new name too.
    # A clip someone gave its own name (e.g. "The hook") is left alone.
    for clip in project.clip_objects():
        if clip.title == old_title:
            clip.title = title
            project.put_clip(clip)
    project.title = title
    project.save()
    clip_id = str((payload or {}).get("clip", "") or "")
    return JSONResponse(_project_payload(project, project.options or None, clip_id))


@app.post("/api/project/{project_id}/options")
async def api_project_options(project_id: str, payload: dict) -> JSONResponse:
    project = _project_or_404(project_id)
    overrides = {k: v for k, v in (payload or {}).items() if v is not None}

    # Option changes that belong to the session's defaults are persisted so the
    # next video starts where you left off.
    for key, value in overrides.items():
        if key in Settings.__dataclass_fields__:
            setattr(state.settings, key, value)
    state.settings.save()

    clip_id = str(overrides.pop("clip_id", "") or "")
    project.options = overrides
    project.save()
    try:
        return JSONResponse(_project_payload(project, overrides, clip_id))
    except pipeline.PipelineError as exc:
        raise HTTPException(409, str(exc))


@app.post("/api/project/{project_id}/decisions")
async def api_project_decisions(project_id: str, payload: dict) -> JSONResponse:
    project = _project_or_404(project_id)
    decisions = (payload or {}).get("decisions") or {}
    if (payload or {}).get("replace"):
        project.decisions = {str(k): bool(v) for k, v in decisions.items()}
    else:
        project.decisions.update({str(k): bool(v) for k, v in decisions.items()})
    project.save()
    clip_id = str((payload or {}).get("clip_id", "") or "")
    try:
        return JSONResponse(_project_payload(project, project.options or None, clip_id))
    except pipeline.PipelineError as exc:
        raise HTTPException(409, str(exc))


# --------------------------------------------------------------- transcript ---

@app.post("/api/project/{project_id}/words")
async def api_words_edit(project_id: str, payload: dict) -> JSONResponse:
    """Correct words by index. An empty string removes one."""
    project = _project_or_404(project_id)
    edits = (payload or {}).get("edits") or []
    if not isinstance(edits, list):
        raise HTTPException(400, "edits must be a list.")
    for e in edits:
        if not transcript.is_safe_text(str((e or {}).get("text", ""))):
            raise HTTPException(400, "Corrections must be plain words.")

    words, changed = transcript.apply_edits(project.word_objects, edits)
    if changed:
        project.words = [w.to_dict() for w in words]
        project.words_edited += changed
        project.save()
    clip_id = str((payload or {}).get("clip_id", "") or "")
    try:
        data = _project_payload(project, project.options or None, clip_id)
    except pipeline.PipelineError as exc:
        raise HTTPException(409, str(exc))
    data["changed"] = changed
    return JSONResponse(data)


@app.post("/api/project/{project_id}/words/replace")
async def api_words_replace(project_id: str, payload: dict) -> JSONResponse:
    project = _project_or_404(project_id)
    find = str((payload or {}).get("find", ""))
    repl = str((payload or {}).get("replace", ""))
    match_case = bool((payload or {}).get("match_case"))
    if not find.strip():
        raise HTTPException(400, "Enter the word to find.")
    if not transcript.is_safe_text(repl):
        raise HTTPException(400, "Replacements must be plain words.")

    if (payload or {}).get("preview"):
        return JSONResponse({
            "matches": transcript.find_occurrences(
                project.word_objects, find, match_case
            )
        })

    words, count = transcript.replace_all(
        project.word_objects, find, repl, match_case
    )
    if count:
        project.words = [w.to_dict() for w in words]
        project.words_edited += count
        project.save()
    clip_id = str((payload or {}).get("clip_id", "") or "")
    try:
        data = _project_payload(project, project.options or None, clip_id)
    except pipeline.PipelineError as exc:
        raise HTTPException(409, str(exc))
    data["changed"] = count
    return JSONResponse(data)


# -------------------------------------------------------------------- clips ---

@app.post("/api/project/{project_id}/manual")
async def api_manual_add(project_id: str, payload: dict) -> JSONResponse:
    """Record a cut you made by hand, or a range you want left alone."""
    project = _project_or_404(project_id)
    data = payload or {}
    duration = project.duration or 0.0
    try:
        start = float(data.get("start", 0.0))
        end = float(data.get("end", 0.0))
    except (TypeError, ValueError):
        raise HTTPException(400, "Give a start and an end, in seconds.")
    if duration:
        start = max(0.0, min(start, duration))
        end = max(0.0, min(end, duration))
    if abs(end - start) < 0.05:
        raise HTTPException(400, "That range is too short to cut — drag a little wider.")

    mode = str(data.get("mode", "cut"))
    project.add_manual(start, end, mode)
    project.save()
    clip_id = str(data.get("clip") or "")
    return JSONResponse(_project_payload(project, project.options or None, clip_id))


@app.delete("/api/project/{project_id}/manual/{edit_id}")
async def api_manual_delete(
    project_id: str, edit_id: str, clip: str = ""
) -> JSONResponse:
    project = _project_or_404(project_id)
    if not project.drop_manual(edit_id):
        raise HTTPException(404, "That edit is already gone.")
    project.save()
    return JSONResponse(_project_payload(project, project.options or None, clip))


@app.post("/api/project/{project_id}/manual/clear")
async def api_manual_clear(project_id: str, payload: dict | None = None) -> JSONResponse:
    project = _project_or_404(project_id)
    mode = str((payload or {}).get("mode", ""))
    if mode in ("cut", "keep"):
        project.manual_edits = [
            e for e in project.manual_edits if e.get("mode", "cut") != mode
        ]
    else:
        project.manual_edits = []
    project.save()
    clip_id = str((payload or {}).get("clip") or "")
    return JSONResponse(_project_payload(project, project.options or None, clip_id))


@app.post("/api/project/{project_id}/overlays")
async def api_overlays_set(project_id: str, payload: dict) -> JSONResponse:
    """Replace the whole overlay list.

    Whole-list rather than per-item: an overlay edit is usually a change to
    several at once (renumbering nine cards after deleting the third one), and
    sending the list the browser already holds is both simpler and impossible
    to get half-applied.
    """
    project = _project_or_404(project_id)
    project.overlays = overlays_mod.clean((payload or {}).get("overlays"))
    project.save()
    clip_id = str((payload or {}).get("clip") or "")
    return JSONResponse(_project_payload(project, project.options or None, clip_id))


@app.get("/api/project/{project_id}/overlay/{overlay_id}.png")
async def api_overlay_preview(
    project_id: str, overlay_id: str, w: int = 640, shown: int = 99
):
    """The overlay as a picture, drawn by the same code the render uses.

    The browser shows this over the video rather than imitating the layout in
    CSS. One layout engine means the preview cannot drift from the export,
    which is the whole reason to approve an edit on screen at all.
    """
    project = _project_or_404(project_id)
    found = next((o for o in project.overlays if o.get("id") == overlay_id), None)
    if not found:
        raise HTTPException(404, "Overlay not found.")

    probe = project.probe
    src_w = int(probe.get("width", 1280) or 1280)
    src_h = int(probe.get("height", 720) or 720)
    clip = project.get_clip(str(project.clips[0].get("id"))) if project.clips else None
    aspect = str((clip.reframe or {}).get("aspect", "original")) if clip else "original"
    size = reframe.output_size(aspect, src_w, src_h, state.hardware.low_resource)
    out_w, out_h = size or (src_w, src_h)

    width = max(160, min(1920, int(w)))
    height = max(1, int(round(width * out_h / max(1, out_w))))

    theme = brand.load()
    ov = overlays_mod.Overlay.from_dict(overlays_mod.clean([found])[0])
    drawn = overlays_mod.render(ov, theme, width, height, shown=max(0, int(shown)))

    # Returned as a full transparent frame rather than a tight crop, so the
    # page can stretch it over the video and be done. Putting the placement in
    # a header instead would mean the browser repeating layout maths that
    # already happened here, which is exactly how a preview starts lying.
    frame = overlays_mod.Image.new("RGBA", (width, height), (0, 0, 0, 0))
    frame.alpha_composite(drawn.image, (max(0, drawn.x), max(0, drawn.y)))

    cache = TEMP_DIR / "overlay-preview"
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / f"{project.id}-{overlay_id}-{width}-{shown}.png"
    frame.save(path, "PNG", optimize=True)
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "no-store"})


@app.post("/api/project/{project_id}/overlays/suggest")
async def api_overlays_suggest(project_id: str, payload: dict | None = None) -> JSONResponse:
    project = _project_or_404(project_id)
    use_ai = bool((payload or {}).get("use_ai", True))

    def work(job):
        return pipeline.run_find_questions(job, project, state.settings, use_ai=use_ai)

    job = manager.submit("questions", f"Find the questions in {project.title}", work)
    return JSONResponse({"job_id": job.id})


@app.get("/api/brand")
async def api_brand_get() -> JSONResponse:
    _require_parent()
    return JSONResponse(brand.describe())


@app.post("/api/brand")
async def api_brand(payload: dict) -> JSONResponse:
    _require_parent()
    brand.save(payload or {})
    return JSONResponse(brand.describe())


@app.post("/api/brand/reset")
async def api_brand_reset() -> JSONResponse:
    _require_parent()
    brand.reset()
    return JSONResponse(brand.describe())


@app.get("/api/brand/sample.png")
async def api_brand_sample(w: int = 760):
    _require_parent()
    """A card and a tag in the current colours, drawn by the real code.

    The point of the Brand screen is to see what a colour does to the thing it
    actually affects, which is the overlays — not to a swatch.
    """
    width = max(240, min(1600, int(w)))
    height = int(round(width * 9 / 16))
    theme = brand.load()
    name = theme.get("name") or "Your show"
    tagline = theme.get("tagline") or "What it is about"

    frame = overlays_mod.Image.new("RGBA", (width, height), (0, 0, 0, 0))
    card = overlays_mod.Overlay(
        id="s", kind="card", start=0, end=1,
        fields={"headline": "Is this the look you want?", "index": 2,
                "total": 5, "brand": name, "tagline": tagline},
    )
    frame.alpha_composite(overlays_mod.render(card, theme, width, height).image)
    tag = overlays_mod.Overlay(
        id="t", kind="tag", start=0, end=1, zone="bottom-right",
        fields={"badge": "Q2", "text": "And the tag underneath it"},
    )
    drawn = overlays_mod.render(tag, theme, width, height)
    frame.alpha_composite(drawn.image, (drawn.x, drawn.y))

    out = TEMP_DIR / "brand-sample"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"sample-{width}.png"
    frame.save(path, "PNG", optimize=True)
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "no-store"})


@app.get("/api/brand/asset/{name}.png")
async def api_brand_asset(name: str):
    """Your picture if you set one, otherwise one drawn from your colours.

    Always answering with something is what lets the page link to the tab icon
    and the preview image unconditionally — no broken icon on a fresh install,
    and no placeholder file in the repository to go stale.
    """
    try:
        data, mime = brand.asset_bytes(name)
    except brand.BrandError as exc:
        raise HTTPException(404, str(exc))
    return Response(content=data, media_type=mime,
                    headers={"Cache-Control": "no-store"})


@app.post("/api/brand/asset/{name}")
async def api_brand_asset_upload(name: str, file: UploadFile = File(...)) -> JSONResponse:
    _require_parent()
    try:
        info = brand.save_asset(name, await file.read())
    except brand.BrandError as exc:
        raise HTTPException(400, str(exc))
    return JSONResponse({"saved": info, **brand.describe()})


@app.delete("/api/brand/asset/{name}")
async def api_brand_asset_delete(name: str) -> JSONResponse:
    _require_parent()
    brand.remove_asset(name)
    return JSONResponse(brand.describe())


@app.post("/api/brand/font/{slot}")
async def api_brand_font(slot: str, file: UploadFile = File(...)) -> JSONResponse:
    _require_parent()
    try:
        info = brand.save_font(slot, await file.read(), file.filename or "")
    except brand.BrandError as exc:
        raise HTTPException(400, str(exc))
    return JSONResponse({"saved": info, **brand.describe()})


@app.delete("/api/brand/font/{slot}")
async def api_brand_font_delete(slot: str) -> JSONResponse:
    _require_parent()
    brand.remove_font(slot)
    return JSONResponse(brand.describe())


@app.post("/api/project/{project_id}/clips/suggest")
async def api_clips_suggest(project_id: str, payload: dict | None = None) -> JSONResponse:
    project = _project_or_404(project_id)
    use_ai = bool((payload or {}).get("use_ai", True))

    def work(job):
        return pipeline.run_suggest_clips(job, project, state.settings, use_ai=use_ai)

    job = manager.submit("suggest", f"Find clips in {project.title}", work)
    return JSONResponse({"job_id": job.id})


@app.post("/api/project/{project_id}/clips")
async def api_clip_add(project_id: str, payload: dict) -> JSONResponse:
    project = _project_or_404(project_id)
    duration = project.duration
    start = max(0.0, float((payload or {}).get("start", 0.0)))
    end = min(duration, float((payload or {}).get("end", duration) or duration))
    if end - start < 1.0:
        raise HTTPException(400, "A clip needs to be at least a second long.")
    clip = store.new_clip(
        title=str((payload or {}).get("title") or "New clip"),
        start=start, end=end, source="manual", settings=state.settings,
    )
    project.put_clip(clip)
    project.save()
    return JSONResponse(_project_payload(project, project.options or None, clip.id))


@app.post("/api/project/{project_id}/clip/{clip_id}")
async def api_clip_update(project_id: str, clip_id: str, payload: dict) -> JSONResponse:
    project = _project_or_404(project_id)
    clip = project.get_clip(clip_id)
    if not clip:
        raise HTTPException(404, "Clip not found.")
    data = payload or {}
    duration = project.duration

    if "title" in data:
        clip.title = str(data["title"])[:90]
    if "start" in data or "end" in data:
        start = max(0.0, float(data.get("start", clip.start)))
        end = min(duration, float(data.get("end", clip.end)))
        if end - start < 1.0:
            raise HTTPException(400, "A clip needs to be at least a second long.")
        clip.start, clip.end = round(start, 3), round(end, 3)
    if isinstance(data.get("captions"), dict):
        clip.captions = {**(clip.captions or {}), **data["captions"]}
        # Remember the look for the next clip.
        state.settings.caption_enabled = bool(clip.captions.get("enabled"))
        state.settings.caption_preset = str(clip.captions.get("preset", "clean"))
        state.settings.caption_size = float(clip.captions.get("size", 1.0) or 1.0)
        state.settings.caption_uppercase = bool(clip.captions.get("uppercase"))
        state.settings.save()
    if isinstance(data.get("music"), dict):
        merged = {**(clip.music or {}), **data["music"]}
        clip.music = music.MusicConfig.from_dict(merged).to_dict()
    if isinstance(data.get("reframe"), dict):
        clip.reframe = {**(clip.reframe or {}), **data["reframe"]}
        clip.reframe["keys"] = reframe.clean_keys(clip.reframe.get("keys"))
        clip.reframe["also"] = reframe.clean_also(
            clip.reframe.get("also"), str(clip.reframe.get("aspect", "original")))
        state.settings.reframe_aspect = str(clip.reframe.get("aspect", "original"))
        state.settings.reframe_offset = float(clip.reframe.get("offset", 0.0) or 0.0)
        # Only the shape and the resting offset carry over to the next clip.
        # Keyframes are timed to one performance and mean nothing in another.
        state.settings.save()

    project.put_clip(clip)
    project.save()
    return JSONResponse(_project_payload(project, project.options or None, clip.id))


@app.delete("/api/project/{project_id}/clip/{clip_id}")
async def api_clip_delete(project_id: str, clip_id: str) -> JSONResponse:
    project = _project_or_404(project_id)
    if len(project.clips) <= 1:
        raise HTTPException(400, "A project keeps at least one clip.")
    ok = project.drop_clip(clip_id)
    project.save()
    return JSONResponse({"ok": ok, "clips": project.clips})


@app.post("/api/project/{project_id}/clip/{clip_id}/render")
async def api_clip_render(
    project_id: str, clip_id: str, payload: dict | None = None
) -> JSONResponse:
    project = _project_or_404(project_id)
    clip = project.get_clip(clip_id)
    if not clip:
        raise HTTPException(404, "Clip not found.")
    overrides = project.options or None
    normalize = bool((payload or {}).get("normalize_loudness", True))

    def work(job):
        return pipeline.run_render(
            job, project, state.settings, state.hardware,
            overrides=overrides, normalize_loudness=normalize, clip=clip,
        )

    job = manager.submit("render", clip.title or project.title, work)
    return JSONResponse({"job_id": job.id})


@app.post("/api/project/{project_id}/clip/{clip_id}/export")
async def api_clip_export(project_id: str, clip_id: str) -> JSONResponse:
    """Write the editable timeline without rendering anything.

    Useful when you only want the cuts in Resolve and will grade and export
    there — no reason to spend a minute of CPU on an mp4 you'll discard.
    """
    project = _project_or_404(project_id)
    clip = project.get_clip(clip_id)
    if not clip:
        raise HTTPException(404, "Clip not found.")
    source = Path(project.source_path)
    if not source.exists():
        raise HTTPException(409, "The source file has moved or been deleted.")
    try:
        _props, plan, _opts = pipeline.analyze_project(
            project, state.settings, project.options or None, clip=clip
        )
    except pipeline.PipelineError as exc:
        raise HTTPException(409, str(exc))

    probe = project.probe
    safe = "".join(c for c in (clip.title or project.title)
                   if c.isalnum() or c in " -_").strip()[:50] or "clip"
    out_dir = Path(state.settings.output_dir)
    written = edl.export_all(
        out_dir=out_dir, stem=f"{safe} - timeline", title=clip.title or project.title,
        source=source, kept=plan.kept,
        removals=[{"start": r.start, "end": r.end, "kind": r.kind}
                  for r in plan.removals],
        fps=float(probe.get("fps", 25.0) or 25.0),
        width=int(probe.get("width", 0) or 0),
        height=int(probe.get("height", 0) or 0),
        source_duration=float(probe.get("duration", 0.0) or 0.0),
        has_audio=bool(probe.get("has_audio", True)),
    )
    clip.exports = written
    project.put_clip(clip)
    project.save()
    return JSONResponse({"exports": written, "folder": str(out_dir)})


# -------------------------------------------------------------------- music ---

@app.post("/api/music/upload")
async def api_music_upload(file: UploadFile = File(...)) -> JSONResponse:
    ensure_dirs()
    name = Path(file.filename or "track.mp3").name
    dest = MUSIC_DIR / name
    if not music.is_supported(dest):
        raise HTTPException(400, f"Not an audio file: {dest.suffix}")
    with open(dest, "wb") as out:
        while True:
            chunk = await file.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
    await file.close()
    return JSONResponse({"path": str(dest), "name": name, "library": music_library()})


@app.post("/api/music/path")
async def api_music_path(payload: dict) -> JSONResponse:
    raw = (payload or {}).get("path", "").strip().strip('"')
    path = Path(raw).expanduser()
    if not raw or not path.is_file():
        raise HTTPException(400, f"No file at: {raw}")
    if not music.is_supported(path):
        raise HTTPException(400, f"Not an audio file: {path.suffix}")
    return JSONResponse({"path": str(path), "name": path.name})


@app.post("/api/project/{project_id}/ai-review")
async def api_ai_review(project_id: str) -> JSONResponse:
    project = _project_or_404(project_id)

    def work(job):
        return pipeline.run_ai_review(job, project, state.settings, project.options or None)

    job = manager.submit("ai_review", f"AI review of {project.title}", work)
    return JSONResponse({"job_id": job.id})


@app.delete("/api/project/{project_id}")
async def api_project_delete(project_id: str) -> JSONResponse:
    return JSONResponse({"ok": store.delete_project(project_id)})


# -------------------------------------------------------------------- media ---

def _file_iter(path: Path, start: int, end: int, chunk: int = 1 << 18) -> Iterator[bytes]:
    with open(path, "rb") as fh:
        fh.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            data = fh.read(min(chunk, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data


def _serve_ranged(path: Path, request: Request, fallback_mime: str):
    """Serve a file with byte-range support.

    Media elements ask for ranges rather than reading a file end to end, and a
    server that ignores the header makes seeking in a long recording download
    the whole thing first. Shared by the video and the music track, which have
    exactly the same requirement.
    """
    size = path.stat().st_size
    mime = mimetypes.guess_type(path.name)[0] or fallback_mime
    range_header = request.headers.get("range") or request.headers.get("Range")

    if not range_header:
        return FileResponse(path, media_type=mime, headers={"Accept-Ranges": "bytes"})

    try:
        unit, _, spec = range_header.partition("=")
        if unit.strip().lower() != "bytes":
            raise ValueError
        first, _, last = spec.partition("-")
        start = int(first) if first else 0
        end = int(last) if last else size - 1
    except ValueError:
        raise HTTPException(416, "Bad Range header.")

    start = max(0, min(start, size - 1))
    end = max(start, min(end, size - 1))
    return StreamingResponse(
        _file_iter(path, start, end),
        status_code=206,
        media_type=mime,
        headers={
            "Content-Range": f"bytes {start}-{end}/{size}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(end - start + 1),
        },
    )


@app.get("/api/project/{project_id}/media")
async def api_project_media(project_id: str, request: Request):
    project = _project_or_404(project_id)
    path = project.media_path
    if not path.exists():
        raise HTTPException(404, "The source file has moved or been deleted.")
    return _serve_ranged(path, request, "video/mp4")


@app.get("/api/project/{project_id}/clip/{clip_id}/music")
async def api_clip_music(project_id: str, clip_id: str, request: Request):
    """The track this clip is using, so the preview can actually play it.

    The path is read from the clip, never from the request: this endpoint must
    not become a way to read any file on the machine by asking for it.
    """
    project = _project_or_404(project_id)
    clip = project.get_clip(clip_id)
    if not clip:
        raise HTTPException(404, "Clip not found.")
    cfg = music.MusicConfig.from_dict(clip.music)
    if not cfg.path:
        raise HTTPException(404, "This clip has no music.")
    path = Path(cfg.path)
    if not path.exists():
        raise HTTPException(404, f"The music file has moved: {path.name}")
    return _serve_ranged(path, request, "audio/mpeg")


@app.get("/api/project/{project_id}/thumb")
async def api_project_thumb(project_id: str):
    project = _project_or_404(project_id)
    thumb = store.cache_paths(project.source_key)["thumb"]
    if not thumb.exists():
        raise HTTPException(404, "No thumbnail.")
    return FileResponse(thumb, media_type="image/jpeg")


# --------------------------------------------------------------------- jobs ---

# NOTE: this must stay ABOVE /api/jobs/{job_id}. FastAPI matches routes in
# declaration order, so a parameterised route declared first swallows
# "stream" as a job id and answers 404 — which silently kills every progress
# update and every error message the UI relies on.
@app.get("/api/jobs/stream")
async def api_jobs_stream(request: Request) -> StreamingResponse:
    queue = manager.subscribe()

    async def events():
        try:
            for snap in manager.active():
                yield f"data: {json.dumps(snap)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if payload is None:     # manager.close_streams(): quitting
                    yield "event: quit\ndata: {}\n\n"
                    break
                yield f"data: {json.dumps(payload)}\n\n"
        finally:
            manager.unsubscribe(queue)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/jobs/{job_id}")
async def api_job(job_id: str) -> JSONResponse:
    job = manager.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found.")
    return JSONResponse(job.snapshot())


@app.post("/api/jobs/{job_id}/cancel")
async def api_job_cancel(job_id: str) -> JSONResponse:
    return JSONResponse({"ok": manager.cancel(job_id)})


# ------------------------------------------------------------ housekeeping ---

@app.post("/api/cache/clear")
async def api_cache_clear(payload: dict | None = None) -> JSONResponse:
    force = bool((payload or {}).get("force"))
    result = store.clear_cache(
        state.settings.retention, state.settings.cache_cap_gb, force=force
    )
    return JSONResponse(result)


@app.get("/api/logs")
async def api_logs() -> JSONResponse:
    return JSONResponse({"jobs": store.recent_jobs(100)})


@app.post("/api/logs/export")
async def api_logs_export() -> JSONResponse:
    dst = Path(state.settings.output_dir) / "softcut-log.csv"
    try:
        store.export_csv(dst)
    except Exception as exc:
        raise HTTPException(500, f"Could not write the CSV: {exc}")
    return JSONResponse({"path": str(dst)})


@app.post("/api/reveal")
async def api_reveal(payload: dict) -> JSONResponse:
    raw = (payload or {}).get("path", "")
    path = Path(raw)
    allowed_roots = [Path(state.settings.output_dir).resolve(), DATA_ROOT.resolve()]
    try:
        resolved = path.resolve()
    except OSError:
        raise HTTPException(400, "Bad path.")
    if not any(str(resolved).startswith(str(root)) for root in allowed_roots):
        raise HTTPException(403, "That path is outside the output and data folders.")
    target = resolved if resolved.is_dir() else resolved.parent
    try:
        if os.name == "nt":
            os.startfile(str(target))  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
    except Exception as exc:
        raise HTTPException(500, f"Could not open the folder: {exc}")
    return JSONResponse({"ok": True})


# ------------------------------------------------------------------ launcher --

_server = None
_quit_requested = False


@app.post("/api/quit")
async def api_quit() -> JSONResponse:
    """Closes Softcut from inside the app.

    A Mac build has no console window to close at all, and on Windows the
    console is easy to lose behind other windows — so quitting lives in the
    app itself. Anything still running is cancelled first, the same as its
    own Cancel button, so a render doesn't leave ffmpeg behind.
    """
    global _quit_requested
    _quit_requested = True
    for job in manager.active():
        manager.cancel(job["id"])
    threading.Thread(target=_stop_server_soon, name="softcut-quit", daemon=True).start()
    return JSONResponse({"ok": True})


def _stop_server_soon() -> None:
    # Lets this reply reach the browser first, then gives a cancelled job a
    # few seconds to actually wind down before the server goes away.
    time.sleep(0.4)
    deadline = time.time() + 5
    while manager.active() and time.time() < deadline:
        time.sleep(0.2)
    manager.close_streams()
    time.sleep(0.2)
    if _server is not None:
        _server.should_exit = True
    else:
        os._exit(0)     # started some other way (e.g. `uvicorn app.main:app`)


def _port_busy(host: str, port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host if host not in ("0.0.0.0", "") else "127.0.0.1", port)) == 0


def _hold_window(message: str = "") -> None:
    """Keeps a double-clicked exe's console open until you dismiss it.

    `run.bat` already does this with its own `pause` for a dev run, so this
    only fires for a frozen build launched by the installer's shortcut --
    without it, that console would flash the reason the app stopped and close
    before anyone could read it.
    """
    if not FROZEN:
        return
    if message:
        print(message)
    print()
    try:
        input("   Press Enter to close this window...")
    except (EOFError, KeyboardInterrupt):
        pass


def main() -> None:
    import uvicorn

    # Windows consoles still default to a legacy code page, where printing a
    # filename or an error containing any non-ASCII character raises.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    ensure_dirs()
    settings = state.settings
    url = f"http://{settings.host}:{settings.port}/"

    if _port_busy(settings.host, settings.port):
        _hold_window(
            f"   ERROR: port {settings.port} is already in use -- Softcut is\n"
            f"   probably already running. Try your browser at {url}\n"
            f"   If that is a different program, change \"port\" in:\n"
            f"   {DATA_ROOT / 'settings.json'}"
        )
        sys.exit(1)

    hw = state.hardware
    print(f"   Softcut {APP_VERSION}")
    print(f"   Ready at   {url}")
    print(f"   Machine    {hw.summary}")
    print(f"   Data       {DATA_ROOT}")
    print(f"   Output     {settings.output_dir}")
    print()
    print("   Progress and errors appear in the browser. This window stays")
    print("   quiet unless something goes badly wrong.")
    print()

    if settings.open_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
        print("   Opening your browser...")
        print()

    global _server
    _server = uvicorn.Server(uvicorn.Config(
        app, host=settings.host, port=settings.port,
        log_level="warning", access_log=False,
        # The browser's live-progress stream never closes on its own; without
        # a cap, a graceful shutdown would wait on it forever.
        timeout_graceful_shutdown=3,
    ))
    try:
        _server.run()
    except Exception as exc:
        _hold_window(f"   ERROR: Softcut stopped unexpectedly: {exc}")
        raise

    if _quit_requested:
        # Closed on purpose from the app: let the console window go too,
        # instead of asking for Enter. os._exit so a stray non-daemon thread
        # can't keep a closed app lingering in the background.
        print("   Softcut was closed from the app.")
        sys.stdout.flush()
        os._exit(0)
    _hold_window("   Softcut has stopped. You can close this window.")


if __name__ == "__main__":
    main()
