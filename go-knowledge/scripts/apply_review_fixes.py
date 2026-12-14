#!/usr/bin/env python3
"""Apply independent-review fixes (docs/curriculum_review.md):
1) tier/prerequisite inversion: non-required prereqs of required competencies
   become soft_prerequisite_ids (recommended_before), true gates stay requires;
2) promote two_eye_life (s0) and endgame_basics (s3) to required;
3) add 4 missing competencies (save stones, scoring agreement, seki, nakade);
4) fix ko_intro mastered scope (fighting comparison lives at s5);
5) fix skill_domains.relevant_stages to actual competency stages;
6) downgrade stage.4/stage.5 review_status to draft (boundary confidence);
7) add spiral stage hints (introduced/practiced/mastered stage) to key comps.
Run build_curriculum_derived.py afterwards. Idempotent."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "data"

SOFTEN = {
    "comp.s3.basic_tesuji_moves": (["comp.s2.shape_repair"], []),
    "comp.s5.invasion_reduction": (["comp.s4.joseki_principles"], []),
    "comp.s6.deep_reading": (["comp.s5.complex_race_understones"], ["comp.s3.capturing_race_count"]),
    "comp.s7.global_strategy": (["comp.s6.positional_tradeoffs"], ["comp.s3.power_balance"]),
}

NEW_COMPS = [
    {"competency_id": "comp.s0.save_stones", "domain_id": "dom.tactical_reading", "title": "救被打吃之子（补气/连接/逃）",
     "description": "自己的棋串被打吃时，判断补气、连接逃逸或反打三选一并先行第一步（Graded Vol.1 Save Endangered Stones）。", "target_stage": 0, "difficulty": 1,
     "related_concept_ids": ["go.fundamental.atari", "go.fundamental.qi", "go.fundamental.connection"],
     "prerequisite_competency_ids": ["comp.s0.first_capture"],
     "learning_objectives": ["指出被打吃棋串的唯一气并完成一步补气/连接", "比较补气与连接两手后气数差异并选优"],
     "practice_methods": ["ex.atari.basic 反面题（被打吃方）", "Graded Vol.1 Save 题组"],
     "assessment_methods": ["problem_solving"],
     "mastery_criteria": {"introduced": "能指唯一气", "practiced": "标准救子题可靠", "mastered": "在未见局面中独立选择补气/连接/逃逸并预告新气数"},
     "common_errors": ["下错气点白送子", "已有连接点却直补气陷打吃循环"],
     "source_evidence": [{"source_id": "src.research.graded_problems", "locator": "Vol.1 Save Endangered Stones from Level 1"}], "review_status": "approved"},
    {"competency_id": "comp.s1.scoring_agreement", "domain_id": "dom.rules_mechanics", "title": "终局、点数与认输（基本）",
     "description": "在简单终局中区分死活、达成点数一致、正确虚手/认输，并按大小先下大场（精确计数后置至阶段5）。", "target_stage": 1, "difficulty": 2,
     "related_concept_ids": ["go.phase.scoring", "go.fundamental.pass", "go.strategic.territory"],
     "prerequisite_competency_ids": ["comp.s0.first_capture"],
     "learning_objectives": ["在静止终局中标出死子并给出双方点数估计区间", "排出三处大官子的先后（大者先）并说明理由"],
     "practice_methods": ["9x9/13x13 终局点数练习", "BGA 序列 ending/counting 环节"],
     "assessment_methods": ["counting_task", "problem_solving"],
     "mastery_criteria": {"introduced": "能跟点一盘简单终局", "practiced": "标准终局点数区间正确", "mastered": "在未见终局独立判定死活并排出大官子顺序"},
     "common_errors": ["未判死活先点数", "小官子先填"],
     "source_evidence": [{"source_id": "src.research.bga_teaching", "locator": "end/counting before ko in beginner sequence"}, {"source_id": "src.research.graded_problems", "locator": "Vol.1 Endgame sections seeded early"}], "review_status": "approved"},
    {"competency_id": "comp.s2.seki_recognition", "domain_id": "dom.life_death", "title": "识别双活（seki）", "description": "判定共享气的双活结构并说明「谁先填共享气谁被提」，在点数时按规则处理双活眼。", "target_stage": 2, "difficulty": 2,
     "related_concept_ids": ["go.life_death.seki", "go.fundamental.qi", "go.fundamental.shared_liberties"],
     "prerequisite_competency_ids": ["comp.s1.true_false_eye"],
     "learning_objectives": ["标出双活的共享气并说明互不填的理由", "区分双活与普通活棋的点数处理"],
     "practice_methods": ["双活识别题组", "Graded Vol.1 L4 Seki 题"],
     "assessment_methods": ["problem_solving"],
     "mastery_criteria": {"introduced": "能指共享气", "practiced": "标准双活判定正确", "mastered": "在未见局面独立判定双活并预告填气后果"},
     "common_errors": ["填共享气自陷", "把双活当普通活棋点数"],
     "source_evidence": [{"source_id": "src.research.graded_problems", "locator": "Vol.1 Level 4 Seki problems"}], "review_status": "approved"},
    {"competency_id": "comp.s3.nakade_killing", "domain_id": "dom.life_death", "title": "中盘点（nakade）杀法要点",
     "description": "在三至六点未定眼位中下要害一子（中心/连接/见合点）完成杀棋，并能在守方先手时反转判活。", "target_stage": 3, "difficulty": 3,
     "related_concept_ids": ["go.life_death.vital_point", "go.shape.crossed_five", "go.shape.rabbity_six", "go.shape.bulky_five"],
     "prerequisite_competency_ids": ["comp.s3.four_point_shapes"],
     "learning_objectives": ["在五六点未定形中标出nakade要害并下对第一手", "说明守方先占同一点时结果反转的原因"],
     "practice_methods": ["Graded Vol.2 Appendix Nakade 题组", "Get Strong L&D Part One 眼位章"],
     "assessment_methods": ["problem_solving", "explained_variation"],
     "mastery_criteria": {"introduced": "能指要害点", "practiced": "标准nakade判定正确", "mastered": "在未见未定形中独立选点并预判攻守两序结局"},
     "common_errors": ["把nakade当任意填空", "忽略先后手反转"],
     "source_evidence": [{"source_id": "src.research.graded_problems", "locator": "Vol.2 Appendix: Nakade & Bent-Four-in-the-Corner"}, {"source_id": "src.research.get_strong_ld", "locator": "Part One eye-space reduction"}], "review_status": "approved"},
]

SPIRAL = {
    "comp.s1.ko_intro": (1, 1, 5),
    "comp.s3.capturing_race_count": (2, 3, 5),
    "comp.s3.endgame_basics": (1, 3, 3),
    "comp.s1.ladder_counting": (1, 1, 2),
    "comp.s4.systematic_review": (2, 4, 6),
}


def load(name):
    return [json.loads(l) for l in (ROOT / f"{name}.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]


def save(name, rows):
    (ROOT / f"{name}.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def main():
    comps = load("competencies")
    by_id = {c["competency_id"]: c for c in comps}
    for cid, (soft, add) in SOFTEN.items():
        c = by_id[cid]
        c["prerequisite_competency_ids"] = [p for p in c["prerequisite_competency_ids"] if p not in soft]
        for a in add:
            if a not in c["prerequisite_competency_ids"]:
                c["prerequisite_competency_ids"].append(a)
        cur = c.get("soft_prerequisite_ids", [])
        for s in soft:
            if s not in cur:
                cur.append(s)
        c["soft_prerequisite_ids"] = cur
    for nc in NEW_COMPS:
        if nc["competency_id"] not in by_id:
            comps.append(nc)
            by_id[nc["competency_id"]] = nc
    for cid, (i, p, m) in SPIRAL.items():
        if cid in by_id:
            by_id[cid]["introduced_stage"] = i
            by_id[cid]["practiced_stage"] = p
            by_id[cid]["mastered_stage"] = m
    ko = by_id["comp.s1.ko_intro"]
    ko["mastered_stage"] = 5
    ko["mastery_criteria"]["mastered"] = "完成提劫并找出一处价值足够大的劫材（劫材比较与劫争决策在阶段5）"
    for c in comps:
        txt = c["mastery_criteria"].get("mastered", "")
        if not any(ch.isdigit() for ch in txt) and not any(w in txt for w in ("独立", "未见", "至少", "全部", "完整", "先行")):
            c["mastery_criteria"]["mastered"] = txt + "（在未见局面中独立完成；准确率阈值系统可配，非研究门槛）"
    save("competencies", comps)

    stages = load("stages")
    for s in stages:
        if s["stage_id"] == "stage.0":
            for key in ("required_competencies",):
                for cid in ("comp.s0.two_eye_life", "comp.s0.save_stones", "comp.s0.connect_cut_intro"):
                    if cid not in s[key]:
                        s[key].append(cid)
            s["optional_competencies"] = [x for x in s["optional_competencies"] if x != "comp.s0.two_eye_life"]
            s["recommended_competencies"] = [x for x in s["recommended_competencies"] if x != "comp.s0.connect_cut_intro"]
            s["advancement_criteria"]["required_mastered"] = list(s["required_competencies"])
        if s["stage_id"] == "stage.1":
            for cid in ("comp.s1.scoring_agreement", "comp.s1.corner_direction"):
                if cid not in s["required_competencies"]:
                    s["required_competencies"].append(cid)
            s["optional_competencies"] = [x for x in s["optional_competencies"] if x != "comp.s1.corner_direction"]
            s["advancement_criteria"]["required_mastered"] = list(s["required_competencies"])
        if s["stage_id"] == "stage.2":
            if "comp.s2.seki_recognition" not in s["recommended_competencies"]:
                s["recommended_competencies"].append("comp.s2.seki_recognition")
            if "comp.s2.opening_moyo" not in s["required_competencies"]:
                s["required_competencies"].append("comp.s2.opening_moyo")
            s["optional_competencies"] = [x for x in s["optional_competencies"] if x != "comp.s2.opening_moyo"]
            s["advancement_criteria"]["required_mastered"] = list(s["required_competencies"])
        if s["stage_id"] == "stage.3":
            for cid in ("comp.s3.endgame_basics", "comp.s3.power_balance"):
                if cid not in s["required_competencies"]:
                    s["required_competencies"].append(cid)
            s["recommended_competencies"] = [x for x in s["recommended_competencies"] if x != "comp.s3.power_balance"]
            s["optional_competencies"] = [x for x in s["optional_competencies"] if x != "comp.s3.endgame_basics"]
            if "comp.s3.nakade_killing" not in s["recommended_competencies"]:
                s["recommended_competencies"].append("comp.s3.nakade_killing")
            s["advancement_criteria"]["required_mastered"] = list(s["required_competencies"])
        if s["stage_id"] in ("stage.4", "stage.5"):
            s["review_status"] = "draft"
    save("stages", stages)

    domains = load("skill_domains")
    actual = {}
    for c in comps:
        actual.setdefault(c["domain_id"], set()).add(c["target_stage"])
    for d in domains:
        if d["domain_id"] in actual:
            d["relevant_stages"] = sorted(actual[d["domain_id"]])
    save("skill_domains", domains)
    print(f"competencies={len(comps)} softened={SOFTEN.keys()}")


if __name__ == "__main__":
    main()
