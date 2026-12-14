"""Thin integration wrapper: expose go-knowledge/ retrieval API to llmboard.

The knowledge graph lives in <repo>/go-knowledge (JSONL canonical data plus
scripts/retrieval.py). This module loads that retrieval module by path and
caches a single KnowledgeGraph instance. It does not alter existing app
behaviour; agents may opt in via get_graph().
"""
import importlib.util
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_GRAPH = None


def get_graph(root=None):
    global _GRAPH
    if _GRAPH is not None and root is None:
        return _GRAPH
    kg_root = Path(root) if root else (_REPO / "go-knowledge")
    spec = importlib.util.spec_from_file_location("go_knowledge_retrieval", kg_root / "scripts" / "retrieval.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    graph = mod.KnowledgeGraph(kg_root)
    if root is None:
        _GRAPH = graph
    return graph


def _compact_example(ex):
    return {
        "example_id": ex["example_id"],
        "difficulty": ex["difficulty"],
        "sgf": ex["sgf"],
        "expected_captures": ex["expected_tactical_result"].get("expected_captures"),
        "result_zh": ex["expected_tactical_result"].get("description_zh"),
        "source_type": ex["source_type"],
        "related_concepts": ex["related_concepts"],
    }


def query(operation, params=None):
    """Run one knowledge-graph query operation for agent tools.

    Raises ValueError('invalid_request: ...') for bad/missing params and
    KeyError(concept_id) for unknown concepts. Callers gate on the settings
    switch before calling; this function itself does not check it.
    """
    params = params or {}
    graph = get_graph()
    op = str(operation or "").strip()
    if op == "resolve_term":
        term = str(params.get("term") or "").strip()
        if not term:
            raise ValueError("invalid_request: resolve_term 需要 term")
        lang = params.get("language") or None
        result = graph.resolve_term(term, lang)
        return {
            "operation": op, "term": term, "ambiguous": result["ambiguous"],
            "deprecated_warnings": result["deprecated_warnings"],
            "candidates": [{
                "concept_id": c["concept_id"],
                "canonical_term": (c["canonical_term"] or {}).get("surface_form"),
                "matched_translation_status": [t.get("translation_status") for t in c["matched_terms"]],
                "definition_zh": c["definition_zh"],
                "definition_en": c["definition_en"],
                "mechanism": c["mechanism"],
                "preconditions": c["preconditions"],
                "success_conditions": c["success_conditions"],
                "failure_conditions": c["failure_conditions"],
                "examples": [e["example_id"] for e in c["examples"]][:5],
            } for c in result["candidates"]],
        }
    if op == "explain_technique":
        cid = str(params.get("concept_id") or "").strip()
        if not cid:
            raise ValueError("invalid_request: explain_technique 需要 concept_id")
        out = graph.explain_technique(cid)
        if out is None:
            raise KeyError(cid)
        out["examples"] = [_compact_example(e) for e in out["examples"][:3]]
        return {"operation": op, **out}
    if op == "search_terms":
        q = str(params.get("query") or "").strip()
        if not q:
            raise ValueError("invalid_request: search_terms 需要 query")
        hits = graph.search_terms(q, params.get("language") or None)
        return {"operation": op, "query": q, "count": len(hits), "terms": [{
            "term_id": t["term_id"], "surface_form": t["surface_form"], "language": t["language"],
            "term_type": t["term_type"], "translation_status": t["translation_status"],
            "concept_id": t["associated_concept_id"],
        } for t in hits[:20]]}
    if op == "get_concept":
        cid = str(params.get("concept_id") or "").strip()
        c = graph.get_concept(cid)
        if c is None:
            raise KeyError(cid)
        return {"operation": op, "concept_id": cid, "category": c["category"],
                "definition_zh": c["definition_zh"], "definition_en": c["definition_en"],
                "mechanism": c["mechanism"], "knowledge_status": c["knowledge_status"],
                "review_status": c["review_status"],
                "canonical_term_id": c["canonical_term_id"],
                "related_concepts": c["related_concepts"], "examples": c["examples"]}
    if op == "get_prerequisites":
        cid = str(params.get("concept_id") or "").strip()
        if cid not in graph.concepts:
            raise KeyError(cid)
        return {"operation": op, "concept_id": cid, "prerequisites": graph.get_prerequisites(cid)}
    if op == "get_examples":
        cid = str(params.get("concept_id") or "").strip()
        if cid not in graph.concepts:
            raise KeyError(cid)
        diff = params.get("difficulty")
        exs = graph.get_examples(cid, int(diff) if diff is not None else None)
        return {"operation": op, "concept_id": cid, "count": len(exs),
                "examples": [_compact_example(e) for e in exs[:5]]}
    if op == "search_positions":
        cids = [str(x) for x in (params.get("concept_ids") or [])]
        if not cids:
            raise ValueError("invalid_request: search_positions 需要 concept_ids")
        diff = params.get("difficulty")
        exs = graph.search_positions(cids, int(diff) if diff is not None else None)
        return {"operation": op, "concept_ids": cids, "count": len(exs),
                "examples": [_compact_example(e) for e in exs[:5]]}
    if op == "related":
        cid = str(params.get("concept_id") or "").strip()
        if cid not in graph.concepts:
            raise KeyError(cid)
        try:
            depth = int(params.get("depth") or 1)
        except (TypeError, ValueError):
            raise ValueError("invalid_request: depth 必须是整数")
        depth = max(1, min(depth, 2))
        out = graph.get_related_concepts(cid, depth)
        return {"operation": op, "concept_id": cid, "depth": depth,
                "related_concept_ids": sorted(c["concept_id"] for c in out["concepts"]),
                "relations": [{"relation_id": r["relation_id"], "type": r["relation_type"],
                                "source_id": r["source_id"], "target_id": r["target_id"]}
                               for r in out["relations"][:30]]}
    if op == "learning_path":
        path_id = str(params.get("path_id") or "path.beginner_to_strong_amateur")
        path = graph.get_learning_path(path_id)
        if path is None:
            raise KeyError(path_id)
        stages = []
        for s in sorted(graph.stages.values(), key=lambda x: x["stage_number"]):
            if s["path_id"] != path_id:
                continue
            stages.append({"stage_id": s["stage_id"], "stage_number": s["stage_number"], "title": s["title"],
                           "required_competencies": s["required_competencies"],
                           "recommended_competencies": s["recommended_competencies"],
                           "rank_mapping": (graph.rank_mappings.get(s["stage_id"]) or {}).get("systems")})
        return {"operation": op, "path": path, "stages": stages}
    if op == "stage_competencies":
        sid = str(params.get("stage_id") or "").strip()
        if not sid:
            raise ValueError("invalid_request: stage_competencies 需要 stage_id")
        tree = graph.get_stage_tree(sid)
        if tree is None:
            raise KeyError(sid)
        return {"operation": op, "stage_id": sid,
                "stage": {"title": tree["stage"]["title"], "description": tree["stage"]["description"],
                          "advancement_criteria": tree["stage"]["advancement_criteria"]},
                "domains": [{"domain_id": d["domain"]["domain_id"] if d["domain"] else None,
                             "competencies": [{"competency_id": c["competency_id"], "title": c["title"],
                                               "tier": c["_tier"], "difficulty": c["difficulty"],
                                               "related_concept_ids": c["related_concept_ids"]}
                                              for c in d["competencies"]]}
                            for d in tree["domains"]]}
    if op == "next_objectives":
        mastered = params.get("mastered_competency_ids") or params.get("mastered") or []
        practiced = params.get("practiced_competency_ids") or params.get("practiced") or []
        profile = {"mastered": list(mastered), "practiced": list(practiced)}
        nxt = graph.get_next_learning_objectives(profile)
        return {"operation": op, "profile": profile, "count": len(nxt), "next": [{
            "competency_id": item["competency"]["competency_id"], "title": item["competency"]["title"],
            "target_stage": item["competency"]["target_stage"],
            "objectives": [o["description"] for o in item["objectives"]],
        } for item in nxt]}
    if op == "remediation":
        mastered = params.get("mastered_competency_ids") or params.get("mastered") or []
        practiced = params.get("practiced_competency_ids") or params.get("practiced") or []
        gaps = graph.get_remediation_recommendations({"mastered": list(mastered), "practiced": list(practiced)})
        return {"operation": op, "count": len(gaps), "gaps": [{
            "competency_id": g["competency"]["competency_id"], "title": g["competency"]["title"],
            "needed_by": g["needed_by"],
        } for g in gaps]}
    raise ValueError(f"invalid_request: 未知操作 {op!r}；可用: resolve_term, explain_technique, "
                     "search_terms, get_concept, get_prerequisites, get_examples, search_positions, related, "
                     "learning_path, stage_competencies, next_objectives, remediation")
