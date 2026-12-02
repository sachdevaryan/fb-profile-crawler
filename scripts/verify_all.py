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


def _has_output_data() -> bool:
    output_dir = REPO_ROOT / "output"
    if not output_dir.is_dir():
        return False
    for child in output_dir.iterdir():
        if not child.is_dir():
            continue
        if (child / "summary.json").exists() or (child / "posts.jsonl").exists() or (child / "reels.jsonl").exists():
            return True
    return False


def main() -> int:
    console = Console()
    results: list[tuple[str, str, float, int]] = []

    for name, cmd in GATES:
        console.print(f"\n[bold cyan]>>> Running {name}...[/bold cyan]")
        t0 = time.monotonic()
        proc = subprocess.run(cmd, cwd=REPO_ROOT)
        elapsed = time.monotonic() - t0
        status = "PASS" if proc.returncode == 0 else "FAIL"
        results.append((name, status, elapsed, proc.returncode))

    if _has_output_data():
        console.print("\n[bold cyan]>>> Running validate_output...[/bold cyan]")
        t0 = time.monotonic()
        proc = subprocess.run([sys.executable, "scripts/validate_output.py", "output"], cwd=REPO_ROOT)
        elapsed = time.monotonic() - t0
        status = "PASS" if proc.returncode == 0 else "FAIL"
        results.append(("validate_output", status, elapsed, proc.returncode))

        db_exists = (REPO_ROOT / "output" / "checkpoints.sqlite").exists()
        if db_exists:
            console.print("\n[bold cyan]>>> Running check_consistency...[/bold cyan]")
            t0 = time.monotonic()
            proc_cons = subprocess.run([sys.executable, "scripts/check_consistency.py", "output"], cwd=REPO_ROOT)
            elapsed_cons = time.monotonic() - t0
            status_cons = "PASS" if proc_cons.returncode == 0 else "FAIL"
            results.append(("check_consistency", status_cons, elapsed_cons, proc_cons.returncode))
        else:
            console.print("\n[yellow]>>> Skipping check_consistency (no checkpoints.sqlite in output/).[/yellow]")
            results.append(("check_consistency", "SKIP", 0.0, 0))
    else:
        console.print("\n[yellow]>>> Skipping validate_output (no profile data in output/).[/yellow]")
        results.append(("validate_output", "SKIP", 0.0, 0))
        results.append(("check_consistency", "SKIP", 0.0, 0))

    console.print("")
    table = Table(title="Offline Verification Summary")
    table.add_column("Gate", style="cyan")
    table.add_column("Result", justify="center")
    table.add_column("Duration", justify="right")
    table.add_column("Exit Code", justify="right")

    all_passed = True
    for name, status, elapsed, code in results:
        if status == "FAIL":
            all_passed = False
        if status == "PASS":
            badge = "[green]PASS[/green]"
        elif status == "SKIP":
            badge = "[yellow]SKIP[/yellow]"
        else:
            badge = "[red bold]FAIL[/red bold]"
        table.add_row(name, badge, f"{elapsed:.2f}s", str(code))

    console.print(table)
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())

