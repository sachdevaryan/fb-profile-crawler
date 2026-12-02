"""Offline unit & integration tests for MediaDownloader, --repair-media, DASH handling, and check_media."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
from collections.abc import Callable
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
    ScrollDelayConfig,
    StallConfig,
)
from crawler.downloader import (
    DEFAULT_USER_AGENT,
    DownloadTask,
    MediaDownloader,
    download_videos_media,
)
from crawler.humanize import Humanizer
from crawler.main import run_crawl
from crawler.models import MediaAsset, PageInfo, Post, Profile, Video
from crawler.session import CollectedBatch
from scripts.check_consistency import main as check_consistency_main
from scripts.check_media import check_media_target
from scripts.validate_output import main as validate_output_main


_MINIMAL_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
_MINIMAL_JPG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


class _FakeMouse:
    def __init__(self, on_wheel: Callable[[int], None] | None = None) -> None:
        self._on_wheel = on_wheel

    async def move(self, x: float, y: float, steps: int = 1) -> None:
        return None

    async def wheel(self, dx: float, dy: float) -> None:
        if self._on_wheel is not None:
            self._on_wheel(int(dy))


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
        self.new_items_seen += len(batch.posts) + len(batch.videos) + len(batch.profiles)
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
    def __init__(self, collector: _FakeCollector, *, url: str = "https://www.facebook.com/brandone") -> None:
        self.url = url
        self._text = "Brand One\nPosts\nReels"
        self.collector = collector
        self.viewport_size = {"width": 1366, "height": 850}
        self.reloads = 0
        self.gotos: list[str] = []
        self.route_scripts: dict[str, list[list[CollectedBatch]]] = {}
        self.reload_scripts: list[list[list[CollectedBatch]]] = []
        self.mouse = _FakeMouse()

    async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.url = url
        self.gotos.append(url)
        for key, script in self.route_scripts.items():
            if key in url:
                self.collector.scroll_script = list(script)
                self.collector._scroll_idx = 0
                self.collector.push_for_scroll()
                break

    async def reload(self, wait_until: str = "domcontentloaded") -> None:
        self.reloads += 1
        if self.reload_scripts:
            self.collector.scroll_script = list(self.reload_scripts.pop(0))
            self.collector._scroll_idx = 0
            self.collector.push_for_scroll()

    async def inner_text(self, selector: str) -> str:
        return self._text

    async def content(self) -> str:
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


class _ScriptedHumanizer(Humanizer):
    def __init__(self, cfg: CrawlerConfig, collector: _FakeCollector) -> None:
        super().__init__(pacing=cfg.pacing, sleep_fn=_noop_sleep)
        self._col = collector

    async def human_scroll(self, page: Any) -> int:
        self._col.push_for_scroll()
        return 700


async def _noop_sleep(_: float) -> None:
    return None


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
        stall=StallConfig(
            max_stagnant_scrolls=1,
            max_wait_retries=1,
            max_jiggle_retries=1,
            max_reload_retries=1,
            max_renavigate_retries=1,
            wait_seconds=0.01,
        ),
        backoff=BackoffConfig(initial_seconds=0.001, max_seconds=0.005, multiplier=1.5, max_attempts=3),
        paths=PathsConfig(
            output_dir=str(tmp_path / "output"),
            checkpoint_db=str(tmp_path / "checkpoint.sqlite"),
        ),
    )


async def test_streaming_part_sha256_atomic_rename_and_cookie_free(tmp_path: Path) -> None:
    """Downloads stream to .part, verify length/sha256, rename atomically, and send zero cookies."""
    store = CheckpointStore(tmp_path / "cp.sqlite")
    seen_headers: list[dict[str, str]] = []
    in_flight = 0
    max_in_flight = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            seen_headers.append({k.lower(): v for k, v in request.headers.items()})
            await asyncio.sleep(0)
            payload = _MINIMAL_MP4 if request.url.path.endswith(".mp4") else _MINIMAL_JPG
            ctype = "video/mp4" if request.url.path.endswith(".mp4") else "image/jpeg"
            return httpx.Response(
                200,
                content=payload,
                headers={"Content-Type": ctype, "Content-Length": str(len(payload))},
            )
        finally:
            in_flight -= 1

    transport = httpx.MockTransport(handler)
    dl = MediaDownloader(
        store,
        concurrency=2,
        throttle_seconds=0.0,
        timeout_seconds=5.0,
        backoff=BackoffConfig(initial_seconds=0.001, max_seconds=0.002, multiplier=1.5, max_attempts=2),
        transport=transport,
        sleep_fn=_noop_sleep,
    )
    pdir = tmp_path / "out" / "prof1"
    dest_vid = pdir / "media" / "reels" / "r1.mp4"
    dest_img = pdir / "media" / "posts" / "p1_0.jpg"
    tasks = [
        DownloadTask("prof1", "r1", "reels", "reel", "video", "https://media.example.com/v/r1.mp4", dest_vid),
        DownloadTask("prof1", "p1", "posts", "image", "image", "https://media.example.com/i/p1.jpg", dest_img),
    ]
    try:
        results = await dl.download_many(tasks, profile_dir=pdir)
    finally:
        await dl.aclose()
        rows = store.get_media_by_status("prof1", "done")
        counts = store.get_media_status_counts("prof1")
        store.close()

    assert len(results) == 2
    assert all(r.status == "done" for r in results)
    assert dest_vid.exists() and dest_vid.read_bytes() == _MINIMAL_MP4
    assert dest_img.exists() and dest_img.read_bytes() == _MINIMAL_JPG
    assert not (dest_vid.with_name(dest_vid.name + ".part")).exists()
    assert not (dest_img.with_name(dest_img.name + ".part")).exists()
    assert results[0].sha256 == hashlib.sha256(_MINIMAL_MP4).hexdigest()
    assert results[0].local_path == "media/reels/r1.mp4"
    assert results[1].sha256 == hashlib.sha256(_MINIMAL_JPG).hexdigest()
    assert results[1].local_path == "media/posts/p1_0.jpg"
    assert max_in_flight <= 2
    assert len(rows) == 2
    assert counts["by_section"]["reels"]["done"] == 1
    assert counts["by_section"]["posts"]["done"] == 1
    for hdrs in seen_headers:
        assert "cookie" not in hdrs
        assert "authorization" not in hdrs
        assert hdrs.get("user-agent") == DEFAULT_USER_AGENT


async def test_corrupt_truncated_or_html_never_renames_part_and_marks_failed(tmp_path: Path) -> None:
    """HTML error pages, zero-byte bodies, and truncated streams fail cleanly without creating target files."""
    store = CheckpointStore(tmp_path / "cp_bad.sqlite")

    def handler(request: httpx.Request) -> httpx.Response:
        if "html" in request.url.path:
            return httpx.Response(200, content=b"<html>login</html>", headers={"Content-Type": "text/html"})
        if "empty" in request.url.path:
            return httpx.Response(200, content=b"", headers={"Content-Type": "image/jpeg"})
        return httpx.Response(
            200,
            content=b"\x00\x01\x02",
            headers={"Content-Type": "video/mp4", "Content-Length": "100"},
        )

    dl = MediaDownloader(
        store,
        concurrency=2,
        throttle_seconds=0.0,
        backoff=BackoffConfig(initial_seconds=0.001, max_seconds=0.002, multiplier=1.5, max_attempts=2),
        transport=httpx.MockTransport(handler),
        sleep_fn=_noop_sleep,
    )
    pdir = tmp_path / "out" / "prof1"
    dests = [
        pdir / "media" / "posts" / "bad_html.jpg",
        pdir / "media" / "posts" / "bad_empty.jpg",
        pdir / "media" / "reels" / "bad_trunc.mp4",
    ]
    tasks = [
        DownloadTask("prof1", "p_html", "posts", "image", "image", "https://media.example.com/html.jpg", dests[0]),
        DownloadTask("prof1", "p_empty", "posts", "image", "image", "https://media.example.com/empty.jpg", dests[1]),
        DownloadTask("prof1", "r_trunc", "reels", "reel", "video", "https://media.example.com/trunc.mp4", dests[2]),
    ]
    try:
        results = await dl.download_many(tasks, profile_dir=pdir)
    finally:
        await dl.aclose()
        failed_rows = store.get_media_by_status("prof1", "failed")
        done_rows = store.get_media_by_status("prof1", "done")
        store.close()

    assert [r.status for r in results] == ["failed", "failed", "failed"]
    assert len(done_rows) == 0
    assert len(failed_rows) == 3
    for dest in dests:
        assert not dest.exists()
        assert not dest.with_name(dest.name + ".part").exists()


async def test_transient_503_retries_and_resume_skips_done_but_retries_failed(tmp_path: Path) -> None:
    """503/timeout responses retry via tenacity; resume skips already-done files and retries failed ones."""
    store = CheckpointStore(tmp_path / "cp_retry.sqlite")
    attempts: dict[str, int] = {"flaky": 0, "recover": 0}
    fail_recover = True

    def handler(request: httpx.Request) -> httpx.Response:
        if "flaky" in request.url.path:
            attempts["flaky"] += 1
            if attempts["flaky"] < 3:
                return httpx.Response(503, content=b"busy")
            return httpx.Response(200, content=_MINIMAL_JPG, headers={"Content-Type": "image/jpeg"})
        attempts["recover"] += 1
        if fail_recover:
            raise httpx.ReadTimeout("simulated timeout", request=request)
        return httpx.Response(200, content=_MINIMAL_JPG, headers={"Content-Type": "image/jpeg"})

    dl = MediaDownloader(
        store,
        concurrency=2,
        throttle_seconds=0.0,
        backoff=BackoffConfig(initial_seconds=0.001, max_seconds=0.003, multiplier=1.5, max_attempts=3),
        transport=httpx.MockTransport(handler),
        sleep_fn=_noop_sleep,
    )
    pdir = tmp_path / "out" / "prof1"
    tasks = [
        DownloadTask("prof1", "p1", "posts", "image", "image", "https://media.example.com/flaky.jpg", pdir / "media/posts/p1.jpg"),
        DownloadTask("prof1", "p2", "posts", "image", "image", "https://media.example.com/recover.jpg", pdir / "media/posts/p2.jpg"),
    ]
    try:
        pass1 = await dl.download_many(tasks, profile_dir=pdir)
        assert [r.status for r in pass1] == ["done", "failed"]
        assert attempts["flaky"] == 3
        assert attempts["recover"] == 3

        # Second pass: flaky stays skipped (reused), failed p2 retries and succeeds
        fail_recover = False
        pass2 = await dl.download_many(tasks, profile_dir=pdir)
    finally:
        await dl.aclose()
        store.close()

    assert pass2[0].status == "done" and pass2[0].reused is True
    assert attempts["flaky"] == 3  # no extra HTTP call on done item
    assert pass2[1].status == "done" and pass2[1].reused is False
    assert (pdir / "media/posts/p2.jpg").read_bytes() == _MINIMAL_JPG


def test_end_to_end_expired_403_and_repair_media_selectively_refreshes(tmp_path: Path) -> None:
    """403 marks expired + gap; --repair-media re-crawls only the expired section & refreshes without duplicates."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(cfg.paths.checkpoint_db)

    expired_mode = True
    media_requests: list[str] = []

    def media_handler(request: httpx.Request) -> httpx.Response:
        media_requests.append(str(request.url))
        assert "cookie" not in {k.lower() for k in request.headers.keys()}
        if "r1_expired.mp4" in str(request.url) and expired_mode:
            return httpx.Response(403, content=b"forbidden")
        if str(request.url).endswith(".mp4") or "mp4" in str(request.url):
            return httpx.Response(
                200,
                content=_MINIMAL_MP4,
                headers={"Content-Type": "video/mp4", "Content-Length": str(len(_MINIMAL_MP4))},
            )
        return httpx.Response(
            200,
            content=_MINIMAL_JPG,
            headers={"Content-Type": "image/jpeg", "Content-Length": str(len(_MINIMAL_JPG))},
        )

    transport = httpx.MockTransport(media_handler)
    col = _FakeCollector()
    col.push(
        CollectedBatch(
            source="ssr",
            profiles=[
                Profile(
                    id="prof1",
                    name="Brand One",
                    url="https://www.facebook.com/brandone",
                    profile_photo_url="https://media.example.com/profile.jpg",
                    cover_photo_url="https://media.example.com/cover.jpg",
                )
            ],
        )
    )
    page = _FakePage(col)
    posts_pi = PageInfo(has_next_page=False, end_cursor="c1", connection_key="timeline_list_feed_units", json_path="timeline_list_feed_units.page_info")
    reels_pi = PageInfo(has_next_page=False, end_cursor="rc1", connection_key="aggregated_fb_shorts", json_path="aggregated_fb_shorts.page_info")

    col.scroll_script = [
        [
            CollectedBatch(
                source="graphql",
                posts=[
                    Post(
                        id="p1",
                        owner_id="prof1",
                        owner_name="Brand One",
                        permalink="https://www.facebook.com/brandone/posts/p1",
                        text="Hello post",
                        created_at="2024-01-01T00:00:00Z",
                        reaction_count=5,
                        comment_count=1,
                        share_count=0,
                        image_urls=["https://media.example.com/p1_0.jpg"],
                        media=[MediaAsset(id="p1_0", url="https://media.example.com/p1_0.jpg", media_type="image")],
                    )
                ],
                page_info=posts_pi,
                page_infos=[posts_pi],
            )
        ],
        [],
        [],
    ]
    page.route_scripts["/reels"] = [
        [
            CollectedBatch(
                source="graphql",
                videos=[
                    Video(
                        id="r1",
                        is_reel=True,
                        title="Reel one",
                        owner_id="prof1",
                        owner_name="Brand One",
                        permalink="https://www.facebook.com/reel/r1",
                        created_at="2024-01-01T00:00:00Z",
                        progressive_url="https://media.example.com/r1_expired.mp4",
                        progressive_urls=["https://media.example.com/r1_expired.mp4"],
                        progressive_quality="HD",
                        quality_chosen="HD",
                        thumbnail_url="https://media.example.com/r1_thumb.jpg",
                        duration_ms=10000,
                        play_count_raw="1K",
                        reaction_count=10,
                        comment_count=2,
                        share_count=1,
                    ),
                    Video(
                        id="r2",
                        is_reel=True,
                        title="Reel two",
                        owner_id="prof1",
                        owner_name="Brand One",
                        permalink="https://www.facebook.com/reel/r2",
                        created_at="2024-01-01T00:00:00Z",
                        progressive_url="https://media.example.com/r2_ok.mp4",
                        progressive_urls=["https://media.example.com/r2_ok.mp4"],
                        progressive_quality="SD",
                        quality_chosen="SD",
                        thumbnail_url="https://media.example.com/r2_thumb.jpg",
                        duration_ms=10000,
                        play_count_raw="2K",
                        reaction_count=20,
                        comment_count=3,
                        share_count=2,
                    ),
                ],
                page_info=reels_pi,
                page_infos=[reels_pi],
            )
        ],
        [],
        [],
    ]
    page.reload_scripts = [
        [[CollectedBatch(source="graphql", posts=[Post(id="p1", owner_id="prof1")], page_info=posts_pi, page_infos=[posts_pi])], []],
        [[CollectedBatch(source="graphql", videos=[Video(id="r1", is_reel=True), Video(id="r2", is_reel=True)], page_info=reels_pi, page_infos=[reels_pi])], []],
    ]
    hum = _ScriptedHumanizer(cfg, col)
    session = _FakeSession(page, col, cfg)

    try:
        exit1, sums1 = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/brandone"],
                cfg,
                sections=("posts", "reels"),
                session=session,
                checkpoint=store,
                humanizer=hum,
                media_transport=transport,
                end_confirm_scrolls=2,
                wait_timeout=0.01,
                sleep_fn=_noop_sleep,
            )
        )
        assert exit1 == 0
        s1 = sums1[0]
        pdir = Path(cfg.paths.output_dir) / "prof1"

        # Verify profile, posts, and reels media links
        prof_json = json.loads((pdir / "profile.json").read_text(encoding="utf-8"))
        assert prof_json["profile_photo_local_path"] == "media/profile/prof1_profile.jpg"
        assert prof_json["cover_photo_local_path"] == "media/profile/prof1_cover.jpg"
        assert (pdir / "media/profile/prof1_profile.jpg").exists()

        posts_json = json.loads((pdir / "posts.json").read_text(encoding="utf-8"))
        assert posts_json[0]["media_local_paths"] == ["media/posts/p1_0.jpg"]
        assert posts_json[0]["media"][0]["local_path"] == "media/posts/p1_0.jpg"
        assert len(posts_json[0]["media_sha256s"]) == 1

        reels_json = json.loads((pdir / "reels.json").read_text(encoding="utf-8"))
        by_id = {r["id"]: r for r in reels_json}
        assert by_id["r1"]["local_path"] is None
        assert by_id["r1"]["media_missing_reason"] == "expired_403_410"
        assert by_id["r2"]["local_path"] == "media/reels/r2.mp4"
        assert by_id["r2"]["quality_chosen"] == "SD"

        assert s1["media_counts"]["by_section"]["reels"]["expired"] == 1
        assert any("expired" in g and "--repair-media" in g for g in s1["gaps"])

        # Pass 2: fresh browser page (repair_media refreshes URL for r1 and only navigates to /reels/)
        expired_mode = False
        page.url = "about:blank"
        page.gotos.clear()
        page.route_scripts["/reels"] = [
            [
                CollectedBatch(
                    source="graphql",
                    videos=[
                        Video(
                            id="r1",
                            is_reel=True,
                            owner_id="prof1",
                            progressive_url="https://media.example.com/r1_refreshed.mp4",
                            progressive_urls=["https://media.example.com/r1_refreshed.mp4"],
                            progressive_quality="HD",
                            quality_chosen="HD",
                        )
                    ],
                    page_info=reels_pi,
                    page_infos=[reels_pi],
                )
            ],
            [],
            [],
        ]
        page.reload_scripts = [
            [[CollectedBatch(source="graphql", videos=[Video(id="r1", is_reel=True)], page_info=reels_pi, page_infos=[reels_pi])], []],
        ]
        exit2, sums2 = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/brandone"],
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

    assert exit2 == 0
    assert page.gotos == ["https://www.facebook.com/brandone/reels/"]
    reels_after = json.loads((pdir / "reels.json").read_text(encoding="utf-8"))
    assert [r["id"] for r in reels_after] == ["r1", "r2"]
    by_id_after = {r["id"]: r for r in reels_after}
    assert by_id_after["r1"]["local_path"] == "media/reels/r1.mp4"
    assert by_id_after["r1"]["sha256"] == hashlib.sha256(_MINIMAL_MP4).hexdigest()
    assert by_id_after["r1"].get("media_missing_reason") is None
    assert sums2[0]["media_counts"]["by_section"]["reels"].get("expired", 0) == 0
    assert check_consistency_main([str(pdir), "--db", cfg.paths.checkpoint_db]) == 0
    assert validate_output_main([str(pdir), "--db", cfg.paths.checkpoint_db, "--no-report"]) == 0


def test_skip_media_flag_downloads_nothing_and_records_summary(tmp_path: Path) -> None:
    """skip_media=True creates no media files and flags media_counts.skipped_flag=True."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(cfg.paths.checkpoint_db)
    col = _FakeCollector()
    col.push(
        CollectedBatch(
            source="ssr",
            profiles=[Profile(id="prof1", name="Brand One", url="https://www.facebook.com/brandone", profile_photo_url="https://media.example.com/profile.jpg")],
        )
    )
    page = _FakePage(col)
    posts_pi = PageInfo(has_next_page=False, end_cursor="c1", connection_key="timeline_list_feed_units", json_path="timeline_list_feed_units.page_info")
    col.scroll_script = [
        [CollectedBatch(source="graphql", posts=[Post(id="p1", owner_id="prof1", image_urls=["https://media.example.com/p1.jpg"])], page_info=posts_pi, page_infos=[posts_pi])],
        [],
        [],
    ]
    page.route_scripts["/reels"] = [[], []]
    page.reload_scripts = [
        [[CollectedBatch(source="graphql", posts=[Post(id="p1", owner_id="prof1")], page_info=posts_pi, page_infos=[posts_pi])], []],
        [[]],
    ]
    hum = _ScriptedHumanizer(cfg, col)
    session = _FakeSession(page, col, cfg)

    try:
        exit_code, summaries = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/brandone"],
                cfg,
                skip_media=True,
                sections=("posts", "reels"),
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

    assert exit_code == 0
    assert summaries[0]["skip_media"] is True
    assert any("--skip-media" in g for g in summaries[0]["gaps"])
    assert not (Path(cfg.paths.output_dir) / "prof1" / "media").exists()


async def test_dash_only_records_reason_and_optional_ffmpeg_mux(tmp_path: Path, monkeypatch: Any) -> None:
    """DASH-only reels record media_missing_reason='dash_only' without ffmpeg, or mux when ffmpeg exists."""
    store = CheckpointStore(tmp_path / "cp_dash.sqlite")
    pdir = tmp_path / "out" / "prof1"

    def handler(request: httpx.Request) -> httpx.Response:
        if "audio" in request.url.path:
            return httpx.Response(200, content=b"dashaudio", headers={"Content-Type": "audio/mp4"})
        return httpx.Response(200, content=_MINIMAL_MP4, headers={"Content-Type": "video/mp4"})

    dl = MediaDownloader(
        store,
        throttle_seconds=0.0,
        backoff=BackoffConfig(initial_seconds=0.001, max_seconds=0.002, multiplier=1.5, max_attempts=2),
        transport=httpx.MockTransport(handler),
        sleep_fn=_noop_sleep,
    )
    dash_vid = Video(
        id="r_dash",
        is_reel=True,
        owner_id="prof1",
        dash_video_url="https://media.example.com/dash_v.mp4",
        dash_audio_url="https://media.example.com/dash_a.mp4",
        media_missing_reason="dash_only",
    )

    try:
        # Case 1: No ffmpeg on PATH -> preserves media_missing_reason="dash_only"
        monkeypatch.setattr("crawler.downloader.shutil.which", lambda _: None)
        no_ff = await download_videos_media(
            [dash_vid],
            profile_id="prof1",
            profile_dir=pdir,
            section_name="reels",
            downloader=dl,
        )
        assert no_ff[0].media_missing_reason == "dash_only"
        assert no_ff[0].local_path is None

        # Case 2: Mocked ffmpeg present -> downloads tracks + muxes into DASH_MERGED .mp4
        monkeypatch.setattr("crawler.downloader.shutil.which", lambda name: "ffmpeg" if name == "ffmpeg" else None)

        def fake_run(cmd: list[str], capture_output: bool = True, text: bool = True) -> subprocess.CompletedProcess[str]:
            Path(cmd[-1]).write_bytes(_MINIMAL_MP4)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr("crawler.downloader.subprocess.run", fake_run)
        with_ff = await download_videos_media(
            [dash_vid],
            profile_id="prof1",
            profile_dir=pdir,
            section_name="reels",
            downloader=dl,
        )
    finally:
        await dl.aclose()
        store.close()

    assert with_ff[0].local_path == "media/reels/r_dash.mp4"
    assert with_ff[0].quality_chosen == "DASH_MERGED"
    assert with_ff[0].media_missing_reason is None
    assert (pdir / "media/reels/r_dash.mp4").read_bytes() == _MINIMAL_MP4


def test_check_media_zero_byte_truncated_and_ffprobe_duration_parity(tmp_path: Path, monkeypatch: Any) -> None:
    """scripts/check_media flags zero-byte, corrupt MP4 headers, and ffprobe duration mismatches."""
    pdir = tmp_path / "prof1"
    reels_dir = pdir / "media" / "reels"
    reels_dir.mkdir(parents=True)

    zero = reels_dir / "zero.mp4"
    zero.write_bytes(b"")
    corrupt = reels_dir / "corrupt.mp4"
    corrupt.write_bytes(b"not_an_mp4_header_at_all")
    valid = reels_dir / "r1.mp4"
    valid.write_bytes(_MINIMAL_MP4)

    (pdir / "reels.jsonl").write_text(
        json.dumps({"id": "r1", "duration_ms": 10000, "local_path": "media/reels/r1.mp4"}) + "\n",
        encoding="utf-8",
    )

    # Without ffprobe
    z_res, _ = check_media_target(zero, ffprobe_path="")
    c_res, _ = check_media_target(corrupt, ffprobe_path="")
    v_res, _ = check_media_target(valid, ffprobe_path="")
    assert z_res[0].ok is False and "Zero-byte" in z_res[0].reason
    assert c_res[0].ok is False and "Truncated" in c_res[0].reason
    assert v_res[0].ok is True

    # Mocked ffprobe: matching duration passes
    def fake_ffprobe_ok(cmd: list[str], capture_output: bool = True, text: bool = True) -> subprocess.CompletedProcess[str]:
        payload = {
            "format": {"duration": "10.1"},
            "streams": [{"codec_type": "video", "width": 720, "height": 1280}, {"codec_type": "audio"}],
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr("scripts.check_media.subprocess.run", fake_ffprobe_ok)
    probe_ok, used_probe = check_media_target(valid, ffprobe_path="ffprobe")
    assert used_probe is True
    assert probe_ok[0].ok is True
    assert probe_ok[0].resolution == "720x1280"
    assert probe_ok[0].audio == "yes"

    # Mocked ffprobe: huge duration mismatch fails
    def fake_ffprobe_bad(cmd: list[str], capture_output: bool = True, text: bool = True) -> subprocess.CompletedProcess[str]:
        payload = {
            "format": {"duration": "2.0"},
            "streams": [{"codec_type": "video", "width": 720, "height": 1280}],
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr("scripts.check_media.subprocess.run", fake_ffprobe_bad)
    probe_bad, _ = check_media_target(valid, ffprobe_path="ffprobe")
    assert probe_bad[0].ok is False
    assert "Duration mismatch" in probe_bad[0].reason
