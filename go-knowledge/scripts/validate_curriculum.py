#!/usr/bin/env python3
"""Validate the learning-progression layer: schemas-lite checks, referential
integrity against existing Concepts/Examples/Sources, tree acyclicity
(contains projection + prerequisite graph), coverage of 8 skill domains,
measurable-objective verb heuristic, difficulty monotonicity report.
Exit 0 = pass (warnings allowed, printed)."""
import argparse, json, re, sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

MEASURABLE = ("标出", "指出", "完成", "数清", "判定", "比较", "说明", "口述", "走完", "写出", "计算", "预判", "识别", "选择", "给出", "列出", "标记", "执行", "验证", "判断", "解释", "归类", "设计", "排出", "说出", "评价", "区分", "复述", "应用", "分析", "放弃", "排序", "记录", "分类", "决定", "归入", "估值", "检查", "下对")


def load(name):
    p = ROOT / "data" / f"{name}.jsonl"
    if not p.exists():
        raise SystemExit(f"missing data file {p}")
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def schema_checks(records, schema_file, id_key, errors):
    schema = json.loads((ROOT / "schema" / schema_file).read_text(encoding="utf-8"))
    for rec in records:
        rid = rec.get(id_key, "?")
        for f in schema.get("required", []):
            if f not in rec or rec[f] in (None, ""):
                errors.append(f"{schema_file} {rid}: missing {f}")
        for fname, spec in schema.get("properties", {}).items():
            if fname not in rec:
                continue
            if "enum" in spec and rec[fname] not in spec["enum"]:
                errors.append(f"{schema_file} {rid}: {fname}={rec[fname]!r} not in enum")
            if "pattern" in spec and isinstance(rec[fname], str) and not re.match(spec["pattern"], rec[fname]):
                errors.append(f"{schema_file} {rid}: {fname} fails pattern")


def find_cycle(edges, errors, label):
    graph = {}
    nodes = set()
    for s, t in edges:
        graph.setdefault(s, set()).add(t)
        nodes |= {s, t}
    color = {n: 0 for n in nodes}
    sys.setrecursionlimit(10000)

    def dfs(n, stack):
        color[n] = 1
        for m in graph.get(n, ()):
            if color.get(m) == 1:
                errors.append(f"{label} cycle: {' -> '.join(stack + [n, m])}")
            elif color.get(m) == 0:
                dfs(m, stack + [n])
        color[n] = 2

    for n in list(nodes):
        if color[n] == 0:
            dfs(n, [])


def main():
    global ROOT
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(ROOT))
    args = ap.parse_args()
    ROOT = Path(args.root)
    errors, warnings = [], []

    paths = load("learning_paths")
    stages = load("stages")
    domains = load("skill_domains")
    comps = load("competencies")
    objectives = load("objectives")
    assessments = load("assessments")
    relations = load("curriculum_relations")
    mappings = load("rank_mappings")
    concepts = {c["concept_id"] for c in load("concepts")}
    examples = {e["example_id"] for e in load("examples")}
    sources = {s["source_id"] for s in load("sources")}

    schema_checks(paths, "learning_path.schema.json", "path_id", errors)
    schema_checks(stages, "stage.schema.json", "stage_id", errors)
    schema_checks(domains, "skill_domain.schema.json", "domain_id", errors)
    schema_checks(comps, "competency.schema.json", "competency_id", errors)
    schema_checks(objectives, "objective.schema.json", "objective_id", errors)
    schema_checks(assessments, "assessment.schema.json", "assessment_id", errors)
    schema_checks(relations, "curriculum_relation.schema.json", "relation_id", errors)
    schema_checks(mappings, "rank_mapping.schema.json", "stage_id", errors)

    def uniq(rows, key, kind):
        seen = {}
        for r in rows:
            if r.get(key) in seen:
                errors.append(f"duplicate {kind} {r.get(key)}")
            seen[r.get(key)] = r
        return seen

    path_ids = uniq(paths, "path_id", "path")
    stage_ids = uniq(stages, "stage_id", "stage")
    domain_ids = uniq(domains, "domain_id", "domain")
    comp_ids = uniq(comps, "competency_id", "competency")
    uniq(objectives, "objective_id", "objective")
    uniq(assessments, "assessment_id", "assessment")
    uniq(relations, "relation_id", "relation")

    def evidence(records, kind, key):
        for r in records:
            for ev in r.get("source_evidence", []):
                if ev.get("source_id") not in sources:
                    errors.append(f"{kind} {r.get(key)}: unknown source {ev.get('source_id')}")

    evidence(paths, "path", "path_id")
    evidence(stages, "stage", "stage_id")
    evidence(comps, "competency", "competency_id")
    evidence(relations, "relation", "relation_id")
    evidence(mappings, "rank_mapping", "stage_id")

    for s in stages:
        if s["path_id"] not in path_ids:
            errors.append(f"stage {s['stage_id']}: unknown path {s['path_id']}")
        for tier in ("required_competencies", "recommended_competencies", "optional_competencies"):
            for cid in s.get(tier, []):
                if cid not in comp_ids:
                    errors.append(f"stage {s['stage_id']}: {tier} unknown competency {cid}")
                elif comp_ids[cid]["target_stage"] != s["stage_number"]:
                    warnings.append(f"stage {s['stage_id']}: {tier} {cid} targets stage {comp_ids[cid]['target_stage']}")
        adv = s.get("advancement_criteria", {})
        for cid in adv.get("required_mastered", []):
            if cid not in s.get("required_competencies", []):
                warnings.append(f"stage {s['stage_id']}: advancement required {cid} not in required_competencies")

    for d in domains:
        for cid in d.get("related_concepts", []):
            if cid not in concepts:
                errors.append(f"domain {d['domain_id']}: unknown concept {cid}")

    for c in comps:
        if c["domain_id"] not in domain_ids:
            errors.append(f"competency {c['competency_id']}: unknown domain {c['domain_id']}")
        for cid in c["related_concept_ids"]:
            if cid not in concepts:
                errors.append(f"competency {c['competency_id']}: unknown concept {cid}")
        for pre in c["prerequisite_competency_ids"]:
            if pre not in comp_ids:
                errors.append(f"competency {c['competency_id']}: unknown prerequisite {pre}")
        for obj in c["learning_objectives"]:
            if not any(v in obj for v in MEASURABLE):
                warnings.append(f"competency {c['competency_id']}: objective may not be measurable: {obj[:40]}")
        mc = c.get("mastery_criteria", {})
        for lvl in ("introduced", "practiced", "mastered"):
            if not mc.get(lvl):
                errors.append(f"competency {c['competency_id']}: mastery_criteria.{lvl} missing")
        mastered_txt = mc.get("mastered", "")
        if not any(ch.isdigit() for ch in mastered_txt) and not any(
                w in mastered_txt for w in ("独立", "未见", "至少", "全部", "完整", "先行")):
            errors.append(f"competency {c['competency_id']}: mastered criteria not measurable (needs number or 独立/未见/至少/全部/完整): {mastered_txt[:50]}")

    # tier/prerequisite inversion: a required competency must not hard-require a non-required one
    tier_of = {}
    for s in stages:
        for tier, key in (("required", "required_competencies"), ("recommended", "recommended_competencies"), ("optional", "optional_competencies")):
            for cid in s.get(key, []):
                tier_of[cid] = tier
    for c in comps:
        if tier_of.get(c["competency_id"]) == "required":
            for pre in c["prerequisite_competency_ids"]:
                if tier_of.get(pre) not in (None, "required"):
                    errors.append(f"tier inversion: required {c['competency_id']} hard-requires {tier_of.get(pre)} {pre}; demote to soft_prerequisite_ids")
    for d in domains:
        actual = sorted({c["target_stage"] for c in comps if c["domain_id"] == d["domain_id"]})
        if sorted(d.get("relevant_stages", [])) != actual:
            warnings.append(f"domain {d['domain_id']}: relevant_stages {d.get('relevant_stages')} != actual competency stages {actual}")

    for o in objectives:
        if o["competency_id"] not in comp_ids:
            errors.append(f"objective {o['objective_id']}: unknown competency")
    for a in assessments:
        if a["competency_id"] not in comp_ids:
            errors.append(f"assessment {a['assessment_id']}: unknown competency")
        for ex in a.get("related_example_ids", []):
            if ex not in examples:
                errors.append(f"assessment {a['assessment_id']}: unknown example {ex}")

    nodes = set(path_ids) | set(stage_ids) | set(domain_ids) | set(comp_ids) | {a["assessment_id"] for a in assessments}
    contains_edges, req_edges = [], []
    for r in relations:
        if r["source_id"] not in nodes or r["target_id"] not in nodes:
            errors.append(f"relation {r['relation_id']}: endpoint not a curriculum node ({r['source_id']} -> {r['target_id']})")
        if r["relation_type"] == "contains":
            contains_edges.append((r["source_id"], r["target_id"]))
        if r["relation_type"] == "requires":
            req_edges.append((r["source_id"], r["target_id"]))
    find_cycle(contains_edges, errors, "contains")
    find_cycle(req_edges, errors, "requires(prerequisite)")

    # coverage: every domain used; every stage has competencies across >=3 domains
    used_domains = Counter(c["domain_id"] for c in comps)
    for d in domain_ids:
        if not used_domains.get(d):
            warnings.append(f"domain {d} has no competencies")
    by_stage = {}
    for c in comps:
        by_stage.setdefault(c["target_stage"], set()).add(c["domain_id"])
    for st in sorted(by_stage):
        if len(by_stage[st]) < 3:
            warnings.append(f"stage {st}: only {len(by_stage[st])} domains covered {sorted(by_stage[st])}")

    # difficulty monotonicity (report only)
    for st in sorted(by_stage):
        ds = [c["difficulty"] for c in comps if c["target_stage"] == st]
        print(f"stage {st}: domains={len(by_stage[st])} difficulty avg={sum(ds)/len(ds):.2f} range={min(ds)}-{max(ds)}")

    for m in mappings:
        if m["stage_id"] not in stage_ids:
            errors.append(f"rank_mapping: unknown stage {m['stage_id']}")

    print(f"counts: paths={len(paths)} stages={len(stages)} domains={len(domains)} competencies={len(comps)} "
          f"objectives={len(objectives)} assessments={len(assessments)} relations={len(relations)} mappings={len(mappings)}")
    for w in warnings:
        print(f"WARN: {w}")
    if errors:
        print(f"FAIL ({len(errors)} errors):")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("OK: curriculum validation passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
