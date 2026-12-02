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

## Checkpointing: SQLite WAL store with `INSERT OR IGNORE` deduplication

- **Date**: 2026-12-02
- **Problem**: Long profile feeds can crash, time out, or get rate-limited mid-crawl; plain JSON checkpoint files risk partial corruption on crash and duplicate records when replaying overlapping pages.
- **Options**: (1) Rewrite a JSON state file after each scroll; (2) Use an embedded SQLite database (`profiles`, `sections`, `items`, `media` tables) in WAL mode with composite primary keys.
- **Decision**: Implement `CheckpointStore` in `crawler/checkpoint.py` backed by SQLite WAL with `INSERT OR IGNORE` on `(profile_id, item_type, fb_id)` and section cursor/status tracking.
- **Why**: SQLite transactions are atomic and crash-safe, `INSERT OR IGNORE` guarantees idempotent re-runs with zero duplicates, and storing per-section `last_cursor` + `stop_reason` lets interrupted crawls resume directly where they left off.

## Stall handling: ordered recovery ladder instead of plain retry

- **Date**: 2026-12-02
- **Problem**: When a Facebook feed stops yielding new items or GraphQL responses, blindly repeating identical reloads or retries wastes actions, looks robotic, and can trigger account restrictions.
- **Options**: (1) Fixed retry loop (`reload()` N times); (2) Graduated `StallDetector` recovery ladder triggered only after `N` stagnant scrolls or `T` stagnant seconds.
- **Decision**: Step sequentially through `WAIT -> SCROLL_JIGGLE -> RELOAD -> RENAVIGATE -> ABORT`, resetting back to zero on any new item or response and classifying blocks separately via `classify_page_state`.
- **Why**: Minor network hiccups clear with a brief `WAIT` or `SCROLL_JIGGLE`, stale React/Relay state clears with `RELOAD` / `RENAVIGATE`, and `ABORT` guarantees bounded retries while preserving SQLite checkpoints for safe inspection or resume.

## Session collector: parse inside the response handler, retain no raw bodies

- **Date**: 2026-12-02
- **Problem**: Buffering full Playwright `/api/graphql/` and HTML document response bodies across a multi-thousand-post crawl inflates memory usage, risks retaining sensitive request headers/cookies/`post_data`, and fails when Playwright garbage-collects or closes detached navigation frames before a deferred read.
- **Options**: (1) Store raw `Response` handles or raw response bytes in memory/disk for post-processing; (2) Read `await response.body()` immediately inside the `ResponseCollector` event handler (guarded by `is_navigation_request()` and catching Playwright `Error`), parse into Pydantic models right away, and discard raw bytes, headers, cookies, and `post_data`.
- **Decision**: Parse GraphQL and SSR document bodies synchronously inside `ResponseCollector.handle_response`, retain zero raw bodies/headers/cookies/`post_data`, and push only typed `CollectedBatch` objects onto an `asyncio.Queue`.
- **Why**: Reading inside the handler avoids detached-frame body errors, discarding raw bytes bounds memory on long feeds, and emitting only typed Pydantic models + sanitized error codes prevents accidental credential/cookie retention.

---

## Decision: Resume via fast-forward, not cursor replay

- **Date**: 2026-12-02 (Gate B2a)
- **Context**: Resuming a half-crawled section by replaying a saved Relay GraphQL `end_cursor` directly via HTTP/fetch risks token/doc_id staleness, missing browser state, or triggering anti-bot anomalies compared to normal Chrome scrolling.
- **Decision**: On resume (`status != "done"`), reopen the section in Chrome via `page.goto(section_url)` and scroll normally (`ScrollEngine`) while skipping already-seen IDs stored in SQLite (`seen_ids` + `INSERT OR IGNORE`), continuing to save once unseen items arrive. Sections marked `done` are skipped cleanly. The saved `last_cursor` is still persisted in SQLite and `summary.json` for diagnostics.
- **Why**: Re-opening in Chrome preserves genuine browser behavior and header/session continuity, fast-forward still honors all humanized pacing floors, and SQLite deduplication guarantees zero duplicate records even when Facebook re-serves top items.

---

## Decision: JSONL incremental output

- **Date**: 2026-12-02 (Gate B2a)
- **Context**: Writing only one monolithic `posts.json` / `reels.json` array at the very end of a long profile scroll risks losing every item captured so far if a checkpoint block, crash, or `Ctrl+C` interrupts the run.
- **Decision**: Stream every newly saved item immediately to an append-only `.jsonl` file (`posts.jsonl`, `reels.jsonl`) via `JsonlSectionWriter` with per-item flush, then materialize deduplicated `.json` arrays (`posts.json`, `reels.json`) when the section closes or completes.
- **Why**: Incremental `.jsonl` appends keep memory flat, survive mid-crawl interrupts/blocks with zero data loss, and still give downstream consumers standard `.json` arrays on completion.

---

## Decision: Documented limitation for partial reel engagement counts

- **Date**: 2026-12-02 (Gate 1)
- **Context**: Even after fixing `AppSectionFeed` edge-index correlation and enabling late-chunk merging, live runs showed Facebook does not consistently deliver deferred `FBReelsFeedbackBar_feedback` counts for every reel item (e.g., ~70% on one profile, 50% on an earlier un-repaired snapshot).
- **Decision**: Keep missing reel `reaction_count`, `comment_count`, and `share_count` strictly as `null` alongside `counts_missing_reason="not_in_response"` (never `0`), report per-section `count_fill_rate` and plain-language `gaps` in `summary.json`, emit `WARN` (instead of `FAIL`) for reels count fields below 90% in `scripts/validate_output.py` while keeping all other required fields at strict `FAIL`, document the limitation in `docs/KNOWN_LIMITATIONS.md`, and support `--repair` backfilling.
- **Why**: Distinguishing genuine absent platform payloads (`null` + explicit reason) from zero-count posts preserves data integrity, avoids blocking validation on an upstream platform omission while still failing hard on genuine extractor/crawler regressions, and lets `--repair` backfill missing counts idempotently.

---

## Decision: Cookie-free immediate-batch media download via streaming .part files

- **Date**: 2026-12-02 (Gate 2)
- **Context**: `fbcdn.net` media URLs are signed with short expiry windows; deferring all downloads until an entire profile finishes scrolling risks HTTP `403`/`410` failures. Furthermore, sending Facebook session cookies to third-party CDN hosts leaks unnecessary credentials, and partial non-atomic writes corrupt resume state.
- **Decision**: Download media immediately after each batch's metadata is persisted (`on_batch_saved` hook + profile header media download) using a cookie-free `httpx.AsyncClient` (`httpx.Cookies()` + cleared jar + normal browser `User-Agent`), bounded concurrency (`<= 3`), per-request throttling, `tenacity` backoff retries, Content-Type/Content-Length validation, SHA256 hashing, streaming `.part` files renamed atomically on completion, and SQLite `media` state (`done`/`failed`/`expired`). Mark `403`/`410` as `"expired"` with selective refresh via `--repair-media`, and record `"dash_only"` cleanly when no progressive MP4 URL is present (muxing via `ffmpeg` only if both DASH track URLs and `ffmpeg` exist).
- **Why**: Immediate batch downloading minimizes signed URL expiration, cookie isolation eliminates accidental credential leakage, atomic `.part` renames + SQLite checkpoints guarantee corrupt partial files are never marked `done` on resume, and explicit `dash_only` / `expired` tracking ensures zero silent gaps.

---

## Decision: Shared paginated section runner & bounded About sub-tab traversal

- **Date**: 2026-12-02 (Gate 3)
- **Context**: Extending from `posts` and `reels` to `about`, `videos`, and `photos` introduces repeated scroll/checkpoint/JSONL/media-download orchestration plus About sub-tab links (`all_collections.nodes[]`). Meanwhile, `samples/` contains captured `About` and `Photos` pagination queries (`ProfileCometAboutAppSectionQuery`, `ProfileCometAppCollectionPhotosRendererPaginationQuery`) but lacks a dedicated `/videos` tab scroll sample, creating risk of missed pagination events if query dispatch is brittle.
- **Decision**: Extract `run_section_scroll(...)` into `crawler/sections/engine.py` to drive `videos.py` and `photos.py` identically, widen `ResponseCollector` dispatch for `VIDEOS` (`ProfileCometAppSectionFeedPaginationQuery`, `*VideosPagination*`, and generic `Video`/`Photo`/`profile_field_sections` fallbacks), implement bounded sub-tab traversal (`max_subtabs=6`) in `crawler/sections/about.py` syncing `about.json` and `profile.json`, add `--sections` CLI selection, and extend `scripts/validate_output.py` / `scripts/check_consistency.py` across `videos` and `photos`.
- **Why**: Parameterizing the shared scroll runner avoids duplicating checkpoint/resume/JSONL/media wiring, generic `Video`/`Photo` collector fallbacks protect against unseen query names when live-crawling `/videos`, and `--sections` enables fast targeted validation or retries without re-crawling untouched tabs.

---

## Decision: Persistent SQLite daily budget & consecutive-block batch circuit breaker

- **Date**: 2026-12-02 (Gate 4)
- **Context**: Sequential multi-profile batch crawls running across restarts (`--resume` / `run_batch.ps1`) need strict safety bounds so restarts neither reset daily network action caps nor continue hitting Facebook repeatedly after consecutive account checkpoints/blocks.
- **Decision**: Persist daily UTC network action counts (`daily_usage`) and last completed profile timestamps in SQLite `CheckpointStore`, refuse startup or abort mid-batch with exit code `2` once `daily_action_budget` is exhausted, enforce a consecutive-block circuit breaker (`circuit_breaker_consecutive_blocks = 2`, resetting on any succeeding profile) that writes `output/_batch_summary.json` and skips remaining URLs cleanly, provide pre-flight runtime & budget estimation (`scripts/estimate_runtime.py`), and orchestrate sequential runs + post-crawl checks through `scripts/run_batch.ps1`.
- **Why**: SQLite-backed daily budgets prevent restart evasion, consecutive-only breaking tolerates one isolated private/blocked target while halting systemic blocks immediately, and pre-flight estimation catches day-budget overruns before opening Chrome.

---

## Decision: Draft README architecture before UI & final full crawl

- **Date**: 2026-12-03 (Gate 5)
- **Context**: All crawler modules, media downloader, batch orchestration, and validation scripts are complete and verified offline; the read-only Dashboard UI (Gate 7) and final 8-profile full crawl remain.
- **Decision**: Publish the full `README.md` covering setup, Mermaid architecture, CLI/batch usage, output schema, design decisions, anti-detection, resume/repair, scaling, and known limitations now, while explicitly marking full 8-profile live batch numbers as pending until the final full crawl completes.
- **Why**: Keeps documentation synchronized with code before building the UI and allows a single clean finalization pass once full-crawl metrics land.

---

## Decision: Stdlib ThreadingHTTPServer + SSE localhost dashboard UI

- **Date**: 2026-12-03 (Gate 7)
- **Context**: The crawler needs a clean localhost dashboard for pasting/launching URLs, watching structured live crawl logs, and exploring crawled profiles/media/stats without adding heavy framework dependencies or exposing non-loopback network surfaces.
- **Decision**: Implement `ui/data.py`, `ui/runner.py`, `ui/server.py`, and `ui/static/index.html` using Python stdlib `ThreadingHTTPServer` bound strictly to `127.0.0.1`, Server-Sent Events (`/api/logs/stream`) fed by a thread-safe subprocess log parser (`CrawlProcessManager`), range-capable `/media/` serving guarded by `Path.is_relative_to(output_dir)`, and a self-contained dark studio SPA.
- **Why**: Zero extra dependencies keep setup minimal, strict `127.0.0.1` + `is_relative_to` containment prevents external exposure or traversal outside `output/`, and SSE delivers smooth real-time structured logs without polling overhead.

---

## Decision Template

### Title

- **Date**: YYYY-MM-DD
- **Problem**:
- **Options**:
- **Decision**:
- **Why**:

