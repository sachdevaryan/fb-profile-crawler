"""Run offline GraphQL parsers across all captured files in samples/ and report coverage."""

from __future__ import annotations

import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from crawler.parsers.graphql import (  # noqa: E402
    find_nodes,
    parse_about,
    parse_header,
    parse_photos_page,
    parse_posts_page,
    parse_reels_page,
    parse_response,
)

SAMPLES_DIR = REPO_ROOT / "samples"
_FILENAME_RE = re.compile(r"^(?:.+?_)?\d{4,}_(.+)\.txt$")

_EXPECTED_FIELDS: dict[str, tuple[str, ...]] = {
    "Profile": (
        "name",
        "username",
        "url",
        "bio",
        "follower_count",
        "friend_count",
        "profile_photo_url",
        "cover_photo_url",
    ),
    "AboutSection": ("section_type", "title", "values", "fields"),
    "Post": (
        "owner_id",
        "permalink",
        "text",
        "created_at",
        "image_urls",
        "video_urls",
        "reaction_count",
        "comment_count",
        "share_count",
    ),
    "Video": (
        "owner_id",
        "permalink",
        "text",
        "created_at",
        "progressive_url",
        "duration_ms",
        "view_count_text",
        "reaction_count",
        "comment_count",
        "share_count_text",
    ),
    "Photo": (
        "owner_id",
        "permalink",
        "image_url",
        "width",
        "height",
        "accessibility_caption",
        "created_at",
    ),
}


@dataclass
class GroupReport:
    """Aggregated extraction stats for a GraphQL friendly name."""

    files: int = 0
    items: list[Any] = field(default_factory=list)
    parsers_used: set[str] = field(default_factory=set)
    cursors_seen: int = 0


def _friendly_name(path: Path) -> str:
    match = _FILENAME_RE.match(path.name)
    return match.group(1) if match else path.stem


def _is_populated(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (list, dict, str)) and not value:
        return False
    return True


def _empty_fields_summary(items: list[Any]) -> str:
    if not items:
        return "-"
    by_type: dict[str, list[Any]] = defaultdict(list)
    for item in items:
        by_type[type(item).__name__].append(item)

    parts: list[str] = []
    for type_name, typed_items in sorted(by_type.items()):
        expected = _EXPECTED_FIELDS.get(type_name, ())
        missing = [
            fname
            for fname in expected
            if not any(_is_populated(getattr(obj, fname, None)) for obj in typed_items)
        ]
        if missing:
            label = ", ".join(missing)
            parts.append(f"{type_name}: {label}" if len(by_type) > 1 else label)
    return "; ".join(parts) if parts else "none"


def _route_and_parse(friendly_name: str, objs: list[dict[str, Any]]) -> list[tuple[str, list[Any], bool]]:
    """Run the matching parser(s) for a friendly name and return (parser_label, items, has_cursor)."""
    results: list[tuple[str, list[Any], bool]] = []

    if friendly_name == "ProfileCometHeaderQuery":
        items, pi = parse_header(objs)
        results.append(("parse_header", items, bool(pi.end_cursor or pi.has_next_page)))
    elif friendly_name == "ProfileCometAboutAppSectionQuery":
        items, pi = parse_about(objs)
        results.append(("parse_about", items, bool(pi.end_cursor or pi.has_next_page)))
    elif friendly_name in ("ProfileCometTimelineFeedQuery", "ProfileCometTimelineFeedRefetchQuery"):
        items, pi = parse_posts_page(objs)
        results.append(("parse_posts_page", items, bool(pi.end_cursor or pi.has_next_page)))
    elif friendly_name == "ProfileCometAppCollectionReelsRendererPaginationQuery":
        items, pi = parse_reels_page(objs)
        results.append(("parse_reels_page", items, bool(pi.end_cursor or pi.has_next_page)))
    elif friendly_name == "ProfileCometTilesFeedPaginationQuery":
        about_items, about_pi = parse_about(objs)
        photo_items, photo_pi = parse_photos_page(objs)
        if about_items:
            results.append(("parse_about", about_items, bool(about_pi.end_cursor or about_pi.has_next_page)))
        if photo_items:
            results.append(("parse_photos_page", photo_items, bool(photo_pi.end_cursor or photo_pi.has_next_page)))
        if not results:
            results.append(("parse_about+photos", [], bool(about_pi.end_cursor or photo_pi.end_cursor)))
    elif friendly_name == "ProfileCometAppSectionFeedPaginationQuery":
        section_types = {
            sec.get("section_type")
            for sec in find_nodes(objs, required_keys=("section_type",))
            if sec.get("section_type")
        }
        if "REELS" in section_types:
            items, pi = parse_reels_page(objs)
            results.append(("parse_reels_page", items, bool(pi.end_cursor or pi.has_next_page)))
        elif "PHOTOS" in section_types:
            items, pi = parse_photos_page(objs)
            results.append(("parse_photos_page", items, bool(pi.end_cursor or pi.has_next_page)))
        else:
            label = f"unmapped({','.join(sorted(section_types)) or 'unknown'})"
            results.append((label, [], False))

    return results


def main() -> None:
    """Parse all captured GraphQL files in samples/ and print a coverage report."""
    console = Console()
    if not SAMPLES_DIR.exists():
        console.print(f"Samples directory not found: {SAMPLES_DIR}")
        return

    reports: dict[str, GroupReport] = defaultdict(GroupReport)
    for path in sorted(SAMPLES_DIR.glob("*.txt")):
        fname = _friendly_name(path)
        objs = parse_response(path.read_text(encoding="utf-8", errors="replace"))
        parsed_batches = _route_and_parse(fname, objs)
        if not parsed_batches:
            continue

        rep = reports[fname]
        rep.files += 1
        for parser_name, items, has_cursor in parsed_batches:
            rep.parsers_used.add(parser_name)
            rep.items.extend(items)
            if has_cursor:
                rep.cursors_seen += 1

    if not reports:
        console.print("No supported profile GraphQL files found in samples/.")
        return

    table = Table(title="Offline GraphQL Sample Parse Coverage")
    table.add_column("Friendly Name", style="cyan")
    table.add_column("Files", justify="right")
    table.add_column("Parser(s)")
    table.add_column("Items", justify="right")
    table.add_column("Cursors", justify="right")
    table.add_column("Empty Expected Fields", style="yellow")

    for fname, rep in sorted(reports.items()):
        table.add_row(
            fname,
            str(rep.files),
            ", ".join(sorted(rep.parsers_used)),
            str(len(rep.items)),
            str(rep.cursors_seen),
            _empty_fields_summary(rep.items),
        )

    console.print(table)


if __name__ == "__main__":
    main()

