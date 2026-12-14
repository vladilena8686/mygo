#!/usr/bin/env python3
"""One-off audit fixes (2026-12-12): remove 8 weak/over-tagged imported
examples, then let import_local_examples.py re-import verified replacements
(SELECTIONS in that file must be updated to match REPLACE_RULES below is
NOT done here — this script removes records; new selections are edited in
import_local_examples.py). Also patches loose-ladder definition and stale
curriculum example references. Idempotent-ish: safe to re-run removals."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "data"

REMOVE_EXAMPLES = [
    "ex.ladder_loose.golaxy_2k_003_001",
    "ex.net.golaxy_11k_003_001",
    "ex.bao_chi.golaxy_16k_010_001",
    "ex.squeeze.golaxy_5k_006_001",
    "ex.capturing_race.golaxy_1k_005_001",
    "ex.pyramid_square_four.golaxy_16k_004_001",
    "ex.straight_bent_four.golaxy_4k_001_001",
    "ex.straight_bent_three.golaxy_5k_001_001",
]
CURRICULUM_REPLACEMENTS = {
    "ex.squeeze.golaxy_5k_006_001": "ex.squeeze.golaxy_7k_005_008",
    "ex.capturing_race.golaxy_1k_005_001": "ex.capturing_race.golaxy_2k_005_014",
    "ex.net.golaxy_11k_003_001": "ex.net.golaxy_11k_003_007",
    "ex.bao_chi.golaxy_16k_010_001": "ex.bao_chi.golaxy_16k_010_013",
    "ex.ladder_loose.golaxy_2k_003_001": "ex.ladder_loose.golaxy_2k_003_019",
    "ex.pyramid_square_four.golaxy_16k_004_001": "ex.pyramid_four.golaxy_16k_004_001",
    "ex.straight_bent_four.golaxy_4k_001_001": "ex.bent_four.golaxy_7k_002_001",
    "ex.straight_bent_three.golaxy_5k_001_001": "ex.straight_three.golaxy_7k_001_008, ex.bent_three.golaxy_5k_001_009",
}


def load(name):
    return [json.loads(l) for l in (ROOT / f"{name}.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]


def save(name, rows):
    (ROOT / f"{name}.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def main():
    examples = [e for e in load("examples") if e["example_id"] not in REMOVE_EXAMPLES]
    save("examples", examples)
    concepts = load("concepts")
    for c in concepts:
        c["examples"] = [x for x in c["examples"] if x not in REMOVE_EXAMPLES]
        if c["concept_id"] == "go.technique.ladder":
            note = "变体缓征（宽征/loose ladder，Senseis LooseLadder）：被征串至多3气、恒被压回2气（普通征子为至多2气恒回1气），周围各串亦须至少3气。"
            if "缓征" not in c["mechanism"]:
                c["mechanism"] += note
            if not any(e.get("locator", "").endswith("LooseLadder") for e in c["source_evidence"]):
                c["source_evidence"].append({"source_id": "src.senseis.tactical_pages", "locator": "https://senseis.xmp.net/?LooseLadder", "supports": "loose ladder variant: at most 3 liberties reduced back to 2"})
            feats = c.get("distinguishing_features", [])
            if not any("缓征" in f for f in feats):
                feats.append("缓征（loose ladder）：至多3气回2气，区别于普通征子至多2气回1气；中文亦称缓气征吃、宽征")
                c["distinguishing_features"] = feats
    save("concepts", concepts)
    rels = [r for r in load("relations") if r["target_id"] not in REMOVE_EXAMPLES]
    save("relations", rels)
    curr = (ROOT / "curriculum.jsonl").read_text(encoding="utf-8")
    for old, new in CURRICULUM_REPLACEMENTS.items():
        curr = curr.replace(old, new)
    (ROOT / "curriculum.jsonl").write_text(curr, encoding="utf-8")
    print("removed old examples, patched ladder concept + curriculum refs")


if __name__ == "__main__":
    main()
