# Mutation Check Report

Generated: `2026-12-02 19:05:38 UTC` — **32/32 mutations killed**.

| Mutation | Target File | Tests | Outcome | Detail |
| :--- | :--- | :--- | :--- | :--- |
| parse_header skips delegate_page.category_name | `crawler/parsers/graphql.py` | `tests/test_parser_gaps.py` | **killed** | 1 failed in 0.29s |
| parse_posts_page stops filtering sponsored_data | `crawler/parsers/graphql.py` | `tests/test_ssr_and_audit.py` | **killed** | 1 failed, 1 passed in 0.29s |
| parse_reels_page picks SD over HD | `crawler/parsers/graphql.py` | `tests/test_parser_gaps.py` | **killed** | 1 failed, 3 passed in 0.33s |
| checkpoint.save_cursor becomes a no-op | `crawler/checkpoint.py` | `tests/test_checkpoint.py` | **killed** | 1 failed, 1 passed in 0.36s |
| blockdetect returns OK for checkpoint page | `crawler/blockdetect.py` | `tests/test_blockdetect.py` | **killed** | 1 failed in 0.44s |
| classify_url maps /reel/ to VANITY_PROFILE | `crawler/resolver.py` | `tests/test_resolver_url.py` | **killed** | 1 failed, 9 passed in 0.52s |
| classify_url treats /profile.php as VANITY_PROFILE | `crawler/resolver.py` | `tests/test_resolver_url.py` | **killed** | 1 failed, 2 passed in 0.49s |
| check_page_state ignores CHECKPOINT | `crawler/blockdetect.py` | `tests/test_session_and_blockdetect_live.py` | **killed** | 1 failed, 1 passed in 0.54s |
| ResponseCollector retains raw bodies | `crawler/session.py` | `tests/test_session_and_blockdetect_live.py` | **killed** | 1 failed in 0.57s |
| enforce_cooldown_guard skips floor check | `crawler/humanize.py` | `tests/test_cooldown_guard.py` | **killed** | 1 failed, 1 passed in 0.95s |
| ScrollEngine declares END_OF_FEED without confirmation scrolls | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed in 1.13s |
| StallDetector ladder skips RELOAD | `crawler/blockdetect.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 1 passed in 1.12s |
| ScrollEngine re-saves seen IDs on resume | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 2 passed in 1.32s |
| ScrollEngine max_items cap off by one | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 4 passed in 1.27s |
| ScrollEngine accepts unscoped PageInfo | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 7 passed in 1.30s |
| ScrollEngine skips END_OF_FEED confirmation pass | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed in 1.12s |
| ScrollEngine confirmation pass retracts on has_next=True | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 12 passed in 1.48s |
| ScrollEngine CAP marks section done instead of resumable | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 4 passed in 1.32s |
| ScrollEngine marks SQLite seen before JSONL write | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 15 passed in 1.93s |
| parse_reels_page saves before edge correlation | `crawler/parsers/graphql.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 18 passed in 1.96s |
| ScrollEngine late merge disabled | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 19 passed in 2.12s |
| parse_reels_page stores 0 instead of None for missing count | `crawler/parsers/graphql.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 18 passed in 2.11s |
| MediaDownloader leaks cookies onto CDN request | `crawler/downloader.py` | `tests/test_downloader.py` | **killed** | 1 failed in 1.15s |
| MediaDownloader renames .part before content-length validation | `crawler/downloader.py` | `tests/test_downloader.py` | **killed** | 1 failed, 1 passed in 1.06s |
| MediaDownloader marks failed download as done | `crawler/downloader.py` | `tests/test_downloader.py` | **killed** | 1 failed, 1 passed in 1.04s |
| crawl_about skips discovered sub-tabs | `crawler/sections/about.py` | `tests/test_sections_b2b.py` | **killed** | 1 failed in 1.10s |
| parse_sections_arg skips invalid section validation | `crawler/main.py` | `tests/test_sections_b2b.py` | **killed** | 1 failed, 3 passed in 1.27s |
| crawl_photos skips batch photo download | `crawler/sections/photos.py` | `tests/test_sections_b2b.py` | **killed** | 1 failed, 2 passed in 1.10s |
| Batch circuit breaker ignores consecutive blocks threshold | `crawler/main.py` | `tests/test_batch_orchestration.py` | **killed** | 1 failed in 1.04s |
| CheckpointStore.get_daily_actions ignores persisted budget usage | `crawler/checkpoint.py` | `tests/test_batch_orchestration.py` | **killed** | 1 failed, 2 passed in 1.29s |
| parse_photos_page skips pb.<id> owner fallback | `crawler/parsers/graphql.py` | `tests/test_sections_b2b.py` | **killed** | 1 failed, 4 passed in 1.07s |
| UI media resolver allows path traversal outside output_dir | `ui/data.py` | `tests/test_ui.py` | **killed** | 1 failed, 1 passed in 1.87s |
