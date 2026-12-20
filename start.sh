#!/bin/bash
# Start MuMoNi Player and open it in the browser.
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo "First run: setting up (a minute or two)..."
  PY=$(command -v python3.12 || command -v python3.13 || command -v python3.11 || echo python3)
  "$PY" -m venv .venv && .venv/bin/pip install -q --upgrade pip && .venv/bin/pip install -q -r requirements.txt || exit 1
fi
command -v ffmpeg >/dev/null || { echo "ffmpeg is required: brew install ffmpeg"; exit 1; }
(sleep 1.5; open "http://127.0.0.1:${PORT:-8765}") &
exec .venv/bin/python server.py "$@"
