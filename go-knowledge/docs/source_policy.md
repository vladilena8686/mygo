# Source policy

Priority: official rules documents > textbooks > teaching organizations >
professional commentary > reputable terminology references > community
glossaries (Sensei's Library, Wikipedia) for discovery/corroboration.

Rules:
- Every approved record needs ≥1 `source_evidence` entry with a precise
  locator (page URL / section / repo file:line). Validator enforces that all
  evidence `source_id`s exist in `sources.jsonl`.
- Facts are paraphrased, never wholesale-copied; copyrighted text is not
  reproduced.
- Engine/board-code validation (KataGo or `Board.play` replay) proves
  legality and capture counts only; it never establishes a term definition.
- Conflicts are preserved, not silently resolved: 厚势 (thickness vs
  influence) is `disputed` with both English terms kept; 靠/碰 collapse into
  English `contact play` is `partial_equivalent` with the Chinese distinction
  kept in concept records.
- `src.internal.*` sources cite this repository's rule implementation
  (`llmboard/game.py`, `llmboard/life.py`) for mechanical claims.
