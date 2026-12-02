"""Sequentially classify target Facebook profiles (availability, header fields, screenshot)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import re
import sys
from pathlib import Path
from typing import Any

from playwright.async_api import Error as PlaywrightError

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from crawler.blockdetect import (  # noqa: E402
    CrawlBlocked,
    check_page_state,
    classify_profile_availability,
)
from crawler.checkpoint import CheckpointStore  # noqa: E402
from crawler.config import CooldownConfig, load_config  # noqa: E402
from crawler.humanize import (  # noqa: E402
    CooldownFloorError,
    Humanizer,
    enforce_cooldown_guard,
    sample_cooldown,
)
from crawler.models import Profile  # noqa: E402
from crawler.parsers.graphql import _merge_models  # noqa: E402
from crawler.resolver import ProfileTarget, resolve  # noqa: E402
from crawler.session import CollectedBatch, open_session  # noqa: E402

logger = logging.getLogger(__name__)
_SAFE_DIR_RE = re.compile(r"[^A-Za-z0-9_.-]+")

FAST_SCOUT_COOLDOWN = CooldownConfig(min_s=10.0, median_s=12.5, max_s=15.0, sigma=0.18)


def _profile_dir_key(target: ProfileTarget, profile: Profile | None) -> str:
    raw = (profile.id if profile else None) or target.profile_id or target.slug or "unknown"
    return _SAFE_DIR_RE.sub("_", raw).strip("_.") or "unknown"


def _merge_batches(batches: list[CollectedBatch]) -> tuple[Profile | None, str, int]:
    """Merge profiles and item counts from SSR/GraphQL batches and identify source."""
    merged: Profile | None = None
    sources: set[str] = set()
    item_count = 0

    for batch in batches:
        item_count += len(batch.posts) + len(batch.videos) + len(batch.photos)
        if batch.profiles:
            sources.add(batch.source)
            for prof in batch.profiles:
                merged = prof if merged is None else _merge_models(merged, prof)

    if not sources:
        source_label = "none"
    elif sources == {"ssr", "graphql"}:
        source_label = "ssr+graphql"
    else:
        source_label = next(iter(sources))

    return merged, source_label, item_count


def _populated_header_fields(profile: Profile | None) -> list[str]:
    if profile is None:
        return []
    found: list[str] = []
    for name in Profile.model_fields:
        val = getattr(profile, name)
        if val is not None and val != [] and val != {}:
            found.append(name)
    return found


async def classify_urls_with_session(
    urls: list[str],
    session: Any,
    *,
    store: CheckpointStore,
    output_dir: Path,
    humanizer: Humanizer,
    cooldown: CooldownConfig,
    sleep_fn: Any = asyncio.sleep,
    rng: random.Random | None = None,
) -> list[dict[str, Any]]:
    """Navigate sequentially to each URL, classify state, and save landing screenshots."""
    results: list[dict[str, Any]] = []
    classification_path = output_dir / "classification.json"
    output_dir.mkdir(parents=True, exist_ok=True)

    for idx, url in enumerate(urls):
        target = await resolve(url, session)
        session.collector.drain()

        await session.page.goto(target.canonical_url, wait_until="domcontentloaded")
        batches = await session.collector.wait_for_new(timeout=5.0)
        await humanizer.dwell()
        batches.extend(session.collector.drain())

        _, _, initial_items = _merge_batches(batches)
        if initial_items == 0:
            await humanizer.human_scroll(session.page)
            batches.extend(await session.collector.wait_for_new(timeout=4.0))
            batches.extend(session.collector.drain())

        try:
            page_state = await check_page_state(session.page, session.collector)
        except CrawlBlocked as exc:
            profile_key = target.profile_id or target.slug or f"url_{idx}"
            store.upsert_profile(profile_key, url=target.canonical_url, status=f"blocked:{exc.state.value}")
            store.save_cursor(profile_key, "classify", None, status="blocked", stop_reason=exc.state.value)
            classification_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
            raise

        visible_text = ""
        try:
            visible_text = str(await session.page.inner_text("body") or "")
        except (PlaywrightError, AttributeError, RuntimeError):
            visible_text = ""

        profile, source_label, item_count = _merge_batches(batches)
        availability = classify_profile_availability(
            text=visible_text,
            has_header=profile is not None,
            item_count=item_count,
            feed_checked=True,
        )

        profile_key = _profile_dir_key(target, profile)
        screenshot_path = output_dir / profile_key / "screenshots" / "landing.png"
        screenshot_path.parent.mkdir(parents=True, exist_ok=True)
        await session.page.screenshot(path=str(screenshot_path), full_page=False)

        store.upsert_profile(
            profile_key,
            url=target.canonical_url,
            name=profile.name if profile else None,
            status=f"classified:{availability.value}",
        )
        store.mark_section_done(profile_key, "classify", stop_reason=availability.value)

        record = {
            "input_url": url,
            "kind": target.kind.value,
            "canonical_url": target.canonical_url,
            "profile_id": (profile.id if profile else None) or target.profile_id,
            "name": profile.name if profile else None,
            "page_state": page_state.value,
            "availability": availability.value,
            "header_fields_found": _populated_header_fields(profile),
            "source": source_label,
            "screenshot_path": str(
                screenshot_path.relative_to(output_dir.parent)
                if output_dir.parent in screenshot_path.parents
                else screenshot_path
            ),
        }
        results.append(record)
        classification_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(
            f"[{idx + 1}/{len(urls)}] {profile_key} | state={page_state.value} "
            f"| availability={availability.value} | source={source_label} | name={record['name']}"
        )

        if idx < len(urls) - 1 and cooldown.max_s > 0:
            wait_s = sample_cooldown(cooldown, rng=rng)
            print(f"Cooldown before next profile: {wait_s:.1f}s")
            await sleep_fn(wait_s)

    return results


def _load_urls(urls_file: Path) -> list[str]:
    if not urls_file.exists():
        print(f"URLs file not found: {urls_file}", file=sys.stderr)
        sys.exit(1)
    return [
        line.strip()
        for line in urls_file.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def resolve_effective_cooldown(
    config_cooldown: CooldownConfig,
    *,
    fast: bool = False,
    allow_fast: bool = False,
) -> CooldownConfig:
    """Select and validate the active cooldown config against the 120s safety floor."""
    effective = FAST_SCOUT_COOLDOWN if fast else config_cooldown
    mode = "fast" if fast else "safe"
    enforce_cooldown_guard(effective, allow_fast=(fast or allow_fast), mode=mode)
    return effective


async def _async_main(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    try:
        effective_cooldown = resolve_effective_cooldown(
            cfg.pacing.cooldown,
            fast=args.fast,
            allow_fast=args.allow_fast,
        )
    except CooldownFloorError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    urls = _load_urls(args.urls_file)
    output_dir = Path(args.output_dir or cfg.paths.output_dir)
    db_path = Path(args.checkpoint_db or cfg.paths.checkpoint_db)
    humanizer = Humanizer(cfg.pacing, seed=args.seed)
    rng = random.Random(args.seed)

    with CheckpointStore(db_path) as store:
        async with open_session(cfg) as session:
            try:
                await classify_urls_with_session(
                    urls,
                    session,
                    store=store,
                    output_dir=output_dir,
                    humanizer=humanizer,
                    cooldown=effective_cooldown,
                    rng=rng,
                )
            except CrawlBlocked as exc:
                print(f"[BLOCKED] {exc} — checkpoint saved; stopping safely.", file=sys.stderr)
                return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Classify target Facebook profiles.")
    parser.add_argument("--urls-file", type=Path, default=Path("urls.txt"), help="File with one URL per line")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"), help="Path to config.yaml")
    parser.add_argument("--output-dir", type=Path, default=None, help="Output directory (defaults to config)")
    parser.add_argument("--checkpoint-db", type=Path, default=None, help="SQLite checkpoint path")
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Opt into short ~10-15s inter-profile cooldowns for scout classification only.",
    )
    parser.add_argument(
        "--allow-fast",
        action="store_true",
        help="Allow config.yaml cooldown.min_s < 120s without failing the startup guard.",
    )
    parser.add_argument("--seed", type=int, default=None, help="Optional RNG seed for pacing/cooldown")
    args = parser.parse_args(argv)

    try:
        return asyncio.run(_async_main(args))
    except KeyboardInterrupt:
        print("\nInterrupted by user; checkpoint preserved.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
