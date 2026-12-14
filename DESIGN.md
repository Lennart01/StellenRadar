---
name: StellenRadar
description: Self-hosted German job tracker — operator cockpit for triaging, scoring, and tracking applications.
colors:
  primary: "#0172ad"
  secondary: "#525f7a"
  page-bg: "#ffffff"
  text: "#373c44"
  text-strong: "#2d3138"
  muted: "#646b79"
  border: "rgb(231, 234, 239.5)"
  surface-section: "rgb(251, 251.5, 252.25)"
  score-high: "#1e8449"
  score-mid: "#f1c40f"
  score-low: "#c0392b"
  ghost: "#a5560a"
  stage-interested: "#2874a6"
  stage-applied: "#9b59b6"
  stage-interview: "#1e8449"
  stage-offer: "#186a3b"
  stage-rejected: "#c0392b"
  stage-withdrawn: "#626f70"
  dark-page-bg: "rgb(19, 22.5, 30.5)"
  dark-text: "#c2c7d0"
  dark-border: "#202632"
  dark-surface-section: "rgb(26, 30.5, 40.25)"
typography:
  body:
    fontFamily: "system-ui, 'Segoe UI', Roboto, Oxygen, Ubuntu, Cantarell, Helvetica, Arial, 'Helvetica Neue', sans-serif"
    fontSize: "100% base (~16px), Pico root font-size 106.25% on body"
    lineHeight: "1.5 (Pico default)"
  label:
    fontFamily: "system-ui, sans-serif"
    fontSize: "0.8rem"
    fontWeight: 400
  chip:
    fontFamily: "system-ui, sans-serif"
    fontSize: "0.75em"
    fontWeight: 400
rounded:
  sm: "0.25rem"
  chip: "0.4em"
  badge: "0.5em"
spacing:
  sm: "0.4rem"
  md: "0.75rem"
  lg: "1rem"
components:
  button-primary:
    backgroundColor: "{colors.primary}"
    textColor: "#ffffff"
    rounded: "{rounded.sm}"
    padding: "calc(0.75rem - 0.0625rem) calc(1rem - 0.0625rem)"
  button-primary-hover:
    backgroundColor: "{colors.primary}"
  input:
    backgroundColor: "{colors.page-bg}"
    textColor: "{colors.text}"
    rounded: "{rounded.sm}"
    padding: "0.75rem 1rem"
  input-focus:
    rounded: "{rounded.sm}"
  chip-source:
    textColor: "{colors.muted}"
    rounded: "{rounded.chip}"
    padding: "0.05em 0.4em"
  chip-ghost:
    backgroundColor: "{colors.ghost}"
    textColor: "#ffffff"
    rounded: "{rounded.badge}"
    padding: "0.1em 0.45em"
  badge-score-hi:
    backgroundColor: "{colors.score-high}"
    textColor: "#ffffff"
    rounded: "{rounded.badge}"
  badge-score-mid:
    backgroundColor: "{colors.score-mid}"
    textColor: "#111111"
    rounded: "{rounded.badge}"
  badge-score-lo:
    backgroundColor: "{colors.score-low}"
    textColor: "#ffffff"
    rounded: "{rounded.badge}"
  card-board:
    backgroundColor: "{colors.page-bg}"
    rounded: "{rounded.sm}"
    padding: "0.7rem 0.75rem"
---

# Design System: StellenRadar

## Overview

**Creative North Star: "The Instrument Panel"**

The UI is an operator's cockpit for a job hunt: a calm, precise instrument panel where data comes first and status colors are earned, rare, and always meaningful. Nothing is decorated for its own sake; every colored element on screen carries state — a fit score, a ghost suspicion, a pipeline stage, a source. The surrounding surface stays neutral so the status layer reads instantly.

Density is comfortable, not cramped: Pico's default rhythm with compact filter rows and a dense job table. The aesthetic is the honest engineering tool — system fonts, thin borders, flat fills, no shadows, no gradients. Dark mode is inherited from Pico's automatic scheme handling and must keep working without extra effort.

**Key Characteristics:**
- Flat, tonal surfaces; depth conveyed by 1px borders and sectioning backgrounds, never shadows.
- Status colors are the only saturated color on screen; primary blue is reserved for actions and links.
- System font stack; hierarchy comes from size and weight, not from typography choices.
- Every badge, chip, and pill has a fixed semantic: score, ghost, source, stage, blocked, hidden.

## Colors

A neutral slate-and-paper base with one primary blue and a strictly semantic status palette.

### Primary
- **Signal Blue** (#0172ad, Pico `--pico-primary-background`): links, primary buttons, focus rings, the assessment box's left accent. Actions and navigation only.

### Secondary
- **Slate** (#525f7a, Pico `--pico-secondary-background`): secondary/outline button strokes and reset controls. Used sparingly; most secondary affordances are plain outlines.

### Neutral
- **Paper** (#ffffff): page background.
- **Ink** (#373c44 body, #2d3138 headings): all text.
- **Muted** (#646b79): meta text, chips, empty states, unrated badges.
- **Hairline** (rgb(231, 234, 239.5), Pico `--pico-muted-border-color`): every border — cards, chips, table, inputs.
- **Section fill** (rgb(251, 251.5, 252.25)): Kanban column backgrounds and recessed areas.

### Status (semantic, fixed)
All fills pass WCAG AA (4.5:1) with white text at badge sizes; hues keep their semantic meaning.
- **Fit green** (#1e8449): score ≥ 75 badge; also the "interview" stage color.
- **Fit amber** (#f1c40f): score 50–74 badge, dark ink #111.
- **Fit red** (#c0392b): score < 50 badge; also "rejected" stage.
- **Ghost orange** (#a5560a): ghost badge and warn chips — listings suspected dead or churned. In dark mode warn chips use the lighter #e67e22 for AA contrast on dark cards.
- **Stage palette**: interested #2874a6, applied #9b59b6, interview #1e8449, offer #186a3b, rejected #c0392b, withdrawn #626f70.

### Named Rules
**The Status-Color Rule.** Saturated color appears only as state: scores, ghosts, stages. Navigation, buttons, and structure stay blue or neutral.
**The Dark-Scheme Rule.** Dark mode is Pico's automatic `prefers-color-scheme` handling; new components must inherit `--pico-*` tokens, never hardcode light-only values.

## Typography

**Body Font:** system-ui stack (Segoe UI, Roboto, Helvetica fallbacks)
**Display Font:** same stack — headings differentiate by size and weight only.

**Character:** The system stack is the point: the tool renders like native instrumentation on whatever OS the user runs, with zero webfont payload.

### Hierarchy
- **Page title (h1)**: Pico default (~2rem, weight 700, color #2d3138). One per page.
- **Section title (h2/h3)**: Pico defaults; board column headers drop to 0.95rem with capitalize.
- **Body**: 1rem base, line-height 1.5, color #373c44.
- **Meta / label**: 0.8rem muted — filter labels, card meta lines, timestamps.
- **Chip / badge**: 0.75–0.85em, weight 700 for scores, 400 elsewhere.

### Named Rules
**The One-Stack Rule.** No new font families are introduced; hierarchy is size, weight, and color, never typeface.

## Layout

Single-column Pico `.container` (max-width ~1120px, centered) for Jobs, Detail, Runs, Profile; full-bleed Pico `.container-fluid` for the Kanban board, which is a 6-column grid (`repeat(6, minmax(0, 1fr))`, 1rem gap) so columns shrink to fit any desktop; below 84rem a `minmax(12rem, 1fr)` floor makes the board scroll horizontally instead of crushing cards. Filter rows and batch bars are flex-wrap clusters with 0.75–1rem gaps and bottom-aligned labels. Density is task-driven: the job table is compact, the board is airy inside cards.

## Elevation & Depth

Flat by default, and flat on purpose. No shadows anywhere: depth comes from 1px hairline borders, the recessed section fill behind board columns, and 3px colored top/left borders on stage-coded elements. Pico's default card shadow is not used — `.board-card` explicitly sets `box-shadow: none` because Pico applies its multi-layer `--pico-card-box-shadow` to every `article`.

### Named Rules
**The Flat-By-Default Rule.** New surfaces get borders and background tint, not shadows.

## Shapes

Small, consistent radii: 0.25rem (Pico `--pico-border-radius`) for buttons, inputs, cards, and columns; 0.4–0.5em pills for chips, badges, and stage labels; 5rem search fields inherit Pico's rounded search input. Borders are 1px hairlines; stage-coded elements carry a 3px solid color border (top for columns, left for cards) as their shape signature.

## Components

### Buttons
- **Shape:** 0.25rem radius (Pico default), 1rem vertical padding.
- **Primary:** Signal Blue fill, white text; hover slightly darkens via Pico.
- **Outline / secondary:** transparent with border; used for "Run now"-style actions in context.
- **Disabled:** 0.5 opacity (Pico), e.g. "Assess all" when no LLM configured.

### Inputs / Fields
- **Style:** paper background, hairline border (#cfd5e2), 0.25rem radius, 0.75rem/1rem padding.
- **Focus:** Pico's focus ring in primary blue (outline-width 0.0625rem + glow).
- **Search:** pill-shaped (5rem radius) per Pico's search input.
- **Compact variant:** board-card selects shrink spacing to 0.25rem/0.5rem and 0.8rem text.

### Chips and Badges
- **Source chip:** outlined, muted text, 0.4em radius, 0.75em — which portal a posting came from.
- **Ghost badge:** solid orange, white text, 0.5em radius, `cursor: help` with reason tooltip.
- **Score badge:** 3.2em min-width, centered, weight 700; green/amber/red by band; unrated is a dashed muted outline.
- **Stage pill:** stage-colored fill, white text, 0.78em; also shown as board column 3px top border.
- **Warn chip:** orange outline, orange text — "no description" and similar caveats.

### Cards / Containers
- **Board card:** paper background, hairline border, 3px stage-colored left border, 0.25rem radius, 0.7rem/0.75rem padding, 0.85rem text; title clamped to 3 lines.
- **Board column:** section fill background, hairline border, 3px stage-colored top border, min-height 14rem, flex column with 0.6rem card gaps.

### Navigation
Top nav: brand wordmark left ("StellenRadar", links inherit color, no underline), page links right (Jobs / Board / Runs / Profile), Pico nav defaults, 0.5rem/1rem link spacing. Active-page treatment is Pico's default (no custom state).

### Signature: The Assessment Box
Detail-page LLM assessment sits behind a 3px primary-blue left border with 0.75rem padding — the one place the primary color decorates content rather than an action.

## Do's and Don'ts

### Do:
- **Do** reuse Pico `--pico-*` tokens for any new surface so dark mode keeps working.
- **Do** give every new colored element a fixed semantic (state), and every state a fixed color from the status palette.
- **Do** keep borders 1px hairline and radii in the 0.25rem / 0.4–0.5em system.
- **Do** keep the job table and filter rows compact; the board is the airy surface.

### Don't:
- **Don't** introduce shadows, gradients, or new font families.
- **Don't** use saturated color for decoration, emphasis, or branding — only for state.
- **Don't** hardcode light-only colors; inherit `--pico-*` so `prefers-color-scheme: dark` works.
- **Don't** add a second badge vocabulary for scores, ghosts, stages, or sources.