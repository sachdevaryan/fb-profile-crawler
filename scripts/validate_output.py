"""Validate crawled profile JSONL + summary.json integrity, fill rates, and owner consistency."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.check_consistency import (
    ProfileConsistency,
    check_profile_consistency,
    print_consistency_table,
    resolve_checkpoint_db,
)
DEFAULT_REPORT_PATH = REPO_ROOT / "docs" / "OUTPUT_VALIDATION.md"
DEFAULT_FILL_THRESHOLD = 0.90

FILL_FIELDS: tuple[str, ...] = (
    "text",
    "timestamp",
    "reaction_count",
    "comment_count",
    "share_count",
    "media_urls",
    "duration",
    "play_count_raw",
    "owner",
)

POSTS_NA_FIELDS: frozenset[str] = frozenset({"duration", "play_count_raw"})
PHOTOS_NA_FIELDS: frozenset[str] = frozenset(
    {"reaction_count", "comment_count", "share_count", "duration", "play_count_raw"}
)
POSTS_REQUIRED_FIELDS: tuple[str, ...] = (
    "text",
    "timestamp",
    "reaction_count",
    "comment_count",
    "share_count",
    "media_urls",
    "owner",
)
REELS_REQUIRED_FIELDS: tuple[str, ...] = (
    "text",
    "timestamp",
    "media_urls",
    "duration",
    "play_count_raw",
    "owner",
)
VIDEOS_REQUIRED_FIELDS: tuple[str, ...] = ("media_urls", "owner")
VIDEOS_WARN_ONLY_FIELDS: frozenset[str] = frozenset({"duration"})
PHOTOS_REQUIRED_FIELDS: tuple[str, ...] = ("media_urls", "owner")
REELS_WARN_ONLY_FIELDS: frozenset[str] = frozenset({"reaction_count", "comment_count", "share_count"})


@dataclass(frozen=True)
class SectionStats:
    """Integrity and field fill-rate statistics for one JSONL section."""

    section: str
    records: int
    expected_count: int
    count_matches: bool
    duplicate_ids: tuple[str, ...]
    foreign_owner_ids: tuple[str, ...]
    fill_counts: dict[str, int]
    eligible_counts: dict[str, int]
    threshold_failures: tuple[str, ...] = ()
    threshold_warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProfileValidation:
    """Validation outcome for a single profile output directory."""

    profile_name: str
    target_ids: tuple[str, ...]
    posts: SectionStats
    reels: SectionStats
    errors: tuple[str, ...]
    extra_sections: tuple[SectionStats, ...] = ()

    @property
    def all_sections(self) -> tuple[SectionStats, ...]:
        return (self.posts, self.reels, *self.extra_sections)

    @property
    def passed(self) -> bool:
        return not self.errors and all(
            sec.count_matches
            and not sec.duplicate_ids
            and not sec.foreign_owner_ids
            and not sec.threshold_failures
            for sec in self.all_sections
        )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    return rows


def _has_media_url(rec: dict[str, Any], section: str) -> bool:
    if section == "posts":
        if rec.get("image_urls") or rec.get("video_urls"):
            return True
        for asset in rec.get("media") or []:
            if isinstance(asset, dict) and asset.get("url"):
                return True
        return False
    if section == "photos":
        return bool(rec.get("image_url") or rec.get("thumbnail_url"))
    return bool(rec.get("progressive_url") or rec.get("progressive_urls") or rec.get("thumbnail_url"))


def _has_duration(rec: dict[str, Any], section: str) -> bool:
    if section in ("reels", "videos"):
        return rec.get("duration_ms") is not None or rec.get("duration_seconds") is not None
    for asset in rec.get("media") or []:
        if isinstance(asset, dict) and asset.get("duration_ms") is not None:
            return True
    return False


def _record_has_field(rec: dict[str, Any], field: str, section: str) -> bool:
    if field == "text":
        return bool(rec.get("text") or rec.get("title"))
    if field == "timestamp":
        return rec.get("created_at") is not None
    if field in ("reaction_count", "comment_count", "share_count"):
        return rec.get(field) is not None
    if field == "media_urls":
        return _has_media_url(rec, section)
    if field == "duration":
        return _has_duration(rec, section)
    if field == "play_count_raw":
        return bool(rec.get("play_count_raw"))
    if field == "owner":
        return bool(rec.get("owner_id"))
    return False


def _is_photo_only_post(rec: dict[str, Any]) -> bool:
    has_images = bool(
        rec.get("image_urls")
        or any(isinstance(a, dict) and a.get("media_type") == "image" for a in (rec.get("media") or []))
    )
    has_videos = bool(
        rec.get("video_urls")
        or any(isinstance(a, dict) and a.get("media_type") in ("video", "reel") for a in (rec.get("media") or []))
    )
    return has_images and not has_videos


def _validate_section(
    *,
    section: str,
    jsonl_path: Path,
    expected_count: int,
    allowed_owner_ids: set[str],
    threshold: float = DEFAULT_FILL_THRESHOLD,
) -> SectionStats:
    rows = _read_jsonl(jsonl_path)
    id_counts: Counter[str] = Counter()
    foreign_owners: list[str] = []
    fill_counts = {field: 0 for field in FILL_FIELDS}
    eligible_counts = {field: len(rows) for field in FILL_FIELDS}

    for rec in rows:
        rec_id = str(rec.get("id") or "")
        if rec_id:
            id_counts[rec_id] += 1

        raw_owner = rec.get("owner_id")
        if raw_owner is not None and str(raw_owner).strip():
            owner_str = str(raw_owner).strip()
            if allowed_owner_ids and owner_str not in allowed_owner_ids:
                foreign_owners.append(owner_str)

        has_text = _record_has_field(rec, "text", section)
        if section == "posts" and not has_text and _is_photo_only_post(rec):
            eligible_counts["text"] = max(0, eligible_counts["text"] - 1)

        for field in FILL_FIELDS:
            if _record_has_field(rec, field, section):
                fill_counts[field] += 1

    duplicates = tuple(sorted(item_id for item_id, cnt in id_counts.items() if cnt > 1))
    req_by_section: dict[str, tuple[str, ...]] = {
        "posts": POSTS_REQUIRED_FIELDS,
        "reels": REELS_REQUIRED_FIELDS,
        "videos": VIDEOS_REQUIRED_FIELDS,
        "photos": PHOTOS_REQUIRED_FIELDS,
    }
    required_fields = req_by_section.get(section, REELS_REQUIRED_FIELDS)
    threshold_failures: list[str] = []
    threshold_warnings: list[str] = []
    if rows:
        for field in required_fields:
            denom = eligible_counts[field]
            if denom <= 0:
                continue
            rate = fill_counts[field] / denom
            if rate < threshold:
                threshold_failures.append(
                    f"{section}.{field} ({fill_counts[field]}/{denom} = {rate * 100:.0f}% < {threshold * 100:.0f}%)"
                )
        if section == "reels":
            for field in FILL_FIELDS:
                if field not in REELS_WARN_ONLY_FIELDS:
                    continue
                denom = eligible_counts[field]
                if denom <= 0:
                    continue
                rate = fill_counts[field] / denom
                if rate < threshold:
                    threshold_warnings.append(
                        f"{section}.{field} ({fill_counts[field]}/{denom} = {rate * 100:.0f}% < {threshold * 100:.0f}% — "
                        "known limitation: Facebook omits feedback chunks on some reel items; run --repair to backfill)"
                    )
        if section == "videos":
            for field in FILL_FIELDS:
                if field not in VIDEOS_WARN_ONLY_FIELDS:
                    continue
                denom = eligible_counts[field]
                if denom <= 0:
                    continue
                rate = fill_counts[field] / denom
                if rate < threshold:
                    threshold_warnings.append(
                        f"{section}.{field} ({fill_counts[field]}/{denom} = {rate * 100:.0f}% < {threshold * 100:.0f}% — "
                        "known limitation: Facebook channel-tab video cards omit playable_duration_in_ms)"
                    )

    return SectionStats(
        section=section,
        records=len(rows),
        expected_count=expected_count,
        count_matches=len(rows) == expected_count,
        duplicate_ids=duplicates,
        foreign_owner_ids=tuple(sorted(set(foreign_owners))),
        fill_counts=fill_counts,
        eligible_counts=eligible_counts,
        threshold_failures=tuple(threshold_failures),
        threshold_warnings=tuple(threshold_warnings),
    )


def validate_profile_dir(
    profile_dir: Path,
    *,
    threshold: float = DEFAULT_FILL_THRESHOLD,
) -> ProfileValidation:
    """Validate summary.json, posts.jsonl, and reels.jsonl inside a profile directory."""
    summary_path = profile_dir / "summary.json"
    if not summary_path.exists():
        empty_posts = SectionStats("posts", 0, 0, False, (), (), {f: 0 for f in FILL_FIELDS}, {f: 0 for f in FILL_FIELDS})
        empty_reels = SectionStats("reels", 0, 0, False, (), (), {f: 0 for f in FILL_FIELDS}, {f: 0 for f in FILL_FIELDS})
        return ProfileValidation(
            profile_name=profile_dir.name,
            target_ids=(),
            posts=empty_posts,
            reels=empty_reels,
            errors=(f"Missing summary.json in {profile_dir}",),
        )

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    counts = summary.get("counts") or {}
    allowed_ids: set[str] = set()
    for candidate in (summary.get("profile_id"), summary.get("profile_key")):
        if candidate and str(candidate).strip():
            allowed_ids.add(str(candidate).strip())

    profile_json_path = profile_dir / "profile.json"
    if profile_json_path.exists():
        profile_obj = json.loads(profile_json_path.read_text(encoding="utf-8"))
        if profile_obj.get("id"):
            allowed_ids.add(str(profile_obj["id"]).strip())

    posts_stats = _validate_section(
        section="posts",
        jsonl_path=profile_dir / "posts.jsonl",
        expected_count=int(counts.get("posts", 0)),
        allowed_owner_ids=allowed_ids,
        threshold=threshold,
    )
    reels_stats = _validate_section(
        section="reels",
        jsonl_path=profile_dir / "reels.jsonl",
        expected_count=int(counts.get("reels", 0)),
        allowed_owner_ids=allowed_ids,
        threshold=threshold,
    )

    extra_sections: list[SectionStats] = []
    for extra_sec in ("videos", "photos"):
        extra_jsonl = profile_dir / f"{extra_sec}.jsonl"
        if extra_jsonl.exists() or extra_sec in counts:
            extra_sections.append(
                _validate_section(
                    section=extra_sec,
                    jsonl_path=extra_jsonl,
                    expected_count=int(counts.get(extra_sec, 0)),
                    allowed_owner_ids=allowed_ids,
                    threshold=threshold,
                )
            )

    return ProfileValidation(
        profile_name=profile_dir.name,
        target_ids=tuple(sorted(allowed_ids)),
        posts=posts_stats,
        reels=reels_stats,
        errors=(),
        extra_sections=tuple(extra_sections),
    )


def discover_profile_dirs(target: Path) -> list[Path]:
    """Return target itself if it is a profile directory, else all data subdirectories under target."""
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


def _format_cell(sec: SectionStats, field: str) -> str:
    if sec.section == "posts" and field in POSTS_NA_FIELDS:
        return "N/A"
    if sec.section == "photos" and field in PHOTOS_NA_FIELDS:
        return "N/A"
    numerator = sec.fill_counts[field]
    denominator = sec.eligible_counts.get(field, sec.records)
    if denominator <= 0:
        return "0/0 (-)"
    pct = (numerator / denominator) * 100.0
    return f"{numerator}/{denominator} ({pct:.0f}%)"


def _write_markdown_report(results: list[ProfileValidation], report_path: Path, threshold: float) -> None:
    now_str = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = [
        "# Output Validation Report",
        "",
        f"Generated: {now_str} | Threshold: {threshold * 100:.0f}% (posts text exempt for photo-only posts)",
        "",
        "## Integrity Checks",
        "",
        "| Profile | Posts (actual/summary) | Posts Dupes | Reels (actual/summary) | Reels Dupes | Foreign Owners | Threshold Failures | Status |",
        "| --- | --- | ---: | --- | ---: | ---: | ---: | --- |",
    ]
    for item in results:
        foreign_cnt = sum(len(s.foreign_owner_ids) for s in item.all_sections)
        thresh_cnt = sum(len(s.threshold_failures) for s in item.all_sections)
        status = "PASS" if item.passed else "FAIL"
        lines.append(
            f"| {item.profile_name} | {item.posts.records}/{item.posts.expected_count} | "
            f"{len(item.posts.duplicate_ids)} | {item.reels.records}/{item.reels.expected_count} | "
            f"{len(item.reels.duplicate_ids)} | {foreign_cnt} | {thresh_cnt} | {status} |"
        )

    lines.extend(
        [
            "",
            "## Field Fill Rates",
            "",
            "| Profile | Section | Records | text | timestamp | reaction | comment | share | media_urls | duration | play_count_raw | owner |",
            "| --- | --- | ---: | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for item in results:
        for sec in item.all_sections:
            cells = [_format_cell(sec, f) for f in FILL_FIELDS]
            lines.append(f"| {item.profile_name} | {sec.section} | {sec.records} | " + " | ".join(cells) + " |")

    all_failures = [
        f"{item.profile_name}: {msg}"
        for item in results
        for sec in item.all_sections
        for msg in sec.threshold_failures
    ]
    if all_failures:
        lines.extend(["", "## Threshold Failures", ""])
        lines.extend(f"- {failure}" for failure in all_failures)

    all_warnings = [
        f"{item.profile_name}: {msg}"
        for item in results
        for sec in item.all_sections
        for msg in sec.threshold_warnings
    ]
    if all_warnings:
        lines.extend(["", "## Threshold Warnings", ""])
        lines.extend(f"- {warn}" for warn in all_warnings)

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate crawled profile JSONL and summary.json files.")
    parser.add_argument("target", nargs="?", type=Path, default=Path("output"), help="Profile dir or output root")
    parser.add_argument("--db", type=Path, default=None, help="Optional checkpoints SQLite DB path")
    parser.add_argument("--threshold", type=float, default=DEFAULT_FILL_THRESHOLD, help="Required fill rate floor (0.0-1.0)")
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT_PATH, help="Markdown report path")
    parser.add_argument("--no-report", action="store_true", help="Do not write Markdown report")
    args = parser.parse_args(argv)

    profile_dirs = discover_profile_dirs(args.target)
    if not profile_dirs:
        print(f"No profile data directories found under {args.target}")
        return 1

    results = [validate_profile_dir(pdir, threshold=args.threshold) for pdir in profile_dirs]
    console = Console()

    integrity_table = Table(title="Output Validation Summary")
    integrity_table.add_column("Profile", style="cyan")
    integrity_table.add_column("Posts (act/sum)", justify="right")
    integrity_table.add_column("Post Dupes", justify="right")
    integrity_table.add_column("Reels (act/sum)", justify="right")
    integrity_table.add_column("Reel Dupes", justify="right")
    integrity_table.add_column("Foreign Owners", justify="right")
    integrity_table.add_column("Threshold Fails", justify="right")
    integrity_table.add_column("Status", justify="center")

    for res in results:
        foreign_cnt = sum(len(s.foreign_owner_ids) for s in res.all_sections)
        thresh_cnt = sum(len(s.threshold_failures) for s in res.all_sections)
        badge = "[green]PASS[/green]" if res.passed else "[red bold]FAIL[/red bold]"
        integrity_table.add_row(
            res.profile_name,
            f"{res.posts.records}/{res.posts.expected_count}",
            str(len(res.posts.duplicate_ids)),
            f"{res.reels.records}/{res.reels.expected_count}",
            str(len(res.reels.duplicate_ids)),
            str(foreign_cnt),
            str(thresh_cnt),
            badge,
        )
    console.print(integrity_table)

    fill_table = Table(title="Field Fill Rates")
    fill_table.add_column("Profile", style="cyan")
    fill_table.add_column("Section")
    fill_table.add_column("Records", justify="right")
    for field in FILL_FIELDS:
        fill_table.add_column(field, justify="right")
    for res in results:
        for sec in res.all_sections:
            fill_table.add_row(
                res.profile_name,
                sec.section,
                str(sec.records),
                *(_format_cell(sec, f) for f in FILL_FIELDS),
            )
    console.print(fill_table)

    for res in results:
        for sec in res.all_sections:
            for failure in sec.threshold_failures:
                console.print(f"[red bold]THRESHOLD FAIL[/red bold] ({res.profile_name}): {failure}")
            for warning in sec.threshold_warnings:
                console.print(f"[yellow bold]THRESHOLD WARN[/yellow bold] ({res.profile_name}): {warning}")

    db_path = resolve_checkpoint_db(args.target, args.db)
    consistency_results: list[ProfileConsistency] = []
    if db_path is not None:
        consistency_results = [check_profile_consistency(pdir, db_path) for pdir in profile_dirs]
        print_consistency_table(consistency_results, console=console)

    if not args.no_report:
        _write_markdown_report(results, args.report, args.threshold)
        console.print(f"Wrote {args.report}")

    all_ok = all(res.passed for res in results) and all(c.passed for c in consistency_results)
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())

