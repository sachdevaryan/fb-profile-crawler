# GraphQL Parser Coverage Audit

Offline audit performed against captured `/api/graphql/` responses in `samples/`.

---

## 1. `ProfileCometTimelineFeedRefetchQuery` Audit (9 files)

Files inspected: `0049`, `0052`, `0055`, `0060`, `0061`, `0079`, `0080`, `0081`, `0082`.

| File | Raw Distinct (`post_id` + `creation_time`) | `parse_posts_page` Returned | Diff | Notes on Extra `post_id` Occurrences Without `creation_time` |
| :--- | :---: | :---: | :---: | :--- |
| `0049` | 2 | 2 | 0 | None |
| `0052` | 3 | 3 | 0 | 3 nested `attached_story` / `shareable_from_perspective_of_feed_ufi` `post_id`s (`creation_time=None`) |
| `0055` | 3 | 3 | 0 | None |
| `0060` | 3 | 3 | 0 | None |
| `0061` | 3 | 3 | 0 | 1 nested `attached_story` / `shareable_from_perspective_of_feed_ufi` `post_id` (`creation_time=None`) |
| `0079` | 2 | 2 | 0 | None |
| `0080` | 3 | 3 | 0 | None |
| `0081` | 3 | 3 | 0 | None |
| `0082` | 3 | 3 | 0 | None |
| **Total** | **25** | **25** | **0** | All 25 top-level timeline posts extracted (`0` dropped) |

### Findings & Parser Hardening
- **Ads / Sponsored posts**: `sponsored_data` was `None` across all 25 captured timeline posts. Added an explicit guard in `parse_posts_page` to skip `Story` nodes where `sponsored_data is not None` so live feed ads are never recorded as profile posts.
- **Reshared / Embedded posts (`attached_story`)**: The 4 extra `post_id`s (`27968512479469648`, `10163562011268192`, `10163564662803192` in `0052`; `10242900378547430` in `0061`) represent original third-party posts embedded inside a reshare and lack `creation_time`. `parse_posts_page` keeps the outer timeline post as a single `Post` and preserves the reshared post metadata (`id`, `author_name`, `text`, `url`) on `Post.shared_post`.

---

## 2. `ProfileCometHeaderQuery` Audit (`0044_ProfileCometHeaderQuery.txt`)

| Field | Status in `0044` | Exact Location / Reason |
| :--- | :--- | :--- |
| **Friend count** | Present (string) | `obj[0].data.user.profile_header_renderer.user.profile_social_context.content[0].text.text` (`"1.7K friends"`) |
| **Follower count** | **Absent** | Personal profile in `0044` displays friends instead; `"follower"` only appears as `"tab_key": "followers"` |
| **Bio** | **Absent** | No `bio` field in `ProfileCometHeaderQuery`; bio lives in `ProfileCometAboutAppSectionQuery` (`field_type == "bio"`) or initial SSR HTML payloads |
| **Intro items** | Present | `obj[0].data.user.profile_header_renderer.user.profile_intro_card.context_items.edges[].node` (`profile_field_type` `"work"`, `"high_school"`, `short_title.text`) |
| **Username / Vanity** | `username_for_profile` is `None` (`alternate_name` is `""`) | Vanity slug (`toraru.jun.nishiguchi`) is present in `profile_header_renderer.user.url`; `parse_header` now falls back to extracting the non-numeric path slug from `url` |

### SSR HTML Extraction (`parse_ssr_blobs`)
When navigating directly to a profile URL (e.g. `/TinyTrouble3/reels/`), Facebook frequently embeds initial profile header and social context data in `<script type="application/json">` SSR payloads inside the HTML rather than firing `ProfileCometHeaderQuery` over `/api/graphql/`.
Added `parse_ssr_blobs(html)` in `crawler/parsers/ssr.py` (exported from `crawler/parsers/__init__.py`) to extract JSON objects from `<script type="application/json">` tags so `parse_header` / `parse_about` can consume SSR HTML offline as well.

---

## 3. Audit Limitations & Validation Scope
- **Self-referential count check**: The `25/25` `ProfileCometTimelineFeedRefetchQuery` check compares `parse_posts_page` output against a raw walk of those same captured JSON files—it confirms no captured stories are silently dropped by the parser, not that every post on the live profile was returned during that scroll session.
- **Personal-profile-only validation**: Header and SSR parsing have so far been validated only against a single personal profile (`0044_ProfileCometHeaderQuery.txt`) and a synthetic SSR HTML fixture. Public Pages, `profile.php?id=...` profiles, and standalone video URLs remain unverified until HTML + GraphQL samples for those profile types are captured via `scripts/explore.py --tag ...`.

