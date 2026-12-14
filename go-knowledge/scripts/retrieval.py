#!/usr/bin/env python3
"""Retrieval API for other agents (spec section 13).

KnowledgeGraph loads canonical JSONL (not the SQLite build, so it stays
usable without building). resolve_term is exact/alias-first: it never
translates a surface form into English and then guesses a similar concept.
Ambiguous and deprecated matches are reported explicitly.
"""
import json
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _data_path(root, name):
    # Workspace-only datasets may include exercises that cannot be redistributed.
    local = Path(root) / "local-data" / f"{name}.jsonl"
    return local if local.is_file() else Path(root) / "data" / f"{name}.jsonl"


def _load(root, name):
    path = _data_path(root, name)
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def _norm(s):
    return "".join(str(s).split()).casefold().replace("-", "").replace("'", "").replace("’", "")


class KnowledgeGraph:
    def __init__(self, root=None):
        root = Path(root) if root else ROOT
        self.concepts = {c["concept_id"]: c for c in _load(root, "concepts")}
        self.terms = {t["term_id"]: t for t in _load(root, "terms")}
        self.relations = _load(root, "relations")
        self.examples = {e["example_id"]: e for e in _load(root, "examples")}
        self.sources = {s["source_id"]: s for s in _load(root, "sources")}
        self.curriculum = {c["concept_id"]: c for c in _load(root, "curriculum")}
        # Learning progression layer (optional files; absent on older checkouts)
        def _opt(name):
            p = _data_path(root, name)
            return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()] if p.exists() else []
        self.learning_paths = {p["path_id"]: p for p in _opt("learning_paths")}
        self.stages = {s["stage_id"]: s for s in _opt("stages")}
        self.skill_domains = {d["domain_id"]: d for d in _opt("skill_domains")}
        self.competencies = {c["competency_id"]: c for c in _opt("competencies")}
        self.objectives = _opt("objectives")
        self.assessments = {a["competency_id"]: a for a in _opt("assessments")}
        self.curriculum_relations = _opt("curriculum_relations")
        self.rank_mappings = {m["stage_id"]: m for m in _opt("rank_mappings")}
        self._term_index = {}
        for t in self.terms.values():
            for key_src in {_norm(t["surface_form"]), _norm(t["normalized_form"])}:
                self._term_index.setdefault(key_src, []).append(t)

    # --- terminology ---
    def search_terms(self, query, language=None):
        """Exact normalized match first, then substring fallback. Deprecated hits flagged."""
        q = _norm(query)
        exact = [t for t in self._term_index.get(q, []) if language is None or t["language"] == language]
        if exact:
            return exact
        out = []
        for t in self.terms.values():
            if language and t["language"] != language:
                continue
            if q in _norm(t["surface_form"]) or q in _norm(t["normalized_form"]):
                out.append(t)
        return out

    def resolve_term(self, surface_form, language=None, context=None):
        """Resolve a surface form to concept(s). Returns dict with candidates,
        ambiguity flag, deprecated warnings, and full context per candidate."""
        hits = [t for t in self._term_index.get(_norm(surface_form), [])
                if language is None or t["language"] == language]
        deprecated = [t for t in hits if t["term_type"] == "deprecated"]
        live = [t for t in hits if t["term_type"] != "deprecated"]
        warnings = []
        for t in deprecated:
            warnings.append(f"deprecated term {t['surface_form']!r} is NOT an equivalent of its associated concept ({t['associated_concept_id']}): {t['usage_notes']}")
        concept_ids = sorted({t["associated_concept_id"] for t in live})
        candidates = []
        for cid in concept_ids:
            c = self.concepts[cid]
            cts = [t for t in live if t["associated_concept_id"] == cid]
            candidates.append({
                "concept_id": cid,
                "matched_terms": cts,
                "canonical_term": self.terms.get(c["canonical_term_id"]),
                "definition_zh": c["definition_zh"],
                "definition_en": c["definition_en"],
                "mechanism": c["mechanism"],
                "preconditions": c["preconditions"],
                "success_conditions": c["success_conditions"],
                "failure_conditions": c["failure_conditions"],
                "related_concepts": c["related_concepts"],
                "examples": [self.examples[e] for e in c["examples"] if e in self.examples],
                "source_evidence": c["source_evidence"],
            })
        return {
            "query": surface_form,
            "ambiguous": len(concept_ids) > 1,
            "candidates": candidates,
            "deprecated_warnings": warnings,
            "context": context,
        }

    # --- concepts ---
    def get_concept(self, concept_id):
        return self.concepts.get(concept_id)

    def get_relations(self, concept_id, relation_types=None):
        out = [r for r in self.relations
               if (r["source_id"] == concept_id or r["target_id"] == concept_id)
               and (relation_types is None or r["relation_type"] in relation_types)]
        return out

    def get_related_concepts(self, concept_id, depth=1):
        """BFS over typed relations (both directions labelled). depth>=1."""
        seen = {concept_id: 0}
        edges = []
        q = deque([concept_id])
        while q:
            node = q.popleft()
            d = seen[node]
            if d >= depth:
                continue
            for r in self.relations:
                nxt = None
                if r["source_id"] == node:
                    nxt = r["target_id"]
                elif r["target_id"] == node:
                    nxt = r["source_id"]
                if nxt and nxt in self.concepts and nxt not in seen:
                    seen[nxt] = d + 1
                    edges.append(r)
                    q.append(nxt)
        seen.pop(concept_id, None)
        return {"concepts": [self.concepts[c] for c in seen], "relations": edges}

    def get_prerequisites(self, concept_id):
        """Educational prerequisites only (learning_prerequisite + curriculum)."""
        out = {r["target_id"] for r in self.relations
               if r["source_id"] == concept_id and r["relation_type"] == "learning_prerequisite"}
        cu = self.curriculum.get(concept_id)
        if cu:
            out.update(cu.get("prerequisite_concepts", []))
        return sorted(out)

    def get_examples(self, concept_id, difficulty=None):
        c = self.concepts.get(concept_id, {})
        ids = c.get("examples", [])
        out = [self.examples[i] for i in ids if i in self.examples]
        if difficulty is not None:
            out = [e for e in out if e["difficulty"] == difficulty]
        return out

    def explain_technique(self, concept_id):
        c = self.concepts.get(concept_id)
        if c is None:
            return None
        return {
            "concept_id": concept_id,
            "definition_zh": c["definition_zh"],
            "definition_en": c["definition_en"],
            "mechanism": c["mechanism"],
            "action_sequence": c.get("action_sequence", []),
            "preconditions": c["preconditions"],
            "success_conditions": c["success_conditions"],
            "failure_conditions": c["failure_conditions"],
            "countermeasures": c["countermeasures"],
            "distinguishing_features": c.get("distinguishing_features", []),
            "common_misconceptions": c["common_misconceptions"],
            "examples": self.get_examples(concept_id),
            "source_evidence": c["source_evidence"],
        }

    def search_positions(self, concept_ids, difficulty=None):
        wanted = set(concept_ids)
        out = [e for e in self.examples.values()
               if wanted.issubset(set(e["related_concepts"]))
               and (difficulty is None or e["difficulty"] == difficulty)]
        return sorted(out, key=lambda e: e["example_id"])

    # --- learning progression layer ---
    def get_learning_path(self, path_id):
        return self.learning_paths.get(path_id)

    def get_stage(self, stage_id):
        return self.stages.get(stage_id)

    def get_stage_tree(self, stage_id):
        """Hierarchical projection: stage -> domains present -> competencies (with tier)."""
        stage = self.stages.get(stage_id)
        if stage is None:
            return None
        tier_of = {}
        for tier, key in (("required", "required_competencies"), ("recommended", "recommended_competencies"), ("optional", "optional_competencies")):
            for cid in stage.get(key, []):
                tier_of[cid] = tier
        by_domain = {}
        for cid, tier in tier_of.items():
            c = self.competencies.get(cid)
            if c:
                by_domain.setdefault(c["domain_id"], []).append({**c, "_tier": tier})
        return {
            "stage": stage,
            "rank_mapping": self.rank_mappings.get(stage_id),
            "domains": [{"domain": self.skill_domains.get(did), "competencies": sorted(cs, key=lambda c: c["competency_id"])}
                        for did, cs in sorted(by_domain.items())],
        }

    def get_competencies(self, stage_id=None, domain_id=None):
        out = list(self.competencies.values())
        stage = self.stages.get(stage_id) if stage_id else None
        if stage is not None:
            wanted = set(stage["required_competencies"]) | set(stage["recommended_competencies"]) | set(stage["optional_competencies"])
            out = [c for c in out if c["competency_id"] in wanted]
        if domain_id:
            out = [c for c in out if c["domain_id"] == domain_id]
        return sorted(out, key=lambda c: (c["target_stage"], c["competency_id"]))

    def get_competency(self, competency_id):
        return self.competencies.get(competency_id)

    def get_skill_dependencies(self, competency_id):
        """Direct prerequisites (requires) + dependents (unlocks), via curriculum_relations."""
        req = sorted({r["target_id"] for r in self.curriculum_relations
                      if r["source_id"] == competency_id and r["relation_type"] == "requires"})
        dep = sorted({r["source_id"] for r in self.curriculum_relations
                      if r["target_id"] == competency_id and r["relation_type"] == "requires"})
        return {"prerequisites": req, "dependents": dep}

    def _profile_sets(self, student_profile):
        profile = student_profile or {}
        mastered = set(profile.get("mastered_competency_ids") or profile.get("mastered") or [])
        practiced = set(profile.get("practiced_competency_ids") or profile.get("practiced") or []) - mastered
        return mastered, practiced

    def get_next_learning_objectives(self, student_profile):
        """Next objectives whose prerequisites are satisfied (uneven profiles supported:
        no global stage gate — any competency with all prereqs practiced/mastered qualifies)."""
        mastered, practiced = self._profile_sets(student_profile)
        done = mastered | practiced
        out = []
        for c in sorted(self.competencies.values(), key=lambda x: (x["target_stage"], x["competency_id"])):
            if c["competency_id"] in done:
                continue
            if all(p in done for p in c["prerequisite_competency_ids"]):
                objs = [o for o in self.objectives if o["competency_id"] == c["competency_id"]]
                out.append({"competency": c, "objectives": objs})
        return out[:10]

    def get_assessment_recommendations(self, student_profile):
        mastered, practiced = self._profile_sets(student_profile)
        out = []
        for cid in sorted(practiced):
            c = self.competencies.get(cid)
            if c:
                out.append({"competency": c, "assessment": self.assessments.get(cid),
                            "reason": "已练习未掌握：建议考核确认 practiced→mastered"})
        for item in self.get_next_learning_objectives(student_profile)[:3]:
            c = item["competency"]
            out.append({"competency": c, "assessment": self.assessments.get(c["competency_id"]),
                        "reason": "前置已满足：开始学习前先做入门考核（introduced 确认）"})
        return out[:10]

    def get_remediation_recommendations(self, student_profile):
        """Missing prerequisites for competencies the student has practiced/mastered
        (gaps revealed by uneven profiles), plus their concept-level curriculum."""
        mastered, practiced = self._profile_sets(student_profile)
        gaps = {}
        for cid in mastered | practiced:
            c = self.competencies.get(cid)
            if not c:
                continue
            for pre in c["prerequisite_competency_ids"]:
                if pre not in mastered and pre not in practiced:
                    gaps.setdefault(pre, []).append(cid)
        out = []
        for pre, needed_by in sorted(gaps.items()):
            p = self.competencies.get(pre)
            if p:
                out.append({"competency": p, "needed_by": needed_by,
                            "concept_curriculum": [self.curriculum.get(x) for x in p["related_concept_ids"] if x in self.curriculum]})
        return out
