#!/usr/bin/env python3
"""Tests for go-knowledge/: schema/integrity validation, SGF replay,
terminology resolution (incl. ambiguous/deprecated), retrieval API, DB build.
Run: python test_go_knowledge.py  (or python -m unittest test_go_knowledge)
"""
import importlib.util
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
KG = ROOT / "go-knowledge"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(KG / "scripts"))


def load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


retrieval = load_mod("kg_retrieval", KG / "scripts" / "retrieval.py")
validate = load_mod("kg_validate", KG / "scripts" / "validate_graph.py")
build_db = load_mod("kg_build", KG / "scripts" / "build_database.py")


class TestGraphIntegrity(unittest.TestCase):
    def test_counts(self):
        self.assertGreaterEqual(len(retrieval._load(KG, "concepts")), 119)
        self.assertGreaterEqual(len(retrieval._load(KG, "terms")), 320)

    def test_examples_replay_mechanically(self):
        for ex in retrieval._load(KG, "examples"):
            self.assertEqual(validate.replay_example(ex, ROOT), [], ex["example_id"])


class TestResolveTerm(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = retrieval.KnowledgeGraph(KG)

    def test_dao_pu_seed(self):
        r = self.g.resolve_term("倒扑")
        self.assertFalse(r["ambiguous"])
        self.assertEqual([c["concept_id"] for c in r["candidates"]], ["go.technique.dao_pu"])
        c = r["candidates"][0]
        self.assertEqual(c["canonical_term"]["surface_form"], "倒扑")
        self.assertIn("回提", c["mechanism"] + c["definition_zh"])
        self.assertTrue(c["failure_conditions"])

    def test_snapback_en_resolves_same_concept(self):
        r = self.g.resolve_term("snapback", "en")
        self.assertEqual([c["concept_id"] for c in r["candidates"]], ["go.technique.dao_pu"])

    def test_squeeze_not_wedge(self):
        r = self.g.resolve_term("squeeze", "en")
        ids = [c["concept_id"] for c in r["candidates"]]
        self.assertEqual(ids, ["go.technique.squeeze"])
        self.assertNotIn("go.technique.wedge", ids)
        self.assertTrue(r["deprecated_warnings"])

    def test_contact_play_ambiguous(self):
        r = self.g.resolve_term("contact play", "en")
        self.assertTrue(r["ambiguous"])
        self.assertEqual({c["concept_id"] for c in r["candidates"]},
                         {"go.technique.contact_kao", "go.technique.contact_peng"})

    def test_traditional_dao_pu(self):
        r = self.g.resolve_term("倒撲")
        self.assertEqual([c["concept_id"] for c in r["candidates"]], ["go.technique.dao_pu"])


class TestRetrievalAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = retrieval.KnowledgeGraph(KG)

    def test_explain_technique(self):
        e = self.g.explain_technique("go.technique.dao_pu")
        self.assertGreaterEqual(len(e["action_sequence"]), 4)
        self.assertTrue(e["distinguishing_features"])
        self.assertGreaterEqual(len(e["examples"]), 4)

    def test_prerequisites(self):
        p = self.g.get_prerequisites("go.technique.dao_pu")
        for expected in ("go.fundamental.qi", "go.technique.throw_in"):
            self.assertIn(expected, p)

    def test_related_bfs(self):
        r = self.g.get_related_concepts("go.technique.dao_pu", depth=2)
        ids = {c["concept_id"] for c in r["concepts"]}
        self.assertIn("go.shape.tiger_mouth", ids)
        self.assertIn("go.fundamental.atari", ids)

    def test_search_positions(self):
        out = self.g.search_positions(["go.technique.dao_pu"], difficulty=2)
        self.assertEqual([e["example_id"] for e in out], ["ex.dao_pu.success", "ex.throw_in.no_snapback"])
        self.assertTrue(all("go.technique.dao_pu" in e["related_concepts"] for e in out))

    def test_wrapper(self):
        from llmboard.go_knowledge import get_graph
        g = get_graph()
        self.assertEqual(g.resolve_term("倒扑")["candidates"][0]["concept_id"], "go.technique.dao_pu")


class TestBuildDatabase(unittest.TestCase):
    def test_build_and_fts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "data").mkdir()
            import shutil
            for f in (KG / "data").glob("*.jsonl"):
                shutil.copy(f, root / "data" / f.name)
            old_argv = sys.argv
            try:
                sys.argv = ["build_database.py", "--root", str(root)]
                self.assertEqual(build_db.main(), 0)
            finally:
                sys.argv = old_argv
            db = sqlite3.connect(root / "build" / "graph.db")
            n = db.execute("SELECT count(*) FROM concepts").fetchone()[0]
            self.assertGreaterEqual(n, 119)
            hit = db.execute("SELECT term_id FROM terms_fts WHERE terms_fts MATCH 'snapback'").fetchall()
            self.assertTrue(hit)
            db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
