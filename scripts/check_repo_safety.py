"""Check tracked/staged git paths and tracked text files for sensitive data leaks."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from rich.console import Console

REPO_ROOT = Path(__file__).resolve().parent.parent

_FORBIDDEN_SUFFIXES = (".db", ".sqlite", ".har")
_SECRET_PATTERNS = (
    "c_" + "user",
    "xs" + "=",
    "fb_" + "dtsg",
    "access_" + "token",
    '"da' + 'tr"',
)


def _git_paths(*args: str) -> list[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line.strip().replace("\\", "/") for line in proc.stdout.splitlines() if line.strip()]


def is_forbidden_path(rel_path: str) -> str | None:
    """Return a violation reason if rel_path is forbidden in git, else None."""
    norm = rel_path.lstrip("./").replace("\\", "/")
    lower = norm.lower()
    name = Path(lower).name

    if lower.startswith("samples/"):
        if lower.endswith(".html"):
            return "HTML sample under samples/ must not be tracked or staged"
        return "samples/ path must not be tracked or staged"
    if lower.startswith(".auth/"):
        return ".auth/ path must not be tracked or staged"
    if lower.startswith("output/") and lower != "output/.gitkeep":
        return "output/ file (other than .gitkeep) must not be tracked or staged"
    if any(lower.endswith(ext) for ext in _FORBIDDEN_SUFFIXES):
        return f"Forbidden artifact extension ({Path(lower).suffix})"
    if name == ".env":
        return ".env file must not be tracked or staged"
    return None


def scan_repo_safety() -> list[str]:
    """Return a list of safety violations across tracked/staged paths and file contents."""
    violations: list[str] = []
    tracked = _git_paths("ls-files")
    staged = _git_paths("diff", "--cached", "--name-only")
    all_paths = sorted(set(tracked) | set(staged))

    for rel_path in all_paths:
        reason = is_forbidden_path(rel_path)
        if reason:
            violations.append(f"PATH: {rel_path} -> {reason}")

    for rel_path in all_paths:
        full_path = REPO_ROOT / rel_path
        if not full_path.is_file():
            continue
        raw_bytes = full_path.read_bytes()
        if b"\x00" in raw_bytes[:4096]:
            continue
        text = raw_bytes.decode("utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), start=1):
            for pat in _SECRET_PATTERNS:
                if pat in line:
                    violations.append(f"CONTENT: {rel_path}:{line_no} matched sensitive pattern")

    return violations


def main() -> int:
    console = Console()
    violations = scan_repo_safety()
    if violations:
        console.print("[red bold]Repository safety check FAILED:[/red bold]")
        for item in violations:
            console.print(f"  - {item}")
        return 1

    console.print("[green]Repository safety check PASSED (0 forbidden paths, 0 token/cookie hits).[/green]")
    return 0


if __name__ == "__main__":
    sys.exit(main())

