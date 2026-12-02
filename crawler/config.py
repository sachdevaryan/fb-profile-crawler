"""Configuration schema and YAML settings loader."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field


class BrowserConfig(BaseModel):
    """Playwright browser launch and fingerprint settings."""

    channel: str = "chrome"
    headless: bool = False
    viewport_width: int = Field(default=1366, ge=320)
    viewport_height: int = Field(default=850, ge=320)
    locale: str = "en-US"
    timezone_id: str = "Asia/Kolkata"
    navigation_timeout_ms: int = Field(default=30000, ge=1000)


class CooldownConfig(BaseModel):
    """Inter-profile cooldown distribution in seconds."""

    min_s: float = Field(default=180.0, ge=0)
    median_s: float = Field(default=240.0, gt=0)
    max_s: float = Field(default=360.0, gt=0)
    sigma: float = Field(default=0.20, ge=0)


class ScrollDelayConfig(BaseModel):
    """Log-normal dwell delay parameters after scroll actions in seconds."""

    min_s: float = Field(default=3.0, gt=0)
    median_s: float = Field(default=4.5, gt=0)
    max_s: float = Field(default=12.0, gt=0)
    sigma: float = Field(default=0.45, ge=0)


class PacingConfig(BaseModel):
    """Human-like timing and scrolling distribution parameters."""

    cooldown: CooldownConfig = Field(default_factory=CooldownConfig)
    scroll_delay: ScrollDelayConfig = Field(default_factory=ScrollDelayConfig)
    scroll_min_px: int = Field(default=420, gt=0)
    scroll_max_px: int = Field(default=980, gt=0)
    back_scroll_probability: float = Field(default=0.14, ge=0.0, le=1.0)
    back_scroll_min_px: int = Field(default=80, ge=0)
    back_scroll_max_px: int = Field(default=240, ge=0)
    section_pause_min_seconds: float = Field(default=2.0, ge=0)
    section_pause_max_seconds: float = Field(default=5.0, ge=0)

    @property
    def dwell_min_seconds(self) -> float:
        return self.scroll_delay.min_s

    @property
    def dwell_median_seconds(self) -> float:
        return self.scroll_delay.median_s

    @property
    def dwell_max_seconds(self) -> float:
        return self.scroll_delay.max_s

    @property
    def dwell_sigma(self) -> float:
        return self.scroll_delay.sigma


class LimitsConfig(BaseModel):
    """Rate-limiting and safety budget settings."""

    max_actions_per_minute: int = Field(default=18, ge=1)
    per_profile_cooldown_seconds: float = Field(default=180.0, ge=0)
    daily_action_budget: int = Field(default=2500, ge=1)
    max_scrolls_per_section: int = Field(default=400, ge=1)
    end_confirm_scrolls: int = Field(default=6, ge=1)
    end_confirm_reload: Literal["auto", "always", "never"] = "auto"
    end_confirm_reload_max_items: int = Field(default=200, ge=0)
    media_concurrency: int = Field(default=3, ge=1)
    circuit_breaker_consecutive_blocks: int = Field(default=2, ge=1)


class PathsConfig(BaseModel):
    """Filesystem paths for persistent auth, output data, and SQLite state."""

    auth_dir: str = ".auth/chrome-profile"
    output_dir: str = "output"
    checkpoint_db: str = "output/checkpoints.sqlite"


class StallConfig(BaseModel):
    """Thresholds and retry counts for feed stall detection and recovery."""

    max_stagnant_scrolls: int = Field(default=6, ge=1)
    max_stagnant_seconds: float = Field(default=25.0, gt=0)
    wait_seconds: float = Field(default=5.0, gt=0)
    max_wait_retries: int = Field(default=2, ge=0)
    max_jiggle_retries: int = Field(default=2, ge=0)
    max_reload_retries: int = Field(default=1, ge=0)
    max_renavigate_retries: int = Field(default=1, ge=0)


class BackoffConfig(BaseModel):
    """Exponential backoff configuration for transient failures."""

    initial_seconds: float = Field(default=2.0, gt=0)
    max_seconds: float = Field(default=60.0, gt=0)
    multiplier: float = Field(default=2.0, ge=1.0)
    max_attempts: int = Field(default=4, ge=1)


class CrawlerConfig(BaseModel):
    """Top-level configuration container for the crawler."""

    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    pacing: PacingConfig = Field(default_factory=PacingConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    stall: StallConfig = Field(default_factory=StallConfig)
    backoff: BackoffConfig = Field(default_factory=BackoffConfig)


def load_config(path: Path | str = "config.yaml") -> CrawlerConfig:
    """Load CrawlerConfig from a YAML file, falling back to defaults when empty/absent."""
    config_path = Path(path)
    if not config_path.exists():
        return CrawlerConfig()
    raw_text = config_path.read_text(encoding="utf-8")
    if not raw_text.strip():
        return CrawlerConfig()
    loaded = yaml.safe_load(raw_text)
    if loaded is None:
        return CrawlerConfig()
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected mapping in {config_path}, got {type(loaded).__name__}")
    return CrawlerConfig.model_validate(loaded)
