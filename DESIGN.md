---
name: Paneboard
description: Calm, translucent Operate-mode developer command center with 6-mode adaptive theming, deterministic repository color identity, and a live orbital session map.
colors:
  bg-canvas: "#080b12"
  bg-elevated: "#0e1320"
  surface-glass: "rgba(255,255,255,.055)"
  surface-glass-strong: "rgba(255,255,255,.095)"
  border-subtle: "rgba(255,255,255,.12)"
  border-strong: "rgba(255,255,255,.22)"
  text-primary: "#f0f3fa"
  text-muted: "#adb6cc"
  text-faint: "#8994ad"
  accent-primary: "#82a2ff"
  accent-ink: "#071029"
  semantic-mint: "#5eead4"
  semantic-amber: "#ffbe73"
  semantic-rose: "#ff8599"
  semantic-violet: "#c8a8ff"
  repo-0: "#88b2ff"
  repo-1: "#4fe3c8"
  repo-2: "#ffb86b"
  repo-3: "#ff88a6"
  repo-4: "#c69cff"
  repo-5: "#6ee787"
  repo-6: "#56ccf2"
  repo-7: "#f48fb1"
  repo-8: "#f5d565"
  repo-9: "#ff9671"
typography:
  timer:
    fontFamily: "\"Manrope\", -apple-system, BlinkMacSystemFont, \"Segoe UI\", Roboto, \"Helvetica Neue\", sans-serif"
    fontSize: "46px"
    fontWeight: 800
    lineHeight: 1
    letterSpacing: "-0.04em"
    fontFeature: "tnum"
  greeting:
    fontFamily: "\"Manrope\", -apple-system, BlinkMacSystemFont, \"Segoe UI\", Roboto, \"Helvetica Neue\", sans-serif"
    fontSize: "26px"
    fontWeight: 800
    lineHeight: 1.15
    letterSpacing: "-0.03em"
  kpi:
    fontFamily: "\"Manrope\", -apple-system, BlinkMacSystemFont, \"Segoe UI\", Roboto, \"Helvetica Neue\", sans-serif"
    fontSize: "22px"
    fontWeight: 800
    lineHeight: 1.1
    letterSpacing: "-0.03em"
    fontFeature: "tnum"
  page-title:
    fontFamily: "\"Manrope\", -apple-system, BlinkMacSystemFont, \"Segoe UI\", Roboto, \"Helvetica Neue\", sans-serif"
    fontSize: "20px"
    fontWeight: 700
    lineHeight: 1.25
    letterSpacing: "-0.02em"
  card-title:
    fontFamily: "\"Manrope\", -apple-system, BlinkMacSystemFont, \"Segoe UI\", Roboto, \"Helvetica Neue\", sans-serif"
    fontSize: "15px"
    fontWeight: 700
    lineHeight: 1.35
    letterSpacing: "-0.01em"
  body:
    fontFamily: "\"Manrope\", -apple-system, BlinkMacSystemFont, \"Segoe UI\", Roboto, \"Helvetica Neue\", sans-serif"
    fontSize: "15px"
    fontWeight: 400
    lineHeight: 1.5
  control:
    fontFamily: "\"Manrope\", -apple-system, BlinkMacSystemFont, \"Segoe UI\", Roboto, \"Helvetica Neue\", sans-serif"
    fontSize: "13px"
    fontWeight: 700
    lineHeight: 1.4
  label-micro:
    fontFamily: "\"Manrope\", -apple-system, BlinkMacSystemFont, \"Segoe UI\", Roboto, \"Helvetica Neue\", sans-serif"
    fontSize: "11.5px"
    fontWeight: 800
    lineHeight: 1.3
    letterSpacing: "0.08em"
  mono:
    fontFamily: "\"JetBrains Mono\", \"Cascadia Mono\", \"SF Mono\", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
    fontSize: "12.5px"
    fontWeight: 400
    lineHeight: 1.45
rounded:
  xs: "6px"
  sm: "10px"
  md: "12px"
  lg: "16px"
  xl: "18px"
  card: "20px"
  pill: "99px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "12px"
  base: "16px"
  lg: "20px"
  xl: "28px"
components:
  button-default:
    backgroundColor: "{colors.surface-glass-strong}"
    textColor: "{colors.text-primary}"
    typography: "{typography.control}"
    rounded: "{rounded.md}"
    padding: "9px 15px"
  button-primary:
    backgroundColor: "{colors.accent-primary}"
    textColor: "{colors.accent-ink}"
    typography: "{typography.control}"
    rounded: "{rounded.md}"
    padding: "9px 15px"
  button-danger:
    backgroundColor: "{colors.surface-glass-strong}"
    textColor: "{colors.semantic-rose}"
    typography: "{typography.control}"
    rounded: "{rounded.md}"
    padding: "9px 15px"
  card:
    backgroundColor: "{colors.surface-glass}"
    textColor: "{colors.text-primary}"
    rounded: "{rounded.card}"
    padding: "20px"
  kpi-chip:
    backgroundColor: "{colors.surface-glass}"
    textColor: "{colors.text-primary}"
    rounded: "{rounded.xl}"
    padding: "14px 18px"
  nav-item:
    textColor: "{colors.text-muted}"
    typography: "{typography.control}"
    rounded: "{rounded.md}"
    padding: "9px 10px"
  nav-item-active:
    backgroundColor: "{colors.surface-glass-strong}"
    textColor: "{colors.text-primary}"
    typography: "{typography.control}"
    rounded: "{rounded.md}"
    padding: "9px 10px"
  input:
    backgroundColor: "{colors.surface-glass}"
    textColor: "{colors.text-primary}"
    rounded: "{rounded.md}"
    padding: "9px 12px"
  dialog:
    backgroundColor: "{colors.bg-elevated}"
    textColor: "{colors.text-primary}"
    rounded: "{rounded.card}"
    padding: "22px"
---

# Design System: Paneboard

All tokens, components, and constraints below are documented directly from `paneboard/static/index.html` and verified by the static test suite (`tests/test_static_and_config.py`, `tests/test_sessions_ui_static.py`, `tests/test_insights_ui_static.py`, `tests/test_terminals_ui_static.py`, `tests/test_team_ui_static.py`, `tests/test_budget_ui_static.py`, `tests/test_mcp_ui_static.py`, `tests/test_live.py`).

## Overview

**Creative North Star: "The Calm Observatory"**

Paneboard is an **Operate-mode** developer command center designed for sustained, multi-hour engineering sessions. Its visual direction pairs restrained, translucent glass cards floating over a subtle ambient backdrop with crisp, high-contrast semantic indicators so active tasks, blocked sessions, and delivery stages stand out immediately without visual noise.

Following Operate-mode discipline, familiarity is treated as a feature: standard sidebar-plus-topbar navigation, predictable pill tabs, native `<dialog>` forms, tabular numerals, and flat, fast-scrolling dense cards let the interface disappear into the user's work. Visual ambition is concentrated where spatial clarity earns it—most notably the **Live Universe** canvas, where repository planets, orbital progress halos, and orbiting agent nodes turn multi-session status into an instant visual scan.

**Key Characteristics:**
- **Restrained multi-shade theming:** 5 concrete WCAG AA-verified themes (`dark`, `dusk`, `midnight`, `light`, `sand`) plus live OS-tracking `auto` mode, synchronized across app chrome and the Live canvas.
- **One geometric sans + one technical mono:** `Manrope` carries all UI hierarchy at fixed pixel sizes; `JetBrains Mono` carries SHAs, paths, terminal buffers, and Live telemetry.
- **Deterministic repository identity:** Every repo maps via FNV-1a hash to one of 10 theme-adaptive slots (`--rp0`–`--rp9`), keeping repo color consistent across Live planets, Outcomes, Repo Insights, Worktrees, and Team cards.
- **Performance-conscious layering:** Frosted glass (`backdrop-filter`) is reserved for primary shell and top-level cards; dense data feeds and terminal panels rely on flat tonal layering and `content-visibility: auto`.

## Colors

Paneboard's color system is strictly token-driven via `:root[data-theme="..."]` CSS custom properties. Frontmatter lists the default **Night (`dark`)** theme; all five concrete shades and `auto` mode are normative and tested across `paneboard/static/index.html`, `docs/storyboard/index.html`, and `docs/demo/index.html`.

### Theme Modes & Auto Resolution

| Mode key | UI Label | Subtitle | `color-scheme` | Resolution |
| --- | --- | --- | --- | --- |
| `auto` | Auto | Matches OS (`OS · Night` / `OS · Day`) | OS-dependent | Live `matchMedia('(prefers-color-scheme: dark)')` listener resolves to `dark` or `light` |
| `dark` | Night *(default)* | Deep navy glass | `dark` | Concrete `:root[data-theme="dark"]` |
| `dusk` | Dusk | Warm twilight | `dark` | Concrete `:root[data-theme="dusk"]` |
| `midnight` | Midnight | OLED high contrast | `dark` | Concrete `:root[data-theme="midnight"]` |
| `light` | Day | Crisp daylight | `light` | Concrete `:root[data-theme="light"]` |
| `sand` | Sand | Warm low-glare | `light` | Concrete `:root[data-theme="sand"]` |

`applyTheme()` writes both `document.documentElement.dataset.theme` (the resolved concrete shade) and `document.documentElement.dataset.themeMode` (the user's selected mode, including `auto`), updates the topbar theme cycler button, and triggers an immediate redraw when `#lvCanvas` is mounted.

### Core Surface, Text & Semantic Tokens (All 5 Concrete Themes)

| Token | Role | `dark` (Night) | `dusk` (Dusk) | `midnight` (Midnight) | `light` (Day) | `sand` (Sand) |
| --- | --- | --- | --- | --- | --- | --- |
| `--bg` | Primary canvas backdrop | `#080b12` | `#12101c` | `#030408` | `#eef2f9` | `#f5f1e8` |
| `--bg2` | Secondary solid surface (dialogs, inputs, terminals, popovers, dense sub-cards) | `#0e1320` | `#1b1729` | `#090c14` | `#e3e9f4` | `#ebe4d6` |
| `--glass` | Primary translucent card / sidebar / input fill | `rgba(255,255,255,.055)` | `rgba(255,245,255,.06)` | `rgba(255,255,255,.05)` | `rgba(255,255,255,.72)` | `rgba(255,252,246,.74)` |
| `--glass-2` | Elevated translucent fill (active nav, buttons, hover states) | `rgba(255,255,255,.095)` | `rgba(255,245,255,.105)` | `rgba(255,255,255,.095)` | `rgba(255,255,255,.94)` | `rgba(255,252,246,.94)` |
| `--line` | Default 1px structural border & dividers | `rgba(255,255,255,.12)` | `rgba(235,220,255,.13)` | `rgba(255,255,255,.14)` | `rgba(20,30,60,.14)` | `rgba(58,45,30,.14)` |
| `--line-2` | Emphasized border (hover, dialogs, checkboxes, switches) | `rgba(255,255,255,.22)` | `rgba(235,220,255,.24)` | `rgba(255,255,255,.26)` | `rgba(20,30,60,.26)` | `rgba(58,45,30,.26)` |
| `--text` | Primary readable ink | `#f0f3fa` | `#f3effa` | `#f7f9ff` | `#13192b` | `#231f1a` |
| `--muted` | Secondary metadata, inactive nav, subtitles | `#adb6cc` | `#beb4d4` | `#b5bfd4` | `#3f4866` | `#544b40` |
| `--faint` | Tertiary labels, uppercase headers, placeholders, completed strike-through | `#8994ad` | `#a499c2` | `#8f9bb3` | `#535d7d` | `#675d50` |
| `--accent` | Primary action, active selection, focus ring, in-dev/Jira indicator | `#82a2ff` | `#b794ff` | `#82a8ff` | `#314fd0` | `#a64121` |
| `--accent-ink` | High-contrast text/icon ink placed on `--accent` (and checked `.cb`) | `#071029` | `#160c2e` | `#040b1f` | `#ffffff` | `#fffdf9` |
| `--mint` | Success, shipped to prod, running, on track, clean-pushed, online | `#5eead4` | `#6be5cf` | `#5ef0d8` | `#086e62` | `#126b5e` |
| `--amber` | Warning, waiting/pending, unpushed, unmerged, budget caution, away | `#ffbe73` | `#ffc078` | `#ffc275` | `#944d04` | `#8a4b05` |
| `--rose` | Error, urgent, overdue, dirty worktree, danger, dropped, kill switch | `#ff8599` | `#ff8aa3` | `#ff859b` | `#b8233c` | `#b0283d` |
| `--violet` | Focus/deep work, `agy` CLI badge, in-review/override, view-only, tokens | `#c8a8ff` | `#d9b6ff` | `#ccaaff` | `#6239b5` | `#5f3e9e` |
| `--blob1` | Ambient radial glow (top-left, `12% 8%`) | `rgba(130,162,255,.22)` | `rgba(183,148,255,.21)` | `rgba(130,168,255,.15)` | `rgba(49,79,208,.15)` | `rgba(166,65,33,.13)` |
| `--blob2` | Ambient radial glow (bottom, `60% 100%`) | `rgba(94,234,212,.13)` | `rgba(255,192,120,.12)` | `rgba(94,240,216,.09)` | `rgba(8,110,98,.11)` | `rgba(18,107,94,.11)` |
| `--blob3` | Ambient radial glow (top-right, `88% 18%`) | `rgba(200,168,255,.15)` | `rgba(255,138,163,.13)` | `rgba(204,170,255,.10)` | `rgba(98,57,181,.11)` | `rgba(95,62,158,.10)` |

### Deterministic 10-Color Repo Palette (`--rp0`–`--rp9`)

Repositories and projects receive a stable color slot across every view without manual configuration:
1. `rpColorKey(raw)` normalizes slashes, strips worktree segments (`_wt`, `.worktrees`, `worktrees` resolve to their parent repo name), lowercases the leaf basename, and maps empty/`unknown`/`none`/`(no repo)` values to muted fallback.
2. `rpColorSlot(raw)` computes an unsigned 32-bit FNV-1a hash (`offset 2166136261`, `prime 16777619`) modulo `10`, assigning `.rp-0` through `.rp-9` (or `.rp-muted` when `-1`).
3. `.rp-tag` renders a `7px` leading dot (`6px` on `.rp-sm`), `13%` `color-mix` tinted background, and `42%` `color-mix` border using `--rc: var(--rpN)`.

| Slot | Class | Dark-family (`dark`, `dusk`, `midnight`) | Light-family (`light`, `sand`) |
| --- | --- | --- | --- |
| `--rp0` | `.rp-0` | `#88b2ff` (Sky Blue) | `#2649c7` (Cobalt) |
| `--rp1` | `.rp-1` | `#4fe3c8` (Seafoam Mint) | `#0a6b5f` (Deep Teal) |
| `--rp2` | `.rp-2` | `#ffb86b` (Warm Apricot) | `#994c00` (Burnt Amber) |
| `--rp3` | `.rp-3` | `#ff88a6` (Coral Rose) | `#b52246` (Crimson) |
| `--rp4` | `.rp-4` | `#c69cff` (Soft Lavender) | `#6536b5` (Royal Violet) |
| `--rp5` | `.rp-5` | `#6ee787` (Spring Green) | `#16702d` (Forest Green) |
| `--rp6` | `.rp-6` | `#56ccf2` (Ice Cyan) | `#09678f` (Ocean Slate) |
| `--rp7` | `.rp-7` | `#f48fb1` (Blush Pink) | `#a12268` (Mulberry) |
| `--rp8` | `.rp-8` | `#f5d565` (Sunlit Gold) | `#7d5b00` (Ochre) |
| `--rp9` | `.rp-9` | `#ff9671` (Tangerine) | `#9c3610` (Terracotta) |

### Live Universe Canvas Theme Palette (`.lv` & `LV_THEMES`)

The Live view maintains both scoped CSS custom properties (`.lv` `--lv-*`) for its stats bar, sidebar, inline reply box, and planet cards, and a mirrored JavaScript `LV_THEMES` table for HTML5 2D `<canvas>` drawing.

| Canvas / Live Token | `dark` (Night) | `dusk` (Dusk) | `midnight` (Midnight) | `light` (Day) | `sand` (Sand) |
| --- | --- | --- | --- | --- | --- |
| `--lv-bg` gradient | `#1d1230 → #070a14` | `#2a183b → #0e0b18` | `#0d1224 → #020306` | `#ffffff → #e2e9f6` | `#fdfaf3 → #e8dfd0` |
| `col.working` | `#4fd8ff` | `#6be5cf` | `#5ef0d8` | `#0369a1` | `#0f6688` |
| `col.needs_you` | `#ff5d6c` | `#ff7e98` | `#ff758c` | `#c81e3b` | `#b5243b` |
| `col.unfinished` | `#ffbe4d` | `#ffc078` | `#ffc275` | `#b45309` | `#9a4a04` |
| `col.dormant` | `#8a95b5` | `#a095be` | `#8f9bb8` | `#4b5675` | `#5a5044` |
| `term` / `termShell` | `#5eead4` / `#7aa7c7` | `#b794ff` / `#9698cc` | `#82a8ff` / `#8aa6cc` | `#0a6b5f` / `#3e5a80` | `#126b5e` / `#5c5346` |
| `tok` (Tokens / min) | `#f08bff` | `#e3a3ff` | `#e69eff` | `#7c3aed` | `#6b3fa0` |
| `ring` (`ringA`) | `#6f86c9` (`0.11`) | `#9679cf` (`0.13`) | `#5b73b5` (`0.12`) | `#3b55a8` (`0.15`) | `#8c6d46` (`0.16`) |
| `star` (`starA`) | `#cfd8ff` (`0.25`) | `#e5d7ff` (`0.25`) | `#dbe4ff` (`0.24`) | `#4a62a8` (`0.20`) | `#8c6d46` (`0.20`) |
| `pillBg` / `nodePillBg` | `rgba(7,10,20,0.88/0.86)` | `rgba(14,11,24,0.88/0.86)` | `rgba(3,4,8,0.92/0.90)` | `rgba(255,255,255,0.93/0.92)` | `rgba(255,252,246,0.94/0.93)` |
| `title` / `nodeText` | `#f4f7ff` / `#eef3ff` | `#f5f0ff` / `#f5f0ff` | `#ffffff` / `#ffffff` | `#13192b` / `#13192b` | `#231f1a` / `#231f1a` |
| `coreHole` (idle hub) | `#0b1020` | `#151024` | `#04060c` | `#eef2f9` | `#f5f1e8` |
| `repoPal` | `LV_REPO_PAL` (`--rp0`–`--rp9` dark) | `LV_REPO_PAL` | `LV_REPO_PAL` | `LV_REPO_PAL_LIGHT` (`--rp0`–`--rp9` light) | `LV_REPO_PAL_LIGHT` |

### Named Color Rules

- **The Token-Only Rule.** Every CSS component rule must derive colors from `:root` theme variables (`var(--...)`) or `color-mix(in srgb, var(--...) N%, transparent)`—never hard-coded hex values—so all 5 themes stay automatic and WCAG-compliant.
- **The Symbol-Plus-Color Rule.** Semantic states (terminal statuses, session resolutions, owner queue states, budget levels, toolbox risks) always combine color with text and/or a geometric symbol (`▶`, `◇`, `◆`, `■`, `▲`, `✓`, `●`, `○`, `◎`) or distinct border style (`dashed`, `2px`).
- **The Restrained Accent Rule.** `--accent` is reserved for primary actions, current navigation/tab selection, keyboard focus rings, and semantic `in_dev`/Jira states—never decorative fills on inactive surfaces.

## Typography

**UI Sans (`--ui`):** `"Manrope", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", sans-serif` — Loaded at weights `400, 500, 600, 700, 800` via Google Fonts with immediate system-font fallback when offline. Tight negative tracking on display numerals and headings gives dense metrics clean structure without needing a display font.

**Technical Mono (`--mono`):** `"JetBrains Mono", "Cascadia Mono", "SF Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace` — Loaded at weights `400, 600`. Used for terminal output, VT100 screens, commit SHAs, branch names, Jira keys, config snippets, keyboard shortcut hints, repo analyzer paths, Brain vault paths/counts, and Live numeric counters/telemetry (while `.lv` prose uses `--ui`).

### Hierarchy

Paneboard uses a fixed Operate-mode pixel scale (no `clamp()` fluid typography) with `font-variant-numeric: tabular-nums` on every live counter, timer, and metric cell.

| Role | Size | Weight | Line Height | Tracking / Treatment | Usage |
| --- | --- | --- | --- | --- | --- |
| Focus Timer | `46px` (`40px` `<=640px`) | `800` | `1` | `-0.04em`, `tabular-nums` | `.timer` countdown readout |
| Greeting H1 | `26px` (`22px` `<=640px`) | `800` | `1.15` | `-0.03em` | `.hello h1` topbar greeting |
| KPI / Stat Value | `22px` / `20px` / `18px` | `800` | `1.1`–`1.15` | `-0.03em`, `tabular-nums` | `.chip b`, `.ins-kpi b`, `.imp-kpi b`, `.ra-kpi b`, `.tmi-kpi b`, `.lv-stats b` |
| Page Title H2 | `20px` | `700`–`800` | `1.25` | `-0.02em` | `.page-h h2`, `.tmi-head-t h2` |
| Brand Mark | `19px` | `800` | `1.2` | `-0.02em` | `.brand` sidebar wordmark |
| Dialog Title | `18px` | `700`–`800` | `1.25` | default | `dialog h2`, `.tm-modal h2` |
| Card Title H2 | `15px` | `700` | `1.35` | `-0.01em` | `.card h2`, `.tb-card h3` |
| Body Copy | `15px` | `400` | `1.5` | `-webkit-font-smoothing: antialiased` | `body` baseline, `.oc-prob` (`14.5px`), `.ss-text` (`14px`) |
| Controls & Table Cells | `13px` | `600`–`700` | `1.4`–`1.5` | default | `.btn`, `.tabs button`, `table.tbl`, `.tm-out` (`13px/1.5 var(--mono)`) |
| Metadata & Tags | `12px`–`12.5px` | `600`–`700` | `1.35`–`1.45` | default | `.small`, `.field`, `.rp-tag`, `.oc-pill`, `.tm-chip`, `.mc-snip` |
| Uppercase Micro-Label | `11px`–`11.5px` | `700`–`800` | `1.3` | `0.06em`–`0.11em`, uppercase | `.side-sec h2`, `.nav-grp>summary`, `.tbl th`, `.badge`, `.pill` |

**Minimum Size Floor:** All standard UI views—including Live DOM labels (`.lv-stats span`, `.lv-zhint`, `.lv-side h3/dt`, `.lv-pct`, `.lv-ask-h`)—enforce `font-size >= 11px` (checked by static tests across Outcomes, Wave 7, Team, Brain, MCP, Terminals, and `<=899px` mobile bottom nav). Only compact canvas-drawn radar sub-labels render down to `8.5px–10.5px` monospace.

## Layout

### Application Shell & Primary Grid

- **Shell (`.app`):** Two-column CSS grid `grid-template-columns: var(--sbw) minmax(0, 1fr)` with `--sbw: 248px` and `min-height: 100vh`.
- **Sidebar (`.sidebar`):** `position: sticky; top: 0; height: 100vh; padding: 20px 14px; gap: 14px; overflow-y: auto`.
- **Main Content (`.main`):** `padding: 22px 28px 40px; min-width: 0`. Topbar (`.topbar`) wraps cleanly (`gap: 14px; margin-bottom: 22px`).
- **12-Column Card Grid (`.grid`):** `grid-template-columns: repeat(12, minmax(0, 1fr)); gap: 16px`. Cards default to `grid-column: span 4` with explicit spans `.s5`, `.s6`, `.s7`, `.s8`, `.s12`.
- **Auto-Fit Strips & Card Grids:**
  - Home/Insights KPI strip (`.chips`): `repeat(auto-fit, minmax(210px, 1fr))`, `gap: 16px`.
  - Projects (`.cards`): `repeat(auto-fill, minmax(250px, 1fr))`, `gap: 16px`.
  - Agent grid (`.tm-grid`): `repeat(auto-fill, minmax(240px, 1fr))`, `gap: 10px`.
  - Split terminals (`.tm-panes-2`, `.tm-panes-4`): `repeat(2, minmax(0, 1fr))`, `gap: 12px`.
  - Live Universe (`.lv-main`): `minmax(0, 1fr) 310px` (canvas stage `height: 66vh; min-height: 440px` beside scrollable attention/detail sidebar).
  - Toolbox / MCP (`.tb-list`), Leadership categories (`.imp-cats`), and Team cards (`.tmi-cards`): `minmax(min(100%, 340px), 1fr)` to `minmax(min(100%, 440px), 1fr)` so narrow viewports never overflow horizontally.

### Responsive Breakpoints

| Breakpoint | Structural Behavior |
| --- | --- |
| `<= 1180px` | `.card`, `.s5`, `.s7`, `.s8` reflow to `span 6`; `.s12` and `.wide` remain `span 12`. |
| `<= 900px` | `.lv-main` stacks Live canvas above `.lv-side` (`1fr`). |
| `<= 899px` | `.app` collapses to 1 column; `.sidebar` docks to viewport bottom (`position: fixed; bottom: 0`) with `env(safe-area-inset-bottom)` safe-area padding, hiding `.brand`, `.side-sec`, `.user`, and `.nav-grp>summary`. `.nav` scrolls horizontally with a right-edge fade mask (`mask-image: linear-gradient(to right, #000 calc(100% - 36px), transparent)`), `68px` nav items, `11px` labels, and `padding: 9px 2px 5px` so badges sit clear of icon/text. `.main` adds bottom clearance (`padding: 16px 16px 96px`). Split terminal grids collapse to 1 column. |
| `<= 640px` | `.grid` tightens to `gap: 12px`; all cards span `12`; `.chips` and card grids stack to `1fr`; `.hello h1` steps to `22px`; `.timer` steps to `40px`; `.search kbd` hides; `.w4-glance` 3-column mobile terminal glance bar appears; `table.tbl` hides `thead` and converts each row into stacked `data-l` labeled blocks. |
| `<= 560px` | Settings `.th-grid` shifts from 3 columns to 2 columns (stacking cleanly on narrow phones; `.br-kpis` stacks 3 → 1 column at `<= 480px`). |

### Virtualization & Spacing Rhythm

Base spacing steps follow `4px`, `8px`, `10px`, `12px`, `14px`, `16px`, `20px`, `28px`. Long scrollable collections (`.mw-list`, `.ins-cv`, `.ss-rows`, `.oc-list`, `.orq-list`, `.tb-list`, `.tmi-cards`) apply `content-visibility: auto` with `contain-intrinsic-size: auto 600px`–`900px` to keep layout and paint fast.

## Elevation & Depth

Paneboard combines a **translucent glass shell** for primary structure with **flat tonal layering** for high-density data surfaces.

- **Ambient Backdrop (`body::before`):** Fixed full-viewport canvas combining three soft radial glows (`--blob1` `600x400`, `--blob3` `520x420`, `--blob2` `640x460` fading to transparent at `70%`) over a `160deg` gradient from `--bg` to `--bg2`.
- **Glass Surfaces:** `.sidebar` (`backdrop-filter: blur(22px)`), primary `.card` and `.chip` (`backdrop-filter: blur(18px)`), `.lv-zoom` (`blur(8px)`), and `dialog::backdrop` (`rgba(0,0,0,.55)` + `blur(3px)`).
- **Tonal Layering (No Blur):** Nested sub-panels, terminal panes, dense feeds, and dialogs step cleanly between `--glass`, `--glass-2`, and solid `--bg2` separated by `1px solid var(--line)` or `var(--line-2)`.

### Shadow Vocabulary

| Theme | `--shadow` Value | Usage |
| --- | --- | --- |
| `dark` (Night) | `0 10px 40px rgba(0,0,0,.38)` | `.card`, `.notif`, `dialog`, `.tm-modal` |
| `dusk` (Dusk) | `0 10px 40px rgba(8,4,18,.44)` | `.card`, `.notif`, `dialog`, `.tm-modal` |
| `midnight` (Midnight) | `0 12px 44px rgba(0,0,0,.62)` | `.card`, `.notif`, `dialog`, `.tm-modal` |
| `light` (Day) | `0 10px 30px rgba(40,55,100,.12)` | `.card`, `.notif`, `dialog`, `.tm-modal` |
| `sand` (Sand) | `0 10px 30px rgba(60,46,28,.11)` | `.card`, `.notif`, `dialog`, `.tm-modal` |

### Named Elevation Rule

- **The No-Blur-on-Dense-Cards Rule.** Never add `backdrop-filter`, CSS `animation`, or `transition` inside dense data-list blocks (Sessions Outcomes, Usage & Token Efficiency, Wave 7 Leadership Wins / ORQ, Team & TPM Insights, Brain / Knowledge Vault, and Terminals). Static tests enforce this to prevent GPU compositing jank across dozens of cards.

## Shapes

- **Corner Radius Scale:**
  - `20px` (`--radius`): Primary `.card` containers and native `<dialog>` sheets.
  - `18px`: `.chip` KPI cards and `.lv` Live universe stage wrapper.
  - `16px`: `.notif` popover, `.oi-card`, `.ins-kpi`, `.ins-p`, `.oc-card`, `.orq-item`, `.ss-turn`, `.tm-modal`.
  - `14px`: `.user` profile card, `.search input`, `.ev` calendar event, `.toast`, `.imp-roi`, `.imp-cat`, `.ra-panel`.
  - `13px`: `.ibtn` square topbar icon buttons (`40x40`).
  - `12px`: `.nav a`, `.btn`, `.row`, form controls (`input`, `select`, `textarea`), `.th-card`, `.tm-card`, `.tm-pane`, `.tm-out`.
  - `10px`–`6px`: `.logo` (`10px`), `.oc-commit` (`10px`), `.tmi-task` (`10px`), `:focus-visible` (`8px`), `.imp-sha` (`7px`), compact tags (`6px`).
  - `99px` / `999px`: `.badge`, `.pill`, `.rp-tag`, `.tabs button`, `.presets button`, `.swt` switch, `.bar` progress track, `.offchip`; `50%` for `.av` avatars and `.dot` / `.pres` status dots.
- **Border Grammar:**
  - `1px solid var(--line)` for resting containers; `var(--line-2)` on hover, focus-adjacent controls, and dialogs.
  - `border-left: 3px solid var(--c)` status rails on Outcomes cards (`.oc-card`), Owner Review Queue items (`.orq-item`), Calendar events (`.ev.imp`, `.ev.focus`, `.ev.meeting`, `.ev.task`), Toolbox warnings (`.tb-warn`), and Live sidebar items (`.lv-item`).
  - `border-top: 3px solid var(--c)` category rails on Leadership Wins category cards (`.imp-cat`).
  - `border-style: dashed` exclusively for disabled buttons, manual Override badges (`.oc-ov-badge`), moderate risk badges (`.tb-risk.moderate`), missing launch-group items, and not-detected MCP client chips.

## Components

### 1. Sidebar & Grouped Navigation
*Calm, persistent wayfinding that groups 16 routes (15 visible by default, plus opt-in Terminals) without overwhelming the left rail.*
- **Anatomy:** `.brand` (`32x32` `.logo` gradient from `--accent` to `--mint` + `19px/800` title) → `.nav` split into `.nav-sec` (**Core Command**: Home, Live, Terminals when enabled, Sessions, Tasks, Insights), collapsible `<details class="nav-grp" data-nav="tools">` (**Workspace & Tools**: My work, Open items, Favourites, MCP, Projects, Calendar, Toolbox, Team), and `.nav-foot` (**Settings**, **Help & features**) → `.side-sec` (**Pinned** projects) → `.user` card (`Local workspace`).
- **States:** Default `var(--muted)`; hover `background: var(--glass); color: var(--text)`; active `[aria-current="page"]` uses `background: var(--glass-2); color: var(--text); box-shadow: inset 0 0 0 1px var(--line)` with `--accent` icon stroke. Numeric `.badge` (`99px` pill, `--accent` fill, `--accent-ink` text) aligns right on desktop and floats above icon on `<=899px` bottom dock.

### 2. Stat Cards & KPI Strips
*High-contrast scannable counters with tabular numerals and subtle semantic accents.*
- **Variants:**
  - `.chip`: Horizontal flex card (`14px 18px` padding, `18px` radius, `--glass` fill, `blur(18px)`) with `38x38` `.ico` tinted `color-mix(in srgb, var(--c) 18%, transparent)`, `22px` bold value, and `12px` muted label.
  - Compact metric cards (`.ins-kpi`, `.imp-kpi`, `.ra-kpi`, `.tmi-kpi`, `.tmi-m`): Flat `--glass` or `--bg2` background, `1px solid var(--line)`, `12px`–`16px` radius, `16px`–`22px` `tabular-nums` value optionally colored via `--c`, plus optional delta/sub-label.
  - `.w4-glance`: Mobile-only (`<=640px`) 3-column terminal status bar (`Running`, `Waiting`, `Error`) highlighting `warn` (`--amber`) or `err` (`--rose`).

### 3. Buttons, Tabs & Form Controls
*One consistent interactive vocabulary across every route.*
- **Buttons (`.btn`):** `9px 15px` padding (`6px 11px` for `.sm`, `6px 8px` for `.ib`), `12px` radius, `13px/700`. Default uses `--glass-2` + `--line` (hover `--line-2`); `.primary` uses `--accent` + `--accent-ink`; `.danger` uses `--rose` text.
- **Unified Disabled State:** `.btn:disabled`, `.btn[aria-disabled="true"]`, and `button:disabled` share `opacity: .6; cursor: not-allowed; border-style: dashed; color: var(--muted)` with hover border changes suppressed—keeping `>= 3:1` legibility in dark and light themes.
- **Segmented Tabs (`.tabs button`) & Presets (`.presets button`):** `99px` pill buttons toggling `aria-pressed="true"` (`--glass-2`, `--accent` border and text for tabs; `--accent` fill + `--accent-ink` for focus presets).
- **Inputs & Selects:** Unified styling across `select`, `input[type=text|date|number]`, `.field input[type=search|email|password]`, and `.field textarea` (`padding: 9px 12px; border-radius: 12px; background: var(--glass); border: 1px solid var(--line)`). `select option, select optgroup` explicitly set `background: var(--bg2); color: var(--text)` for native OS dark-mode dropdown legibility. Focus applies `border-color: var(--accent)` and `:focus-visible` `2px solid var(--accent); outline-offset: 2px`.
- **Checkboxes (`.cb`) & Switches (`.swt`):** Custom `20x20` (`7px` radius) checkbox fills `--mint` with an `--accent-ink` rotated checkmark; `44x26` pill switch slides an `18px` knob (`200ms` transition, disabled under reduced motion) to `--accent` when `aria-checked="true"`.

### 4. Pills, Status Badges & Deterministic Repo Tags
*Compact metadata tokens that pair color with unambiguous text or glyphs.*
- **Priority / Generic Pills (`.pill`):** `3px 9px`, `99px` radius, `11.5px/800`, `17%` `color-mix` fill over `--c` (`urgent` → `--rose`, `high` → `--amber`, `normal` → `--muted`).
- **Terminal & Resolution Chips (`.tm-chip`, `.oc-pill`, `.imp-stage`, `.orq-stage`):** Tinted `12%`–`16%` background with `1px` `--c` border and leading Unicode glyph (`▶ Running`, `◇ Idle`, `◆ Waiting for input`, `■ Exited`, `▲ Error`, `◎ view-only`, `✓ Done in prod`, `● Done in dev`).
- **Repo Tags (`.rp-tag.rp-0`–`.rp-9`):** Leading circular dot + repo basename colored deterministically from the 10-slot theme-adaptive palette.
- **Risk Badges (`.tb-risk`):** Combine color and border geometry (`safe`: solid `--mint`; `moderate`: dashed `--amber`; `invasive`: `2px` solid `--rose`).

### 5. Data Tables, Gauges & Structured Cards
*Dense analytical displays that stay readable on desktop and stack cleanly on mobile.*
- **Tables (`.tblwrap` / `table.tbl`):** `13px` body, `11.5px` uppercase `--faint` column headers (`scope="col"`), `1px solid var(--line)` row dividers, `--glass` row hover. Below `640px`, `thead` is visually hidden and each `td[data-l]` renders its column header inline via `::before`.
- **Meters & Progress Bars:** `.bar` (`7px` track) and `.gauge` (`12px` track, `role="meter"`, `aria-valuetext`, semantic bands `.g` `--mint` / `.a` `--amber` / `.r` `--rose`) with accompanying `Show as table` `<details>` disclosures on charts.
- **Structured Feeds (`.oc-card`, `.orq-item`, `.tmi-card`):** Left semantic rail (`3px`), top metadata chip row (source badge, `.rp-tag`, monospace branch, relative timestamp, right-aligned status pill), primary problem/title block, copyable monospace SHA chips (`.oc-commit`, `.imp-sha`), and footer action bar separated by `1px solid var(--line)`.

### 6. Signature Component: Live Universe Canvas, Project Buckets & Orbital Progress Halos
*Spatial radar turning multi-repo AI activity and connected terminals into an immediate glance.*
- **Filter Telemetry Bar (`.lv-stats`):** Interactive status filter buttons (`aria-pressed`) for `Working`, `Needs you`, `Unfinished`, `Dormant`, `Terminals`, and `Muted`, paired with tabular-mono rate readouts (`Calls / min`, `Tokens / min`, `Files touched`) separated by `.lv-sep`.
- **Project Bucket Bar (`.lv-buckets`) & Grouped Planet Strip (`.lv-bgrp`):** Appears automatically when active projects have linked repos (`S.projects[i].repos`). Renders pill toggles (`.lv-bucket`, `99px` radius, leading `8px` project color dot + repo/session count + average `%`) for `All projects`, each matching project, and `Unassigned`, plus a right-aligned `.lv-bucket-link` (`+ Assign repos` → `#/projects`). Selecting a bucket filters canvas, sidebar, and cards; bottom planet cards group inside `.lv-bgrp` containers tinted `35%` by `--bc`.
- **2D Orbital Canvas (`#lvCanvas`):**
  - DPR-scaled canvas (`role="img"` with accessible text mirror in `.lv-side`, `touch-action: pan-y` at 1x, Pointer Events drag-to-pan with `pointercancel`/`lostpointercapture`/`blur` cleanup) showing 140 subtle parallax background stars and 6 concentric guide ellipses.
  - **Project Bucket Constellations:** When `All projects` is active and buckets exist, planets cluster spatially into project-tinted orbital constellation halos with proportional sector radii and clickable project header pills; classic single-ring layout stays active when no repos are linked.
  - **Repository Planets & Orbital Progress Halos:** Up to 12 repos positioned on orbital rings, each colored via `lvRepoCol()` (`LV_REPO_PAL` / `LV_REPO_PAL_LIGHT`). Busy hubs pulse gently; idle hubs show a `coreHole` ring center. Each non-local repo planet renders a circular progress track (`r = 18.5 * scale`) with a rounded clockwise stroke starting at `-90°` (`-Math.PI/2`) encoding the average completion `%` across that repo's sessions.
  - **Orbiting Nodes:** Sessions render as circles (active sessions show connector lines, flowing dots when `working`, and animated radial rays proportional to `subagents`); managed/wrapped/external terminals render as outlined squares (`11x11`).
  - **Collision-Free Screen-Space Labels:** Pass 2 draws rounded pill labels (`pillBg` / `nodePillBg`) for buckets, hubs, and nodes using 2D bounding-box collision avoidance (`placeBox` / `hitsRect`), inline planet progress bars, zoom-level detail thresholds (`far < 0.8`, `detail >= 1.35`, `deep >= 1.85`), and leader lines when offset.
  - **Controls:** Top-right `.lv-zoom` (`−`, percentage reset, `+`; zoom `55%`–`320%`), wheel-to-zoom, drag-to-pan, double-click planet to focus, and bottom `.lv-cards` planet strip with progress bars and `×` mute buttons.
- **Attention & Inline Reply Sidebar (`.lv-side`):** Neutral `1px solid var(--lv-line2)` border by default, shifting to `var(--lv-side-line)` only when `.has-needs` is set (`Needs you > 0`). Lists `Needs you`, `Unfinished`, `Working`, and `Connected terminals`, surfaces extracted questions in `.lv-ask`, provides one-click suggestion/Yes/No/Go-do-it `.lv-qchip` buttons, embeds inline reply textareas (`.lv-in`) with full `:focus-visible` outlines, and offers 1-click project bucket assignment on planet detail panels.

### 7. Settings 2-Column Layout & Brain / Knowledge Vault Card
*Balanced two-column configuration surface pairing local controls with live read-only status.*
- **2-Column Grid (`.set-grid`):** `repeat(auto-fit, minmax(min(100%, 300px), 1fr))` with `22px` gap used across general Settings (`#hSet`) and the **Brain / Knowledge Vault (Obsidian / RAG)** card (`#hBrain`).
- **Brain Vault Anatomy (`.br-*`, token-only, zero blur/animation):**
  - *Left column (`.set-col`):* Monospace path input (`.br-mono`), 2-column `.br-row2` for optional Display label + Vault type (`Obsidian vault`, `Markdown RAG folder`, `Custom`), primary `Save & Scan` + `Rescan` + `Disconnect` actions, and `.br-priv` local-storage disclosure (`paneboard-brain.local.json`).
  - *Right column (`.br-panel`):* Unconfigured/error dashed or `--rose` `.br-empty` state; when connected, displays vault heading + `.br-badge` (`.obs` `--violet`, `.md` `--mint`, `.warn` `--amber`), monospace `.br-path`, 3-column `.br-kpis` strip (`Notes`, `Folders`, `Indexed size`, stacking to 1 column at `<=480px`), clickable `.br-tags` `#tag` filter pills, `.br-sform` inline search bar, and scrollable `.br-list` / `.br-hit` cards for search matches (with secret-redacted snippets) and recent notes.

### 8. Modals, Confirmation Gates & Notifications
*Progressive inline actions first; native `<dialog>` and strict alertdialogs when focus isolation is required.*
- **Standard Modals (`<dialog>`):** Native top-layer `#taskDlg`, `#memDlg`, `#projDlg`, `#calDlg`, `#tbDlg` (`width: min(440px, calc(100vw - 28px))`, `padding: 22px`, `20px` radius, `--bg2` fill, `1px solid var(--line-2)`). Validation errors render in `.ferr` (`role="alert"`, `--rose`).
- **High-Risk Terminal Confirmation Gate (`.tm-ov` / `.tm-modal`):** Built exclusively via DOM `createElement` + `textContent` (zero `innerHTML`). Sets `role="alertdialog"`, `aria-modal="true"`, `aria-labelledby`, and `aria-describedby`. Focuses **Cancel** by default, traps `Tab` cycling, denies on `Escape`, and for `severity: "high"` disables **Send anyway** until the user types the exact session ID into `#tmCfSid` (`autocomplete="off"`, `spellcheck="false"`).
- **Toasts & Offline Pill:** `.toast` (`role="status"`, `aria-live="polite"`, inverted `--text` bg / `--bg` ink, optional `Undo` button) and `.offchip` (`--amber` border on `--bg2`) when running offline from disk.

## Do's and Don'ts

### Accessibility & WCAG AA Standards
- Maintain **WCAG 2.1 AA (`>= 4.5:1`)** across all 5 concrete themes (`light`, `dark`, `dusk`, `midnight`, `sand`) for all 8 foreground/semantic tokens (`--text`, `--muted`, `--faint`, `--accent`, `--mint`, `--amber`, `--rose`, `--violet`) against both `--bg` and `--bg2`, and for `--accent-ink` against `--accent`.
- Preserve `2px solid var(--accent); outline-offset: 2px` on `:focus-visible` for all interactive elements, inputs, selects, and textareas; never remove outlines on focus.
- Respect `@media (prefers-reduced-motion: reduce)` globally (`transition: none!important; animation: none!important`) and halt Live canvas motion via `lvStill()`.
- Keep interactive touch/click controls comfortable (minimum `36px` height on filter pills/sub-tabs, `40px` on topbar buttons and mobile card actions, `48px` on theme picker cards).

### Static-Test Guardrails
Any UI change to `paneboard/static/index.html` (or synced theme CSS in `docs/storyboard/index.html` and `docs/demo/index.html`) must keep these automated invariants green:
1. **Zero inline event handlers:** No `on*=` attributes (`onclick=`, `onerror=`, etc.) anywhere in HTML markup or generated strings; use delegated `data-act` / `data-tm` / `data-lv` / `data-mcp` / `data-w4` / `data-ra` listeners.
2. **Single valid inline `<script>`:** `index.html` keeps one `<script>` block that passes `node --check`, and preserves pure-helper marker comments (`/*RP-PURE-START*/`, `/*PR-PURE-START*/`, `/*SSPURE*/`, `/*OCPURE*/`, `/*ORQ-PURE-START*/`, `/*IMP-PURE-START*/`, `/*TEAM-PURE-START*/`, `/*BUD-START*/`, `/*W4-PURE-START*/`, `/*TM-STRIP-START*/`, `/*TM-SCR-START*/`, `/*TM-W3-START*/`, `/*TM-EXT-START*/`) extracted by Node unit tests.
3. **Zero raw hex / zero blur / zero animation in guarded CSS sections:**
   - Sessions Outcomes CSS block (`/* sessions: outcomes tracker` to `@media (max-width:1180px)`): no `backdrop-filter`, no raw `#hex`, `font-size >= 11px`, must keep `content-visibility:auto` and `contain-intrinsic-size`.
   - Usage & Token Efficiency CSS block: no `backdrop-filter`, no `animation`, no `transition`, must keep `content-visibility:auto` and `contain-intrinsic-size`, and exactly two `.card.s12.ins-cv` wrappers.
   - Wave 7 CSS block (`/* wave 7:` to `</style>`): no `backdrop-filter`, no raw `#hex`, `font-size >= 11px`.
   - Team & TPM Insights CSS block: no `backdrop-filter`, no `transition`, no `animation`, no raw `#hex`, `font-size >= 11px`, must keep `content-visibility:auto` and `contain-intrinsic-size`.
   - Terminals CSS (`.tm-*`): no `transition`, no `animation`, no raw `#hex` or opaque `rgb()` (only `rgba(...)` scrim allowed), `font-size >= 11px` (`font:` shorthand `>= 12px`).
   - MCP CSS (`.mc-*`): no `transition`, no `animation`, `font-size >= 11px`.
4. **Theme parity & `<select option>` styling:** All 5 concrete themes must define all 20 required properties (`--bg`, `--bg2`, `--glass`, `--glass-2`, `--line`, `--line-2`, `--text`, `--muted`, `--faint`, `--accent`, `--accent-ink`, `--mint`, `--amber`, `--rose`, `--violet`, `--shadow`, `--blob1`, `--blob2`, `--blob3`, `color-scheme`), keep `select option` themed with `background: var(--bg2); color: var(--text)`, and keep all 6 `.th-dot.th-*` swatches.
5. **Exact route, icon, and Insights ordering invariants:** Every route in `ROUTES` must have a unique icon key in `ICON`; `NAV_CORE` must remain `['home','live','terminals','sessions','tasks','insights']` and `NAV_FOOT` `['settings','help']`; Insights sections must render in order (`raSection`, `impSection`, charts/chips, `budSection`, `usageSection`, `insSection`, `agySection`, `repoSection`, `tokSection`); visible markup must contain zero user-facing `Dock` strings.
6. **XSS & safe rendering:** Escape every dynamic/server string through `esc()`, never use `alert()`/`confirm()`/`prompt()`/`eval()`/`document.write`/`insertAdjacentHTML`, and keep terminal output (`tmDrawScr`), confirmation modals (`tmConfirmOpen`), and toast messages on `textContent` / `createTextNode`.

### Do:
- **Do** use CSS custom properties (`var(--bg2)`, `var(--glass)`, `var(--accent)`, `var(--rp0)`–`--rp9`) and `color-mix(in srgb, ...)` for every color so all 5 themes adapt automatically.
- **Do** pair every semantic color indicator with explicit text, an ARIA label, or a geometric Unicode glyph (`▶`, `◆`, `✓`, `▲`).
- **Do** use `font-variant-numeric: tabular-nums` on every counter, timer, percentage, and metric card.
- **Do** wrap long dynamic text with `min-width: 0` and `overflow-wrap: anywhere`, and apply `content-visibility: auto` to multi-item feeds.
- **Do** keep transitions brief (`150ms`–`250ms`) on interactive shell controls only, conveying state change rather than choreography.

### Don't:
- **Don't** hard-code `#hex` colors inside component CSS rules or drop contrast below `4.5:1` in any of the 5 concrete themes.
- **Don't** add `backdrop-filter`, `animation`, or `transition` to dense feed cards (Outcomes, Usage/Token Efficiency, Wave 7, Team Insights, Brain Vault, Terminals, MCP).
- **Don't** introduce inline `on*=` HTML event handlers, native `alert()`/`confirm()`/`prompt()` dialogs, or `innerHTML` inside terminal output or confirmation modals.
- **Don't** introduce display fonts, fluid `clamp()` heading scales, or sub-`11px` UI copy outside the Live canvas radar labels.
- **Don't** default-focus destructive or confirm buttons in safety modals, or offer bypass/override controls for hard-blocked terminal commands.
