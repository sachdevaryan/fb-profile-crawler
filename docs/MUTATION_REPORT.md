# Mutation Check Report

Generated: `2026-12-02 16:26:53 UTC` — **25/25 mutations killed**.

| Mutation | Target File | Tests | Outcome | Detail |
| :--- | :--- | :--- | :--- | :--- |
| parse_header skips delegate_page.category_name | `crawler/parsers/graphql.py` | `tests/test_parser_gaps.py` | **killed** | 1 failed in 0.44s |
| parse_posts_page stops filtering sponsored_data | `crawler/parsers/graphql.py` | `tests/test_ssr_and_audit.py` | **killed** | 1 failed, 1 passed in 0.33s |
| parse_reels_page picks SD over HD | `crawler/parsers/graphql.py` | `tests/test_parser_gaps.py` | **killed** | 1 failed, 3 passed in 0.41s |
| checkpoint.save_cursor becomes a no-op | `crawler/checkpoint.py` | `tests/test_checkpoint.py` | **killed** | 1 failed, 1 passed in 0.45s |
| blockdetect returns OK for checkpoint page | `crawler/blockdetect.py` | `tests/test_blockdetect.py` | **killed** | 1 failed in 0.45s |
| classify_url maps /reel/ to VANITY_PROFILE | `crawler/resolver.py` | `tests/test_resolver_url.py` | **killed** | 1 failed, 9 passed in 0.57s |
| classify_url treats /profile.php as VANITY_PROFILE | `crawler/resolver.py` | `tests/test_resolver_url.py` | **killed** | 1 failed, 2 passed in 0.68s |
| check_page_state ignores CHECKPOINT | `crawler/blockdetect.py` | `tests/test_session_and_blockdetect_live.py` | **killed** | 1 failed, 1 passed in 0.80s |
| ResponseCollector retains raw bodies | `crawler/session.py` | `tests/test_session_and_blockdetect_live.py` | **killed** | 1 failed in 0.70s |
| enforce_cooldown_guard skips floor check | `crawler/humanize.py` | `tests/test_cooldown_guard.py` | **killed** | 1 failed, 1 passed in 1.05s |
| ScrollEngine declares END_OF_FEED without confirmation scrolls | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed in 1.44s |
| StallDetector ladder skips RELOAD | `crawler/blockdetect.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 1 passed in 1.50s |
| ScrollEngine re-saves seen IDs on resume | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 2 passed in 1.48s |
| ScrollEngine max_items cap off by one | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 4 passed in 1.58s |
| ScrollEngine accepts unscoped PageInfo | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 7 passed in 1.53s |
| ScrollEngine skips END_OF_FEED confirmation pass | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed in 1.06s |
| ScrollEngine confirmation pass retracts on has_next=True | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 12 passed in 1.87s |
| ScrollEngine CAP marks section done instead of resumable | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 4 passed in 1.23s |
| ScrollEngine marks SQLite seen before JSONL write | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 15 passed in 2.09s |
| parse_reels_page saves before edge correlation | `crawler/parsers/graphql.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 18 passed in 3.37s |
| ScrollEngine late merge disabled | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 19 passed in 2.45s |
| parse_reels_page stores 0 instead of None for missing count | `crawler/parsers/graphql.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 18 passed in 3.15s |
| MediaDownloader leaks cookies onto CDN request | `crawler/downloader.py` | `tests/test_downloader.py` | **killed** | 1 failed in 1.52s |
| MediaDownloader renames .part before content-length validation | `crawler/downloader.py` | `tests/test_downloader.py` | **killed** | 1 failed, 1 passed in 1.50s |
| MediaDownloader marks failed download as done | `crawler/downloader.py` | `tests/test_downloader.py` | **killed** | 1 failed, 1 passed in 1.58s |
