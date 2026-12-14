# Research report: Go player development & teaching sequences

Method: three parallel web-research tracks (official organizations; textbook
table-of-contents verification; training-practice documentation). Full source
records are in `data/sources.jsonl` (`src.research.*`). No citation in this
curriculum rests on memory alone; unverifiable contents are flagged below.

## Sources consulted (reliability)

| Source | Type | Reliability | What was extracted |
|---|---|---|---|
| BGA *Teaching Go* (Manning 2010) + book lists by band | teaching org | high | Beginner sequence (9x9 first, mechanics→capture→suicide/two-eyes→end/count→ko late); book bands: beginner→15-20k, mid-kyu 10-20k |
| Nihon Ki-in *How to Play Go* | official | high | Topic order: intersection→territory→contiguity→life→forbidden→two eyes→surrounded→ko→fuseki→chukuban→shuban |
| AGA *The Way to Go* (Baker) via Sensei's TOC | official intro book | medium | Procedure→Trapped or Safe→Ending→Ko→Proverbs |
| *Learn to Play Go* I–V (Kim & Jeong, Good Move Press — **not** Iwamoto/Kiseido, corrected) | textbook | high (contents pages) | V1 rules+techniques (capture/ladder/net/snapback in ch.9, ko ch.6/13); V2 opening principles+haengma; V3 attitude/review; V4 middlegame+L&D; V5 shape guidelines, opening guides, endgame; joseki immersion explicitly deferred pre-dan |
| *Graded Go Problems for Beginners* I–IV (Kano) | textbook | high (TOC reproductions) | Spiral: same topic set at rising difficulty per level; V1 captures/atari/connect/ladders/snapback(L2)/seki(L4); nakade & bent-four-in-corner relegated to V2 appendix; named opening/middlegame sections only from V3 |
| *Get Strong at Tesuji* (Bozulich) | textbook | medium | No chapters: 534 problems by star difficulty intermixed; pattern drilling emphasis |
| *Get Strong at Life and Death* (Bozulich) | textbook | medium | Part 1 nine basics (eye spaces→bent-four-corner→false eyes→liberty shortage→ten-thousand-year ko→comb→carpenter's square), Part 2 joseki-context L&D |
| *Attack and Defense* (Ishida & Davies) | textbook | high | Strategy before technique: territory/power→attacking strategy→attacking moves→defense→forcing/inducing→frameworks→invasions→ko fights |
| *Opening Theory Made Easy* (**Otake** Hideo, not Miyamoto — corrected) | textbook | high | 20 principles in 3 chapters; long joseki sequences deliberately excluded |
| Sensei's Beginner Study (14 sections) | community synthesis | medium | §4-5 L&D/eyes → §6 opening → §8 shape/tesuji → §10 positional judgment/counting → §11 aji/thickness/sabaki (late) → §13 endgame → §14 pro games |
| Sensei's Review / ReviewWithAI; Basic Endgame Theory | community | medium | Self-review before AI; interrogate engine; winrate ≠ probability; swing/miai counting progression |
| Rank comparisons (Wikipedia synthesis; Sensei's worldwide survey; AGA/EGF/KGS docs) | secondary | medium | System-relative bands; no universal calibration |

## Common learning sequences (convergent evidence)

1. **Mechanics first** (all beginner routes): board→liberties→atari→capture→
   connect/cut→illegal points→two eyes. 9x9 first (BGA).
2. **Counting/endgame basics seeded early, precision late**: ending/counting
   appears in the first books; swing/miai-accurate counting is SDK+ material.
3. **Basic L&D and capture tesuji spiral from the start** (Graded, Learn V1):
   capture problems, ladders, snapback, nets, oiotoshi at rising difficulty —
   pattern recognition early, complete reading later.
4. **Ko rule early, ko fighting late** (BGA teaches ko after counting; Graded
   seeds ko problems early but ko-incorporated L&D only at V3-4 levels 3-4).
5. **Opening principles before joseki memorization** (Otake's 20 principles;
   Learn V2/V5; Kim advises against intensive joseki study pre-dan).
6. **Formal aji / direction / global judgment after fundamentals**
   (Beginner Study §11; direction presupposes stones with influence/aji).
7. **Review discipline**: reconstruct from memory first, mark 3–5 turning
   points, then AI/teacher; learn pro games by play-out + reasoning, not
   rote memorization alone.

## Disagreements preserved (not resolved by fiat)

- **Joseki timing**: Elementary Go Series is phase-ordered (opening+joseki
  volumes *before* tesuji/L&D volumes); Graded is a spiral (L&D problems from
  Vol.1, named opening sections Vol.3); Get Strong series numbering also puts
  Tesuji (Vol.6) and L&D (Vol.8) after Opening/Joseki/Invading. Synthesis here:
  opening *principles* at stages 1–2, joseki *principles* at stage 4, joseki
  deviation judgment at stages 5–7 — a compromise, flagged provisional.
- **Ko teaching point**: BGA (late) vs Learn V1 (ch.6, still before techniques)
  vs Graded (seeded from L1). Synthesis: rule at stage 1, fighting at stage 5+.
- **Rank bands**: Japan diploma ≈ +2 stones vs OGS/EGF at SDK boundary;
  AGA rating ≠ rank (cap conflicts); EGF self-reports deflation. All
  `rank_mappings.jsonl` rows are confidence-graded and labeled approximate.
- **Tsumego dose**: daily counts/speed targets are community heuristics.
  **No validated numeric promotion threshold exists in any source reviewed**
  (even-game parity *is* the rank definition). Mastery percentages in this
  data are therefore explicitly system-configurable, not research-backed.

## Evidence gaps

- Graded Vol.4 section order within Levels 1–2 not verifiable from public TOCs.
- No official kyu-by-kyu syllabus exists at AGA/BGA/EGF/Nihon Ki-in; stage
  boundaries above stage 3 are syntheses of book bands + Beginner Study.
- Dan-level training specifics rest largely on practitioner guides, hence
  stage 6–7 competencies are mostly `draft` pending independent review.

## Proposed synthesis (implemented)

8 stages × 8 domains × 40 competencies (see `docs/curriculum_ontology.md`).
Every competency cites ≥1 `src.research.*` source; disagreements above are
recorded in the relevant stage/competency `source_evidence` notes.
