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

## GraphQL parsing: generic node walker + deferred chunk correlation instead of hard-coded paths

- **Date**: 2026-12-02
- **Problem**: Facebook's Relay GraphQL responses wrap equivalent entities at different nesting depths depending on the query (e.g., `data.user.timeline_list_feed_units` vs `data.node.timeline_list_feed_units` vs `timeline_nav_app_sections...style_renderer.collection`), and stream deferred fragments (`page_info`, `Photo` attachments, `FBReelsFeedbackBar_feedback`) on separate JSON lines.
- **Options**: (1) Hard-code deep dictionary key paths per query version; (2) Use a depth-independent generic node walker (`__typename` / key predicates) paired with `path`-based deferred-chunk correlation and prioritized `page_info` extraction.
- **Decision**: Implement `iter_dicts`, `find_nodes`, `extract_page_info`, and edge-index deferred chunk correlation in `crawler/parsers/graphql.py`.
- **Why**: Facebook frequently shifts wrapper keys and Relay fragment boundaries without changing core node shapes (`Story`, `Photo`, `Video`, `ProfileTileSection`) or the `page_info` pagination handle (`end_cursor` / `has_next_page`). Generic traversal isolates parsers from wrapper churn while still preserving pagination state.

---

## Decision Template

### Title

- **Date**: YYYY-MM-DD
- **Problem**:
- **Options**:
- **Decision**:
- **Why**:

