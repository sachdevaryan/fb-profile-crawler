"""CLI entrypoint and Gate B2a crawl orchestration."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from crawler.blockdetect import CrawlBlocked, ProfileAvailability
from crawler.checkpoint import CheckpointStore
from crawler.config import CrawlerConfig, load_config
from crawler.downloader import MediaDownloader
from crawler.humanize import (
    CooldownFloorError,
    Humanizer,
    RateLimitBudgetExceeded,
    TokenBucketRateLimiter,
    enforce_cooldown_guard,
    sample_cooldown,
)
from crawler.models import Profile
from crawler.resolver import ProfileTarget, resolve
from crawler.sections.about import crawl_about
from crawler.sections.engine import SectionResult, StopReason
from crawler.sections.header import HeaderResult, crawl_header
from crawler.sections.photos import crawl_photos
from crawler.sections.posts import crawl_posts
from crawler.sections.reels import crawl_reels
from crawler.sections.videos import crawl_videos
from crawler.session import open_session

logger = logging.getLogger(__name__)
ALL_SECTIONS: tuple[str, ...] = ("about", "posts", "reels", "videos", "photos")


def parse_sections_arg(raw: str | Sequence[str] | None) -> tuple[str, ...]:
    """Validate and normalize requested profile sections into canonical order."""
    if raw is None:
        return ALL_SECTIONS
    if isinstance(raw, str):
        tokens = [t.strip().lower() for t in raw.split(",") if t.strip()]
    else:
        tokens = [str(t).strip().lower() for t in raw if str(t).strip()]
    if not tokens or tokens == ["all"]:
        return ALL_SECTIONS
    unknown = [t for t in tokens if t not in ALL_SECTIONS]
    if unknown:
        raise ValueError(f"Unknown section(s): {', '.join(unknown)}. Expected: all or {', '.join(ALL_SECTIONS)}")
    selected = [s for s in ALL_SECTIONS if s in tokens]
    return tuple(selected)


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
        "--sections",
        default="all",
        help="Sections to crawl: 'all' (default) or comma-separated subset of about,posts,reels,videos,photos",
    )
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
    about_count = int(sections.get("about", {}).get("total_items", len(header_res.profile.about)))
    about_json_path = profile_dir / "about.json"
    if "about" not in sections and about_json_path.exists():
        try:
            about_count = len(json.loads(about_json_path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            pass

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
    if "videos" in sections or (profile_dir / "videos.jsonl").exists():
        count_fill_rate["videos"] = _compute_count_fill_rate(profile_dir / "videos.jsonl")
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
    for vid_sec, vid_file in (("reels", "reels.jsonl"), ("videos", "videos.jsonl")):
        dash_cnt = _count_dash_only(profile_dir / vid_file)
        if dash_cnt > 0:
            gaps.append(f"{vid_sec}: {dash_cnt} video(s) are dash_only (no progressive MP4 URL or ffmpeg missing)")

    counts_map: dict[str, int] = {
        "posts": posts_count,
        "reels": reels_count,
        "about": about_count,
    }
    expected_vs_captured: dict[str, Any] = {
        "posts": {"expected": max_items, "captured": posts_count},
        "reels": {"expected": max_items, "captured": reels_count},
    }
    if "about" in sections:
        expected_vs_captured["about"] = {"expected": None, "captured": about_count}
    if "videos" in sections or (profile_dir / "videos.jsonl").exists():
        videos_count = int(sections.get("videos", {}).get("total_items", 0))
        counts_map["videos"] = videos_count
        expected_vs_captured["videos"] = {"expected": max_items, "captured": videos_count}
    if "photos" in sections or (profile_dir / "photos.jsonl").exists():
        photos_count = int(sections.get("photos", {}).get("total_items", 0))
        counts_map["photos"] = photos_count
        expected_vs_captured["photos"] = {"expected": max_items, "captured": photos_count}
    expected_vs_captured["followers"] = {
        "expected": header_res.profile.follower_count,
        "captured": header_res.profile.follower_count,
    }

    summary: dict[str, Any] = {
        "profile_id": profile_id,
        "profile_key": header_res.profile_key,
        "canonical_url": target.canonical_url,
        "availability": header_res.availability.value,
        "header_source": header_res.source,
        "skip_media": skip_media,
        "counts": counts_map,
        "count_fill_rate": count_fill_rate,
        "media_counts": media_counts,
        "stop_reasons": stop_reasons,
        "confirmation_paths": confirmation_paths,
        "sections": sections,
        "expected_vs_captured": expected_vs_captured,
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
    sections: Sequence[str] | None = None,
    downloader: MediaDownloader | None = None,
    end_confirm_scrolls: int | None = None,
    wait_timeout: float = 4.0,
    sleep_fn: Any = asyncio.sleep,
) -> dict[str, Any]:
    """Run resolve -> header -> selected profile sections sequentially (or selective repair modes)."""
    selected_sections = parse_sections_arg(sections)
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
    section_results: dict[str, dict[str, Any]] = {}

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
                section_results[sec_name] = dict(existing_sec)
                return
        cnt = len(checkpoint.get_items(profile_id, item_type))
        st = checkpoint.get_resume_state(profile_id, sec_name)
        section_results[sec_name] = {
            "stop_reason": (st.stop_reason if st and st.stop_reason else "SKIPPED_REPAIR"),
            "new_items": 0,
            "total_items": cnt,
            "scrolls": 0,
            "skipped_done": True,
            "last_cursor": st.last_cursor if st else None,
            "confirmation_path": None,
        }

    section_registry: dict[str, tuple[str, Any, dict[str, Any]]] = {
        "about": ("about", crawl_about, {}),
        "posts": ("post", crawl_posts, {"initial_batches": header_res.initial_batches}),
        "reels": ("reel", crawl_reels, {}),
        "videos": ("video", crawl_videos, {}),
        "photos": ("photo", crawl_photos, {}),
    }

    def _preserve_prior_sections(exclude: set[str]) -> None:
        summary_path = profile_dir / "summary.json"
        prior_secs: set[str] = set()
        if summary_path.exists():
            try:
                prior_secs = set((json.loads(summary_path.read_text(encoding="utf-8")).get("sections") or {}).keys())
            except (OSError, json.JSONDecodeError):
                prior_secs = set()
        for sec_name in ALL_SECTIONS:
            if sec_name not in exclude and (
                sec_name in prior_secs
                or (profile_dir / f"{sec_name}.jsonl").exists()
                or (profile_dir / f"{sec_name}.json").exists()
            ):
                _preserve_existing_section(sec_name, section_registry[sec_name][0])

    if repair:
        _preserve_prior_sections({"reels"})
        section_specs: list[tuple[str, str, Any, dict[str, Any]]] = [
            ("reels", "reel", crawl_reels, {}),
        ]
        effective_resume = False
    elif repair_media:
        scrollable = ("posts", "reels", "videos", "photos")
        target_secs = {s for s in expired_sections if s in scrollable}
        if not target_secs and expired_rows:
            target_secs = set(scrollable)
        section_specs = []
        for sec_name in scrollable:
            itype, fn, _ = section_registry[sec_name]
            if sec_name in target_secs:
                section_specs.append(
                    (sec_name, itype, fn, {"force_media_retry": True, "repair_media_ids": expired_item_ids})
                )
            elif sec_name in selected_sections or (profile_dir / f"{sec_name}.jsonl").exists():
                _preserve_existing_section(sec_name, itype)
        effective_resume = False
    else:
        if header_res.availability in (ProfileAvailability.PRIVATE, ProfileAvailability.UNAVAILABLE):
            for sec_name in selected_sections:
                section_results[sec_name] = {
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
                sections=section_results,
                max_items=max_items,
                skip_media=skip_media,
                checkpoint=checkpoint,
            )

        _preserve_prior_sections(set(selected_sections))
        section_specs = [
            (sec_name, *section_registry[sec_name])
            for sec_name in selected_sections
        ]
        effective_resume = resume

    for sec_idx, (sec_name, item_type, fn, extra_kwargs) in enumerate(section_specs):
        if sec_idx > 0:
            await humanizer.pause_between_sections()
        try:
            call_kwargs: dict[str, Any] = {
                "profile_dir": profile_dir,
                "config": cfg,
                "humanizer": humanizer,
                "resume": effective_resume,
                "wait_timeout": wait_timeout,
                "sleep_fn": sleep_fn,
                **extra_kwargs,
            }
            if sec_name != "about":
                call_kwargs.update(
                    {
                        "max_items": max_items,
                        "end_confirm_scrolls": end_confirm_scrolls,
                        "downloader": active_downloader,
                    }
                )
            result = await fn(target, profile_id, session, checkpoint, **call_kwargs)
            section_results[sec_name] = _section_dict(result)
        except CrawlBlocked:
            section_results[sec_name] = _fallback_section_dict(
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
                sections=section_results,
                max_items=max_items,
                skip_media=skip_media,
                checkpoint=checkpoint,
            )
            raise
        except (KeyboardInterrupt, asyncio.CancelledError):
            section_results[sec_name] = _fallback_section_dict(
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
                sections=section_results,
                max_items=max_items,
                skip_media=skip_media,
                checkpoint=checkpoint,
            )
            raise

    summary_obj = _write_summary(
        profile_dir=profile_dir,
        target=target,
        header_res=header_res,
        profile_id=profile_id,
        sections=section_results,
        max_items=max_items,
        skip_media=skip_media,
        checkpoint=checkpoint,
    )
    checkpoint.upsert_profile(
        profile_id,
        url=target.canonical_url,
        name=header_res.profile.name,
        status="done",
    )
    return summary_obj


async def run_crawl(
    urls: list[str],
    cfg: CrawlerConfig,
    *,
    max_items: int | None = None,
    resume: bool = True,
    repair: bool = False,
    repair_media: bool = False,
    skip_media: bool = False,
    allow_fast: bool = False,
    sections: Sequence[str] | None = None,
    session: Any | None = None,
    checkpoint: CheckpointStore | None = None,
    humanizer: Humanizer | None = None,
    downloader: MediaDownloader | None = None,
    media_transport: Any | None = None,
    end_confirm_scrolls: int | None = None,
    wait_timeout: float = 4.0,
    sleep_fn: Any = asyncio.sleep,
    clock_fn: Any = time.time,
) -> tuple[int, list[dict[str, Any]]]:
    """Orchestrate sequential crawling over one or more URLs with pacing, budget, and circuit breaker."""
    own_checkpoint = checkpoint is None
    store = checkpoint or CheckpointStore(Path(cfg.paths.checkpoint_db))
    prior_actions = store.get_daily_actions()
    if prior_actions >= cfg.limits.daily_action_budget:
        logger.error(
            "[BUDGET] Daily action budget exhausted (%d/%d); refusing to start.",
            prior_actions,
            cfg.limits.daily_action_budget,
        )
        print(
            f"[BUDGET] Daily action budget exhausted ({prior_actions}/{cfg.limits.daily_action_budget}); aborting.",
            file=sys.stderr,
        )
        _write_batch_summary(
            output_root=Path(cfg.paths.output_dir),
            results=[{"url": u, "status": "skipped_budget"} for u in urls],
            circuit_breaker_tripped=False,
            daily_actions_used=prior_actions,
            daily_action_budget=cfg.limits.daily_action_budget,
        )
        if own_checkpoint:
            store.close()
        return 2, []

    hum = humanizer or Humanizer(
        pacing=cfg.pacing,
        rate_limiter=TokenBucketRateLimiter.from_config(
            cfg.limits,
            initial_actions_today=prior_actions,
            on_action_callback=lambda c: store.add_daily_actions(c),
            sleep_fn=sleep_fn,
        ),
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
                allow_fast=allow_fast,
                sections=sections,
                downloader=dl,
                end_confirm_scrolls=end_confirm_scrolls,
                wait_timeout=wait_timeout,
                sleep_fn=sleep_fn,
                clock_fn=clock_fn,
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
                allow_fast=allow_fast,
                sections=sections,
                downloader=dl,
                end_confirm_scrolls=end_confirm_scrolls,
                wait_timeout=wait_timeout,
                sleep_fn=sleep_fn,
                clock_fn=clock_fn,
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


def _write_batch_summary(
    *,
    output_root: Path,
    results: list[dict[str, Any]],
    circuit_breaker_tripped: bool,
    daily_actions_used: int,
    daily_action_budget: int,
) -> dict[str, Any]:
    """Persist batch-level run status, circuit breaker state, and budget consumption."""
    output_root.mkdir(parents=True, exist_ok=True)
    completed = sum(1 for r in results if r.get("status") == "ok")
    blocked = sum(1 for r in results if r.get("status") == "blocked")
    interrupted = sum(1 for r in results if r.get("status") == "interrupted")
    payload: dict[str, Any] = {
        "generated_at": datetime.now(tz=timezone.utc).isoformat(),
        "total_urls": len(results),
        "completed": completed,
        "blocked": blocked,
        "interrupted": interrupted,
        "circuit_breaker_tripped": circuit_breaker_tripped,
        "daily_actions_used": daily_actions_used,
        "daily_action_budget": daily_action_budget,
        "results": results,
    }
    (output_root / "_batch_summary.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return payload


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
    allow_fast: bool,
    sections: Sequence[str] | None,
    downloader: MediaDownloader | None,
    end_confirm_scrolls: int | None,
    wait_timeout: float,
    sleep_fn: Any,
    clock_fn: Any,
) -> tuple[int, list[dict[str, Any]]]:
    summaries: list[dict[str, Any]] = []
    batch_results: list[dict[str, Any]] = []
    consecutive_blocks = 0
    any_blocked = False
    circuit_breaker_tripped = False
    output_root = Path(cfg.paths.output_dir)

    if urls and not allow_fast and cfg.limits.per_profile_cooldown_seconds > 0:
        last_done = checkpoint.get_last_profile_finished_epoch()
        if last_done is not None:
            elapsed = max(0.0, float(clock_fn()) - last_done)
            remaining = cfg.limits.per_profile_cooldown_seconds - elapsed
            if remaining > 0:
                logger.info("Respecting persisted inter-profile cooldown: %.1fs remaining", remaining)
                await sleep_fn(remaining)

    for idx, url in enumerate(urls):
        used_now = checkpoint.get_daily_actions()
        if used_now >= cfg.limits.daily_action_budget:
            logger.error("[BUDGET] Daily action budget exhausted mid-batch (%d/%d).", used_now, cfg.limits.daily_action_budget)
            print(
                f"[BUDGET] Daily action budget exhausted ({used_now}/{cfg.limits.daily_action_budget}); stopping batch.",
                file=sys.stderr,
            )
            batch_results.extend({"url": u, "status": "skipped_budget"} for u in urls[idx:])
            _write_batch_summary(
                output_root=output_root,
                results=batch_results,
                circuit_breaker_tripped=circuit_breaker_tripped,
                daily_actions_used=used_now,
                daily_action_budget=cfg.limits.daily_action_budget,
            )
            return 2, summaries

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
                sections=sections,
                downloader=downloader,
                end_confirm_scrolls=end_confirm_scrolls,
                wait_timeout=wait_timeout,
                sleep_fn=sleep_fn,
            )
            summaries.append(summary)
            consecutive_blocks = 0
            batch_results.append(
                {
                    "url": url,
                    "status": "ok",
                    "profile_id": summary.get("profile_id"),
                    "counts": summary.get("counts"),
                    "stop_reasons": summary.get("stop_reasons"),
                }
            )
        except RateLimitBudgetExceeded as exc:
            checkpoint.flush()
            logger.error("[BUDGET] %s on %s", exc, url)
            print(f"[BUDGET] {exc}; stopping batch cleanly.", file=sys.stderr)
            batch_results.append({"url": url, "status": "budget_exhausted", "reason": str(exc)})
            batch_results.extend({"url": u, "status": "skipped_budget"} for u in urls[idx + 1 :])
            _write_batch_summary(
                output_root=output_root,
                results=batch_results,
                circuit_breaker_tripped=circuit_breaker_tripped,
                daily_actions_used=checkpoint.get_daily_actions(),
                daily_action_budget=cfg.limits.daily_action_budget,
            )
            return 2, summaries
        except CrawlBlocked as exc:
            consecutive_blocks += 1
            any_blocked = True
            logger.error("Crawl blocked (%s) on %s: %s", exc.state.value, url, exc)
            print(
                f"[BLOCKED] {exc.state.value} on {url}: checkpoint saved ({consecutive_blocks}/{cfg.limits.circuit_breaker_consecutive_blocks}).",
                file=sys.stderr,
            )
            batch_results.append({"url": url, "status": "blocked", "reason": exc.state.value})
            if consecutive_blocks >= cfg.limits.circuit_breaker_consecutive_blocks:
                circuit_breaker_tripped = True
                logger.error(
                    "[CIRCUIT BREAKER] Tripped after %d consecutive blocked profiles; aborting remaining %d URLs.",
                    consecutive_blocks,
                    max(0, len(urls) - idx - 1),
                )
                print(
                    f"[CIRCUIT BREAKER] Tripped after {consecutive_blocks} consecutive blocked profiles; aborting batch.",
                    file=sys.stderr,
                )
                batch_results.extend({"url": u, "status": "skipped_circuit_breaker"} for u in urls[idx + 1 :])
                _write_batch_summary(
                    output_root=output_root,
                    results=batch_results,
                    circuit_breaker_tripped=True,
                    daily_actions_used=checkpoint.get_daily_actions(),
                    daily_action_budget=cfg.limits.daily_action_budget,
                )
                return 2, summaries
        except (KeyboardInterrupt, asyncio.CancelledError):
            checkpoint.flush()
            logger.warning("Crawl interrupted on %s; checkpoint flushed.", url)
            print("[INTERRUPTED] Checkpoint flushed; exiting cleanly.", file=sys.stderr)
            batch_results.append({"url": url, "status": "interrupted"})
            batch_results.extend({"url": u, "status": "skipped_interrupted"} for u in urls[idx + 1 :])
            _write_batch_summary(
                output_root=output_root,
                results=batch_results,
                circuit_breaker_tripped=circuit_breaker_tripped,
                daily_actions_used=checkpoint.get_daily_actions(),
                daily_action_budget=cfg.limits.daily_action_budget,
            )
            return 130, summaries

        if idx < len(urls) - 1:
            delay = sample_cooldown(cfg.pacing.cooldown)
            logger.info("Inter-profile cooldown: %.1fs", delay)
            await sleep_fn(delay)

    _write_batch_summary(
        output_root=output_root,
        results=batch_results,
        circuit_breaker_tripped=circuit_breaker_tripped,
        daily_actions_used=checkpoint.get_daily_actions(),
        daily_action_budget=cfg.limits.daily_action_budget,
    )
    return (2 if any_blocked else 0), summaries


def main(argv: list[str] | None = None) -> int:
    """Validate startup configuration/guards and dispatch crawl execution."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    try:
        selected_sections = parse_sections_arg(args.sections)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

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
                allow_fast=args.allow_fast,
                sections=selected_sections,
            )
        )
        return exit_code
    except KeyboardInterrupt:
        print("[INTERRUPTED] Checkpoint flushed; exiting cleanly.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
