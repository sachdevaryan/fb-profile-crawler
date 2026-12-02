"""CLI entrypoint and crawl orchestration."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from crawler.config import load_config
from crawler.humanize import CooldownFloorError, enforce_cooldown_guard


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for the full crawler (never accepts --fast)."""
    parser = argparse.ArgumentParser(description="Facebook public-profile crawler.")
    parser.add_argument("--url", default=None, help="Single Facebook profile or video URL to crawl")
    parser.add_argument("--urls-file", type=Path, default=None, help="File with one URL per line")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"), help="Path to config.yaml")
    parser.add_argument("--max-items", type=int, default=None, help="Maximum items per section")
    parser.add_argument("--resume", action="store_true", help="Resume from SQLite checkpoints")
    parser.add_argument("--skip-media", action="store_true", help="Skip downloading media files")
    parser.add_argument(
        "--allow-fast",
        action="store_true",
        help="Allow config.yaml cooldown.min_s < 120s (prints a visible warning).",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Validate configuration and startup guards without opening a browser.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Validate startup configuration/guards and dispatch crawl execution."""
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    try:
        enforce_cooldown_guard(
            cfg.pacing.cooldown,
            allow_fast=args.allow_fast,
            mode="safe",
        )
    except CooldownFloorError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    if args.check_only:
        return 0

    print("Startup guards passed. Section crawl orchestration is pending Gate B2.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
