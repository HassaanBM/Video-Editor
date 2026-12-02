#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PORT=8777

echo
echo "  ==========================================================="
echo "     Softcut  -  local speech cleanup for talking-head video"
echo "  ==========================================================="
echo
echo "  Keep this terminal open while you use the app."
echo "  Press Ctrl+C when you are done."
echo

# Already running? A second copy would fail with an unhelpful
# "address already in use".
if command -v lsof >/dev/null 2>&1 && lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "  ERROR: port $PORT is already in use - Softcut is probably running."
  echo "         Try your browser at http://127.0.0.1:$PORT/"
  echo
  exit 1
fi

if [ ! -x ".venv/bin/python" ]; then
  echo "  Creating virtual environment..."
  python3 -m venv .venv
fi

PY=.venv/bin/python
STAMP=.venv/.deps-ok
CUR=$(shasum -a 256 requirements.txt 2>/dev/null | cut -d' ' -f1 || sha256sum requirements.txt | cut -d' ' -f1)

if [ ! -f "$STAMP" ] || [ "$(cat "$STAMP")" != "$CUR" ]; then
  echo "  Installing dependencies (first run takes a few minutes)..."
  echo
  "$PY" -m pip install --upgrade pip --quiet
  "$PY" -m pip install -r requirements.txt
  echo "$CUR" > "$STAMP"
  "$PY" -m pip freeze > requirements.lock.txt
  echo
  echo "  Dependencies installed. Wrote requirements.lock.txt"
  echo
fi

echo "  Starting Softcut..."
echo

# -u keeps output unbuffered so the address appears the moment it is ready.
set +e
"$PY" -u -m app.main "$@"
CODE=$?
set -e

echo
echo "  -----------------------------------------------------------"
if [ "$CODE" -eq 0 ]; then
  echo "  Softcut has stopped."
else
  echo "  ERROR: Softcut stopped with exit code $CODE."
  echo "         Scroll up - the reason is in the messages above."
fi
echo "  -----------------------------------------------------------"
echo
exit "$CODE"
