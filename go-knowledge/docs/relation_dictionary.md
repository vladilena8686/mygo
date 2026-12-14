# Relation dictionary

All 25 types from the spec are implemented in `schema/relation.schema.json`.
Every relation carries `conditions`, `explanation`, `source_evidence`,
`confidence`, `review_status`.

| Group | Types | Meaning / guardrail |
|---|---|---|
| Conceptual | is_a, part_of, uses_mechanism, related_to, similar_to, contrasted_with, often_confused_with, variant_of | Hierarchy and confusion management. `often_confused_with` is for documented learner confusions (e.g. 倒扑↔扑， 挤↔squeeze). |
| Tactical | requires_concept, works_when, fails_when, countered_by, enables, leads_to, involves_pattern | Mechanics only. E.g. 倒扑 `works_when` atari (capture leaves exactly 1 liberty), `fails_when` qi>1 or external connection. |
| Educational | learning_prerequisite, recommended_before, develops_skill, assessed_by, illustrated_by, teaches | Teaching order only. **Never auto-derived from `requires_concept`.** Cycles are rejected by the validator. |
| Contextual | occurs_in_phase, applies_to_position, associated_with_shape, demonstrated_by | Non-exclusive phase/context (validator does not force exclusivity); `demonstrated_by` links concepts to mechanically validated SGF examples. |

Current usage (61 relations): learning_prerequisite 15, contrasted_with 14,
requires_concept 8, demonstrated_by 5, leads_to 3, fails_when 2, is_a 2,
variant_of 2, occurs_in_phase 2 (draft), related_to 2, and 1 each of
involves_pattern, uses_mechanism, often_confused_with, works_when,
countered_by, enables.
