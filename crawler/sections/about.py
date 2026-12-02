"""Crawler for profile About sections and sub-tabs."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from playwright.async_api import Error as PlaywrightError

from crawler.blockdetect import CrawlBlocked, check_page_state
from crawler.checkpoint import CheckpointStore
from crawler.config import CrawlerConfig
from crawler.humanize import Humanizer
from crawler.models import AboutSection, Profile
from crawler.parsers.graphql import _merge_models, extract_about_tab_urls, parse_about
from crawler.resolver import ProfileTarget, UrlKind
from crawler.sections.engine import SectionResult, StopReason
from crawler.session import CollectedBatch

logger = logging.getLogger(__name__)


def about_section_url(target: ProfileTarget) -> str:
    """Build the canonical About section URL for a resolved ProfileTarget."""
    if target.kind == UrlKind.PROFILE_ID and target.profile_id:
        return f"https://www.facebook.com/profile.php?id={target.profile_id}&sk=about"
    if target.slug:
        return f"https://www.facebook.com/{target.slug}/about"
    return f"{target.canonical_url.rstrip('/')}/about"


def _merge_about_section(base: AboutSection, incoming: AboutSection) -> AboutSection:
    merged = _merge_models(base, incoming)
    seen_vals: set[str] = set()
    values: list[str] = []
    for v in (*base.values, *incoming.values):
        if v not in seen_vals:
            seen_vals.add(v)
            values.append(v)

    fields: list[dict[str, str | None]] = list(base.fields)
    seen_keys = {(f.get("field_type"), f.get("value"), f.get("link_url")) for f in fields}
    for f in incoming.fields:
        key = (f.get("field_type"), f.get("value"), f.get("link_url"))
        if key not in seen_keys:
            seen_keys.add(key)
            fields.append(f)

    return merged.model_copy(update={"values": values, "fields": fields})


def _sync_profile_about(profile_json_path: Path, sections: list[AboutSection]) -> None:
    if not profile_json_path.exists():
        return
    try:
        prof = Profile.model_validate_json(profile_json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return

    bio_val = prof.bio
    cat_val = prof.category
    for sec in sections:
        for field in sec.fields:
            ftype = (field.get("field_type") or "").lower()
            val = field.get("value")
            if not bio_val and ftype == "bio" and val:
                bio_val = val
            if not cat_val and ftype == "category" and val:
                cat_val = val

    updated = prof.model_copy(
        update={
            "about": sections,
            "bio": bio_val,
            "category": cat_val,
        }
    )
    profile_json_path.write_text(
        json.dumps(updated.model_dump(mode="json"), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


async def _discover_dom_about_tabs(page: Any, target: ProfileTarget) -> list[str]:
    if not hasattr(page, "evaluate"):
        return []
    try:
        hrefs = await page.evaluate(
            """() => Array.from(document.querySelectorAll('a[href]')).map(a => a.href || '')"""
        )
    except (PlaywrightError, AttributeError, RuntimeError):
        return []
    if not isinstance(hrefs, list):
        return []
    marker = target.profile_id or target.slug or ""
    found: list[str] = []
    seen: set[str] = set()
    for raw in hrefs:
        if not isinstance(raw, str):
            continue
        if marker and marker not in raw:
            continue
        if any(tok in raw for tok in ("/directory_", "/about_", "sk=about_")):
            clean = raw.split("#", 1)[0]
            if clean not in seen:
                seen.add(clean)
                found.append(clean)
    return found


async def crawl_about(
    target: ProfileTarget,
    profile_id: str,
    session: Any,
    checkpoint: CheckpointStore,
    *,
    profile_dir: Path,
    config: CrawlerConfig,
    humanizer: Humanizer,
    resume: bool = True,
    wait_timeout: float = 4.0,
    sleep_fn: Any = asyncio.sleep,
    max_subtabs: int = 6,
    **_: Any,
) -> SectionResult:
    """Visit profile /about and sub-tabs, writing deduplicated about.json and updating profile.json."""
    del sleep_fn
    about_json_path = profile_dir / "about.json"
    resume_state = checkpoint.get_resume_state(profile_id, "about")
    if (
        resume
        and resume_state is not None
        and resume_state.status == "done"
        and resume_state.stop_reason == StopReason.END_OF_FEED.value
        and about_json_path.exists()
    ):
        existing_cnt = len(checkpoint.get_seen_ids(profile_id, "about")) or len(
            json.loads(about_json_path.read_text(encoding="utf-8"))
        )
        return SectionResult(
            section="about",
            stop_reason=StopReason.END_OF_FEED,
            new_items=0,
            total_items=existing_cnt,
            scrolls=0,
            skipped_done=True,
        )

    sections_by_id: dict[str, AboutSection] = {}
    if about_json_path.exists():
        try:
            for item in json.loads(about_json_path.read_text(encoding="utf-8")):
                sec = AboutSection.model_validate(item)
                sections_by_id[sec.id] = sec
        except (OSError, ValueError):
            pass

    profile_json_path = profile_dir / "profile.json"
    if profile_json_path.exists():
        try:
            prof = Profile.model_validate_json(profile_json_path.read_text(encoding="utf-8"))
            for sec in prof.about:
                existing = sections_by_id.get(sec.id)
                sections_by_id[sec.id] = sec if existing is None else _merge_about_section(existing, sec)
        except (OSError, ValueError):
            pass

    initial_count = len(sections_by_id)
    subtab_queue: list[str] = []
    visited_urls: set[str] = set()
    page = session.page
    collector = session.collector

    def _enqueue_tabs(urls: list[str]) -> None:
        for u in urls:
            norm = u.rstrip("/")
            if norm not in visited_urls and norm not in [x.rstrip("/") for x in subtab_queue]:
                subtab_queue.append(u)

    def _ingest_batches(batches: list[CollectedBatch]) -> None:
        for batch in batches:
            for sec in batch.about:
                existing = sections_by_id.get(sec.id)
                sections_by_id[sec.id] = sec if existing is None else _merge_about_section(existing, sec)

    async def _visit_and_collect(url: str) -> None:
        visited_urls.add(url.rstrip("/"))
        current_url = str(getattr(page, "url", "") or "").rstrip("/")
        if current_url != url.rstrip("/"):
            collector.drain()
            await page.goto(url, wait_until="domcontentloaded")
        batches = await collector.wait_for_new(timeout=wait_timeout)
        await humanizer.dwell()
        batches.extend(collector.drain())
        try:
            await check_page_state(page, collector)
        except CrawlBlocked:
            checkpoint.save_cursor(profile_id, "about", None, status="blocked", stop_reason=StopReason.BLOCK.value)
            raise
        _ingest_batches(batches)
        if hasattr(page, "content"):
            try:
                html = str(await page.content() or "")
                ssr_about, _ = parse_about(html, diagnostics_dir=None)
                for sec in ssr_about:
                    existing = sections_by_id.get(sec.id)
                    sections_by_id[sec.id] = sec if existing is None else _merge_about_section(existing, sec)
                _enqueue_tabs(extract_about_tab_urls(html))
            except (PlaywrightError, AttributeError, RuntimeError) as exc:
                logger.debug("Fallback page.content() about parse failed: %s", exc)
        _enqueue_tabs(await _discover_dom_about_tabs(page, target))

    main_about_url = about_section_url(target)
    subtabs_visited = 0
    try:
        await _visit_and_collect(main_about_url)
        subtabs_visited += 1
        while subtab_queue and subtabs_visited < max_subtabs:
            next_tab = subtab_queue.pop(0)
            if next_tab.rstrip("/") in visited_urls:
                continue
            await humanizer.pause_between_sections()
            await _visit_and_collect(next_tab)
            subtabs_visited += 1
    finally:
        sections_list = list(sections_by_id.values())
        profile_dir.mkdir(parents=True, exist_ok=True)
        about_json_path.write_text(
            json.dumps([s.model_dump(mode="json") for s in sections_list], indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        _sync_profile_about(profile_json_path, sections_list)
        for sec in sections_list:
            if checkpoint.is_item_seen(profile_id, "about", sec.id):
                checkpoint.merge_item(profile_id, "about", sec.id, sec)
            else:
                checkpoint.upsert_item(profile_id, "about", sec.id, sec)

    checkpoint.mark_section_done(profile_id, "about", stop_reason=StopReason.END_OF_FEED.value)
    return SectionResult(
        section="about",
        stop_reason=StopReason.END_OF_FEED,
        new_items=max(0, len(sections_by_id) - initial_count),
        total_items=len(sections_by_id),
        scrolls=subtabs_visited,
        skipped_done=False,
    )
