#!/usr/bin/env python3
"""Build derived curriculum records from competencies + stages:
objectives.jsonl, assessments.jsonl, curriculum_relations.jsonl.
Deterministic projection: re-run after editing competencies/stages.
Manual cross-links live in EXTRA_RELATIONS below."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "data"

ASSESS_TYPE = {
    "dom.rules_mechanics": "problem_solving",
    "dom.tactical_reading": "explained_variation",
    "dom.shape_tesuji": "position_judgment",
    "dom.life_death": "problem_solving",
    "dom.opening": "position_judgment",
    "dom.strategy": "position_judgment",
    "dom.endgame": "counting_task",
    "dom.review_self_improvement": "game_review",
}

EXTRA_RELATIONS = [
    ("crel.x.net_alternative_ladder", "comp.s2.chase_captures", "alternative_to", "comp.s1.ladder_counting",
     "存在征子断点时枷吃替代征子追杀", "src.research.learn_to_play_go"),
    ("crel.x.snapback_reinforces_eye", "comp.s2.throw_snapback", "reinforces", "comp.s1.true_false_eye",
     "扑造假眼强化真假眼判定", "src.senseis.throw_in"),
    ("crel.x.counting_before_ladder", "comp.s0.count_liberties", "recommended_before", "comp.s1.ladder_counting",
     "长程教学序：先数气再系统学征子（机制先修另见 requires）", "src.research.graded_problems"),
    ("crel.x.review_develops_judgment", "comp.s4.systematic_review", "develops", "comp.s3.power_balance",
     "复盘驱动攻守平衡判断改进", "src.research.review_ai"),
    ("crel.x.race_unlocks_squeeze", "comp.s3.capturing_race_count", "unlocks", "comp.s4.squeeze_connectdie",
     "对杀计数达标后解锁滚包挤气", "src.research.graded_problems"),
    ("crel.x.endgame_reinforces_counting", "comp.s5.endgame_counting", "reinforces", "comp.s3.capturing_race_count",
     "官子swing计数与对杀紧气步数互证", "src.research.sl_beginner_study"),
]


def load(name):
    return [json.loads(l) for l in (ROOT / f"{name}.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]


def save(name, rows):
    (ROOT / f"{name}.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def main():
    comps = load("competencies")
    stages = load("stages")
    concepts = {c["concept_id"]: c for c in load("concepts")}
    objectives, assessments, relations = [], [], []
    for c in comps:
        short = c["competency_id"].replace("comp.", "")
        for i, text in enumerate(c["learning_objectives"], 1):
            objectives.append({
                "objective_id": f"obj.{short}.o{i}",
                "competency_id": c["competency_id"],
                "description": text,
                "performance_expectation": c["mastery_criteria"]["practiced"],
                "assessment_method": c["assessment_methods"][0] if c["assessment_methods"] else "problem_solving",
            })
        ex_ids = []
        for cid in c["related_concept_ids"]:
            for e in (concepts.get(cid) or {}).get("examples", []):
                if e not in ex_ids:
                    ex_ids.append(e)
        assessments.append({
            "assessment_id": f"asm.{short}",
            "competency_id": c["competency_id"],
            "assessment_type": ASSESS_TYPE.get(c["domain_id"], "problem_solving"),
            "difficulty": c["difficulty"],
            "evaluation_criteria": c["mastery_criteria"]["practiced"],
            "related_example_ids": ex_ids[:4],
        })
        for pre in c["prerequisite_competency_ids"]:
            relations.append({
                "relation_id": f"crel.req.{c['competency_id'].replace('comp.', '')}.from_{pre.replace('comp.', '')}",
                "source_id": c["competency_id"], "relation_type": "requires", "target_id": pre,
                "conditions": "完成本能力前需先达标前置能力（practiced 以上）",
                "source_evidence": [{"source_id": "src.research.sl_beginner_study", "locator": "https://senseis.xmp.net/?BeginnerStudySection prerequisite ordering"}],
                "review_status": c["review_status"],
            })
        for pre in c.get("soft_prerequisite_ids", []):
            relations.append({
                "relation_id": f"crel.soft.{c['competency_id'].replace('comp.', '')}.from_{pre.replace('comp.', '')}",
                "source_id": pre, "relation_type": "recommended_before", "target_id": c["competency_id"],
                "conditions": "建议先达标（非硬门槛；独立审查后由 requires 降级，见 docs/curriculum_review.md）",
                "source_evidence": [{"source_id": "src.research.sl_beginner_study", "locator": "https://senseis.xmp.net/?BeginnerStudySection"}],
                "review_status": "draft",
            })
        relations.append({
            "relation_id": f"crel.asm.{short}",
            "source_id": c["competency_id"], "relation_type": "assessed_by", "target_id": f"asm.{short}",
            "conditions": "以本能力的 assessment 记录评估掌握三级",
            "source_evidence": [{"source_id": "src.research.review_ai", "locator": "https://senseis.xmp.net/?Review published criteria practice"}],
            "review_status": c["review_status"],
        })
    for s in stages:
        sshort = s["stage_id"].replace("stage.", "")
        relations.append({
            "relation_id": f"crel.contains.path_stage_{sshort}",
            "source_id": "path.beginner_to_strong_amateur", "relation_type": "contains", "target_id": s["stage_id"],
            "conditions": f"阶段 {s['stage_number']} 为学习进程的第 {s['stage_number']} 级",
            "source_evidence": [{"source_id": "src.research.bga_teaching", "locator": "https://www.britgo.org/files/teaching/beginners.pdf"}],
            "review_status": s["review_status"],
        })
        for tier, key in (("required", "required_competencies"), ("recommended", "recommended_competencies"), ("optional", "optional_competencies")):
            for cid in s.get(key, []):
                relations.append({
                    "relation_id": f"crel.contains.{sshort}.{cid.replace('comp.', '')}",
                    "source_id": s["stage_id"], "relation_type": "contains", "target_id": cid,
                    "conditions": f"{tier}（难度{next((c['difficulty'] for c in comps if c['competency_id']==cid), '?')}）",
                    "source_evidence": [{"source_id": "src.research.graded_problems", "locator": "https://senseis.xmp.net/?GradedGoProblemsForBeginners band sequencing"}],
                    "review_status": s["review_status"],
                })
    for rid, src, rtype, tgt, cond, sid in EXTRA_RELATIONS:
        relations.append({
            "relation_id": rid, "source_id": src, "relation_type": rtype, "target_id": tgt,
            "conditions": cond,
            "source_evidence": [{"source_id": sid, "locator": "see sources.jsonl"}],
            "review_status": "draft",
        })
    save("objectives", objectives)
    save("assessments", assessments)
    save("curriculum_relations", relations)
    print(f"objectives={len(objectives)} assessments={len(assessments)} relations={len(relations)}")


if __name__ == "__main__":
    main()
