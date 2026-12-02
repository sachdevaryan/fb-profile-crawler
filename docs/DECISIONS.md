# Design Decisions

## Why Playwright + GraphQL response interception instead of raw HTTP or DOM scraping

- **Clean structured data**: Intercepting `/api/graphql/` responses captures Facebook's typed JSON payloads directly without fragile CSS/DOM selector maintenance.
- **Real-browser fingerprint**: Running real Chrome via Playwright preserves authentic TLS, JS execution, and browser signals instead of brittle raw HTTP header forging.
- **Pagination cursors enable resume**: GraphQL responses include explicit cursor/page-info tokens that can be persisted in SQLite checkpoints for idempotent resumption.

---

## Decision Template

### Title

- **Date**: YYYY-MM-DD
- **Problem**:
- **Options**:
- **Decision**:
- **Why**:

