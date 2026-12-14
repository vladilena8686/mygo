"""中断、重启与恢复的回归测试 (计划 §3.2 MA08/MA09/MA10、§5.1)。

每个用例从隔离工作区启动一个轻量 CoachApi; 需要模拟重启时关闭后在同一目录
重建。模型调用全部用脚本/替身, 不连接真实服务。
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


class AgentRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.api = self._new_api()
        self.addCleanup(self.api.close)
        thread = self.api.store.create_thread(
            "local", "general", "general", title="恢复测试", is_default=1)
        self.thread_id = thread["thread_id"]

    def _new_api(self):
        with patch.object(CoachApi, "_task_poller_loop",
                          lambda api: api._poller_stop.wait(30)):
            api = CoachApi(_FakeStudio(self.root))
        api._poller_stop.set()
        if getattr(api, "_poller", None) is not None:
            api._poller.join(timeout=2)
        return api

    def _restart(self):
        self.api.close()
        self.api = self._new_api()
        self.addCleanup(self.api.close)
        return self.api

    def _task(self, status="running", intent="training_plan", goal="恢复任务"):
        return self.api.store.create_agent_task(
            "local", self.thread_id, intent=intent, goal=goal,
            deliverables=[], completion_checks=[], allowed_effects=[],
            status=status, budget={"max_total_tokens": 100_000})

    def _run(self, task, status="running", model_config=None):
        run = self.api.store.create_run(
            self.thread_id, role="coach", backend="api",
            model_config=model_config or {"model": "opencode-go:deepseek-v4.1-flash",
                                          "effort": "max"},
            task_id=task["task_id"], budget={})
        self.api.store.update_run(run["run_id"], status=status)
        self.api.store.update_agent_task(task["task_id"], current_run_id=run["run_id"])
        return self.api.store.run(run["run_id"])

    # ------------------------------------------------------------ 重启恢复
    def test_restart_marks_running_task_partial_and_keeps_drafts_and_usage(self):
        task = self._task(status="running")
        run = self._run(task)
        self.api.store.save_draft(task["task_id"], "course-spec", kind="course-spec",
                                  content={"title": "保留的草稿"})
        self.api.store.add_agent_task_usage(task["task_id"], {"input": 60, "output": 40})
        restarted = self._restart()
        fresh = restarted.store.agent_task(task["task_id"])
        self.assertEqual(fresh["status"], "partial")
        self.assertEqual(restarted.store.run(run["run_id"])["status"], "recoverable")
        drafts = restarted.store.drafts(task["task_id"])
        self.assertEqual(drafts[0]["artifact_id"], "course-spec")
        self.assertEqual(fresh["usage"]["input"], 60)
        self.assertEqual(fresh["usage"]["output"], 40)

    def test_resume_keeps_model_usage_budget_and_run_chain(self):
        task = self._task(status="partial")
        run = self._run(task, status="recoverable")
        self.api.store.add_agent_task_usage(task["task_id"], {"input": 60, "output": 40})
        task = self.api.store.agent_task(task["task_id"])
        starts = []

        def fake_start(run_id, task_id):
            starts.append((run_id, task_id))

        self.api._start_task_thread = fake_start
        result = self.api._agent_task_resume(task["task_id"], {})
        self.assertTrue(result["resumed"])
        self.assertEqual(len(starts), 1)
        fresh = self.api.store.agent_task(task["task_id"])
        self.assertEqual(fresh["usage"]["input"], 60)
        self.assertEqual(fresh["budget"]["max_total_tokens"], 100_000)
        successor = self.api.store.run(result["run_id"])
        self.assertEqual(successor["parent_run_id"], run["run_id"])
        self.assertEqual(successor["model_config"]["model"],
                         "opencode-go:deepseek-v4.1-flash")
        self.assertEqual(successor["model_config"]["effort"], "max")

    def test_resume_after_cancel_is_refused(self):
        task = self._task(status="cancelled")
        with self.assertRaises(CoachError) as bad:
            self.api._agent_task_resume(task["task_id"], {})
        self.assertEqual(bad.exception.code, "revision_conflict")
        self.assertIn("cancelled", str(bad.exception))

    # ------------------------------------------------------------ 取消幂等
    def test_cancel_is_idempotent_and_never_overwrites_success(self):
        task = self._task(status="running")
        self.assertTrue(self.api.store.cancel_agent_task(task["task_id"]))
        self.assertFalse(self.api.store.cancel_agent_task(task["task_id"]))
        done = self._task(status="succeeded")
        self.assertFalse(self.api.store.cancel_agent_task(done["task_id"]))
        self.assertEqual(self.api.store.agent_task(done["task_id"])["status"],
                         "succeeded")

    def test_cancel_releases_budget_and_reaches_grandchildren(self):
        root = self._task(status="running")
        child = self.api.store.create_agent_task(
            "local", self.thread_id, intent="answer", goal="子", status="waiting_task",
            parent_task_id=root["task_id"], depth=1)
        grandchild = self.api.store.create_agent_task(
            "local", self.thread_id, intent="answer", goal="孙", status="running",
            parent_task_id=child["task_id"], depth=2)
        self.api.store.reserve_task_budget(grandchild["task_id"], root["task_id"], 500)
        self.api._cancel_task_tree(root["task_id"])
        for task_id in (root["task_id"], child["task_id"], grandchild["task_id"]):
            self.assertEqual(self.api.store.agent_task(task_id)["status"], "cancelled")
        self.assertEqual(self.api.store.budget_reservation(
            grandchild["task_id"])["status"], "released")

    # ------------------------------------------------------------ 恢复后只消费一次
    def test_restart_then_poll_consumes_waiting_result_once(self):
        parent = self._task(status="waiting_task", goal="父")
        child = self.api.store.create_agent_task(
            "local", self.thread_id, intent="author_course", goal="子", status="running",
            parent_task_id=parent["task_id"], depth=1)
        self.api.store.update_agent_task(
            child["task_id"], status="succeeded",
            result={"published_course": {"course_id": "capture", "version": 1}})
        self.api.store.update_agent_task(
            parent["task_id"], status="waiting_task",
            result={"waiting_on": {"kind": "agent_task",
                                   "task_id": child["task_id"]}})
        restarted = self._restart()
        starts = []

        def fake_start(run_id, task_id):
            starts.append((run_id, task_id))

        restarted._start_task_thread = fake_start
        restarted._sync_waiting_task(restarted.store.agent_task(parent["task_id"]))
        restarted._sync_waiting_task(restarted.store.agent_task(parent["task_id"]))
        self.assertEqual(len(starts), 1, starts)
        fresh = restarted.store.agent_task(parent["task_id"])
        self.assertEqual(fresh["status"], "running")
        self.assertIn(child["task_id"], fresh["result"]["child_results"])

    def test_cancel_leaves_success_intact_but_cleans_reservation(self):
        done = self._task(status="succeeded")
        self.api.store.reserve_task_budget(done["task_id"], done["task_id"], 400)
        self.api._cancel_task_tree(done["task_id"])
        self.assertEqual(self.api.store.agent_task(done["task_id"])["status"],
                         "succeeded")
        self.assertEqual(self.api.store.budget_reservation(
            done["task_id"])["status"], "released")

    def test_missing_waiting_child_enters_needs_review_with_diagnosis(self):
        parent = self._task(status="waiting_task", goal="缺失子任务")
        self.api.store.update_agent_task(
            parent["task_id"], status="waiting_task",
            result={"waiting_on": {"kind": "agent_task",
                                   "task_id": "atask-does-not-exist"}})
        self.api._sync_waiting_task(
            self.api.store.agent_task(parent["task_id"]))
        fresh = self.api.store.agent_task(parent["task_id"])
        self.assertEqual(fresh["status"], "needs_review")
        self.assertIn("不存在", fresh["error"])
        self.assertTrue(any(event.get("type") == "task.updated"
                            and (event.get("payload") or {}).get("reason")
                            == "waiting_object_missing"
                            for event in self.api.store.agent_task_events(
                                parent["task_id"])))
        # 诊断是幂等的: 再次轮询不再重复写事件。
        before = len(self.api.store.agent_task_events(parent["task_id"]))
        self.api._sync_waiting_task(fresh)
        self.assertEqual(len(self.api.store.agent_task_events(parent["task_id"])),
                         before)

    def test_missing_waiting_kind_enters_needs_review(self):
        task = self._task(status="waiting_task", goal="坏等待对象")
        self.api.store.update_agent_task(
            task["task_id"], result={"waiting_on": {}})
        self.api._sync_waiting_task(self.api.store.agent_task(task["task_id"]))
        fresh = self.api.store.agent_task(task["task_id"])
        self.assertEqual(fresh["status"], "needs_review")
        self.assertIn("等待对象", fresh["error"])

    def test_terminal_task_reservation_released_on_restart(self):
        task = self._task(status="succeeded")
        self.api.store.reserve_task_budget(task["task_id"], task["task_id"], 700)
        self.assertEqual(self.api.store.budget_reservation(task["task_id"])["status"],
                         "active")
        restarted = self._restart()
        self.assertEqual(restarted.store.budget_reservation(task["task_id"])["status"],
                         "released")

    # ------------------------------------------------------------ 幂等工具操作
    def test_operation_replay_after_restart_keeps_one_result(self):
        task = self._task(status="running")
        run = self._run(task)
        key = f"{run['run_id']}:call-1:write_note"
        first, created = self.api.store.begin_operation(
            run["run_id"], self.thread_id, "write_note", {"text": "一次"},
            idempotency_key=key)
        self.assertTrue(created)
        self.api.store.finish_operation(first["operation_id"], {"ok": True})
        restarted = self._restart()
        again, created_again = restarted.store.begin_operation(
            run["run_id"], self.thread_id, "write_note", {"text": "一次"},
            idempotency_key=key)
        self.assertFalse(created_again)
        self.assertEqual(again["operation_id"], first["operation_id"])


if __name__ == "__main__":
    unittest.main()
