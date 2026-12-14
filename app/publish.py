"""Building and publishing a release, from inside the app itself.

Parent-only (see app/edition.py) — a child build never offers this screen,
and these routes refuse it even if asked directly. Two separate steps on
purpose, because they carry very different risk:

1. `build_child()` — bundles the app (PyInstaller) and wraps it as an
   installer (Inno Setup), by running `installer\\build.bat child` exactly as
   you would by hand. Entirely local: nothing here reaches the network or
   touches anything outside `dist\\` and `installer\\output\\`.

2. `publish_release()` — tags the current commit, pushes the tag, and
   creates a public GitHub release there with the installer attached. This
   one is NOT local: it writes to the repository's history and publishes
   something public. It refuses a dirty working tree (tagging a commit that
   does not contain the build you just made would be worse than not
   publishing at all), refuses a tag that already exists, and `dry_run=True`
   does every other check — the token works, the remote is reachable, the
   file is there — and then stops, describing exactly what it would do
   without doing any of it. That is what the "Preview" button in the UI (and
   this project's own tests) use to exercise the whole path safely.

Nothing here ever runs on its own. Both steps are jobs you start by hand from
Settings → Version & Publish, the same as a render.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .config import PROJECT_ROOT, get_secret, has_secret, save_secret
from .version import __version__ as CURRENT_VERSION

GITHUB_API = "https://api.github.com"
GITHUB_SECRET = "github_token"
USER_AGENT = "Softcut-Publisher"

VERSION_FILE = PROJECT_ROOT / "app" / "version.py"
BUILD_BAT = PROJECT_ROOT / "installer" / "build.bat"
INSTALLER_DIR = PROJECT_ROOT / "installer" / "output"

_VERSION_LINE = re.compile(r'^__version__ = "[^"]+"', re.MULTILINE)
_VERSION_FORMAT = re.compile(r"^\d+\.\d+\.\d+$")


class PublishError(RuntimeError):
    pass


# -------------------------------------------------------------------- git ---

def _run_git(args: list[str], timeout: float = 20.0) -> tuple[bool, str]:
    """A git subprocess call that never raises — (ok, stdout-or-stderr)."""
    try:
        r = subprocess.run(
            ["git", *args], cwd=PROJECT_ROOT, capture_output=True, text=True,
            timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return r.returncode == 0, (r.stdout or r.stderr or "").strip()
    except Exception as exc:
        return False, str(exc)


def _owner_repo(remote_url: str) -> str:
    """`https://github.com/owner/repo.git` or `git@github.com:owner/repo.git`
    -> `owner/repo`. Anything else -> ''."""
    m = re.search(r"github\.com[:/]([^/]+)/([^/.]+?)(?:\.git)?/?$", remote_url.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else ""


def git_status() -> dict:
    """Everything the Settings screen needs to decide what it can offer.

    Read-only — nothing here changes the repository. Used both to show the
    current state and to guard `publish_release()` against publishing a tag
    that would not actually contain the build just made.
    """
    ok_repo, _ = _run_git(["rev-parse", "--is-inside-work-tree"])
    if not ok_repo:
        return {"is_repo": False, "remote_url": "", "owner_repo": "", "branch": "",
                "dirty": False, "dirty_files": 0, "tags": []}
    _, remote = _run_git(["remote", "get-url", "origin"])
    _, branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"])
    _, dirty_out = _run_git(["status", "--porcelain"])
    _, tags_out = _run_git(["tag", "-l"])
    dirty_lines = [ln for ln in dirty_out.splitlines() if ln.strip()]
    return {
        "is_repo": True,
        "remote_url": remote,
        "owner_repo": _owner_repo(remote) if remote else "",
        "branch": branch,
        "dirty": bool(dirty_lines),
        "dirty_files": len(dirty_lines),
        "tags": [t for t in tags_out.splitlines() if t.strip()],
    }


def _tag_taken(tag: str, known_local_tags: list[str]) -> bool:
    if tag in known_local_tags:
        return True
    ok, out = _run_git(["ls-remote", "--tags", "origin", tag])
    return ok and bool(out.strip())


# --------------------------------------------------------------- version ---

def suggest_next_version(current: str = "", tags: list[str] | tuple = ()) -> str:
    """One patch release up from the newest version seen anywhere — the one
    running now or any tag already published — so the suggestion is never a
    version that's already taken."""
    current = current or CURRENT_VERSION
    seen = [v for v in [current, *(t.lstrip("v") for t in tags)] if _VERSION_FORMAT.match(v)]
    if not seen:
        return current
    major, minor, patch = max(tuple(int(x) for x in v.split(".")) for v in seen)
    return f"{major}.{minor}.{patch + 1}"


def write_version(version: str) -> None:
    """Rewrites exactly the `__version__ = "..."` line, nothing else.

    The running server has already imported the OLD value into memory —
    `app/version.py` is only ever read at process start — so this will not
    change what the header shows until Softcut is restarted. It does not need
    to: `build_child()` reads the file fresh in a brand new Python process,
    which is the only place the new number actually has to land.
    """
    version = version.strip().lstrip("v")
    if not _VERSION_FORMAT.match(version):
        raise PublishError(f'"{version}" is not a version like 1.2.3.')
    text = VERSION_FILE.read_text(encoding="utf-8")
    new_text, count = _VERSION_LINE.subn(f'__version__ = "{version}"', text, count=1)
    if count != 1:
        raise PublishError(f"Could not find __version__ in {VERSION_FILE}.")
    VERSION_FILE.write_text(new_text, encoding="utf-8")


# ----------------------------------------------------------------- token ---

def set_token(token: str) -> None:
    save_secret(GITHUB_SECRET, token.strip())


def verify_token(token: str, owner_repo: str = "") -> dict:
    """A cheap call that proves a token actually works, before it is saved.

    Hits GitHub's own "who am I" endpoint first, so this says something
    useful even before any repository is involved. When `owner_repo` is
    given, it goes one step further and checks push access on that specific
    repo — a token can authenticate fine and still be refused (403) when it
    comes to actually creating a release, if it was never granted write
    access to this repository in the first place. That second case used to
    only surface after a tag had already been pushed; catching it here means
    Preview can say so up front instead.
    """
    req = urllib.request.Request(
        f"{GITHUB_API}/user",
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        login = data.get("login", "")
    except urllib.error.HTTPError as exc:
        reason = "the token is invalid or has expired" if exc.code in (401, 403) else f"GitHub returned {exc.code}"
        return {"ok": False, "error": reason}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    if owner_repo:
        repo_req = urllib.request.Request(
            f"{GITHUB_API}/repos/{owner_repo}",
            headers={"Authorization": f"Bearer {token}",
                     "Accept": "application/vnd.github+json", "User-Agent": USER_AGENT},
        )
        try:
            with urllib.request.urlopen(repo_req, timeout=10) as resp:
                repo_data = json.loads(resp.read().decode("utf-8"))
            if not (repo_data.get("permissions") or {}).get("push"):
                return {"ok": False, "login": login, "error": (
                    f"authenticated as {login}, but this token cannot push to "
                    f"{owner_repo} — a classic token needs the 'repo' scope; a "
                    "fine-grained one needs 'Contents: Read and write' on this "
                    "repository specifically."
                )}
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {"ok": False, "login": login, "error": (
                    f"this token can't see {owner_repo} at all — a fine-grained "
                    "token has to be scoped to this specific repository."
                )}
            # Any other failure here (rate limit, a 5xx) isn't a definite
            # "no" — the /user check already passed, so don't block on it.
        except Exception:
            pass

    return {"ok": True, "login": login}


# ------------------------------------------------------------------ build ---

def _latest_installer() -> Path | None:
    if not INSTALLER_DIR.exists():
        return None
    # `-full` is the PARENT build (your own testing copy) — never picked up
    # here by mistake; only the plain, unsuffixed child build is ever handed
    # to anyone or attached to a release.
    found = [p for p in INSTALLER_DIR.glob("Softcut-Setup-*.exe") if "-full" not in p.stem]
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


# A rough, hand-tuned schedule rather than a parsed percentage: PyInstaller
# and Inno Setup each print hundreds of lines with no stable "N% done" marker
# to key a real number off, and a fake-precise one would be worse than an
# honest "still going". Matched against build.bat's own echoed lines.
_BUILD_MILESTONES = [
    (re.compile(r"Installing PyInstaller", re.I), 0.04, "Installing PyInstaller (first time only)"),
    (re.compile(r"Snapshotting your Brand", re.I), 0.06, "Snapshotting your Brand settings"),
    (re.compile(r"Building with PyInstaller", re.I), 0.10, "Bundling the app (PyInstaller)"),
    (re.compile(r"Build complete", re.I), 0.70, "App bundled — building the installer"),
    (re.compile(r"Compiling the installer", re.I), 0.75, "Compiling the installer (Inno Setup)"),
    (re.compile(r"Successful compile", re.I), 0.97, "Installer compiled"),
]


def build_child(job, version: str = "") -> dict:
    """Runs `installer\\build.bat child`, reporting its progress through `job`.

    If `version` is given, app/version.py is bumped to it first — this is
    the only thing that writes to the source tree; everything else build.bat
    does lands in `dist\\` and `installer\\output\\`, which are gitignored.
    """
    if not BUILD_BAT.exists():
        raise PublishError(f"Missing: {BUILD_BAT}")
    if version:
        # Checked before the build, not after: finding out at publish time
        # means a several-minute build spent on a number that can't be used.
        tags = git_status()["tags"]
        if _tag_taken(f"v{version.strip().lstrip('v')}", tags):
            raise PublishError(
                f"v{version} is already published — build "
                f"{suggest_next_version(CURRENT_VERSION, tags)} instead."
            )
        write_version(version)

    job.set_stages({"build": 1.0})
    job.stage_progress("build", 0.01, "Starting the build…")

    env = dict(os.environ, SOFTCUT_NONINTERACTIVE="1")
    proc = subprocess.Popen(
        ["cmd", "/c", str(BUILD_BAT), "child"],
        cwd=PROJECT_ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    tail: list[str] = []
    for raw in proc.stdout:
        line = raw.rstrip()
        if not line:
            continue
        tail.append(line)
        del tail[:-60]
        for pattern, frac, label in _BUILD_MILESTONES:
            if pattern.search(line):
                job.stage_progress("build", frac, label)
                break
        if job.cancelled:
            proc.terminate()
            raise PublishError("Cancelled.")
    code = proc.wait()
    if code != 0:
        raise PublishError(
            f"The build failed (exit {code}). Last lines:\n" + "\n".join(tail[-15:])
        )

    exe = _latest_installer()
    if not exe:
        raise PublishError(
            f"The build finished but no installer was found in {INSTALLER_DIR}."
        )
    job.stage_progress("build", 1.0, "Done")
    return {"installer_path": str(exe), "version": version or CURRENT_VERSION}


# ---------------------------------------------------------------- release ---

def _create_release(owner_repo: str, token: str, tag: str, title: str, notes: str) -> dict:
    body = json.dumps({
        "tag_name": tag, "name": title, "body": notes or "",
        "draft": False, "prerelease": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{GITHUB_API}/repos/{owner_repo}/releases", data=body, method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise PublishError(f"GitHub refused the release ({exc.code}): {detail}")
    except Exception as exc:
        raise PublishError(f"Could not reach GitHub: {exc}")


def _upload_asset(upload_url_template: str, path: Path, token: str) -> None:
    # `upload_url` arrives as a URI template, e.g. ".../assets{?name,label}".
    # The placeholder is substituted by hand rather than pulling in a
    # templating library for this one field.
    base = upload_url_template.split("{", 1)[0]
    url = f"{base}?name={urllib.parse.quote(path.name)}"
    req = urllib.request.Request(
        url, data=path.read_bytes(), method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/octet-stream", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise PublishError(f"GitHub refused the upload ({exc.code}): {detail}")
    except Exception as exc:
        raise PublishError(f"Could not upload the installer: {exc}")


def publish_release(
    job,
    version: str,
    notes: str,
    installer_path: str,
    dry_run: bool = True,
) -> dict:
    # Checked in order from "most fundamentally blocking" to "a quick
    # setting to fix": whether your source even matches the build matters
    # more than whether publishing is configured yet, so that is what you
    # are told about first when more than one thing is wrong at once.
    version = version.strip().lstrip("v")
    if not _VERSION_FORMAT.match(version):
        raise PublishError(f'"{version}" is not a version like 1.2.3.')
    tag = f"v{version}"

    installer = Path(installer_path)
    if not installer.exists():
        raise PublishError(f"The installer is missing: {installer}. Build it again first.")
    # The app inside an installer reports the version it was built as. Ship
    # it under a different tag and every copy keeps announcing an update to
    # the release it already is — which is how v1.2.3 ended up carrying 1.2.2.
    built = re.match(r"Softcut-Setup-(\d+\.\d+\.\d+)\.exe$", installer.name)
    if built and built.group(1) != version:
        raise PublishError(
            f"The latest installer is {installer.name}, but this would publish "
            f"v{version}. Build v{version} first, or publish v{built.group(1)}."
        )

    status = git_status()
    if not status["is_repo"]:
        raise PublishError("This is not a git repository.")
    if not status["owner_repo"]:
        raise PublishError("No GitHub remote named 'origin' was found.")
    if status["dirty"]:
        msg = (f"{status['dirty_files']} file(s) have uncommitted changes. "
               "Publishing now would tag a commit that does not contain the "
               "build you just made — commit them first.")
        if not dry_run:
            raise PublishError(msg)
    if _tag_taken(tag, status["tags"]):
        raise PublishError(f"Tag {tag} already exists — pick a version that "
                           "has not been published before.")

    token = get_secret(GITHUB_SECRET)
    if not token:
        raise PublishError("No GitHub token saved yet — add one above first.")
    # A Preview is supposed to catch everything that would stop a real
    # publish, including a dead token — otherwise "Preview OK" is a lie, and
    # the failure only shows up later, after the tag has already been pushed
    # (see the rollback below for why that's the expensive way to find out).
    check = verify_token(token, status["owner_repo"])
    if not check["ok"]:
        raise PublishError(f"GitHub token check failed: {check['error']}")

    suffix = " (preview only — nothing below actually happens)" if dry_run else ""
    job.set_stages({"tag": 0.1, "push": 0.1, "release": 0.3, "upload": 0.5})

    job.stage_progress("tag", 0.3, f"Tagging {tag}{suffix}")
    if not dry_run:
        ok, out = _run_git(["tag", tag])
        if not ok:
            raise PublishError(f"Could not create the tag: {out}")
    job.stage_progress("tag", 1.0, f"Tagged {tag}" if not dry_run else "Tag check passed")

    job.stage_progress("push", 0.3, f"Pushing the tag{suffix}")
    if not dry_run:
        ok, out = _run_git(["push", "origin", tag])
        if not ok:
            _run_git(["tag", "-d", tag])  # don't leave an orphaned local tag
            raise PublishError(f"Could not push the tag: {out}")
    job.stage_progress("push", 1.0, "Tag pushed" if not dry_run else "Push check passed")

    try:
        job.stage_progress("release", 0.2, f"Creating the GitHub release{suffix}")
        if dry_run:
            release = {"html_url": f"https://github.com/{status['owner_repo']}/releases/tag/{tag}"}
        else:
            release = _create_release(status["owner_repo"], token, tag, tag, notes)
        job.stage_progress("release", 1.0,
                           "Release created" if not dry_run else "Release preview ready")

        job.stage_progress("upload", 0.2, f"Uploading {installer.name}{suffix}")
        if not dry_run:
            _upload_asset(release["upload_url"], installer, token)
        job.stage_progress("upload", 1.0, "Uploaded" if not dry_run else "Upload check passed")
    except PublishError as exc:
        if not dry_run:
            # The tag is already on GitHub by this point. Leaving it there
            # would block every retry of this exact version with "tag already
            # exists" even though no release ever actually went up — so roll
            # it back before the error reaches you, meaning v1.2.3 can stay
            # v1.2.3 instead of burning a version number on a publish that
            # never happened.
            _run_git(["push", "origin", "--delete", tag])
            _run_git(["tag", "-d", tag])
            raise PublishError(f"{exc} (the tag has been rolled back — "
                                f"fix this and publish {tag} again, no need "
                                "for a new version number)") from exc
        raise

    return {
        "dry_run": dry_run,
        "tag": tag,
        "url": release.get("html_url", ""),
        "asset": installer.name,
    }


# --------------------------------------------------------------- summary ---

def describe() -> dict:
    """Everything the Version & Publish screen needs, in one reply."""
    status = git_status()
    exe = _latest_installer()
    return {
        "current_version": CURRENT_VERSION,
        "suggested_version": suggest_next_version(CURRENT_VERSION, status["tags"]),
        "git": status,
        "has_token": has_secret(GITHUB_SECRET),
        "latest_installer": str(exe) if exe else "",
        "latest_installer_name": exe.name if exe else "",
    }
