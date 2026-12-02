"""Independently cross-check parser counts and fields against raw regex over samples/."""

from __future__ import annotations

import random
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.table import Table

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from crawler.parsers.graphql import parse_photos_page, parse_posts_page, parse_reels_page  # noqa: E402

SAMPLES_DIR = REPO_ROOT / "samples"
REPORT_PATH = REPO_ROOT / "docs" / "CROSSCHECK_REPORT.md"

_POST_ID_FIRST_RE = re.compile(r'"post_id"\s*:\s*"(\d+)"[^}]{0,450}?"creation_time"\s*:\s*(\d+)')
_CTIME_FIRST_RE = re.compile(r'"creation_time"\s*:\s*(\d+)[^}]{0,450}?"post_id"\s*:\s*"(\d+)"')
_VIDEO_START_RE = re.compile(r'"__typename"\s*:\s*"Video"[^}]{0,250}?"id"\s*:\s*"(\d+)"')
_DURATION_RE = re.compile(r'"playable_duration_in_ms"\s*:\s*(\d+)')
_PLAY_COUNT_RE = re.compile(r'"play_count_reduced"\s*:\s*"([^"]+)"')
_PHOTO_ID_RE = re.compile(r'"__typename"\s*:\s*"Photo"\s*,\s*"id"\s*:\s*"(\d+)"')
_SECTION_TYPE_RE = re.compile(r'"section_type"\s*:\s*"([A-Z_]+)"')


@dataclass
class FileCheckResult:
    filename: str
    kind: str
    regex_count: int
    parser_count: int
    mismatch_ids: list[str]


@dataclass
class SampledVideoCheck:
    filename: str
    video_id: str
    regex_duration_ms: int | None
    parser_duration_ms: int | None
    regex_play_count: str | None
    parser_play_count: str | None
    matched: bool


def _regex_post_ids(raw: str) -> set[str]:
    ids = {m.group(1) for m in _POST_ID_FIRST_RE.finditer(raw)}
    ids.update(m.group(2) for m in _CTIME_FIRST_RE.finditer(raw))
    return ids


def _regex_video_fields(raw: str) -> dict[str, tuple[int, str | None]]:
    """Extract {video_id: (duration_ms, play_count_reduced)} from line 0 using plain regex."""
    first_line = raw.splitlines()[0] if raw.splitlines() else raw
    matches = list(_VIDEO_START_RE.finditer(first_line))
    out: dict[str, tuple[int, str | None]] = {}
    for idx, match in enumerate(matches):
        vid = match.group(1)
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(first_line)
        segment = first_line[match.start() : end]
        dur_m = _DURATION_RE.search(segment)
        if not dur_m:
            continue
        pc_m = _PLAY_COUNT_RE.search(segment)
        out[vid] = (int(dur_m.group(1)), pc_m.group(1) if pc_m else None)
    return out


def _regex_photo_ids(raw: str) -> set[str]:
    return {m.group(1) for m in _PHOTO_ID_RE.finditer(raw)}


def run_crosscheck(samples_dir: Path = SAMPLES_DIR, *, seed: int = 42) -> tuple[list[FileCheckResult], list[SampledVideoCheck]]:
    file_results: list[FileCheckResult] = []
    video_pool: list[tuple[str, str, int | None, str | None, int | None, str | None]] = []

    target_files = sorted(
        {
            *samples_dir.glob("*ProfileCometTimelineFeedRefetchQuery.txt"),
            *samples_dir.glob("*ProfileCometAppCollectionReelsRendererPaginationQuery.txt"),
            *samples_dir.glob("*ProfileCometAppSectionFeedPaginationQuery.txt"),
        }
    )

    for path in target_files:
        raw = path.read_text(encoding="utf-8", errors="replace")
        name = path.name

        if name.endswith("ProfileCometTimelineFeedRefetchQuery.txt"):
            regex_ids = _regex_post_ids(raw)
            posts, _ = parse_posts_page(raw, diagnostics_dir=None)
            parser_ids = {p.id for p in posts}
            diff = sorted(regex_ids ^ parser_ids)
            file_results.append(FileCheckResult(name, "posts", len(regex_ids), len(parser_ids), diff))
            continue

        section_match = _SECTION_TYPE_RE.search(raw)
        section_type = section_match.group(1) if section_match else ""

        if name.endswith("ProfileCometAppCollectionReelsRendererPaginationQuery.txt") or section_type == "REELS":
            regex_map = _regex_video_fields(raw)
            reels, _ = parse_reels_page(raw, diagnostics_dir=None)
            parser_map = {r.id: r for r in reels}
            diff = sorted(set(regex_map) ^ set(parser_map))
            file_results.append(FileCheckResult(name, "reels", len(regex_map), len(parser_map), diff))
            for vid, r_obj in parser_map.items():
                rx_dur, rx_pc = regex_map.get(vid, (None, None))
                video_pool.append((name, vid, rx_dur, rx_pc, r_obj.duration_ms, r_obj.play_count_raw))
            continue

        if section_type == "PHOTOS":
            regex_ids = _regex_photo_ids(raw)
            photos, _ = parse_photos_page(raw, diagnostics_dir=None)
            parser_ids = {p.id for p in photos}
            diff = sorted(regex_ids ^ parser_ids)
            file_results.append(FileCheckResult(name, "photos", len(regex_ids), len(parser_ids), diff))
            continue

        file_results.append(FileCheckResult(name, f"section:{section_type or 'other'}", 0, 0, []))

    rng = random.Random(seed)
    sample_count = min(10, len(video_pool))
    sampled = rng.sample(video_pool, sample_count) if sample_count > 0 else []
    sampled_checks: list[SampledVideoCheck] = []
    for fname, vid, rx_dur, rx_pc, p_dur, p_pc in sampled:
        matched = (rx_dur == p_dur) and (rx_pc == p_pc)
        sampled_checks.append(SampledVideoCheck(fname, vid, rx_dur, p_dur, rx_pc, p_pc, matched))

    return file_results, sampled_checks


def _write_report(file_results: list[FileCheckResult], sampled_checks: list[SampledVideoCheck]) -> None:
    now_str = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    count_mismatches = sum(1 for r in file_results if r.regex_count != r.parser_count or r.mismatch_ids)
    field_mismatches = sum(1 for s in sampled_checks if not s.matched)

    lines = [
        "# Sample Cross-Check Report",
        "",
        f"Generated: `{now_str}` — **{len(file_results)} files checked**, "
        f"**{count_mismatches} count mismatches**, **{field_mismatches}/{len(sampled_checks)} sampled field mismatches**.",
        "",
        "## Per-File Count Comparison",
        "",
        "| File | Kind | Regex Count | Parser Count | Mismatch IDs |",
        "| :--- | :--- | :---: | :---: | :--- |",
    ]
    for r in file_results:
        ids_col = ", ".join(r.mismatch_ids) if r.mismatch_ids else "none"
        lines.append(f"| `{r.filename}` | {r.kind} | {r.regex_count} | {r.parser_count} | {ids_col} |")

    lines.extend(
        [
            "",
            "## Seeded Random Item Spot-Check (10 items)",
            "",
            "| File | Video ID | Duration (regex / parser) | Play Count (regex / parser) | Match |",
            "| :--- | :--- | :---: | :---: | :---: |",
        ]
    )
    for s in sampled_checks:
        lines.append(
            f"| `{s.filename}` | `{s.video_id}` | {s.regex_duration_ms} / {s.parser_duration_ms} | "
            f"{s.regex_play_count} / {s.parser_play_count} | {'PASS' if s.matched else 'FAIL'} |"
        )
    lines.append("")
    REPORT_PATH.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    console = Console()
    if not SAMPLES_DIR.exists():
        console.print(f"[red]Samples directory not found: {SAMPLES_DIR}[/red]")
        return 1

    file_results, sampled_checks = run_crosscheck()
    if not file_results:
        console.print("[red]No target sample files found to cross-check.[/red]")
        return 1

    any_mismatch = False
    table = Table(title="Sample Regex vs Parser Cross-Check")
    table.add_column("File", style="cyan")
    table.add_column("Kind")
    table.add_column("Regex", justify="right")
    table.add_column("Parser", justify="right")
    table.add_column("Status", justify="center")

    for r in file_results:
        ok = r.regex_count == r.parser_count and not r.mismatch_ids
        if not ok:
            any_mismatch = True
        status = "[green]MATCH[/green]" if ok else f"[red]DIFF ({','.join(r.mismatch_ids)})[/red]"
        table.add_row(r.filename, r.kind, str(r.regex_count), str(r.parser_count), status)

    console.print(table)

    spot_table = Table(title=f"Seeded Spot-Check ({len(sampled_checks)} items)")
    spot_table.add_column("File", style="cyan")
    spot_table.add_column("ID")
    spot_table.add_column("duration_ms (rx/p)")
    spot_table.add_column("play_count_raw (rx/p)")
    spot_table.add_column("Match", justify="center")

    for s in sampled_checks:
        if not s.matched:
            any_mismatch = True
        spot_table.add_row(
            s.filename,
            s.video_id,
            f"{s.regex_duration_ms} / {s.parser_duration_ms}",
            f"{s.regex_play_count} / {s.parser_play_count}",
            "[green]PASS[/green]" if s.matched else "[red]FAIL[/red]",
        )
    console.print(spot_table)

    _write_report(file_results, sampled_checks)
    console.print(f"Wrote {REPORT_PATH.relative_to(REPO_ROOT)}")
    return 1 if any_mismatch else 0


if __name__ == "__main__":
    sys.exit(main())

