# Mutation Check Report

Generated: `2026-12-02 13:30:43 UTC` — **14/14 mutations killed**.

| Mutation | Target File | Tests | Outcome | Detail |
| :--- | :--- | :--- | :--- | :--- |
| parse_header skips delegate_page.category_name | `crawler/parsers/graphql.py` | `tests/test_parser_gaps.py` | **killed** | 1 failed in 0.35s |
| parse_posts_page stops filtering sponsored_data | `crawler/parsers/graphql.py` | `tests/test_ssr_and_audit.py` | **killed** | 1 failed, 1 passed in 0.25s |
| parse_reels_page picks SD over HD | `crawler/parsers/graphql.py` | `tests/test_parser_gaps.py` | **killed** | 1 failed, 3 passed in 0.33s |
| checkpoint.save_cursor becomes a no-op | `crawler/checkpoint.py` | `tests/test_checkpoint.py` | **killed** | 1 failed, 1 passed in 0.31s |
| blockdetect returns OK for checkpoint page | `crawler/blockdetect.py` | `tests/test_blockdetect.py` | **killed** | 1 failed in 0.36s |
| classify_url maps /reel/ to VANITY_PROFILE | `crawler/resolver.py` | `tests/test_resolver_url.py` | **killed** | 1 failed, 9 passed in 0.55s |
| classify_url treats /profile.php as VANITY_PROFILE | `crawler/resolver.py` | `tests/test_resolver_url.py` | **killed** | 1 failed, 2 passed in 0.56s |
| check_page_state ignores CHECKPOINT | `crawler/blockdetect.py` | `tests/test_session_and_blockdetect_live.py` | **killed** | 1 failed, 1 passed in 0.59s |
| ResponseCollector retains raw bodies | `crawler/session.py` | `tests/test_session_and_blockdetect_live.py` | **killed** | 1 failed in 0.64s |
| enforce_cooldown_guard skips floor check | `crawler/humanize.py` | `tests/test_cooldown_guard.py` | **killed** | 1 failed, 1 passed in 0.79s |
| ScrollEngine declares END_OF_FEED without confirmation scrolls | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed in 0.73s |
| StallDetector ladder skips RELOAD | `crawler/blockdetect.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 1 passed in 0.77s |
| ScrollEngine re-saves seen IDs on resume | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 2 passed in 0.92s |
| ScrollEngine max_items cap off by one | `crawler/sections/engine.py` | `tests/test_scroll_engine.py` | **killed** | 1 failed, 4 passed in 0.85s |
