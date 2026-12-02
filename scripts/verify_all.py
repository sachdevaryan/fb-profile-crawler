"""Run all offline verification gates in order and print a PASS/FAIL summary table."""

from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path

from rich.console import Console
from rich.table import Table

REPO_ROOT = Path(__file__).resolve().parent.parent

GATES: tuple[tuple[str, list[str]], ...] = (
    ("pytest", [sys.executable, "-m", "pytest", "-rs", "-q"]),
    ("mutation_check", [sys.executable, "scripts/mutation_check.py"]),
    ("crosscheck_samples", [sys.executable, "scripts/crosscheck_samples.py"]),
    ("check_repo_safety", [sys.executable, "scripts/check_repo_safety.py"]),
)


def pytest_output_has_disallowed_skip_or_async(output: str, returncode: int) -> str | None:
    """Return a failure reason if pytest exited non-zero, skipped any test, or warned on async def."""
    if returncode != 0:
        return f"pytest exited with code {returncode}"
    if "async def functions are not natively supported" in output:
        return "pytest reported unsupported async def warning"
    if re.search(r"\b\d+\s+skipped\b", output, re.IGNORECASE) or re.search(r"^SKIPPED\b", output, re.MULTILINE):
        return "pytest skipped one or more tests (skips are forbidden)"
    return None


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


def _has_media_mp4s() -> bool:
    output_dir = REPO_ROOT / "output"
    if not output_dir.is_dir():
        return False
    return any(output_dir.rglob("*.mp4"))


def main() -> int:
    console = Console()
    results: list[tuple[str, str, float, int]] = []

    for name, cmd in GATES:
        console.print(f"\n[bold cyan]>>> Running {name}...[/bold cyan]")
        t0 = time.monotonic()
        if name == "pytest":
            proc = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True)
            combined = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
            if combined:
                print(combined)
            skip_err = pytest_output_has_disallowed_skip_or_async(combined, proc.returncode)
            elapsed = time.monotonic() - t0
            if skip_err:
                console.print(f"[red bold]pytest gate rejected: {skip_err}[/red bold]")
                results.append((name, "FAIL", elapsed, proc.returncode or 1))
            else:
                results.append((name, "PASS", elapsed, proc.returncode))
        else:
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

    if _has_media_mp4s():
        console.print("\n[bold cyan]>>> Running check_media...[/bold cyan]")
        t0 = time.monotonic()
        proc_media = subprocess.run([sys.executable, "scripts/check_media.py", "output"], cwd=REPO_ROOT)
        elapsed_media = time.monotonic() - t0
        status_media = "PASS" if proc_media.returncode == 0 else "FAIL"
        results.append(("check_media", status_media, elapsed_media, proc_media.returncode))
    else:
        console.print("\n[yellow]>>> Skipping check_media (no .mp4 files in output/).[/yellow]")
        results.append(("check_media", "SKIP", 0.0, 0))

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

