#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

PYTHON_BIN="${PYTHON:-python3}"

if [ ! -d ".venv" ]; then
  "$PYTHON_BIN" -m venv .venv
fi

.venv/bin/python -m pip install --disable-pip-version-check -c constraints.txt -e ".[dev]"
echo "setup ok: .venv ready"
