# Mutation Check Report

Generated: `2026-12-02 14:14:55 UTC` — **16/16 mutations killed**.

| Mutation | Target File | Tests | Outcome | Detail |
| :--- | :--- | :--- | :--- | :--- |
| parse_header skips delegate_page.category_name | `crawler/parsers/graphql.py` | `tests/test_parser_gaps.py` | **killed** | 1 failed in 0.34s |
| parse_posts_page stops filtering sponsored_data | `crawler/parsers/graphql.py` | `tests/test_ssr_and_audit.py` | **killed** | 1 failed, 1 passed in 0.32s |
| parse_reels_page picks SD over HD | `crawler/parsers/graphql.py` | `tests/test_parser_gaps.py` | **killed** | 1 failed, 3 passed in 0.30s |
| checkpoint.save_cursor becomes a no-op | `crawler/checkpoint.py` | `tests/test_checkpoint.py` | **killed** | 1 failed, 1 passed in 0.33s |
| blockdetect returns OK for checkpoint page | `crawler/blockdetect.py` | `tests/test_blockdetect.py` | **killed** | 1 failed in 0.50s |
| classify_url maps /reel/ to VANITY_PROFILE | `crawler/resolver.py` | `tests/test_resolver_url.py` | **killed** | 1 failed, 9 passed in 0.58s |
| classify_url treats /profile.php as VANITY_PROFILE | `crawler/resolver.py` | `tests/test_resolver_url.py` | **killed** | 1 failed, 2 passed in 0.52s |
| check_page_state ignores CHECKPOINT | `crawler/blockdetect.py` | `tests/test_session_and_blockdetect_live.py` | **killed** | 1 failed, 1 passed in 0.64s |
| ResponseCollector retains raw bodies | `crawler/session.py` | `tests/test_session_and_blockdetect_live.py` | **killed** | 1 failed in 0.52s |
| enforce_cooldown_guard skips floor check | `crawler/humanize.py` | `tests/test_cooldown_guard.py` | **killed** | 1 failed, 1 passed in 0.74s |
| ScrollEngine declares END_OF_FEED without confirmation scrolls | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed in 0.90s |
| StallDetector ladder skips RELOAD | `crawler/blockdetect.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 1 passed in 0.95s |
| ScrollEngine re-saves seen IDs on resume | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 2 passed in 0.86s |
| ScrollEngine max_items cap off by one | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 4 passed in 0.94s |
| ScrollEngine accepts unscoped PageInfo | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 7 passed in 1.00s |
| ScrollEngine skips END_OF_FEED confirmation pass | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed in 0.80s |
