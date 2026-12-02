"""Crawler for profile Videos tab feed and progressive MP4 downloads."""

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
from crawler.sections.engine import SectionResult, run_section_scroll
from crawler.session import CollectedBatch

VIDEOS_CONNECTIONS = (
    "video_feed_unit_feed",
    "all_videos",
    "videos",
    "pageItems",
    "aggregated_fb_shorts",
)


def videos_section_url(target: ProfileTarget) -> str:
    """Build the canonical Videos tab URL for a resolved ProfileTarget."""
    if target.kind == UrlKind.PROFILE_ID and target.profile_id:
        return f"https://www.facebook.com/profile.php?id={target.profile_id}&sk=videos"
    if target.slug:
        return f"https://www.facebook.com/{target.slug}/videos"
    return f"{target.canonical_url.rstrip('/')}/videos"


def _extract_videos_for_profile(profile_id: str):
    def _extractor(batches: list[CollectedBatch]) -> tuple[list[Video], PageInfo]:
        """Merge Video items, backfill profile owner_id, and select latest PageInfo."""
        videos_by_id: dict[str, Video] = {}
        latest_pi = PageInfo()
        for batch in batches:
            for video in batch.videos:
                if not video.owner_id:
                    video = video.model_copy(update={"owner_id": profile_id})
                videos_by_id[video.id] = video
            if batch.page_info.end_cursor is not None or batch.page_info.has_next_page or batch.videos:
                latest_pi = batch.page_info
        return list(videos_by_id.values()), latest_pi

    return _extractor


async def crawl_videos(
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
    """Navigate to the profile Videos tab and crawl videos incrementally via ScrollEngine."""

    async def _download_batch(batch_items: list[Any]) -> list[Any]:
        if downloader is None:
            return []
        return await download_videos_media(
            batch_items,
            profile_id=profile_id,
            profile_dir=profile_dir,
            section_name="videos",
            downloader=downloader,
            force_retry=force_media_retry,
        )

    return await run_section_scroll(
        section_name="videos",
        item_type="video",
        section_url=videos_section_url(target),
        accepted_connections=VIDEOS_CONNECTIONS,
        extract_items=_extract_videos_for_profile(profile_id),
        profile_id=profile_id,
        profile_dir=profile_dir,
        session=session,
        checkpoint=checkpoint,
        config=config,
        humanizer=humanizer,
        max_items=max_items,
        resume=resume,
        end_confirm_scrolls=end_confirm_scrolls,
        wait_timeout=wait_timeout,
        sleep_fn=sleep_fn,
        download_batch_fn=_download_batch if downloader is not None else None,
        repair_media_ids=repair_media_ids,
    )
