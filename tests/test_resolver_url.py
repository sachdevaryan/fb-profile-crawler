"""Unit tests for Facebook URL classification, normalization, and video owner resolution."""

import pytest

from crawler.models import OwnerRef
from crawler.resolver import UrlKind, classify_url, normalize_profile_url, resolve
from crawler.session import CollectedBatch, ResponseCollector


@pytest.mark.parametrize(
    ("url", "expected_kind", "expected_canonical"),
    [
        (
            "https://www.facebook.com/TinyTrouble3/reels/",
            UrlKind.VANITY_PROFILE,
            "https://www.facebook.com/TinyTrouble3",
        ),
        (
            "https://www.facebook.com/digitalsophiaaa/reels/",
            UrlKind.VANITY_PROFILE,
            "https://www.facebook.com/digitalsophiaaa",
        ),
        (
            "https://www.facebook.com/profile.php?id=61596767847159&sk=reels_tab",
            UrlKind.PROFILE_ID,
            "https://www.facebook.com/profile.php?id=61596767847159",
        ),
        (
            "https://www.facebook.com/Alexander.Blake5p/reels/",
            UrlKind.VANITY_PROFILE,
            "https://www.facebook.com/Alexander.Blake5p",
        ),
        (
            "https://www.facebook.com/profile.php?id=61596822062123&sk=reels_tab",
            UrlKind.PROFILE_ID,
            "https://www.facebook.com/profile.php?id=61596822062123",
        ),
        (
            "https://www.facebook.com/alexnazarovfilm/reels/",
            UrlKind.VANITY_PROFILE,
            "https://www.facebook.com/alexnazarovfilm",
        ),
        (
            "https://www.facebook.com/profile.php?id=100046911284829&sk=reels_tab",
            UrlKind.PROFILE_ID,
            "https://www.facebook.com/profile.php?id=100046911284829",
        ),
        (
            "https://www.facebook.com/profile.php?id=61595419017309&sk=reels_tab",
            UrlKind.PROFILE_ID,
            "https://www.facebook.com/profile.php?id=61595419017309",
        ),
        (
            "https://www.facebook.com/digitalsophiaaa/reels/?fbclid=IwAR123",
            UrlKind.VANITY_PROFILE,
            "https://www.facebook.com/digitalsophiaaa",
        ),
    ],
)
def test_classify_and_normalize_all_assignment_urls(
    url: str,
    expected_kind: UrlKind,
    expected_canonical: str,
) -> None:
    assert classify_url(url) == expected_kind
    canonical, _, _ = normalize_profile_url(url)
    assert canonical == expected_canonical


def test_classify_url_video_and_invalid_forms() -> None:
    assert classify_url("https://www.facebook.com/reel/2371330576991472/") == UrlKind.REEL
    assert classify_url("https://www.facebook.com/watch/?v=123456789") == UrlKind.WATCH
    assert classify_url("https://fb.watch/abc123/") == UrlKind.WATCH
    assert classify_url("https://www.facebook.com/somepage/videos/123456789/") == UrlKind.VIDEO
    assert classify_url("https://www.facebook.com/somepage/videos/") == UrlKind.VANITY_PROFILE
    assert classify_url("https://example.com/reel/123") == UrlKind.UNKNOWN
    assert classify_url("https://www.facebook.com/login/") == UrlKind.UNKNOWN


class _FakePage:
    def __init__(self, url: str, text: str = "Video page") -> None:
        self.url = url
        self._text = text
        self.visited: list[str] = []

    async def goto(self, target: str, wait_until: str = "domcontentloaded") -> None:
        self.visited.append(target)

    async def inner_text(self, selector: str) -> str:
        return self._text


class _FakeSession:
    def __init__(self, page: _FakePage, collector: ResponseCollector) -> None:
        self.page = page
        self.collector = collector


@pytest.mark.asyncio
async def test_resolve_profile_url_without_network_and_video_via_ssr_or_graphql() -> None:
    target = await resolve("https://www.facebook.com/TinyTrouble3/reels/", session=None)
    assert target.canonical_url == "https://www.facebook.com/TinyTrouble3"
    assert target.slug == "TinyTrouble3"
    assert target.source == "url"
    assert target.kind == UrlKind.VANITY_PROFILE

    collector = ResponseCollector()
    await collector.queue.put(
        CollectedBatch(
            source="ssr",
            url="https://www.facebook.com/reel/2371330576991472/",
            owner_ref=OwnerRef(
                id="61596822062123",
                name="Sample Owner",
                url="https://www.facebook.com/profile.php?id=61596822062123&sk=reels_tab",
            ),
        )
    )
    # Wait: drain() is called at start of resolve(), so put inside goto()!
    collector2 = ResponseCollector()

    class _PushOnGotoPage(_FakePage):
        async def goto(self, target: str, wait_until: str = "domcontentloaded") -> None:
            self.visited.append(target)
            await collector2.queue.put(
                CollectedBatch(
                    source="graphql",
                    friendly_name="FBUnifiedVideoContainerQuery",
                    url=target,
                    owner_ref=OwnerRef(
                        id="61596822062123",
                        name="Sample Owner",
                        url="https://www.facebook.com/sample.owner/reels/",
                    ),
                )
            )

    page = _PushOnGotoPage("https://www.facebook.com/reel/2371330576991472/")
    resolved = await resolve("https://www.facebook.com/reel/2371330576991472/", session=_FakeSession(page, collector2))
    assert resolved.canonical_url == "https://www.facebook.com/sample.owner"
    assert resolved.profile_id == "61596822062123"
    assert resolved.slug == "sample.owner"
    assert resolved.source == "graphql"
    assert resolved.kind == UrlKind.VANITY_PROFILE
