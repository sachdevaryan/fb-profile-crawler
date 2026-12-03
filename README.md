# Facebook Public-Profile Crawler

An asynchronous, checkpointed Facebook public-profile crawler built with **Playwright** (persistent Chrome), **Relay GraphQL + SSR HTML response interception**, **SQLite WAL** deduplication, incremental **JSONL/JSON** output, a **cookie-free `httpx` media downloader**, and a **localhost launcher & archive dashboard**.

Full technical write-up: [docs/REPORT.pdf](docs/REPORT.pdf).

---

## Architecture Overview

```mermaid
flowchart LR
    CLI["CLI / run_batch.ps1<br/>(urls.txt, --sections, --resume)"] --> RL["RateLimiter & Budget<br/>(SQLite daily_usage + Cooldown)"]
    RL --> RES["URL Resolver<br/>(Profile / Video -> Owner)"]
    RES --> CHROME["Playwright Chrome<br/>(.auth/chrome-profile)"]
    CHROME -->|"/api/graphql + SSR HTML"| COL["ResponseCollector<br/>(in-memory parse, no raw body saved)"]
    COL -->|"CollectedBatch (Pydantic)"| ENG["ScrollEngine & Section Crawlers<br/>(about, posts, reels, videos, photos)"]
    ENG -->|"1. append/merge"| JSONL["JSONL / JSON Files<br/>(posts, reels, videos, photos, about)"]
    ENG -->|"2. upsert/cursor"| DB["SQLite WAL CheckpointStore<br/>(profiles, sections, items, media, daily_usage)"]
    ENG -->|"on_batch_saved"| DL["MediaDownloader (httpx)<br/>(cookie-free, .part -> SHA256 -> rename)"]
    DL -->|"local_path + sha256"| JSONL
```

1. **Resolution (`crawler/resolver.py`)**: Normalizes vanity URLs, `profile.php?id=...`, and standalone `/reel/` / `/watch/` video links (resolving video links to the author's canonical profile).
2. **Passive Interception (`crawler/session.py`)**: Attaches `ResponseCollector` to Playwright Chrome (`channel="chrome"`, `headless=False`). GraphQL and SSR `<script>` responses are parsed immediately in-memory into typed Pydantic models (`Profile`, `AboutSection`, `Post`, `Video`, `Photo`, `PageInfo`); raw bodies, cookies, and tokens are discarded immediately.
3. **Humanized Scroll & Stall Recovery (`crawler/sections/engine.py`, `crawler/blockdetect.py`)**: `ScrollEngine` drives `about`, `posts`, `reels`, `videos`, and `photos` sequentially with log-normal scroll dwells, occasional upward back-scrolls, `StallDetector` recovery (`WAIT -> SCROLL_JIGGLE -> RELOAD -> RENAVIGATE -> STALL_ABORT`), and `END_OF_FEED` confirmation.
4. **Immediate Media Download (`crawler/downloader.py`)**: After each batch's metadata is written, `MediaDownloader` downloads assets via cookie-free `httpx` (`concurrency <= 3`, `tenacity` backoff) to `.part` files, verifies Content-Type/Content-Length and SHA256, and atomically renames into `output/<profile_id>/media/`.

---

## Results (8-Profile Full Crawl)

Across all 8 target profiles in `urls.txt` (`43.13 GB` total output on disk, `0` SQLite ↔ JSONL mismatches, `0` duplicate posts/reels):

| Profile ID | Name | Followers | Posts | Reels | Videos | Photos | About | Media Saved |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `100046911284829` | Johnny Valentine | 8M | 339 | 4,560 | 2,499 | 8,064 | 7 | 21,671 |
| `100093503027184` | Alexander Nazarov Film Archive | 945K | 342 | 350 | 350 | 24 | 5 | 3,886 |
| `61594721986494` | Sophia’s World | 439K | 154 | 143 | 153 | 13 | 4 | 1,739 |
| `61595241673260` | Alexander Blake | 53K | 78 | 56 | 57 | 23 | 7 | 689 |
| `61595419017309` | VĖLIA LABS | 901K | 37 | 36 | 36 | 1 | 3 | 412 |
| `61596767847159` | จ๋อเว้ยเห้ย | 38K | 36 | 33 | 32 | 4 | 4 | 371 |
| `61596822062123` | Grand Nova Spring | 452K | 20 | 20 | 20 | 1 | 3 | 228 |
| `61596937344919` | Tiny Trouble | 88K | 16 | 15 | 15 | 3 | 5 | 181 |
| **Total** | **8 profiles** | — | **1,022** | **5,213** | **3,162** | **8,133** | **38** | **29,177** |

- **Verification**: `88` `pytest` tests (`0` skipped), `32/32` mutations killed (`scripts/mutation_check.py`), `scripts/check_consistency.py` **PASS** across all 8 profiles, `scripts/check_media.py` **PASS** across all 29,177 media files (`11` failed downloads, `0` expired, `0` pending), and `scripts/check_repo_safety.py` **PASS**.
- **Note on large profiles**: `100046911284829` reached `max_scrolls_per_section: 400` (`CAP`) after capturing 4,560 reels, 2,499 videos, and 8,064 photos; `100093503027184` reached `CAP` on `posts` at 342 items and `END_OF_FEED` on all other sections.

---

## Setup

### 1. Python Environment (Python 3.11+)
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chrome
```

Optional (recommended for `ffprobe` codec/duration checks and DASH video muxing):
```powershell
winget install Gyan.FFmpeg
```

### 2. Persistent Chrome Login
Sign into a Facebook session once inside `.auth/chrome-profile` (ignored by git):
```powershell
.\.venv\Scripts\python.exe scripts/login.py
```

### 3. Git Safety Hook & Offline Verification
Install the `pre-push` safety hook and run the offline verification suite (`pytest`, `mutation_check`, `crosscheck_samples`, `check_repo_safety`, `validate_output`, `check_consistency`, `check_media`):
```powershell
.\.venv\Scripts\python.exe scripts/install_hooks.py
.\.venv\Scripts\python.exe scripts/verify_all.py
```

---

## Usage

### Single Profile Crawl
```powershell
.\.venv\Scripts\python.exe -m crawler.main --url "https://www.facebook.com/TinyTrouble3/" --sections all --resume
```

Useful flags:
- `--sections`: `all` (default) or comma-separated subset of `about,posts,reels,videos,photos`
- `--max-items N`: Cap items per scrollable section (section stops with `CAP`, resumable later with `--resume`)
- `--resume`: Skip `END_OF_FEED` sections and fast-forward incomplete (`CAP`/`INTERRUPTED`/`STALL_ABORT`) sections
- `--repair`: Re-run only `reels` for a profile to backfill missing engagement counts without duplicates
- `--repair-media`: Re-crawl only sections with `expired` (`403`/`410`) media URLs and retry downloading those assets
- `--skip-media`: Crawl metadata only without downloading images/videos
- `--allow-fast`: Override the 120s minimum inter-profile cooldown safety floor (prints a warning)

### Sequential Batch Crawl (`urls.txt`)
Preview wall-time and daily action budget first:
```powershell
.\.venv\Scripts\python.exe scripts/estimate_runtime.py --urls-file urls.txt --max-items 200
```

Run the sequential PowerShell batch runner (pre-flight estimate -> `crawler.main --resume` -> `validate_output` -> `check_consistency` -> `check_media`):
```powershell
.\scripts\run_batch.ps1
```

Single-profile dry run via `run_batch.ps1`:
```powershell
.\scripts\run_batch.ps1 -DryRunUrl "https://www.facebook.com/TinyTrouble3/" -MaxItems 10 -Sections "all"
```

### Localhost Dashboard UI (`127.0.0.1`)
Launch the interactive crawler launcher, live log viewer, and stats/media explorer:
```powershell
.\.venv\Scripts\python.exe -m ui.server
```

### Validation & Integrity Tools
```powershell
.\.venv\Scripts\python.exe scripts/validate_output.py output/
.\.venv\Scripts\python.exe scripts/check_consistency.py output/
.\.venv\Scripts\python.exe scripts/check_media.py output/
```

---

## Output Layout

Each crawled profile writes under `output/<profile_id>/`:
```text
output/
├── checkpoints.sqlite          # SQLite WAL state (profiles, sections, items, media, daily_usage)
├── _batch_summary.json         # Batch-level completion, circuit-breaker, and budget status
└── <profile_id>/
    ├── profile.json            # Header metadata (name, bio, category, follower/friend counts, about)
    ├── about.json              # Deduplicated About sections across visited sub-tabs
    ├── posts.jsonl / .json     # Timeline posts (text, media, reaction breakdown, reshares)
    ├── reels.jsonl / .json     # Reels (progressive HD/SD URL, quality, duration, play_count, counts)
    ├── videos.jsonl / .json    # Videos tab items
    ├── photos.jsonl / .json    # Photos grid items
    ├── summary.json            # Counts, count_fill_rate, media_counts, stop_reasons, gaps
    ├── screenshots/landing.png
    └── media/{profile,posts,reels,videos,photos}/
```

---

## Design Decisions

Key architectural decisions (full records in [docs/DECISIONS.md](docs/DECISIONS.md)):
- **GraphQL + SSR interception over DOM scraping**: Captures exact Relay schemas (`Story`, `Video`, `Photo`, `AboutSection`) and cursors cleanly, discarding raw responses immediately in `ResponseCollector`.
- **JSONL-first write order + SQLite WAL**: New items append to `.jsonl` with per-item flush *before* SQLite `upsert_item`, guaranteeing 1:1 SQLite ↔ JSONL consistency (`scripts/check_consistency.py`) even on `Ctrl+C` (`exit 130`).
- **Fast-forward resume over cursor replay**: Re-opening sections in Chrome and scrolling past SQLite-seen IDs avoids stale Relay cursor tokens and preserves browser session continuity.
- **Immediate cookie-free `.part` media downloads**: Prevents `fbcdn.net` signed-URL expiry during long scrolls, strips all cookies (`httpx.Cookies()`), and atomically renames `.part` files only after byte-length and SHA256 verification.
- **Explicit missing-field semantics**: Absent engagement counts or `dash_only` streams store `null` + an explicit reason (`counts_missing_reason="not_in_response"`, `media_missing_reason="dash_only"`), never silent zeros.

---

## Anti-Detection & Rate Limiting

- **Persistent real Chrome**: Runs `channel="chrome"`, `headless=False`, fixed `1366x850` viewport, and persistent `.auth/chrome-profile` (never headless Chromium).
- **Humanized pacing (`config.yaml`)**: Log-normal scroll dwells (`3.0–12.0s`), randomized wheel distances (`420–980px`) with `14%` upward back-scrolls (`80–240px`), `2–5s` section pauses, and `180–360s` inter-profile cooldowns (with a hard `<120s` startup guard unless `--allow-fast` is passed).
- **Persisted rate & daily caps**: `TokenBucketRateLimiter` enforces `max_actions_per_minute: 18` and persists `daily_action_budget: 5000` in SQLite `daily_usage` across restarts.
- **Block detection & circuit breaker**: `check_page_state` detects `/login`, `/checkpoint/`, `/recover/`, captcha/suspended text, and GraphQL error codes, flushing checkpoints immediately. Two consecutive blocked profiles trip the batch circuit breaker and halt remaining URLs cleanly.

---

## Resume & Repair Mechanism

- **Section states**: Only `END_OF_FEED` marks a section finished (`skipped_done=True` on `--resume`). `CAP`, `INTERRUPTED`, and `STALL_ABORT` remain resumable.
- **Late-chunk merging**: Deferred feedback chunks (`FBReelsFeedbackBar_feedback`) and refreshed URLs merge into existing SQLite + `.jsonl`/`.json` records by ID with zero duplicates.
- **Targeted repairs**: `--repair` re-runs only `reels` to backfill missing counts; `--repair-media` re-crawls only sections with `expired` (`403`/`410`) media rows.

---

## Scaling

To scale beyond a single workstation (`urls.txt` of 8 profiles across all 5 sections fits within a single-account daily budget of `5,000` actions with `180–360s` inter-profile cooldowns):
1. **Horizontal sharding**: Partition target URLs across multiple isolated workers, each bound to its own `.auth/` session profile, residential proxy, and SQLite/PostgreSQL checkpoint partition.
2. **Queue & object storage**: Replace `urls.txt` / `run_batch.ps1` with a job queue (Redis/SQS) dispatching single-profile tasks and stream `media/` directly to S3/GCS keyed by `{profile_id}/{item_id}` + SHA256 dedup.
3. **Observability**: Aggregate per-run `summary.json` and `_batch_summary.json` metrics (`count_fill_rate`, `media_counts.expired`, `circuit_breaker_tripped`) to auto-quarantine accounts hitting checkpoints.

---

## Known Limitations

Documented in full in [docs/KNOWN_LIMITATIONS.md](docs/KNOWN_LIMITATIONS.md):
- **Partial reel engagement counts**: Facebook intermittently omits deferred `FBReelsFeedbackBar_feedback` chunks on some reel nodes; stored as `null` + `counts_missing_reason="not_in_response"`, warned `<90%` by `validate_output.py`, and backfillable via `--repair`.
- **String-only reel play counts & no per-reaction breakdown**: Reels expose `play_count_reduced` (`"182K"` → `play_count_approx`) and aggregate reaction counts only.
- **Channel-tab `/videos` cards & `/photos` grids**: `PagesCometChannelTabAllVideosCardImplPaginationQuery` omits `playable_duration_in_ms` (warned `<90%` by `validate_output.py`), and photo grids omit `created_at` (`null`).
- **DASH-only videos without `ffmpeg`**: When Facebook serves separate video/audio DASH tracks with no progressive MP4 URL and `ffmpeg` is absent from `PATH`, items record `media_missing_reason="dash_only"` instead of saving broken files.
