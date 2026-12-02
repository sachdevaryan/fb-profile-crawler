# Project context
Facebook public-profile crawler for an internship assignment (Contrails AI).
Input: profile URL or video URL. Output: structured JSON + downloaded media.

# Hard constraints
- Python 3.11, async Playwright using real Chrome (channel="chrome") with a
  persistent context.
- Primary data source: intercepted /api/graphql/ responses. DOM parsing only
  as fallback.
- No paid scraping APIs or existing Facebook scraper libraries.
- One account = one sequential session. Never parallel tabs on one account.
- Every network-facing action goes through humanize.py (delays, scroll
  behaviour) and a rate limiter.
- All progress is checkpointed in SQLite; every step must be idempotent and
  resumable.
- Never write credentials, cookies, or tokens into code, logs, or git.

# Style
- Small modules, type hints, pydantic models for all output.
- Structured logging. No bare except. No uniform time.sleep(random) as
  "anti-detection".
- Before writing code: show a plan. After: show how to test it.
- Add tests for checkpoint/resume and block detection.

