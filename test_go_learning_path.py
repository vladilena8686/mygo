#!/usr/bin/env python3
"""Learning-progression layer tests: validator, retrieval API, student-profile
logic (uneven skills), tree generation, agent-tool ops under the same switch.
Run: python -m unittest test_go_learning_path
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
KG = ROOT / "go-knowledge"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(KG / "scripts"))

from retrieval import KnowledgeGraph  # noqa: E402
import build_curriculum_tree  # noqa: E402


class ValidatorTests(unittest.TestCase):
    def test_validate_curriculum_passes(self):
        r = subprocess.run([sys.executable, str(KG / "scripts" / "validate_curriculum.py")],
                           capture_output=True, text=True, cwd=ROOT, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK: curriculum validation passed", r.stdout)


class RetrievalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = KnowledgeGraph(KG)

    def test_path_and_stage(self):
        p = self.g.get_learning_path("path.beginner_to_strong_amateur")
        self.assertIsNotNone(p)
        s = self.g.get_stage("stage.2")
        self.assertEqual(s["stage_number"], 2)
        self.assertEqual(len(s["required_competencies"]), 4)

    def test_stage_tree_tiers(self):
        tree = self.g.get_stage_tree("stage.2")
        tiers = {c["competency_id"]: c["_tier"] for d in tree["domains"] for c in d["competencies"]}
        self.assertEqual(tiers["comp.s2.throw_snapback"], "required")
        self.assertEqual(tiers["comp.s2.opening_moyo"], "required")
        self.assertEqual(tiers["comp.s2.shape_repair"], "recommended")
        self.assertIsNotNone(tree["rank_mapping"])

    def test_competencies_by_stage(self):
        cs = self.g.get_competencies(stage_id="stage.0")
        self.assertEqual(len(cs), 6)
        self.assertTrue(all(c["target_stage"] == 0 for c in cs))
        by_dom = self.g.get_competencies(domain_id="dom.life_death")
        self.assertGreaterEqual(len(by_dom), 5)

    def test_dependencies(self):
        c = self.g.get_competency("comp.s1.ladder_counting")
        self.assertIn("go.technique.ladder", c["related_concept_ids"])
        deps = self.g.get_skill_dependencies("comp.s1.ladder_counting")
        self.assertIn("comp.s0.first_capture", deps["prerequisites"])
        self.assertTrue(deps["dependents"])

    def test_next_objectives_empty_profile(self):
        nxt = self.g.get_next_learning_objectives({})
        self.assertEqual([n["competency"]["competency_id"] for n in nxt], ["comp.s0.count_liberties"])
        self.assertEqual(len(nxt[0]["objectives"]), 2)

    def test_next_objectives_after_stage0(self):
        mastered = [c["competency_id"] for c in self.g.get_competencies(stage_id="stage.0")]
        nxt = self.g.get_next_learning_objectives({"mastered_competency_ids": mastered})
        ids = [n["competency"]["competency_id"] for n in nxt]
        self.assertIn("comp.s1.true_false_eye", ids)
        self.assertIn("comp.s1.ladder_counting", ids)

    def test_uneven_profile_remediation(self):
        # 学生学过对杀计数却没掌握其先修 -> remediation 应指出缺口, 而非要求整段重学
        gaps = self.g.get_remediation_recommendations(
            {"practiced_competency_ids": ["comp.s3.capturing_race_count"]})
        gap_ids = [x["competency"]["competency_id"] for x in gaps]
        self.assertIn("comp.s1.ladder_counting", gap_ids)
        self.assertIn("comp.s2.three_shapes_vital", gap_ids)

    def test_assessment_recommendations(self):
        recs = self.g.get_assessment_recommendations(
            {"practiced_competency_ids": ["comp.s0.count_liberties"]})
        self.assertTrue(recs)
        self.assertIsNotNone(recs[0]["assessment"])


class TreeGenerationTests(unittest.TestCase):
    def test_tree_structure(self):
        tree = build_curriculum_tree.build_tree()
        self.assertEqual(len(tree["stages"]), 8)
        total = sum(len(d["competencies"]) for s in tree["stages"] for d in s["domains"])
        self.assertEqual(total, 44)
        self.assertTrue(tree["cross_links"])
        html = build_curriculum_tree.render_html(tree)
        self.assertIn("阶段 0", html)
        self.assertIn("tier-required", html)


class AgentToolTests(unittest.TestCase):
    def setUp(self):
        from llmboard.coach_context import CoachContext
        from llmboard.coach_store import CoachStore
        from llmboard.coach_tools import build_registry
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = CoachStore(Path(self.temp.name))
        self.addCleanup(self.store.close)
        self.ctx = CoachContext(self.store)
        self.build_registry = build_registry

    def _call(self, reg, args):
        return reg.get("query_knowledge_graph")["handler"](args, {"mode": "teaching"})

    def test_learning_ops_gated_off(self):
        from llmboard.coach_store import CoachError
        reg = self.build_registry(self.store, self.ctx, knowledge_graph_enabled=False)
        with self.assertRaises(CoachError) as bad:
            self._call(reg, {"operation": "learning_path"})
        self.assertEqual(bad.exception.code, "feature_disabled")

    def test_learning_ops_enabled(self):
        reg = self.build_registry(self.store, self.ctx, knowledge_graph_enabled=True)
        out = self._call(reg, {"operation": "learning_path"})
        self.assertEqual(len(out["stages"]), 8)
        sc = self._call(reg, {"operation": "stage_competencies", "stage_id": "stage.2"})
        self.assertTrue(sc["domains"])
        nxt = self._call(reg, {"operation": "next_objectives", "mastered_competency_ids": [], "practiced_competency_ids": []})
        self.assertEqual(nxt["next"][0]["competency_id"], "comp.s0.count_liberties")

    def test_remediation_op(self):
        reg = self.build_registry(self.store, self.ctx, knowledge_graph_enabled=True)
        out = self._call(reg, {"operation": "remediation",
                               "practiced_competency_ids": ["comp.s3.capturing_race_count"]})
        ids = [g["competency_id"] for g in out["gaps"]]
        self.assertIn("comp.s1.ladder_counting", ids)


if __name__ == "__main__":
    unittest.main(verbosity=2)
