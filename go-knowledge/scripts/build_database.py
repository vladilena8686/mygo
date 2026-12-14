#!/usr/bin/env python3
"""Build build/graph.db (SQLite + FTS5) from data/*.jsonl. JSONL stays canonical."""
import argparse, json, sqlite3, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def load(root, name):
    return [json.loads(l) for l in (Path(root) / "data" / f"{name}.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(ROOT))
    args = ap.parse_args()
    root = Path(args.root)
    out = root / "build" / "graph.db"
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    db = sqlite3.connect(out)
    db.execute("CREATE TABLE concepts (concept_id TEXT PRIMARY KEY, category TEXT, canonical_term_id TEXT, definition_zh TEXT, definition_en TEXT, payload TEXT)")
    db.execute("CREATE TABLE terms (term_id TEXT PRIMARY KEY, surface_form TEXT, normalized_form TEXT, language TEXT, term_type TEXT, associated_concept_id TEXT, translation_status TEXT, payload TEXT)")
    db.execute("CREATE TABLE relations (relation_id TEXT PRIMARY KEY, source_id TEXT, relation_type TEXT, target_id TEXT, payload TEXT)")
    db.execute("CREATE TABLE examples (example_id TEXT PRIMARY KEY, board_size INT, player_to_move TEXT, difficulty INT, validation_status TEXT, payload TEXT)")
    db.execute("CREATE TABLE sources (source_id TEXT PRIMARY KEY, title TEXT, url TEXT, payload TEXT)")
    db.execute("CREATE TABLE curriculum (concept_id TEXT PRIMARY KEY, payload TEXT)")
    db.execute("CREATE VIRTUAL TABLE terms_fts USING fts5(surface_form, normalized_form, usage_notes, term_id UNINDEXED, associated_concept_id UNINDEXED)")
    for c in load(root, "concepts"):
        db.execute("INSERT INTO concepts VALUES (?,?,?,?,?,?)", (c["concept_id"], c["category"], c["canonical_term_id"], c["definition_zh"], c["definition_en"], json.dumps(c, ensure_ascii=False)))
    for t in load(root, "terms"):
        db.execute("INSERT INTO terms VALUES (?,?,?,?,?,?,?,?)", (t["term_id"], t["surface_form"], t["normalized_form"], t["language"], t["term_type"], t["associated_concept_id"], t["translation_status"], json.dumps(t, ensure_ascii=False)))
        db.execute("INSERT INTO terms_fts VALUES (?,?,?,?,?)", (t["surface_form"], t["normalized_form"], t.get("usage_notes", ""), t["term_id"], t["associated_concept_id"]))
    for r in load(root, "relations"):
        db.execute("INSERT INTO relations VALUES (?,?,?,?,?)", (r["relation_id"], r["source_id"], r["relation_type"], r["target_id"], json.dumps(r, ensure_ascii=False)))
    for e in load(root, "examples"):
        db.execute("INSERT INTO examples VALUES (?,?,?,?,?,?)", (e["example_id"], e["board_size"], e["player_to_move"], e["difficulty"], e["validation_status"], json.dumps(e, ensure_ascii=False)))
    for s in load(root, "sources"):
        db.execute("INSERT INTO sources VALUES (?,?,?,?)", (s["source_id"], s["title"], s.get("url", ""), json.dumps(s, ensure_ascii=False)))
    for cu in load(root, "curriculum"):
        db.execute("INSERT INTO curriculum VALUES (?,?)", (cu["concept_id"], json.dumps(cu, ensure_ascii=False)))
    # learning progression layer
    db.execute("CREATE TABLE learning_paths (path_id TEXT PRIMARY KEY, payload TEXT)")
    db.execute("CREATE TABLE stages (stage_id TEXT PRIMARY KEY, path_id TEXT, stage_number INT, payload TEXT)")
    db.execute("CREATE TABLE skill_domains (domain_id TEXT PRIMARY KEY, payload TEXT)")
    db.execute("CREATE TABLE competencies (competency_id TEXT PRIMARY KEY, domain_id TEXT, target_stage INT, difficulty INT, payload TEXT)")
    db.execute("CREATE TABLE objectives (objective_id TEXT PRIMARY KEY, competency_id TEXT, payload TEXT)")
    db.execute("CREATE TABLE assessments (assessment_id TEXT PRIMARY KEY, competency_id TEXT, payload TEXT)")
    db.execute("CREATE TABLE curriculum_relations (relation_id TEXT PRIMARY KEY, source_id TEXT, relation_type TEXT, target_id TEXT, payload TEXT)")
    db.execute("CREATE TABLE rank_mappings (stage_id TEXT PRIMARY KEY, payload TEXT)")
    for name, table, key in (("learning_paths", "learning_paths", "path_id"), ("skill_domains", "skill_domains", "domain_id")):
        for r in load(root, name):
            db.execute(f"INSERT INTO {table} VALUES (?,?)", (r[key], json.dumps(r, ensure_ascii=False)))
    for s in load(root, "stages"):
        db.execute("INSERT INTO stages VALUES (?,?,?,?)", (s["stage_id"], s["path_id"], s["stage_number"], json.dumps(s, ensure_ascii=False)))
    for c in load(root, "competencies"):
        db.execute("INSERT INTO competencies VALUES (?,?,?,?,?)", (c["competency_id"], c["domain_id"], c["target_stage"], c["difficulty"], json.dumps(c, ensure_ascii=False)))
    for o in load(root, "objectives"):
        db.execute("INSERT INTO objectives VALUES (?,?,?)", (o["objective_id"], o["competency_id"], json.dumps(o, ensure_ascii=False)))
    for a in load(root, "assessments"):
        db.execute("INSERT INTO assessments VALUES (?,?,?)", (a["assessment_id"], a["competency_id"], json.dumps(a, ensure_ascii=False)))
    for r in load(root, "curriculum_relations"):
        db.execute("INSERT INTO curriculum_relations VALUES (?,?,?,?,?)", (r["relation_id"], r["source_id"], r["relation_type"], r["target_id"], json.dumps(r, ensure_ascii=False)))
    for m in load(root, "rank_mappings"):
        db.execute("INSERT INTO rank_mappings VALUES (?,?)", (m["stage_id"], json.dumps(m, ensure_ascii=False)))
    db.commit()
    n = db.execute("SELECT (SELECT count(*) FROM concepts)+(SELECT count(*) FROM terms)+(SELECT count(*) FROM relations)+(SELECT count(*) FROM examples)").fetchone()[0]
    db.close()
    print(f"built {out} ({n} core rows)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
