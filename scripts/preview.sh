#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

if [ -x ".venv/bin/python" ]; then
  PYTHON_BIN=".venv/bin/python"
else
  PYTHON_BIN="${PYTHON:-python3}"
fi

if [ "$(uname -s)" = "Linux" ] && [ -z "${DISPLAY:-}" ]; then
  exec xvfb-run -a -s "-screen 0 1280x900x24" sh "$0" "$@"
fi

PYTHONPATH="$PWD:${PYTHONPATH:-}" exec "$PYTHON_BIN" -m tests.preview "$@"
