---
target: src/stellenradar/web/templates
total_score: 27
max_score: 40
na_heuristics: 
p0_count: 0
p1_count: 0
target_identity: "file:/Users/lkrauch/privat/bewerbung/StellenRadar/src/stellenradar/web/templates"
timestamp: 2026-12-14T14-59-53Z
slug: src-stellenradar-web-templates
closed: true
---
# Design Critique Re-Run: StellenRadar Web UI (post-fix)

Target: src/stellenradar/web/templates/ (+ static/app.css), live at http://127.0.0.1:8010
Method: dual-agent (A: RecritA, B: RecritB) + parent detector run and computed probes

## Fix-pass verification
All three previous P1s hold (15/15 checks): container-fluid + minmax(0,1fr) board fits at 1365px; badge fills AA 4.66-6.63:1; dark base badge 8.93:1; warn-chip dark 6.03:1; empty states differentiated. No regressions.

## Design Health Score
| # | Heuristic | Score | Key Issue |
|---|-----------|-------|-----------|
| 1 | Visibility of System Status | 3 | Runs never updates after Run now; circular self-link |
| 2 | Match System / Real World | 3 | Raw ISO timestamps; bare repost glyph |
| 3 | User Control and Freedom | 3 | Reversible; no undo on stage, no run cancel |
| 4 | Consistency and Standards | 2 | role=grid misuse; no scope; inline styles; DESIGN.md contradicts CSS |
| 5 | Error Prevention | 3 | Server clamps/validates; no confirms |
| 6 | Recognition vs Recall | 2 | Bands/ghost/glyph unexplained; disabled buttons silent |
| 7 | Flexibility and Efficiency | 3 | Filters/sort/pagination/batch; no bulk/shortcuts |
| 8 | Aesthetic and Minimalist Design | 3 | Board cards inherit Pico article shadow (Flat-By-Default violation) |
| 9 | Error Recovery | 3 | 404 bare unstyled p; profile errors one missed line |
| 10 | Help and Documentation | 2 | No legend/help; ghost reasons tooltip-only |
| Total | | 27/40 | Acceptable (was 22/40) |

## Design Specificity Verdict
Authored for this product (ghost badge, stage palette, Anschreiben, CV-draft); Instrument Panel honored. Detector: 17 findings = 16 design-system-color advisories (false positives) + 1 real dark-glow warning: Pico --pico-card-box-shadow lands on every article/board-card (computed 7-layer rgba(7,9,12,...) in dark). Overlays not run; computed probes substituted.

## Priority Issues
- P2 DESIGN.md + design.json drift: document pre-fix palette and old grid; regen from app.css. Command: /impeccable document
- P2 Runs has no live status after Run now; poll while active, drop circular link. Command: /impeccable harden
- P2 Table/a11y: role=grid on static tables, no scope=col, no aria-live on HTMX swaps, ghost reasons title-only, file input unnamed. Command: /impeccable audit
- P2 Disabled LLM buttons give no reason on Jobs/Detail (Profile does). Command: /impeccable clarify
- P3 Shadow leak on board cards; "Nothing interview yet" grammar; bare 404 p; board-empty dark 4.41:1; raw ISO; index title suffix. Command: /impeccable polish

## Persona Red Flags
Alex: stage auto-submit no undo; no bulk moves; Runs manual reload; hand-built pagination query.
Sam: role=grid; no scope; no aria-live; hidden-job opacity 0.45; board-empty dark 4.41:1.
Riley: bare 404 p; profile error one line; full-board re-render per move; fragile checkbox pattern.

## Questions to Consider
1. Is the board's triple stage encoding earning its saturation?
2. Half-German surface: bug or identity?
3. Why does the most status-critical page need a manual reload?
