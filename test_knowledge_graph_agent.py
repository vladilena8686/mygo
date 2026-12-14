#!/usr/bin/env python3
"""内置 Agent 查询知识图谱 (默认关闭) 的完整测试。

覆盖: 设置开关默认关 -> 工具拒绝 (feature_disabled) / 运行时开关实时生效 /
全部 query 操作 / 术语消歧与 deprecated 警示 / CoachAgent 旧路径门控 /
Studio /preferences 后端兼容 / CoachApi 端到端接线 / 前端开关契约。
"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from llmboard.ai_web import Studio
from llmboard.coach_agent import TOOLS as AGENT_TOOLS, CoachAgent
from llmboard.coach_context import CoachContext
from llmboard.coach_store import CoachError, CoachStore
from llmboard.coach_tools import build_registry
from llmboard.game import GameError
from llmboard.server import Hub

ROOT = Path(__file__).resolve().parent
ALLOW = {"mode": "teaching", "state": "ready", "allow_answer": True, "max_hint_level": 2}


class RegistryToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = CoachStore(Path(self.temp.name))
        self.addCleanup(self.store.close)
        self.ctx = CoachContext(self.store)
        self.flag = {"on": False}

    def _registry(self, **kw):
        return build_registry(self.store, self.ctx, **kw)

    def _call(self, registry, args):
        return registry.get("query_knowledge_graph")["handler"](args, ALLOW)

    def test_tool_registered(self):
        reg = self._registry()
        names = [s["function"]["name"] for s in reg.schemas("coach")]
        self.assertIn("query_knowledge_graph", names)
        tool = reg.get("query_knowledge_graph")
        self.assertTrue(callable(tool["handler"]))

    def test_default_off_without_getter(self):
        reg = self._registry()
        with self.assertRaises(CoachError) as bad:
            self._call(reg, {"operation": "resolve_term", "term": "倒扑"})
        self.assertEqual(bad.exception.code, "feature_disabled")

    def test_off_with_false_getter(self):
        reg = self._registry(knowledge_graph_enabled=lambda: False)
        with self.assertRaises(CoachError) as bad:
            self._call(reg, {"operation": "resolve_term", "term": "倒扑"})
        self.assertEqual(bad.exception.code, "feature_disabled")

    def test_runtime_toggle_takes_effect_without_rebuild(self):
        reg = self._registry(knowledge_graph_enabled=lambda: self.flag["on"])
        with self.assertRaises(CoachError):
            self._call(reg, {"operation": "resolve_term", "term": "倒扑"})
        self.flag["on"] = True
        out = self._call(reg, {"operation": "resolve_term", "term": "倒扑"})
        self.assertEqual(out["candidates"][0]["concept_id"], "go.technique.dao_pu")
        self.flag["on"] = False
        with self.assertRaises(CoachError) as bad:
            self._call(reg, {"operation": "resolve_term", "term": "倒扑"})
        self.assertEqual(bad.exception.code, "feature_disabled")

    def test_bool_getter_true(self):
        reg = self._registry(knowledge_graph_enabled=True)
        out = self._call(reg, {"operation": "resolve_term", "term": "倒扑"})
        self.assertEqual(len(out["candidates"]), 1)

    def test_resolve_snapback_en(self):
        reg = self._registry(knowledge_graph_enabled=True)
        out = self._call(reg, {"operation": "resolve_term", "term": "snapback", "language": "en"})
        self.assertEqual(out["candidates"][0]["concept_id"], "go.technique.dao_pu")
        self.assertIn("回提", out["candidates"][0]["mechanism"] + out["candidates"][0]["definition_zh"])

    def test_squeeze_deprecated_warning_not_wedge(self):
        reg = self._registry(knowledge_graph_enabled=True)
        out = self._call(reg, {"operation": "resolve_term", "term": "squeeze", "language": "en"})
        ids = [c["concept_id"] for c in out["candidates"]]
        self.assertEqual(ids, ["go.technique.squeeze"])
        self.assertNotIn("go.technique.wedge", ids)
        self.assertTrue(out["deprecated_warnings"])

    def test_explain_technique(self):
        reg = self._registry(knowledge_graph_enabled=True)
        out = self._call(reg, {"operation": "explain_technique", "concept_id": "go.technique.dao_pu"})
        self.assertGreaterEqual(len(out["action_sequence"]), 4)
        self.assertTrue(out["failure_conditions"])
        self.assertTrue(any(e["example_id"] == "ex.dao_pu.success" for e in out["examples"]))

    def test_search_terms_and_prerequisites(self):
        reg = self._registry(knowledge_graph_enabled=True)
        hits = self._call(reg, {"operation": "search_terms", "query": "倒扑"})
        self.assertTrue(any(t["concept_id"] == "go.technique.dao_pu" for t in hits["terms"]))
        pre = self._call(reg, {"operation": "get_prerequisites", "concept_id": "go.technique.dao_pu"})
        self.assertIn("go.fundamental.qi", pre["prerequisites"])
        self.assertIn("go.technique.throw_in", pre["prerequisites"])

    def test_examples_and_positions_and_related(self):
        reg = self._registry(knowledge_graph_enabled=True)
        exs = self._call(reg, {"operation": "get_examples", "concept_id": "go.technique.ladder"})
        self.assertGreaterEqual(exs["count"], 1)
        self.assertIn("SZ[13]", exs["examples"][0]["sgf"])
        pos = self._call(reg, {"operation": "search_positions", "concept_ids": ["go.technique.dao_pu"], "difficulty": 2})
        self.assertIn("ex.dao_pu.success", [e["example_id"] for e in pos["examples"]])
        rel = self._call(reg, {"operation": "related", "concept_id": "go.technique.dao_pu"})
        self.assertIn("go.shape.tiger_mouth", rel["related_concept_ids"])

    def test_invalid_requests(self):
        reg = self._registry(knowledge_graph_enabled=True)
        for args, code in [
            ({}, "invalid_request"),
            ({"operation": "bogus"}, "invalid_request"),
            ({"operation": "resolve_term"}, "invalid_request"),
            ({"operation": "search_terms"}, "invalid_request"),
            ({"operation": "search_positions"}, "invalid_request"),
            ({"operation": "explain_technique", "concept_id": "go.nope.missing"}, "resource_missing"),
            ({"operation": "get_concept", "concept_id": "go.nope.missing"}, "resource_missing"),
        ]:
            with self.assertRaises(CoachError) as bad:
                self._call(reg, args)
            self.assertEqual(bad.exception.code, code, args)


class CoachAgentLegacyTests(unittest.TestCase):
    def _agent(self, enabled_marker):
        return CoachAgent(records=Mock(), root=ROOT, client=Mock(), knowledge_graph_enabled=enabled_marker)

    def test_tool_declared(self):
        names = [t["function"]["name"] for t in AGENT_TOOLS]
        self.assertIn("query_knowledge_graph", names)
        spec = [t for t in AGENT_TOOLS if t["function"]["name"] == "query_knowledge_graph"][0]
        ops = spec["function"]["parameters"]["properties"]["operation"]["enum"]
        self.assertIn("resolve_term", ops)

    def test_default_off(self):
        agent = self._agent(None)
        out = agent.call_tool("query_knowledge_graph", {"operation": "resolve_term", "term": "倒扑"})
        self.assertEqual(out.get("code"), "feature_disabled")

    def test_enabled_resolves(self):
        agent = self._agent(True)
        out = agent.call_tool("query_knowledge_graph", {"operation": "resolve_term", "term": "倒扑"})
        self.assertEqual(out["candidates"][0]["concept_id"], "go.technique.dao_pu")

    def test_enabled_unknown_concept(self):
        agent = self._agent(lambda: True)
        out = agent.call_tool("query_knowledge_graph",
                              {"operation": "explain_technique", "concept_id": "go.nope.x"})
        self.assertEqual(out.get("code"), "resource_missing")


class StudioPreferenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.hub = Hub(Path(self.temp.name), state_file=False)
        self.studio = Studio(self.hub)

    def test_default_off_in_overview(self):
        self.assertFalse(self.studio._overview()["knowledge_graph_enabled"])

    def test_toggle_on_and_off_persists(self):
        out = self.studio.post(["preferences"], {"knowledge_graph_enabled": True}, "test")
        self.assertTrue(out["knowledge_graph_enabled"])
        self.assertTrue(self.studio.data["knowledge_graph_enabled"])
        out = self.studio.post(["preferences"], {"knowledge_graph_enabled": False}, "test")
        self.assertFalse(out["knowledge_graph_enabled"])

    def test_identity_only_still_works_and_keeps_flag(self):
        self.studio.post(["preferences"], {"knowledge_graph_enabled": True}, "test")
        out = self.studio.post(["preferences"], {"identity": "测试棋手"}, "test")
        self.assertEqual(out["identity"], "测试棋手")
        self.assertTrue(out["knowledge_graph_enabled"])

    def test_invalid_payloads(self):
        with self.assertRaises(GameError):
            self.studio.post(["preferences"], {"knowledge_graph_enabled": "yes"}, "test")
        with self.assertRaises(GameError):
            self.studio.post(["preferences"], {}, "test")
        with self.assertRaises(GameError):
            self.studio.post(["preferences"], {"identity": 123}, "test")


class CoachApiWiringTests(unittest.TestCase):
    def test_settings_switch_controls_both_agent_paths(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            hub = Hub(Path(tmp), state_file=False)
            studio = Studio(hub)
            from llmboard.coach_api import CoachApi, LazyAgent
            api = CoachApi(studio)
            try:
                # 不走 LazyAgent.agent() (会构造真模型客户端): 直接用其接线好的开关 getter。
                agent = CoachAgent(records=Mock(), root=Path(tmp), client=Mock(),
                                   knowledge_graph_enabled=LazyAgent(api)._kg_on)
                # 默认关闭: registry 工具拒绝
                tool = api.registry.get("query_knowledge_graph")
                with self.assertRaises(CoachError) as bad:
                    tool["handler"]({"operation": "resolve_term", "term": "倒扑"}, ALLOW)
                self.assertEqual(bad.exception.code, "feature_disabled")
                # 旧 Agent 路径同样拒绝
                out = agent.call_tool("query_knowledge_graph", {"operation": "resolve_term", "term": "倒扑"})
                self.assertEqual(out.get("code"), "feature_disabled")
                # 在设置中开启 (走真实 preferences 后端) 后两条路径立刻可用
                studio.post(["preferences"], {"knowledge_graph_enabled": True}, "test")
                out = tool["handler"]({"operation": "resolve_term", "term": "倒扑"}, ALLOW)
                self.assertEqual(out["candidates"][0]["concept_id"], "go.technique.dao_pu")
                out2 = agent.call_tool("query_knowledge_graph", {"operation": "resolve_term", "term": "倒扑"})
                self.assertEqual(out2["candidates"][0]["concept_id"], "go.technique.dao_pu")
            finally:
                api.store.close()


class FrontendContractTests(unittest.TestCase):
    def test_settings_checkbox_default_off(self):
        html = (ROOT / "web" / "ai.html").read_text(encoding="utf-8")
        self.assertIn('id="pref-knowledge-graph"', html)
        self.assertIn("默认关闭", html)
        js = (ROOT / "web" / "ai.js").read_text(encoding="utf-8")
        self.assertIn("pref-knowledge-graph", js)
        self.assertIn("knowledge_graph_enabled", js)
        self.assertIn('api("/preferences", {knowledge_graph_enabled: enabled})', js)


if __name__ == "__main__":
    unittest.main(verbosity=2)
