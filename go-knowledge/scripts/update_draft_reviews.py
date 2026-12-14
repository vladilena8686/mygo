#!/usr/bin/env python3
"""Apply web-verification verdicts (Senseis headword check, 2026-12-12):
promote 16 draft concepts to verified/approved with added evidence,
downgrade the two 'typically middle game' relations to unverified draft.
废着 and 棋形效率 stay draft (no authoritative headword definition).
Idempotent.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "data"

PROMOTE = {
    "go.life_death.vital_point": ("src.senseis.life_pages", "https://senseis.xmp.net/?VitalPoint", "CN on Senseis is 要点/急所; 要害 kept as teaching canonical with alias term 要点"),
    "go.shape.good_shape": ("src.senseis.shape_strategy_pages", "https://senseis.xmp.net/?GoodShape", "good shape headword"),
    "go.shape.bad_shape": ("src.senseis.shape_strategy_pages", "https://senseis.xmp.net/?BadShape", "bad shape; JP 愚形"),
    "go.shape.big_eye": ("src.senseis.life_pages", "https://senseis.xmp.net/?BigEye", "Senseis restricts big eye to capturing-race context (>=4 spaces)"),
    "go.shape.small_eye": ("src.senseis.life_pages", "https://senseis.xmp.net/?SmallEye", "small eye 1-3 spaces, capturing-race context"),
    "go.technique.sacrifice": ("src.senseis.tactical_pages", "https://senseis.xmp.net/?Sacrifice", "sacrifice headword"),
    "go.strategic.lightness": ("src.senseis.shape_strategy_pages", "https://senseis.xmp.net/?Light; https://senseis.xmp.net/?Heavy", "Light/Heavy separate headwords, cross-referenced as opposites"),
    "go.phase.reduction": ("src.senseis.phase_pages", "https://senseis.xmp.net/?Reduction", "CN on Senseis is 浅消/侵消; 削空 kept as variant alias"),
    "go.phase.scoring": ("src.senseis.phase_pages", "https://senseis.xmp.net/?Scoring", "scoring (definition) vs counting (procedure, 点目) distinguished on Senseis"),
    "go.fundamental.self_atari": ("src.senseis.core_pages", "https://senseis.xmp.net/?AutoAtari", "AutoAtari/SelfAtari headword"),
    "go.strategic.whole_board": ("src.senseis.strategy_pages2", "https://senseis.xmp.net/?WholeBoardThinking", "whole board thinking headword"),
    "go.fundamental.nigiri": ("src.senseis.rules_pages", "https://senseis.xmp.net/?Nigiri", "nigiri headword; CN 猜先/猜子"),
    "go.fundamental.byoyomi": ("src.senseis.rules_pages", "https://senseis.xmp.net/?Byoyomi", "byo-yomi headword; EN wider than JP strict phase"),
    "go.fundamental.sealed_move": ("src.senseis.rules_pages", "https://senseis.xmp.net/?SealedMove", "sealed move headword"),
    "go.fundamental.game_review": ("src.senseis.rules_pages", "https://senseis.xmp.net/?Review", "Review/GameReview headword"),
    "go.fundamental.take_ko": ("src.senseis.rules_pages", "https://senseis.xmp.net/?Ko", "defined under Ko (no standalone TakingKo page)"),
}

REL_NOTES = {
    "rel.dao_pu.occurs_middle": "Senseis Snapback 页无阶段说明，例含开局定式（3-3侵入）与死活扑；'多见于中盘'的优势性断言无权威支持，保留 draft 并改为非排他表述。",
    "rel.ladder.occurs_middle": "Senseis Ladder 页无阶段说明且引 LadderJoseki（开局定式）；'多见于中盘'无权威支持，保留 draft 并改为非排他表述。",
}


def load(name):
    return [json.loads(l) for l in (ROOT / f"{name}.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]


def save(name, rows):
    (ROOT / f"{name}.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def main():
    concepts = load("concepts")
    n = 0
    for c in concepts:
        if c["concept_id"] in PROMOTE:
            sid, loc, note = PROMOTE[c["concept_id"]]
            c["knowledge_status"] = "verified"
            c["review_status"] = "approved"
            if not any(e.get("locator") == loc for e in c["source_evidence"]):
                c["source_evidence"].append({"source_id": sid, "locator": loc, "supports": note})
            n += 1
    save("concepts", concepts)
    terms = load("terms")
    t = 0
    for term in terms:
        if term["associated_concept_id"] in PROMOTE and term["review_status"] == "draft":
            term["review_status"] = "approved"
            t += 1
    save("terms", terms)
    rels = load("relations")
    for r in rels:
        if r["relation_id"] in REL_NOTES:
            r["explanation"] = REL_NOTES[r["relation_id"]]
            r["conditions"] = "非排他情境（开局定式/中盘/死活均可出现）；典型阶段优势性未验证"
            r["confidence"] = "low"
            r["review_status"] = "draft"
    save("relations", rels)
    print(f"promoted {n} concepts, approved {t} terms, downgraded {len(REL_NOTES)} relations")


if __name__ == "__main__":
    main()
