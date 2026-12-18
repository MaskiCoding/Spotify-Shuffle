#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

if [ -x ".venv/bin/python" ]; then
  PYTHON_BIN=".venv/bin/python"
else
  PYTHON_BIN="${PYTHON:-python3}"
fi

if [ "$#" -eq 0 ]; then
  set -- src tests
fi

"$PYTHON_BIN" - "$@" <<'PY'
from __future__ import annotations

import sys
import tokenize
from pathlib import Path


def scan_paths(roots: list[str]) -> int:
    found = 0
    for root_name in roots:
        root = Path(root_name)
        files = [root] if root.is_file() else sorted(root.rglob("*.py"))
        for file_path in files:
            with tokenize.open(file_path) as handle:
                for token in tokenize.generate_tokens(handle.readline):
                    if token.type == tokenize.COMMENT:
                        print(f"{file_path}:{token.start[0]}: {token.string}")
                        found = 1
    return found


raise SystemExit(scan_paths(sys.argv[1:]))
PY
