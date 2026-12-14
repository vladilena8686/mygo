# Ontology

## Layers (separation is the core design rule)

- **Term layer** (`terms.jsonl`): linguistic expressions only — `surface_form`,
  `language`, `script`, `normalized_form`, `term_type`, `translation_status`.
  A term points at a concept; it never defines one.
- **Concept layer** (`concepts.jsonl`): Go knowledge — `definition_zh` (primary),
  `definition_en` (explains the concept, does not literally translate the name),
  `mechanism`, `preconditions`, `success_conditions`, `failure_conditions`,
  `countermeasures`, `common_misconceptions`, tactical `action_sequence` /
  `distinguishing_features` where applicable.
- **Relation layer** (`relations.jsonl`): typed, evidence-carrying edges.
  `requires_concept` = mechanical dependency. `learning_prerequisite` =
  teaching order. They are never inferred from each other.
- **Example layer** (`examples.jsonl`): SGF positions as first-class entities,
  mechanically replayed by `scripts/validate_graph.py` against
  `llmboard.Board.play` (`../llmboard/game.py:126-151`). `expected_captures`
  of `-1` encodes an attempted move that must be illegal (suicide).
- **Curriculum layer** (`curriculum.jsonl`): educational records sharing
  Concept IDs: level, difficulty, objectives, errors, assessment, mastery.
  Mastery of a prerequisite does **not** imply mastery of the dependent
  technique (see `go.technique.dao_pu` curriculum record).

## Categories

`fundamental`, `capture_technique`, `tactical_technique`, `shape_pattern`,
`strategic_principle`, `life_and_death`, `game_phase`.

## Statuses

- Knowledge: `verified` (supported by cited source(s) and, for examples,
  mechanical replay) / `draft` / `disputed` (conflicting sources preserved).
- Review: `approved` / `draft` / `disputed` / `rejected`.
- LLM-inferred content is never promoted to `approved` without a cited source.

## Seed concept

`go.technique.dao_pu` （倒扑） is the mandatory semantic test case: canonical
Chinese identity preserved; English `snapback` recorded as **near_equivalent**
(sensei's definition requires only the capture→larger-recapture structure,
tiger's mouth is prototypical; the term can also denote the resulting
position). Four validated examples cover success, internal-extra-liberty
failure, external-support failure, and ordinary 扑 contrast.
