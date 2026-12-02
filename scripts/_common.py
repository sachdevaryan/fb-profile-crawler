"""Shared persistent browser configuration and helpers for manual recon scripts."""

from pathlib import Path
from playwright.async_api import BrowserContext, Page, Playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
AUTH_PROFILE_DIR = REPO_ROOT / ".auth" / "chrome-profile"
SAMPLES_DIR = REPO_ROOT / "samples"

CHROME_CHANNEL = "chrome"
HEADLESS = False
VIEWPORT = {"width": 1366, "height": 850}
LOCALE = "en-US"
TIMEZONE_ID = "Asia/Kolkata"


async def launch_persistent_browser(playwright: Playwright) -> BrowserContext:
    """Launch real Chrome with a persistent user data directory and fixed fingerprint."""
    AUTH_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    return await playwright.chromium.launch_persistent_context(
        user_data_dir=str(AUTH_PROFILE_DIR),
        channel=CHROME_CHANNEL,
        headless=HEADLESS,
        viewport=VIEWPORT,
        locale=LOCALE,
        timezone_id=TIMEZONE_ID,
    )


async def get_active_page(context: BrowserContext) -> Page:
    """Return the first open page in the persistent context or create a new one."""
    if context.pages:
        return context.pages[0]
    return await context.new_page()

