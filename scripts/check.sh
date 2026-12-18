#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

if [ -d ".venv/bin" ]; then
  PATH="$PWD/.venv/bin:$PATH"
  export PATH
fi

ruff format --check src tests
ruff check src tests
sh scripts/check-comments.sh
if command -v actionlint >/dev/null 2>&1; then
  actionlint
fi
spotify-shuffle --help >/dev/null

if [ "$(uname -s)" = "Linux" ] && [ -z "${DISPLAY:-}" ]; then
  xvfb-run -a pytest
else
  pytest
fi

echo "check ok"
