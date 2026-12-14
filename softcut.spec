# Softcut — PyInstaller build spec.
#
# Build with:   .venv\Scripts\python.exe -m PyInstaller softcut.spec --noconfirm
# (installer\build.bat does this and the Inno Setup step together.)
#
# Produces a ONEDIR build at dist\Softcut\ rather than a single-file exe.
# Onefile re-extracts the whole bundle — sherpa-onnx, onnxruntime, yt-dlp,
# Pillow, all of it — into a fresh temp folder on *every launch*, which on the
# low-end, no-GPU hardware this app targets is a slow, disk-churning way to
# start a program. Onedir pays that cost once, at install time, and starts
# instantly after that. Inno Setup packages the resulting folder.
#
# What is NOT bundled, on purpose: ffmpeg, and the sherpa-onnx speech model.
# Both are fetched into %LOCALAPPDATA%\Softcut on first launch already — see
# app/setup.py — which keeps the installer small and means those downloads
# stay resumable/replaceable independent of the app build. Bundling them here
# would just be a second, redundant copy.

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

block_cipher = None
ROOT = Path(SPECPATH)
sys.path.insert(0, str(ROOT))
from app.version import __version__ as APP_VERSION  # noqa: E402

datas = [
    (str(ROOT / "web"), "web"),
    (str(ROOT / "assets" / "fonts"), "assets/fonts"),
]

# The brand snapshot `build.bat child` takes before building — present (with
# real content) only for a child build; an ordinary parent build still has
# the folder (committed, for `app.brand`'s own import to resolve) but it's
# just the README above, nothing a parent build needs to ship.
bd = ROOT / "assets" / "brand-defaults"
if bd.exists():
    datas.append((str(bd), "assets/brand-defaults"))
binaries = []
hiddenimports = []

# collect_all pulls in a package's compiled extensions, its own data files,
# and the submodules a plain import misses — both sherpa-onnx (a C++ engine
# behind a thin Python layer, with three DLLs the .pyd depends on) and
# yt-dlp (which imports its ~2000 site extractors dynamically) need this;
# a hidden-import list written by hand would rot the moment either project
# added a file.
for pkg in ("sherpa_onnx", "yt_dlp"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

hiddenimports += [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
    "multipart",
]

a = Analysis(
    ["launcher.py"],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    excludes=[
        # Heavy, never imported by this app — present only as some
        # dependency's optional extra. Excluding them keeps the build from
        # silently growing every time one of those projects adds a new
        # optional integration.
        "torch", "tensorflow", "scipy", "pandas", "matplotlib", "cv2",
        "IPython", "notebook", "pytest",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Softcut",
    # A console window, not windowed: the whole "progress and errors stay
    # visible, nothing silent" promise this app makes depends on a window
    # the user can actually see and read, the same reason run.bat runs in
    # the foreground during development.
    console=True,
    icon=str(ROOT / "installer" / "softcut.ico")
    if (ROOT / "installer" / "softcut.ico").exists() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,          # UPX-compressed onnxruntime.dll has mis-flagged AV
                        # scanners before; not worth the install-time risk.
    name="Softcut",
)

# macOS only: wrap the onedir build as a real, double-clickable Softcut.app.
# Opened from Finder it has no Terminal window (console=True only matters
# when it's started from a shell); everything shows up in the browser, which
# is where progress and errors already live.
if sys.platform == "darwin":
    icns = ROOT / "installer" / "softcut.icns"
    ico = ROOT / "installer" / "softcut.ico"
    # PyInstaller converts a non-.icns icon itself (via Pillow, already a
    # dependency), so the Windows icon works here until a real .icns exists.
    mac_icon = icns if icns.exists() else ico if ico.exists() else None
    app = BUNDLE(
        coll,
        name="Softcut.app",
        icon=str(mac_icon) if mac_icon else None,
        bundle_identifier="com.hassaanbm.softcut",
        info_plist={
            "NSHighResolutionCapable": True,
            "CFBundleShortVersionString": APP_VERSION,
            "CFBundleVersion": APP_VERSION,
            "NSHumanReadableCopyright": "",
        },
    )
