# Design Decisions

## Why Playwright + GraphQL response interception instead of raw HTTP or DOM scraping

- **Clean structured data**: Intercepting `/api/graphql/` responses captures Facebook's typed JSON payloads directly without fragile CSS/DOM selector maintenance.
- **Real-browser fingerprint**: Running real Chrome via Playwright preserves authentic TLS, JS execution, and browser signals instead of brittle raw HTTP header forging.
- **Pagination cursors enable resume**: GraphQL responses include explicit cursor/page-info tokens that can be persisted in SQLite checkpoints for idempotent resumption.

## Session handling: manual login + persistent context

- **Date**: 2026-12-02
- **Problem**: Automated credential entry and login flows on Facebook frequently trigger security checkpoints, captchas, or account restrictions, while ephemeral browser contexts produce inconsistent device/session fingerprints across runs.
- **Options**: (1) Programmatic form-filling login on every run; (2) Exporting/re-injecting raw cookies into fresh contexts; (3) One-time manual login into a persistent Chrome user data directory (`.auth/chrome-profile`) reused across runs.
- **Decision**: Use one-time manual login via `scripts/login.py` with Playwright `launch_persistent_context` (`channel="chrome"`, fixed viewport `1366x850`, locale `en-US`, timezone `Asia/Kolkata`).
- **Why**: Avoids automated-login checkpoints, keeps credentials completely out of code/logs/git, and preserves a consistent real-browser fingerprint, storage, and session cookies across runs.

---

## Decision Template

### Title

- **Date**: YYYY-MM-DD
- **Problem**:
- **Options**:
- **Decision**:
- **Why**:

