"""Summarize captured GraphQL sample responses in samples/ by friendly name."""

import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _common import SAMPLES_DIR  # noqa: E402

_FILENAME_RE = re.compile(r"^(?:.+?_)?\d{4,}_(.+)\.txt$")
_XSSI_PREFIX = "for (;;);"


@dataclass
class SampleStats:
    """Aggregated metrics for one GraphQL friendly name."""

    count: int = 0
    total_bytes: int = 0
    has_end_cursor: bool = False
    has_has_next_page: bool = False


def _friendly_name_from_path(path: Path) -> str:
    """Extract friendly name from NNNN_<friendly_name>.txt filenames."""
    match = _FILENAME_RE.match(path.name)
    if match:
        return match.group(1)
    return path.stem


def _strip_xssi_prefix(text: str) -> str:
    """Remove Facebook's leading anti-XSSI prefix if present."""
    stripped = text.lstrip()
    if stripped.startswith(_XSSI_PREFIX):
        return stripped[len(_XSSI_PREFIX) :].lstrip()
    return stripped


def _parse_json_objects(raw_text: str) -> list[Any]:
    """Parse single-JSON or newline-delimited multi-JSON response text."""
    cleaned = _strip_xssi_prefix(raw_text)
    if not cleaned:
        return []

    try:
        return [json.loads(cleaned)]
    except json.JSONDecodeError:
        pass

    objects: list[Any] = []
    for line in raw_text.splitlines():
        candidate = _strip_xssi_prefix(line)
        if not candidate:
            continue
        try:
            objects.append(json.loads(candidate))
        except json.JSONDecodeError:
            continue
    return objects


def _scan_pagination_keys(node: Any) -> tuple[bool, bool]:
    """Recursively check whether end_cursor and has_next_page keys appear in node."""
    found_end_cursor = False
    found_has_next_page = False
    stack: list[Any] = [node]

    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            if "end_cursor" in current:
                found_end_cursor = True
            if "has_next_page" in current:
                found_has_next_page = True
            if found_end_cursor and found_has_next_page:
                return True, True
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)

    return found_end_cursor, found_has_next_page


def summarize_directory(samples_dir: Path) -> dict[str, SampleStats]:
    """Read all sample files in samples_dir and aggregate stats by friendly name."""
    stats_by_name: dict[str, SampleStats] = defaultdict(SampleStats)
    if not samples_dir.exists():
        return stats_by_name

    for path in sorted(samples_dir.iterdir()):
        if not path.is_file() or path.name.startswith("."):
            continue
        name = _friendly_name_from_path(path)
        raw_bytes = path.read_bytes()
        entry = stats_by_name[name]
        entry.count += 1
        entry.total_bytes += len(raw_bytes)

        text = raw_bytes.decode("utf-8", errors="replace")
        for obj in _parse_json_objects(text):
            end_cursor, has_next_page = _scan_pagination_keys(obj)
            entry.has_end_cursor = entry.has_end_cursor or end_cursor
            entry.has_has_next_page = entry.has_has_next_page or has_next_page

    return dict(stats_by_name)


def main() -> None:
    """Print a summary table of all captured GraphQL sample responses."""
    console = Console()
    summary = summarize_directory(SAMPLES_DIR)
    if not summary:
        console.print(f"No sample files found in {SAMPLES_DIR}")
        return

    table = Table(title="Captured GraphQL Samples Summary")
    table.add_column("Friendly Name", style="cyan")
    table.add_column("Count", justify="right")
    table.add_column("Total Bytes", justify="right")
    table.add_column("end_cursor", justify="center")
    table.add_column("has_next_page", justify="center")

    for name, stats in sorted(summary.items(), key=lambda item: item[1].total_bytes, reverse=True):
        table.add_row(
            name,
            str(stats.count),
            f"{stats.total_bytes:,}",
            "yes" if stats.has_end_cursor else "no",
            "yes" if stats.has_has_next_page else "no",
        )

    console.print(table)


if __name__ == "__main__":
    main()

