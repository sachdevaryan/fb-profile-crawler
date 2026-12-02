"""Install a git pre-push hook running repo safety checks and pytest."""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_ROOT / ".git" / "hooks" / "pre-push"

HOOK_SCRIPT = """#!/bin/sh
set -e

REPO_ROOT="$(git rev-parse --show-toplevel)"
if [ -x "$REPO_ROOT/.venv/Scripts/python.exe" ]; then
    PY="$REPO_ROOT/.venv/Scripts/python.exe"
elif [ -x "$REPO_ROOT/.venv/bin/python" ]; then
    PY="$REPO_ROOT/.venv/bin/python"
else
    PY="python"
fi

echo "[pre-push] Running check_repo_safety.py..."
"$PY" "$REPO_ROOT/scripts/check_repo_safety.py"

echo "[pre-push] Running pytest -q..."
"$PY" -m pytest -q

echo "[pre-push] All checks passed."
"""


def main() -> int:
    if not HOOK_PATH.parent.exists():
        print(f"Git hooks directory not found: {HOOK_PATH.parent}", file=sys.stderr)
        return 1
    HOOK_PATH.write_text(HOOK_SCRIPT, encoding="utf-8", newline="\n")
    try:
        os.chmod(HOOK_PATH, 0o755)
    except OSError:
        pass
    print(f"Installed pre-push hook at {HOOK_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

