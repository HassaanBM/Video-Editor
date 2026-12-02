"""Checks GitHub for a newer release. Never downloads or installs anything.

The policy, stated plainly because it is easy to build this wrong:

- **No force upgrades.** This only ever tells you a newer version exists and
  links you to the GitHub release. You decide whether and when to install it.
- **No internet, no problem.** Every network call here has a short timeout
  and a blanket exception guard. If it fails for any reason — offline, a
  firewall, GitHub having a bad day — the app says nothing and keeps running
  on the version it already has. A failed update check is not an error the
  user needs to see.
- **Checked rarely, not on every page load.** The result is cached to disk
  with a timestamp, so a background check at launch (and an explicit "Check
  now") are the only times this reaches the network.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass

from .config import DATA_ROOT

REPO = "HassaanBM/Video-Editor"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_URL = f"https://github.com/{REPO}/releases/latest"

CACHE_FILE = DATA_ROOT / "update-check.json"
BACKGROUND_INTERVAL_S = 6 * 3600     # how often the automatic check re-runs
MANUAL_COOLDOWN_S = 20               # stops a "Check now" button being a lever
TIMEOUT_S = 4.0

_lock = threading.Lock()


@dataclass
class UpdateInfo:
    current: str
    latest: str = ""
    available: bool = False
    url: str = RELEASES_URL
    release_name: str = ""           # the release's title, e.g. "v1.2.0"
    notes: str = ""                  # the release's own body text — what changed
    checked_at: float = 0.0
    error: str = ""                  # shown only on an explicit manual check

    def to_dict(self) -> dict:
        return asdict(self)


def _parse_version(tag: str) -> tuple[int, ...] | None:
    """`v1.2.0` or `1.2.0` -> `(1, 2, 0)`. Anything else -> None.

    A tag this cannot parse is not treated as newer just because the string
    differs — a draft, a pre-release suffix like `1.2.0-beta`, or someone's
    typo should never trigger an update notice on a guess.
    """
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)$", str(tag or "").strip())
    if not m:
        return None
    return tuple(int(g) for g in m.groups())


def is_newer(current: str, latest: str) -> bool:
    a, b = _parse_version(current), _parse_version(latest)
    if a is None or b is None:
        return False
    return b > a


def _load_cache() -> dict:
    try:
        if CACHE_FILE.exists():
            return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _save_cache(info: UpdateInfo) -> None:
    try:
        DATA_ROOT.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(info.to_dict(), indent=1), encoding="utf-8")
    except Exception:
        pass                        # a cache write failing must never crash a check


def _fetch_latest() -> tuple[str, str, str, str]:
    """(tag, release page url, release title, release notes) from GitHub.

    "Release notes" is the release's own body text — what the person who
    published it actually wrote about what changed — not its title. Those
    are two different fields in GitHub's reply (`body` and `name`), and
    mixing them up means showing a child build its own title as if that
    were the notes, with nothing about what actually changed.
    """
    # No identifying details in the User-Agent — GitHub's API requires one,
    # it does not need to say anything about who is asking.
    req = urllib.request.Request(
        API_URL, headers={"User-Agent": "Softcut-UpdateCheck", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    tag = str(data.get("tag_name") or "")
    url = str(data.get("html_url") or RELEASES_URL)
    name = str(data.get("name") or tag)
    notes = str(data.get("body") or "")
    return tag, url, name, notes


def check_now(current: str) -> UpdateInfo:
    """Hits GitHub regardless of the cache. Always returns, never raises."""
    info = UpdateInfo(current=current, checked_at=time.time())
    try:
        tag, url, name, notes = _fetch_latest()
        info.latest = tag
        info.url = url
        info.release_name = name
        info.notes = notes
        info.available = is_newer(current, tag)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            # No releases published yet — not an error, just nothing to find.
            info.error = ""
        else:
            info.error = f"GitHub returned {exc.code}."
    except Exception as exc:
        # Offline, DNS failure, timeout, a malformed reply — all the same
        # outcome from the user's point of view: silently keep running.
        info.error = str(exc)
    with _lock:
        _save_cache(info)
    return info


def cached(current: str) -> UpdateInfo:
    """What the last check found, without touching the network."""
    raw = _load_cache()
    if not raw:
        return UpdateInfo(current=current)
    try:
        info = UpdateInfo(**{k: raw.get(k, getattr(UpdateInfo(current=current), k))
                             for k in UpdateInfo.__dataclass_fields__})
        info.current = current        # always the version actually running now
        # A cached "available" is re-derived against the live version, not
        # trusted verbatim — it survives an in-place upgrade that way.
        info.available = is_newer(current, info.latest) if info.latest else False
        return info
    except Exception:
        return UpdateInfo(current=current)


def background_check(current: str) -> None:
    """Called once at startup. Only reaches the network if the cache is stale."""
    def run():
        info = cached(current)
        if time.time() - info.checked_at < BACKGROUND_INTERVAL_S:
            return
        check_now(current)
    threading.Thread(target=run, daemon=True, name="update-check").start()


# A manual "Check now" click still respects a short cooldown, so a user
# double-clicking the button does not fire two overlapping requests.
_last_manual = 0.0


def manual_check(current: str) -> UpdateInfo:
    global _last_manual
    now = time.time()
    if now - _last_manual < MANUAL_COOLDOWN_S:
        return cached(current)
    _last_manual = now
    return check_now(current)
