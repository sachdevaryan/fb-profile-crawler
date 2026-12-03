"""Crawler for profile reels feed and metadata."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from crawler.checkpoint import CheckpointStore
from crawler.config import CrawlerConfig
from crawler.downloader import MediaDownloader, download_videos_media
from crawler.humanize import Humanizer
from crawler.models import PageInfo, Video
from crawler.resolver import ProfileTarget, UrlKind
from crawler.sections.engine import JsonlSectionWriter, ScrollEngine, SectionResult, goto_with_retry
from crawler.session import CollectedBatch


REELS_CONNECTIONS = ("aggregated_fb_shorts",)


def reels_section_url(target: ProfileTarget) -> str:
    """Build the canonical Reels tab URL for a resolved ProfileTarget."""
    if target.kind == UrlKind.PROFILE_ID and target.profile_id:
        return f"https://www.facebook.com/profile.php?id={target.profile_id}&sk=reels_tab"
    if target.slug:
        return f"https://www.facebook.com/{target.slug}/reels/"
    return f"{target.canonical_url.rstrip('/')}/reels/"


def _extract_reels_from_batches(batches: list[CollectedBatch]) -> tuple[list[Video], PageInfo]:
    """Merge Video/Reel items and choose the most recent PageInfo across batches."""
    reels_by_id: dict[str, Video] = {}
    latest_pi = PageInfo()
    for batch in batches:
        for video in batch.videos:
            reels_by_id[video.id] = video
        if batch.page_info.end_cursor is not None or batch.page_info.has_next_page or batch.videos:
            latest_pi = batch.page_info
    return list(reels_by_id.values()), latest_pi


async def crawl_reels(
    target: ProfileTarget,
    profile_id: str,
    session: Any,
    checkpoint: CheckpointStore,
    *,
    profile_dir: Path,
    config: CrawlerConfig,
    humanizer: Humanizer,
    max_items: int | None = None,
    resume: bool = True,
    end_confirm_scrolls: int | None = None,
    wait_timeout: float = 4.0,
    sleep_fn: Any = asyncio.sleep,
    downloader: MediaDownloader | None = None,
    force_media_retry: bool = False,
    repair_media_ids: set[str] | None = None,
) -> SectionResult:
    """Navigate to the profile Reels tab and crawl reels incrementally via ScrollEngine."""
    confirm_scrolls = config.limits.end_confirm_scrolls if end_confirm_scrolls is None else end_confirm_scrolls
    section_url = reels_section_url(target)
    writer = JsonlSectionWriter(profile_dir / "reels.jsonl", profile_dir / "reels.json")

    async def _download_batch(batch_items: list[Any]) -> list[Any]:
        if downloader is None:
            return []
        return await download_videos_media(
            batch_items,
            profile_id=profile_id,
            profile_dir=profile_dir,
            section_name="reels",
            downloader=downloader,
            force_retry=force_media_retry,
        )

    batch_hook = _download_batch if downloader is not None else None

    try:
        resume_state = checkpoint.get_resume_state(profile_id, "reels")
        if resume and resume_state is not None and resume_state.status == "done" and resume_state.stop_reason == "END_OF_FEED":
            engine = ScrollEngine(
                page=session.page,
                collector=session.collector,
                checkpoint=checkpoint,
                profile_id=profile_id,
                section_name="reels",
                item_type="reel",
                section_url=section_url,
                extract_items=_extract_reels_from_batches,
                humanizer=humanizer,
                stall_config=config.stall,
                max_items=max_items,
                max_scrolls=config.limits.max_scrolls_per_section,
                end_confirm_scrolls=confirm_scrolls,
                end_confirm_reload=config.limits.end_confirm_reload,
                end_confirm_reload_max_items=config.limits.end_confirm_reload_max_items,
                accepted_connections=REELS_CONNECTIONS,
                on_new_item=writer.append,
                on_merge_item=writer.merge_item,
                on_batch_saved=batch_hook,
                repair_media_ids=repair_media_ids,
                resume=True,
                wait_timeout=wait_timeout,
                sleep_fn=sleep_fn,
            )
            result = await engine.run()
            writer.finalize_json_array()
            return result

        current_url = str(getattr(session.page, "url", "") or "").rstrip("/")
        if current_url != section_url.rstrip("/"):
            session.collector.drain()
            await goto_with_retry(session.page, section_url, wait_until="domcontentloaded", sleep_fn=sleep_fn)
            for b in await session.collector.wait_for_new(timeout=wait_timeout):
                await session.collector.queue.put(b)

        engine = ScrollEngine(
            page=session.page,
            collector=session.collector,
            checkpoint=checkpoint,
            profile_id=profile_id,
            section_name="reels",
            item_type="reel",
            section_url=section_url,
            extract_items=_extract_reels_from_batches,
            humanizer=humanizer,
            stall_config=config.stall,
            max_items=max_items,
            max_scrolls=config.limits.max_scrolls_per_section,
            end_confirm_scrolls=confirm_scrolls,
            end_confirm_reload=config.limits.end_confirm_reload,
            end_confirm_reload_max_items=config.limits.end_confirm_reload_max_items,
            accepted_connections=REELS_CONNECTIONS,
            on_new_item=writer.append,
            on_merge_item=writer.merge_item,
            on_batch_saved=batch_hook,
            repair_media_ids=repair_media_ids,
            resume=resume,
            wait_timeout=wait_timeout,
            sleep_fn=sleep_fn,
        )
        result = await engine.run()
        writer.finalize_json_array()
        return result
    finally:
        writer.close()
