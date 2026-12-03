"""Crawler for profile timeline posts and pagination."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from crawler.checkpoint import CheckpointStore
from crawler.config import CrawlerConfig
from crawler.downloader import MediaDownloader, download_posts_media
from crawler.humanize import Humanizer
from crawler.models import PageInfo, Post
from crawler.resolver import ProfileTarget, UrlKind
from crawler.sections.engine import JsonlSectionWriter, ScrollEngine, SectionResult, goto_with_retry
from crawler.session import CollectedBatch


POSTS_CONNECTIONS = ("timeline_list_feed_units",)


def posts_section_url(target: ProfileTarget) -> str:
    """Build the canonical timeline posts URL for a resolved ProfileTarget."""
    if target.kind == UrlKind.PROFILE_ID and target.profile_id:
        return f"https://www.facebook.com/profile.php?id={target.profile_id}"
    if target.slug:
        return f"https://www.facebook.com/{target.slug}"
    return target.canonical_url


def _extract_posts_from_batches(batches: list[CollectedBatch]) -> tuple[list[Post], PageInfo]:
    """Merge Post items and choose the most recent PageInfo across batches."""
    posts_by_id: dict[str, Post] = {}
    latest_pi = PageInfo()
    for batch in batches:
        for post in batch.posts:
            posts_by_id[post.id] = post
        if batch.page_info.end_cursor is not None or batch.page_info.has_next_page or batch.posts:
            latest_pi = batch.page_info
    return list(posts_by_id.values()), latest_pi


async def crawl_posts(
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
    initial_batches: list[CollectedBatch] | None = None,
    end_confirm_scrolls: int | None = None,
    wait_timeout: float = 4.0,
    sleep_fn: Any = asyncio.sleep,
    downloader: MediaDownloader | None = None,
    force_media_retry: bool = False,
    repair_media_ids: set[str] | None = None,
) -> SectionResult:
    """Navigate to the profile timeline and crawl posts incrementally via ScrollEngine."""
    confirm_scrolls = config.limits.end_confirm_scrolls if end_confirm_scrolls is None else end_confirm_scrolls
    section_url = posts_section_url(target)
    writer = JsonlSectionWriter(profile_dir / "posts.jsonl", profile_dir / "posts.json")

    async def _download_batch(batch_items: list[Any]) -> list[Any]:
        if downloader is None:
            return []
        return await download_posts_media(
            batch_items,
            profile_id=profile_id,
            profile_dir=profile_dir,
            downloader=downloader,
            force_retry=force_media_retry,
        )

    batch_hook = _download_batch if downloader is not None else None

    try:
        resume_state = checkpoint.get_resume_state(profile_id, "posts")
        if resume and resume_state is not None and resume_state.status == "done" and resume_state.stop_reason == "END_OF_FEED":
            engine = ScrollEngine(
                page=session.page,
                collector=session.collector,
                checkpoint=checkpoint,
                profile_id=profile_id,
                section_name="posts",
                item_type="post",
                section_url=section_url,
                extract_items=_extract_posts_from_batches,
                humanizer=humanizer,
                stall_config=config.stall,
                max_items=max_items,
                max_scrolls=config.limits.max_scrolls_per_section,
                end_confirm_scrolls=confirm_scrolls,
                end_confirm_reload=config.limits.end_confirm_reload,
                end_confirm_reload_max_items=config.limits.end_confirm_reload_max_items,
                accepted_connections=POSTS_CONNECTIONS,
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

        # Re-seed any initial post batches captured on landing if already on timeline URL
        current_url = str(getattr(session.page, "url", "") or "").rstrip("/")
        if initial_batches and current_url == section_url.rstrip("/"):
            for batch in initial_batches:
                if batch.posts:
                    await session.collector.queue.put(batch)
        elif current_url != section_url.rstrip("/"):
            session.collector.drain()
            await goto_with_retry(session.page, section_url, wait_until="domcontentloaded", sleep_fn=sleep_fn)
            for b in await session.collector.wait_for_new(timeout=wait_timeout):
                await session.collector.queue.put(b)

        engine = ScrollEngine(
            page=session.page,
            collector=session.collector,
            checkpoint=checkpoint,
            profile_id=profile_id,
            section_name="posts",
            item_type="post",
            section_url=section_url,
            extract_items=_extract_posts_from_batches,
            humanizer=humanizer,
            stall_config=config.stall,
            max_items=max_items,
            max_scrolls=config.limits.max_scrolls_per_section,
            end_confirm_scrolls=confirm_scrolls,
            end_confirm_reload=config.limits.end_confirm_reload,
            end_confirm_reload_max_items=config.limits.end_confirm_reload_max_items,
            accepted_connections=POSTS_CONNECTIONS,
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
