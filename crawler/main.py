"""CLI entrypoint and Gate B2a crawl orchestration."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

from crawler.blockdetect import CrawlBlocked, ProfileAvailability
from crawler.checkpoint import CheckpointStore
from crawler.config import CrawlerConfig, load_config
from crawler.downloader import MediaDownloader
from crawler.humanize import (
    CooldownFloorError,
    Humanizer,
    TokenBucketRateLimiter,
    enforce_cooldown_guard,
    sample_cooldown,
)
from crawler.models import Profile
from crawler.resolver import ProfileTarget, resolve
from crawler.sections.engine import SectionResult, StopReason
from crawler.sections.header import HeaderResult, crawl_header
from crawler.sections.posts import crawl_posts
from crawler.sections.reels import crawl_reels
from crawler.session import open_session

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for the full crawler (never accepts --fast)."""
    parser = argparse.ArgumentParser(description="Facebook public-profile crawler.")
    parser.add_argument("--url", default=None, help="Single Facebook profile or video URL to crawl")
    parser.add_argument("--urls-file", type=Path, default=None, help="File with one URL per line")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"), help="Path to config.yaml")
    parser.add_argument("--max-items", type=int, default=None, help="Maximum items per section")
    parser.add_argument("--resume", action="store_true", help="Resume from SQLite checkpoints")
    parser.add_argument(
        "--repair",
        action="store_true",
        help="Re-run only the reels section for a profile, merging enriched fields by ID.",
    )
    parser.add_argument(
        "--repair-media",
        action="store_true",
        help="Re-crawl sections with expired (403/410) media URLs and retry downloading those items.",
    )
    parser.add_argument("--skip-media", action="store_true", help="Skip downloading media files")
    parser.add_argument(
        "--allow-fast",
        action="store_true",
        help="Allow config.yaml cooldown.min_s < 120s (prints a visible warning).",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Validate configuration and startup guards without opening a browser.",
    )
    return parser


def _load_target_urls(url: str | None, urls_file: Path | None) -> list[str]:
    """Collect target URLs from --url and/or --urls-file while preserving order."""
    urls: list[str] = []
    seen: set[str] = set()
    if url:
        cleaned = url.strip()
        if cleaned and cleaned not in seen:
            urls.append(cleaned)
            seen.add(cleaned)
    if urls_file is not None:
        if not urls_file.exists():
            raise FileNotFoundError(f"URLs file not found: {urls_file}")
        for raw_line in urls_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line not in seen:
                urls.append(line)
                seen.add(line)
    return urls


def _section_dict(result: SectionResult) -> dict[str, Any]:
    return {
        "stop_reason": result.stop_reason.value,
        "new_items": result.new_items,
        "total_items": result.total_items,
        "scrolls": result.scrolls,
        "skipped_done": result.skipped_done,
        "last_cursor": result.last_cursor,
        "confirmation_path": result.confirmation_path,
    }


def _fallback_section_dict(
    checkpoint: CheckpointStore,
    profile_id: str,
    section_name: str,
    item_type: str,
    default_reason: StopReason,
) -> dict[str, Any]:
    state = checkpoint.get_resume_state(profile_id, section_name)
    total = len(checkpoint.get_items(profile_id, item_type))
    stop_reason = (state.stop_reason if state and state.stop_reason else None) or default_reason.value
    return {
        "stop_reason": stop_reason,
        "new_items": 0,
        "total_items": total,
        "scrolls": 0,
        "skipped_done": False,
        "last_cursor": state.last_cursor if state else None,
    }


def _compute_count_fill_rate(jsonl_path: Path) -> dict[str, Any]:
    """Read section JSONL and compute fill fractions for reaction, comment, and share counts."""
    if not jsonl_path.exists():
        return {"total": 0, "reaction_count": None, "comment_count": None, "share_count": None}
    rows: list[dict[str, Any]] = []
    for raw in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    n = len(rows)
    if n == 0:
        return {"total": 0, "reaction_count": None, "comment_count": None, "share_count": None}
    return {
        "total": n,
        "reaction_count": round(sum(1 for r in rows if r.get("reaction_count") is not None) / n, 4),
        "comment_count": round(sum(1 for r in rows if r.get("comment_count") is not None) / n, 4),
        "share_count": round(sum(1 for r in rows if r.get("share_count") is not None) / n, 4),
    }


def _count_dash_only(jsonl_path: Path) -> int:
    if not jsonl_path.exists():
        return 0
    cnt = 0
    for raw in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("media_missing_reason") == "dash_only":
            cnt += 1
    return cnt


def _write_summary(
    *,
    profile_dir: Path,
    target: ProfileTarget,
    header_res: HeaderResult,
    profile_id: str,
    sections: dict[str, dict[str, Any]],
    max_items: int | None,
    skip_media: bool,
    checkpoint: CheckpointStore | None = None,
) -> dict[str, Any]:
    posts_count = int(sections.get("posts", {}).get("total_items", 0))
    reels_count = int(sections.get("reels", {}).get("total_items", 0))
    stop_reasons = {name: data["stop_reason"] for name, data in sections.items()}
    confirmation_paths = {
        name: data.get("confirmation_path")
        for name, data in sections.items()
        if data.get("confirmation_path")
    }

    gaps: list[str] = []
    if header_res.availability != ProfileAvailability.OK:
        gaps.append(f"Profile availability: {header_res.availability.value}")
    for sec_name, data in sections.items():
        reason = data.get("stop_reason")
        if reason and reason != StopReason.END_OF_FEED.value:
            gaps.append(f"{sec_name} stopped early: {reason}")
    if skip_media:
        gaps.append("Media download skipped (--skip-media)")

    posts_fill = _compute_count_fill_rate(profile_dir / "posts.jsonl")
    reels_fill = _compute_count_fill_rate(profile_dir / "reels.jsonl")
    count_fill_rate: dict[str, dict[str, Any]] = {
        "posts": posts_fill,
        "reels": reels_fill,
    }
    for sec_name, fill in count_fill_rate.items():
        if sec_name in sections and isinstance(sections[sec_name], dict):
            sections[sec_name]["count_fill_rate"] = fill
        total_n = int(fill.get("total") or 0)
        if total_n > 0:
            missing_parts = [
                f"{field}={int(round(fill[field] * 100))}%"
                for field in ("reaction_count", "comment_count", "share_count")
                if fill.get(field) is not None and float(fill[field]) < 1.0
            ]
            if missing_parts:
                hint = " (run --repair to backfill)" if sec_name == "reels" else ""
                gaps.append(
                    f"{sec_name}: incomplete engagement counts ({', '.join(missing_parts)}; "
                    f"stored null with counts_missing_reason='not_in_response'{hint})"
                )

    media_counts = (
        checkpoint.get_media_status_counts(profile_id)
        if checkpoint is not None
        else {"overall": {"done": 0, "failed": 0, "expired": 0, "pending": 0}, "by_section": {}}
    )
    expired_n = int(media_counts["overall"].get("expired", 0))
    failed_n = int(media_counts["overall"].get("failed", 0))
    if expired_n > 0:
        gaps.append(f"media: {expired_n} signed URL(s) expired (HTTP 403/410 — run --repair-media to backfill)")
    if failed_n > 0:
        gaps.append(f"media: {failed_n} asset download(s) failed — re-run with --resume to retry")
    dash_reels = _count_dash_only(profile_dir / "reels.jsonl")
    if dash_reels > 0:
        gaps.append(f"reels: {dash_reels} video(s) are dash_only (no progressive MP4 URL or ffmpeg missing)")

    summary: dict[str, Any] = {
        "profile_id": profile_id,
        "profile_key": header_res.profile_key,
        "canonical_url": target.canonical_url,
        "availability": header_res.availability.value,
        "header_source": header_res.source,
        "skip_media": skip_media,
        "counts": {
            "posts": posts_count,
            "reels": reels_count,
            "about": len(header_res.profile.about),
        },
        "count_fill_rate": count_fill_rate,
        "media_counts": media_counts,
        "stop_reasons": stop_reasons,
        "confirmation_paths": confirmation_paths,
        "sections": sections,
        "expected_vs_captured": {
            "posts": {"expected": max_items, "captured": posts_count},
            "reels": {"expected": max_items, "captured": reels_count},
            "followers": {
                "expected": header_res.profile.follower_count,
                "captured": header_res.profile.follower_count,
            },
        },
        "gaps": gaps,
    }
    profile_dir.mkdir(parents=True, exist_ok=True)
    summary_path = profile_dir / "summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary


async def crawl_profile(
    url: str,
    *,
    session: Any,
    checkpoint: CheckpointStore,
    cfg: CrawlerConfig,
    humanizer: Humanizer,
    max_items: int | None = None,
    resume: bool = True,
    repair: bool = False,
    repair_media: bool = False,
    skip_media: bool = False,
    downloader: MediaDownloader | None = None,
    end_confirm_scrolls: int | None = None,
    wait_timeout: float = 4.0,
    sleep_fn: Any = asyncio.sleep,
) -> dict[str, Any]:
    """Run resolve -> header -> posts -> reels sequentially (or selective repair modes)."""
    target = await resolve(url, session)
    output_root = Path(cfg.paths.output_dir)
    active_downloader = None if skip_media else downloader

    expired_rows: list[dict[str, Any]] = []
    expired_item_ids: set[str] = set()
    expired_sections: set[str] = set()
    if repair_media:
        cached = _load_existing_header_result(target, output_root)
        lookup_pid = target.profile_id or (cached.profile.id if cached else None) or target.slug
        if lookup_pid:
            expired_rows = checkpoint.get_media_by_status(lookup_pid, "expired")
            expired_item_ids = {str(r["item_id"]) for r in expired_rows if r.get("item_id")}
            expired_sections = {str(r.get("section_name") or "") for r in expired_rows}

    if repair or (repair_media and "header" not in expired_sections):
        header_res = _load_existing_header_result(target, output_root)
        if header_res is None:
            header_res = await crawl_header(
                target,
                session,
                checkpoint,
                output_dir=output_root,
                humanizer=humanizer,
                resume=False,
                downloader=active_downloader,
                force_media_retry=repair_media,
            )
    else:
        header_res = await crawl_header(
            target,
            session,
            checkpoint,
            output_dir=output_root,
            humanizer=humanizer,
            resume=False if repair_media else resume,
            downloader=active_downloader,
            force_media_retry=repair_media,
        )

    profile_dir = header_res.profile_json_path.parent
    profile_id = target.profile_id or header_res.profile.id or header_res.profile_key
    sections: dict[str, dict[str, Any]] = {}

    if repair_media and not expired_rows:
        expired_rows = checkpoint.get_media_by_status(profile_id, "expired")
        expired_item_ids = {str(r["item_id"]) for r in expired_rows if r.get("item_id")}
        expired_sections = {str(r.get("section_name") or "") for r in expired_rows}

    def _preserve_existing_section(sec_name: str, item_type: str) -> None:
        summary_path = profile_dir / "summary.json"
        if summary_path.exists():
            existing_sum = json.loads(summary_path.read_text(encoding="utf-8"))
            existing_sec = (existing_sum.get("sections") or {}).get(sec_name)
            if isinstance(existing_sec, dict):
                sections[sec_name] = dict(existing_sec)
                return
        cnt = len(checkpoint.get_items(profile_id, item_type))
        st = checkpoint.get_resume_state(profile_id, sec_name)
        sections[sec_name] = {
            "stop_reason": (st.stop_reason if st and st.stop_reason else "SKIPPED_REPAIR"),
            "new_items": 0,
            "total_items": cnt,
            "scrolls": 0,
            "skipped_done": True,
            "last_cursor": st.last_cursor if st else None,
            "confirmation_path": None,
        }

    if repair:
        _preserve_existing_section("posts", "post")
        section_specs: list[tuple[str, str, Any, dict[str, Any]]] = [
            ("reels", "reel", crawl_reels, {}),
        ]
        effective_resume = False
    elif repair_media:
        target_secs = {s for s in expired_sections if s in ("posts", "reels")}
        if not target_secs and expired_rows:
            target_secs = {"posts", "reels"}
        section_specs = []
        if "posts" in target_secs:
            section_specs.append(
                ("posts", "post", crawl_posts, {"force_media_retry": True, "repair_media_ids": expired_item_ids})
            )
        else:
            _preserve_existing_section("posts", "post")
        if "reels" in target_secs:
            section_specs.append(
                ("reels", "reel", crawl_reels, {"force_media_retry": True, "repair_media_ids": expired_item_ids})
            )
        else:
            _preserve_existing_section("reels", "reel")
        effective_resume = False
    else:
        if header_res.availability in (ProfileAvailability.PRIVATE, ProfileAvailability.UNAVAILABLE):
            for sec_name in ("posts", "reels"):
                sections[sec_name] = {
                    "stop_reason": header_res.availability.value,
                    "new_items": 0,
                    "total_items": 0,
                    "scrolls": 0,
                    "skipped_done": False,
                    "last_cursor": None,
                }
            return _write_summary(
                profile_dir=profile_dir,
                target=target,
                header_res=header_res,
                profile_id=profile_id,
                sections=sections,
                max_items=max_items,
                skip_media=skip_media,
                checkpoint=checkpoint,
            )

        section_specs = [
            ("posts", "post", crawl_posts, {"initial_batches": header_res.initial_batches}),
            ("reels", "reel", crawl_reels, {}),
        ]
        effective_resume = resume

    for sec_name, item_type, fn, extra_kwargs in section_specs:
        try:
            result = await fn(
                target,
                profile_id,
                session,
                checkpoint,
                profile_dir=profile_dir,
                config=cfg,
                humanizer=humanizer,
                max_items=max_items,
                resume=effective_resume,
                end_confirm_scrolls=end_confirm_scrolls,
                wait_timeout=wait_timeout,
                sleep_fn=sleep_fn,
                downloader=active_downloader,
                **extra_kwargs,
            )
            sections[sec_name] = _section_dict(result)
        except CrawlBlocked:
            sections[sec_name] = _fallback_section_dict(
                checkpoint,
                profile_id,
                sec_name,
                item_type,
                StopReason.BLOCK,
            )
            _write_summary(
                profile_dir=profile_dir,
                target=target,
                header_res=header_res,
                profile_id=profile_id,
                sections=sections,
                max_items=max_items,
                skip_media=skip_media,
                checkpoint=checkpoint,
            )
            raise
        except (KeyboardInterrupt, asyncio.CancelledError):
            sections[sec_name] = _fallback_section_dict(
                checkpoint,
                profile_id,
                sec_name,
                item_type,
                StopReason.INTERRUPTED,
            )
            _write_summary(
                profile_dir=profile_dir,
                target=target,
                header_res=header_res,
                profile_id=profile_id,
                sections=sections,
                max_items=max_items,
                skip_media=skip_media,
                checkpoint=checkpoint,
            )
            raise

    return _write_summary(
        profile_dir=profile_dir,
        target=target,
        header_res=header_res,
        profile_id=profile_id,
        sections=sections,
        max_items=max_items,
        skip_media=skip_media,
        checkpoint=checkpoint,
    )


async def run_crawl(
    urls: list[str],
    cfg: CrawlerConfig,
    *,
    max_items: int | None = None,
    resume: bool = True,
    repair: bool = False,
    repair_media: bool = False,
    skip_media: bool = False,
    session: Any | None = None,
    checkpoint: CheckpointStore | None = None,
    humanizer: Humanizer | None = None,
    downloader: MediaDownloader | None = None,
    media_transport: Any | None = None,
    end_confirm_scrolls: int | None = None,
    wait_timeout: float = 4.0,
    sleep_fn: Any = asyncio.sleep,
) -> tuple[int, list[dict[str, Any]]]:
    """Orchestrate sequential crawling over one or more URLs with pacing and checkpointing."""
    own_checkpoint = checkpoint is None
    store = checkpoint or CheckpointStore(Path(cfg.paths.checkpoint_db))
    hum = humanizer or Humanizer(
        pacing=cfg.pacing,
        rate_limiter=TokenBucketRateLimiter.from_config(cfg.limits, sleep_fn=sleep_fn),
        sleep_fn=sleep_fn,
    )
    own_downloader = (not skip_media) and downloader is None
    dl: MediaDownloader | None = None
    if not skip_media:
        dl = downloader or MediaDownloader.from_config(store, cfg, transport=media_transport, sleep_fn=sleep_fn)
    summaries: list[dict[str, Any]] = []

    try:
        if session is not None:
            exit_code, summaries = await _run_urls_in_session(
                urls=urls,
                session=session,
                checkpoint=store,
                cfg=cfg,
                humanizer=hum,
                max_items=max_items,
                resume=resume,
                repair=repair,
                repair_media=repair_media,
                skip_media=skip_media,
                downloader=dl,
                end_confirm_scrolls=end_confirm_scrolls,
                wait_timeout=wait_timeout,
                sleep_fn=sleep_fn,
            )
            return exit_code, summaries

        async with open_session(cfg) as live_session:
            exit_code, summaries = await _run_urls_in_session(
                urls=urls,
                session=live_session,
                checkpoint=store,
                cfg=cfg,
                humanizer=hum,
                max_items=max_items,
                resume=resume,
                repair=repair,
                repair_media=repair_media,
                skip_media=skip_media,
                downloader=dl,
                end_confirm_scrolls=end_confirm_scrolls,
                wait_timeout=wait_timeout,
                sleep_fn=sleep_fn,
            )
            return exit_code, summaries
    except (KeyboardInterrupt, asyncio.CancelledError):
        store.flush()
        return 130, summaries
    finally:
        if own_downloader and dl is not None:
            await dl.aclose()
        store.flush()
        if own_checkpoint:
            store.close()


def _load_existing_header_result(target: ProfileTarget, output_root: Path) -> HeaderResult | None:
    """Reuse an already-saved profile.json for --repair mode so header/posts need not re-run."""
    candidates: list[Path] = []
    for key in (target.profile_id, target.slug):
        if key:
            candidates.append(output_root / key / "profile.json")
    if output_root.is_dir():
        for sum_path in sorted(output_root.glob("*/summary.json")):
            try:
                sdata = json.loads(sum_path.read_text(encoding="utf-8"))
                if sdata.get("canonical_url") == target.canonical_url:
                    candidates.append(sum_path.parent / "profile.json")
            except (OSError, json.JSONDecodeError):
                continue

    for pjson in candidates:
        if pjson.exists():
            prof = Profile.model_validate_json(pjson.read_text(encoding="utf-8"))
            shot = pjson.parent / "screenshots" / "landing.png"
            return HeaderResult(
                profile=prof,
                profile_key=pjson.parent.name,
                availability=ProfileAvailability.OK,
                source="cached",
                profile_json_path=pjson,
                screenshot_path=shot if shot.exists() else None,
                initial_batches=[],
            )
    return None


async def _run_urls_in_session(
    *,
    urls: list[str],
    session: Any,
    checkpoint: CheckpointStore,
    cfg: CrawlerConfig,
    humanizer: Humanizer,
    max_items: int | None,
    resume: bool,
    repair: bool,
    repair_media: bool,
    skip_media: bool,
    downloader: MediaDownloader | None,
    end_confirm_scrolls: int | None,
    wait_timeout: float,
    sleep_fn: Any,
) -> tuple[int, list[dict[str, Any]]]:
    summaries: list[dict[str, Any]] = []
    for idx, url in enumerate(urls):
        try:
            summary = await crawl_profile(
                url,
                session=session,
                checkpoint=checkpoint,
                cfg=cfg,
                humanizer=humanizer,
                max_items=max_items,
                resume=resume,
                repair=repair,
                repair_media=repair_media,
                skip_media=skip_media,
                downloader=downloader,
                end_confirm_scrolls=end_confirm_scrolls,
                wait_timeout=wait_timeout,
                sleep_fn=sleep_fn,
            )
            summaries.append(summary)
        except CrawlBlocked as exc:
            logger.error("Crawl blocked (%s) on %s: %s", exc.state.value, url, exc)
            print(
                f"[BLOCKED] {exc.state.value} on {url}: checkpoint saved, aborting cleanly.",
                file=sys.stderr,
            )
            return 2, summaries
        except (KeyboardInterrupt, asyncio.CancelledError):
            checkpoint.flush()
            logger.warning("Crawl interrupted on %s; checkpoint flushed.", url)
            print("[INTERRUPTED] Checkpoint flushed; exiting cleanly.", file=sys.stderr)
            return 130, summaries

        if idx < len(urls) - 1:
            delay = sample_cooldown(cfg.pacing.cooldown)
            logger.info("Inter-profile cooldown: %.1fs", delay)
            await sleep_fn(delay)

    return 0, summaries


def main(argv: list[str] | None = None) -> int:
    """Validate startup configuration/guards and dispatch crawl execution."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    try:
        enforce_cooldown_guard(
            cfg.pacing.cooldown,
            allow_fast=args.allow_fast,
            mode="safe",
        )
    except CooldownFloorError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    if args.allow_fast:
        print(
            "[WARNING] --allow-fast enabled: sub-120s cooldowns increase block/checkpoint risk.",
            file=sys.stderr,
        )

    if args.check_only:
        return 0

    try:
        urls = _load_target_urls(args.url, args.urls_file)
    except FileNotFoundError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    if not urls:
        print("[ERROR] Provide --url or --urls-file (or pass --check-only).", file=sys.stderr)
        return 2

    try:
        exit_code, _ = asyncio.run(
            run_crawl(
                urls,
                cfg,
                max_items=args.max_items,
                resume=args.resume,
                repair=args.repair,
                repair_media=args.repair_media,
                skip_media=args.skip_media,
            )
        )
        return exit_code
    except KeyboardInterrupt:
        print("[INTERRUPTED] Checkpoint flushed; exiting cleanly.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
