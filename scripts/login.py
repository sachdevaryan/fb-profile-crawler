"""Open Facebook in a persistent Chrome profile for manual user login."""

import asyncio
import sys
from pathlib import Path

from playwright.async_api import async_playwright

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _common import get_active_page, launch_persistent_browser  # noqa: E402

FACEBOOK_URL = "https://www.facebook.com/"


async def main() -> None:
    """Launch Chrome to Facebook, wait for manual login confirmation, then close."""
    async with async_playwright() as playwright:
        context = await launch_persistent_browser(playwright)
        try:
            page = await get_active_page(context)
            await page.goto(FACEBOOK_URL, wait_until="domcontentloaded")
            await asyncio.to_thread(
                input,
                "Log in manually in the browser, then press Enter here to close...",
            )
        finally:
            await context.close()


if __name__ == "__main__":
    asyncio.run(main())

