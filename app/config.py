"""Paths, settings and hardware detection.

Everything the app writes lives under one data root so retention and
"clear cache" have a single, predictable place to work on.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

APP_NAME = "Softcut"

# True once PyInstaller has bundled this into a standalone exe. Checked in
# exactly the two places that locate bundled, read-only files (the web UI and
# the brand module's default fonts) -- everything the app writes still lives
# under DATA_ROOT in AppData, frozen or not, so packaging never changes where
# your projects, cache or settings are.
FROZEN = bool(getattr(sys, "frozen", False))


def _bundle_root() -> Path:
    """Where this build's own read-only files live.

    PyInstaller sets `sys._MEIPASS` to that location for both onefile (a temp
    extraction directory) and onedir (the folder beside the exe) builds. A
    normal `python -m app.main` run has no such attribute, so this falls back
    to the source checkout, which is what every dev run and `run.bat` expect.
    """
    bundled = getattr(sys, "_MEIPASS", None)
    if bundled:
        return Path(bundled)
    return Path(__file__).resolve().parent.parent


PROJECT_ROOT = _bundle_root()
WEB_DIR = PROJECT_ROOT / "web"


def _data_root() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = str(Path.home() / "Library" / "Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / APP_NAME


DATA_ROOT = _data_root()
MODELS_DIR = DATA_ROOT / "models"
CACHE_DIR = DATA_ROOT / "cache"        # transcripts, envelopes, 16 kHz wavs
TEMP_DIR = DATA_ROOT / "temp"          # ffmpeg scratch, downloads
PROJECTS_DIR = DATA_ROOT / "projects"
LOGS_DIR = DATA_ROOT / "logs"
TOOLS_DIR = DATA_ROOT / "tools"        # ffmpeg, if we had to fetch it
MUSIC_DIR = DATA_ROOT / "music"        # tracks you've added, kept across runs
SETTINGS_FILE = DATA_ROOT / "settings.json"
# API keys live apart from settings so settings can be shared, copied or
# posted in a bug report without leaking anything.
SECRETS_FILE = DATA_ROOT / "secrets.json"

DEFAULT_OUTPUT_DIR = Path.home() / "Videos" / APP_NAME


def ensure_dirs() -> None:
    for d in (
        DATA_ROOT, MODELS_DIR, CACHE_DIR, TEMP_DIR,
        PROJECTS_DIR, LOGS_DIR, TOOLS_DIR, MUSIC_DIR,
    ):
        d.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- hardware ---

def total_ram_gb() -> float:
    """Total physical RAM in GB. Best effort, never raises."""
    try:
        if os.name == "nt":
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
            return round(stat.ullTotalPhys / (1024 ** 3), 1)
        return round(
            os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / (1024 ** 3), 1
        )
    except Exception:
        return 0.0


def cpu_threads() -> int:
    return os.cpu_count() or 2


@dataclass
class Hardware:
    ram_gb: float
    threads: int
    low_resource: bool
    asr_threads: int
    encode_preset: str
    envelope_hop_ms: int
    max_output_height: int

    @property
    def summary(self) -> str:
        mode = "low-resource" if self.low_resource else "normal"
        return f"{self.threads} threads, {self.ram_gb} GB RAM, {mode} mode"


def detect_hardware(force_low: bool | None = None) -> Hardware:
    """Pick processing parameters from what the machine actually has.

    The floor we design for is: no GPU, previous-generation CPU, 8 GB RAM.
    Below ~9 GB or 4 threads we trade accuracy and encode quality for the
    ability to run at all without swapping — swapping, not raw CPU speed, is
    what makes this class of tool unusable on low-end hardware.
    """
    ram = total_ram_gb()
    threads = cpu_threads()
    low = force_low if force_low is not None else (ram and ram < 9.0) or threads <= 4
    low = bool(low)
    return Hardware(
        ram_gb=ram,
        threads=threads,
        low_resource=low,
        # Leave headroom: never take the whole machine, the browser needs it.
        asr_threads=max(1, min(2 if low else 4, max(1, threads - 2))),
        encode_preset="superfast" if low else "veryfast",
        envelope_hop_ms=20 if low else 10,
        max_output_height=1080,
    )


# ---------------------------------------------------------------- settings ---

RETENTION_CHOICES = {
    "daily": 1,
    "3days": 3,
    "weekly": 7,
    "monthly": 30,
    "never": 0,
}


@dataclass
class Settings:
    output_dir: str = str(DEFAULT_OUTPUT_DIR)
    retention: str = "weekly"
    cache_cap_gb: float = 10.0
    model_id: str = "zipformer-small-en"
    ffmpeg_path: str = ""              # blank = autodetect
    force_low_resource: bool | None = None
    host: str = "127.0.0.1"
    port: int = 8777
    open_browser: bool = True

    # Analysis defaults — every one of these is a toggle in the edit screen.
    aggressiveness: str = "balanced"   # light | balanced | tight
    cut_repeats: bool = True
    cut_phrase_repeats: bool = True
    cut_stutters: bool = True
    cut_fillers: bool = True
    filler_words: list[str] = field(default_factory=lambda: [
        "um", "uh", "er", "ah", "mm", "hmm", "erm",
        "you know", "i mean", "sort of", "kind of",
        "like", "actually", "basically", "literally", "right",
    ])
    # Words whose repetition is usually intentional emphasis ("very very
    # good", "no no no"). "so so" is not among them — that one is almost
    # always a false start.
    protected_words: list[str] = field(default_factory=lambda: [
        "very", "no", "yes", "yeah", "really",
    ])
    # On by default: a recording that opens with ten seconds of the speaker
    # reaching for the record button is not a stylistic choice.
    trim_edges: bool = True
    trim_dead_air: bool = False
    pause_threshold_ms: int = 700
    pause_floor_ms: int = 350
    cut_breaths: bool = False
    flag_mumbles: bool = True

    # --- Phase 2: the optional brain -------------------------------------
    # "offline" is the default on purpose. The app is fully usable without a
    # key; the LLM is an accuracy upgrade you opt into, never a dependency.
    llm_provider: str = "offline"      # offline | gemini | claude | ollama
    llm_model: str = ""                # blank = ask the provider what it has
    ollama_url: str = "http://127.0.0.1:11434"

    # --- Phase 2: clip selection -----------------------------------------
    clip_min_s: int = 30
    clip_max_s: int = 180
    clip_target_s: int = 120
    clip_count: int = 4

    # --- Phase 2: captions and reframe ------------------------------------
    caption_enabled: bool = False
    caption_preset: str = "clean"
    caption_size: float = 1.0          # multiplier on the preset size
    caption_uppercase: bool = False
    write_srt: bool = True
    reframe_aspect: str = "original"   # original | 9:16 | 1:1 | 4:5
    reframe_offset: float = 0.0        # -1 (left/top) .. 1 (right/bottom)

    # --- Phase 3: handoff and logging -------------------------------------
    write_timeline: bool = True        # FCPXML + EDL + cut list beside the mp4
    # Point this at a folder your cloud drive already syncs (OneDrive, Google
    # Drive, Dropbox) and the job log lands in your spreadsheet tool with no
    # OAuth, no tokens and nothing that breaks when you are offline.
    log_sync_dir: str = ""

    # --- updates -----------------------------------------------------------
    # Only ever gates the quiet background check at launch. It never gates a
    # click on "Check for updates" — that is a direct request, not an "auto"
    # one, and it never gates installing anything, because nothing here ever
    # installs anything: see app/update.py.
    auto_update_enabled: bool = True

    def save(self) -> None:
        ensure_dirs()
        SETTINGS_FILE.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def load(cls) -> "Settings":
        if SETTINGS_FILE.exists():
            try:
                raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
                known = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
                return cls(**known)
            except Exception:
                pass
        return cls()


# ----------------------------------------------------------------- secrets ---
# Kept in their own file, never in settings, never logged, never returned by
# the API — only ever "set" or "not set".

def load_secrets() -> dict:
    if SECRETS_FILE.exists():
        try:
            return json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_secret(name: str, value: str) -> None:
    ensure_dirs()
    data = load_secrets()
    if value:
        data[name] = value
    else:
        data.pop(name, None)
    SECRETS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        os.chmod(SECRETS_FILE, 0o600)
    except OSError:
        pass        # Windows: the user profile is already per-user


def get_secret(name: str) -> str:
    return str(load_secrets().get(name, "") or "")


def has_secret(name: str) -> bool:
    return bool(get_secret(name))


# Aggressiveness presets shift thresholds; they do not change which rules run.
# Pause handling is deliberately NOT in here — the pause sliders are the single
# authority for dead air, so changing aggressiveness never silently moves them.
AGGRESSIVENESS = {
    "light": {
        "repeat_max_gap_s": 0.35,
        "min_phrase_len": 3,
        "filler_needs_pause": True,
        "clarity_cut": 0.22,
    },
    "balanced": {
        "repeat_max_gap_s": 0.60,
        "min_phrase_len": 2,
        "filler_needs_pause": True,
        "clarity_cut": 0.30,
    },
    "tight": {
        "repeat_max_gap_s": 1.00,
        "min_phrase_len": 2,
        "filler_needs_pause": False,
        "clarity_cut": 0.38,
    },
}


# ------------------------------------------------------------ cut behaviour --
# These numbers are the difference between "edited" and "chopped". See PLAN.md
# section 5 for why each one exists.

PASSAGE_SPLIT_S = 0.60     # a gap this long starts a new passage
SEAM_SEARCH_MS = 120       # how far to hunt for a quiet trough around a cut
XFADE_INTRA_MS = 15        # crossfade inside a sentence
XFADE_SENTENCE_MS = 60     # crossfade across a sentence boundary
SENTENCE_GAP_S = 0.30      # a gap this long reads as a sentence boundary
MIN_KEPT_MS = 140          # shorter surviving slivers get absorbed
MIN_ROOM_TONE_MS = 90      # a cut never produces a zero-length gap
LOUDNESS_TARGET_LUFS = -14
