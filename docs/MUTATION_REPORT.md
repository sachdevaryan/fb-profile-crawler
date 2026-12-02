# Mutation Check Report

Generated: `2026-12-02 12:08:43 UTC` — **9/9 mutations killed**.

| Mutation | Target File | Tests | Outcome | Detail |
| :--- | :--- | :--- | :--- | :--- |
| parse_header skips delegate_page.category_name | `crawler/parsers/graphql.py` | `tests/test_parser_gaps.py` | **killed** | 1 failed in 0.51s |
| parse_posts_page stops filtering sponsored_data | `crawler/parsers/graphql.py` | `tests/test_ssr_and_audit.py` | **killed** | 1 failed, 1 passed in 0.27s |
| parse_reels_page picks SD over HD | `crawler/parsers/graphql.py` | `tests/test_parser_gaps.py` | **killed** | 1 failed, 3 passed in 0.50s |
| checkpoint.save_cursor becomes a no-op | `crawler/checkpoint.py` | `tests/test_checkpoint.py` | **killed** | 1 failed, 1 passed in 0.42s |
| blockdetect returns OK for checkpoint page | `crawler/blockdetect.py` | `tests/test_blockdetect.py` | **killed** | 1 failed in 0.59s |
| classify_url maps /reel/ to VANITY_PROFILE | `crawler/resolver.py` | `tests/test_resolver_url.py` | **killed** | 1 failed, 9 passed in 0.68s |
| classify_url treats /profile.php as VANITY_PROFILE | `crawler/resolver.py` | `tests/test_resolver_url.py` | **killed** | 1 failed, 2 passed in 0.54s |
| check_page_state ignores CHECKPOINT | `crawler/blockdetect.py` | `tests/test_session_and_blockdetect_live.py` | **killed** | 1 failed, 1 passed in 0.73s |
| ResponseCollector retains raw bodies | `crawler/session.py` | `tests/test_session_and_blockdetect_live.py` | **killed** | 1 failed in 0.79s |
