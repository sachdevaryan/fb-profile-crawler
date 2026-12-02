"""Unit tests for offline Facebook URL classification."""

from crawler.resolver import UrlKind, classify_url


def test_classify_url_distinguishes_profile_and_video_urls() -> None:
    assert classify_url("https://www.facebook.com/TinyTrouble3/reels/") == UrlKind.PROFILE
    assert classify_url("https://www.facebook.com/profile.php?id=61596767847159&sk=reels_tab") == UrlKind.PROFILE
    assert classify_url("https://www.facebook.com/digitalsophiaaa") == UrlKind.PROFILE
    assert classify_url("https://www.facebook.com/somepage/videos/") == UrlKind.PROFILE

    assert classify_url("https://www.facebook.com/reel/2371330576991472/") == UrlKind.VIDEO
    assert classify_url("https://www.facebook.com/watch/?v=123456789") == UrlKind.VIDEO
    assert classify_url("https://www.facebook.com/somepage/videos/123456789/") == UrlKind.VIDEO
    assert classify_url("https://fb.watch/xyz123/") == UrlKind.VIDEO

    assert classify_url("https://example.com/reel/123") == UrlKind.UNKNOWN
    assert classify_url("https://www.facebook.com/login/") == UrlKind.UNKNOWN

