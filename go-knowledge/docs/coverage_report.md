# Coverage and quality report

Generated from `data/*.jsonl` (validator: `scripts/validate_graph.py`,
exit 0). Counts are measured, not targeted.

## Totals

- Concepts: **119** — fundamental 28, tactical_technique 30, shape_pattern 24,
  strategic_principle 17, life_and_death 10, game_phase 9, capture_technique 1
- Knowledge status: verified 116, draft 2, disputed 1 (16 drafts promoted
  2026-12-12 after Sensei's headword verification — see
  `scripts/update_draft_reviews.py`)
- Terms: **326** — zh 149, en 124, ja 53; exact 213, near 48, descriptive-only
  31, partial 26, ambiguous 3, no_established 2 (+aliases added with promotions/loose ladder)
- Relations: **83** (61 curated + `demonstrated_by` from imported examples;
  2 `occurs_in_phase` relations downgraded to unverified draft — no source
  supports a typical-middle-game predominance for snapback/ladder)
- Examples: **22**, all `mechanically_validated` — 5 constructed teaching
  positions + 17 imported from the local GoLX bank
  (`scripts/import_local_examples.py`, each replayed move-by-move; sources
  recorded per problem, license unresolved — local teaching use only).
  Audit pass (`scripts/audit_imported_terms.py`, `audit_shape_examples.py`,
  `scan_bank_candidates.py`, `scan_shape_candidates.py`,
  `fix_imported_examples.py`) replaced 5 truncated-main imports with
  outcome-complete ones (net/bao/squeeze/race/loose-ladder), split the
  combined-topic shape imports to geometry-verified single shapes
  (pyramid-T, bent-4-L, straight-3, bent-3, square-2x2), and documented the
  loose-ladder variant （至多3气回2气， Senseis LooseLadder) on the ladder concept.
- Sources: 20 · Curriculum records: 45

## Seed case completeness — 倒扑 (`go.technique.dao_pu`)

Definition, 4-step action sequence, preconditions, success/failure
(incl. extra-liberty and external-support mechanisms, ko-legality note),
countermeasures, distinguishing features vs 扑/接不归/枷吃； 4 examples:
success `[0,1,11]`, fail-extra-liberty `[0,1,-1]`, fail-external `[0,1,-1]`,
ordinary-throw-in contrast `[0,1]` (16 liberties after capture, no recapture).

## Disputed / unresolved

- **Disputed definition**: `go.strategic.thickness` （厚势） — English
  `thickness` vs `influence`; both terms kept as partial equivalents.
- **Unresolved terminology mappings**: 挤 (no EN headword; `squeeze` recorded
  as deprecated wrong mapping), 夹 (ambiguous clamp/pincer), 靠/碰 (English
  collapse), 抱吃/门吃 (descriptive only), 撞气 (no term headword), 眼位
  (eyespace vs eye-potential partial), 本手 (proper move, partial).
- **Draft concepts remaining (2)**: `go.fundamental.useless_move` （废着：only a
  glossary gloss, no authoritative definition) and
  `go.strategic.shape_efficiency` （棋形效率：only parent `Efficiency` is
  established). Promoted with caveats: vital_point （要点 alias added),
  reduction （浅消 alias), scoring （点目=counting vs 计分=scoring), big/small
  eye (Sensei's restricts to capturing-race context), lightness (Light/Heavy
  pair headwords), take_ko (defined under Ko, no standalone page).
- **Unverified (draft) relationships**: `rel.dao_pu.occurs_middle`,
  `rel.ladder.occurs_middle` — Sensei's gives no typical phase for either
  (snapback/ladder both occur in opening joseki); downgraded to
  non-exclusive, low confidence, kept draft.
- **Concepts lacking examples**: 92 of 119 (was 108; bank imports covered
  ladder×2, double atari, net, menchi, connect-and-die, baochi, squeeze,
  capturing race, ko/take-ko, pyramid four, square four, bent four,
  corner bent four, straight/bent three, under-the-stones. **Straight four
  has no geometry-verified bank example** — straight-four bank questions have
  5-point/mixed-surround eyespaces, so its earlier combined-topic link was
  removed in audit; a constructed example is needed). Remaining gaps:
  move-forms the local bank never uses （挤， 鼻顶， 靠/碰， 尖顶， 刺， 点，
  扳， 镇头， 托， 挖， 夹， 扭断…) need constructed or web-sourced positions;
  principles (tenuki, sabaki, direction…) need real-game positions.

## Known limitations

- Example SGFs are constructed teaching positions (labelled as such), not
  sourced professional games. Failure examples encode the illegal recapture
  attempt as a final SGF move with `expected_captures=-1` so the validator
  can assert its illegality; other tools importing those SGFs should drop
  the last move.
- Definitions were verified against community glossaries (Sensei's Library
  etc.), not printed textbooks; `draft` records need textbook corroboration.
- Curriculum records exist for 18 core concepts only.
- No KataGo validation yet; `Board.play` covers legality/captures/ko for the
  small examples only.
