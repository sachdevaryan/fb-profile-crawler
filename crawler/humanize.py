"""Human-like timing delays, scroll patterns, and rate limiting."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Any

from crawler.config import CooldownConfig, LimitsConfig, PacingConfig

logger = logging.getLogger(__name__)

COOLDOWN_FLOOR_SECONDS = 120.0

NowFn = Callable[[], float]
SleepFn = Callable[[float], Awaitable[None]]


class CooldownFloorError(ValueError):
    """Raised when configured inter-profile cooldown violates the safety floor without opt-in."""


def sample_cooldown(cooldown: CooldownConfig, rng: random.Random | None = None) -> float:
    """Sample a log-normal inter-profile cooldown clamped within [min_s, max_s]."""
    if cooldown.max_s <= 0 or cooldown.max_s < cooldown.min_s:
        return max(0.0, cooldown.min_s)
    generator = rng if rng is not None else random.Random()
    median = max(1e-3, cooldown.median_s)
    raw = generator.lognormvariate(math.log(median), cooldown.sigma)
    return max(cooldown.min_s, min(cooldown.max_s, raw))


def enforce_cooldown_guard(
    cooldown: CooldownConfig,
    *,
    allow_fast: bool = False,
    mode: str = "safe",
) -> None:
    """Log effective cooldown range/mode and refuse min_s < 120s unless allow_fast is set."""
    summary = (
        f"[pacing] mode={mode} | cooldown min_s={cooldown.min_s:.1f}s "
        f"median_s={cooldown.median_s:.1f}s max_s={cooldown.max_s:.1f}s"
    )
    logger.info(summary)
    print(summary)

    if cooldown.min_s < COOLDOWN_FLOOR_SECONDS:
        if not allow_fast:
            raise CooldownFloorError(
                f"Refusing to start: cooldown.min_s={cooldown.min_s:.1f}s is below the "
                f"{COOLDOWN_FLOOR_SECONDS:.0f}s safety floor. Pass --allow-fast to override."
            )
        warning_msg = (
            f"[WARNING] Below-floor cooldown active (min_s={cooldown.min_s:.1f}s < "
            f"{COOLDOWN_FLOOR_SECONDS:.0f}s) because fast override was explicitly enabled."
        )
        logger.warning(warning_msg)
        print(warning_msg, file=sys.stderr)
    elif allow_fast:
        warning_msg = "[WARNING] --allow-fast enabled; cooldown safety floor guard is bypassed."
        logger.warning(warning_msg)
        print(warning_msg, file=sys.stderr)


class RateLimitBudgetExceeded(RuntimeError):
    """Raised when the daily network action budget has been exhausted."""


class TokenBucketRateLimiter:
    """Async token-bucket rate limiter with per-profile cooldown and daily action budget."""

    def __init__(
        self,
        *,
        max_actions_per_minute: int = 18,
        per_profile_cooldown_seconds: float = 45.0,
        daily_budget: int = 2500,
        initial_actions_today: int = 0,
        on_action_callback: Callable[[int], Any] | None = None,
        now_fn: NowFn = time.monotonic,
        sleep_fn: SleepFn = asyncio.sleep,
    ) -> None:
        if max_actions_per_minute < 1:
            raise ValueError("max_actions_per_minute must be >= 1")
        if per_profile_cooldown_seconds < 0:
            raise ValueError("per_profile_cooldown_seconds must be >= 0")
        if daily_budget < 1:
            raise ValueError("daily_budget must be >= 1")

        self.max_actions_per_minute = max_actions_per_minute
        self.per_profile_cooldown_seconds = per_profile_cooldown_seconds
        self.daily_budget = daily_budget
        self._now = now_fn
        self._sleep = sleep_fn
        self._on_action = on_action_callback

        self._capacity = float(max_actions_per_minute)
        self._refill_per_sec = float(max_actions_per_minute) / 60.0
        self._tokens = float(max_actions_per_minute)
        self._last_refill = self._now()
        self._actions_today = max(0, int(initial_actions_today))
        self._last_profile_finished_at: float | None = None
        self._last_profile_id: str | None = None

    @classmethod
    def from_config(
        cls,
        limits: LimitsConfig,
        *,
        initial_actions_today: int = 0,
        on_action_callback: Callable[[int], Any] | None = None,
        now_fn: NowFn = time.monotonic,
        sleep_fn: SleepFn = asyncio.sleep,
    ) -> TokenBucketRateLimiter:
        """Construct a TokenBucketRateLimiter from LimitsConfig."""
        return cls(
            max_actions_per_minute=limits.max_actions_per_minute,
            per_profile_cooldown_seconds=limits.per_profile_cooldown_seconds,
            daily_budget=limits.daily_action_budget,
            initial_actions_today=initial_actions_today,
            on_action_callback=on_action_callback,
            now_fn=now_fn,
            sleep_fn=sleep_fn,
        )

    @property
    def actions_today(self) -> int:
        return self._actions_today

    @property
    def remaining_budget(self) -> int:
        return max(0, self.daily_budget - self._actions_today)

    def _refill(self) -> None:
        now = self._now()
        elapsed = max(0.0, now - self._last_refill)
        self._tokens = min(self._capacity, self._tokens + elapsed * self._refill_per_sec)
        self._last_refill = now

    def try_acquire(self, cost: int = 1) -> bool:
        """Attempt to consume tokens without sleeping."""
        if cost < 1:
            raise ValueError("cost must be >= 1")
        if self._actions_today + cost > self.daily_budget:
            raise RateLimitBudgetExceeded(
                f"Daily action budget exhausted ({self._actions_today}/{self.daily_budget})"
            )
        self._refill()
        if self._tokens >= float(cost):
            self._tokens -= float(cost)
            self._actions_today += cost
            if self._on_action is not None:
                self._on_action(cost)
            return True
        return False

    async def acquire(self, cost: int = 1) -> float:
        """Wait until tokens are available, consume them, and return waited seconds."""
        if cost < 1:
            raise ValueError("cost must be >= 1")
        if self._actions_today + cost > self.daily_budget:
            raise RateLimitBudgetExceeded(
                f"Daily action budget exhausted ({self._actions_today}/{self.daily_budget})"
            )

        self._refill()
        waited = 0.0
        if self._tokens < float(cost):
            deficit = float(cost) - self._tokens
            wait_seconds = deficit / self._refill_per_sec
            await self._sleep(wait_seconds)
            waited += wait_seconds
            self._refill()

        self._tokens = max(0.0, self._tokens - float(cost))
        self._actions_today += cost
        if self._on_action is not None:
            self._on_action(cost)
        return waited

    def mark_profile_finished(self, profile_id: str) -> None:
        """Record completion timestamp of a profile crawl for cooldown enforcement."""
        self._last_profile_id = profile_id
        self._last_profile_finished_at = self._now()

    async def wait_profile_cooldown(self, next_profile_id: str) -> float:
        """Wait remaining cooldown when moving to a new profile after a completed one."""
        if self._last_profile_finished_at is None or self._last_profile_id == next_profile_id:
            return 0.0
        elapsed = max(0.0, self._now() - self._last_profile_finished_at)
        remaining = self.per_profile_cooldown_seconds - elapsed
        if remaining <= 0:
            return 0.0
        await self._sleep(remaining)
        return remaining


class Humanizer:
    """Log-normal dwell timings, jittered scrolling, and Playwright pointer helpers."""

    def __init__(
        self,
        pacing: PacingConfig | None = None,
        *,
        seed: int | None = None,
        rng: random.Random | None = None,
        rate_limiter: TokenBucketRateLimiter | None = None,
        sleep_fn: SleepFn = asyncio.sleep,
        now_fn: NowFn = time.monotonic,
    ) -> None:
        self.pacing = pacing or PacingConfig()
        self.rng = rng if rng is not None else random.Random(seed)
        self.rate_limiter = rate_limiter
        self._sleep = sleep_fn
        self._now = now_fn
        self._last_scroll_at: float | None = None

    def sample_dwell(self, scale: float = 1.0) -> float:
        """Sample a clamped log-normal dwell delay in seconds."""
        mu = math.log(self.pacing.dwell_median_seconds)
        raw = self.rng.lognormvariate(mu, self.pacing.dwell_sigma) * max(0.1, scale)
        return max(self.pacing.dwell_min_seconds, min(self.pacing.dwell_max_seconds, raw))

    def sample_section_pause(self) -> float:
        """Sample a pause duration between profile tab transitions."""
        low = self.pacing.section_pause_min_seconds
        high = max(low, self.pacing.section_pause_max_seconds)
        mid = (low + high) / 2.0
        return self.rng.triangular(low, high, mid)

    def sample_scroll_delta(self) -> int:
        """Sample a forward scroll distance or occasional small upward back-scroll."""
        if self.rng.random() < self.pacing.back_scroll_probability:
            low = self.pacing.back_scroll_min_px
            high = max(low, self.pacing.back_scroll_max_px)
            return -int(round(self.rng.triangular(low, high, (low + high) * 0.45)))

        low = self.pacing.scroll_min_px
        high = max(low, self.pacing.scroll_max_px)
        mean = (low + high) / 2.0
        sigma = max(1.0, (high - low) / 4.0)
        val = self.rng.gauss(mean, sigma)
        return int(round(max(low, min(high, val))))

    def sample_scroll_sequence(self) -> list[int]:
        """Return 1-2 scroll deltas guaranteeing net forward movement even after a back-scroll."""
        delta = self.sample_scroll_delta()
        if delta >= 0:
            return [delta]
        low = self.pacing.scroll_min_px
        high = max(low, self.pacing.scroll_max_px)
        forward = int(round(self.rng.triangular(low, high, (low + high) / 2.0)))
        return [delta, forward]

    async def dwell(self, scale: float = 1.0, *, consume_token: bool = True) -> float:
        """Wait for a rate-limited log-normal dwell interval and return total delay."""
        waited = 0.0
        if consume_token and self.rate_limiter is not None:
            waited += await self.rate_limiter.acquire(1)
        delay = self.sample_dwell(scale=scale)
        await self._sleep(delay)
        return waited + delay

    async def pause_between_sections(self) -> float:
        """Pause naturally between navigating across profile sections."""
        delay = self.sample_section_pause()
        await self._sleep(delay)
        return delay

    async def human_mouse_move(
        self,
        page: Any,
        target_x: float | None = None,
        target_y: float | None = None,
    ) -> tuple[float, float]:
        """Move the pointer smoothly to a point within the page viewport."""
        vp = getattr(page, "viewport_size", None) or {"width": 1366, "height": 850}
        width = max(200, int(vp.get("width", 1366)))
        height = max(200, int(vp.get("height", 850)))

        x = target_x if target_x is not None else self.rng.uniform(width * 0.2, width * 0.8)
        y = target_y if target_y is not None else self.rng.uniform(height * 0.2, height * 0.8)
        steps = self.rng.randint(6, 14)
        await page.mouse.move(x, y, steps=steps)
        return x, y

    async def human_wheel(self, page: Any, delta_y: int) -> None:
        """Dispatch a wheel scroll broken into small sub-increments."""
        chunks = self.rng.randint(3, 5)
        remaining = delta_y
        for idx in range(chunks):
            if idx == chunks - 1:
                step = remaining
            else:
                fraction = self.rng.uniform(0.18, 0.35)
                step = int(round(delta_y * fraction))
                remaining -= step
            if step != 0:
                await page.mouse.wheel(0, step)
                await self._sleep(self.rng.uniform(0.04, 0.11))

    async def human_scroll(self, page: Any, *, dwell_scale: float = 1.0) -> list[int]:
        """Enforce min scroll gap, perform a humanized scroll gesture, and dwell."""
        min_gap = float(self.pacing.scroll_delay.min_s)
        if self._last_scroll_at is not None:
            elapsed = max(0.0, self._now() - self._last_scroll_at)
            waited_gap = 0.0
            if elapsed < min_gap:
                deficit = min_gap - elapsed
                await self._sleep(deficit)
                waited_gap = deficit
            actual_gap = max(elapsed + waited_gap, max(0.0, self._now() - self._last_scroll_at))
            logger.info("Scroll gap: %.2fs (min_s=%.2fs)", actual_gap, min_gap)

        self._last_scroll_at = self._now()

        if self.rate_limiter is not None:
            await self.rate_limiter.acquire(1)

        if self.rng.random() < 0.35:
            await self.human_mouse_move(page)

        deltas = self.sample_scroll_sequence()
        for idx, dy in enumerate(deltas):
            await self.human_wheel(page, dy)
            if idx < len(deltas) - 1:
                await self._sleep(self.rng.uniform(0.25, 0.55))

        await self.dwell(scale=dwell_scale, consume_token=False)
        return deltas
