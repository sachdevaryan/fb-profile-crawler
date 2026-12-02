"""Capture /api/graphql response bodies during manual browsing for reconnaissance."""

import asyncio
import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Response, async_playwright

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _common import SAMPLES_DIR, get_active_page, launch_persistent_browser  # noqa: E402

_INDEX_PREFIX_RE = re.compile(r"^(\d+)_")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _next_sample_index(samples_dir: Path) -> int:
    """Return the next 1-based sample index based on existing files in samples_dir."""
    highest = 0
    for path in samples_dir.iterdir():
        if not path.is_file():
            continue
        match = _INDEX_PREFIX_RE.match(path.name)
        if match:
            highest = max(highest, int(match.group(1)))
    return highest + 1


def _sanitize_name(raw_name: str | None) -> str:
    """Sanitize x-fb-friendly-name for safe use in filenames."""
    if not raw_name:
        return "unknown"
    cleaned = _SAFE_NAME_RE.sub("_", raw_name.strip()).strip("_")
    return cleaned or "unknown"


def _extract_doc_id(post_data: str | None) -> str:
    """Extract doc_id in memory from form-encoded or JSON request post_data."""
    if not post_data:
        return "unknown"
    parsed_qs = parse_qs(post_data, keep_blank_values=False)
    if "doc_id" in parsed_qs and parsed_qs["doc_id"]:
        return parsed_qs["doc_id"][0]
    try:
        payload = json.loads(post_data)
    except json.JSONDecodeError:
        return "unknown"
    if isinstance(payload, dict) and payload.get("doc_id") is not None:
        return str(payload["doc_id"])
    return "unknown"


async def main(target_url: str) -> None:
    """Open target_url in persistent Chrome and record /api/graphql response bodies."""
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    counter = _next_sample_index(SAMPLES_DIR)
    write_lock = asyncio.Lock()

    async def on_response(response: Response) -> None:
        nonlocal counter
        if "/api/graphql" not in response.url:
            return

        req = response.request
        friendly_name = _sanitize_name(req.headers.get("x-fb-friendly-name"))
        doc_id = _extract_doc_id(req.post_data)

        try:
            body = await response.body()
        except (PlaywrightError, OSError, UnicodeDecodeError) as exc:
            print(f"[warn] failed to read body for {friendly_name} (doc_id={doc_id}): {exc}")
            return

        async with write_lock:
            index = counter
            counter += 1
            out_path = SAMPLES_DIR / f"{index:04d}_{friendly_name}.txt"
            out_path.write_bytes(body)

        print(f"{index:04d} | {friendly_name} | doc_id={doc_id} | {len(body)} bytes")

    async with async_playwright() as playwright:
        context = await launch_persistent_browser(playwright)
        try:
            context.on("response", on_response)
            page = await get_active_page(context)
            await page.goto(target_url, wait_until="domcontentloaded")
            await asyncio.to_thread(
                input,
                "Browse manually in the browser, then press Enter here to stop...",
            )
        finally:
            await context.close()


if __name__ == "__main__":
    if len(sys.argv) < 2 or not sys.argv[1].strip():
        print("Usage: python scripts/explore.py <url>", file=sys.stderr)
        sys.exit(1)
    asyncio.run(main(sys.argv[1].strip()))
