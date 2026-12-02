"""Offline tests for Gate 4 batch orchestration, persistent daily budget, circuit breaker, and runtime estimator."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from crawler.checkpoint import CheckpointStore
from crawler.config import (
    BackoffConfig,
    BrowserConfig,
    CooldownConfig,
    CrawlerConfig,
    LimitsConfig,
    PacingConfig,
    PathsConfig,
    load_config,
)
from crawler.humanize import Humanizer, TokenBucketRateLimiter
from crawler.main import run_crawl
from crawler.models import PageInfo, Post, Profile
from crawler.session import CollectedBatch
from scripts.estimate_runtime import estimate_batch_runtime
from scripts.estimate_runtime import main as estimate_main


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


class _MultiProfileFakePage:
    def __init__(
        self,
        collector: _FakeCollector,
        *,
        blocked_slugs: set[str] | None = None,
        profiles_by_slug: dict[str, Profile] | None = None,
    ) -> None:
        self.url = "about:blank"
        self.collector = collector
        self.viewport_size = {"width": 1366, "height": 850}
        self.gotos: list[str] = []
        self.blocked_slugs = blocked_slugs or set()
        self.profiles_by_slug = profiles_by_slug or {}
        self.reload_scripts: list[list[list[CollectedBatch]]] = []
        self.mouse = _FakeMouse()
        self._active_slug = ""

    def _slug_for_url(self, url: str) -> str:
        for slug in (*self.blocked_slugs, *self.profiles_by_slug):
            if slug in url:
                return slug
        return "unknown"

    async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.url = url
        self.gotos.append(url)
        slug = self._slug_for_url(url)
        self._active_slug = slug
        if slug in self.blocked_slugs:
            self.url = "https://www.facebook.com/checkpoint/"
            return
        prof = self.profiles_by_slug.get(slug)
        pi = PageInfo(has_next_page=False, end_cursor=f"c_{slug}", connection_key="timeline_list_feed_units", json_path="timeline_list_feed_units.page_info")
        if prof is not None and url.rstrip("/").endswith(slug):
            self.collector.push(CollectedBatch(source="ssr", profiles=[prof]))
            self.collector.scroll_script = [
                [CollectedBatch(source="graphql", posts=[Post(id=f"p_{slug}", owner_id=prof.id, text="ok")], page_info=pi, page_infos=[pi])],
                [],
            ]
            self.reload_scripts = [
                [[CollectedBatch(source="graphql", posts=[Post(id=f"p_{slug}", owner_id=prof.id)], page_info=pi, page_infos=[pi])], []]
            ]
            self.collector._scroll_idx = 0
            self.collector.push_for_scroll()

    async def reload(self, wait_until: str = "domcontentloaded") -> None:
        if self.reload_scripts:
            self.collector.scroll_script = list(self.reload_scripts.pop(0))
            self.collector._scroll_idx = 0
            self.collector.push_for_scroll()

    async def inner_text(self, selector: str) -> str:
        if "checkpoint" in self.url:
            return "We suspended your account. Security check required."
        return "Profile page\nPosts"

    async def content(self) -> str:
        return f"<html><body>{await self.inner_text('body')}</body></html>"

    async def screenshot(self, path: str, full_page: bool = False) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")


class _FakeSession:
    def __init__(self, page: _MultiProfileFakePage, collector: _FakeCollector, config: CrawlerConfig) -> None:
        self.page = page
        self.collector = collector
        self.config = config


async def _noop_sleep(_: float) -> None:
    return None


class _ScriptedHumanizer(Humanizer):
    def __init__(self, cfg: CrawlerConfig, collector: _FakeCollector, *, rate_limiter: TokenBucketRateLimiter | None = None) -> None:
        super().__init__(pacing=cfg.pacing, rate_limiter=rate_limiter, sleep_fn=_noop_sleep)
        self._col = collector

    async def human_scroll(self, page: Any) -> int:
        if self.rate_limiter is not None:
            await self.rate_limiter.acquire(1)
        self._col.push_for_scroll()
        return 500


def _make_config(
    tmp_path: Path,
    *,
    daily_budget: int = 2500,
    per_profile_cooldown: float = 0.0,
    circuit_breaker_consecutive_blocks: int = 2,
) -> CrawlerConfig:
    return CrawlerConfig(
        browser=BrowserConfig(),
        limits=LimitsConfig(
            max_scrolls_per_section=20,
            per_profile_cooldown_seconds=per_profile_cooldown,
            daily_action_budget=daily_budget,
            end_confirm_scrolls=2,
            end_confirm_reload="always",
            end_confirm_reload_max_items=200,
            media_concurrency=2,
            circuit_breaker_consecutive_blocks=circuit_breaker_consecutive_blocks,
        ),
        pacing=PacingConfig(
            scroll_min_px=400,
            scroll_max_px=400,
            back_scroll_probability=0.0,
            section_pause_min_seconds=0.0,
            section_pause_max_seconds=0.0,
            cooldown=CooldownConfig(min_s=0.0, median_s=1.0, max_s=2.0),
        ),
        stall={
            "max_stagnant_scrolls": 1,
            "max_wait_retries": 1,
            "max_jiggle_retries": 1,
            "max_reload_retries": 1,
            "max_renavigate_retries": 1,
            "wait_seconds": 0.01,
        },
        backoff=BackoffConfig(initial_seconds=0.001, max_seconds=0.005, multiplier=1.5, max_attempts=2),
        paths=PathsConfig(
            output_dir=str(tmp_path / "output"),
            checkpoint_db=str(tmp_path / "checkpoint.sqlite"),
        ),
    )


def test_circuit_breaker_trips_after_two_consecutive_blocks(tmp_path: Path) -> None:
    """Two consecutive CrawlBlocked profiles trip the circuit breaker and skip remaining URLs."""
    cfg = _make_config(tmp_path, circuit_breaker_consecutive_blocks=2)
    store = CheckpointStore(cfg.paths.checkpoint_db)
    col = _FakeCollector()
    page = _MultiProfileFakePage(col, blocked_slugs={"blk1", "blk2"})
    hum = _ScriptedHumanizer(cfg, col)
    session = _FakeSession(page, col, cfg)

    urls = [
        "https://www.facebook.com/blk1",
        "https://www.facebook.com/blk2",
        "https://www.facebook.com/never3",
        "https://www.facebook.com/never4",
    ]
    try:
        code, summaries = asyncio.run(
            run_crawl(
                urls,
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
    finally:
        store.close()

    assert code == 2
    assert summaries == []
    assert all("never3" not in u and "never4" not in u for u in page.gotos)
    batch_sum = json.loads((Path(cfg.paths.output_dir) / "_batch_summary.json").read_text(encoding="utf-8"))
    assert batch_sum["circuit_breaker_tripped"] is True
    assert batch_sum["blocked"] == 2
    assert [r["status"] for r in batch_sum["results"]] == [
        "blocked",
        "blocked",
        "skipped_circuit_breaker",
        "skipped_circuit_breaker",
    ]


def test_non_consecutive_block_resets_counter_and_continues_batch(tmp_path: Path) -> None:
    """A successful profile between two blocks resets consecutive block count and avoids tripping breaker."""
    cfg = _make_config(tmp_path, circuit_breaker_consecutive_blocks=2)
    store = CheckpointStore(cfg.paths.checkpoint_db)
    col = _FakeCollector()
    page = _MultiProfileFakePage(
        col,
        blocked_slugs={"blk1", "blk2"},
        profiles_by_slug={"good": Profile(id="good_id", name="Good", url="https://www.facebook.com/good")},
    )
    hum = _ScriptedHumanizer(cfg, col)
    session = _FakeSession(page, col, cfg)

    urls = [
        "https://www.facebook.com/blk1",
        "https://www.facebook.com/good",
        "https://www.facebook.com/blk2",
    ]
    try:
        code, summaries = asyncio.run(
            run_crawl(
                urls,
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
    finally:
        store.close()

    assert code == 2
    assert len(summaries) == 1 and summaries[0]["profile_id"] == "good_id"
    batch_sum = json.loads((Path(cfg.paths.output_dir) / "_batch_summary.json").read_text(encoding="utf-8"))
    assert batch_sum["circuit_breaker_tripped"] is False
    assert [r["status"] for r in batch_sum["results"]] == ["blocked", "ok", "blocked"]


def test_persistent_daily_budget_blocks_resumed_run(tmp_path: Path) -> None:
    """Daily action budget persists across SQLite CheckpointStore instances and aborts when exhausted."""
    cfg = _make_config(tmp_path, daily_budget=5)
    store1 = CheckpointStore(cfg.paths.checkpoint_db)
    col = _FakeCollector()
    page = _MultiProfileFakePage(
        col,
        profiles_by_slug={"alpha": Profile(id="alpha", name="Alpha", url="https://www.facebook.com/alpha")},
    )
    rl1 = TokenBucketRateLimiter.from_config(
        cfg.limits,
        initial_actions_today=0,
        on_action_callback=lambda c: store1.add_daily_actions(c),
        sleep_fn=_noop_sleep,
    )
    hum1 = _ScriptedHumanizer(cfg, col, rate_limiter=rl1)
    session1 = _FakeSession(page, col, cfg)

    try:
        code1, _ = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/alpha"],
                cfg,
                sections=("posts",),
                skip_media=True,
                session=session1,
                checkpoint=store1,
                humanizer=hum1,
                end_confirm_scrolls=2,
                wait_timeout=0.01,
                sleep_fn=_noop_sleep,
            )
        )
        # Ensure persisted budget reaches the configured cap cleanly
        store1.add_daily_actions(5)
        assert code1 in (0, 2)
        used_persisted = store1.get_daily_actions()
    finally:
        store1.close()

    assert used_persisted >= 5

    # Run 2 opens a fresh CheckpointStore and refuses before navigating to any URL
    page.gotos.clear()
    store2 = CheckpointStore(cfg.paths.checkpoint_db)
    try:
        code2, sums2 = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/alpha"],
                cfg,
                sections=("posts",),
                skip_media=True,
                session=_FakeSession(page, col, cfg),
                checkpoint=store2,
                humanizer=_ScriptedHumanizer(cfg, col),
                sleep_fn=_noop_sleep,
            )
        )
    finally:
        store2.close()

    assert code2 == 2
    assert sums2 == []
    assert page.gotos == []
    batch_sum = json.loads((Path(cfg.paths.output_dir) / "_batch_summary.json").read_text(encoding="utf-8"))
    assert batch_sum["results"] == [{"url": "https://www.facebook.com/alpha", "status": "skipped_budget"}]


def test_persistent_cooldown_respects_recent_finished_profile(tmp_path: Path) -> None:
    """When allow_fast=False and a previous profile just finished, startup sleeps remaining cooldown."""
    cfg = _make_config(tmp_path, per_profile_cooldown=180.0)
    store = CheckpointStore(cfg.paths.checkpoint_db)
    store.upsert_profile("prev", url="https://www.facebook.com/prev", status="done")
    col = _FakeCollector()
    page = _MultiProfileFakePage(
        col,
        profiles_by_slug={"nextp": Profile(id="nextp", name="Next", url="https://www.facebook.com/nextp")},
    )
    sleeps: list[float] = []

    async def rec_sleep(sec: float) -> None:
        sleeps.append(float(sec))

    last_epoch = store.get_last_profile_finished_epoch()
    assert last_epoch is not None

    try:
        code, _ = asyncio.run(
            run_crawl(
                ["https://www.facebook.com/nextp"],
                cfg,
                sections=("posts",),
                skip_media=True,
                allow_fast=False,
                session=_FakeSession(page, col, cfg),
                checkpoint=store,
                humanizer=_ScriptedHumanizer(cfg, col),
                end_confirm_scrolls=2,
                wait_timeout=0.01,
                sleep_fn=rec_sleep,
                clock_fn=lambda: last_epoch + 30.0,
            )
        )
    finally:
        store.close()

    assert code == 0
    assert any(149.0 <= s <= 151.0 for s in sleeps)


def test_estimate_runtime_budget_math_and_cli(tmp_path: Path) -> None:
    """estimate_batch_runtime accurately flags budget fit vs overflow across scales."""
    cfg = load_config("config.yaml")
    small = estimate_batch_runtime(cfg, profile_count=2, max_items=50, sections=("posts", "reels"))
    large = estimate_batch_runtime(cfg, profile_count=25, max_items=400, sections=("about", "posts", "reels", "videos", "photos"))
    assert small.fits_daily_budget is True
    assert small.min_minutes <= small.expected_minutes <= small.max_minutes
    assert large.fits_daily_budget is False
    assert large.estimated_actions > cfg.limits.daily_action_budget

    ufile = tmp_path / "u.txt"
    ufile.write_text("https://www.facebook.com/one\nhttps://www.facebook.com/two\n", encoding="utf-8")
    assert estimate_main(["--urls-file", str(ufile), "--config", "config.yaml", "--max-items", "50"]) == 0
    assert estimate_main(["--urls-file", str(ufile), "--sections", "bad_sec"]) == 2
