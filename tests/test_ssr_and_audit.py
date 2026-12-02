"""Tests for SSR HTML blob extraction and Part A parser audit fixes."""

from pathlib import Path

from crawler.parsers import parse_header, parse_posts_page, parse_ssr_blobs

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def test_parse_ssr_blobs_extracts_header_intro_card_and_vanity() -> None:
    html = (FIXTURES / "ssr_page.html").read_text(encoding="utf-8")
    blobs = parse_ssr_blobs(html)
    assert len(blobs) == 1

    profiles, _ = parse_header(blobs)
    assert len(profiles) == 1
    p = profiles[0]
    assert p.id == "100000000000001"
    assert p.name == "Alex Example"
    assert p.username == "alex.example"
    assert p.follower_count == 5400
    assert p.profile_photo_url == "https://cdn.example.com/ssr_avatar.jpg"
    assert p.cover_photo_url == "https://cdn.example.com/ssr_cover.jpg"
    assert len(p.about) == 1
    assert p.about[0].section_type == "profile_intro_card"
    assert p.about[0].values == ["Example Studio"]


def test_parse_posts_page_skips_sponsored_ads() -> None:
    payload = [
        {
            "data": {
                "node": {
                    "timeline_list_feed_units": {
                        "edges": [
                            {
                                "node": {
                                    "__typename": "Story",
                                    "id": "story_ad",
                                    "post_id": "999001",
                                    "creation_time": 1700000000,
                                    "sponsored_data": {"ad_id": "12345"},
                                }
                            },
                            {
                                "node": {
                                    "__typename": "Story",
                                    "id": "story_real",
                                    "post_id": "999002",
                                    "creation_time": 1700000100,
                                    "permalink_url": "https://example.com/posts/999002",
                                }
                            },
                        ]
                    }
                }
            }
        }
    ]
    posts, _ = parse_posts_page(payload)
    assert [p.id for p in posts] == ["999002"]

