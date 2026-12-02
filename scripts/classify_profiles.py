"""Sequentially classify target Facebook profiles (availability, header fields, screenshot)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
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
from crawler.config import load_config  # noqa: E402
from crawler.humanize import Humanizer  # noqa: E402
from crawler.models import Profile  # noqa: E402
from crawler.parsers.graphql import _merge_models  # noqa: E402
from crawler.resolver import ProfileTarget, resolve  # noqa: E402
from crawler.session import CollectedBatch, open_session  # noqa: E402

logger = logging.getLogger(__name__)
_SAFE_DIR_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def sample_cooldown_seconds(
    min_sec: float = 180.0,
    max_sec: float = 360.0,
    rng: random.Random | None = None,
) -> float:
    """Sample a clamped log-normal inter-profile cooldown duration in seconds."""
    if max_sec <= 0 or max_sec < min_sec:
        return max(0.0, min_sec)
    generator = rng or random.Random()
    median = math.sqrt(max(1.0, min_sec) * max(1.0, max_sec))
    raw = generator.lognormvariate(math.log(median), 0.25)
    return max(min_sec, min(max_sec, raw))


def _profile_dir_key(target: ProfileTarget, profile: Profile | None) -> str:
    raw = (profile.id if profile else None) or target.profile_id or target.slug or "unknown"
    return _SAFE_DIR_RE.sub("_", raw).strip("_.") or "unknown"


def _merge_batches(batches: list[CollectedBatch]) -> tuple[Profile | None, str, int]:
    """Merge profiles and item counts from SSR/GraphQL batches and identify source."""
    merged: Profile | None = None
    sources: set[str] = set()
    item_count = 0

    for batch in batches:
        item_count += len(batch.posts) + len(batch.videos) + len(batch.photos) + len(batch.about)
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
    cooldown_min: float = 180.0,
    cooldown_max: float = 360.0,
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
            "screenshot_path": str(screenshot_path.relative_to(output_dir.parent) if output_dir.parent in screenshot_path.parents else screenshot_path),
        }
        results.append(record)
        classification_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(
            f"[{idx + 1}/{len(urls)}] {profile_key} | state={page_state.value} "
            f"| availability={availability.value} | source={source_label} | name={record['name']}"
        )

        if idx < len(urls) - 1 and cooldown_max > 0:
            wait_s = sample_cooldown_seconds(cooldown_min, cooldown_max, rng=rng)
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


async def _async_main(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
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
                    cooldown_min=args.cooldown_min,
                    cooldown_max=args.cooldown_max,
                    rng=rng,
                )
            except CrawlBlocked as exc:
                print(f"[BLOCKED] {exc} — checkpoint saved; stopping safely.", file=sys.stderr)
                return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Classify target Facebook profiles without scrolling.")
    parser.add_argument("--urls-file", type=Path, default=Path("urls.txt"), help="File with one URL per line")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"), help="Path to config.yaml")
    parser.add_argument("--output-dir", type=Path, default=None, help="Output directory (defaults to config)")
    parser.add_argument("--checkpoint-db", type=Path, default=None, help="SQLite checkpoint path")
    parser.add_argument("--cooldown-min", type=float, default=180.0, help="Min seconds between profiles (default 180)")
    parser.add_argument("--cooldown-max", type=float, default=360.0, help="Max seconds between profiles (default 360)")
    parser.add_argument("--seed", type=int, default=None, help="Optional RNG seed for pacing/cooldown")
    args = parser.parse_args(argv)

    try:
        return asyncio.run(_async_main(args))
    except KeyboardInterrupt:
        print("\nInterrupted by user; checkpoint preserved.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())

