# Learning progression ontology

An independent layer above the knowledge concepts (`concepts.jsonl` is
unchanged; curriculum nodes only *reference* concept IDs).

```
path.beginner_to_strong_amateur            (learning_paths.jsonl, 1)
└── stage.0 .. stage.7                     (stages.jsonl, 8)
    ├── required / recommended / optional competencies
    └── rank_mappings.jsonl (per stage, system-relative, confidence-graded)
skill domains dom.* (8, cross-stage branches)
competencies comp.* (40) ── objectives obj.* (80, derived)
                         ── assessments asm.* (40, derived)
curriculum_relations crel.* (145, derived + 6 manual cross-links)
```

## Entities

- **LearningPath / Stage / SkillDomain / Competency / LearningObjective /
  Assessment / CurriculumRelation / RankMapping** — schemas in
  `schema/{learning_path,stage,skill_domain,competency,objective,assessment,
  curriculum_relation,rank_mapping}.schema.json`.
- Competency = demonstrable ability with measurable objectives (verbs:
  标出/指出/完成/判定/比较/计算/预判…), practice + assessment methods,
  three-level mastery (`introduced` → `practiced` → `mastered`), common
  errors, and `difficulty` 1–5 (stage means rise monotonically 1.0→4.8;
  checked by `validate_curriculum.py`).
- Derived records (`objectives`, `assessments`, most relations) are generated
  by `scripts/build_curriculum_derived.py` from competencies+stages — edit
  those sources, then re-run the builder. Tree/HTML visualization:
  `scripts/build_curriculum_tree.py` → `build/curriculum_tree.json|html`.

## Relations & the tree guarantee

`contains` (path→stage→competency) forms the presentation tree (acyclic,
validator-enforced); `requires` is the prerequisite DAG (also acyclic);
`assessed_by`, `unlocks`, `reinforces`, `alternative_to`, `develops`,
`recommended_before` are cross-links. A concept may be referenced by many
competencies; concepts are never duplicated.

## Uneven profiles (no rigid ladder)

Advancement is per-competency, not per-stage lock: `get_next_learning_objectives`
returns any competency whose prerequisites are practiced/mastered, regardless
of stage gaps elsewhere. `get_remediation_recommendations` surfaces missing
prerequisites of already-practiced competencies. Stages are reference bands
with required/recommended/optional tiers, not gates.

## Rank mapping policy

Rank numbers are orientation only. Each `rank_mappings.jsonl` row lists
per-system notations (jp_kyu / egf / aga / kgs / ogs) with confidence and
limitations; research found no valid universal conversion (survey gaps of
~2 stones between Japanese diploma and Western systems are typical).
Numeric mastery thresholds are system-configurable placeholders, explicitly
**not** research-established (see `docs/curriculum_research.md`).
