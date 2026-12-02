"""Inspect <script type="application/json"> SSR blobs in a saved HTML file."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from crawler.parsers.ssr import _JsonScriptCollector  # noqa: E402

_TARGETS: list[tuple[str, tuple[str, ...]]] = [
    ("follower", ("follower",)),
    ("friend", ("friend",)),
    ("intro", ("intro",)),
    ("bio", ("bio",)),
    ("vanity/username", ("vanity", "username")),
    ("owner", ("owner",)),
    ("creation_time", ("creation_time",)),
]


def _find_keyword_paths(parsed: Any, needles: tuple[str, ...], limit: int = 3) -> list[str]:
    """Walk parsed JSON iteratively and return paths whose key or string value contains any needle."""
    hits: list[str] = []
    stack: list[tuple[str, Any]] = [("$", parsed)]
    while stack and len(hits) < limit:
        path, cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in reversed(list(cur.items())):
                child_path = f"{path}.{k}"
                key_l = str(k).lower()
                if any(n in key_l for n in needles):
                    hits.append(child_path)
                    if len(hits) >= limit:
                        break
                elif isinstance(v, str) and any(n in v.lower() for n in needles):
                    hits.append(f"{child_path}={v[:50]!r}")
                    if len(hits) >= limit:
                        break
                if isinstance(v, (dict, list)):
                    stack.append((child_path, v))
        elif isinstance(cur, list):
            for idx in range(len(cur) - 1, -1, -1):
                item = cur[idx]
                child_path = f"{path}[{idx}]"
                if isinstance(item, str) and any(n in item.lower() for n in needles):
                    hits.append(f"{child_path}={item[:50]!r}")
                    if len(hits) >= limit:
                        break
                elif isinstance(item, (dict, list)):
                    stack.append((child_path, item))
    return hits


def inspect_html_file(html_path: Path) -> None:
    """List every JSON script blob in html_path and report target field locations."""
    console = Console()
    html = html_path.read_text(encoding="utf-8", errors="replace")

    collector = _JsonScriptCollector()
    collector.feed(html)
    collector.close()

    if not collector.raw_scripts:
        console.print(f"No <script type=\"application/json\"> blobs found in {html_path}")
        return

    blob_table = Table(title=f"SSR JSON Blobs in {html_path.name}")
    blob_table.add_column("Blob #", justify="right", style="cyan")
    blob_table.add_column("Bytes", justify="right")
    blob_table.add_column("Valid JSON", justify="center")
    blob_table.add_column("Matched Targets", style="green")

    target_locations: dict[str, list[str]] = {label: [] for label, _ in _TARGETS}

    for idx, raw_script in enumerate(collector.raw_scripts):
        size_bytes = len(raw_script.encode("utf-8"))
        try:
            parsed = json.loads(raw_script)
            valid = True
        except json.JSONDecodeError:
            parsed = None
            valid = False

        raw_lower = raw_script.lower()
        matched_labels: list[str] = []
        for label, needles in _TARGETS:
            if not any(n in raw_lower for n in needles):
                continue
            matched_labels.append(label)
            if parsed is not None:
                paths = _find_keyword_paths(parsed, needles, limit=3)
                loc = ", ".join(paths) if paths else "(raw substring match)"
            else:
                loc = "(invalid JSON substring match)"
            target_locations[label].append(f"blob[{idx}]: {loc}")

        blob_table.add_row(
            str(idx),
            f"{size_bytes:,}",
            "yes" if valid else "no",
            ", ".join(matched_labels) if matched_labels else "-",
        )

    console.print(blob_table)

    summary_table = Table(title="Target Field Locations")
    summary_table.add_column("Target", style="cyan")
    summary_table.add_column("Where Found")
    for label, _ in _TARGETS:
        locs = target_locations[label]
        summary_table.add_row(label, "\n".join(locs) if locs else "(not found)")
    console.print(summary_table)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Inspect Facebook SSR JSON script blobs in an HTML file.")
    parser.add_argument("html_file", type=Path, help="Path to a saved HTML file")
    args = parser.parse_args(argv)
    if not args.html_file.exists():
        print(f"File not found: {args.html_file}", file=sys.stderr)
        sys.exit(1)
    inspect_html_file(args.html_file)


if __name__ == "__main__":
    main()

