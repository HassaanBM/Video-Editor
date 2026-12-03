#!/usr/bin/env bash
# Softcut — macOS child build, run by .github/workflows/build-mac.yml on a
# macos-latest runner. Not meant to be run by hand on your own Mac too, but
# nothing stops you — it only ever touches this checkout and dist/.
#
# Unlike installer\build.bat on Windows, there is no Brand snapshot step
# here: a CI runner has no %LOCALAPPDATA%\Softcut to read, so this always
# ships whatever assets/brand-defaults/ is already committed in the repo at
# the tag being built. If you want a Mac child build to carry your real
# Brand look, commit assets/brand-defaults/ yourself before publishing —
# see app/brand.py for what that folder holds.
set -euo pipefail
cd "$(dirname "$0")/.."

echo "=========================================================="
echo " Softcut — building the macOS child app"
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
if [ ! -d "$APP_PATH" ]; then
    echo "ERROR: PyInstaller did not produce $APP_PATH" >&2
    exit 1
fi

VERSION="$(python3 -c 'from app.version import __version__; print(__version__)')"
mkdir -p installer/output
OUT_ZIP="installer/output/Softcut-Setup-${VERSION}-mac.zip"

echo "Zipping $APP_PATH -> $OUT_ZIP"
# ditto (not zip) preserves the .app bundle's resource forks/metadata
# correctly, which plain zip on macOS does not always do cleanly.
ditto -c -k --sequesterRsrc --keepParent "$APP_PATH" "$OUT_ZIP"

echo "-----------------------------------------------------------"
echo "Done: $OUT_ZIP"
echo "No code signing or notarization: whoever opens this will see"
echo "macOS's \"unidentified developer\" warning the first time and"
echo "needs to right-click the app -> Open (or allow it under"
echo "System Settings -> Privacy & Security) once."
echo "-----------------------------------------------------------"
