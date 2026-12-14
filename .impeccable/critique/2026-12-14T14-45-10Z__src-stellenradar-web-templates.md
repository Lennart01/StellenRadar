---
target: src/stellenradar/web/templates
total_score: 22
max_score: 40
na_heuristics: 
p0_count: 0
p1_count: 3
target_identity: "file:/Users/lkrauch/privat/bewerbung/StellenRadar/src/stellenradar/web/templates"
timestamp: 2026-12-14T14-45-10Z
slug: src-stellenradar-web-templates
closed: true
---
# Design Critique: StellenRadar Web UI

Target: src/stellenradar/web/templates/ (+ static/app.css), live at http://127.0.0.1:8010
Method: dual-agent (A: AssessmentA · B: AssessmentB) + parent verification

## Design Health Score

| # | Heuristic | Score | Key Issue |
|---|-----------|-------|-----------|
| 1 | Visibility of System Status | 2 | Runs never live-updates; re-assess leaves badge/box stale; disabled Assess gives no reason |
| 2 | Match System / Real World | 2 | Right German vocabulary, but Runs leaks k=v dumps and repr(exc); raw UTC timestamps |
| 3 | User Control and Freedom | 3 | Reversible stage/hide/notes; concurrent run refused politely; no undo toast, no batch cancel |
| 4 | Consistency and Standards | 2 | Board auto-submits vs detail needs button; role=grid misused; no nav active state |
| 5 | Error Prevention | 3 | Stage select-constrained, profile YAML validated, CV capped |
| 6 | Recognition vs Recall | 2 | Score bands, ghost threshold, ↻ never explained; ghost reasons tooltip-only |
| 7 | Flexibility and Efficiency | 2 | No saved views, bulk moves, drag-and-drop, shortcuts; Runs needs manual reload |
| 8 | Aesthetic and Minimalist Design | 3 | Strong discipline; 10-control filter bar and Runs dump pull it down |
| 9 | Error Recovery | 2 | Profile form returns intact; failures land as bare repr(exc); 404 job has no nav |
| 10 | Help and Documentation | 1 | No help, no glossary, no metric explanations |
| Total | | 22/40 | Acceptable |

## Design Specificity Verdict

LLM: status layer genuinely authored (score badges, ghost badges, source chips, stage pills, assessment box); chrome (nav, Runs, Profile textarea) is stock Pico — cockpit metaphor evaporates in diagnostic surfaces.
Detector: 16 findings, all one advisory rule design-system-color; 15 are rgb(0,0,0) default-text false positives, 1 is Pico focus-glow token. Zero real findings — templates carry no off-system color drift; app.css is unscanned.
Overlays: not run (browser overlay path unavailable); claims verified via screenshot + computed-style probes.

## Priority Issues

- P1 Board grid overflows container: main_class "-fluid" is not Pico's ".container-fluid"; board scrollWidth 1900 vs clientWidth 1325, 6th column clipped at 1365px viewport. Fix: use .container-fluid. Command: /impeccable layout
- P1 Status badges fail WCAG AA: hi/interview 2.10:1, ghost 2.85:1, offer 2.87:1, interested 3.15:1, withdrawn 3.48:1, lo/rejected 3.82:1 (white text, 12-14px); only mid 11.4:1 and applied 4.67:1 pass. Base badge dark-mode pair refuted as readable (11.8:1). Fix: darken fills or dark ink on light tint. Command: /impeccable colorize
- P1 Empty states are dead ends: jobs conflates no-data vs filtered; board six identical "No jobs"; runs points nowhere near its Run now button. Command: /impeccable clarify
- P2 UI never explains its metrics: 75/50 bands, ghost >=50, repost glyph; ghost reasons tooltip-only. Command: /impeccable clarify
- P2 .meta specified (0.8rem muted) but only defined under .board-card; stray .meta renders 20px body. Command: /impeccable polish
- P3 Runs page is a developer console: k=v stats, repr(exc), raw UTC, no auto-refresh. Command: /impeccable harden

## Persona Red Flags

Alex: no shortcuts, no bulk moves, no drag-and-drop; Runs no live progress; hand-built pagination query strings.
Sam: 6/8 badge colors fail AA; ghost reasons tooltip-only; role=grid without aria counts; no aria-live on HTMX swaps; unlabeled progress; href="#" pagination.
Riley: 404 job = lone <p> with no nav; empty DB + unconfigured LLM = silent disabled button; batch not cancellable; board unpaginated.

## Minor Observations

Inline styles violate token discipline; "blocked:" reuses .source-chip (third meaning); .hidden-job opacity 0.45; profile draft readonly without apply; C3/C4 fixed in letter (residuals: narrow assess target, no batch cancel); live.js script tag is injected plumbing, not repo source.

## Questions to Consider

1. Why does the Runs page render k=v dumps and repr(exc) no operator can parse?
2. Would a keyboard command bar be more honest to the Instrument Panel than six click-only columns?
3. Is a dashboard that needs a tooltip to explain its core metric actually a cockpit?
