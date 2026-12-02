"""Capture /api/graphql and main-document HTML response bodies during manual recon."""

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Response, async_playwright

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _common import SAMPLES_DIR, get_active_page, launch_persistent_browser  # noqa: E402

_INDEX_RE = re.compile(r"^(?:.+?_)?(\d{4,})_")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _next_sample_index(directory: Path, prefix: str = "") -> int:
    """Return the next 1-based index for files in directory sharing the given tag prefix."""
    highest = 0
    for path in directory.iterdir():
        if not path.is_file():
            continue
        if prefix and not path.name.startswith(prefix):
            continue
        match = _INDEX_RE.match(path.name)
        if match:
            highest = max(highest, int(match.group(1)))
    return highest + 1


def _sanitize_name(raw_name: str | None, *, fallback: str = "unknown") -> str:
    """Sanitize a string for safe use in filenames."""
    if not raw_name:
        return fallback
    cleaned = _SAFE_NAME_RE.sub("_", raw_name.strip()).strip("_.")
    return cleaned or fallback


def _slug_from_url(url: str) -> str:
    """Build a short, readable filename slug from a document URL."""
    parsed = urlparse(url)
    path_part = parsed.path.strip("/").replace("/", "_")
    qs = parse_qs(parsed.query)
    extra = []
    for key in ("id", "sk", "v"):
        if key in qs and qs[key]:
            extra.append(f"{key}_{qs[key][0]}")
    combined = "_".join(part for part in (path_part, *extra) if part) or "root"
    return _sanitize_name(combined, fallback="page")[:80]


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


async def main(target_url: str, *, tag: str | None = None) -> None:
    """Open target_url in persistent Chrome and record GraphQL and HTML response bodies."""
    html_dir = SAMPLES_DIR / "html"
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    html_dir.mkdir(parents=True, exist_ok=True)

    tag_prefix = f"{_sanitize_name(tag)}_" if tag else ""
    gql_counter = _next_sample_index(SAMPLES_DIR, tag_prefix)
    html_counter = _next_sample_index(html_dir, tag_prefix)
    write_lock = asyncio.Lock()

    async with async_playwright() as playwright:
        context = await launch_persistent_browser(playwright)
        try:
            page = await get_active_page(context)

            async def on_response(response: Response) -> None:
                nonlocal gql_counter, html_counter
                req = response.request

                if "/api/graphql" in response.url:
                    friendly_name = _sanitize_name(req.headers.get("x-fb-friendly-name"))
                    doc_id = _extract_doc_id(req.post_data)
                    try:
                        body = await response.body()
                    except (PlaywrightError, OSError) as exc:
                        print(f"[warn] failed to read GraphQL body for {friendly_name} (doc_id={doc_id}): {exc}")
                        return

                    async with write_lock:
                        index = gql_counter
                        gql_counter += 1
                        out_path = SAMPLES_DIR / f"{tag_prefix}{index:04d}_{friendly_name}.txt"
                        out_path.write_bytes(body)

                    print(f"{out_path.name} | doc_id={doc_id} | {len(body)} bytes")
                    return

                if (
                    req.resource_type == "document"
                    and req.is_navigation_request()
                    and response.url.startswith(("http://", "https://"))
                    and response.frame == page.main_frame
                ):
                    slug = _slug_from_url(response.url)
                    try:
                        body = await response.body()
                    except (PlaywrightError, OSError) as exc:
                        print(f"[warn] failed to read document body for {slug}: {exc}")
                        return

                    async with write_lock:
                        index = html_counter
                        html_counter += 1
                        out_path = html_dir / f"{tag_prefix}{index:04d}_{slug}.html"
                        out_path.write_bytes(body)

                    print(f"[html] {out_path.name} | {len(body)} bytes")

            context.on("response", on_response)
            await page.goto(target_url, wait_until="domcontentloaded")
            await asyncio.to_thread(
                input,
                "Browse manually in the browser, then press Enter here to stop...",
            )
        finally:
            await context.close()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Manual Facebook reconnaissance response recorder.")
    parser.add_argument("url", help="Target Facebook URL to open")
    parser.add_argument(
        "--tag",
        default=None,
        help="Optional tag prefix (e.g. page, newprofile, videourl) for saved sample filenames.",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = _parse_args()
    asyncio.run(main(args.url.strip(), tag=args.tag))
