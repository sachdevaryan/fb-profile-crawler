"""Key-name-only structural diagnostics for zero-item parser responses."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_DIAGNOSTICS_DIR = Path("output/_diagnostics")


def summarize_structure(node: Any, *, max_depth: int = 8, max_list_items: int = 2) -> Any:
    """Return a key-name-only structural skeleton with all leaf values replaced by type tags."""
    if max_depth <= 0:
        return "<max_depth>"
    if isinstance(node, dict):
        return {
            str(key): summarize_structure(val, max_depth=max_depth - 1, max_list_items=max_list_items)
            for key, val in node.items()
        }
    if isinstance(node, list):
        return [
            summarize_structure(item, max_depth=max_depth - 1, max_list_items=max_list_items)
            for item in node[:max_list_items]
        ]
    if node is None:
        return "<null>"
    if isinstance(node, bool):
        return "<bool>"
    if isinstance(node, int):
        return "<int>"
    if isinstance(node, float):
        return "<float>"
    if isinstance(node, str):
        return "<str>"
    return f"<{type(node).__name__}>"


def is_nontrivial_response(objs: Sequence[dict[str, Any]]) -> bool:
    """Return True if objs contains at least one non-empty data payload worth diagnosing."""
    for obj in objs:
        if not isinstance(obj, dict):
            continue
        data = obj.get("data")
        if isinstance(data, dict) and data:
            return True
        if not data and len(obj) >= 2:
            return True
    return False


def write_zero_item_diagnostic(
    parser_name: str,
    objs: Sequence[dict[str, Any]],
    *,
    diagnostics_dir: Path | None = DEFAULT_DIAGNOSTICS_DIR,
) -> Path | None:
    """Write a key-only structure dump to diagnostics_dir when a non-trivial response yields 0 items."""
    if diagnostics_dir is None or not is_nontrivial_response(objs):
        return None

    diagnostics_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    out_path = diagnostics_dir / f"{ts}_{parser_name}.json"

    skeleton = [summarize_structure(obj) for obj in objs[:5]]
    payload = {
        "parser": parser_name,
        "objects_count": len(objs),
        "structure": skeleton,
    }
    try:
        out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except OSError as exc:
        logger.warning("Failed to write diagnostic %s: %s", out_path, exc)
        return None
    return out_path

