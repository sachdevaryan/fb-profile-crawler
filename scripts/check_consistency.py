"""Check 1:1 consistency between SQLite checkpoint item IDs and section .jsonl IDs."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

REPO_ROOT = Path(__file__).resolve().parent.parent

SECTION_TO_ITEM_TYPE: tuple[tuple[str, str, str], ...] = (
    ("posts", "post", "posts.jsonl"),
    ("reels", "reel", "reels.jsonl"),
    ("videos", "video", "videos.jsonl"),
    ("photos", "photo", "photos.jsonl"),
)


@dataclass(frozen=True)
class SectionConsistency:
    """Comparison of SQLite item IDs vs JSONL file IDs for a single section."""

    section: str
    item_type: str
    sqlite_count: int
    jsonl_count: int
    missing_in_jsonl: tuple[str, ...]
    missing_in_sqlite: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return not self.missing_in_jsonl and not self.missing_in_sqlite


@dataclass(frozen=True)
class ProfileConsistency:
    """Consistency outcome across all crawled sections of one profile directory."""

    profile_name: str
    profile_id: str
    sections: tuple[SectionConsistency, ...]
    errors: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.errors and all(sec.passed for sec in self.sections)


def discover_profile_dirs(target: Path) -> list[Path]:
    """Return target if it is a profile directory, else all profile subdirectories under target."""
    markers = ("summary.json", "posts.jsonl", "reels.jsonl", "videos.jsonl", "photos.jsonl")
    if any((target / m).exists() for m in markers):
        return [target]
    if not target.is_dir():
        return []
    found: list[Path] = []
    for child in sorted(target.iterdir()):
        if not child.is_dir():
            continue
        if any((child / m).exists() for m in markers):
            found.append(child)
    return found


def resolve_checkpoint_db(target: Path, explicit_db: Path | None = None) -> Path | None:
    """Locate the relevant checkpoints SQLite file near target."""
    if explicit_db is not None:
        return explicit_db if explicit_db.exists() else None
    candidates = [
        target / "checkpoints.sqlite",
        target.parent / "checkpoints.sqlite",
        target / "checkpoint.sqlite",
        target.parent / "checkpoint.sqlite",
    ]
    for cand in candidates:
        if cand.exists():
            return cand
    return None


def _read_jsonl_ids(path: Path) -> set[str]:
    if not path.exists():
        return set()
    ids: set[str] = set()
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        obj = json.loads(line)
        if isinstance(obj, dict) and obj.get("id"):
            ids.add(str(obj["id"]))
    return ids


def _resolve_profile_id(profile_dir: Path) -> str:
    summary_path = profile_dir / "summary.json"
    if summary_path.exists():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        if summary.get("profile_id"):
            return str(summary["profile_id"])
    profile_path = profile_dir / "profile.json"
    if profile_path.exists():
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        if profile.get("id"):
            return str(profile["id"])
    return profile_dir.name


def check_profile_consistency(profile_dir: Path, db_path: Path) -> ProfileConsistency:
    """Compare SQLite items table IDs vs .jsonl IDs for posts and reels."""
    profile_id = _resolve_profile_id(profile_dir)
    if not db_path.exists():
        return ProfileConsistency(
            profile_name=profile_dir.name,
            profile_id=profile_id,
            sections=(),
            errors=(f"Checkpoint database not found: {db_path}",),
        )

    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        sec_results: list[SectionConsistency] = []
        for section_name, item_type, jsonl_name in SECTION_TO_ITEM_TYPE:
            rows = conn.execute(
                "SELECT fb_id FROM items WHERE profile_id = ? AND item_type = ?;",
                (profile_id, item_type),
            ).fetchall()
            sqlite_ids = {str(r["fb_id"]) for r in rows}
            jsonl_path = profile_dir / jsonl_name
            jsonl_ids = _read_jsonl_ids(jsonl_path)
            if section_name in ("videos", "photos") and not sqlite_ids and not jsonl_path.exists():
                continue

            missing_in_jsonl = tuple(sorted(sqlite_ids - jsonl_ids))
            missing_in_sqlite = tuple(sorted(jsonl_ids - sqlite_ids))
            sec_results.append(
                SectionConsistency(
                    section=section_name,
                    item_type=item_type,
                    sqlite_count=len(sqlite_ids),
                    jsonl_count=len(jsonl_ids),
                    missing_in_jsonl=missing_in_jsonl,
                    missing_in_sqlite=missing_in_sqlite,
                )
            )
    finally:
        conn.close()

    return ProfileConsistency(
        profile_name=profile_dir.name,
        profile_id=profile_id,
        sections=tuple(sec_results),
    )


def print_consistency_table(results: list[ProfileConsistency], console: Console | None = None) -> None:
    """Render a Rich summary table of SQLite vs JSONL consistency results."""
    out = console or Console()
    table = Table(title="SQLite vs JSONL Consistency")
    table.add_column("Profile", style="cyan")
    table.add_column("Section")
    table.add_column("SQLite IDs", justify="right")
    table.add_column("JSONL IDs", justify="right")
    table.add_column("Missing in JSONL", justify="right")
    table.add_column("Missing in SQLite", justify="right")
    table.add_column("Status", justify="center")

    for res in results:
        if res.errors:
            table.add_row(res.profile_name, "-", "0", "0", "-", "-", "[red bold]FAIL[/red bold]")
            continue
        for sec in res.sections:
            badge = "[green]PASS[/green]" if sec.passed else "[red bold]FAIL[/red bold]"
            table.add_row(
                res.profile_name,
                sec.section,
                str(sec.sqlite_count),
                str(sec.jsonl_count),
                str(len(sec.missing_in_jsonl)),
                str(len(sec.missing_in_sqlite)),
                badge,
            )
    out.print(table)

    for res in results:
        for err in res.errors:
            out.print(f"[red]Error ({res.profile_name}): {err}[/red]")
        for sec in res.sections:
            if sec.missing_in_jsonl:
                out.print(
                    f"[red]{res.profile_name} [{sec.section}] missing in JSONL ({len(sec.missing_in_jsonl)}): "
                    f"{', '.join(sec.missing_in_jsonl[:10])}[/red]"
                )
            if sec.missing_in_sqlite:
                out.print(
                    f"[red]{res.profile_name} [{sec.section}] missing in SQLite ({len(sec.missing_in_sqlite)}): "
                    f"{', '.join(sec.missing_in_sqlite[:10])}[/red]"
                )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify SQLite checkpoint IDs match .jsonl outputs.")
    parser.add_argument("target", nargs="?", type=Path, default=Path("output"), help="Profile dir or output root")
    parser.add_argument("--db", type=Path, default=None, help="Path to checkpoints SQLite database")
    args = parser.parse_args(argv)

    profile_dirs = discover_profile_dirs(args.target)
    if not profile_dirs:
        print(f"No profile data directories found under {args.target}")
        return 1

    db_path = resolve_checkpoint_db(args.target, args.db)
    if db_path is None:
        print(f"No checkpoint database found near {args.target}")
        return 1

    results = [check_profile_consistency(pdir, db_path) for pdir in profile_dirs]
    print_consistency_table(results)
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())

