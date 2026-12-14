#!/usr/bin/env bash
# Softcut — macOS child build, run by .github/workflows/build-mac.yml on a
# GitHub-hosted Mac runner (once on Apple Silicon, once on Intel). Not meant
# to be run by hand on your own Mac too, but nothing stops you — it only ever
# touches this checkout, dist/ and installer/output/.
#
# Unlike installer\build.bat on Windows, there is no Brand snapshot step
# here: a CI runner has no %LOCALAPPDATA%\Softcut to read, so this always
# ships whatever assets/brand-defaults/ is already committed in the repo at
# the tag being built. If you want a Mac child build to carry your real
# Brand look, commit assets/brand-defaults/ yourself before publishing —
# see app/brand.py for what that folder holds.
set -euo pipefail
cd "$(dirname "$0")/.."

# PyInstaller builds for the chip of the Mac it runs on, and an Apple Silicon
# build will not open on an Intel Mac (or the other way round) — so the zip
# says which one it is, in words a non-developer can match to "About This Mac".
case "$(uname -m)" in
    arm64)  ARCH_LABEL="apple-silicon" ;;
    x86_64) ARCH_LABEL="intel" ;;
    *)      echo "ERROR: unexpected Mac architecture $(uname -m)" >&2; exit 1 ;;
esac

echo "=========================================================="
echo " Softcut — building the macOS child app ($ARCH_LABEL)"
echo "=========================================================="

python3 -m venv .venv-mac
source .venv-mac/bin/activate
pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt pyinstaller pyinstaller-hooks-contrib

echo "Switching app/edition.py to child..."
python3 installer/set_edition.py child
trap 'python3 installer/set_edition.py parent >/dev/null; echo "app/edition.py restored to parent."' EXIT

echo "Building with PyInstaller..."
pyinstaller softcut.spec --noconfirm

APP_PATH="dist/Softcut.app"
EXE_PATH="$APP_PATH/Contents/MacOS/Softcut"
if [ ! -d "$APP_PATH" ] || [ ! -f "$EXE_PATH" ]; then
    echo "ERROR: PyInstaller did not produce $EXE_PATH" >&2
    exit 1
fi

echo "Executable architecture: $(lipo -archs "$EXE_PATH")"
chmod +x "$EXE_PATH"

# Apple Silicon refuses to run any binary without at least an ad-hoc
# signature, and a bundle whose files changed after signing counts as
# unsigned. Re-sign the whole bundle last, after everything above, so the
# signature matches exactly what ships. Ad-hoc ("-") needs no Apple
# Developer account; it just won't get past Gatekeeper's first-launch
# warning on its own — see the instructions file below.
codesign --force --deep --sign - "$APP_PATH"
codesign --verify --deep --strict "$APP_PATH"
echo "Signature verified (ad-hoc)."

VERSION="$(python3 -c 'from app.version import __version__; print(__version__)')"
mkdir -p installer/output
OUT_ZIP="installer/output/Softcut-Setup-${VERSION}-mac-${ARCH_LABEL}.zip"

STAGE="dist/mac-zip"
rm -rf "$STAGE"
mkdir -p "$STAGE"
ditto "$APP_PATH" "$STAGE/Softcut.app"
cat > "$STAGE/How to open Softcut on a Mac.txt" <<'EOF'
How to open Softcut on a Mac
============================

1. Drag Softcut.app into your Applications folder.

2. Double-click it. macOS will say it can't verify the app — click Done.
   (Softcut isn't signed with a paid Apple Developer ID, so macOS asks
   you to approve it once by hand.)

3. Open System Settings -> Privacy & Security, scroll down, and click
   "Open Anyway" next to the message about Softcut. Confirm once more.

4. Softcut opens in your web browser. From now on it opens normally.

Softcut also needs ffmpeg. If it asks for it, install Homebrew
(https://brew.sh) and then run this in Terminal:

    brew install ffmpeg
EOF

echo "Zipping $STAGE -> $OUT_ZIP"
# ditto (not zip): keeps the bundle's permissions, symlinks and signature
# intact — plain zip can silently drop the executable bit, which is one way
# macOS ends up refusing an app with "can't be opened (-10661)".
ditto -c -k --sequesterRsrc "$STAGE" "$OUT_ZIP"

echo "-----------------------------------------------------------"
echo "Done: $OUT_ZIP"
echo "-----------------------------------------------------------"
