# Curriculum coverage and evidence report

Validator: `scripts/validate_curriculum.py` (exit 0, no warnings after fixes).

## Scale

- Path 1 · Stages 8 (0–7) · Domains 8 · Competencies **44** (approved 33, draft 11)
- Objectives 88 · Assessments 44 · Curriculum relations 159 · Rank mappings 8
- Concepts referenced by competencies: **90 / 119** knowledge-graph concepts

## By domain (competency count)

| Domain | Count | Stages present |
|---|---|---|
| dom.tactical_reading | 10 | 0–7 |
| dom.life_death | 9 | 0,1,2,3,4,5,6 |
| dom.rules_mechanics | 5 | 0–1 (+scoring at 1) |
| dom.opening | 5 | 1,2,4,5,7 |
| dom.strategy | 5 | 3,4,6,7 |
| dom.shape_tesuji | 4 | 1,2,3,6 |
| dom.endgame | 3 | 3,5,7 |
| dom.review_self_improvement | 3 | 4,6,7 |

Difficulty means by stage rise monotonically: 1.0 / 2.0 / 2.7 / 3.0 / 3.8 / 4.2 / 4.6 / 4.8.

## Evidence quality

- Every competency/stage/path/mapping carries ≥1 `src.research.*` (or internal
  implementation) source with a locator; validator checks existence.
- Disagreements preserved: joseki timing, ko teaching point, rank-system
  gaps — see `docs/curriculum_research.md`.
- No validated numeric advancement thresholds exist in sources; all numeric
  criteria in data are labelled system-configurable.

## Known gaps (from independent review, deferred honestly)

- No dedicated game-play domain (19x19 transition, handicap games, clocks,
  etiquette) — scoring/pass basics partially cover game-end at stage 1.
- No pro-game-study competency (review domain covers self/AI review only).
- Formal aji has no dedicated objective (it is a strategy-domain concept in
  the knowledge graph; stage placement at s4+ per research, not yet a comp).
- Stage 7 is a coarse maintenance profile (5 draft competencies), not a
  decomposed dan syllabus; stage 6–7 placements are draft.
- Joseki *recognition* (s3) and reading-fluency criteria are not yet separate
  competencies.
- 29 knowledge-graph concepts are not referenced by any competency
  (mostly minor shape/tesuji variants and rules minutiae).

## Review status summary

Stages 0–3 approved; stages 4–7 draft (boundary confidence per research).
See `docs/curriculum_review.md` for findings and dispositions.
