"""Read-only data loader for crawled profile outputs, SQLite budget, and safe media paths."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from crawler.config import CrawlerConfig, load_config
from crawler.main import _load_target_urls, parse_sections_arg
from scripts.estimate_runtime import estimate_batch_runtime


def _read_json(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def read_daily_usage(db_path: Path) -> int:
    """Read today's UTC action count from checkpoints SQLite without modifying the DB."""
    if not db_path.exists():
        return 0
    day_key = datetime.now(tz=timezone.utc).date().isoformat()
    try:
        conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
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


def discover_profile_dirs(output_dir: Path) -> list[Path]:
    """Return sorted profile output directories (ignoring internal _diagnostics etc.)."""
    if not output_dir.is_dir():
        return []
    dirs: list[Path] = []
    for child in sorted(output_dir.iterdir()):
        if not child.is_dir() or child.name.startswith("_"):
            continue
        if (child / "summary.json").exists() or (child / "profile.json").exists():
            dirs.append(child)
    return dirs


def _media_url(profile_id: str, rel_path: str | None) -> str | None:
    if not rel_path:
        return None
    clean = str(rel_path).lstrip("/")
    return f"/media/{profile_id}/{clean}"


def load_profile_card(profile_dir: Path) -> dict[str, Any]:
    """Build a compact summary card for one crawled profile directory."""
    prof = _read_json(profile_dir / "profile.json") or {}
    summary = _read_json(profile_dir / "summary.json") or {}
    pid = str(summary.get("profile_id") or prof.get("id") or profile_dir.name)
    counts = dict(summary.get("counts") or {})
    for sec in ("posts", "reels", "videos", "photos"):
        if sec not in counts and (profile_dir / f"{sec}.jsonl").exists():
            counts[sec] = len(_read_jsonl(profile_dir / f"{sec}.jsonl"))
    if "about" not in counts and (profile_dir / "about.json").exists():
        about_rows = _read_json(profile_dir / "about.json")
        if isinstance(about_rows, list):
            counts["about"] = len(about_rows)

    return {
        "profile_id": pid,
        "dir_name": profile_dir.name,
        "name": prof.get("name") or pid,
        "username": prof.get("username"),
        "category": prof.get("category"),
        "bio": prof.get("bio"),
        "url": prof.get("url") or summary.get("canonical_url"),
        "availability": summary.get("availability") or "OK",
        "follower_count": prof.get("follower_count"),
        "follower_count_text": prof.get("follower_count_text"),
        "friend_count": prof.get("friend_count"),
        "friend_count_text": prof.get("friend_count_text"),
        "profile_photo_local_url": _media_url(profile_dir.name, prof.get("profile_photo_local_path")),
        "cover_photo_local_url": _media_url(profile_dir.name, prof.get("cover_photo_local_path")),
        "counts": counts,
        "media_counts": summary.get("media_counts") or {"overall": {}, "by_section": {}},
        "stop_reasons": summary.get("stop_reasons") or {},
        "gaps": summary.get("gaps") or [],
    }


def load_overview(output_dir: Path, config_path: Path | None = None) -> dict[str, Any]:
    """Load global dashboard statistics across all crawled profiles."""
    cfg = load_config(config_path) if config_path and config_path.exists() else CrawlerConfig()
    db_path = Path(cfg.paths.checkpoint_db)
    if not db_path.is_absolute():
        db_path = output_dir.parent / db_path if (output_dir.parent / db_path).exists() else output_dir / "checkpoints.sqlite"

    profiles = [load_profile_card(pdir) for pdir in discover_profile_dirs(output_dir)]
    totals = {"profiles": len(profiles), "posts": 0, "reels": 0, "videos": 0, "photos": 0, "about": 0}
    media_totals = {"done": 0, "failed": 0, "expired": 0, "pending": 0}
    for p in profiles:
        c = p.get("counts") or {}
        for k in ("posts", "reels", "videos", "photos", "about"):
            totals[k] += int(c.get(k) or 0)
        ov = (p.get("media_counts") or {}).get("overall") or {}
        for mk in media_totals:
            media_totals[mk] += int(ov.get(mk) or 0)

    batch_summary = _read_json(output_dir / "_batch_summary.json")
    used_today = read_daily_usage(db_path)
    return {
        "totals": totals,
        "media_totals": media_totals,
        "daily_budget": {
            "used": used_today,
            "limit": cfg.limits.daily_action_budget,
            "remaining": max(0, cfg.limits.daily_action_budget - used_today),
        },
        "batch_summary": batch_summary,
        "profiles": profiles,
    }


def load_profile_detail(output_dir: Path, profile_key: str) -> dict[str, Any] | None:
    """Load detailed metadata, summary, and about sections for one profile."""
    pdir = resolve_safe_profile_dir(output_dir, profile_key)
    if pdir is None:
        return None
    card = load_profile_card(pdir)
    prof = _read_json(pdir / "profile.json") or {}
    summary = _read_json(pdir / "summary.json") or {}
    about = _read_json(pdir / "about.json")
    if not isinstance(about, list):
        about = prof.get("about") or []
    return {
        "card": card,
        "profile": prof,
        "summary": summary,
        "about": about,
    }


def load_section_items(
    output_dir: Path,
    profile_key: str,
    section: str,
    *,
    query: str = "",
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any] | None:
    """Load paginated section items with resolved localhost /media/ URLs."""
    if section not in ("posts", "reels", "videos", "photos"):
        return None
    pdir = resolve_safe_profile_dir(output_dir, profile_key)
    if pdir is None:
        return None

    items = _read_jsonl(pdir / f"{section}.jsonl")
    if not items:
        raw_json = _read_json(pdir / f"{section}.json")
        if isinstance(raw_json, list):
            items = [x for x in raw_json if isinstance(x, dict)]

    q = query.strip().lower()
    if q:
        filtered: list[dict[str, Any]] = []
        for item in items:
            haystack = " ".join(
                str(item.get(k) or "")
                for k in ("id", "text", "title", "accessibility_caption", "permalink")
            ).lower()
            if q in haystack:
                filtered.append(item)
        items = filtered

    total = len(items)
    sliced = items[max(0, offset) : max(0, offset) + max(1, min(500, limit))]
    enriched: list[dict[str, Any]] = []
    for item in sliced:
        copy = dict(item)
        if copy.get("local_path"):
            copy["local_url"] = _media_url(pdir.name, copy["local_path"])
        if copy.get("thumbnail_local_path"):
            copy["thumbnail_local_url"] = _media_url(pdir.name, copy["thumbnail_local_path"])
        if isinstance(copy.get("media_local_paths"), list):
            copy["media_local_urls"] = [
                _media_url(pdir.name, lp) for lp in copy["media_local_paths"] if lp
            ]
        enriched.append(copy)

    return {"section": section, "total": total, "items": enriched}


def resolve_safe_profile_dir(output_dir: Path, profile_key: str) -> Path | None:
    """Resolve a profile directory strictly within output_dir."""
    root = output_dir.resolve()
    candidate = (root / profile_key).resolve()
    if not candidate.is_dir() or not candidate.is_relative_to(root) or candidate == root:
        return None
    return candidate


def resolve_safe_media_path(output_dir: Path, rel_path: str) -> Path | None:
    """Resolve a media asset path strictly inside output_dir (blocks traversal and DB/JSON secrets)."""
    root = output_dir.resolve()
    candidate = (root / rel_path.lstrip("/\\")).resolve()
    if not candidate.is_file() or not candidate.is_relative_to(root):
        return None
    if candidate.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".webm"}:
        return None
    return candidate


def load_saved_urls(urls_file: Path) -> list[str]:
    """Load target URLs from urls.txt safely."""
    if not urls_file.exists():
        return []
    return _load_target_urls(None, urls_file)


def compute_estimate(
    *,
    urls: list[str],
    sections_raw: str,
    max_items: int | None,
    skip_media: bool,
    config_path: Path,
    output_dir: Path,
) -> dict[str, Any]:
    """Compute runtime and budget estimate for a UI-configured crawl."""
    cfg = load_config(config_path) if config_path.exists() else CrawlerConfig()
    sections = parse_sections_arg(sections_raw or "all")
    db_path = Path(cfg.paths.checkpoint_db)
    if not db_path.is_absolute():
        db_path = output_dir.parent / db_path if (output_dir.parent / db_path).exists() else output_dir / "checkpoints.sqlite"
    est = estimate_batch_runtime(
        cfg,
        profile_count=len(urls),
        max_items=max_items,
        sections=sections,
        include_media=not skip_media,
        actions_used_today=read_daily_usage(db_path),
    )
    return {
        "profile_count": est.profile_count,
        "sections": list(est.sections),
        "estimated_actions": est.estimated_actions,
        "remaining_budget": est.remaining_budget,
        "fits_daily_budget": est.fits_daily_budget,
        "min_minutes": est.min_minutes,
        "expected_minutes": est.expected_minutes,
        "max_minutes": est.max_minutes,
    }

