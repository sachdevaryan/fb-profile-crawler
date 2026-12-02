# Known Limitations

This document tracks verified platform, API, and extraction limitations observed across `samples/` and live runs, along with how the crawler records missing data cleanly (`null` + explicit reason, never silent zeros).

---

## 1. Reels Engagement Counts (`reaction_count`, `comment_count`, `share_count`)
- **Observed impact**: Incomplete fill rate on reels in live crawls (measured `50%` on the initial two-batch profile snapshot prior to the `AppSectionFeed` edge-correlation fix, and `70%` on a subsequent profile crawl). Posts in comparison achieve ~`100%` reactions/comments.
- **Likely cause**:
  1. Facebook streams reel feedback metrics inside deferred Relay fragments (`FBReelsFeedbackBar_feedback`, `FBUnifiedVideoFeedbackBar_feedback`).
  2. For some reel items in pagination responses, Facebook does not deliver those deferred feedback chunks in the intercepted response stream (or delivers them out-of-band after an interaction/view).
- **How it is recorded**:
  - Missing engagement counts are stored strictly as `null` (`None` in Pydantic models, never `0`) alongside `counts_missing_reason: "not_in_response"`.
  - `summary.json` records per-section `count_fill_rate` (`reaction_count`, `comment_count`, `share_count`) and appends a plain-language entry to `gaps` whenever any count is incomplete.
  - `scripts/validate_output.py` emits a `WARN` (printing the measured fill rate and this limitation) when reels counts are below `90%`, while still failing non-zero if non-exempt required fields (`duration`, `play_count_raw`, `media_urls`, `timestamp`, `owner`, `text`) drop below `90%`.
- **How to backfill (`--repair`)**:
  - Re-run only the reels section for a profile via `python -m crawler.main --repair --url <profile_url>`. Captured items are merged into existing records by ID in SQLite, `reels.jsonl`, and `reels.json` without creating duplicates, clearing `counts_missing_reason` to `null` once all three counts arrive.

---

## 2. Approximate / String-Only Play Counts & Missing Breakdown on Reels
- Reels pagination exposes `play_count_reduced` (formatted strings such as `"182K"`), which we store in `play_count_raw` and convert heuristically into `play_count_approx`. Exact integer view counts are **not present** in the observed pagination queries (`FBUnifiedVideoContainerQuery` and `FBUnifiedVideoRootWithEntrypointQuery` omit play counts altogether).
- Reels do **not** expose `top_reactions` per-reaction breakdowns (unlike timeline posts, which populate `Post.reaction_breakdown`).

## 3. Photos Grid Timestamps & Comment Thread Bodies
- Photo grid payloads (`ProfileCometAppSectionFeedPaginationQuery` / `ProfileCometAppCollectionPhotosRendererPaginationQuery`) omit `created_at` timestamps; `Photo.created_at` stays `null` unless present on an attachment node.
- Individual comment text threads (`CommentsListComponentsPaginationQuery`) are intentionally not crawled; aggregate `comment_count` is extracted on posts and reels.

---

## 4. Signed Media URL Expiration (`403`/`410`) & DASH-Only Video Streams
- **Signed CDN URL expiration**: Facebook CDN URLs (`fbcdn.net`) carry short-lived query tokens that can return HTTP `403` or `410` if downloaded much later.
  - **Mitigation**: `MediaDownloader` downloads each batch immediately after metadata is persisted (via cookie-free `httpx` streaming to `.part` files + SHA256 verification + atomic rename). Any `403`/`410` response marks SQLite `media.status = "expired"`, records `"expired_403_410"` on the item, and logs an actionable gap in `summary.json`. Re-running `python -m crawler.main --repair-media --url <profile_url>` selectively re-crawls only sections with expired assets and retries with refreshed URLs without duplicating items.
- **DASH-only videos (`dash_only`)**: When a video/reel node omits `progressive_url` / progressive MP4 streams and exposes only separated `dash_video_url` + `dash_audio_url` tracks (or a DASH manifest with no progressive MP4), behavior depends on local `ffmpeg`:
  - Without `ffmpeg` on `PATH` (or without downloadable DASH video+audio pair), no broken partial file is saved; the item records `local_path = null` and `media_missing_reason = "dash_only"`, and `summary.json["gaps"]` counts affected items.
  - When separate `dash_video_url` and `dash_audio_url` exist and `ffmpeg` is available on `PATH`, `MediaDownloader` streams both tracks and muxes them into `{id}.mp4` (`quality_chosen = "DASH_MERGED"`).
  - Live `fbcdn.net` media downloads and `ffprobe` codec checks remain unverified until user execution in a live run.

---

## 5. Channel-Tab `/videos` Cards Omit Duration & Engagement Counts
- On Facebook Page `/videos` tabs (`PagesCometChannelTabAllVideosCardImplPaginationQuery`), video card nodes expose `id`, `permalink_url`, `thumbnail_url`, `view_count`, and often omit `playable_duration_in_ms`, `progressive_url` (some items arrive via late merge or require opening the video), and engagement counts.
- `scripts/validate_output.py` emits a `WARN` (not `FAIL`) for `videos.duration` below `90%` while still requiring `media_urls` and `owner`.



