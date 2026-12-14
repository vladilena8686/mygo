#!/usr/bin/env python3
"""Validate the Go knowledge graph: schema-lite checks (driven by schema/*.json
required/enum/pattern), referential integrity, terminology rules, learning-
prerequisite acyclicity, and mechanical SGF replay via llmboard.Board.

Usage: python scripts/validate_graph.py [--root DIR] [--repo DIR]
Exit code 0 = all checks pass.
"""
import argparse, json, re, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_ROOT = HERE.parent


def load_jsonl(path):
    rows = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as e:
            raise SystemExit(f"{path.name}:{i}: invalid JSON: {e}")
    return rows


def schema_checks(records, schema, kind, id_key, errors):
    required = schema.get("required", [])
    props = schema.get("properties", {})
    for rec in records:
        rid = rec.get(id_key, "?")
        for f in required:
            if f not in rec or rec[f] in (None, ""):
                errors.append(f"{kind} {rid}: missing required field {f}")
        for fname, spec in props.items():
            if fname not in rec:
                continue
            val = rec[fname]
            if "enum" in spec and val not in spec["enum"]:
                errors.append(f"{kind} {rid}: {fname}={val!r} not in {spec['enum']}")
            if "pattern" in spec and isinstance(val, str) and not re.match(spec["pattern"], val):
                errors.append(f"{kind} {rid}: {fname}={val!r} fails pattern {spec['pattern']}")
            if spec.get("type") == "array" and "minItems" in spec and isinstance(val, list) and len(val) < spec["minItems"]:
                errors.append(f"{kind} {rid}: {fname} below minItems {spec['minItems']}")


def evidence_ok(rec, sources, errors, kind):
    rid = rec.get("concept_id") or rec.get("term_id") or rec.get("relation_id") or rec.get("example_id") or "?"
    for ev in rec.get("source_evidence", []):
        if ev.get("source_id") not in sources:
            errors.append(f"{kind} {rid}: evidence references unknown source {ev.get('source_id')}")


def replay_example(ex, repo):
    sys.path.insert(0, str(repo))
    from llmboard.game import Board, BLACK, WHITE, sgf_to_vertex
    from llmboard import sgf

    root = sgf.parse_one(ex["sgf"])
    size = ex["board_size"]
    board = Board(size)
    color_map = {"AB": BLACK, "AW": WHITE}
    for prop, color in color_map.items():
        for v in root.props.get(prop, []):
            xy = sgf_to_vertex(v, size)
            if xy is None:
                return [f"{ex['example_id']}: setup vertex {v} out of range"]
            board.place(color, xy[0], xy[1])
    moves = []
    for node in root.walk():
        if node is root:
            continue
        for prop, color in (("B", BLACK), ("W", WHITE)):
            for v in node.props.get(prop, []):
                moves.append((color, v))
    expected = ex["expected_tactical_result"]["expected_captures"]
    errors = []
    if len(moves) != len(expected):
        errors.append(f"{ex['example_id']}: SGF moves {len(moves)} != expected_captures {len(expected)}")
        return errors
    for (color, v), exp in zip(moves, expected):
        xy = sgf_to_vertex(v, size)
        if xy is None:
            errors.append(f"{ex['example_id']}: move {v} out of range")
            continue
        if exp == -1:
            try:
                board.play(color, xy[0], xy[1])
                errors.append(f"{ex['example_id']}: move {v} expected illegal (suicide) but was accepted")
            except ValueError:
                pass
        else:
            try:
                captured = board.play(color, xy[0], xy[1])
            except ValueError as e:
                errors.append(f"{ex['example_id']}: move {v} unexpectedly illegal: {e}")
                break
            if len(captured) != exp:
                errors.append(f"{ex['example_id']}: move {v} captured {len(captured)} != expected {exp}")
    return errors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--repo", default=str(DEFAULT_ROOT.parent))
    args = ap.parse_args()
    root = Path(args.root)
    errors, warnings = [], []

    data = {}
    for name in ("concepts", "terms", "relations", "examples", "sources", "curriculum"):
        data[name] = load_jsonl(root / "data" / f"{name}.jsonl")
    schemas = {}
    for name in ("concept", "term", "relation", "example", "source", "curriculum"):
        schemas[name] = json.loads((root / "schema" / f"{name}.schema.json").read_text(encoding="utf-8"))

    schema_checks(data["concepts"], schemas["concept"], "concept", "concept_id", errors)
    schema_checks(data["terms"], schemas["term"], "term", "term_id", errors)
    schema_checks(data["relations"], schemas["relation"], "relation", "relation_id", errors)
    schema_checks(data["examples"], schemas["example"], "example", "example_id", errors)
    schema_checks(data["sources"], schemas["source"], "source", "source_id", errors)
    schema_checks(data["curriculum"], schemas["curriculum"], "curriculum", "concept_id", errors)

    def uniq(records, key, kind):
        seen = {}
        for r in records:
            v = r.get(key)
            if v in seen:
                errors.append(f"duplicate {kind} id {v}")
            seen[v] = r
        return seen

    concepts = uniq(data["concepts"], "concept_id", "concept")
    terms = uniq(data["terms"], "term_id", "term")
    relations = uniq(data["relations"], "relation_id", "relation")
    examples = uniq(data["examples"], "example_id", "example")
    sources = uniq(data["sources"], "source_id", "source")
    uniq(data["curriculum"], "concept_id", "curriculum")

    for t in data["terms"]:
        if t["associated_concept_id"] not in concepts:
            errors.append(f"term {t['term_id']}: unknown concept {t['associated_concept_id']}")
        evidence_ok(t, sources, errors, "term")
        if t["language"] != "zh" and t["term_type"] == "canonical" and t["translation_status"] == "descriptive_only":
            errors.append(f"term {t['term_id']}: descriptive_only gloss must not be a canonical term")

    # duplicate canonical surface+lang across concepts: allowed only if all partial/ambiguous
    canon = {}
    for t in data["terms"]:
        if t["term_type"] != "canonical":
            continue
        key = (t["normalized_form"].casefold(), t["language"])
        canon.setdefault(key, []).append(t)
    for key, ts in canon.items():
        if len({t["associated_concept_id"] for t in ts}) > 1:
            if not all(t["translation_status"] in ("partial_equivalent", "ambiguous") for t in ts):
                errors.append(f"duplicate canonical {key} across concepts without partial/ambiguous flag: {[t['term_id'] for t in ts]}")

    for c in data["concepts"]:
        cid = c["concept_id"]
        ct = terms.get(c["canonical_term_id"])
        if ct is None:
            errors.append(f"concept {cid}: canonical_term_id {c['canonical_term_id']} not found")
        elif ct["associated_concept_id"] != cid:
            errors.append(f"concept {cid}: canonical term {ct['term_id']} belongs to {ct['associated_concept_id']}")
        for ref in c.get("related_concepts", []):
            if ref not in concepts:
                errors.append(f"concept {cid}: related_concepts unknown {ref}")
        for ref in c.get("examples", []):
            if ref not in examples:
                errors.append(f"concept {cid}: examples unknown {ref}")
        evidence_ok(c, sources, errors, "concept")
        if c["category"] in ("tactical_technique", "capture_technique"):
            for f in ("preconditions", "success_conditions", "failure_conditions"):
                if not c.get(f):
                    errors.append(f"tactical concept {cid}: {f} must be non-empty")
            if not c.get("mechanism"):
                errors.append(f"tactical concept {cid}: mechanism missing")
        if c.get("review_status") == "approved" and not c.get("source_evidence"):
            errors.append(f"concept {cid}: approved without evidence")

    known_nodes = set(concepts) | set(examples)
    learn_edges = []
    for r in data["relations"]:
        if r["source_id"] not in known_nodes:
            errors.append(f"relation {r['relation_id']}: unknown source {r['source_id']}")
        if r["target_id"] not in known_nodes:
            errors.append(f"relation {r['relation_id']}: unknown target {r['target_id']}")
        evidence_ok(r, sources, errors, "relation")
        if r.get("review_status") == "approved" and not r.get("source_evidence"):
            errors.append(f"relation {r['relation_id']}: approved without evidence")
        if r["relation_type"] == "learning_prerequisite":
            learn_edges.append((r["source_id"], r["target_id"]))

    # learning_prerequisite cycle check (source depends-on target)
    graph = {}
    for s, t in learn_edges:
        graph.setdefault(s, set()).add(t)
    WHITE_, GREY, BLACK_ = 0, 1, 2
    color = {n: WHITE_ for n in list(graph) + [t for _, t in learn_edges]}

    def dfs(n, stack):
        color[n] = GREY
        for m in graph.get(n, ()):  # noqa: B007
            if color.get(m) == GREY:
                errors.append(f"learning_prerequisite cycle: {' -> '.join(stack + [n, m])}")
            elif color.get(m) == WHITE_:
                dfs(m, stack + [n])
        color[n] = BLACK_

    sys.setrecursionlimit(10000)
    for n in list(graph):
        if color.get(n) == WHITE_:
            dfs(n, [])

    for cu in data["curriculum"]:
        if cu["concept_id"] not in concepts:
            errors.append(f"curriculum: unknown concept {cu['concept_id']}")
        for p in cu.get("prerequisite_concepts", []):
            if p not in concepts:
                errors.append(f"curriculum {cu['concept_id']}: unknown prerequisite {p}")
        evidence_ok(cu, sources, errors, "curriculum")

    for ex in data["examples"]:
        for ref in ex["related_concepts"]:
            if ref not in concepts:
                errors.append(f"example {ex['example_id']}: unknown concept {ref}")
        evidence_ok(ex, sources, errors, "example")
        errors.extend(replay_example(ex, Path(args.repo)))

    no_ex = [c["concept_id"] for c in data["concepts"] if not c.get("examples")]
    counts = {k: len(v) for k, v in data.items()}
    print(f"counts: {counts}")
    print(f"concepts without examples: {len(no_ex)}")
    for w in warnings:
        print(f"WARN: {w}")
    if errors:
        print(f"FAIL ({len(errors)} errors):")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("OK: all validation checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
