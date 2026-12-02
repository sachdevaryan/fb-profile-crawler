"""Smoke test verifying real Chrome launch and basic browser fingerprint via Playwright."""

import asyncio
from playwright.async_api import async_playwright


async def main() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            channel="chrome",
            headless=False,
        )
        try:
            page = await browser.new_page()
            await page.goto("https://example.com", wait_until="domcontentloaded")
            user_agent = await page.evaluate("() => navigator.userAgent")
            webdriver = await page.evaluate("() => navigator.webdriver")
            print(f"navigator.userAgent: {user_agent}")
            print(f"navigator.webdriver: {webdriver}")
            await asyncio.sleep(3)
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())

