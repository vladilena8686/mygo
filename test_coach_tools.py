"""教练教学工具 (coach_tools) 的测试: 盘面事实、数气、学习事件与课程进度。"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from llmboard.coach_context import CoachContext
from llmboard.coach_store import CoachError, CoachStore
from llmboard.coach_tools import build_registry, group_facts, load_board

# 9 路: 黑一子 (D6) 只有一口气 (D5), 白三子围住 C6/E6/D7 三面。
SGF_ATARI = "(;GM[1]FF[4]SZ[9]KM[5.5]RU[Chinese]AB[dd]AW[cd][ed][dc])"
# 9 路: 黑一子 (D6) 还剩两口气 (D5/E6)。
SGF_TWO_LIBS = "(;GM[1]FF[4]SZ[9]KM[0]RU[Chinese]AB[dd]AW[cd][dc])"


class StubAgent:
    """替身: 记录教练工具被调用时的参数与 scope。"""

    def __init__(self):
        self.seen = []

    def call_tool(self, name, args, scope=None):
        self.seen.append((name, args, scope))
        return {"tool": name, "scope": scope}


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = CoachStore(self.root)
        self.addCleanup(self.store.close)
        self.ctx = CoachContext(self.store)
        self.registry = build_registry(self.store, self.ctx)

    def _call(self, name, args, allow=None):
        tool = self.registry.get(name)
        return tool["handler"](args, allow or {"mode": "teaching", "state": "ready",
                                               "allow_answer": True, "max_hint_level": 2})

    def test_course_generation_brief_is_minimal(self):
        # MC-23: 委派只传备课必要字段, 不把记忆/历史/杂项参数带给作者。
        captured = {}

        def fake_create(**kwargs):
            captured.update(kwargs)
            return {"task_id": "child-1", "run_id": "run-1", "thread_id": "t-1", "budget": {}}

        api = SimpleNamespace(create_agent_task_and_run=fake_create)
        registry = build_registry(self.store, self.ctx, api=api)
        registry.get("request_course_generation")["handler"](
            {"title": "枷吃课", "goal": "学会枷吃", "concept_ids": ["shackle"],
             "memory": {"daily_minutes": 15}, "history": ["旧对话"],
             "user_preferences": {"board": 9}},
            {"model_config": {"model": "go:muse"}, "run_id": "coach-run"})
        self.assertEqual(captured["intent"], "author_course")
        allowed = {"title", "concept_ids", "prerequisites", "slide_range",
                   "evidence_required", "course_id"}
        self.assertLessEqual(set(captured["constraints"]), allowed)
        self.assertLessEqual(set(captured["extra_request"]),
                             allowed | {"goal"})
        self.assertEqual(captured["constraints"]["title"], "枷吃课")
        self.assertNotIn("memory", captured["constraints"])

    def test_course_generation_inherits_coach_model_and_parent_run(self):
        api = SimpleNamespace(start_generation=Mock(return_value={"run_id": "author-run"}),
                              generation_report=Mock(return_value={"status": "succeeded"}))
        registry = build_registry(self.store, self.ctx, api=api)
        config = {"model": "go:muse", "effort": "low"}
        registry.get("request_course_generation")["handler"](
            {"title": "提子课", "goal": "会提子"}, {"model_config": config, "run_id": "coach-run"})
        request = api.start_generation.call_args.args[0]
        self.assertEqual(request["model_config"], config)
        self.assertEqual(request["parent_run_id"], "coach-run")

    # ------------------------------------------------------------ 盘面
    def test_load_board_reads_an_inline_sgf(self):
        game, board, meta = load_board({"sgf": SGF_ATARI})
        self.assertEqual(board.size, 9)
        self.assertEqual(meta["turn"], 1)          # BLACK
        self.assertEqual(game.root.get("KM"), "5.5")

    def test_load_board_rejects_an_empty_reference(self):
        with self.assertRaises(CoachError) as bad:
            load_board({})
        self.assertEqual(bad.exception.code, "resource_missing")

    def test_load_board_rejects_a_broken_sgf(self):
        with self.assertRaises(CoachError) as bad:
            load_board({"sgf": "这不是 SGF"})
        self.assertEqual(bad.exception.code, "resource_missing")

    # ------------------------------------------------------------ 数气
    def test_group_facts_counts_the_last_liberty(self):
        _game, board, _meta = load_board({"sgf": SGF_ATARI})
        facts = group_facts(board, "D6")
        self.assertFalse(facts["empty"])
        self.assertEqual(facts["color"], "b")
        self.assertEqual(facts["stones"], ["D6"])
        self.assertEqual(facts["liberties"], ["D5"])
        self.assertEqual(facts["liberty_count"], 1)
        self.assertTrue(facts["in_atari"])

    def test_group_facts_counts_two_liberties(self):
        _game, board, _meta = load_board({"sgf": SGF_TWO_LIBS})
        facts = group_facts(board, "D6")
        self.assertEqual(facts["stones"], ["D6"])
        self.assertEqual(sorted(facts["liberties"]), ["D5", "E6"])
        self.assertEqual(facts["liberty_count"], 2)
        self.assertFalse(facts["in_atari"])

    def test_group_facts_on_an_empty_point(self):
        _game, board, _meta = load_board({"sgf": SGF_ATARI})
        facts = group_facts(board, "A1")
        self.assertTrue(facts["empty"])
        self.assertEqual(facts["stones"], [])

    def test_group_facts_accepts_sgf_coordinates(self):
        _game, board, _meta = load_board({"sgf": SGF_ATARI})
        self.assertEqual(group_facts(board, "dd")["coord"], "dd")
        self.assertEqual(group_facts(board, "dd")["liberty_count"], 1)

    def test_group_facts_rejects_a_bad_coordinate(self):
        _game, board, _meta = load_board({"sgf": SGF_ATARI})
        with self.assertRaises(CoachError) as bad:
            group_facts(board, "Z99")
        self.assertEqual(bad.exception.code, "resource_missing")

    # ------------------------------------------------------------ 位置
    def test_get_position_reports_the_basic_facts(self):
        out = self._call("get_position", {"board_ref": {"sgf": SGF_ATARI}})
        self.assertEqual(out["size"], 9)
        self.assertEqual(out["turn"], "b")
        self.assertEqual(out["stones"], 4)
        self.assertEqual(out["komi"], "5.5")
        self.assertIsNone(out["ko"])

    def test_get_position_can_inspect_a_group(self):
        out = self._call("get_position", {"board_ref": {"sgf": SGF_ATARI}, "coord": "D6"})
        self.assertEqual(out["target"]["liberty_count"], 1)

    def test_inspect_groups_checks_several_points(self):
        out = self._call("inspect_groups", {"board_ref": {"sgf": SGF_ATARI},
                                            "targets": ["D6", "A1"]})
        self.assertEqual(len(out["groups"]), 2)
        self.assertTrue(out["groups"][1]["empty"])

    # ------------------------------------------------------------ 学习事件
    def test_submit_learning_event_is_idempotent(self):
        args = {"request_id": "req-01", "kind": "exercise",
                "concept_ids": ["liberties"], "payload": {"correct": True, "hint_level": 0}}
        first = self._call("submit_learning_event", args)
        second = self._call("submit_learning_event", args)
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["event_id"], second["event_id"])
        self.assertEqual(len(self.store.learning_events("local")), 1)

    def test_submit_learning_event_requires_a_request_id(self):
        with self.assertRaises(CoachError) as bad:
            self._call("submit_learning_event", {"kind": "exercise"})
        self.assertEqual(bad.exception.code, "resource_missing")

    # ------------------------------------------------------------ 上下文
    def test_learning_context_returns_the_label(self):
        out = self._call("get_learning_context", {"context_ref": {"record_id": "g-1",
                                                                  "move_number": 43}})
        self.assertEqual(out["label"], "棋谱 g-1 · 第 43 手")
        self.assertEqual(out["disclosure"]["mode"], "teaching")

    def test_learner_summary_lists_concepts_and_events(self):
        self._call("submit_learning_event", {"request_id": "req-1", "kind": "exercise",
                                              "concept_ids": ["liberties"],
                                              "payload": {"correct": True}})
        self.store.update_concept_progress("local", "liberties", attempts=1, first_correct=1)
        out = self._call("get_learner_summary", {})
        self.assertEqual(len(out["concepts"]), 1)
        self.assertEqual(out["concepts"][0]["concept_id"], "liberties")
        self.assertEqual(len(out["recent_events"]), 1)

    def test_course_progress_needs_an_enrollment(self):
        with self.assertRaises(CoachError) as bad:
            self._call("get_course_progress", {"enrollment_id": "enr-none"})
        self.assertEqual(bad.exception.code, "resource_missing")

    def test_course_progress_reads_the_enrollment(self):
        thread = self.ctx.resolve(kind="course", enrollment_id="enr-1")["thread"]
        enrollment = self.store.create_enrollment("local", "capture-beginner", 1,
                                                  thread["thread_id"])
        self.store.create_activity(thread["thread_id"], kind="slide",
                                   enrollment_id=enrollment["enrollment_id"])
        out = self._call("get_course_progress",
                         {"enrollment_id": enrollment["enrollment_id"]})
        self.assertEqual(out["enrollment"]["course_id"], "capture-beginner")
        self.assertEqual(len(out["activities"]), 1)

    # ------------------------------------------------------------ 既有工具
    def test_existing_coach_tools_are_registered_when_an_agent_is_given(self):
        agent = StubAgent()
        registry = build_registry(self.store, self.ctx, agent=agent, scope={"platform": "野狐"})
        self.assertIn("list_records", registry.names("coach"))
        self.assertIn("write_note", registry.names("coach"))
        out = registry.get("list_records")["handler"]({}, {"mode": "teaching"})
        self.assertEqual(out["tool"], "list_records")
        self.assertEqual(agent.seen[0][2], {"platform": "野狐"})

    def test_registry_exposes_the_expected_tools(self):
        names = self.registry.names("coach")
        for name in ("get_learning_context", "get_learner_summary", "get_position",
                     "inspect_groups", "submit_learning_event", "get_course_progress"):
            self.assertIn(name, names)


if __name__ == "__main__":
    unittest.main()
