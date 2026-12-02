"""Tests for single-source pacing config, cooldown floor guard, --fast opt-in, and sampling."""

import random
import subprocess
import sys
from pathlib import Path

from crawler.config import CooldownConfig, load_config
from crawler.humanize import CooldownFloorError, enforce_cooldown_guard, sample_cooldown
from crawler.main import main as crawler_main
from scripts.classify_profiles import FAST_SCOUT_COOLDOWN, resolve_effective_cooldown
from scripts.classify_profiles import main as classify_main


def test_repo_config_has_safe_cooldown_defaults() -> None:
    cfg = load_config(Path("config.yaml"))
    assert cfg.pacing.cooldown.min_s == 180.0
    assert cfg.pacing.cooldown.median_s == 240.0
    assert cfg.pacing.cooldown.max_s == 360.0
    assert cfg.pacing.scroll_delay.min_s == 3.0
    assert cfg.limits.end_confirm_scrolls == 6


def test_below_floor_config_exits_nonzero_unless_allow_fast(tmp_path: Path, capsys) -> None:
    bad_cfg = tmp_path / "fast_config.yaml"
    bad_cfg.write_text(
        "pacing:\n  cooldown:\n    min_s: 30.0\n    median_s: 45.0\n    max_s: 60.0\n",
        encoding="utf-8",
    )

    # Pure guard check
    floor_hit = False
    try:
        enforce_cooldown_guard(CooldownConfig(min_s=30.0, median_s=45.0, max_s=60.0), allow_fast=False)
    except CooldownFloorError:
        floor_hit = True
    assert floor_hit is True

    # main.py refuses below-floor config without --allow-fast
    rc_main_blocked = crawler_main(["--config", str(bad_cfg), "--check-only"])
    assert rc_main_blocked != 0

    # classify_profiles.py refuses below-floor config without --allow-fast / --fast
    rc_classify_blocked = classify_main(["--config", str(bad_cfg)])
    assert rc_classify_blocked != 0

    # main.py permits below-floor config with --allow-fast and prints a visible warning
    rc_main_allowed = crawler_main(["--config", str(bad_cfg), "--allow-fast", "--check-only"])
    assert rc_main_allowed == 0
    captured = capsys.readouterr()
    assert "WARNING" in captured.err
    assert "min_s=30.0s" in captured.out


def test_main_rejects_fast_flag_and_classify_uses_safe_defaults_without_fast(tmp_path: Path) -> None:
    # crawler/main.py must reject --fast at argparse level
    proc = subprocess.run(
        [sys.executable, "-m", "crawler.main", "--fast"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "unrecognized arguments: --fast" in proc.stderr

    # Without --fast, classify_profiles resolves safe config.yaml values; with --fast uses 10-15s
    safe_cfg = CooldownConfig()
    eff_safe = resolve_effective_cooldown(safe_cfg, fast=False, allow_fast=False)
    assert (eff_safe.min_s, eff_safe.median_s, eff_safe.max_s) == (180.0, 240.0, 360.0)

    eff_fast = resolve_effective_cooldown(safe_cfg, fast=True, allow_fast=False)
    assert eff_fast == FAST_SCOUT_COOLDOWN
    assert 10.0 <= eff_fast.min_s <= eff_fast.max_s <= 15.0


def test_seeded_cooldown_samples_stay_in_bounds_and_vary() -> None:
    cfg = CooldownConfig(min_s=180.0, median_s=240.0, max_s=360.0, sigma=0.20)
    rng = random.Random(2026)
    samples = [sample_cooldown(cfg, rng=rng) for _ in range(30)]

    assert all(cfg.min_s <= val <= cfg.max_s for val in samples)
    assert len({round(val, 2) for val in samples}) >= 20
    # Must vary inside the range rather than clamping to ceiling or floor
    assert sum(1 for val in samples if val == cfg.max_s) < 5
    assert sum(1 for val in samples if val == cfg.min_s) < 5

