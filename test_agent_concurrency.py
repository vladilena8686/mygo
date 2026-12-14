"""多智能体并发与恢复的可控竞态测试 (计划 §3.5/§5.1)。

这些用例只验证任务调度本身: 用同步屏障把多个轮询、取消与重启固定在同一
个等待点上, 不调用真实模型。失败时保留可复现的顺序, 作为修改调度逻辑后的
首条回归。
"""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from llmboard.coach_api import CoachApi


class _FakeStudio:
    """CoachApi 所需的最小 studio 替身 (无模型、无网络)。"""

    def __init__(self, root):
        self.hub = SimpleNamespace(root=Path(root))
        self.records = SimpleNamespace()
        self.quiz = SimpleNamespace()
        self.data = {}
        self.lock = threading.RLock()

    def _client(self, *args, **kwargs):       # pragma: no cover - 测试不应调用模型
        raise RuntimeError("测试环境不连接模型")


class AgentConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.api = self._new_api(self.root)
        self.addCleanup(self.api.close)
        self.store = self.api.store
        thread = self.store.create_thread(
            "local", "general", "general", title="并发测试", is_default=1)
        self.thread_id = thread["thread_id"]

    def _new_api(self, root):
        # 构造期间替换轮询循环: 否则后台线程可能在用例安放同步点前自行接续。
        with patch.object(CoachApi, "_task_poller_loop",
                          lambda api: api._poller_stop.wait(30)):
            api = CoachApi(_FakeStudio(root))
        api._poller_stop.set()
        if getattr(api, "_poller", None) is not None:
            api._poller.join(timeout=2)
        return api

    # ------------------------------------------------------------ fixtures
    def _task(self, status="queued", parent=None, result=None, goal="并发任务"):
        task = self.store.create_agent_task(
            "local", self.thread_id, intent="training_plan", goal=goal,
            deliverables=[], completion_checks=[], allowed_effects=[],
            parent_task_id=parent, status=status)
        if result is not None:
            self.store.update_agent_task(task["task_id"], result=result)
        return self.store.agent_task(task["task_id"])

    def _waiting_pair(self, goal="父任务"):
        parent = self._task(goal=goal)
        child = self._task(parent=parent["task_id"], goal="子任务")
        self.store.update_agent_task(
            child["task_id"], status="succeeded",
            result={"published_course": {"course_id": "capture", "version": 1}})
        self.store.update_agent_task(
            parent["task_id"], status="waiting_task",
            result={"waiting_on": {"kind": "agent_task",
                                   "task_id": child["task_id"]}})
        return self.store.agent_task(parent["task_id"]), child

    def _count_threads(self):
        started = []

        def fake_start(run_id, task_id):
            started.append((run_id, task_id))
            return None

        self.api._start_task_thread = fake_start
        return started

    # ------------------------------------------------------------ 恰好接续一次
    def test_concurrent_polls_continue_a_waiting_task_exactly_once(self):
        parent, _child = self._waiting_pair()
        starts = self._count_threads()
        barrier = threading.Barrier(8)
        errors = []

        def poll():
            try:
                barrier.wait(timeout=5)
                self.api._sync_waiting_task(
                    self.store.agent_task(parent["task_id"]))
            except Exception as exc:             # noqa: BLE001 - 汇总到主线程断言
                errors.append(exc)

        threads = [threading.Thread(target=poll) for _ in range(8)]
        for item in threads:
            item.start()
        for item in threads:
            item.join(timeout=15)
        self.assertEqual(errors, [])
        self.assertEqual(len(starts), 1,
                         f"同一等待被接续了 {len(starts)} 次: {starts}")
        runs = [run for run in self.store.runs(self.thread_id, limit=50)
                if run.get("task_id") == parent["task_id"]]
        self.assertEqual(len(runs), 1, runs)
        fresh = self.store.agent_task(parent["task_id"])
        self.assertEqual(fresh["status"], "running")
        self.assertEqual(fresh["current_run_id"], runs[0]["run_id"])

    def test_concurrent_polls_repeat_twenty_rounds_without_duplicates(self):
        # 计划 §5.3: 竞态修复后离线重复至少 20 轮, 每轮只能接续一次。
        for round_index in range(20):
            parent, _child = self._waiting_pair(goal=f"重复第 {round_index} 轮")
            starts = self._count_threads()
            barrier = threading.Barrier(6)
            errors = []

            def poll():
                try:
                    barrier.wait(timeout=5)
                    self.api._sync_waiting_task(
                        self.store.agent_task(parent["task_id"]))
                except Exception as exc:         # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=poll) for _ in range(6)]
            for item in threads:
                item.start()
            for item in threads:
                item.join(timeout=15)
            self.assertEqual(errors, [], round_index)
            self.assertEqual(len(starts), 1,
                             f"第 {round_index} 轮接续 {len(starts)} 次")

    def test_restarted_service_consumes_child_result_once(self):
        parent, _child = self._waiting_pair()
        # 第二个 API 实例模拟重启: 两个进程/线程同时看到同一个等待点。
        other = self._new_api(self.root)
        self.addCleanup(other.close)
        starts = []

        def fake_start(run_id, task_id):
            starts.append((run_id, task_id))

        self.api._start_task_thread = fake_start
        other._start_task_thread = fake_start
        barrier = threading.Barrier(2)

        def poll(api):
            barrier.wait(timeout=5)
            api._sync_waiting_task(
                api.store.agent_task(parent["task_id"]))

        threads = [threading.Thread(target=poll, args=(self.api,)),
                   threading.Thread(target=poll, args=(other,))]
        for item in threads:
            item.start()
        for item in threads:
            item.join(timeout=15)
        self.assertEqual(len(starts), 1, starts)
        events = [event for event in self.store.agent_task_events(parent["task_id"])
                  if event.get("type") == "task.updated"
                  and (event.get("payload") or {}).get("status") == "running"]
        self.assertEqual(len(events), 1, events)

    # ------------------------------------------------------------ 接续失败回退
    def test_failed_continuation_reverts_to_waiting_with_previous_run(self):
        parent, child = self._waiting_pair(goal="接续失败")
        old_run = self.store.create_run(self.thread_id, role="coach",
                                        model_config={"model": "test:fake"},
                                        budget={})
        self.store.update_run(old_run["run_id"], status="failed")
        self.store.update_agent_task(parent["task_id"],
                                     current_run_id=old_run["run_id"])
        with patch.object(self.api, "_continue_task",
                          side_effect=RuntimeError("模拟接续失败")):
            with self.assertRaises(RuntimeError):
                self.api._sync_waiting_task(
                    self.store.agent_task(parent["task_id"]))
        fresh = self.store.agent_task(parent["task_id"])
        self.assertEqual(fresh["status"], "waiting_task")
        self.assertEqual(fresh["current_run_id"], old_run["run_id"])
        self.assertIn(child["task_id"], fresh["result"]["child_results"])
        # 恢复后只接续一次, 且新 Run 继承旧 Run 链。
        starts = self._count_threads()
        self.api._sync_waiting_task(self.store.agent_task(parent["task_id"]))
        self.assertEqual(len(starts), 1)
        new_run = self.store.run(starts[0][0])
        self.assertEqual(new_run["parent_run_id"], old_run["run_id"])

    # ------------------------------------------------------------ 取消竞态
    def test_cancelled_task_is_not_resurrected_when_a_run_is_created(self):
        task = self._task(goal="取消竞态")
        self.addCleanup(lambda: None)
        original = self.api.runtime.create_run

        def create_then_cancel(*args, **kwargs):
            run = original(*args, **kwargs)
            self.store.update_agent_task(task["task_id"], status="cancelled",
                                         error="用户取消")
            return run

        self.api.runtime.create_run = create_then_cancel
        starts = self._count_threads()
        self.api._new_task_run(self.store.agent_task(task["task_id"]), {})
        fresh = self.store.agent_task(task["task_id"])
        self.assertEqual(fresh["status"], "cancelled")
        self.assertEqual(starts, [], "取消后仍启动了后续 Run")
        runs = [run for run in self.store.runs(self.thread_id, limit=20)
                if run.get("task_id") == task["task_id"]]
        self.assertTrue(all(run.get("status") == "cancelled" for run in runs), runs)

    def test_cancel_covers_descendants_beyond_one_task_page(self):
        # 超过单页上限的历史记录: 最早的任务与最深后代仍必须被取消。
        root = self._task(goal="根任务")
        parent = root["task_id"]
        total = 505
        for index in range(total):
            child = self.store.create_agent_task(
                "local", self.thread_id, intent="answer", goal=f"后代 {index}",
                parent_task_id=parent, status="running", depth=index + 1)
            parent = child["task_id"]
        self.api._cancel_task_tree(root["task_id"])
        rows = self.store.query(
            "SELECT task_id, status FROM agent_tasks WHERE task_id = ? OR"
            " task_id IN (WITH RECURSIVE tree(task_id) AS ("
            "   SELECT task_id FROM agent_tasks WHERE parent_task_id = ?"
            "   UNION ALL SELECT t.task_id FROM agent_tasks t"
            "   JOIN tree ON t.parent_task_id = tree.task_id)"
            " SELECT task_id FROM tree)", (root["task_id"], root["task_id"]))
        self.assertEqual(len(rows), total + 1)
        pending = [row for row in rows if row["status"] != "cancelled"]
        self.assertEqual(pending, [], f"{len(pending)} 个后代未取消")

    # ------------------------------------------------------------ 轮询分页
    def test_poller_reaches_the_oldest_waiting_task_beyond_one_page(self):
        parent, _child = self._waiting_pair(goal="最早等待")
        for index in range(104):
            self._task(status="waiting_task", goal=f"后续等待 {index}",
                       result={"waiting_on": {"kind": "agent_task",
                                              "task_id": "missing"}})
        starts = self._count_threads()
        # _poll_tasks_once 在停机标志置位时会直接返回; 测试临时清除以显式轮询一次。
        self.api._poller_stop.clear()
        try:
            self.api._poll_tasks_once()
        finally:
            self.api._poller_stop.set()
        self.assertEqual(len(starts), 1,
                         "单页上限之外的等待任务没有被轮询到")


if __name__ == "__main__":
    unittest.main()
