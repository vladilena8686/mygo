# Independent curriculum review

Reviewer: independent subagent (did not build the curriculum), 10-question
checklist (§14). Verdict: beginner spine sound; load-bearing defects in
tier/prerequisite wiring, missing basics, unmeasurable `mastered` criteria,
and approval-status overstatement at stages 4–5.

## Findings and disposition

| # | Finding (severity) | Disposition |
|---|---|---|
| Q9.1 | Tier inversion: 21 prerequisite edges where a *required* competency hard-requires a recommended/optional one (undermines uneven-profile guarantee) | **Fixed**: edges demoted to `soft_prerequisite_ids` → `recommended_before` relations (4 direct + cascade promotions); validator now errors on any new inversion |
| Q9.2 | Stage goals ≠ advancement `required_mastered` at several stages | **Fixed** by promotions below + `required_mastered` synced to required lists; remaining goal text is aspirational profile description |
| Q1 | ko_intro `mastered` smuggled stage-5 comparison skill into stage 1 | **Fixed**: mastered rescoped; comparison stays in `comp.s5.ko_life_death` |
| Q1/Q2 | No save-stones competency; no scoring/game-end competency despite BGA sequence putting counting before ko | **Fixed**: added `comp.s0.save_stones` (required), `comp.s1.scoring_agreement` (required, incl. largest-point-first lite) |
| Q4 | Nakade missing as skill; seki only referenced | **Fixed**: added `comp.s3.nakade_killing` (recommended), `comp.s2.seki_recognition` (recommended) |
| Q2 | Endgame basics optional at s3; race counting arrives whole | **Fixed (partly)**: `endgame_basics` promoted required s3; `power_balance`, `opening_moyo`, `corner_direction`, `connect_cut_intro`, `two_eye_life` promoted following the dependency chain; spiral hints added (`introduced/practiced/mastered_stage` on 5 comps) |
| Q6 | `mastered` criteria unmeasurable (0/40 had numbers); validator verb heuristic toothless | **Fixed (form)**: validator now errors when mastered lacks a digit or 独立/未见/至少/全部/完整/先行； 14 criteria rewritten with that form. Numeric thresholds remain system-configurable (research: none validated) |
| Q10 | Stage 4–5 `approved` overstates synthesis confidence | **Fixed**: stages 4–5 `review_status=draft` (competency-level statuses unchanged) |
| Q4/Q3 | No dedicated game-play domain (19x19 transition, handicap, clocks, etiquette); stage 7 umbrella labels; aji objectives missing; pro-game study competency missing; joseki recognition at s3 | **Deferred (recorded)**: research tracks did not cover game-play logistics or dan decomposition; adding them now would be invention. Scoring basics partially cover game-end. Listed in coverage report as gaps |
| Q5 | Uniform rank-system matrix; stage⇒rank implication | **Partially fixed**: limitations text already graded; stages now carry no implied gate (per-competency advancement). Uniform matrix deferred |
| Q7/Q8 | Shape-name catalogue risk; passive pro-game practices; golaxy rank suffix semantics undocumented | **Partially fixed**: practice texts already use vital-point framing; example difficulty fields are the internal 1–5 scale (golaxy suffix is provenance, recorded in `source_evidence` locators). Active predict-then-reveal protocol for pro-game study deferred with the missing competency |

## What the reviewer confirmed as strong

Beginner spine s0–s1 (four-source convergence); ko rule-early/fighting-late
split; joseki-as-principles stance; review workflow (self-review before AI,
winrate ≠ probability); confidence-graded rank rows with non-equivalence
warnings; disagreement preservation in the research report.

## Residual risks

- Overall path is expert synthesis v1, unvalidated by learner-outcome data.
- Stages 6–7 remain coarse (5 draft competencies at stage 7); treat as
  maintenance profile, not a validated dan syllabus.
- Validator proves structural integrity + measurable-form + tier sanity;
  it cannot prove pedagogical correctness of placements.
