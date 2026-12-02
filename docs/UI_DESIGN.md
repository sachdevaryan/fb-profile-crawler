# UI Design Specification & Rationale

## Design Rationale

The dashboard is an internal archive and crawl-inspection tool, so the interface is designed around calm legibility rather than decorative chrome. A warm paper ground (`#F6F3EE`) paired with deep charcoal ink (`#1F1D1A`) and 1px hairline rules (`#DDD7CC`) reduces glare during long inspection sessions and lets the crawled copy, timestamps, and media speak for themselves. An automatic warm-charcoal dark mode (`#1A1917`) via `prefers-color-scheme` preserves the same quiet contrast without neon, navy, gradients, glass blur, or heavy drop shadows.

Colour is used with restraint: one muted terracotta accent (`#B5532F`) handles primary actions, active tabs, and keyboard focus rings, while status and counts rely on plain text, typographic markers, and tabular numerals. Desaturated amber (`#9A6B2F`) and muted crimson (`#A33B2E`) appear only for genuine warnings, gaps, or errors. Typography pairs a system editorial serif for page and profile titles with `system-ui` for controls and a monospace face for logs and IDs, with explicit Thai and emoji font fallbacks (`'Leelawadee UI', 'Noto Sans Thai', 'Segoe UI Emoji'`) so multilingual captions render cleanly offline without external CDNs.

Every state is reported honestly. Missing avatars fall back to a neutral square with initials, missing covers are omitted rather than drawn as blank banners, uncaptioned reels read *"No caption"* followed by their monospace ID, and uncrawled sections say *"Not crawled yet"* instead of `0`. Recorded gaps appear as a quiet bordered note titled **Known gaps** rather than a coloured alert banner.

---

## Design Tokens (Custom Properties)

All tokens live in a single `<style>` block inside `ui/static/index.html`:

### Palette (`:root` Light Default & `@media (prefers-color-scheme: dark)`)

| Token | Light (Default) | Dark (`prefers-color-scheme: dark`) | Role |
| :--- | :--- | :--- | :--- |
| `--bg` | `#F6F3EE` | `#1A1917` | Warm paper / charcoal page canvas |
| `--surface` | `#FCFBF8` | `#22201D` | Elevated reading surface (inputs, tables, modals) |
| `--surface-tint` | `#EFECE6` | `#2A2723` | Subtle hover tint & log panel background |
| `--ink` | `#1F1D1A` | `#EAE6DF` | Primary text |
| `--muted` | `#6B665E` | `#9E988E` | Secondary labels, timestamps, uncrawled states |
| `--rule` | `#DDD7CC` | `#36332E` | Consistent 1px hairline borders |
| `--accent` | `#B5532F` | `#C96A47` | Single terracotta accent (primary CTA, active underline, focus ring) |
| `--accent-ink` | `#FCFBF8` | `#1A1917` | Text on solid accent button |
| `--warn` | `#9A6B2F` | `#C79553` | Desaturated warning rule / text |
| `--error` | `#A33B2E` | `#C85A4D` | Desaturated error rule / text |

### Typography Scale (1 Title + 3 Text Sizes)

- **Font Stacks**:
  - `--font-serif`: `'Newsreader', 'Source Serif 4', 'Georgia', 'Times New Roman', 'Leelawadee UI', 'Noto Sans Thai', 'Segoe UI Emoji', serif`
  - `--font-sans`: `system-ui, -apple-system, 'Segoe UI', 'Leelawadee UI', 'Noto Sans Thai', 'Segoe UI Emoji', 'Apple Color Emoji', sans-serif`
  - `--font-mono`: `ui-monospace, 'Cascadia Mono', 'SFMono-Regular', Consolas, 'Leelawadee UI', monospace`
- **Scale**:
  - `--text-title`: `1.5rem` (`24px`, line-height `1.25`) — page & profile titles
  - `--text-body`: `0.9375rem` (`15px`, line-height `1.55`) — captions, prose, form inputs
  - `--text-sm`: `0.8125rem` (`13px`, line-height `1.45`) — table cells, nav tabs, metadata, buttons
  - `--text-xs`: `0.75rem` (`12px`, line-height `1.4`) — timestamps, column headers, monospace IDs

### Spacing & Radius (4/8px Grid)

- `--sp-1: 4px`, `--sp-2: 8px`, `--sp-3: 12px`, `--sp-4: 16px`, `--sp-6: 24px`, `--sp-8: 32px`
- `--radius: 4px` everywhere (never pills)
- `--transition: 120ms ease` (no transitions longer than `120ms`)

---

## Component Inventory

1. **Top Header & Plain-Text Tabs**: Typographic `FB` mark + serif title, plain-text tabs (*Launcher & Logs*, *Profiles & Stats*) with a `2px` `--accent` underline on the active tab, plus plain-text runner status, budget counter, and a ghost *Refresh* button.
2. **Launcher Form (Single-Column)**: Stacked field labels above controls (`urls.txt` loader, URL textarea with live count, section checkboxes in one row, max-items input, mode radio text options, resume / skip-media checkboxes, and a `Start Crawl` / `Stop (Flush)` / `Estimate` action row).
3. **Live Monospace Log Panel**: Warm tinted surface with a `Stall level` and `Stop reason` status strip above, underlined text-link level filters (`All`, `Info`, `Warn`, `Error`), search input, and monospace rows where `WARN`/`ERROR` use only a `2px` left rule.
4. **Profiles & Stats Layout**: Two-column layout (`260px` left sidebar of plain profile rows with name, handle, and one line of counts; main reading column capped at `960px` max-width) responsive down to `900px` with zero horizontal scroll.
5. **Quiet Summary & Fill-Rate Rules**: One summary line (*"N profiles, N posts, N reels and videos, N media files"*) replacing KPI cards, and per-section text figures paired with a `2px` horizontal rule replacing thick progress bars.
6. **Profile Header & Honest Empty States**: Initials in a neutral square when no avatar exists; cover omitted when absent; plain *"Known gaps"* bordered note; plain *"About"* definition list.
7. **Compact Items Table & Quiet Photo Grid + Lightbox**: Sticky-header table (`Date`, `Caption` 2-line clamp, tabular `Reactions` / `Comments` / `Shares`, `Open` text link) with underlined sort/filter text links; borderless square thumbnail grid for photos; plain lightbox modal with caption, counts, and native `<video controls>` for reels/videos.

