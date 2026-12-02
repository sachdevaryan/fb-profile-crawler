"""Offline unit tests for GraphQL multi-JSON parsing and section extractors."""

from datetime import timezone
from pathlib import Path

from crawler.parsers.graphql import (
    find_nodes,
    parse_about,
    parse_header,
    parse_photos_page,
    parse_posts_page,
    parse_reels_page,
    parse_response,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def test_parse_response_handles_xssi_multi_json_and_bad_lines() -> None:
    raw = (
        'for (;;);{"a": 1}\n'
        "\n"
        "not-json\n"
        'for (;;);{"b": 2}\n'
    )
    objs = parse_response(raw)
    assert objs == [{"a": 1}, {"b": 2}]


def test_generic_walker_finds_nested_nodes_at_arbitrary_depth() -> None:
    nested = {"lvl1": [{"lvl2": {"__typename": "TargetNode", "id": "42"}}]}
    hits = find_nodes(nested, typename="TargetNode", required_keys=("id",))
    assert hits == [{"__typename": "TargetNode", "id": "42"}]


def test_parse_header_extracts_profile_and_social_counts() -> None:
    raw = (FIXTURES / "header_sample.txt").read_text(encoding="utf-8")
    profiles, page_info = parse_header(raw)

    assert len(profiles) == 1
    p = profiles[0]
    assert p.id == "100000000000001"
    assert p.name == "Alex Example"
    assert p.username == "alex.example"
    assert p.url == "https://example.com/alex.example"
    assert p.follower_count == 2500
    assert p.follower_count_text == "2.5K followers"
    assert p.friend_count == 340
    assert p.friend_count_text == "340 friends"
    assert p.profile_photo_url == "https://cdn.example.com/avatar_lg.jpg"
    assert p.cover_photo_url == "https://cdn.example.com/cover.jpg"
    assert page_info.has_next_page is False


def test_parse_about_extracts_directory_fields_and_tiles() -> None:
    raw = (FIXTURES / "about_sample.txt").read_text(encoding="utf-8")
    sections, page_info = parse_about(raw)

    by_id = {sec.id: sec for sec in sections}
    assert set(by_id) == {"sec_bio_1", "sec_email_1", "tile_links_1"}
    assert by_id["sec_bio_1"].values == ["Sample creator bio line"]
    assert by_id["sec_email_1"].fields[0]["detail"] == "Verified"
    assert by_id["tile_links_1"].fields[0]["link_url"] == "https://example.org"
    assert page_info.end_cursor == "CURSOR_ABOUT_1"
    assert page_info.has_next_page is True


def test_parse_posts_page_dedups_converts_utc_and_skips_missing_id() -> None:
    raw = (FIXTURES / "posts_page.txt").read_text(encoding="utf-8")
    posts, page_info = parse_posts_page(raw)

    assert len(posts) == 2
    by_id = {post.id: post for post in posts}
    assert set(by_id) == {"5001", "5003"}

    p1 = by_id["5001"]
    assert p1.owner_id == "100000000000001"
    assert p1.text == "First sample video post"
    assert p1.created_at is not None
    assert p1.created_at.tzinfo == timezone.utc
    assert p1.created_at.isoformat() == "2023-11-14T22:13:20+00:00"
    assert p1.video_urls == [
        "https://cdn.example.com/video_5001_hd.mp4",
        "https://cdn.example.com/video_5001_sd.mp4",
    ]
    assert p1.reaction_count == 45
    assert p1.comment_count == 12
    assert p1.share_count == 3

    p3 = by_id["5003"]
    assert p3.image_urls == ["https://cdn.example.com/photo_7003.jpg"]
    assert p3.media[0].width == 800

    assert page_info.end_cursor == "CURSOR_POSTS_NEXT"
    assert page_info.has_next_page is True


def test_parse_reels_page_correlates_deferred_feedback_and_counts() -> None:
    raw = (FIXTURES / "reels_page.txt").read_text(encoding="utf-8")
    reels, page_info = parse_reels_page(raw)

    assert len(reels) == 1
    reel = reels[0]
    assert reel.id == "9001"
    assert reel.post_id == "8001"
    assert reel.is_reel is True
    assert reel.owner_id == "100000000000001"
    assert reel.text == "Sample reel caption #demo"
    assert reel.progressive_url == "https://cdn.example.com/reel_9001.mp4"
    assert reel.duration_ms == 12500
    assert reel.duration_seconds == 12.5
    assert reel.view_count == 1200
    assert reel.view_count_text == "1.2K"
    assert reel.reaction_count == 312
    assert reel.comment_count == 19
    assert reel.share_count == 2500
    assert reel.share_count_text == "2.5K"
    assert page_info.end_cursor == "CURSOR_REELS_END"
    assert page_info.has_next_page is False


def test_parse_photos_page_prefers_collection_page_info_and_dedups() -> None:
    raw = (FIXTURES / "photos_page.txt").read_text(encoding="utf-8")
    photos, page_info = parse_photos_page(raw)

    assert len(photos) == 1
    photo = photos[0]
    assert photo.id == "9501"
    assert photo.owner_id == "100000000000001"
    assert photo.image_url == "https://cdn.example.com/photo_9501_full.jpg"
    assert photo.thumbnail_url == "https://cdn.example.com/photo_9501_thumb.jpg"
    assert photo.width == 1080
    assert photo.height == 1350
    assert page_info.end_cursor == "CURSOR_PHOTOS_END"
    assert page_info.has_next_page is False


def test_parse_posts_page_extracts_shared_post_without_polluting_outer_post() -> None:
    payload = [
        {
            "data": {
                "node": {
                    "timeline_list_feed_units": {
                        "edges": [
                            {
                                "node": {
                                    "__typename": "Story",
                                    "id": "story_outer_1",
                                    "post_id": "5501",
                                    "creation_time": 1700020000,
                                    "permalink_url": "https://example.com/alex.example/posts/5501",
                                    "actors": [{"id": "100000000000001", "name": "Alex Example"}],
                                    "comet_sections": {
                                        "content": {
                                            "story": {
                                                "message": None,
                                                "attached_story": {
                                                    "post_id": "8801",
                                                    "actors": [{"name": "Original Author"}],
                                                    "message": {"text": "Original shared message"},
                                                    "permalink_url": "https://example.com/original/posts/8801",
                                                },
                                            }
                                        }
                                    },
                                }
                            }
                        ]
                    }
                }
            }
        }
    ]
    posts, _ = parse_posts_page(payload)
    assert len(posts) == 1
    post = posts[0]
    assert post.id == "5501"
    assert post.owner_name == "Alex Example"
    assert post.text is None
    assert post.shared_post is not None
    assert post.shared_post.id == "8801"
    assert post.shared_post.author_name == "Original Author"
    assert post.shared_post.text == "Original shared message"
    assert post.shared_post.url == "https://example.com/original/posts/8801"

