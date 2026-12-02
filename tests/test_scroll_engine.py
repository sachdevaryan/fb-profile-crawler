"""Offline unit & integration tests for ScrollEngine, section crawlers, and CLI main.py."""

from __future__ import annotations

import asyncio
import json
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
    StallConfig,
)
from crawler.humanize import Humanizer
from crawler.main import run_crawl
from crawler.models import PageInfo, Post, Profile, Video
from crawler.sections.engine import JsonlSectionWriter, ScrollEngine, StopReason
from crawler.session import CollectedBatch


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


def _post_batch(post_ids: list[str], *, has_next_page: bool, end_cursor: str | None) -> CollectedBatch:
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
    return CollectedBatch(
        source="graphql",
        friendly_name="ProfileCometTimelineFeedRefetchQuery",
        posts=posts,
        page_info=PageInfo(has_next_page=has_next_page, end_cursor=end_cursor),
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
    """END_OF_FEED requires has_next_page=False PLUS N confirmation scrolls; late item resets counter."""
    cfg = _make_config(tmp_path)
    store = CheckpointStore(tmp_path / "eof.sqlite")
    store.upsert_profile("prof1", url="https://www.facebook.com/testbrand", name="Test Brand")

    try:
        # Case A: batch on scroll 1 sets has_next_page=False -> needs 2 more empty scrolls (total 3)
        collector = FakeCollector()
        collector.scroll_script = [
            [_post_batch(["p1", "p2"], has_next_page=False, end_cursor="c1")],
            [],
            [],
        ]
        page = FakePage(collector)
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
            wait_timeout=0.01,
        )
        res = asyncio.run(engine.run())
        assert res.stop_reason == StopReason.END_OF_FEED
        assert res.total_items == 2
        assert res.scrolls == 3
        state = store.get_resume_state("prof1", "posts")
        assert state is not None
        assert state.status == "done"
        assert state.stop_reason == "END_OF_FEED"

        # Case B: late item arrives on confirm scroll 1, forcing 2 fresh confirm scrolls after it
        collector_b = FakeCollector()
        collector_b.scroll_script = [
            [_post_batch(["b1"], has_next_page=False, end_cursor="cb1")],
            [],
            [_post_batch(["b2"], has_next_page=False, end_cursor="cb2")],
            [],
            [],
        ]
        page_b = FakePage(collector_b)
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
            wait_timeout=0.01,
        )
        store.upsert_profile("prof_late", url="https://www.facebook.com/testbrand")
        res_b = asyncio.run(engine_b.run())
        assert res_b.stop_reason == StopReason.END_OF_FEED
        assert res_b.total_items == 2
        assert res_b.scrolls == 5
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
                videos=[Video(id="r1", is_reel=True, play_count_raw="100"), Video(id="r2", is_reel=True, play_count_raw="200")],
                page_info=PageInfo(has_next_page=False, end_cursor="rc1"),
            )
        ],
        [],
        [],
    ]

    # Timeline scroll batches after landing post p1
    col.scroll_script = [
        [_post_batch(["p2"], has_next_page=False, end_cursor="c2")],
        [],
        [],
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
                session=session,
                checkpoint=store,
                humanizer=hum,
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
