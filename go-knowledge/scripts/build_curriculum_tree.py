#!/usr/bin/env python3
"""Generate machine-readable curriculum tree (build/curriculum_tree.json)
and a self-contained expandable HTML visualization (build/curriculum_tree.html)
from the JSONL curriculum data. No decorative-only diagram: all content is
projected from data files."""
import html, json
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def load(name):
    return [json.loads(l) for l in (ROOT / "data" / f"{name}.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]


def build_tree():
    paths = load("learning_paths")
    stages = sorted(load("stages"), key=lambda s: s["stage_number"])
    domains = {d["domain_id"]: d for d in load("skill_domains")}
    comps = {c["competency_id"]: c for c in load("competencies")}
    objectives = {}
    for o in load("objectives"):
        objectives.setdefault(o["competency_id"], []).append(o)
    relations = load("curriculum_relations")
    cross = [r for r in relations if r["relation_type"] in ("reinforces", "alternative_to", "unlocks", "develops", "recommended_before")]
    path = paths[0]
    tree = {"path_id": path["path_id"], "title": path["title"], "version": path["version"], "stages": []}
    for s in stages:
        tier_of = {}
        for tier, key in (("required", "required_competencies"), ("recommended", "recommended_competencies"), ("optional", "optional_competencies")):
            for cid in s.get(key, []):
                tier_of[cid] = tier
        by_domain = {}
        for cid, tier in sorted(tier_of.items()):
            c = comps.get(cid)
            if not c:
                continue
            node = {
                "competency_id": cid, "tier": tier, "title": c["title"], "description": c["description"],
                "domain_id": c["domain_id"], "difficulty": c["difficulty"],
                "related_concept_ids": c["related_concept_ids"],
                "prerequisite_competency_ids": c["prerequisite_competency_ids"],
                "learning_objectives": [o["description"] for o in objectives.get(cid, [])],
                "mastery_criteria": c["mastery_criteria"],
            }
            by_domain.setdefault(c["domain_id"], []).append(node)
        tree["stages"].append({
            "stage_id": s["stage_id"], "stage_number": s["stage_number"], "title": s["title"],
            "description": s["description"], "learning_goals": s["learning_goals"],
            "advancement_criteria": s["advancement_criteria"],
            "domains": [{"domain_id": did, "domain_title": domains.get(did, {}).get("title", did), "competencies": cs}
                        for did, cs in sorted(by_domain.items())],
        })
    tree["cross_links"] = cross
    return tree


def render_html(tree):
    def esc(x):
        return html.escape(str(x))

    parts = ["<!DOCTYPE html><html lang='zh'><head><meta charset='utf-8'><title>围棋学习进程树</title>",
             "<style>body{font-family:system-ui,sans-serif;margin:24px;color:#222}details{margin:4px 0 4px 18px}"
             ".tier-required{color:#b00;font-weight:600}.tier-recommended{color:#06c}.tier-optional{color:#888}"
             ".concept{background:#eef;border-radius:4px;padding:0 4px;margin-right:4px;font-size:12px}</style></head><body>",
             f"<h1>{esc(tree['title'])}</h1><p>数据生成：go-knowledge/scripts/build_curriculum_tree.py（勿手改此页）</p>"]
    for st in tree["stages"]:
        adv = st["advancement_criteria"]
        parts.append(f"<details open><summary><b>阶段 {esc(st['stage_number'])}：{esc(st['title'])}</b> — {esc(st['description'])}</summary>")
        parts.append(f"<p>学习目标：{esc('；'.join(st['learning_goals']))}</p>")
        parts.append(f"<p>晋级考核：{esc('；'.join(adv.get('assessment_tasks', [])))}<br>常见失败：{esc('；'.join(adv.get('common_failure_patterns', [])))}<br>补救：{esc(adv.get('remediation', ''))}</p>")
        for d in st["domains"]:
            parts.append(f"<details><summary>{esc(d['domain_title'])}</summary>")
            for c in d["competencies"]:
                concepts = "".join(f"<span class='concept'>{esc(x)}</span>" for x in c["related_concept_ids"])
                objs = "".join(f"<li>{esc(o)}</li>" for o in c["learning_objectives"])
                parts.append(
                    f"<details><summary><span class='tier-{esc(c['tier'])}'>[{esc(c['tier'])}]</span> {esc(c['title'])}（难度{esc(c['difficulty'])}）</summary>"
                    f"<p>{esc(c['description'])}</p><ul>{objs}</ul>"
                    f"<p>掌握：入门={esc(c['mastery_criteria']['introduced'])}；练习={esc(c['mastery_criteria']['practiced'])}；掌握={esc(c['mastery_criteria']['mastered'])}</p>"
                    f"<p>概念：{concepts}</p>"
                    f"<p>前置：{esc(', '.join(c['prerequisite_competency_ids']) or '（无）')}</p></details>")
            parts.append("</details>")
        parts.append("</details>")
    if tree.get("cross_links"):
        parts.append("<h2>跨分支链接</h2><ul>")
        for r in tree["cross_links"]:
            parts.append(f"<li>{esc(r['source_id'])} —[{esc(r['relation_type'])}]→ {esc(r['target_id'])}（{esc(r.get('conditions', ''))}）</li>")
        parts.append("</ul>")
    parts.append("</body></html>")
    return "\n".join(parts)


def main():
    tree = build_tree()
    out = ROOT / "build"
    out.mkdir(parents=True, exist_ok=True)
    (out / "curriculum_tree.json").write_text(json.dumps(tree, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "curriculum_tree.html").write_text(render_html(tree), encoding="utf-8")
    print(f"tree: {len(tree['stages'])} stages, {sum(len(d['competencies']) for s in tree['stages'] for d in s['domains'])} competencies")


if __name__ == "__main__":
    main()
