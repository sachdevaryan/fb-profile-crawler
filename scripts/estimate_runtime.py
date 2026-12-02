"""Conservative wall-time and daily action budget estimator for batch crawls."""

from __future__ import annotations

import argparse
import math
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.table import Table

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from crawler.config import CrawlerConfig, load_config  # noqa: E402
from crawler.main import _load_target_urls, parse_sections_arg  # noqa: E402


@dataclass(frozen=True)
class RuntimeEstimate:
    """Computed action count and min/expected/max wall-clock durations."""

    profile_count: int
    sections: tuple[str, ...]
    items_per_section_est: int
    estimated_actions: int
    daily_action_budget: int
    actions_used_today: int
    remaining_budget: int
    fits_daily_budget: bool
    min_minutes: float
    expected_minutes: float
    max_minutes: float


def _read_used_actions_today(db_path: Path | None) -> int:
    if db_path is None or not db_path.exists():
        return 0
    day_key = datetime.now(tz=timezone.utc).date().isoformat()
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT actions_used FROM daily_usage WHERE day_utc = ?;",
                (day_key,),
            ).fetchone()
            return int(row[0]) if row is not None else 0
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


def estimate_batch_runtime(
    cfg: CrawlerConfig,
    *,
    profile_count: int,
    max_items: int | None = None,
    sections: tuple[str, ...] = ("about", "posts", "reels", "videos", "photos"),
    items_per_scroll: float = 10.0,
    avg_media_per_item: float = 1.5,
    include_media: bool = True,
    actions_used_today: int = 0,
) -> RuntimeEstimate:
    """Estimate total actions and wall-clock minutes for a sequential profile batch."""
    n_profiles = max(0, int(profile_count))
    items_est = max_items if max_items is not None else 200
    rate = max(1.0, float(items_per_scroll))

    scrollable_secs = [s for s in sections if s != "about"]
    scrolls_per_sec = math.ceil(items_est / rate) + cfg.limits.end_confirm_scrolls
    reload_confirm_scrolls = (
        max(1, math.ceil(scrolls_per_sec * 0.5))
        if cfg.limits.end_confirm_reload != "never" and items_est <= cfg.limits.end_confirm_reload_max_items
        else 2
    )
    actions_per_sec = scrolls_per_sec + reload_confirm_scrolls + 1
    about_actions = 4 if "about" in sections else 0
    header_actions = 2
    actions_per_profile = header_actions + about_actions + len(scrollable_secs) * actions_per_sec
    estimated_actions = n_profiles * actions_per_profile

    # Per-action latency accounting for scroll delay + back-scroll frequency + token bucket floor
    min_dwell = cfg.pacing.scroll_delay.min_s
    med_dwell = cfg.pacing.scroll_delay.median_s * (1.0 + cfg.pacing.back_scroll_probability * 0.35)
    max_dwell = cfg.pacing.scroll_delay.max_s * (1.0 + cfg.pacing.back_scroll_probability * 0.5)
    min_rate_floor = 60.0 / float(cfg.limits.max_actions_per_minute)
    med_step_s = max(med_dwell, min_rate_floor)
    min_step_s = max(min_dwell, min_rate_floor * 0.75)
    max_step_s = max(max_dwell, min_rate_floor * 1.2)

    sec_transitions = max(0, len(sections) - 1)
    min_sec_pause = sec_transitions * cfg.pacing.section_pause_min_seconds
    med_sec_pause = sec_transitions * ((cfg.pacing.section_pause_min_seconds + cfg.pacing.section_pause_max_seconds) / 2.0)
    max_sec_pause = sec_transitions * cfg.pacing.section_pause_max_seconds

    media_per_profile = 0.0
    if include_media:
        est_assets = len(scrollable_secs) * items_est * max(0.0, avg_media_per_item)
        conc = max(1, min(3, cfg.limits.media_concurrency))
        media_per_profile = (est_assets * 0.35) / conc

    cooldown_gaps = max(0, n_profiles - 1)
    min_cd = max(cfg.pacing.cooldown.min_s, cfg.limits.per_profile_cooldown_seconds)
    med_cd = max(cfg.pacing.cooldown.median_s, cfg.limits.per_profile_cooldown_seconds)
    max_cd = max(cfg.pacing.cooldown.max_s, cfg.limits.per_profile_cooldown_seconds)

    total_min_s = n_profiles * (actions_per_profile * min_step_s + min_sec_pause + media_per_profile * 0.5) + cooldown_gaps * min_cd
    total_med_s = n_profiles * (actions_per_profile * med_step_s + med_sec_pause + media_per_profile) + cooldown_gaps * med_cd
    total_max_s = n_profiles * (actions_per_profile * max_step_s + max_sec_pause + media_per_profile * 1.6) + cooldown_gaps * max_cd

    remaining = max(0, cfg.limits.daily_action_budget - max(0, actions_used_today))
    return RuntimeEstimate(
        profile_count=n_profiles,
        sections=sections,
        items_per_section_est=items_est,
        estimated_actions=estimated_actions,
        daily_action_budget=cfg.limits.daily_action_budget,
        actions_used_today=actions_used_today,
        remaining_budget=remaining,
        fits_daily_budget=estimated_actions <= remaining,
        min_minutes=round(total_min_s / 60.0, 1),
        expected_minutes=round(total_med_s / 60.0, 1),
        max_minutes=round(total_max_s / 60.0, 1),
    )


def _format_duration(minutes: float) -> str:
    if minutes < 60.0:
        return f"{minutes:.1f} min"
    hrs = int(minutes // 60)
    rem = int(round(minutes % 60))
    return f"{hrs}h {rem:02d}m"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Estimate batch runtime and daily action budget usage.")
    parser.add_argument("--urls-file", type=Path, default=Path("urls.txt"), help="Input URLs file")
    parser.add_argument("--profiles", type=int, default=None, help="Override profile count directly")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"), help="Path to config.yaml")
    parser.add_argument("--max-items", type=int, default=None, help="Assumed max items per scrollable section")
    parser.add_argument("--sections", default="all", help="Sections subset ('all' or comma-separated)")
    parser.add_argument("--skip-media", action="store_true", help="Exclude media download time from estimate")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    try:
        sections = parse_sections_arg(args.sections)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    if args.profiles is not None:
        profile_count = max(0, args.profiles)
    else:
        if not args.urls_file.exists():
            print(f"[ERROR] URLs file not found: {args.urls_file}", file=sys.stderr)
            return 2
        profile_count = len(_load_target_urls(None, args.urls_file))

    used_today = _read_used_actions_today(Path(cfg.paths.checkpoint_db))
    est = estimate_batch_runtime(
        cfg,
        profile_count=profile_count,
        max_items=args.max_items,
        sections=sections,
        include_media=not args.skip_media,
        actions_used_today=used_today,
    )

    console = Console()
    table = Table(title="Batch Runtime & Budget Estimate")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")
    table.add_row("Profiles", str(est.profile_count))
    table.add_row("Sections", ", ".join(est.sections))
    table.add_row("Assumed items/section", str(est.items_per_section_est))
    table.add_row("Estimated actions", str(est.estimated_actions))
    table.add_row("Used today (UTC)", str(est.actions_used_today))
    table.add_row("Daily budget / Remaining", f"{est.daily_action_budget} / {est.remaining_budget}")
    table.add_row(
        "Fits remaining budget?",
        "[green]YES[/green]" if est.fits_daily_budget else "[yellow bold]NO (split across days or reduce max-items)[/yellow bold]",
    )
    table.add_row("Min wall time", _format_duration(est.min_minutes))
    table.add_row("Expected wall time", _format_duration(est.expected_minutes))
    table.add_row("Max wall time", _format_duration(est.max_minutes))
    console.print(table)
    return 0


if __name__ == "__main__":
    sys.exit(main())

