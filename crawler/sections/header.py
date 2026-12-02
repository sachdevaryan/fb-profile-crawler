"""Crawler for profile header metadata, bio summary, and landing screenshot."""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from playwright.async_api import Error as PlaywrightError

from crawler.blockdetect import (
    CrawlBlocked,
    ProfileAvailability,
    check_page_state,
    classify_profile_availability,
)
from crawler.checkpoint import CheckpointStore
from crawler.downloader import MediaDownloader, download_profile_media
from crawler.humanize import Humanizer
from crawler.models import Profile
from crawler.parsers.graphql import _merge_models, parse_header
from crawler.resolver import ProfileTarget
from crawler.session import CollectedBatch

logger = logging.getLogger(__name__)
_SAFE_DIR_RE = re.compile(r"[^A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class HeaderResult:
    """Output metadata produced by the header section crawler."""

    profile: Profile
    profile_key: str
    availability: ProfileAvailability
    source: str
    profile_json_path: Path
    screenshot_path: Path | None
    initial_batches: list[CollectedBatch]


def _sanitize_log_value(value: str | None) -> str:
    """Strip control/bidi characters so header log lines remain single-line and readable."""
    if not value:
        return "None"
    cleaned = "".join(
        " " if unicodedata.category(ch) in ("Cc", "Cf") else ch
        for ch in str(value)
    )
    return " ".join(cleaned.split()) or "None"


def _profile_key(target: ProfileTarget, profile: Profile | None) -> str:
    raw = (profile.id if profile else None) or target.profile_id or target.slug or "unknown"
    return _SAFE_DIR_RE.sub("_", raw).strip("_.") or "unknown"


def _merge_header_batches(batches: list[CollectedBatch]) -> tuple[Profile | None, str, int]:
    merged: Profile | None = None
    sources: set[str] = set()
    item_count = 0
    for batch in batches:
        item_count += len(batch.posts) + len(batch.videos) + len(batch.photos)
        if batch.profiles:
            sources.add(batch.source)
            for prof in batch.profiles:
                merged = prof if merged is None else _merge_models(merged, prof)
    if not sources:
        src = "none"
    elif sources == {"ssr", "graphql"}:
        src = "ssr+graphql"
    else:
        src = next(iter(sources))
    return merged, src, item_count


async def crawl_header(
    target: ProfileTarget,
    session: Any,
    checkpoint: CheckpointStore,
    *,
    output_dir: Path,
    humanizer: Humanizer,
    resume: bool = True,
    downloader: MediaDownloader | None = None,
    force_media_retry: bool = False,
) -> HeaderResult:
    """Extract profile header via SSR/GraphQL, reuse already-loaded page when possible."""
    page = session.page
    collector = session.collector

    batches = collector.drain()
    profile, source_label, item_count = _merge_header_batches(batches)

    # Reuse the already-loaded page when header data is present; otherwise navigate once
    if profile is None:
        current_url = str(getattr(page, "url", "") or "").rstrip("/")
        if current_url != target.canonical_url.rstrip("/"):
            await page.goto(target.canonical_url, wait_until="domcontentloaded")
        batches.extend(await collector.wait_for_new(timeout=5.0))
        await humanizer.dwell()
        batches.extend(collector.drain())
        profile, source_label, item_count = _merge_header_batches(batches)

    if profile is None and hasattr(page, "content"):
        try:
            html = await page.content()
            ssr_profiles, _ = parse_header(html, diagnostics_dir=None)
            if ssr_profiles:
                profile = ssr_profiles[0]
                source_label = "ssr"
        except (PlaywrightError, AttributeError, RuntimeError) as exc:
            logger.debug("Fallback page.content() header parse failed: %s", exc)

    try:
        await check_page_state(page, collector)
    except CrawlBlocked as exc:
        key = _profile_key(target, profile)
        checkpoint.upsert_profile(key, url=target.canonical_url, status=f"blocked:{exc.state.value}")
        checkpoint.save_cursor(key, "header", None, status="blocked", stop_reason="BLOCK")
        raise

    visible_text = ""
    if hasattr(page, "inner_text"):
        try:
            visible_text = str(await page.inner_text("body") or "")
        except (PlaywrightError, AttributeError, RuntimeError):
            visible_text = ""

    if profile is None:
        fallback_id = target.profile_id or target.slug or "unknown"
        profile = Profile(id=fallback_id, url=target.canonical_url)

    availability = classify_profile_availability(
        text=visible_text,
        has_header=True,
        item_count=item_count,
        feed_checked=False,
    )

    key = _profile_key(target, profile)
    profile_dir = output_dir / key
    profile_dir.mkdir(parents=True, exist_ok=True)
    if downloader is not None:
        profile = await download_profile_media(
            profile,
            profile_dir=profile_dir,
            downloader=downloader,
            force_retry=force_media_retry,
        )
    profile_json_path = profile_dir / "profile.json"
    profile_json_path.write_text(profile.model_dump_json(indent=2), encoding="utf-8")

    screenshot_path: Path | None = profile_dir / "screenshots" / "landing.png"
    if hasattr(page, "screenshot"):
        try:
            screenshot_path.parent.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(screenshot_path), full_page=False)
        except (PlaywrightError, OSError, AttributeError, RuntimeError) as exc:
            logger.warning("Failed to capture landing screenshot for %s: %s", key, exc)
            screenshot_path = None
    else:
        screenshot_path = None

    checkpoint.upsert_profile(key, url=target.canonical_url, name=profile.name, status=availability.value)
    checkpoint.mark_section_done(key, "header", stop_reason=availability.value)

    logger.info(
        "[%s:header] source=%s availability=%s name=%r",
        key,
        source_label.strip(),
        availability.value,
        _sanitize_log_value(profile.name),
    )
    return HeaderResult(
        profile=profile,
        profile_key=key,
        availability=availability,
        source=source_label,
        profile_json_path=profile_json_path,
        screenshot_path=screenshot_path,
        initial_batches=batches,
    )
