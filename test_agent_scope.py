"""委派范围、深度、并发上限与目标幂等 (计划 §3.2 MA05/MA07)。

只使用轻量 CoachApi 与脚本/替身, 不连接模型; 重点验证统一创建入口
`create_agent_task_and_run` 与工具入口使用同一套边界。
"""

import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from llmboard.coach_api import CoachApi
from llmboard.coach_store import CoachError


class _FakeStudio:
    def __init__(self, root):
        self.hub = SimpleNamespace(root=Path(root))
        self.records = SimpleNamespace()
        self.quiz = SimpleNamespace()
        self.data = {}
        self.lock = threading.RLock()

    def _client(self, *args, **kwargs):       # pragma: no cover
        raise RuntimeError("测试环境不连接模型")


class DelegationScopeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        with patch.object(CoachApi, "_task_poller_loop",
                          lambda api: api._poller_stop.wait(30)):
            self.api = CoachApi(_FakeStudio(self.root))
        self.api._poller_stop.set()
        self.api._poller.join(timeout=2)
        self.addCleanup(self.api.close)
        self.store = self.api.store
        thread = self.store.create_thread(
            "local", "general", "general", title="范围测试", is_default=1)
        self.thread_id = thread["thread_id"]
        self.starts = []
        self.api._start_task_thread = lambda run_id, task_id: \
            self.starts.append((run_id, task_id))

    def _parent(self, depth=0):
        return self.store.create_agent_task(
            "local", self.thread_id, intent="training_plan", goal="父目标",
            deliverables=[], completion_checks=[], allowed_effects=[
                "read_learning_data", "write_task_drafts",
                "publish_new_course_version"],
            status="running", depth=depth,
            budget={"max_total_tokens": 5_000_000})

    def _create(self, parent, goal="学吃子", course_id="capture"):
        return self.api.create_agent_task_and_run(
            intent="author_course", goal=goal, parent_task=parent,
            constraints={"course_id": course_id}, requested_budget=200_000)

    # ------------------------------------------------------------ 深度
    def test_depth_limit_blocks_further_delegation(self):
        parent = self._parent(depth=2)
        with self.assertRaises(CoachError) as bad:
            self._create(parent)
        self.assertIn("深度", bad.exception.message)
        self.assertEqual([row for row in self.store.agent_tasks(limit=200)
                          if row.get("parent_task_id") == parent["task_id"]], [])

    # ------------------------------------------------------------ 活跃子任务
    def test_active_child_limit_and_duplicate_goal(self):
        parent = self._parent()
        first = self._create(parent, goal="学吃子", course_id="capture")
        duplicate = self._create(parent, goal="学吃子", course_id="capture")
        self.assertTrue(duplicate.get("duplicate"))
        self.assertEqual(duplicate["task_id"], first["task_id"])
        second = self._create(parent, goal="学连接", course_id="connect")
        self.assertNotEqual(second["task_id"], first["task_id"])
        with self.assertRaises(CoachError) as bad:
            self._create(parent, goal="学死活", course_id="life")
        self.assertIn("上限", bad.exception.message)
        children = [row for row in self.store.agent_tasks(limit=200)
                    if row.get("parent_task_id") == parent["task_id"]]
        self.assertEqual(len(children), 2)
        self.assertEqual(len(self.starts), 2)

    def test_duplicate_returns_existing_task_without_new_run(self):
        parent = self._parent()
        first = self._create(parent, goal="学吃子", course_id="capture")
        runs_before = len([run for run in self.store.runs(self.thread_id, limit=50)
                           if run.get("task_id") == first["task_id"]])
        again = self._create(parent, goal="学吃子", course_id="capture")
        runs_after = len([run for run in self.store.runs(self.thread_id, limit=50)
                          if run.get("task_id") == first["task_id"]])
        self.assertEqual(runs_before, runs_after)
        self.assertEqual(again["task_id"], first["task_id"])

    # ------------------------------------------------------------ 意图
    def test_natural_plan_requests_trigger_but_questions_do_not(self):
        detect = self.api._detect_task_intent
        self.assertEqual(
            detect("我刚学围棋，请安排三天学习打吃与逃气，每天 15 分钟。", {})[0],
            "training_plan")
        self.assertEqual(
            detect("帮我制定一周复习方案，优先补先修。", {})[0],
            "training_plan")
        self.assertIsNone(detect("你能制定学习计划吗", {}))
        self.assertIsNone(detect("请安排一下今天的对局", {}))

    def test_high_cache_usage_does_not_false_exhaust_root_budget(self):
        """缓存前缀不应按总量吃预算: 大盘缓存后仍可委派同父的第二个子任务。"""
        parent = self.store.create_agent_task(
            "local", self.thread_id, intent="training_plan", goal="父目标",
            deliverables=[], completion_checks=[], allowed_effects=[
                "read_learning_data", "write_task_drafts",
                "publish_new_course_version"],
            status="running", depth=0,
            budget={"max_total_tokens": 2_000_000})
        first = self.api.create_agent_task_and_run(
            intent="author_course", goal="第一门课", parent_task=parent,
            constraints={"course_id": "first"}, requested_budget=1_900_000)
        self.store.record_model_call(
            "call-cache-heavy", first["task_id"], parent["task_id"],
            usage={"input": 3_000_000, "cached_input": 2_980_000,
                   "output": 2_000, "total_tokens": 3_002_000})
        self.store.update_agent_task(first["task_id"], status="partial")
        self.store.release_task_budget(first["task_id"])
        # 旧口径: total_tokens 3,002,000 > 2,000,000, 误报预算耗尽;
        # 新口径: billable 22,000, 仍有 1,978,000 可分配。
        second = self.api.create_agent_task_and_run(
            intent="author_course", goal="第二门课", parent_task=parent,
            constraints={"course_id": "second"}, requested_budget=1_000_000)
        self.assertNotEqual(second["task_id"], first["task_id"])
        self.assertGreater(second["budget"]["max_total_tokens"], 0)

    def test_scope_conflict_does_not_create_task(self):
        parent = self.store.create_agent_task(
            "local", self.thread_id, intent="answer", goal="只读讨论",
            deliverables=[], completion_checks=[],
            allowed_effects=["read_learning_data"], status="running")
        with self.assertRaises(CoachError) as bad:
            self._create(parent)
        self.assertIn("task_scope_conflict", bad.exception.message)
        self.assertEqual([row for row in self.store.agent_tasks(limit=200)
                          if row.get("parent_task_id") == parent["task_id"]], [])


if __name__ == "__main__":
    unittest.main()
