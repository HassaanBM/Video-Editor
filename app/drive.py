"""Google Drive folder polling, OAuth included.

No google-auth-library dependency — this is three small REST calls, done the
same deliberately-small way the rest of this project talks to GitHub
(app/publish.py) and yt-dlp.

One OAuth client for the whole app, not one per user
-----------------------------------------------------
A general user cannot be expected to create their own Google Cloud project —
that is a developer task. So there is exactly ONE OAuth client here, set up
once by whoever builds Softcut (BUNDLED_CLIENT_ID / BUNDLED_CLIENT_SECRET
below) and shipped inside the app. Every user then only ever clicks
"Connect Google Drive" and signs in with their own Google account — no ID,
no secret, nothing to configure.

For an installed/desktop app, Google's own guidance is that this client
secret is NOT a secret in the usual sense: it identifies the app, not a
user, and cannot by itself grant access to anyone's data (redirect-URI
restriction to a loopback address does that work). That is why it is safe
to bundle it directly in source, the same way `app/version.py` bundles the
app's version number.

To set this up (one time, free, takes a few minutes):
  1. console.cloud.google.com -> create/pick a project -> enable the
     "Google Drive API".
  2. "OAuth consent screen" -> External -> fill in the app name/support
     email -> under "Test users", add the Google account email of every
     person who should be able to use this feature (up to 100, while the
     app stays in "Testing" — no Google review needed for that).
  3. "Credentials" -> "Create credentials" -> "OAuth client ID" -> type
     "Desktop app".
  4. Paste the client ID and secret it gives you into the two constants
     below.

Going from "a list of test users" to "anyone can sign in, no warning
screen" needs Google's app verification process (a privacy policy, a
verified domain, review time) — not needed to just share this with a known
group of people.

The sign-in itself is the standard installed-app / loopback flow (RFC 8252):
open the consent page in the user's own browser, catch the one redirect it
sends back on a throwaway local server, exchange the code for a refresh
token (which IS specific to that one user, and is what actually grants
access — stored per-machine, the same as a GitHub token). Nothing here ever
sees the user's Google password.
"""

from __future__ import annotations

import http.server
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Callable

from . import ingest
from .config import TEMP_DIR, get_secret, has_secret, save_secret

# Paste your own OAuth client's values here before building — see the
# module docstring above for how to get them. Left blank, Google Drive
# stays switched off everywhere in the app rather than erroring.
BUNDLED_CLIENT_ID = ""
BUNDLED_CLIENT_SECRET = ""

TOKEN_URL = "https://oauth2.googleapis.com/token"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
DRIVE_API = "https://www.googleapis.com/drive/v3"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"
USER_AGENT = "Softcut-Drive"

REFRESH_TOKEN_SECRET = "google_refresh_token"

AUTH_TIMEOUT_S = 180.0
_PAGE_SIZE = 100  # see list_folder_files — same bounded-slice reasoning as channel_link


class DriveError(RuntimeError):
    pass


# --------------------------------------------------------------- credentials --

def has_client() -> bool:
    return bool(BUNDLED_CLIENT_ID and BUNDLED_CLIENT_SECRET)


def is_connected() -> bool:
    return has_client() and has_secret(REFRESH_TOKEN_SECRET)


def disconnect() -> None:
    save_secret(REFRESH_TOKEN_SECRET, "")


def describe() -> dict:
    return {"has_client": has_client(), "connected": is_connected()}


# --------------------------------------------------------------------- auth --

class _RedirectHandler(http.server.BaseHTTPRequestHandler):
    """Catches exactly one redirect from Google, then the server is done."""

    def do_GET(self) -> None:
        qs = urllib.parse.urlparse(self.path).query
        params = urllib.parse.parse_qs(qs)
        self.server.auth_code = (params.get("code") or [""])[0]
        self.server.auth_error = (params.get("error") or [""])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        body = ("Connected — you can close this tab and go back to Softcut."
                if self.server.auth_code else
                f"Could not connect: {self.server.auth_error or 'no code returned'}")
        self.wfile.write(
            f"<html><body style='font-family:sans-serif;padding:2em'>{body}</body></html>"
            .encode("utf-8")
        )

    def log_message(self, *args) -> None:  # silence http.server's own stderr logging
        pass


def connect(
    progress: Callable[[str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict:
    """Runs the whole loopback OAuth flow and saves the refresh token.

    Blocking — meant to be run inside a job, the same as a model download,
    with the job's own cancel button wired to `should_cancel`.
    """
    client_id, client_secret = BUNDLED_CLIENT_ID, BUNDLED_CLIENT_SECRET
    if not client_id or not client_secret:
        raise DriveError(
            "Google Drive isn't set up in this build yet — see the "
            "BUNDLED_CLIENT_ID/BUNDLED_CLIENT_SECRET instructions at the "
            "top of app/drive.py."
        )

    httpd = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    httpd.auth_code = ""
    httpd.auth_error = ""
    port = httpd.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/"

    params = {
        "client_id": client_id, "redirect_uri": redirect_uri,
        "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent",
    }
    auth_url = f"{AUTH_URL}?{urllib.parse.urlencode(params)}"
    if progress:
        progress("Opening Google sign-in in your browser…")
    webbrowser.open(auth_url)

    deadline = time.time() + AUTH_TIMEOUT_S
    while time.time() < deadline and not httpd.auth_code and not httpd.auth_error:
        if should_cancel and should_cancel():
            httpd.server_close()
            raise DriveError("Cancelled.")
        httpd.timeout = max(0.5, min(1.0, deadline - time.time()))
        httpd.handle_request()
    httpd.server_close()

    if httpd.auth_error:
        raise DriveError(f"Google refused: {httpd.auth_error}")
    if not httpd.auth_code:
        raise DriveError("Timed out waiting for you to finish signing in.")

    if progress:
        progress("Exchanging that for a token…")
    body = urllib.parse.urlencode({
        "code": httpd.auth_code, "client_id": client_id, "client_secret": client_secret,
        "redirect_uri": redirect_uri, "grant_type": "authorization_code",
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, method="POST",
                                 headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise DriveError(f"Google refused the token exchange: {detail}")

    refresh_token = data.get("refresh_token", "")
    if not refresh_token:
        raise DriveError(
            "Google did not send a refresh token back. If you've connected "
            "before, revoke Softcut's access at "
            "myaccount.google.com/permissions and try again."
        )
    save_secret(REFRESH_TOKEN_SECRET, refresh_token)
    return {"ok": True}


_access_token = ""
_access_token_expiry = 0.0


def _get_access_token() -> str:
    global _access_token, _access_token_expiry
    if _access_token and time.time() < _access_token_expiry - 30:
        return _access_token

    client_id, client_secret = BUNDLED_CLIENT_ID, BUNDLED_CLIENT_SECRET
    refresh_token = get_secret(REFRESH_TOKEN_SECRET)
    if not (client_id and client_secret and refresh_token):
        raise DriveError("Not connected to Google Drive yet.")

    body = urllib.parse.urlencode({
        "client_id": client_id, "client_secret": client_secret,
        "refresh_token": refresh_token, "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, method="POST",
                                 headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise DriveError(f"Could not refresh the Google token: {detail}")

    _access_token = data["access_token"]
    _access_token_expiry = time.time() + int(data.get("expires_in", 3600))
    return _access_token


# -------------------------------------------------------------------- files --

_FOLDER_ID_RE = re.compile(r"(?:folders/|[?&]id=)([a-zA-Z0-9_-]{10,})")


def extract_folder_id(raw: str) -> str:
    raw = (raw or "").strip()
    m = _FOLDER_ID_RE.search(raw)
    if m:
        return m.group(1)
    if re.match(r"^[a-zA-Z0-9_-]{10,}$", raw):
        return raw  # already looks like a bare folder ID
    raise DriveError(f"Could not find a Drive folder ID in: {raw}")


def list_folder_files(folder_id: str) -> list[dict]:
    token = _get_access_token()
    q = urllib.parse.quote(f"'{folder_id}' in parents and trashed = false")
    url = (f"{DRIVE_API}/files?q={q}&fields=files(id,name,mimeType)"
           f"&pageSize={_PAGE_SIZE}&orderBy=createdTime desc")
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}", "User-Agent": USER_AGENT,
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise DriveError(f"Google Drive refused: {detail}")
    return data.get("files", [])


def is_video_file(f: dict) -> bool:
    mime = f.get("mimeType", "")
    if mime.startswith("video/") or mime.startswith("audio/"):
        return True
    return ingest.is_supported_media(Path(f.get("name", "")))


def download_file(
    file_id: str, name: str, progress: Callable[[float, str], None] | None = None
) -> Path:
    token = _get_access_token()
    out_dir = TEMP_DIR / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{file_id}-{Path(name).name}"
    url = f"{DRIVE_API}/files/{file_id}?alt=media"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}", "User-Agent": USER_AGENT,
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            with open(dest, "wb") as out:
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    if progress and total:
                        progress(done / total, f"Downloading — {done / 1048576:.0f} MB")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise DriveError(f"Could not download {name}: {detail}")
    return dest
