"""Tests covering Part A parser gaps: Page headers, reaction breakdowns, HD ranking, video owners, and diagnostics."""

import json
from pathlib import Path

from crawler.parsers import (
    parse_header,
    parse_posts_page,
    parse_reels_page,
    parse_video_owner,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def test_parse_header_reads_page_bio_and_delegate_page_category() -> None:
    raw = (FIXTURES / "page_header_sample.txt").read_text(encoding="utf-8")
    profiles, _ = parse_header(raw)

    assert len(profiles) == 1
    p = profiles[0]
    assert p.id == "60000000000001"
    assert p.name == "Creator Demo"
    assert p.username == "creatordemo"
    assert p.bio == "Bio from header_top_row"
    assert p.category == "Film director"
    assert p.follower_count == 431000


def test_parse_header_accepts_raw_ssr_html_directly() -> None:
    html = (FIXTURES / "ssr_page.html").read_text(encoding="utf-8")
    profiles, _ = parse_header(html)

    assert len(profiles) == 1
    assert profiles[0].id == "100000000000001"
    assert profiles[0].follower_count == 5400


def test_parse_posts_page_extracts_reaction_breakdown_without_shared_bleed() -> None:
    payload = [
        {
            "data": {
                "node": {
                    "timeline_list_feed_units": {
                        "edges": [
                            {
                                "node": {
                                    "__typename": "Story",
                                    "id": "story_react_1",
                                    "post_id": "555001",
                                    "creation_time": 1700050000,
                                    "permalink_url": "https://example.com/posts/555001",
                                    "comet_sections": {
                                        "content": {
                                            "story": {
                                                "attached_story": {
                                                    "post_id": "555999",
                                                    "top_reactions": {
                                                        "edges": [
                                                            {"node": {"localized_name": "Haha"}, "reaction_count": 999}
                                                        ]
                                                    },
                                                }
                                            }
                                        },
                                        "feedback": {
                                            "story": {
                                                "story_ufi_container": {
                                                    "story": {
                                                        "feedback_context": {
                                                            "feedback_target_with_context": {
                                                                "comet_ufi_summary_and_actions_renderer": {
                                                                    "feedback": {
                                                                        "reaction_count": {"count": 87},
                                                                        "top_reactions": {
                                                                            "edges": [
                                                                                {
                                                                                    "node": {"localized_name": "Like"},
                                                                                    "reaction_count": 83,
                                                                                },
                                                                                {
                                                                                    "node": {"localized_name": "Sad"},
                                                                                    "reaction_count": 4,
                                                                                },
                                                                            ]
                                                                        },
                                                                    }
                                                                }
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        },
                                    },
                                }
                            }
                        ]
                    }
                }
            }
        }
    ]
    posts, _ = parse_posts_page(payload, diagnostics_dir=None)
    assert len(posts) == 1
    assert posts[0].reaction_count == 87
    assert posts[0].reaction_breakdown == {"Like": 83, "Sad": 4}


def test_parse_reels_page_picks_hd_quality_and_correlates_unified_video_root() -> None:
    raw = (FIXTURES / "unified_video_root.txt").read_text(encoding="utf-8")
    videos, _ = parse_reels_page(raw, diagnostics_dir=None)

    by_id = {v.id: v for v in videos}
    assert set(by_id) == {"80000000000001", "80000000000099"}

    primary = by_id["80000000000001"]
    assert primary.progressive_url == "https://cdn.example.com/uv_root_hd.mp4"
    assert primary.progressive_quality == "HD"
    assert primary.progressive_urls == [
        "https://cdn.example.com/uv_root_hd.mp4",
        "https://cdn.example.com/uv_root_sd.mp4",
    ]
    assert primary.play_count_raw == "1.2M"
    assert primary.play_count_approx == 1_200_000
    assert primary.duration_ms == 19000
    assert primary.thumbnail_url == "https://cdn.example.com/uv_root_thumb.jpg"
    assert primary.owner_id == "60000000000002"
    assert primary.owner_name == "Primary Owner"
    assert primary.owner_url == "https://www.facebook.com/profile.php?id=60000000000002"
    assert primary.reaction_count == 7751
    assert primary.comment_count == 163
    assert primary.share_count == 300


def test_parse_reels_page_correlates_unified_video_container_and_page_info() -> None:
    raw = (FIXTURES / "unified_video_container.txt").read_text(encoding="utf-8")
    videos, page_info = parse_reels_page(raw, diagnostics_dir=None)

    assert len(videos) == 1
    v = videos[0]
    assert v.id == "81000000000001"
    assert v.progressive_url == "https://cdn.example.com/uvc_hd.mp4"
    assert v.progressive_quality == "HD"
    assert v.thumbnail_url == "https://cdn.example.com/uvc_thumb.jpg"
    assert v.owner_id == "61000000000001"
    assert v.owner_name == "Container Owner"
    assert v.owner_url == "https://www.facebook.com/profile.php?id=61000000000001"
    assert v.reaction_count == 980
    assert v.comment_count == 42
    assert v.share_count == 12000
    assert page_info.end_cursor == "CURSOR_UVC_1"
    assert page_info.has_next_page is True


def test_parse_video_owner_from_graphql_and_ssr_html() -> None:
    root_owner = parse_video_owner((FIXTURES / "unified_video_root.txt").read_text(encoding="utf-8"))
    assert root_owner is not None
    assert root_owner.id == "60000000000002"
    assert root_owner.name == "Primary Owner"
    assert root_owner.url == "https://www.facebook.com/profile.php?id=60000000000002"

    container_owner = parse_video_owner((FIXTURES / "unified_video_container.txt").read_text(encoding="utf-8"))
    assert container_owner is not None
    assert container_owner.id == "61000000000001"
    assert container_owner.name == "Container Owner"

    ssr_owner = parse_video_owner((FIXTURES / "video_ssr_page.html").read_text(encoding="utf-8"))
    assert ssr_owner is not None
    assert ssr_owner.id == "62000000000001"
    assert ssr_owner.name == "SSR Video Owner"
    assert ssr_owner.url == "https://www.facebook.com/profile.php?id=62000000000001"


def test_zero_item_diagnostics_writes_keys_only_without_value_leaks(tmp_path: Path) -> None:
    secret_id = "SECRET_ID_987654"
    secret_url = "https://secret.example.com/private/token=xyz123"
    secret_text = "Confidential user text must not appear"

    payload = [
        {
            "data": {
                "unexpected_wrapper": {
                    "nested_id": secret_id,
                    "nested_url": secret_url,
                    "nested_text": secret_text,
                    "count": 42,
                    "flag": True,
                }
            }
        }
    ]
    posts, _ = parse_posts_page(payload, diagnostics_dir=tmp_path)
    assert posts == []

    files = list(tmp_path.glob("*_parse_posts_page.json"))
    assert len(files) == 1
    dumped_text = files[0].read_text(encoding="utf-8")

    assert secret_id not in dumped_text
    assert secret_url not in dumped_text
    assert secret_text not in dumped_text
    assert "42" not in dumped_text

    dumped = json.loads(dumped_text)
    inner = dumped["structure"][0]["data"]["unexpected_wrapper"]
    assert inner == {
        "nested_id": "<str>",
        "nested_url": "<str>",
        "nested_text": "<str>",
        "count": "<int>",
        "flag": "<bool>",
    }

