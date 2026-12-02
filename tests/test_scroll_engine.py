"""Offline unit & integration tests for ScrollEngine, section crawlers, and CLI main.py."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from crawler.blockdetect import CrawlBlocked, RecoveryAction, StallDetector
from crawler.checkpoint import CheckpointStore
from crawler.config import (
    BrowserConfig,
    CooldownConfig,
    CrawlerConfig,
    LimitsConfig,
    PacingConfig,
    PathsConfig,
    ScrollDelayConfig,
    StallConfig,
)
from crawler.humanize import Humanizer
from crawler.main import run_crawl
from crawler.models import PageInfo, Post, Profile, Video
from crawler.sections.engine import JsonlSectionWriter, ScrollEngine, StopReason, select_scoped_page_info
from crawler.sections.header import crawl_header
from crawler.session import CollectedBatch, ResponseCollector, open_session
from scripts.check_consistency import main as check_consistency_main
from scripts.validate_output import main as validate_output_main


class FakeMouse:
    """Simulated Playwright mouse tracking pointer moves and wheel deltas."""

    def __init__(self, on_wheel: Callable[[int], None] | None = None) -> None:
        self.wheels: list[int] = []
        self.moves: list[tuple[float, float]] = []
        self._on_wheel = on_wheel

    async def move(self, x: float, y: float, steps: int = 1) -> None:
        self.moves.append((x, y))

    async def wheel(self, dx: float, dy: float) -> None:
        delta = int(dy)
        self.wheels.append(delta)
        if self._on_wheel is not None:
            self._on_wheel(delta)


class FakeCollector:
    """Minimal ResponseCollector lookalike driven deterministically by scroll callbacks."""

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
        batches = self.drain()
        return batches


class FakePage:
    """Fake Playwright Page supporting goto, reload, mouse, screenshots, and text inspection."""

    def __init__(
        self,
        collector: FakeCollector,
        *,
        url: str = "https://www.facebook.com/testbrand",
        text: str = "Test Brand\nPosts\nReels",
        on_scroll_step: Callable[[int], None] | None = None,
        on_action: Callable[[str], None] | None = None,
    ) -> None:
        self.url = url
        self._text = text
        self.collector = collector
        self.viewport_size = {"width": 1366, "height": 850}
        self.reloads = 0
        self.gotos: list[str] = []
        self._scroll_steps = 0
        self._on_scroll_step = on_scroll_step
        self._on_action = on_action
        self.route_scripts: dict[str, list[list[CollectedBatch]]] = {}
        self.reload_scripts: list[list[list[CollectedBatch]]] = []
        self.mouse = FakeMouse(on_wheel=self._handle_wheel)

    def _handle_wheel(self, delta: int) -> None:
        if delta < 0:
            if self._on_action is not None:
                self._on_action("jiggle")
            return
        # Treat net forward wheel scroll in ScrollEngine as delivering the next batch if queued
        if delta > 0 and self._on_scroll_step is not None:
            self._scroll_steps += 1
            self._on_scroll_step(self._scroll_steps)

    async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.url = url
        self.gotos.append(url)
        if self._on_action is not None:
            self._on_action("renavigate")
        for key, script in self.route_scripts.items():
            if key in url:
                self.collector.scroll_script = list(script)
                self.collector._scroll_idx = 0
                self.collector.push_for_scroll()
                break

    async def reload(self, wait_until: str = "domcontentloaded") -> None:
        self.reloads += 1
        if self._on_action is not None:
            self._on_action("reload")
        if self.reload_scripts:
            next_script = self.reload_scripts.pop(0)
            self.collector.scroll_script = list(next_script)
            self.collector._scroll_idx = 0
            self.collector.push_for_scroll()

    async def inner_text(self, selector: str) -> str:
        return self._text

    async def content(self) -> str:
        return f"<html><body>{self._text}</body></html>"

    async def screenshot(self, path: str, full_page: bool = False) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")


class FakeSession:
    """Fake BrowserSession wrapping FakePage, FakeCollector, and CrawlerConfig."""

    def __init__(self, page: FakePage, collector: FakeCollector, config: CrawlerConfig) -> None:
        self.page = page
        self.collector = collector
        self.config = config


def _make_config(tmp_path: Path) -> CrawlerConfig:
    return CrawlerConfig(
        browser=BrowserConfig(),
        pacing=PacingConfig(
            dwell_min_seconds=0.0,
            dwell_median_seconds=0.0,
            dwell_max_seconds=0.0,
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
        limits=LimitsConfig(max_scrolls_per_section=50, per_profile_cooldown_seconds=0.0),
        paths=PathsConfig(output_dir=str(tmp_path / "output"), checkpoint_db=str(tmp_path / "checkpoint.sqlite")),
    )


def _make_humanizer(cfg: CrawlerConfig) -> Humanizer:
    async def noop_sleep(_: float) -> None:
        return None

    return Humanizer(pacing=cfg.pacing, seed=42, rate_limiter=None, sleep_fn=noop_sleep)


def _post_batch(
    post_ids: list[str],
    *,
    has_next_page: bool,
    end_cursor: str | None,
    connection_key: str | None = "timeline_list_feed_units",
    json_path: str | None = "node.timeline_list_feed_units.page_info",
    friendly_name: str | None = "ProfileCometTimelineFeedRefetchQuery",
) -> CollectedBatch:
    posts = [
        Post(
            id=pid,
            owner_id="prof1",
            owner_name="Test Brand",
            permalink=f"https://www.facebook.com/testbrand/posts/{pid}",
            text=f"Post text {pid}",
        )
        for pid in post_ids
    ]
    pi = PageInfo(
        has_next_page=has_next_page,
        end_cursor=end_cursor,
        connection_key=connection_key,
        json_path=json_path,
        friendly_name=friendly_name,
    )
    return CollectedBatch(
        source="graphql",
        friendly_name=friendly_name,
        posts=posts,
        page_info=pi,
        page_infos=[pi],
    )


def _extract_posts(batches: list[CollectedBatch]) -> tuple[list[Post], PageInfo]:
    by_id: dict[str, Post] = {}
    latest_pi = PageInfo()
    for b in batches:
        for p in b.posts:
            by_id[p.id] = p
        if b.page_info.end_cursor is not None or b.page_info.has_next_page or b.posts:
            latest_pi = b.page_info
    return list(by_id.values()), latest_pi


def _single_scroll_page(collector: FakeCollector, script: list[list[CollectedBatch]], **kwargs: Any) -> FakePage:
    collector.scroll_script = script
    delivered_scrolls: set[int] = set()

    def on_step(step: int) -> None:
        # Humanizer runs a multi-chunk wheel per scroll; push one scripted scroll per human_scroll call.
        _ = step
        pass

    page = FakePage(collector, on_scroll_step=on_step, **kwargs)
    _ = delivered_scrolls
    return page


class _OneBatchPerScrollHumanizer(Humanizer):
    """Deterministic humanizer executing one wheel per scroll and feeding the collector once."""

    def __init__(self, cfg: CrawlerConfig, collector: FakeCollector, on_scroll: Callable[[int], None] | None = None) -> None:
        async def noop_sleep(_: float) -> None:
            return None

        super().__init__(pacing=cfg.pacing, seed=1, rate_limiter=None, sleep_fn=noop_sleep)
        self._collector = collector
        self._on_scroll = on_scroll
        self._call = 0

    async def human_scroll(self, page: Any, *, dwell_scale: float = 1.0) -> list[int]:
        self._call += 1
        await page.mouse.wheel(0, 500)
        if self._on_scroll is not None:
            self._on_scroll(self._call)
        self._collector.push_for_scroll()
        return [500]


def test_end_of_feed_requires_confirmation_scrolls_and_late_item_resets(tmp_path: Path) -> None:
    """END_OF_FEED requires scoped has_next=False + N confirm scrolls + reload fast-forward."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(tmp_path / "eof.sqlite")
    store.upsert_profile("prof1", url="https://www.facebook.com/testbrand", name="Test Brand")

    try:
        # Case A: batch on scroll 1 sets has_next_page=False -> 2 empty confirm scrolls + reload confirm
        collector = FakeCollector()
        collector.scroll_script = [
            [_post_batch(["p1", "p2"], has_next_page=False, end_cursor="c1")],
            [],
            [],
        ]
        page = FakePage(collector)
        page.reload_scripts = [
            [
                [_post_batch(["p1", "p2"], has_next_page=False, end_cursor="c1")],
                [],
            ]
        ]
        hum = _OneBatchPerScrollHumanizer(cfg, collector)
        engine = ScrollEngine(
            page=page,
            collector=collector,
            checkpoint=store,
            profile_id="prof1",
            section_name="posts",
            item_type="post",
            section_url="https://www.facebook.com/testbrand",
            extract_items=_extract_posts,
            humanizer=hum,
            stall_config=cfg.stall,
            end_confirm_scrolls=2,
            accepted_connections=("timeline_list_feed_units",),
            wait_timeout=0.01,
        )
        res = asyncio.run(engine.run())
        assert res.stop_reason == StopReason.END_OF_FEED
        assert res.total_items == 2
        assert res.scrolls == 3
        assert page.reloads == 1
        state = store.get_resume_state("prof1", "posts")
        assert state is not None
        assert state.status == "done"
        assert state.stop_reason == "END_OF_FEED"

        # Case B: late item arrives on confirm scroll 1, forcing 2 fresh confirm scrolls + reload confirm
        collector_b = FakeCollector()
        collector_b.scroll_script = [
            [_post_batch(["b1"], has_next_page=False, end_cursor="cb1")],
            [],
            [_post_batch(["b2"], has_next_page=False, end_cursor="cb2")],
            [],
            [],
        ]
        page_b = FakePage(collector_b)
        page_b.reload_scripts = [
            [
                [_post_batch(["b1", "b2"], has_next_page=False, end_cursor="cb2")],
                [],
            ]
        ]
        hum_b = _OneBatchPerScrollHumanizer(cfg, collector_b)
        engine_b = ScrollEngine(
            page=page_b,
            collector=collector_b,
            checkpoint=store,
            profile_id="prof_late",
            section_name="posts",
            item_type="post",
            section_url="https://www.facebook.com/testbrand",
            extract_items=_extract_posts,
            humanizer=hum_b,
            stall_config=cfg.stall,
            end_confirm_scrolls=2,
            accepted_connections=("timeline_list_feed_units",),
            wait_timeout=0.01,
        )
        store.upsert_profile("prof_late", url="https://www.facebook.com/testbrand")
        res_b = asyncio.run(engine_b.run())
        assert res_b.stop_reason == StopReason.END_OF_FEED
        assert res_b.total_items == 2
        assert res_b.scrolls == 5
        assert page_b.reloads == 1
    finally:
        store.close()


def test_stall_detector_ladder_escalation_and_abort(tmp_path: Path) -> None:
    """Stall recovery escalates strictly WAIT -> SCROLL_JIGGLE -> RELOAD -> RENAVIGATE -> ABORT."""
    cfg = _make_config(tmp_path)
    detector = StallDetector(cfg.stall)
    observed_actions = [detector.record_scroll(new_items=0, new_responses=0) for _ in range(5)]
    assert observed_actions == [
        RecoveryAction.WAIT,
        RecoveryAction.SCROLL_JIGGLE,
        RecoveryAction.RELOAD,
        RecoveryAction.RENAVIGATE,
        RecoveryAction.ABORT,
    ]

    store = CheckpointStore(tmp_path / "stall.sqlite")
    store.upsert_profile("prof1", url="https://www.facebook.com/testbrand")
    actions: list[str] = []

    async def record_sleep(seconds: float) -> None:
        if seconds == cfg.stall.wait_seconds:
            actions.append("wait")

    collector = FakeCollector()

    def record_action(name: str) -> None:
        if name == "jiggle" and actions and actions[-1] == "jiggle":
            return
        actions.append(name)

    page = FakePage(collector, on_action=record_action)
    hum = _OneBatchPerScrollHumanizer(cfg, collector)
    engine = ScrollEngine(
        page=page,
        collector=collector,
        checkpoint=store,
        profile_id="prof1",
        section_name="posts",
        item_type="post",
        section_url="https://www.facebook.com/testbrand",
        extract_items=_extract_posts,
        humanizer=hum,
        stall_config=cfg.stall,
        wait_timeout=0.01,
        sleep_fn=record_sleep,
    )
    try:
        res = asyncio.run(engine.run())
        assert res.stop_reason == StopReason.STALL_ABORT
        assert actions == ["wait", "jiggle", "reload", "renavigate"]
        assert page.reloads == 1
        assert page.gotos == ["https://www.facebook.com/testbrand"]
        state = store.get_resume_state("prof1", "posts")
        assert state is not None
        assert state.status == "stalled"
        assert state.stop_reason == "STALL_ABORT"
    finally:
        store.close()


def test_resume_after_interrupt_fast_forwards_zero_duplicates_and_parity(tmp_path: Path) -> None:
    """Killing mid-section, reopening DB, and resuming matches uninterrupted crawl with zero duplicate saves."""
    cfg = _make_config(tmp_path)

    # Reference uninterrupted run over 6 posts
    ref_store = CheckpointStore(tmp_path / "ref.sqlite")
    ref_store.upsert_profile("prof1", url="https://www.facebook.com/testbrand")
    ref_writer = JsonlSectionWriter(tmp_path / "ref_posts.jsonl", tmp_path / "ref_posts.json")
    ref_collector = FakeCollector()
    ref_collector.scroll_script = [
        [_post_batch(["p1", "p2"], has_next_page=True, end_cursor="c1")],
        [_post_batch(["p3", "p4"], has_next_page=True, end_cursor="c2")],
        [_post_batch(["p5", "p6"], has_next_page=False, end_cursor="c3")],
        [],
        [],
    ]
    ref_engine = ScrollEngine(
        page=FakePage(ref_collector),
        collector=ref_collector,
        checkpoint=ref_store,
        profile_id="prof1",
        section_name="posts",
        item_type="post",
        section_url="https://www.facebook.com/testbrand",
        extract_items=_extract_posts,
        humanizer=_OneBatchPerScrollHumanizer(cfg, ref_collector),
        stall_config=cfg.stall,
        on_new_item=ref_writer.append,
        wait_timeout=0.01,
    )
    try:
        ref_res = asyncio.run(ref_engine.run())
        ref_writer.finalize_json_array()
    finally:
        ref_writer.close()
        ref_store.close()
    assert ref_res.total_items == 6

    # Interrupted run 1: fails on scroll 3 after saving p1..p4
    db_path = tmp_path / "resume.sqlite"
    jsonl_path = tmp_path / "posts.jsonl"
    json_path = tmp_path / "posts.json"
    store1 = CheckpointStore(db_path)
    store1.upsert_profile("prof1", url="https://www.facebook.com/testbrand")
    writer1 = JsonlSectionWriter(jsonl_path, json_path)
    col1 = FakeCollector()
    col1.scroll_script = [
        [_post_batch(["p1", "p2"], has_next_page=True, end_cursor="c1")],
        [_post_batch(["p3", "p4"], has_next_page=True, end_cursor="c2")],
    ]

    def abort_on_third(scroll_num: int) -> None:
        if scroll_num == 3:
            raise KeyboardInterrupt("simulated ctrl-c")

    eng1 = ScrollEngine(
        page=FakePage(col1),
        collector=col1,
        checkpoint=store1,
        profile_id="prof1",
        section_name="posts",
        item_type="post",
        section_url="https://www.facebook.com/testbrand",
        extract_items=_extract_posts,
        humanizer=_OneBatchPerScrollHumanizer(cfg, col1, on_scroll=abort_on_third),
        stall_config=cfg.stall,
        on_new_item=writer1.append,
        wait_timeout=0.01,
    )
    interrupted = False
    try:
        asyncio.run(eng1.run())
    except KeyboardInterrupt:
        interrupted = True
    finally:
        writer1.close()
        store1.close()
    assert interrupted

    partial_lines = [json.loads(line)["id"] for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line]
    assert partial_lines == ["p1", "p2", "p3", "p4"]

    # Reopen SQLite DB and resume; feed replays top items p1..p4 before yielding p5..p6
    store2 = CheckpointStore(db_path)
    state_mid = store2.get_resume_state("prof1", "posts")
    assert state_mid is not None
    assert state_mid.status == "interrupted"
    assert state_mid.stop_reason == "INTERRUPTED"

    upserted_ids: list[str] = []
    orig_upsert = store2.upsert_item

    def spy_upsert(pid: str, itype: str, iid: str, model: Any) -> bool:
        upserted_ids.append(iid)
        return orig_upsert(pid, itype, iid, model)

    store2.upsert_item = spy_upsert  # type: ignore[method-assign]

    writer2 = JsonlSectionWriter(jsonl_path, json_path)
    col2 = FakeCollector()
    col2.scroll_script = [
        [_post_batch(["p1", "p2"], has_next_page=True, end_cursor="c1")],
        [_post_batch(["p3", "p4"], has_next_page=True, end_cursor="c2")],
        [_post_batch(["p5", "p6"], has_next_page=False, end_cursor="c3")],
        [],
        [],
    ]
    eng2 = ScrollEngine(
        page=FakePage(col2),
        collector=col2,
        checkpoint=store2,
        profile_id="prof1",
        section_name="posts",
        item_type="post",
        section_url="https://www.facebook.com/testbrand",
        extract_items=_extract_posts,
        humanizer=_OneBatchPerScrollHumanizer(cfg, col2),
        stall_config=cfg.stall,
        on_new_item=writer2.append,
        resume=True,
        wait_timeout=0.01,
    )
    try:
        res2 = asyncio.run(eng2.run())
        final_count = writer2.finalize_json_array()
        resumed_db_ids = sorted(item["id"] for item in store2.get_items("prof1", "post"))
    finally:
        writer2.close()
        store2.close()

    assert res2.stop_reason == StopReason.END_OF_FEED
    assert res2.new_items == 2
    assert res2.total_items == 6
    assert upserted_ids == ["p5", "p6"]
    assert final_count == 6
    ref_ids = sorted(item["id"] for item in json.loads((tmp_path / "ref_posts.json").read_text(encoding="utf-8")))
    final_ids = sorted(item["id"] for item in json.loads(json_path.read_text(encoding="utf-8")))
    assert final_ids == ref_ids == resumed_db_ids


def test_mid_crawl_block_saves_checkpoint_and_cli_exits_nonzero(tmp_path: Path) -> None:
    """Mid-crawl CrawlBlocked saves checkpoint state=BLOCK and causes run_crawl to exit non-zero."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(cfg.paths.checkpoint_db)
    col = FakeCollector()
    col.push(
        CollectedBatch(
            source="ssr",
            profiles=[Profile(id="prof1", name="Test Brand", url="https://www.facebook.com/testbrand")],
            page_info=PageInfo(),
        )
    )

    page = FakePage(col)

    def block_on_second_scroll(step: int) -> None:
        if step == 1:
            col.push(_post_batch(["p1", "p2"], has_next_page=True, end_cursor="c1"))
        elif step == 2:
            page.url = "https://www.facebook.com/checkpoint/?next=https%3A%2F%2Fwww.facebook.com%2F"

    class StepHum(_OneBatchPerScrollHumanizer):
        pass

    hum = StepHum(cfg, col, on_scroll=block_on_second_scroll)
    session = FakeSession(page, col, cfg)

    async def noop_sleep(_: float) -> None:
        return None

    try:
        exit_code, _ = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/testbrand"],
                cfg,
                sections=("posts", "reels"),
                session=session,
                checkpoint=store,
                humanizer=hum,
                wait_timeout=0.01,
                sleep_fn=noop_sleep,
            )
        )
        assert exit_code != 0
        state = store.get_resume_state("prof1", "posts")
        assert state is not None
        assert state.status == "blocked"
        assert state.stop_reason == "BLOCK"
        assert len(store.get_items("prof1", "post")) == 2
        summary = json.loads((Path(cfg.paths.output_dir) / "prof1" / "summary.json").read_text(encoding="utf-8"))
        assert summary["stop_reasons"]["posts"] == "BLOCK"
    finally:
        store.close()


def test_max_items_cap_enforced_exactly(tmp_path: Path) -> None:
    """Setting max_items=3 captures strictly 3 items and marks stop_reason=CAP."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(tmp_path / "cap.sqlite")
    store.upsert_profile("prof1", url="https://www.facebook.com/testbrand")
    jsonl_path = tmp_path / "cap_posts.jsonl"
    writer = JsonlSectionWriter(jsonl_path, tmp_path / "cap_posts.json")
    col = FakeCollector()
    col.scroll_script = [
        [_post_batch(["p1", "p2"], has_next_page=True, end_cursor="c1")],
        [_post_batch(["p3", "p4"], has_next_page=True, end_cursor="c2")],
        [_post_batch(["p5", "p6"], has_next_page=True, end_cursor="c3")],
    ]
    eng = ScrollEngine(
        page=FakePage(col),
        collector=col,
        checkpoint=store,
        profile_id="prof1",
        section_name="posts",
        item_type="post",
        section_url="https://www.facebook.com/testbrand",
        extract_items=_extract_posts,
        humanizer=_OneBatchPerScrollHumanizer(cfg, col),
        stall_config=cfg.stall,
        max_items=3,
        on_new_item=writer.append,
        wait_timeout=0.01,
    )
    try:
        res = asyncio.run(eng.run())
        writer.finalize_json_array()
        saved_ids = [item["id"] for item in store.get_items("prof1", "post")]
    finally:
        writer.close()
        store.close()

    assert res.stop_reason == StopReason.CAP
    assert res.total_items == 3
    assert len(saved_ids) == 3
    assert saved_ids == ["p1", "p2", "p3"]
    cap_store = CheckpointStore(tmp_path / "cap.sqlite")
    try:
        cap_state = cap_store.get_resume_state("prof1", "posts")
        assert cap_state is not None
        assert cap_state.status == "capped"
        assert cap_state.stop_reason == "CAP"
    finally:
        cap_store.close()


def test_main_end_to_end_offline_outputs_and_summary(tmp_path: Path) -> None:
    """main.run_crawl produces profile.json, landing.png, posts/reels JSON+JSONL, and summary.json."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(cfg.paths.checkpoint_db)
    col = FakeCollector()
    col.push(
        CollectedBatch(
            source="ssr",
            profiles=[Profile(id="prof1", name="Test Brand", follower_count=500, url="https://www.facebook.com/testbrand")],
            posts=[Post(id="p1", text="Landing post")],
            page_info=PageInfo(has_next_page=True, end_cursor="c1"),
        )
    )
    page = FakePage(col)
    page.route_scripts["/reels"] = [
        [
            CollectedBatch(
                source="graphql",
                friendly_name="ProfileCometAppCollectionReelsRendererPaginationQuery",
                videos=[Video(id="r1", is_reel=True, play_count_raw="100"), Video(id="r2", is_reel=True, play_count_raw="200")],
                page_info=PageInfo(
                    has_next_page=False,
                    end_cursor="rc1",
                    connection_key="aggregated_fb_shorts",
                    json_path="aggregated_fb_shorts.page_info",
                    friendly_name="ProfileCometAppCollectionReelsRendererPaginationQuery",
                ),
            )
        ],
        [],
        [],
    ]

    col.scroll_script = [
        [_post_batch(["p2"], has_next_page=False, end_cursor="c2")],
        [],
        [],
    ]
    page.reload_scripts = [
        [
            [_post_batch(["p1", "p2"], has_next_page=False, end_cursor="c2")],
            [],
        ],
        [
            [
                CollectedBatch(
                    source="graphql",
                    friendly_name="ProfileCometAppCollectionReelsRendererPaginationQuery",
                    videos=[Video(id="r1", is_reel=True, play_count_raw="100"), Video(id="r2", is_reel=True, play_count_raw="200")],
                    page_info=PageInfo(
                        has_next_page=False,
                        end_cursor="rc1",
                        connection_key="aggregated_fb_shorts",
                        json_path="aggregated_fb_shorts.page_info",
                        friendly_name="ProfileCometAppCollectionReelsRendererPaginationQuery",
                    ),
                )
            ],
            [],
        ],
    ]
    hum = _OneBatchPerScrollHumanizer(cfg, col)
    session = FakeSession(page, col, cfg)

    async def noop_sleep(_: float) -> None:
        return None

    try:
        exit_code, summaries = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/testbrand"],
                cfg,
                sections=("posts", "reels"),
                session=session,
                checkpoint=store,
                humanizer=hum,
                end_confirm_scrolls=2,
                wait_timeout=0.01,
                sleep_fn=noop_sleep,
            )
        )
    finally:
        store.close()

    assert exit_code == 0
    assert len(summaries) == 1
    out_dir = Path(cfg.paths.output_dir) / "prof1"
    assert (out_dir / "profile.json").exists()
    assert (out_dir / "screenshots" / "landing.png").exists()
    assert (out_dir / "posts.jsonl").exists()
    assert (out_dir / "posts.json").exists()
    assert (out_dir / "reels.jsonl").exists()
    assert (out_dir / "reels.json").exists()
    assert (out_dir / "summary.json").exists()

    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["counts"] == {"posts": 2, "reels": 2, "about": 0}
    assert summary["stop_reasons"] == {"posts": "END_OF_FEED", "reels": "END_OF_FEED"}
    assert summary["confirmation_paths"] == {"posts": "reload_fast_forward", "reels": "reload_fast_forward"}
    assert summary["expected_vs_captured"]["followers"]["captured"] == 500
    assert len(json.loads((out_dir / "posts.json").read_text(encoding="utf-8"))) == 2
    assert len(json.loads((out_dir / "reels.json").read_text(encoding="utf-8"))) == 2


def test_main_keyboard_interrupt_flushes_jsonl_and_exits_cleanly(tmp_path: Path) -> None:
    """Ctrl+C mid-crawl flushes checkpoint/JSONL/summary cleanly and returns 130."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(cfg.paths.checkpoint_db)
    col = FakeCollector()
    col.push(
        CollectedBatch(
            source="ssr",
            profiles=[Profile(id="prof1", name="Test Brand", url="https://www.facebook.com/testbrand")],
            page_info=PageInfo(),
        )
    )
    col.scroll_script = [
        [_post_batch(["p1", "p2"], has_next_page=True, end_cursor="c1")],
    ]
    page = FakePage(col)

    def interrupt_second_scroll(step: int) -> None:
        if step == 2:
            raise KeyboardInterrupt("user ctrl-c")

    hum = _OneBatchPerScrollHumanizer(cfg, col, on_scroll=interrupt_second_scroll)
    session = FakeSession(page, col, cfg)

    async def noop_sleep(_: float) -> None:
        return None

    try:
        exit_code, _ = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/testbrand"],
                cfg,
                sections=("posts", "reels"),
                session=session,
                checkpoint=store,
                humanizer=hum,
                wait_timeout=0.01,
                sleep_fn=noop_sleep,
            )
        )
        assert exit_code == 130
        out_dir = Path(cfg.paths.output_dir) / "prof1"
        jsonl_ids = [json.loads(line)["id"] for line in (out_dir / "posts.jsonl").read_text(encoding="utf-8").splitlines() if line]
        assert jsonl_ids == ["p1", "p2"]
        summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
        assert summary["stop_reasons"]["posts"] == "INTERRUPTED"
    finally:
        store.close()


def test_scoped_page_info_ignores_foreign_and_replays_live_retraction_pattern(tmp_path: Path, caplog: Any) -> None:
    """Replay live false-end pattern: foreign/unscoped PageInfo ignored, retraction logged, waits for full confirmation."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(tmp_path / "scoped.sqlite")
    store.upsert_profile("prof1", url="https://www.facebook.com/testbrand")

    # Verify ResponseCollector tags friendly_name + json_path on PageInfo accurately
    raw_collector = ResponseCollector()
    sample_payload = [
        {
            "data": {
                "node": {
                    "timeline_list_feed_units": {
                        "edges": [],
                        "page_info": {"has_next_page": False, "end_cursor": "tl_end"},
                    },
                    "feedback": {
                        "comments": {
                            "page_info": {"has_next_page": False, "end_cursor": "cmt_end"},
                        }
                    },
                }
            }
        }
    ]
    gql_batch = raw_collector._parse_graphql_objects(
        sample_payload,
        friendly_name="ProfileCometTimelineFeedRefetchQuery",
        doc_id="123",
        url="https://www.facebook.com/api/graphql/",
        error_codes=[],
        error_messages=[],
    )
    assert gql_batch.page_info.friendly_name == "ProfileCometTimelineFeedRefetchQuery"
    assert gql_batch.page_info.connection_key == "timeline_list_feed_units"
    assert gql_batch.page_info.json_path is not None
    assert "timeline_list_feed_units.page_info" in gql_batch.page_info.json_path

    # Foreign and unscoped PageInfo must be ignored by select_scoped_page_info
    foreign_batch = _post_batch([], has_next_page=False, end_cursor="cmt1", connection_key="comments", json_path="feedback.comments.page_info")
    unscoped_batch = _post_batch([], has_next_page=False, end_cursor="raw1", connection_key=None, json_path=None, friendly_name=None)
    assert select_scoped_page_info([foreign_batch, unscoped_batch], accepted_connections=("timeline_list_feed_units",)) is None

    # Live failure pattern replay: (new, foreign false, 6 quiet scrolls while waitng, new, scoped false, 6 empty, reload confirm)
    col = FakeCollector()
    col.scroll_script = [
        # 1: new + scoped has_next=True
        [_post_batch(["p1", "p2"], has_next_page=True, end_cursor="c1")],
        # 2: new + foreign comments.page_info has_next=False -> MUST BE IGNORED
        [_post_batch(["p3"], has_next_page=False, end_cursor="cmt1", connection_key="comments", json_path="feedback.comments.page_info")],
        # 3: unscoped PageInfo has_next=False -> MUST BE IGNORED
        [_post_batch([], has_next_page=False, end_cursor="unscoped1", connection_key=None, json_path=None, friendly_name=None)],
        # 4: scoped timeline_list_feed_units has_next=False -> starts end confirmation
        [_post_batch([], has_next_page=False, end_cursor="c2")],
        [],
        [],
        [],
        # 8: new post arrives! Must retract end signal cleanly
        [_post_batch(["p4"], has_next_page=True, end_cursor="c3")],
        # 9: new post + scoped has_next=False again
        [_post_batch(["p5"], has_next_page=False, end_cursor="c4")],
        # 10..15: 6 empty confirmation scrolls
        [],
        [],
        [],
        [],
        [],
        [],
    ]
    page = FakePage(col)
    page.reload_scripts = [
        [
            [_post_batch(["p1", "p2", "p3", "p4", "p5"], has_next_page=False, end_cursor="c4")],
            [],
        ]
    ]
    hum = _OneBatchPerScrollHumanizer(cfg, col)
    eng = ScrollEngine(
        page=page,
        collector=col,
        checkpoint=store,
        profile_id="prof1",
        section_name="posts",
        item_type="post",
        section_url="https://www.facebook.com/testbrand",
        extract_items=_extract_posts,
        humanizer=hum,
        stall_config=StallConfig(
            max_stagnant_scrolls=10,
            max_wait_retries=1,
            max_jiggle_retries=1,
            max_reload_retries=1,
            max_renavigate_retries=1,
        ),
        end_confirm_scrolls=cfg.limits.end_confirm_scrolls,
        accepted_connections=("timeline_list_feed_units",),
        wait_timeout=0.01,
    )
    try:
        with caplog.at_level(logging.WARNING):
            res = asyncio.run(eng.run())
    finally:
        store.close()

    assert res.stop_reason == StopReason.END_OF_FEED
    assert res.total_items == 5
    assert page.reloads == 1
    assert any("end signal retracted" in rec.message and rec.levelno == logging.WARNING for rec in caplog.records)


def test_confirmation_pass_retracts_on_unseen_id_and_ends_only_after_clean_pass(tmp_path: Path, caplog: Any) -> None:
    """END_OF_FEED must wait for 6 empty confirm scrolls AND a reload+fast-forward pass finding no unseen ids."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(tmp_path / "conf_pass.sqlite")
    store.upsert_profile("prof1", url="https://www.facebook.com/testbrand")

    col = FakeCollector()
    col.scroll_script = [
        [_post_batch(["p1", "p2"], has_next_page=False, end_cursor="c1")],
        [],
        [],
        [],
        [],
        [],
        [],
        # Resumed scrolls after reload #1 surfaced p3 and retracted end signal:
        [],
        [],
        [],
        [],
        [],
        [],
    ]
    page = FakePage(col)
    page.reload_scripts = [
        # Confirmation pass #1 finds unseen p3 during fast-forward -> retracts!
        [
            [_post_batch(["p1", "p2"], has_next_page=True, end_cursor="c1")],
            [_post_batch(["p3"], has_next_page=False, end_cursor="c2")],
        ],
        # Confirmation pass #2 sees only seen p1..p3 and empty follow-up -> confirms END_OF_FEED!
        [
            [_post_batch(["p1", "p2", "p3"], has_next_page=False, end_cursor="c2")],
            [],
        ],
    ]
    eng = ScrollEngine(
        page=page,
        collector=col,
        checkpoint=store,
        profile_id="prof1",
        section_name="posts",
        item_type="post",
        section_url="https://www.facebook.com/testbrand",
        extract_items=_extract_posts,
        humanizer=_OneBatchPerScrollHumanizer(cfg, col),
        stall_config=cfg.stall,
        end_confirm_scrolls=6,
        accepted_connections=("timeline_list_feed_units",),
        wait_timeout=0.01,
    )
    try:
        with caplog.at_level(logging.WARNING):
            res = asyncio.run(eng.run())
    finally:
        store.close()

    assert res.stop_reason == StopReason.END_OF_FEED
    assert res.total_items == 3
    assert page.reloads == 2
    assert any("end signal retracted" in rec.message and rec.levelno == logging.WARNING for rec in caplog.records)


def test_humanizer_enforces_scroll_delay_min_gap_and_logs_actual_gap(caplog: Any) -> None:
    """Humanizer enforces scroll_delay.min_s >= 3s between scrolls and logs actual gap."""
    clock = [100.0]
    sleeps: list[float] = []

    def now_fn() -> float:
        return clock[0]

    async def sleep_fn(secs: float) -> None:
        sleeps.append(secs)
        clock[0] += secs

    pacing = PacingConfig(
        scroll_delay=ScrollDelayConfig(min_s=3.0, median_s=3.0, max_s=4.0, sigma=0.0),
        back_scroll_probability=0.0,
        scroll_min_px=400,
        scroll_max_px=400,
    )
    hum = Humanizer(pacing=pacing, seed=7, rate_limiter=None, sleep_fn=sleep_fn, now_fn=now_fn)
    dummy_page = FakePage(FakeCollector())

    async def run_two_scrolls() -> None:
        await hum.human_scroll(dummy_page)
        # Rewind virtual clock since previous dwell to simulate fast external response (< 3s since last scroll)
        hum._last_scroll_at = clock[0] - 0.5
        await hum.human_scroll(dummy_page)

    with caplog.at_level(logging.INFO):
        asyncio.run(run_two_scrolls())

    assert any(abs(s - 2.5) < 1e-6 for s in sleeps)
    assert any("Scroll gap:" in rec.message and "min_s=3.00s" in rec.message for rec in caplog.records)


def test_header_log_sanitizes_control_chars_and_logs_clean_source(tmp_path: Path, caplog: Any) -> None:
    """Header logging cleans control characters in profile name and emits clean source=ssr+graphql."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(cfg.paths.checkpoint_db)
    col = FakeCollector()
    col.push(CollectedBatch(source="ssr", profiles=[Profile(id="prof1", name="Test\r\nBrand", url="https://www.facebook.com/testbrand")]))
    col.push(CollectedBatch(source="graphql", profiles=[Profile(id="prof1", name="Test\r\nBrand", category="Media")]))
    page = FakePage(col)
    session = FakeSession(page, col, cfg)

    from crawler.resolver import ProfileTarget, UrlKind

    target = ProfileTarget(
        input_url="https://www.facebook.com/testbrand",
        canonical_url="https://www.facebook.com/testbrand",
        kind=UrlKind.VANITY_PROFILE,
        profile_id="prof1",
        slug="testbrand",
        source="url",
    )
    try:
        with caplog.at_level(logging.INFO):
            res = asyncio.run(
                crawl_header(
                    target,
                    session,
                    store,
                    output_dir=Path(cfg.paths.output_dir),
                    humanizer=_make_humanizer(cfg),
                )
            )
    finally:
        store.close()

    assert res.source == "ssr+graphql"
    header_logs = [rec.message for rec in caplog.records if ":header]" in rec.message]
    assert any("source=ssr+graphql availability=OK name='Test Brand'" in msg for msg in header_logs)
    assert all("source=  =" not in msg for msg in header_logs)


def test_validate_output_checks_duplicates_counts_and_foreign_owners(tmp_path: Path) -> None:
    """scripts/validate_output.py enforces integrity, fill thresholds (90%), photo exemption, and N/A display."""
    pdir = tmp_path / "prof1"
    pdir.mkdir()
    (pdir / "summary.json").write_text(
        json.dumps({"profile_id": "prof1", "profile_key": "prof1", "counts": {"posts": 2, "reels": 1}}),
        encoding="utf-8",
    )
    (pdir / "posts.jsonl").write_text(
        json.dumps(
            {
                "id": "p1",
                "owner_id": "prof1",
                "text": "hello",
                "created_at": "2025-01-01T00:00:00Z",
                "reaction_count": 5,
                "comment_count": 2,
                "share_count": 1,
                "image_urls": ["https://cdn.example/1.jpg"],
            }
        )
        + "\n"
        # Photo-only post without text should be exempt from posts.text threshold
        + json.dumps(
            {
                "id": "p2",
                "owner_id": "prof1",
                "text": None,
                "created_at": "2025-01-01T00:00:00Z",
                "reaction_count": 4,
                "comment_count": 1,
                "share_count": 0,
                "image_urls": ["https://cdn.example/2.jpg"],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (pdir / "reels.jsonl").write_text(
        json.dumps(
            {
                "id": "r1",
                "owner_id": "prof1",
                "text": "reel caption",
                "created_at": "2025-01-01T00:00:00Z",
                "reaction_count": 10,
                "comment_count": 2,
                "share_count": 1,
                "progressive_url": "https://cdn.example/r1.mp4",
                "play_count_raw": "1K",
                "duration_ms": 15000,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    report_path = tmp_path / "OUTPUT_VALIDATION.md"
    assert validate_output_main([str(pdir), "--report", str(report_path)]) == 0
    assert report_path.exists()
    report_text = report_path.read_text(encoding="utf-8")
    assert "| N/A | N/A |" in report_text

    # Reels counts < 90% -> WARN (exit 0) and recorded under Threshold Warnings
    (pdir / "summary.json").write_text(
        json.dumps({"profile_id": "prof1", "profile_key": "prof1", "counts": {"posts": 2, "reels": 2}}),
        encoding="utf-8",
    )
    (pdir / "reels.jsonl").write_text(
        (pdir / "reels.jsonl").read_text(encoding="utf-8")
        + json.dumps(
            {
                "id": "r2",
                "owner_id": "prof1",
                "text": "reel 2",
                "created_at": "2025-01-01T00:00:00Z",
                "reaction_count": None,
                "comment_count": None,
                "share_count": None,
                "progressive_url": "https://cdn.example/r2.mp4",
                "play_count_raw": "2K",
                "duration_ms": 12000,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    warn_report = tmp_path / "WARN_VALIDATION.md"
    assert validate_output_main([str(pdir), "--report", str(warn_report)]) == 0
    warn_text = warn_report.read_text(encoding="utf-8")
    assert "## Threshold Warnings" in warn_text
    assert "reels.reaction_count" in warn_text
    assert "reels.comment_count" in warn_text
    assert "reels.share_count" in warn_text

    # Non-exempt required field (e.g. reels.duration < 90%) -> FAIL naming the field
    (pdir / "reels.jsonl").write_text(
        (pdir / "reels.jsonl").read_text(encoding="utf-8").replace('"duration_ms": 12000', '"duration_ms": null'),
        encoding="utf-8",
    )
    fail_report = tmp_path / "FAIL_VALIDATION.md"
    assert validate_output_main([str(pdir), "--report", str(fail_report)]) != 0
    fail_text = fail_report.read_text(encoding="utf-8")
    assert "## Threshold Failures" in fail_text
    assert "reels.duration" in fail_text

    # Foreign owner -> non-zero
    (pdir / "summary.json").write_text(
        json.dumps({"profile_id": "prof1", "profile_key": "prof1", "counts": {"posts": 1, "reels": 0}}),
        encoding="utf-8",
    )
    (pdir / "reels.jsonl").write_text("", encoding="utf-8")
    (pdir / "posts.jsonl").write_text(
        json.dumps({"id": "p1", "owner_id": "other_profile"}) + "\n",
        encoding="utf-8",
    )
    assert validate_output_main([str(pdir), "--no-report"]) != 0

    # Duplicate id -> non-zero
    (pdir / "posts.jsonl").write_text(
        json.dumps({"id": "p1", "owner_id": "prof1"}) + "\n" + json.dumps({"id": "p1", "owner_id": "prof1"}) + "\n",
        encoding="utf-8",
    )
    assert validate_output_main([str(pdir), "--no-report"]) != 0

    # Count mismatch -> non-zero
    (pdir / "posts.jsonl").write_text("", encoding="utf-8")
    assert validate_output_main([str(pdir), "--no-report"]) != 0


def test_confirmation_reload_early_has_next_true_does_not_retract_and_ends_on_has_next_false(
    tmp_path: Path, caplog: Any
) -> None:
    """Reload pass receiving early-page has_next=True without unseen IDs must NOT retract and ends END_OF_FEED."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(tmp_path / "reload_early.sqlite")
    store.upsert_profile("prof1", url="https://www.facebook.com/testbrand")

    col = FakeCollector()
    col.scroll_script = [
        [_post_batch(["p1", "p2"], has_next_page=False, end_cursor="c1")],
        [],
        [],
        [],
        [],
        [],
        [],
    ]
    page = FakePage(col)
    page.reload_scripts = [
        [
            [_post_batch(["p1"], has_next_page=True, end_cursor="c_early")],
            [_post_batch(["p2"], has_next_page=True, end_cursor="c_mid")],
            [_post_batch([], has_next_page=False, end_cursor="c1")],
        ]
    ]
    eng = ScrollEngine(
        page=page,
        collector=col,
        checkpoint=store,
        profile_id="prof1",
        section_name="posts",
        item_type="post",
        section_url="https://www.facebook.com/testbrand",
        extract_items=_extract_posts,
        humanizer=_OneBatchPerScrollHumanizer(cfg, col),
        stall_config=cfg.stall,
        end_confirm_scrolls=6,
        end_confirm_reload="always",
        accepted_connections=("timeline_list_feed_units",),
        wait_timeout=0.01,
    )
    try:
        with caplog.at_level(logging.WARNING):
            res = asyncio.run(eng.run())
    finally:
        store.close()

    assert res.stop_reason == StopReason.END_OF_FEED
    assert res.total_items == 2
    assert res.confirmation_path == "reload_fast_forward"
    assert page.reloads == 1
    assert not any("end signal retracted" in rec.message for rec in caplog.records)


def test_end_confirm_reload_auto_uses_jiggle_above_200_and_records_summary(tmp_path: Path, caplog: Any) -> None:
    """end_confirm_reload=auto uses scroll_jiggle when total_items > 200 and records path in summary.json."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(cfg.paths.checkpoint_db)
    store.upsert_profile("prof1", url="https://www.facebook.com/testbrand")
    for idx in range(201):
        store.upsert_item("prof1", "post", f"seed_{idx}", Post(id=f"seed_{idx}", text="x"))

    col = FakeCollector()
    col.scroll_script = [
        [_post_batch(["p_last"], has_next_page=False, end_cursor="c_last")],
        [],
        [],
    ]
    actions: list[str] = []
    page = FakePage(col, on_action=actions.append)
    eng = ScrollEngine(
        page=page,
        collector=col,
        checkpoint=store,
        profile_id="prof1",
        section_name="posts",
        item_type="post",
        section_url="https://www.facebook.com/testbrand",
        extract_items=_extract_posts,
        humanizer=_OneBatchPerScrollHumanizer(cfg, col),
        stall_config=cfg.stall,
        end_confirm_scrolls=2,
        end_confirm_reload="auto",
        end_confirm_reload_max_items=200,
        accepted_connections=("timeline_list_feed_units",),
        wait_timeout=0.01,
    )
    try:
        res = asyncio.run(eng.run())
    finally:
        store.close()

    assert res.stop_reason == StopReason.END_OF_FEED
    assert res.confirmation_path == "scroll_jiggle"
    assert page.reloads == 0
    assert "jiggle" in actions


def test_cap_stopped_section_resumes_and_continues_with_larger_or_no_cap(tmp_path: Path) -> None:
    """CAP never marks section permanently done; --resume with larger or removed cap continues crawling."""
    cfg = _make_config(tmp_path)
    db_path = tmp_path / "cap_resume.sqlite"
    jsonl_path = tmp_path / "posts.jsonl"
    json_path = tmp_path / "posts.json"

    # Pass 1: hit max_items=2 -> CAP
    store1 = CheckpointStore(db_path)
    store1.upsert_profile("prof1", url="https://www.facebook.com/testbrand")
    writer1 = JsonlSectionWriter(jsonl_path, json_path)
    col1 = FakeCollector()
    col1.scroll_script = [[_post_batch(["p1", "p2", "p3"], has_next_page=True, end_cursor="c1")]]
    eng1 = ScrollEngine(
        page=FakePage(col1),
        collector=col1,
        checkpoint=store1,
        profile_id="prof1",
        section_name="posts",
        item_type="post",
        section_url="https://www.facebook.com/testbrand",
        extract_items=_extract_posts,
        humanizer=_OneBatchPerScrollHumanizer(cfg, col1),
        stall_config=cfg.stall,
        max_items=2,
        on_new_item=writer1.append,
        accepted_connections=("timeline_list_feed_units",),
        wait_timeout=0.01,
    )
    try:
        res1 = asyncio.run(eng1.run())
        writer1.finalize_json_array()
        state1 = store1.get_resume_state("prof1", "posts")
    finally:
        writer1.close()
        store1.close()

    assert res1.stop_reason == StopReason.CAP
    assert res1.total_items == 2
    assert state1 is not None and state1.status == "capped"

    # Pass 2: resume with no cap -> continues past p1,p2 and completes END_OF_FEED
    store2 = CheckpointStore(db_path)
    writer2 = JsonlSectionWriter(jsonl_path, json_path)
    col2 = FakeCollector()
    col2.scroll_script = [
        [_post_batch(["p1", "p2"], has_next_page=True, end_cursor="c1")],
        [_post_batch(["p3", "p4"], has_next_page=False, end_cursor="c2")],
        [],
        [],
    ]
    page2 = FakePage(col2)
    page2.reload_scripts = [[[_post_batch(["p1", "p2", "p3", "p4"], has_next_page=False, end_cursor="c2")], []]]
    eng2 = ScrollEngine(
        page=page2,
        collector=col2,
        checkpoint=store2,
        profile_id="prof1",
        section_name="posts",
        item_type="post",
        section_url="https://www.facebook.com/testbrand",
        extract_items=_extract_posts,
        humanizer=_OneBatchPerScrollHumanizer(cfg, col2),
        stall_config=cfg.stall,
        max_items=None,
        end_confirm_scrolls=2,
        on_new_item=writer2.append,
        accepted_connections=("timeline_list_feed_units",),
        resume=True,
        wait_timeout=0.01,
    )
    try:
        res2 = asyncio.run(eng2.run())
        writer2.finalize_json_array()
        final_ids = sorted(i["id"] for i in store2.get_items("prof1", "post"))
        state2 = store2.get_resume_state("prof1", "posts")
    finally:
        writer2.close()
        store2.close()

    assert res2.skipped_done is False
    assert res2.stop_reason == StopReason.END_OF_FEED
    assert res2.new_items == 2
    assert res2.total_items == 4
    assert final_ids == ["p1", "p2", "p3", "p4"]
    assert state2 is not None and state2.status == "done" and state2.stop_reason == "END_OF_FEED"


def test_save_order_jsonl_before_sqlite_and_check_consistency_cli(tmp_path: Path) -> None:
    """Items write to JSONL BEFORE SQLite mark seen; mid-batch abort leaves SQLite <= JSONL; check_consistency detects mismatches."""
    cfg = _make_config(tmp_path)
    pdir = tmp_path / "prof1"
    pdir.mkdir()
    db_path = tmp_path / "checkpoints.sqlite"
    store = CheckpointStore(db_path)
    store.upsert_profile("prof1", url="https://www.facebook.com/testbrand")
    writer = JsonlSectionWriter(pdir / "posts.jsonl", pdir / "posts.json")

    events: list[tuple[str, str]] = []
    orig_upsert = store.upsert_item
    orig_append = writer.append

    def spy_append(item: Any) -> None:
        events.append(("jsonl", str(item.id)))
        if str(item.id) == "p_fail":
            raise RuntimeError("simulated disk error before sqlite")
        orig_append(item)

    def spy_upsert(pid: str, itype: str, iid: str, model: Any) -> bool:
        events.append(("sqlite", iid))
        return orig_upsert(pid, itype, iid, model)

    store.upsert_item = spy_upsert  # type: ignore[method-assign]

    col = FakeCollector()
    col.scroll_script = [[_post_batch(["p1", "p_fail"], has_next_page=False, end_cursor="c1")]]
    eng = ScrollEngine(
        page=FakePage(col),
        collector=col,
        checkpoint=store,
        profile_id="prof1",
        section_name="posts",
        item_type="post",
        section_url="https://www.facebook.com/testbrand",
        extract_items=_extract_posts,
        humanizer=_OneBatchPerScrollHumanizer(cfg, col),
        stall_config=cfg.stall,
        on_new_item=spy_append,
        wait_timeout=0.01,
    )
    raised_err = False
    try:
        try:
            asyncio.run(eng.run())
        except RuntimeError:
            raised_err = True
        sqlite_ids = store.get_seen_ids("prof1", "post")
    finally:
        writer.close()
        store.close()

    assert raised_err
    assert events == [("jsonl", "p1"), ("sqlite", "p1"), ("jsonl", "p_fail")]
    assert sqlite_ids == {"p1"}
    jsonl_ids = {json.loads(line)["id"] for line in (pdir / "posts.jsonl").read_text(encoding="utf-8").splitlines() if line}
    assert jsonl_ids == {"p1"}

    # check_consistency passes when matched, fails non-zero when an item is missing either side
    (pdir / "summary.json").write_text(
        json.dumps({"profile_id": "prof1", "counts": {"posts": 1, "reels": 0}}),
        encoding="utf-8",
    )
    assert check_consistency_main([str(pdir), "--db", str(db_path)]) == 0
    (pdir / "posts.jsonl").write_text("", encoding="utf-8")
    assert check_consistency_main([str(pdir), "--db", str(db_path)]) != 0


def test_long_fast_forward_with_seen_items_and_responses_never_escalates_stall(
    tmp_path: Path, caplog: Any
) -> None:
    """Long fast-forward receiving seen items and/or collector responses never triggers stall retries/RELOAD."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(tmp_path / "long_ff.sqlite")
    store.upsert_profile("prof1", url="https://www.facebook.com/testbrand")
    for idx in range(1, 21):
        store.upsert_item("prof1", "post", f"p{idx}", Post(id=f"p{idx}", text=f"t{idx}"))

    col = FakeCollector()
    col.scroll_script = [
        *[[_post_batch([f"p{i}", f"p{i+1}"], has_next_page=True, end_cursor=f"c{i}")] for i in range(1, 21, 2)],
        [_post_batch([], has_next_page=True, end_cursor="c_empty_resp1")],
        [_post_batch([], has_next_page=True, end_cursor="c_empty_resp2")],
        [_post_batch(["p21"], has_next_page=False, end_cursor="c_end")],
        [],
        [],
    ]
    page = FakePage(col)
    page.reload_scripts = [[[_post_batch([f"p{i}" for i in range(1, 22)], has_next_page=False, end_cursor="c_end")], []]]

    eng = ScrollEngine(
        page=page,
        collector=col,
        checkpoint=store,
        profile_id="prof1",
        section_name="posts",
        item_type="post",
        section_url="https://www.facebook.com/testbrand",
        extract_items=_extract_posts,
        humanizer=_OneBatchPerScrollHumanizer(cfg, col),
        stall_config=StallConfig(
            max_stagnant_scrolls=2,
            max_wait_retries=1,
            max_jiggle_retries=1,
            max_reload_retries=1,
            max_renavigate_retries=1,
        ),
        end_confirm_scrolls=2,
        accepted_connections=("timeline_list_feed_units",),
        wait_timeout=0.01,
    )
    try:
        with caplog.at_level(logging.INFO):
            res = asyncio.run(eng.run())
    finally:
        store.close()

    assert res.stop_reason == StopReason.END_OF_FEED
    assert res.total_items == 21
    # Only the terminal END_OF_FEED confirmation reload happened; 0 stall reloads!
    assert page.reloads == 1
    assert page.gotos == []
    assert any("Fast-forward: passed=20/20 known seen items" in rec.message for rec in caplog.records)


def test_open_session_passes_handle_sigint_false_and_ignores_close_error(tmp_path: Path, monkeypatch: Any) -> None:
    """open_session sets handle_sigint=False and tolerates PlaywrightError on context.close() without traceback."""
    from playwright.async_api import Error as PlaywrightError

    recorded_kwargs: dict[str, Any] = {}

    class DummyPage:
        def set_default_navigation_timeout(self, ms: int) -> None:
            _ = ms

    class DummyContext:
        pages = [DummyPage()]

        def on(self, event: str, handler: Any) -> None:
            _ = (event, handler)

        async def close(self) -> None:
            raise PlaywrightError("Target page, context or browser has been closed")

    class DummyChromium:
        async def launch_persistent_context(self, **kwargs: Any) -> DummyContext:
            recorded_kwargs.update(kwargs)
            return DummyContext()

    class DummyPlaywright:
        chromium = DummyChromium()

    class DummyCM:
        async def __aenter__(self) -> DummyPlaywright:
            return DummyPlaywright()

        async def __aexit__(self, *args: Any) -> None:
            return None

    import crawler.session as sess_mod

    monkeypatch.setattr(sess_mod, "async_playwright", lambda: DummyCM())
    cfg = _make_config(tmp_path)
    cfg.paths.auth_dir = str(tmp_path / "auth")

    async def exercise() -> None:
        async with open_session(cfg) as s:
            assert s.page is not None

    asyncio.run(exercise())
    assert recorded_kwargs.get("handle_sigint") is False


def test_two_batch_reels_appsection_and_reelsrenderer_correlates_all_feedback_and_missing_reason() -> None:
    """Two-batch fixture (AppSectionFeed nested edges + ReelsRenderer) gets 20/20 feedback; absent sets reason."""
    from crawler.parsers.graphql import parse_reels_page

    # Batch 1: ProfileCometAppSectionFeedPaginationQuery shape with nested outer edges[2] before aggregated_fb_shorts.edges[k]
    app_section_edges = []
    app_section_deferred = []
    for k in range(10):
        vid = f"reel_{k}"
        sid = f"story_{k}"
        app_section_edges.append(
            {
                "profile_reel_node": {
                    "node": {
                        "__typename": "Story",
                        "id": sid,
                        "post_id": f"post_{k}",
                        "creation_time": 1700000000 + k,
                        "attachments": [
                            {
                                "media": {
                                    "__typename": "Video",
                                    "id": vid,
                                    "playable_duration_in_ms": 15000,
                                    "play_count_reduced": f"{k + 1}K",
                                    "browser_native_hd_url": f"https://video.example/{vid}_hd.mp4",
                                    "owner": {"id": "prof1", "name": "Test Brand"},
                                }
                            }
                        ],
                    }
                }
            }
        )
        app_section_deferred.append(
            {
                "label": "FBReelsMediaTransitionContainer_video$defer$FBReelsFeedbackBar_feedback",
                "path": [
                    "node",
                    "timeline_nav_app_sections",
                    "edges",
                    2,
                    "node",
                    "all_collections",
                    "edges",
                    0,
                    "node",
                    "style_renderer",
                    "collection",
                    "aggregated_fb_shorts",
                    "edges",
                    k,
                    "profile_reel_node",
                    "node",
                ],
                "data": {
                    "id": sid,
                    "post_id": f"post_{k}",
                    "video": {"id": vid},
                    "feedback": {
                        "id": f"fb_{k}",
                        "unified_reactors": {"count": 100 + k},
                        "total_comment_count": 10 + k,
                        "share_count_reduced": f"{k + 1}",
                    },
                },
            }
        )
    batch1_objs = [
        {
            "data": {
                "node": {
                    "timeline_nav_app_sections": {
                        "edges": [
                            {
                                "node": {
                                    "all_collections": {
                                        "edges": [
                                            {
                                                "node": {
                                                    "style_renderer": {
                                                        "collection": {
                                                            "aggregated_fb_shorts": {
                                                                "edges": app_section_edges,
                                                                "page_info": {"has_next_page": True, "end_cursor": "c_r1"},
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        ]
                                    }
                                }
                            }
                        ]
                    }
                }
            }
        },
        *app_section_deferred,
    ]
    vids1, pi1 = parse_reels_page(batch1_objs, diagnostics_dir=None)
    assert len(vids1) == 10
    assert all(v.reaction_count == 100 + i for i, v in enumerate(vids1))
    assert all(v.comment_count == 10 + i for i, v in enumerate(vids1))
    assert all(v.share_count == i + 1 for i, v in enumerate(vids1))
    assert all(v.counts_missing_reason is None for v in vids1)
    assert pi1.end_cursor == "c_r1"

    # Batch 2: ProfileCometAppCollectionReelsRendererPaginationQuery shape (k=10..19)
    rr_edges = []
    rr_deferred = []
    for idx in range(10):
        k = 10 + idx
        vid = f"reel_{k}"
        rr_edges.append(
            {
                "profile_reel_node": {
                    "node": {
                        "__typename": "Story",
                        "id": f"story_{k}",
                        "post_id": f"post_{k}",
                        "creation_time": 1700000100 + idx,
                        "attachments": [
                            {
                                "media": {
                                    "__typename": "Video",
                                    "id": vid,
                                    "playable_duration_in_ms": 20000,
                                    "play_count_reduced": "5K",
                                    "browser_native_hd_url": f"https://video.example/{vid}_hd.mp4",
                                }
                            }
                        ],
                    }
                }
            }
        )
        rr_deferred.append(
            {
                "label": "FBReelsMediaTransitionContainer_video$defer$FBReelsFeedbackBar_feedback",
                "path": ["node", "aggregated_fb_shorts", "edges", idx, "profile_reel_node", "node"],
                "data": {
                    "feedback": {
                        "unified_reactors": {"count": 200 + idx},
                        "total_comment_count": 20 + idx,
                        "share_count_reduced": f"{idx + 2}",
                    }
                },
            }
        )
    vids2, _ = parse_reels_page(
        [{"data": {"node": {"aggregated_fb_shorts": {"edges": rr_edges, "page_info": {"has_next_page": False, "end_cursor": "c_r2"}}}}}, *rr_deferred],
        diagnostics_dir=None,
    )
    assert len(vids2) == 10
    assert all(v.reaction_count is not None and v.comment_count is not None and v.share_count is not None for v in vids2)
    assert len([*vids1, *vids2]) == 20

    # Verify real 0085 sample if present in repo workspace
    sample_0085 = Path("samples/0085_ProfileCometAppSectionFeedPaginationQuery.txt")
    if sample_0085.exists():
        s_vids, _ = parse_reels_page(sample_0085.read_text(encoding="utf-8", errors="replace"), diagnostics_dir=None)
        assert len(s_vids) == 10
        assert all(v.reaction_count is not None and v.comment_count is not None and v.share_count is not None for v in s_vids)

    # Truly absent feedback sets counts_missing_reason='not_in_response' and never stores 0
    absent_vids, _ = parse_reels_page(
        [{"data": {"node": {"aggregated_fb_shorts": {"edges": [app_section_edges[0]], "page_info": {"has_next_page": False}}}}}],
        diagnostics_dir=None,
    )
    assert len(absent_vids) == 1
    assert absent_vids[0].reaction_count is None
    assert absent_vids[0].comment_count is None
    assert absent_vids[0].share_count is None
    assert absent_vids[0].counts_missing_reason == "not_in_response"


def test_late_chunk_feedback_merges_into_jsonl_json_and_sqlite_without_duplicates(tmp_path: Path) -> None:
    """Late GraphQL feedback response merges into already-saved reels in JSONL, JSON, and SQLite."""
    from crawler.sections.reels import _extract_reels_from_batches

    cfg = _make_config(tmp_path)
    pdir = tmp_path / "prof1"
    pdir.mkdir()
    store = CheckpointStore(tmp_path / "late_merge.sqlite")
    store.upsert_profile("prof1", url="https://www.facebook.com/testbrand")
    writer = JsonlSectionWriter(pdir / "reels.jsonl", pdir / "reels.json")

    raw_col = ResponseCollector()
    late_feedback_batch = raw_col._parse_graphql_objects(
        [
            {
                "label": "FBReelsMediaTransitionContainer_video$defer$FBReelsFeedbackBar_feedback",
                "data": {
                    "id": "story_r1",
                    "post_id": "post_r1",
                    "video": {"id": "r1"},
                    "feedback": {
                        "unified_reactors": {"count": 42},
                        "total_comment_count": 7,
                        "share_count_reduced": "3",
                    },
                },
            }
        ],
        friendly_name=None,
        doc_id=None,
        url="https://www.facebook.com/api/graphql/",
        error_codes=[],
        error_messages=[],
    )

    col = FakeCollector()
    reels_pi_open = PageInfo(
        has_next_page=True,
        end_cursor="rc1",
        connection_key="aggregated_fb_shorts",
        json_path="aggregated_fb_shorts.page_info",
        friendly_name="ProfileCometAppSectionFeedPaginationQuery",
    )
    reels_pi_end = PageInfo(
        has_next_page=False,
        end_cursor="rc2",
        connection_key="aggregated_fb_shorts",
        json_path="aggregated_fb_shorts.page_info",
        friendly_name="ProfileCometAppCollectionReelsRendererPaginationQuery",
    )
    col.scroll_script = [
        [
            CollectedBatch(
                source="graphql",
                videos=[
                    Video(
                        id="r1",
                        is_reel=True,
                        owner_id="prof1",
                        counts_missing_reason="not_in_response",
                    )
                ],
                page_info=reels_pi_open,
                page_infos=[reels_pi_open],
            )
        ],
        [late_feedback_batch],
        [
            CollectedBatch(
                source="graphql",
                videos=[],
                page_info=reels_pi_end,
                page_infos=[reels_pi_end],
            )
        ],
        [],
        [],
    ]
    page = FakePage(col)
    page.reload_scripts = [
        [
            [
                CollectedBatch(
                    source="graphql",
                    videos=[Video(id="r1", is_reel=True, owner_id="prof1", reaction_count=42, comment_count=7, share_count=3)],
                    page_info=reels_pi_end,
                    page_infos=[reels_pi_end],
                )
            ],
            [],
        ]
    ]
    eng = ScrollEngine(
        page=page,
        collector=col,
        checkpoint=store,
        profile_id="prof1",
        section_name="reels",
        item_type="reel",
        section_url="https://www.facebook.com/testbrand/reels/",
        extract_items=_extract_reels_from_batches,
        humanizer=_OneBatchPerScrollHumanizer(cfg, col),
        stall_config=cfg.stall,
        end_confirm_scrolls=2,
        accepted_connections=("aggregated_fb_shorts",),
        on_new_item=writer.append,
        on_merge_item=writer.merge_item,
        wait_timeout=0.01,
    )
    try:
        res = asyncio.run(eng.run())
        writer.finalize_json_array()
        db_items = store.get_items("prof1", "reel")
    finally:
        writer.close()
        store.close()

    assert res.stop_reason == StopReason.END_OF_FEED
    assert len(db_items) == 1
    assert db_items[0]["reaction_count"] == 42
    assert db_items[0]["comment_count"] == 7
    assert db_items[0]["share_count"] == 3
    assert db_items[0].get("counts_missing_reason") is None

    jsonl_rows = [json.loads(line) for line in (pdir / "reels.jsonl").read_text(encoding="utf-8").splitlines() if line]
    assert len(jsonl_rows) == 1
    assert jsonl_rows[0]["reaction_count"] == 42
    json_rows = json.loads((pdir / "reels.json").read_text(encoding="utf-8"))
    assert len(json_rows) == 1
    assert json_rows[0]["reaction_count"] == 42


def test_repair_mode_reruns_only_reels_and_merges_without_duplicates(tmp_path: Path) -> None:
    """--repair skips header/posts, re-runs only reels despite END_OF_FEED, and merges without duplicate IDs."""
    cfg = _make_config(tmp_path)
    pdir = Path(cfg.paths.output_dir) / "prof1"
    pdir.mkdir(parents=True)
    (pdir / "profile.json").write_text(
        Profile(id="prof1", name="Test Brand", url="https://www.facebook.com/testbrand").model_dump_json(indent=2),
        encoding="utf-8",
    )
    (pdir / "posts.jsonl").write_text(Post(id="p1", owner_id="prof1", text="existing post").model_dump_json() + "\n", encoding="utf-8")
    (pdir / "reels.jsonl").write_text(
        Video(id="r1", is_reel=True, owner_id="prof1", counts_missing_reason="not_in_response").model_dump_json() + "\n",
        encoding="utf-8",
    )
    (pdir / "summary.json").write_text(
        json.dumps(
            {
                "profile_id": "prof1",
                "profile_key": "prof1",
                "canonical_url": "https://www.facebook.com/testbrand",
                "counts": {"posts": 1, "reels": 1, "about": 0},
                "stop_reasons": {"posts": "END_OF_FEED", "reels": "END_OF_FEED"},
                "sections": {"posts": {"stop_reason": "END_OF_FEED", "new_items": 1, "total_items": 1, "scrolls": 1, "skipped_done": False, "last_cursor": None}},
            }
        ),
        encoding="utf-8",
    )

    store = CheckpointStore(cfg.paths.checkpoint_db)
    store.upsert_profile("prof1", url="https://www.facebook.com/testbrand", name="Test Brand")
    store.upsert_item("prof1", "post", "p1", Post(id="p1", owner_id="prof1", text="existing post"))
    store.mark_section_done("prof1", "posts", stop_reason="END_OF_FEED")
    store.upsert_item("prof1", "reel", "r1", Video(id="r1", is_reel=True, owner_id="prof1", counts_missing_reason="not_in_response"))
    store.mark_section_done("prof1", "reels", stop_reason="END_OF_FEED")

    col = FakeCollector()
    page = FakePage(col)
    reels_pi = PageInfo(
        has_next_page=False,
        end_cursor="rc_repair",
        connection_key="aggregated_fb_shorts",
        json_path="aggregated_fb_shorts.page_info",
        friendly_name="ProfileCometAppCollectionReelsRendererPaginationQuery",
    )
    repaired_batch = CollectedBatch(
        source="graphql",
        friendly_name="ProfileCometAppCollectionReelsRendererPaginationQuery",
        videos=[
            Video(id="r1", is_reel=True, owner_id="prof1", reaction_count=88, comment_count=9, share_count=4),
            Video(id="r2", is_reel=True, owner_id="prof1", reaction_count=15, comment_count=2, share_count=1),
        ],
        page_info=reels_pi,
        page_infos=[reels_pi],
    )
    page.route_scripts["/reels"] = [[repaired_batch], [], []]
    page.reload_scripts = [[[repaired_batch], []]]

    hum = _OneBatchPerScrollHumanizer(cfg, col)
    session = FakeSession(page, col, cfg)

    async def noop_sleep(_: float) -> None:
        return None

    try:
        exit_code, summaries = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/testbrand"],
                cfg,
                repair=True,
                session=session,
                checkpoint=store,
                humanizer=hum,
                end_confirm_scrolls=2,
                wait_timeout=0.01,
                sleep_fn=noop_sleep,
            )
        )
    finally:
        store.close()

    assert exit_code == 0
    assert len(summaries) == 1
    assert page.gotos == ["https://www.facebook.com/testbrand/reels/"]
    reels_rows = [json.loads(line) for line in (pdir / "reels.jsonl").read_text(encoding="utf-8").splitlines() if line]
    assert [r["id"] for r in reels_rows] == ["r1", "r2"]
    assert reels_rows[0]["reaction_count"] == 88
    assert reels_rows[0].get("counts_missing_reason") is None
    assert check_consistency_main([str(pdir), "--db", cfg.paths.checkpoint_db]) == 0


def test_summary_json_records_count_fill_rate_and_plain_language_gaps(tmp_path: Path) -> None:
    """summary.json includes per-section count_fill_rate and a plain-language gap entry for missing reel counts."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(cfg.paths.checkpoint_db)
    col = FakeCollector()
    col.push(CollectedBatch(source="ssr", profiles=[Profile(id="prof1", name="Test Brand", url="https://www.facebook.com/testbrand")]))
    page = FakePage(col)

    posts_pi = PageInfo(
        has_next_page=False,
        end_cursor="c1",
        connection_key="timeline_list_feed_units",
        json_path="timeline_list_feed_units.page_info",
    )
    reels_pi = PageInfo(
        has_next_page=False,
        end_cursor="rc1",
        connection_key="aggregated_fb_shorts",
        json_path="aggregated_fb_shorts.page_info",
    )
    col.scroll_script = [
        [
            CollectedBatch(
                source="graphql",
                posts=[Post(id="p1", owner_id="prof1", reaction_count=5, comment_count=1, share_count=0)],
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
                    Video(id="r1", is_reel=True, owner_id="prof1", reaction_count=10, comment_count=2, share_count=1),
                    Video(id="r2", is_reel=True, owner_id="prof1", counts_missing_reason="not_in_response"),
                ],
                page_info=reels_pi,
                page_infos=[reels_pi],
            )
        ],
        [],
        [],
    ]
    page.reload_scripts = [
        [
            [CollectedBatch(source="graphql", posts=[Post(id="p1", owner_id="prof1")], page_info=posts_pi, page_infos=[posts_pi])],
            [],
        ],
        [
            [CollectedBatch(source="graphql", videos=[Video(id="r1", is_reel=True), Video(id="r2", is_reel=True)], page_info=reels_pi, page_infos=[reels_pi])],
            [],
        ],
    ]
    hum = _OneBatchPerScrollHumanizer(cfg, col)
    session = FakeSession(page, col, cfg)

    async def noop_sleep(_: float) -> None:
        return None

    try:
        exit_code, summaries = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/testbrand"],
                cfg,
                sections=("posts", "reels"),
                session=session,
                checkpoint=store,
                humanizer=hum,
                end_confirm_scrolls=2,
                wait_timeout=0.01,
                sleep_fn=noop_sleep,
            )
        )
    finally:
        store.close()

    assert exit_code == 0
    summary = summaries[0]
    assert summary["count_fill_rate"]["posts"]["reaction_count"] == 1.0
    assert summary["count_fill_rate"]["reels"] == {
        "total": 2,
        "reaction_count": 0.5,
        "comment_count": 0.5,
        "share_count": 0.5,
    }
    assert any("reels: incomplete engagement counts" in g and "not_in_response" in g and "--repair" in g for g in summary["gaps"])


def test_verify_all_rejects_skipped_tests_and_unsupported_async() -> None:
    """verify_all fails if any pytest test was skipped or async def emitted unsupported warning."""
    from scripts.verify_all import pytest_output_has_disallowed_skip_or_async

    assert pytest_output_has_disallowed_skip_or_async("63 passed in 2.10s", 0) is None
    assert pytest_output_has_disallowed_skip_or_async("62 passed, 1 skipped in 2.10s", 0) is not None
    assert pytest_output_has_disallowed_skip_or_async("PytestWarning: async def functions are not natively supported and have been skipped", 0) is not None
    assert pytest_output_has_disallowed_skip_or_async("1 failed", 1) is not None
