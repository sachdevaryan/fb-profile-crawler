"""Input URL resolution and target profile/video normalization."""

from __future__ import annotations

import logging
from enum import Enum
from typing import Any, Literal
from urllib.parse import parse_qs, urlencode, urlparse

from pydantic import BaseModel

from crawler.blockdetect import check_page_state
from crawler.models import OwnerRef
from crawler.parsers.graphql import parse_video_owner

logger = logging.getLogger(__name__)


class UrlKind(str, Enum):
    """Classification of an incoming Facebook URL."""

    VANITY_PROFILE = "VANITY_PROFILE"
    PROFILE_ID = "PROFILE_ID"
    REEL = "REEL"
    VIDEO = "VIDEO"
    WATCH = "WATCH"
    UNKNOWN = "UNKNOWN"


class ProfileTarget(BaseModel):
    """Canonical resolved profile target ready for crawling or classification."""

    canonical_url: str
    profile_id: str | None = None
    slug: str | None = None
    source: Literal["url", "ssr", "graphql"]
    kind: UrlKind


_FB_HOSTS = {
    "facebook.com",
    "www.facebook.com",
    "m.facebook.com",
    "mbasic.facebook.com",
    "web.facebook.com",
    "fb.watch",
}
_PROFILE_TAB_SUFFIXES = {
    "reels",
    "reels_tab",
    "videos",
    "photos",
    "about",
    "friends",
    "followers",
    "following",
    "live_videos",
    "map",
    "mentions",
}
_IGNORED_SEGMENTS = {"login", "login.php", "checkpoint", "share", "help", "reg"}


def classify_url(url: str) -> UrlKind:
    """Classify a Facebook URL into VANITY_PROFILE, PROFILE_ID, REEL, VIDEO, WATCH, or UNKNOWN."""
    raw = url.strip()
    if not raw:
        return UrlKind.UNKNOWN

    parsed = urlparse(raw)
    host = parsed.netloc.lower()
    if host not in _FB_HOSTS:
        return UrlKind.UNKNOWN

    if host == "fb.watch":
        return UrlKind.WATCH

    segments = [seg for seg in parsed.path.strip("/").lower().split("/") if seg]
    qs = parse_qs(parsed.query)

    if not segments:
        return UrlKind.UNKNOWN

    if segments[0] == "reel":
        return UrlKind.REEL

    if segments[0] == "watch":
        return UrlKind.WATCH

    if "reels" in segments:
        idx = segments.index("reels")
        if idx + 1 < len(segments) and segments[idx + 1].isdigit():
            return UrlKind.REEL

    if "videos" in segments:
        idx = segments.index("videos")
        if idx + 1 < len(segments) and segments[idx + 1].isdigit():
            return UrlKind.VIDEO

    if segments[0] == "profile.php":
        id_vals = qs.get("id")
        if id_vals and id_vals[0].strip().isdigit():
            return UrlKind.PROFILE_ID
        return UrlKind.UNKNOWN

    if segments[0] == "people" and len(segments) >= 3 and segments[2].isdigit():
        return UrlKind.PROFILE_ID

    if segments[0] in _IGNORED_SEGMENTS:
        return UrlKind.UNKNOWN

    return UrlKind.VANITY_PROFILE


def normalize_profile_url(url: str) -> tuple[str, str | None, str | None]:
    """Strip tabs/tracking params and return (canonical_url, profile_id, slug)."""
    parsed = urlparse(url.strip())
    segments = [seg for seg in parsed.path.strip("/").split("/") if seg]
    qs = parse_qs(parsed.query)

    if segments and segments[0].lower() == "profile.php":
        profile_id = qs.get("id", [None])[0]
        if not profile_id:
            return f"https://www.facebook.com/profile.php", None, None
        clean_qs = urlencode({"id": profile_id})
        return f"https://www.facebook.com/profile.php?{clean_qs}", profile_id, None

    if len(segments) >= 3 and segments[0].lower() == "people" and segments[2].isdigit():
        pid = segments[2]
        return f"https://www.facebook.com/profile.php?id={pid}", pid, None

    if segments:
        if len(segments) > 1 and segments[-1].lower() in _PROFILE_TAB_SUFFIXES:
            segments = segments[:-1]
        slug = segments[0]
        return f"https://www.facebook.com/{slug}", None, slug

    return "https://www.facebook.com/", None, None


async def resolve(url: str, session: Any = None) -> ProfileTarget:
    """Resolve a profile or video URL into a canonical ProfileTarget."""
    kind = classify_url(url)
    if kind == UrlKind.UNKNOWN:
        raise ValueError(f"Unsupported or invalid Facebook URL: {url}")

    if kind in (UrlKind.VANITY_PROFILE, UrlKind.PROFILE_ID):
        canonical, profile_id, slug = normalize_profile_url(url)
        return ProfileTarget(
            canonical_url=canonical,
            profile_id=profile_id,
            slug=slug,
            source="url",
            kind=kind,
        )

    if session is None:
        raise ValueError(f"BrowserSession is required to resolve video URL: {url}")

    collector = session.collector
    page = session.page
    collector.drain()

    await page.goto(url, wait_until="domcontentloaded")
    batches = await collector.wait_for_new(timeout=5.0)
    await check_page_state(page, collector)

    owner_ref, owner_source = _pick_owner_from_batches(batches)
    if owner_ref is None and hasattr(page, "content"):
        html = await page.content()
        owner_ref = parse_video_owner(html)
        if owner_ref is not None:
            owner_source = "ssr"

    if owner_ref is None:
        raise ValueError(f"Could not resolve video owner for URL: {url}")

    logger.info(
        "Resolved video URL owner via %s: id=%s",
        owner_source,
        owner_ref.id,
    )
    target_url = owner_ref.url or f"https://www.facebook.com/profile.php?id={owner_ref.id}"
    canonical, norm_id, slug = normalize_profile_url(target_url)
    target_kind = classify_url(canonical)
    return ProfileTarget(
        canonical_url=canonical,
        profile_id=owner_ref.id or norm_id,
        slug=slug,
        source=owner_source or "ssr",
        kind=target_kind,
    )


def _pick_owner_from_batches(batches: list[Any]) -> tuple[OwnerRef | None, Literal["ssr", "graphql"] | None]:
    for preferred_source in ("ssr", "graphql"):
        for batch in batches:
            if getattr(batch, "source", None) == preferred_source and getattr(batch, "owner_ref", None) is not None:
                return batch.owner_ref, preferred_source
    return None, None
