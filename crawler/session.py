"""Playwright browser and persistent session lifecycle management."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs

from playwright.async_api import BrowserContext, Page, Response, async_playwright
from playwright.async_api import Error as PlaywrightError

from crawler.blockdetect import extract_graphql_errors
from crawler.config import CrawlerConfig
from crawler.models import (
    AboutSection,
    OwnerRef,
    PageInfo,
    Photo,
    Post,
    Profile,
    Video,
)
from crawler.parsers.graphql import (
    extract_all_page_infos,
    find_nodes,
    parse_about,
    parse_header,
    parse_photos_page,
    parse_posts_page,
    parse_reels_page,
    parse_response,
    parse_video_owner,
)
from crawler.parsers.ssr import parse_ssr_blobs

logger = logging.getLogger(__name__)

DEFAULT_AUTH_DIR = Path(".auth/chrome-profile")
CHROME_CHANNEL = "chrome"
HEADLESS = False
VIEWPORT = {"width": 1366, "height": 850}
LOCALE = "en-US"
TIMEZONE_ID = "Asia/Kolkata"


@dataclass
class CollectedBatch:
    """Parsed output batch emitted by ResponseCollector (never holds raw bodies/cookies)."""

    source: Literal["graphql", "ssr"]
    friendly_name: str | None = None
    doc_id: str | None = None
    url: str = ""
    profiles: list[Profile] = field(default_factory=list)
    about: list[AboutSection] = field(default_factory=list)
    posts: list[Post] = field(default_factory=list)
    videos: list[Video] = field(default_factory=list)
    photos: list[Photo] = field(default_factory=list)
    owner_ref: OwnerRef | None = None
    page_info: PageInfo = field(default_factory=PageInfo)
    page_infos: list[PageInfo] = field(default_factory=list)
    error_codes: list[int] = field(default_factory=list)
    error_messages: list[str] = field(default_factory=list)


def _extract_doc_id_in_memory(post_data: str | None) -> str | None:
    """Extract doc_id from GraphQL post_data in memory without retaining post_data."""
    if not post_data:
        return None
    qs = parse_qs(post_data, keep_blank_values=False)
    if "doc_id" in qs and qs["doc_id"]:
        return qs["doc_id"][0]
    try:
        parsed = json.loads(post_data)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, dict) and parsed.get("doc_id") is not None:
        return str(parsed["doc_id"])
    return None


class ResponseCollector:
    """Context response listener that parses GraphQL and SSR documents immediately."""

    def __init__(self, *, max_error_history: int = 50) -> None:
        self.queue: asyncio.Queue[CollectedBatch] = asyncio.Queue()
        self.responses_seen: int = 0
        self.new_items_seen: int = 0
        self._seen_item_ids: set[str] = set()
        self._error_payloads: list[dict[str, Any]] = []
        self._max_error_history = max_error_history
        self._main_page: Any | None = None
        self._attached_context: Any | None = None

    def attach(self, context: BrowserContext, page: Page | None = None) -> None:
        """Attach this collector to Playwright BrowserContext response events."""
        self._main_page = page
        self._attached_context = context
        context.on("response", self.handle_response)

    def set_main_page(self, page: Page) -> None:
        """Update the active main page used for top-level document frame filtering."""
        self._main_page = page

    @property
    def recent_error_payloads(self) -> list[dict[str, Any]]:
        """Return sanitized recent GraphQL error payloads for blockdetect."""
        return list(self._error_payloads)

    def reset_counters(self) -> None:
        """Reset section-level observation counters without discarding queue state."""
        self.responses_seen = 0
        self.new_items_seen = 0

    def drain(self) -> list[CollectedBatch]:
        """Drain all parsed batches currently available in the queue."""
        batches: list[CollectedBatch] = []
        while True:
            try:
                batches.append(self.queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return batches

    async def wait_for_new(self, timeout: float = 5.0) -> list[CollectedBatch]:
        """Wait up to timeout seconds for at least one batch, then drain all ready batches."""
        existing = self.drain()
        if existing:
            return existing
        try:
            first = await asyncio.wait_for(self.queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return []
        return [first, *self.drain()]

    def _record_new_ids(self, batch: CollectedBatch) -> None:
        for item in (*batch.profiles, *batch.about, *batch.posts, *batch.videos, *batch.photos):
            if item.id not in self._seen_item_ids:
                self._seen_item_ids.add(item.id)
                self.new_items_seen += 1

    def _record_errors(self, codes: list[int], messages: list[str]) -> None:
        if not codes and not messages:
            return
        err_list: list[dict[str, Any]] = [{"code": c} for c in codes]
        err_list.extend({"message": m} for m in messages)
        self._error_payloads.append({"errors": err_list})
        if len(self._error_payloads) > self._max_error_history:
            self._error_payloads = self._error_payloads[-self._max_error_history :]

    async def handle_response(self, response: Response) -> None:
        """Read and parse GraphQL/SSR responses inside the handler, retaining no raw bodies."""
        req = response.request
        url = response.url

        if "/api/graphql" in url:
            await self._handle_graphql_response(response, req, url)
            return

        if getattr(req, "resource_type", None) == "document":
            await self._handle_document_response(response, req, url)

    async def _handle_graphql_response(self, response: Response, req: Any, url: str) -> None:
        headers = getattr(req, "headers", None) or {}
        friendly_name = headers.get("x-fb-friendly-name") if isinstance(headers, dict) else None
        doc_id = _extract_doc_id_in_memory(getattr(req, "post_data", None))

        try:
            body_bytes = await response.body()
        except (PlaywrightError, OSError) as exc:
            logger.debug("Dropped unreadable GraphQL response %s: %s", friendly_name or url, exc)
            return

        objs = parse_response(body_bytes.decode("utf-8", errors="replace"))
        del body_bytes

        codes, messages = extract_graphql_errors(objs)
        self._record_errors(codes, messages)

        batch = self._parse_graphql_objects(
            objs,
            friendly_name=friendly_name,
            doc_id=doc_id,
            url=url,
            error_codes=codes,
            error_messages=messages,
        )
        self.responses_seen += 1
        self._record_new_ids(batch)
        await self.queue.put(batch)

    async def _handle_document_response(self, response: Response, req: Any, url: str) -> None:
        if not url.startswith(("http://", "https://")):
            return
        try:
            if not req.is_navigation_request():
                return
            if self._main_page is not None and response.frame != self._main_page.main_frame:
                return
            body_bytes = await response.body()
        except (PlaywrightError, OSError) as exc:
            logger.debug("Dropped unreadable navigation document %s: %s", url, exc)
            return

        html = body_bytes.decode("utf-8", errors="replace")
        del body_bytes

        blobs = parse_ssr_blobs(html)
        del html

        profiles, page_info = parse_header(blobs, diagnostics_dir=None)
        about, _ = parse_about(blobs, diagnostics_dir=None)
        posts, post_pi = parse_posts_page(blobs, diagnostics_dir=None)
        videos, video_pi = parse_reels_page(blobs, diagnostics_dir=None)
        photos, photo_pi = parse_photos_page(blobs, diagnostics_dir=None)
        owner_ref = parse_video_owner(blobs)

        best_pi = next((pi for pi in (post_pi, video_pi, photo_pi, page_info) if pi.end_cursor or pi.has_next_page), page_info)
        tagged_infos = [
            pi.model_copy(update={"friendly_name": pi.friendly_name or "ssr"})
            for pi in (post_pi, video_pi, photo_pi, page_info)
            if pi.end_cursor or pi.has_next_page or pi.connection_key or pi.json_path
        ]
        batch = CollectedBatch(
            source="ssr",
            url=url,
            profiles=profiles,
            about=about,
            posts=posts,
            videos=videos,
            photos=photos,
            owner_ref=owner_ref,
            page_info=best_pi.model_copy(update={"friendly_name": best_pi.friendly_name or "ssr"}),
            page_infos=tagged_infos,
        )
        self.responses_seen += 1
        self._record_new_ids(batch)
        await self.queue.put(batch)

    def _parse_graphql_objects(
        self,
        objs: list[dict[str, Any]],
        *,
        friendly_name: str | None,
        doc_id: str | None,
        url: str,
        error_codes: list[int],
        error_messages: list[str],
    ) -> CollectedBatch:
        batch = CollectedBatch(
            source="graphql",
            friendly_name=friendly_name,
            doc_id=doc_id,
            url=url,
            error_codes=error_codes,
            error_messages=error_messages,
        )
        fname = friendly_name or ""

        def _finalize_batch() -> CollectedBatch:
            source_tag = friendly_name or "graphql"
            if batch.page_info.friendly_name is None and (
                batch.page_info.end_cursor is not None
                or batch.page_info.has_next_page
                or batch.page_info.connection_key is not None
                or batch.page_info.json_path is not None
            ):
                batch.page_info = batch.page_info.model_copy(update={"friendly_name": source_tag})
            all_tagged = extract_all_page_infos(objs, friendly_name=source_tag)
            if all_tagged:
                batch.page_infos = all_tagged
            elif batch.page_info.json_path or batch.page_info.connection_key or batch.page_info.end_cursor is not None:
                batch.page_infos = [batch.page_info]
            return batch

        if fname == "ProfileCometHeaderQuery":
            batch.profiles, batch.page_info = parse_header(objs)
            return _finalize_batch()

        if fname == "ProfileCometAboutAppSectionQuery":
            batch.about, batch.page_info = parse_about(objs)
            return _finalize_batch()

        if fname in ("ProfileCometTimelineFeedQuery", "ProfileCometTimelineFeedRefetchQuery"):
            batch.profiles, _ = parse_header(objs, diagnostics_dir=None)
            batch.posts, batch.page_info = parse_posts_page(objs)
            return _finalize_batch()

        if (
            fname
            in (
                "ProfileCometAppCollectionReelsRendererPaginationQuery",
                "FBUnifiedVideoContainerQuery",
                "FBUnifiedVideoRootWithEntrypointQuery",
                "ProfilePlusCometLiveVideosRootQuery",
            )
            or "VideosRendererPagination" in fname
            or "VideosPagination" in fname
            or "VideoCollection" in fname
        ):
            batch.videos, batch.page_info = parse_reels_page(objs)
            batch.owner_ref = parse_video_owner(objs)
            return _finalize_batch()

        if fname == "ProfileCometAppCollectionPhotosRendererPaginationQuery" or "PhotosRendererPagination" in fname:
            batch.photos, batch.page_info = parse_photos_page(objs)
            return _finalize_batch()

        if fname == "ProfileCometTilesFeedPaginationQuery":
            batch.about, about_pi = parse_about(objs, diagnostics_dir=None)
            batch.photos, photo_pi = parse_photos_page(objs, diagnostics_dir=None)
            batch.page_info = photo_pi if photo_pi.end_cursor else about_pi
            return _finalize_batch()

        if fname == "ProfileCometAppSectionFeedPaginationQuery":
            section_types = {
                sec.get("section_type")
                for sec in find_nodes(objs, required_keys=("section_type",))
                if sec.get("section_type")
            }
            if "REELS" in section_types or "VIDEOS" in section_types:
                batch.videos, batch.page_info = parse_reels_page(objs)
            elif "PHOTOS" in section_types:
                batch.photos, batch.page_info = parse_photos_page(objs)
            elif find_nodes(objs, typename="Photo"):
                batch.photos, batch.page_info = parse_photos_page(objs, diagnostics_dir=None)
            elif find_nodes(objs, typename="Video"):
                batch.videos, batch.page_info = parse_reels_page(objs, diagnostics_dir=None)
            return _finalize_batch()

        # Generic fallback when friendly_name is absent or unrecognized
        if find_nodes(objs, required_keys=("profile_header_renderer",)):
            batch.profiles, batch.page_info = parse_header(objs, diagnostics_dir=None)
        elif find_nodes(objs, required_keys=("profile_field_sections",)):
            batch.about, batch.page_info = parse_about(objs, diagnostics_dir=None)
        elif find_nodes(objs, required_keys=("timeline_list_feed_units",)):
            batch.posts, batch.page_info = parse_posts_page(objs, diagnostics_dir=None)
        elif (
            find_nodes(objs, required_keys=("aggregated_fb_shorts",))
            or find_nodes(objs, required_keys=("video_feed_unit_feed",))
            or any("FeedbackBar" in str(o.get("label") or "") for o in objs)
        ):
            batch.videos, batch.page_info = parse_reels_page(objs, diagnostics_dir=None)
        elif find_nodes(objs, typename="Photo"):
            batch.photos, batch.page_info = parse_photos_page(objs, diagnostics_dir=None)
        elif find_nodes(objs, typename="Video"):
            batch.videos, batch.page_info = parse_reels_page(objs, diagnostics_dir=None)

        return _finalize_batch()


@dataclass
class BrowserSession:
    """Active persistent Chrome session paired with a ResponseCollector."""

    context: BrowserContext
    page: Page
    collector: ResponseCollector
    config: CrawlerConfig


@asynccontextmanager
async def open_session(config: CrawlerConfig | None = None) -> AsyncIterator[BrowserSession]:
    """Open a persistent real-Chrome context with fixed fingerprint and attached collector."""
    cfg = config or CrawlerConfig()
    auth_dir = Path(cfg.paths.auth_dir)
    auth_dir.mkdir(parents=True, exist_ok=True)

    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=str(auth_dir),
            channel=cfg.browser.channel or CHROME_CHANNEL,
            headless=cfg.browser.headless if cfg.browser.headless is not None else HEADLESS,
            viewport={
                "width": cfg.browser.viewport_width or VIEWPORT["width"],
                "height": cfg.browser.viewport_height or VIEWPORT["height"],
            },
            locale=cfg.browser.locale or LOCALE,
            timezone_id=cfg.browser.timezone_id or TIMEZONE_ID,
            handle_sigint=False,
        )
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            page.set_default_navigation_timeout(cfg.browser.navigation_timeout_ms)
            collector = ResponseCollector()
            collector.attach(context, page=page)
            yield BrowserSession(context=context, page=page, collector=collector, config=cfg)
        finally:
            try:
                await context.close()
            except (PlaywrightError, OSError, RuntimeError) as exc:
                logger.debug("Ignored browser context close error during shutdown: %s", exc)
