"""Tests for log-normal humanizer delays, scrolling, and token-bucket rate limiter."""

import pytest

from crawler.config import PacingConfig
from crawler.humanize import (
    Humanizer,
    RateLimitBudgetExceeded,
    TokenBucketRateLimiter,
)


class _FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


class _MockMouse:
    def __init__(self) -> None:
        self.moves: list[tuple[float, float, int]] = []
        self.wheels: list[tuple[int, int]] = []

    async def move(self, x: float, y: float, steps: int = 1) -> None:
        self.moves.append((x, y, steps))

    async def wheel(self, dx: int, dy: int) -> None:
        self.wheels.append((dx, dy))


class _MockPage:
    def __init__(self) -> None:
        self.viewport_size = {"width": 1366, "height": 850}
        self.mouse = _MockMouse()


def test_humanizer_is_deterministic_with_seed_and_supports_back_scrolls() -> None:
    cfg = PacingConfig(back_scroll_probability=0.25)
    h1 = Humanizer(cfg, seed=1234)
    h2 = Humanizer(cfg, seed=1234)

    dwells1 = [h1.sample_dwell() for _ in range(30)]
    dwells2 = [h2.sample_dwell() for _ in range(30)]
    assert dwells1 == dwells2
    assert all(cfg.dwell_min_seconds <= d <= cfg.dwell_max_seconds for d in dwells1)

    deltas = [h1.sample_scroll_delta() for _ in range(80)]
    assert any(d < 0 for d in deltas)
    assert any(d > 0 for d in deltas)

    sequences = [h1.sample_scroll_sequence() for _ in range(40)]
    assert all(sum(seq) > 0 for seq in sequences)


@pytest.mark.asyncio
async def test_human_scroll_drives_mock_page_mouse() -> None:
    clock = _FakeClock()
    limiter = TokenBucketRateLimiter(
        max_actions_per_minute=60,
        per_profile_cooldown_seconds=10.0,
        daily_budget=100,
        now_fn=clock.now,
        sleep_fn=clock.sleep,
    )
    humanizer = Humanizer(seed=42, rate_limiter=limiter, sleep_fn=clock.sleep)
    page = _MockPage()

    deltas = await humanizer.human_scroll(page)
    assert sum(deltas) > 0
    assert len(page.mouse.wheels) >= 3
    assert limiter.actions_today == 1


@pytest.mark.asyncio
async def test_token_bucket_rate_limiter_enforces_rpm_cooldown_and_budget() -> None:
    clock = _FakeClock()
    limiter = TokenBucketRateLimiter(
        max_actions_per_minute=12,  # 0.2 tokens/sec -> 5s per token after burst
        per_profile_cooldown_seconds=30.0,
        daily_budget=14,
        now_fn=clock.now,
        sleep_fn=clock.sleep,
    )

    # Burst of 12 actions uses initial bucket without waiting
    for _ in range(12):
        waited = await limiter.acquire()
        assert waited == 0.0

    # 13th action must wait 5 seconds for token refill
    waited_13 = await limiter.acquire()
    assert waited_13 == pytest.approx(5.0)

    # Profile switch cooldown enforces remaining 30s wait
    limiter.mark_profile_finished("prof_1")
    clock.t += 10.0
    cd_wait = await limiter.wait_profile_cooldown("prof_2")
    assert cd_wait == pytest.approx(20.0)

    # Same profile does not wait for cooldown
    assert await limiter.wait_profile_cooldown("prof_2") == 0.0

    # 14th action consumes final budget; 15th raises RateLimitBudgetExceeded
    await limiter.acquire()
    with pytest.raises(RateLimitBudgetExceeded):
        await limiter.acquire()

