"""Offline unit & integration tests for Gate 3 section crawlers (about, videos, photos) and --sections CLI."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx

from crawler.checkpoint import CheckpointStore
from crawler.config import (
    BackoffConfig,
    BrowserConfig,
    CooldownConfig,
    CrawlerConfig,
    LimitsConfig,
    PacingConfig,
    PathsConfig,
)
from crawler.humanize import Humanizer
from crawler.main import main as cli_main
from crawler.main import parse_sections_arg, run_crawl
from crawler.models import AboutSection, MediaAsset, PageInfo, Photo, Post, Profile, Video
from crawler.resolver import ProfileTarget, UrlKind
from crawler.sections.about import crawl_about
from crawler.session import CollectedBatch, ResponseCollector
from scripts.check_consistency import main as check_consistency_main
from scripts.validate_output import main as validate_output_main

_MINIMAL_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 48
_MINIMAL_JPG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


class _FakeMouse:
    async def move(self, x: float, y: float, steps: int = 1) -> None:
        return None

    async def wheel(self, dx: float, dy: float) -> None:
        return None


class _FakeCollector:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[CollectedBatch] = asyncio.Queue()
        self.responses_seen = 0
        self.new_items_seen = 0
        self.recent_error_payloads: list[dict[str, Any]] = []
        self.scroll_script: list[list[CollectedBatch]] = []
        self._scroll_idx = 0

    def push(self, batch: CollectedBatch) -> None:
        self.responses_seen += 1
        self.new_items_seen += (
            len(batch.posts)
            + len(batch.videos)
            + len(batch.photos)
            + len(batch.about)
            + len(batch.profiles)
        )
        self.queue.put_nowait(batch)

    def push_for_scroll(self) -> None:
        if self._scroll_idx < len(self.scroll_script):
            for batch in self.scroll_script[self._scroll_idx]:
                self.push(batch)
            self._scroll_idx += 1

    def drain(self) -> list[CollectedBatch]:
        drained: list[CollectedBatch] = []
        while not self.queue.empty():
            drained.append(self.queue.get_nowait())
        return drained

    async def wait_for_new(self, timeout: float = 4.0) -> list[CollectedBatch]:
        return self.drain()


class _FakePage:
    def __init__(self, collector: _FakeCollector, *, url: str = "about:blank") -> None:
        self.url = url
        self._text = "Brand Two\nAbout\nPosts\nReels\nVideos\nPhotos"
        self.collector = collector
        self.viewport_size = {"width": 1366, "height": 850}
        self.gotos: list[str] = []
        self.route_scripts: dict[str, list[list[CollectedBatch]]] = {}
        self.route_html: dict[str, str] = {}
        self.reload_scripts: list[list[list[CollectedBatch]]] = []
        self.mouse = _FakeMouse()

    async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.url = url
        self.gotos.append(url)
        # Longest matching route suffix wins so /about doesn't shadow /directory_contact
        matched_key = ""
        for key in self.route_scripts:
            if key in url and len(key) > len(matched_key):
                matched_key = key
        if matched_key:
            self.collector.scroll_script = list(self.route_scripts[matched_key])
            self.collector._scroll_idx = 0
            self.collector.push_for_scroll()

    async def reload(self, wait_until: str = "domcontentloaded") -> None:
        if self.reload_scripts:
            self.collector.scroll_script = list(self.reload_scripts.pop(0))
            self.collector._scroll_idx = 0
            self.collector.push_for_scroll()

    async def inner_text(self, selector: str) -> str:
        return self._text

    async def content(self) -> str:
        for key, html in self.route_html.items():
            if key in self.url:
                return html
        return f"<html><body>{self._text}</body></html>"

    async def screenshot(self, path: str, full_page: bool = False) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")


class _FakeSession:
    def __init__(self, page: _FakePage, collector: _FakeCollector, config: CrawlerConfig) -> None:
        self.page = page
        self.collector = collector
        self.config = config


async def _noop_sleep(_: float) -> None:
    return None


class _ScriptedHumanizer(Humanizer):
    def __init__(self, cfg: CrawlerConfig, collector: _FakeCollector) -> None:
        super().__init__(pacing=cfg.pacing, sleep_fn=_noop_sleep)
        self._col = collector

    async def human_scroll(self, page: Any) -> int:
        self._col.push_for_scroll()
        return 700


def _make_config(tmp_path: Path) -> CrawlerConfig:
    return CrawlerConfig(
        browser=BrowserConfig(),
        limits=LimitsConfig(
            max_scrolls_per_section=30,
            per_profile_cooldown_seconds=0.0,
            end_confirm_scrolls=2,
            end_confirm_reload="always",
            end_confirm_reload_max_items=200,
            media_concurrency=3,
        ),
        pacing=PacingConfig(
            scroll_min_px=400,
            scroll_max_px=400,
            back_scroll_probability=0.0,
            section_pause_min_seconds=0.0,
            section_pause_max_seconds=0.0,
            cooldown=CooldownConfig(min_s=180.0, median_s=240.0, max_s=360.0),
        ),
        stall={
            "max_stagnant_scrolls": 1,
            "max_wait_retries": 1,
            "max_jiggle_retries": 1,
            "max_reload_retries": 1,
            "max_renavigate_retries": 1,
            "wait_seconds": 0.01,
        },
        backoff=BackoffConfig(initial_seconds=0.001, max_seconds=0.005, multiplier=1.5, max_attempts=3),
        paths=PathsConfig(
            output_dir=str(tmp_path / "output"),
            checkpoint_db=str(tmp_path / "checkpoint.sqlite"),
        ),
    )


def _ssr_all_collections_html(subtab_url: str) -> str:
    payload = {
        "require": [
            [
                "ScheduledServerJS",
                "handle",
                None,
                [
                    {
                        "all_collections": {
                            "nodes": [
                                {"id": "col_contact", "name": "Contact info", "url": subtab_url}
                            ]
                        }
                    }
                ],
            ]
        ]
    }
    return f'<html><body><script type="application/json" data-sjs>{json.dumps(payload)}</script></body></html>'


async def test_crawl_about_discovers_subtabs_merges_json_and_resumes(tmp_path: Path) -> None:
    """crawl_about visits /about + discovered subtab, merges about.json & profile.json, and skips on resume."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(cfg.paths.checkpoint_db)
    store.upsert_profile("prof2", url="https://www.facebook.com/brandtwo", name="Brand Two")
    pdir = Path(cfg.paths.output_dir) / "prof2"
    pdir.mkdir(parents=True)
    (pdir / "profile.json").write_text(
        json.dumps(Profile(id="prof2", name="Brand Two", url="https://www.facebook.com/brandtwo").model_dump(mode="json")),
        encoding="utf-8",
    )

    col = _FakeCollector()
    page = _FakePage(col)
    subtab_url = "https://www.facebook.com/brandtwo/directory_contact_info"
    page.route_html["/brandtwo/about"] = _ssr_all_collections_html(subtab_url)
    page.route_scripts["/brandtwo/about"] = [
        [
            CollectedBatch(
                source="graphql",
                about=[
                    AboutSection(
                        id="sec_bio",
                        section_type="directory_bio",
                        title="Intro",
                        values=["We build clean tools"],
                        fields=[{"id": "f_bio", "field_type": "bio", "value": "We build clean tools", "link_url": None, "detail": None}],
                    )
                ],
            )
        ]
    ]
    page.route_scripts["/directory_contact_info"] = [
        [
            CollectedBatch(
                source="graphql",
                about=[
                    AboutSection(
                        id="sec_contact",
                        section_type="directory_contact_info",
                        title="Contact",
                        values=["hello@brandtwo.example"],
                        fields=[
                            {"id": "f_cat", "field_type": "category", "value": "Software Company", "link_url": None, "detail": None},
                            {"id": "f_email", "field_type": "email", "value": "hello@brandtwo.example", "link_url": None, "detail": None},
                        ],
                    )
                ],
            )
        ]
    ]

    hum = _ScriptedHumanizer(cfg, col)
    session = _FakeSession(page, col, cfg)
    target = ProfileTarget(
        canonical_url="https://www.facebook.com/brandtwo",
        kind=UrlKind.VANITY_PROFILE,
        source="url",
        slug="brandtwo",
        profile_id="prof2",
    )

    try:
        res1 = await crawl_about(target, "prof2", session, store, profile_dir=pdir, config=cfg, humanizer=hum)
        res2 = await crawl_about(target, "prof2", session, store, profile_dir=pdir, config=cfg, humanizer=hum, resume=True)
    finally:
        store.close()

    assert res1.total_items == 2
    assert res1.scrolls == 2  # /about + 1 discovered sub-tab
    assert page.gotos == ["https://www.facebook.com/brandtwo/about", subtab_url]
    about_data = json.loads((pdir / "about.json").read_text(encoding="utf-8"))
    assert [s["id"] for s in about_data] == ["sec_bio", "sec_contact"]
    prof_data = json.loads((pdir / "profile.json").read_text(encoding="utf-8"))
    assert prof_data["bio"] == "We build clean tools"
    assert prof_data["category"] == "Software Company"
    assert len(prof_data["about"]) == 2
    assert res2.skipped_done is True


def test_collector_dispatches_videos_and_photos_section_queries() -> None:
    """ResponseCollector dispatches VIDEOS AppSectionFeed, LiveVideosRoot, and Photo grid queries."""
    col = ResponseCollector()
    videos_objs = [
        {
            "data": {
                "node": {
                    "section_type": "VIDEOS",
                    "style_renderer": {
                        "collection": {
                            "pageItems": {
                                "edges": [
                                    {
                                        "node": {
                                            "__typename": "Video",
                                            "id": "v99",
                                            "name": "Product walkthrough",
                                            "playable_duration_in_ms": 15000,
                                            "videoDeliveryResponseFragment": {
                                                "videoDeliveryResponseResult": {
                                                    "progressive_urls": [
                                                        {
                                                            "progressive_url": "https://cdn.example.com/v99.mp4",
                                                            "metadata": {"quality": "HD"},
                                                        }
                                                    ]
                                                }
                                            },
                                        }
                                    }
                                ],
                                "page_info": {"has_next_page": False, "end_cursor": "vc1"},
                            }
                        }
                    },
                }
            }
        }
    ]
    v_batch = col._parse_graphql_objects(
        videos_objs,
        friendly_name="ProfileCometAppSectionFeedPaginationQuery",
        doc_id="1",
        url="https://www.facebook.com/api/graphql/",
        error_codes=[],
        error_messages=[],
    )
    assert [v.id for v in v_batch.videos] == ["v99"]
    assert v_batch.videos[0].progressive_url == "https://cdn.example.com/v99.mp4"
    assert v_batch.videos[0].is_reel is False
    assert v_batch.page_info.end_cursor == "vc1"

    photo_objs = [
        {
            "data": {
                "node": {
                    "pageItems": {
                        "edges": [
                            {
                                "node": {
                                    "__typename": "Photo",
                                    "id": "ph99",
                                    "viewer_image": {"uri": "https://cdn.example.com/ph99.jpg", "width": 800, "height": 600},
                                }
                            }
                        ],
                        "page_info": {"has_next_page": True, "end_cursor": "pc1"},
                    }
                }
            }
        }
    ]
    p_batch = col._parse_graphql_objects(
        photo_objs,
        friendly_name="UnrecognizedCustomPhotosRenderer",
        doc_id="2",
        url="https://www.facebook.com/api/graphql/",
        error_codes=[],
        error_messages=[],
    )
    assert [p.id for p in p_batch.photos] == ["ph99"]
    assert p_batch.photos[0].image_url == "https://cdn.example.com/ph99.jpg"


def test_full_five_section_crawl_and_repair_media_photos(tmp_path: Path) -> None:
    """End-to-end 5-section crawl produces all JSON/JSONL outputs, downloads videos & photos, and repairs 403 photos."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(cfg.paths.checkpoint_db)

    expired_photo = True

    def media_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        assert "cookie" not in {k.lower() for k in request.headers.keys()}
        if "ph1_expired.jpg" in url and expired_photo:
            return httpx.Response(403, content=b"forbidden")
        if url.endswith(".mp4"):
            return httpx.Response(200, content=_MINIMAL_MP4, headers={"Content-Type": "video/mp4", "Content-Length": str(len(_MINIMAL_MP4))})
        return httpx.Response(200, content=_MINIMAL_JPG, headers={"Content-Type": "image/jpeg", "Content-Length": str(len(_MINIMAL_JPG))})

    transport = httpx.MockTransport(media_handler)
    col = _FakeCollector()
    col.push(
        CollectedBatch(
            source="ssr",
            profiles=[
                Profile(
                    id="prof2",
                    name="Brand Two",
                    url="https://www.facebook.com/brandtwo",
                    follower_count=1200,
                )
            ],
        )
    )
    page = _FakePage(col)

    posts_pi = PageInfo(has_next_page=False, end_cursor="pc", connection_key="timeline_list_feed_units", json_path="timeline_list_feed_units.page_info")
    reels_pi = PageInfo(has_next_page=False, end_cursor="rc", connection_key="aggregated_fb_shorts", json_path="aggregated_fb_shorts.page_info")
    videos_pi = PageInfo(has_next_page=False, end_cursor="vc", connection_key="all_videos", json_path="all_videos.page_info")
    photos_pi = PageInfo(has_next_page=False, end_cursor="phc", connection_key="pageItems", json_path="pageItems.page_info")

    page.route_scripts["/brandtwo/about"] = [
        [CollectedBatch(source="graphql", about=[AboutSection(id="ab1", section_type="directory_bio", values=["Clean tech"])])]
    ]
    page.route_scripts["/brandtwo"] = [
        [
            CollectedBatch(
                source="graphql",
                posts=[
                    Post(
                        id="p1",
                        owner_id="prof2",
                        owner_name="Brand Two",
                        permalink="https://www.facebook.com/brandtwo/posts/p1",
                        text="Launch post",
                        created_at="2024-02-01T00:00:00Z",
                        reaction_count=4,
                        comment_count=1,
                        share_count=0,
                        image_urls=["https://cdn.example.com/p1.jpg"],
                        media=[MediaAsset(id="p1_0", url="https://cdn.example.com/p1.jpg", media_type="image")],
                    )
                ],
                page_info=posts_pi,
                page_infos=[posts_pi],
            )
        ],
        [],
        [],
    ]
    page.route_scripts["/brandtwo/reels"] = [
        [
            CollectedBatch(
                source="graphql",
                videos=[
                    Video(
                        id="r1",
                        is_reel=True,
                        title="Short clip",
                        owner_id="prof2",
                        owner_name="Brand Two",
                        permalink="https://www.facebook.com/reel/r1",
                        created_at="2024-02-01T00:00:00Z",
                        progressive_url="https://cdn.example.com/r1.mp4",
                        progressive_urls=["https://cdn.example.com/r1.mp4"],
                        progressive_quality="HD",
                        quality_chosen="HD",
                        duration_ms=8000,
                        play_count_raw="5K",
                        reaction_count=12,
                        comment_count=3,
                        share_count=1,
                    )
                ],
                page_info=reels_pi,
                page_infos=[reels_pi],
            )
        ],
        [],
        [],
    ]
    page.route_scripts["/brandtwo/videos"] = [
        [
            CollectedBatch(
                source="graphql",
                videos=[
                    Video(
                        id="v1",
                        is_reel=False,
                        title="Full Demo Video",
                        owner_id="prof2",
                        owner_name="Brand Two",
                        permalink="https://www.facebook.com/brandtwo/videos/v1",
                        created_at="2024-02-02T00:00:00Z",
                        progressive_url="https://cdn.example.com/v1.mp4",
                        progressive_urls=["https://cdn.example.com/v1.mp4"],
                        progressive_quality="HD",
                        quality_chosen="HD",
                        duration_ms=42000,
                    )
                ],
                page_info=videos_pi,
                page_infos=[videos_pi],
            )
        ],
        [],
        [],
    ]
    page.route_scripts["/brandtwo/photos"] = [
        [
            CollectedBatch(
                source="graphql",
                photos=[
                    Photo(
                        id="ph1",
                        owner_id="prof2",
                        permalink="https://www.facebook.com/photo/?fbid=ph1",
                        image_url="https://cdn.example.com/ph1_expired.jpg",
                        created_at=None,
                    )
                ],
                page_info=photos_pi,
                page_infos=[photos_pi],
            )
        ],
        [],
        [],
    ]
    page.reload_scripts = [
        [[CollectedBatch(source="graphql", posts=[Post(id="p1", owner_id="prof2")], page_info=posts_pi, page_infos=[posts_pi])], []],
        [[CollectedBatch(source="graphql", videos=[Video(id="r1", is_reel=True)], page_info=reels_pi, page_infos=[reels_pi])], []],
        [[CollectedBatch(source="graphql", videos=[Video(id="v1", is_reel=False)], page_info=videos_pi, page_infos=[videos_pi])], []],
        [[CollectedBatch(source="graphql", photos=[Photo(id="ph1", owner_id="prof2", image_url="https://cdn.example.com/ph1_expired.jpg")], page_info=photos_pi, page_infos=[photos_pi])], []],
    ]

    hum = _ScriptedHumanizer(cfg, col)
    session = _FakeSession(page, col, cfg)

    try:
        code1, sums1 = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/brandtwo"],
                cfg,
                session=session,
                checkpoint=store,
                humanizer=hum,
                media_transport=transport,
                end_confirm_scrolls=2,
                wait_timeout=0.01,
                sleep_fn=_noop_sleep,
            )
        )
        assert code1 == 0
        s1 = sums1[0]
        pdir = Path(cfg.paths.output_dir) / "prof2"
        assert s1["counts"] == {"posts": 1, "reels": 1, "about": 1, "videos": 1, "photos": 1}
        assert set(s1["stop_reasons"]) == {"about", "posts", "reels", "videos", "photos"}
        assert s1["expected_vs_captured"]["videos"] == {"expected": None, "captured": 1}
        assert s1["expected_vs_captured"]["photos"] == {"expected": None, "captured": 1}
        assert s1["expected_vs_captured"]["about"] == {"expected": None, "captured": 1}
        assert (pdir / "videos.json").exists() and (pdir / "photos.json").exists() and (pdir / "about.json").exists()

        vid_row = json.loads((pdir / "videos.json").read_text(encoding="utf-8"))[0]
        assert vid_row["local_path"] == "media/videos/v1.mp4"
        assert vid_row["sha256"] == hashlib.sha256(_MINIMAL_MP4).hexdigest()

        ph_row = json.loads((pdir / "photos.json").read_text(encoding="utf-8"))[0]
        assert ph_row["local_path"] is None
        assert s1["media_counts"]["by_section"].get("photos", {}).get("expired", 0) == 1

        # Pass 2: --repair-media selectively re-crawls /photos only and refreshes ph1.image_url
        expired_photo = False
        page.url = "about:blank"
        page.gotos.clear()
        page.route_scripts["/brandtwo/photos"] = [
            [
                CollectedBatch(
                    source="graphql",
                    photos=[
                        Photo(
                            id="ph1",
                            owner_id="prof2",
                            image_url="https://cdn.example.com/ph1_fresh.jpg",
                        )
                    ],
                    page_info=photos_pi,
                    page_infos=[photos_pi],
                )
            ],
            [],
            [],
        ]
        page.reload_scripts = [
            [[CollectedBatch(source="graphql", photos=[Photo(id="ph1", owner_id="prof2", image_url="https://cdn.example.com/ph1_fresh.jpg")], page_info=photos_pi, page_infos=[photos_pi])], []],
        ]
        code2, sums2 = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/brandtwo"],
                cfg,
                repair_media=True,
                session=session,
                checkpoint=store,
                humanizer=hum,
                media_transport=transport,
                end_confirm_scrolls=2,
                wait_timeout=0.01,
                sleep_fn=_noop_sleep,
            )
        )
    finally:
        store.close()

    assert code2 == 0
    assert page.gotos == ["https://www.facebook.com/brandtwo/photos"]
    ph_after = json.loads((pdir / "photos.json").read_text(encoding="utf-8"))[0]
    assert ph_after["local_path"] == "media/photos/ph1.jpg"
    assert sums2[0]["media_counts"]["by_section"]["photos"].get("expired", 0) == 0
    assert check_consistency_main([str(pdir), "--db", cfg.paths.checkpoint_db]) == 0
    assert validate_output_main([str(pdir), "--db", cfg.paths.checkpoint_db, "--no-report"]) == 0


def test_parse_sections_arg_and_cli_validation(tmp_path: Path) -> None:
    """parse_sections_arg normalizes sections cleanly and rejects unknown names with exit code 2."""
    assert parse_sections_arg("photos,about,photos") == ("about", "photos")
    assert parse_sections_arg("all") == ("about", "posts", "reels", "videos", "photos")

    invalid_raised = False
    try:
        parse_sections_arg("posts,nonexistent")
    except ValueError:
        invalid_raised = True
    assert invalid_raised is True

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text("paths:\n  output_dir: out\n", encoding="utf-8")
    assert cli_main(["--config", str(cfg_path), "--sections", "unknown_sec", "--allow-fast", "--check-only"]) == 2


def test_parse_photos_page_extracts_page_and_pb_owner_id() -> None:
    """parse_photos_page populates owner_id from Page nodes or set=pb.<id> permalinks."""
    from crawler.parsers.graphql import parse_photos_page

    payload = [
        {
            "data": {
                "node": {
                    "pageItems": {
                        "edges": [
                            {
                                "node": {
                                    "__typename": "Photo",
                                    "id": "ph_pb",
                                    "viewer_image": {"uri": "https://cdn.example.com/ph_pb.jpg"},
                                },
                                "url": "https://www.facebook.com/photo.php?fbid=ph_pb&set=pb.61596937344919.-2207520000&type=3",
                            }
                        ],
                        "page_info": {"has_next_page": False, "end_cursor": None},
                    }
                }
            }
        }
    ]
    photos, _ = parse_photos_page(payload, diagnostics_dir=None)
    assert len(photos) == 1
    assert photos[0].owner_id == "61596937344919"


def test_late_merged_progressive_url_triggers_video_download(tmp_path: Path) -> None:
    """When a Video gains progressive_url via late merge, ScrollEngine downloads the .mp4 cleanly."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(cfg.paths.checkpoint_db)

    def media_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith(".mp4"):
            return httpx.Response(200, content=_MINIMAL_MP4, headers={"Content-Type": "video/mp4", "Content-Length": str(len(_MINIMAL_MP4))})
        return httpx.Response(200, content=_MINIMAL_JPG, headers={"Content-Type": "image/jpeg", "Content-Length": str(len(_MINIMAL_JPG))})

    col = _FakeCollector()
    col.push(CollectedBatch(source="ssr", profiles=[Profile(id="prof_lm", name="Late Merge", url="https://www.facebook.com/latemerge")]))
    page = _FakePage(col)
    videos_pi = PageInfo(has_next_page=False, end_cursor="vc", connection_key="all_videos", json_path="all_videos.page_info")
    page.route_scripts["/latemerge/videos"] = [
        [
            CollectedBatch(
                source="graphql",
                videos=[Video(id="v_late", is_reel=False, owner_id="prof_lm", thumbnail_url="https://cdn.example.com/v_late_t.jpg")],
                page_info=videos_pi,
                page_infos=[videos_pi],
            )
        ],
        [
            CollectedBatch(
                source="graphql",
                videos=[
                    Video(
                        id="v_late",
                        is_reel=False,
                        owner_id="prof_lm",
                        progressive_url="https://cdn.example.com/v_late.mp4",
                        progressive_urls=["https://cdn.example.com/v_late.mp4"],
                        progressive_quality="HD",
                        quality_chosen="HD",
                    )
                ],
                page_info=videos_pi,
                page_infos=[videos_pi],
            )
        ],
        [],
        [],
    ]
    page.reload_scripts = [
        [[CollectedBatch(source="graphql", videos=[Video(id="v_late", is_reel=False)], page_info=videos_pi, page_infos=[videos_pi])], []],
    ]
    hum = _ScriptedHumanizer(cfg, col)
    session = _FakeSession(page, col, cfg)

    try:
        code, _ = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/latemerge"],
                cfg,
                sections=("videos",),
                session=session,
                checkpoint=store,
                humanizer=hum,
                media_transport=httpx.MockTransport(media_handler),
                end_confirm_scrolls=2,
                wait_timeout=0.01,
                sleep_fn=_noop_sleep,
            )
        )
    finally:
        store.close()

    assert code == 0
    pdir = Path(cfg.paths.output_dir) / "prof_lm"
    vid_rows = json.loads((pdir / "videos.json").read_text(encoding="utf-8"))
    assert vid_rows[0]["local_path"] == "media/videos/v_late.mp4"
    assert (pdir / "media/videos/v_late.mp4").exists()


def test_sections_subset_preserves_prior_summary_counts(tmp_path: Path) -> None:
    """Running --sections photos after posts preserves prior posts count in summary.json."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(cfg.paths.checkpoint_db)
    col = _FakeCollector()
    col.push(CollectedBatch(source="ssr", profiles=[Profile(id="prof_sub", name="Sub", url="https://www.facebook.com/sub")]))
    page = _FakePage(col)
    posts_pi = PageInfo(has_next_page=False, end_cursor="pc", connection_key="timeline_list_feed_units", json_path="timeline_list_feed_units.page_info")
    photos_pi = PageInfo(has_next_page=False, end_cursor="phc", connection_key="pageItems", json_path="pageItems.page_info")
    page.route_scripts["/sub"] = [
        [CollectedBatch(source="graphql", posts=[Post(id="p1", owner_id="prof_sub", text="hi")], page_info=posts_pi, page_infos=[posts_pi])],
        [],
    ]
    page.route_scripts["/sub/photos"] = [
        [CollectedBatch(source="graphql", photos=[Photo(id="ph1", owner_id="prof_sub", image_url="https://cdn.example.com/ph1.jpg")], page_info=photos_pi, page_infos=[photos_pi])],
        [],
    ]
    page.reload_scripts = [
        [[CollectedBatch(source="graphql", posts=[Post(id="p1", owner_id="prof_sub")], page_info=posts_pi, page_infos=[posts_pi])], []],
        [[CollectedBatch(source="graphql", photos=[Photo(id="ph1", owner_id="prof_sub", image_url="https://cdn.example.com/ph1.jpg")], page_info=photos_pi, page_infos=[photos_pi])], []],
    ]
    hum = _ScriptedHumanizer(cfg, col)
    session = _FakeSession(page, col, cfg)

    try:
        c1, _ = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/sub"],
                cfg,
                sections=("posts",),
                skip_media=True,
                session=session,
                checkpoint=store,
                humanizer=hum,
                end_confirm_scrolls=2,
                wait_timeout=0.01,
                sleep_fn=_noop_sleep,
            )
        )
        assert c1 == 0
        page.url = "about:blank"
        col.push(CollectedBatch(source="ssr", profiles=[Profile(id="prof_sub", name="Sub", url="https://www.facebook.com/sub")]))
        c2, sums2 = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/sub"],
                cfg,
                sections=("photos",),
                skip_media=True,
                session=session,
                checkpoint=store,
                humanizer=hum,
                end_confirm_scrolls=2,
                wait_timeout=0.01,
                sleep_fn=_noop_sleep,
            )
        )
    finally:
        store.close()

    assert c2 == 0
    assert sums2[0]["counts"]["posts"] == 1
    assert sums2[0]["counts"]["photos"] == 1

