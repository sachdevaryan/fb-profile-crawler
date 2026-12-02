"""Run all offline verification gates in order and print a PASS/FAIL summary table."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from rich.console import Console
from rich.table import Table

REPO_ROOT = Path(__file__).resolve().parent.parent

GATES: tuple[tuple[str, list[str]], ...] = (
    ("pytest", [sys.executable, "-m", "pytest", "-q"]),
    ("mutation_check", [sys.executable, "scripts/mutation_check.py"]),
    ("crosscheck_samples", [sys.executable, "scripts/crosscheck_samples.py"]),
    ("check_repo_safety", [sys.executable, "scripts/check_repo_safety.py"]),
)


def main() -> int:
    console = Console()
    results: list[tuple[str, bool, float, int]] = []

    for name, cmd in GATES:
        console.print(f"\n[bold cyan]>>> Running {name}...[/bold cyan]")
        t0 = time.monotonic()
        proc = subprocess.run(cmd, cwd=REPO_ROOT)
        elapsed = time.monotonic() - t0
        passed = proc.returncode == 0
        results.append((name, passed, elapsed, proc.returncode))

    console.print("")
    table = Table(title="Offline Verification Summary")
    table.add_column("Gate", style="cyan")
    table.add_column("Result", justify="center")
    table.add_column("Duration", justify="right")
    table.add_column("Exit Code", justify="right")

    all_passed = True
    for name, passed, elapsed, code in results:
        if not passed:
            all_passed = False
        badge = "[green]PASS[/green]" if passed else "[red bold]FAIL[/red bold]"
        table.add_row(name, badge, f"{elapsed:.2f}s", str(code))

    console.print(table)
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())

