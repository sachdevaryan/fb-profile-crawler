"""Input URL resolution and target profile/video normalization."""

from __future__ import annotations

from enum import Enum
from urllib.parse import parse_qs, urlparse


class UrlKind(str, Enum):
    """Classification of an incoming Facebook URL."""

    PROFILE = "PROFILE"
    VIDEO = "VIDEO"
    UNKNOWN = "UNKNOWN"


_FB_HOSTS = {
    "facebook.com",
    "www.facebook.com",
    "m.facebook.com",
    "mbasic.facebook.com",
    "web.facebook.com",
    "fb.watch",
}


def classify_url(url: str) -> UrlKind:
    """Classify a Facebook URL into PROFILE, VIDEO, or UNKNOWN offline."""
    raw = url.strip()
    if not raw:
        return UrlKind.UNKNOWN

    parsed = urlparse(raw)
    host = parsed.netloc.lower()
    if host not in _FB_HOSTS:
        return UrlKind.UNKNOWN

    if host == "fb.watch":
        return UrlKind.VIDEO

    path = parsed.path.strip("/")
    lower_path = path.lower()
    segments = [seg for seg in lower_path.split("/") if seg]
    qs = parse_qs(parsed.query)

    if not segments:
        return UrlKind.UNKNOWN

    if segments[0] == "reel":
        return UrlKind.VIDEO

    if segments[0] == "watch":
        return UrlKind.VIDEO

    if "videos" in segments:
        # /<user>/videos/<id> is a standalone video; /<user>/videos/ is the profile Videos tab
        vid_idx = segments.index("videos")
        if vid_idx + 1 < len(segments) and segments[vid_idx + 1].isdigit():
            return UrlKind.VIDEO
        return UrlKind.PROFILE

    if segments[0] == "profile.php":
        return UrlKind.PROFILE if qs.get("id") else UrlKind.UNKNOWN

    if segments[0] in ("login", "login.php", "checkpoint", "share", "help"):
        return UrlKind.UNKNOWN

    if segments[0] == "people" and len(segments) >= 3:
        return UrlKind.PROFILE

    return UrlKind.PROFILE
