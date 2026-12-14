---
target: src/stellenradar/web/templates
total_score: 25
max_score: 40
na_heuristics: 
p0_count: 0
p1_count: 1
target_identity: "file:/Users/lkrauch/privat/bewerbung/StellenRadar/src/stellenradar/web/templates"
timestamp: 2026-12-14T15-19-48Z
slug: src-stellenradar-web-templates
---
# Design Critique #3: StellenRadar Web UI (post-P2-fix)

Target: src/stellenradar/web/templates/ (+ static/app.css), live at http://127.0.0.1:8010
Method: dual-agent (A: Crit3A, B: Crit3B) + parent detector run and computed probes

## Fix-pass verification
All 14 P2 checks hold (docs match CSS, runs polling machinery, a11y semantics, disabled-button reasons, board-card shadow none). No regressions. One new defect introduced by the fix pass (P1 below).

## Design Health Score
| # | Heuristic | Score | Key Issue |
|---|-----------|-------|-----------|
| 1 | Visibility of System Status | 2 | Run now loop broken; no next-run clock |
| 2 | Match System / Real World | 3 | CLI jargon, raw ISO, k=v stats |
| 3 | User Control and Freedom | 2 | No undo/cancel; pagination dead without HTMX |
| 4 | Consistency and Standards | 2 | Stage interaction inconsistent; bare 404; mixed paradigms |
| 5 | Error Prevention | 3 | Strong guards |
| 6 | Recognition vs Recall | 3 | Glyph header; draft copy-paste bridge |
| 7 | Flexibility and Efficiency | 2 | No accelerators/bulk/saved views |
| 8 | Aesthetic and Minimalist Design | 3 | Disciplined; noisy filter bar + detail stack |
| 9 | Error Recovery | 3 | repr(exc), bare 404 |
| 10 | Help and Documentation | 2 | No semantics explained, no docs link |
| Total | | 25/40 | Acceptable (22 -> 27 -> 25) |

## Design Specificity Verdict
Component specificity real (badges, board, assessment box); shell category-generic. Detector: 18 findings = 17 design-system-color FP + 1 dark-glow FP (computed probe: no colored shadow in rendered DOM; board-card overrides Pico token). Zero real findings, third run.

## Priority Issues
- P1 Run now loop broken: POST /runs swaps only #run-result; table stale, polling never attaches (run_active computed at render). Fix: slot + return re-rendered runs_table.html after claim_run. Command: /impeccable harden
- P2 Board empty state promises a Jobs-list stage control that is display-only (job_table.html:20). Fix: compact stage select or reword. Command: /impeccable clarify
- P2 Pagination href="#" dead without HTMX, no hx-push-url. Command: /impeccable harden
- P2 No schedule clock / last-run verdict anywhere. Command: /impeccable shape
- P3 Residual cluster: grammar, hidden-job opacity 1.9:1, bare 404, ISO timestamps, title suffix, unnamed progress, glyph header, inline styles, narrow tables, board-empty dark 4.41:1. Command: /impeccable polish

## Persona Red Flags
Alex: no accelerators, no batch cancel, dead Back, draft copy-paste.
Sam: focus destroyed on board swap, tooltip-only ghost reasons, glyph header, hidden-row contrast.
Riley: Run now never updates, board referral has no control, naked 404, error far from textarea.

## Questions to Consider
1. Is the Board a view or a control surface?
2. What would a next-run + last-verdict readout mean for Run now?
3. Would teaching each empty state its next action make this feel operated?
