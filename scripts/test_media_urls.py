"""Test downloading one Facebook CDN video URL and one image URL using plain httpx without cookies."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from crawler.parsers.graphql import parse_photos_page, parse_posts_page, parse_reels_page  # noqa: E402

SAMPLES_DIR = REPO_ROOT / "samples"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def _pick_urls_from_samples() -> tuple[str | None, str | None]:
    """Find the first progressive video URL and first image URL from parsed samples/."""
    video_url: str | None = None
    image_url: str | None = None

    if not SAMPLES_DIR.exists():
        return None, None

    for path in sorted(SAMPLES_DIR.glob("*.txt")):
        raw = path.read_text(encoding="utf-8", errors="replace")
        if video_url is None and ("ReelsRenderer" in path.name or "TimelineFeed" in path.name):
            reels, _ = parse_reels_page(raw)
            for reel in reels:
                if reel.progressive_url:
                    video_url = reel.progressive_url
                    break
            if video_url is None:
                posts, _ = parse_posts_page(raw)
                for post in posts:
                    if post.video_urls:
                        video_url = post.video_urls[0]
                        break

        if image_url is None and ("Photos" in path.name or "AppSectionFeedPagination" in path.name or "TimelineFeed" in path.name):
            photos, _ = parse_photos_page(raw)
            for photo in photos:
                if photo.image_url:
                    image_url = photo.image_url
                    break
            if image_url is None:
                posts, _ = parse_posts_page(raw)
                for post in posts:
                    if post.image_urls:
                        image_url = post.image_urls[0]
                        break

        if video_url and image_url:
            break

    return video_url, image_url


def _download_probe(client: httpx.Client, label: str, url: str) -> None:
    """Download URL with plain httpx (no cookies) and report status, byte size, and content-type."""
    try:
        response = client.get(url)
        content_type = response.headers.get("content-type", "<missing>")
        print(
            f"[{label}] status={response.status_code} | "
            f"bytes={len(response.content):,} | content-type={content_type}"
        )
    except httpx.HTTPError as exc:
        print(f"[{label}] ERROR: {exc}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Probe plain httpx downloads for one video and one image URL.")
    parser.add_argument("--video-url", default=None, help="Explicit video URL (defaults to first parsed sample)")
    parser.add_argument("--image-url", default=None, help="Explicit image URL (defaults to first parsed sample)")
    args = parser.parse_args(argv)

    video_url = args.video_url
    image_url = args.image_url
    if not video_url or not image_url:
        auto_video, auto_image = _pick_urls_from_samples()
        video_url = video_url or auto_video
        image_url = image_url or auto_image

    if not video_url and not image_url:
        print("No video or image URL provided or found in samples/.", file=sys.stderr)
        sys.exit(1)

    headers = {"User-Agent": DEFAULT_USER_AGENT}
    with httpx.Client(headers=headers, follow_redirects=True, timeout=30.0) as client:
        if video_url:
            _download_probe(client, "video", video_url)
        else:
            print("[video] skipped (no URL found)")
        if image_url:
            _download_probe(client, "image", image_url)
        else:
            print("[image] skipped (no URL found)")


if __name__ == "__main__":
    main()

