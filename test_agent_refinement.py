"""精炼方案 RF-01..RF-15 离线验收 (docs/builtin-coach-agent-refinement-plan.md §9)。

全部用替身模型/直调工具 handler 验证状态机与副作用边界, 不冒充真实模型验收
(RF-16 真实运行单独记录在交付报告)。
"""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from llmboard.agent_tasks import (apply_task_input, contract_hash,
                                  default_allowed_effects,
                                  default_completion_checks,
                                  evaluate_completion, validate_goal_contract)
from llmboard.coach_context import CoachContext
from llmboard.coach_runtime import CoachRuntime, RunConfig
from llmboard.coach_store import CoachError, CoachStore
from llmboard.coach_tools import build_registry
from llmboard.course_store import CourseLibrary, CourseStore, build_capture_beginner
from llmboard.learning_store import LearningStore
from test_agent_tasks import (BLUEPRINT, DECK, MATERIAL, SPEC, TEACHER,
                              HttpFakeClient, ScriptedResponder, author_script,
                              tool_call)


class RefinementTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = CoachStore(self.root)
        self.addCleanup(self.store.close)
        self.courses = CourseLibrary(self.root, store=self.store)
        self.context = CoachContext(self.store)
        self.fake_api = SimpleNamespace(
            start_generation=Mock(return_value={"run_id": "gen-run"}),
            generation_report=Mock(return_value={"status": "succeeded"}),
            author=None)
        self.registry = build_registry(self.store, self.context,
                                       courses=self.courses, api=self.fake_api)
        self.runtime = CoachRuntime(self.store, self.registry)

    def _task(self, intent="author_course", goal="生成一门提子微课", thread_id=None,
              **task_kwargs):
        thread = self.store.create_thread(
            "local", "general", thread_id or f"rf-{intent}-{self._testMethodName}",
            title="t", is_default=0)
        defaults = {"deliverables": [], "completion_checks": None,
                    "allowed_effects": None, "constraints": {}, "budget": {}}
        defaults.update(task_kwargs)
        deliverables = defaults.pop("deliverables")
        checks = defaults.pop("completion_checks") or \
            default_completion_checks(intent, deliverables)
        effects = defaults.pop("allowed_effects") or \
            default_allowed_effects(intent, deliverables)
        return self.store.create_agent_task(
            "local", thread["thread_id"], intent=intent, goal=goal,
            deliverables=deliverables, completion_checks=checks,
            allowed_effects=effects, **defaults)

    def _execute(self, task, script=None, responder=None, on_call=None,
                 role="author", mode="teacher"):
        run = self.runtime.create_run(task["thread_id"], role=role,
                                      task_id=task["task_id"],
                                      model_config={"model": "test:fake",
                                                    "effort": "low"},
                                      config=RunConfig(max_steps=32,
                                                       max_tool_calls=64,
                                                       max_output_tokens=32000,
                                                       deadline_seconds=120))
        if responder is None:
            responder = ScriptedResponder(script or [], on_call=on_call)

        def build(checkpoint):
            return [{"role": "system", "content": "固定系统"},
                    {"role": "user", "content": task["goal"]}]

        result = self.runtime.execute(
            run["run_id"], build, mode=mode, agent_task_id=task["task_id"],
            responder=responder,
            completion_check=lambda t: evaluate_completion(
                t, self.store, self.courses))
        return result, responder

    def _handler(self, name):
        return self.registry.get(name)["handler"]

    def _allow(self, task, **extra):
        allow = {"task_id": task["task_id"], "mode": "teacher",
                 "allow_answer": True, "run_id": "rf-run",
                 "model_config": {"model": "test:fake"}}
        allow.update(extra)
        return allow

    def _draft_course(self, task, deck=None):
        allow = self._allow(task)
        self._handler("draft_create")({
            "kind": "course-spec", "artifact_id": "course-spec",
            "content": dict(SPEC)}, allow)
        self._handler("draft_create")({
            "kind": "course-blueprint", "artifact_id": "course-blueprint",
            "content": copy.deepcopy(BLUEPRINT)}, allow)
        self._handler("material_create")({"material": copy.deepcopy(MATERIAL)}, allow)
        self._handler("material_verify")({}, allow)
        self._handler("draft_create")({
            "kind": "course-deck", "artifact_id": "course-deck",
            "content": copy.deepcopy(deck or DECK)}, allow)
        self._handler("draft_create")({
            "kind": "course-teacher", "artifact_id": "course-teacher",
            "content": copy.deepcopy(TEACHER)}, allow)
        return allow


class PreCommitTests(RefinementTestBase):
    """RF-01/RF-02/RF-03: 发布前契约检查与两阶段提交。"""

    def test_rf01_stale_two_page_course_rejected_after_three_page_change(self):
        task = self._task(constraints={"course_id": "test-course",
                                       "slide_range": [2, 2]})
        allow = self._draft_course(task)
        self.assertEqual(self._handler("course_validate")({}, allow)["status"], "ready")
        self.assertEqual(self._handler("course_preview")({}, allow)["status"], "ready")
        # 用户改成三页: revision 2, 旧两页回执对新契约失效。
        updated = apply_task_input(self.store, task["task_id"],
                                   constraints_patch={"slide_range": [3, 3]})
        self.assertEqual(updated["revision"], 2)
        rejected = self._handler("course_publish")(
            {"expected_task_revision": 2}, self._allow(updated))
        self.assertNotEqual(rejected.get("status"), "published", rejected)
        self.assertEqual(self.courses.versions("test-course"), [])
        # 按新契约重新验证仍是两页: 验证回执也应报页数问题, 发布继续被拒。
        allow2 = self._allow(self.store.agent_task(task["task_id"]))
        validated = self._handler("course_validate")({}, allow2)
        self.assertEqual(validated["status"], "needs_review")
        rejected2 = self._handler("course_publish")(
            {"expected_task_revision": 2}, allow2)
        self.assertNotEqual(rejected2.get("status"), "published", rejected2)
        self.assertEqual(self.courses.versions("test-course"), [])
        # 约束改回两页并重验后可正常发布。
        apply_task_input(self.store, task["task_id"],
                         constraints_patch={"slide_range": [2, 2]})
        allow3 = self._allow(self.store.agent_task(task["task_id"]))
        self.assertEqual(self._handler("course_validate")({}, allow3)["status"], "ready")
        self.assertEqual(self._handler("course_preview")({}, allow3)["status"], "ready")
        published = self._handler("course_publish")(
            {"expected_task_revision": 3}, allow3)
        self.assertEqual(published.get("status"), "published", published)
        self.assertEqual(published.get("bundle_status"), "ready")
        self.assertEqual(self.courses.versions("test-course"), [1])
        # DB 发布状态 ready; publication() 的 ready 还需要真实运行来源核验,
        # 直调 handler 无运行记录时按既有规则为 needs_review。
        self.assertEqual(self.store.course_version("test-course", 1)["status"], "ready")

    def test_rf02_cancel_or_draft_change_in_final_window_rejected(self):
        # 取消窗口: 验证完成后取消任务, 带最新 revision 提交也必须拒绝。
        task = self._task(constraints={"course_id": "test-course"})
        allow = self._draft_course(task)
        self._handler("course_validate")({}, allow)
        self._handler("course_preview")({}, allow)
        cancelled = self.store.update_agent_task(task["task_id"], status="cancelled")
        result = self._handler("course_publish")(
            {"expected_task_revision": cancelled["revision"]}, self._allow(cancelled))
        self.assertNotEqual(result.get("status"), "published", result)
        self.assertEqual(self.courses.versions("test-course"), [])
        pub_rows = self.store.publications(task_id=task["task_id"])
        self.assertEqual(pub_rows, [], "取消时不应留下已生效/预留的发布记录")

        # 草稿变更窗口: 验证后改一页讲解, 组装哈希变化使旧回执失效。
        task2 = self._task(goal="第二门课", constraints={"course_id": "test-course-2"})
        allow2 = self._draft_course(task2)
        self._handler("course_validate")({}, allow2)
        self._handler("course_preview")({}, allow2)
        deck = self.store.draft(task2["task_id"], "course-deck")
        self._handler("draft_patch")({
            "artifact_id": "course-deck", "expected_revision": deck["revision"],
            "ops": [{"op": "set", "path": "lessons.0.slides.0.narration",
                     "value": "验证后偷偷改掉的讲解。"}]}, allow2)
        result2 = self._handler("course_publish")(
            {"expected_task_revision": 1}, allow2)
        self.assertNotEqual(result2.get("status"), "published", result2)
        self.assertEqual(self.courses.versions("test-course-2"), [])

    def test_rf03_crash_before_commit_not_visible_retry_same_version(self):
        task = self._task(constraints={"course_id": "test-course"})
        allow = self._draft_course(task)
        self._handler("course_validate")({}, allow)
        self._handler("course_preview")({}, allow)
        with patch.object(CourseStore, "commit_staged",
                          side_effect=RuntimeError("crash before commit")):
            with self.assertRaises(RuntimeError):
                self._handler("course_publish")(
                    {"expected_task_revision": 1}, allow)
        # 文件只在 staging 里: 版本扫描看不见, 没有 DB 发布记录, 不算已发布。
        self.assertEqual(self.courses.versions("test-course"), [])
        self.assertIsNone(self.store.course_version("test-course", 1))
        prepared = self.store.publications(status="prepared")
        self.assertEqual(len(prepared), 1)
        self.assertEqual(prepared[0]["version"], 1)
        # 重试同幂等键: 复用预留版本 1 并成功提交, 只有一个版本。
        published = self._handler("course_publish")(
            {"expected_task_revision": 1}, allow)
        self.assertEqual(published.get("status"), "published", published)
        self.assertEqual(published.get("version"), 1)
        self.assertEqual(self.courses.versions("test-course"), [1])
        self.assertEqual(self.store.course_version("test-course", 1)["status"], "ready")
        committed = self.store.publications(status="committed")
        self.assertEqual(len(committed), 1)
        self.assertEqual(committed[0]["publication_id"], prepared[0]["publication_id"])
        # 再次发布同一组装: 幂等返回同一版本。
        again = self._handler("course_publish")(
            {"expected_task_revision": 1}, allow)
        self.assertEqual(again.get("version"), 1)
        self.assertEqual(self.courses.versions("test-course"), [1])


class EvidenceTests(RefinementTestBase):
    """RF-07/RF-08: 可解析证据与结构化观察一致性。"""

    def _training_task_with_plan(self, refs, observation=None):
        task = self._task(intent="training_plan", goal="根据表现制定安排",
                          deliverables=["training_plan"],
                          constraints={"days": 1})
        item = {"title": "数气练习", "concept_ids": ["liberties"],
                "evidence_refs": refs}
        if observation is not None:
            item["observation"] = observation
        self._handler("draft_create")({
            "kind": "training_plan", "artifact_id": "plan-1",
            "content": {"days": [{"day": 1, "items": [item]}]}},
            self._allow(task))
        return task

    def test_rf07_fake_cross_learner_and_concept_only_refs_rejected(self):
        other_event, _ = self.store.add_learning_event(
            "other-learner", "problem_answer", "seed-other-1",
            concept_ids=["liberties"], correct=False,
            payload={"problem_id": "x"})
        self.store.update_concept_progress(
            "local", "liberties", attempts=3, first_correct=1, hints=1, seen=2)
        cases = [
            (["nonexistent-learning-event"], "不存在的学习事件"),
            ([f"learning_event:{other_event['event_id']}"], "不属于当前学习者"),
            (["concept:liberties"], "没有真实表现证据"),
        ]
        for refs, marker in cases:
            task = self._training_task_with_plan(refs)
            allow = self._allow(task)
            outcome = self._handler("training_validate")({}, allow)
            self.assertEqual(outcome["status"], "needs_review", (refs, outcome))
            self.assertTrue(any(marker in issue.get("evidence_ref", "")
                                for issue in outcome["issues"]), outcome)
            published = self._handler("training_publish")(
                {"expected_task_revision": 1}, allow)
            self.assertNotEqual(published.get("status"), "published", published)
            fresh = self.store.agent_task(task["task_id"])
            self.assertNotIn("published_training_plan", fresh.get("result") or {})

    def test_rf08_real_ref_but_contradictory_observation_rejected(self):
        event, _ = self.store.add_learning_event(
            "local", "problem_answer", "seed-rf08-1",
            concept_ids=["liberties"], correct=False,
            payload={"problem_id": "p1"})
        task = self._training_task_with_plan(
            [f"learning_event:{event['event_id']}"],
            observation={"concept_id": "liberties", "attempts": 99,
                         "correct": 88, "accuracy": 0.99})
        outcome = self._handler("training_validate")({}, self._allow(task))
        self.assertEqual(outcome["status"], "needs_review", outcome)
        self.assertTrue(any("声称" in issue.get("evidence_ref", "")
                            for issue in outcome["issues"]), outcome)
        # 与真实数据一致的观察可以过 (事件: 1 次, 0 对)。
        task2 = self._training_task_with_plan(
            [f"learning_event:{event['event_id']}"],
            observation={"concept_id": "liberties", "attempts": 1,
                         "correct": 0, "accuracy": 0.0})
        outcome2 = self._handler("training_validate")({}, self._allow(task2))
        self.assertEqual(outcome2["status"], "ready", outcome2)


class DeliveryTests(RefinementTestBase):
    """RF-09/RF-10: 答复必须属于当前任务与当前目标版本。"""

    def test_rf09_old_thread_message_cannot_complete_new_task(self):
        thread = self.store.create_thread("local", "general", "rf09-thread",
                                          title="t", is_default=0)
        task_a = self._task(intent="analysis", goal="分析棋盘弱点",
                            thread_id=thread["thread_id"])
        result_a, _ = self._execute(task_a, [{"content": "A 的分析结论。"}],
                                    role="coach", mode="student")
        self.assertEqual(result_a["status"], "succeeded")
        task_b = self.store.create_agent_task(
            "local", thread["thread_id"], intent="analysis",
            goal="分析最近表现", completion_checks=["answer_delivered"],
            allowed_effects=["read_learning_data", "write_task_drafts"])
        evaluation = evaluate_completion(task_b, self.store, self.courses)
        checks = {item["check"]: item for item in evaluation["checks"]}
        self.assertEqual(checks["answer_delivered"]["status"], "fail", evaluation)
        self.assertFalse(evaluation["ok"])
        # 进度回复 (带工具调用的助手文本) 也不能冒充交付。
        task_c = self._task(intent="analysis", goal="只发进度")
        run_c = self.runtime.create_run(task_c["thread_id"], role="coach",
                                        task_id=task_c["task_id"])
        self.store.append_message(
            task_c["thread_id"], "assistant", "正在分析, 请稍等",
            tool_calls=[{"id": "x", "type": "function",
                         "function": {"name": "noop", "arguments": "{}"}}],
            run_id=run_c["run_id"], task_revision=1)
        evaluation_c = evaluate_completion(
            self.store.agent_task(task_c["task_id"]), self.store, self.courses)
        self.assertFalse(evaluation_c["ok"], evaluation_c)

    def test_rf10_delivery_bound_to_generation_revision(self):
        task = self._task(intent="answer", goal="回答数气问题")
        run = self.runtime.create_run(task["thread_id"], role="coach",
                                      task_id=task["task_id"])
        self.store.update_agent_task(task["task_id"], result={
            "answer": "一口气在哪里。",
            "answer_delivery": {"task_id": task["task_id"], "task_revision": 1,
                                "run_id": run["run_id"],
                                "purpose": "substantive_answer",
                                "source": "runtime_final_text"}})
        fresh = self.store.agent_task(task["task_id"])
        self.assertTrue(evaluate_completion(fresh, self.store, self.courses)["ok"])
        updated = apply_task_input(self.store, task["task_id"],
                                   text="改成三页的讲解口径重新回答")
        evaluation = evaluate_completion(updated, self.store, self.courses)
        checks = {item["check"]: item for item in evaluation["checks"]}
        self.assertEqual(checks["answer_delivered"]["status"], "fail", evaluation)
        self.assertIn("目标版本", checks["answer_delivered"]["detail"])


class UnknownUsageResponder:
    def __init__(self):
        self.calls = 0

    def __call__(self, messages, max_tokens, tools):
        self.calls += 1
        if self.calls <= 5:
            return {"message": {"tool_calls": [tool_call(
                "draft_list", {}, f"u{self.calls}")]}, "usage": {}}
        return {"message": {"content": "分析结论: 先数气再下。"},
                "usage": {"input": 5, "output": 3}}


class BudgetAndDelegationOfflineTests(RefinementTestBase):
    """RF-04/RF-06 离线部分 + 账本去重 (RF-05 的 API 级在 HTTP 类里)。"""

    def test_rf04_readonly_parent_delegate_scope_conflict(self):
        parent = self._task(intent="answer", goal="只分析这盘棋")
        # answer 默认效果没有 publish_new_course_version。
        self.assertNotIn("publish_new_course_version", parent["allowed_effects"])
        create_mock = Mock(return_value={"task_id": "atask-child", "run_id": "r"})
        api = SimpleNamespace(create_agent_task_and_run=create_mock, author=None,
                              start_generation=Mock())
        registry = build_registry(self.store, self.context,
                                  courses=self.courses, api=api)
        handler = registry.get("delegate_course_generation")["handler"]
        allow = {"task_id": parent["task_id"], "task": parent,
                 "model_config": {"model": "test:fake"}, "run_id": "rf-run"}
        outcome = handler({"goal": "生成提子课"}, allow)
        self.assertEqual(outcome.get("code"), "task_scope_conflict", outcome)
        create_mock.assert_not_called()

    def test_rf06_unknown_usage_not_free_and_not_reset_on_resume(self):
        task = self._task(intent="answer", goal="分析数气表现")
        responder = UnknownUsageResponder()
        result, _ = self._execute(task, responder=responder, role="coach",
                                  mode="student")
        self.assertEqual(result["status"], "partial", result)
        fresh = self.store.agent_task(task["task_id"])
        self.assertEqual((fresh.get("usage") or {}).get("unknown_calls"), 5, fresh)
        ledger = self.store.subtree_usage(task["task_id"])
        self.assertEqual(ledger["unknown_calls"], 5, ledger)
        # 恢复: 未知计数保留 (不清零), 正常用量仍可完成。
        result2, _ = self._execute(
            self.store.agent_task(task["task_id"]),
            [{"content": "恢复后的分析结论。"}], role="coach", mode="student")
        self.assertEqual(result2["status"], "succeeded", result2)
        fresh2 = self.store.agent_task(task["task_id"])
        self.assertEqual((fresh2.get("usage") or {}).get("unknown_calls"), 5)

    def test_ledger_dedupes_same_call_and_grandchild_counts_once(self):
        root = self._task(goal="根任务")
        child = self.store.create_agent_task(
            "local", root["thread_id"], intent="author_course", goal="子任务",
            parent_task_id=root["task_id"],
            completion_checks=["answer_delivered"],
            allowed_effects=["read_learning_data"])
        grandchild = self.store.create_agent_task(
            "local", root["thread_id"], intent="author_course", goal="孙任务",
            parent_task_id=child["task_id"],
            completion_checks=["answer_delivered"],
            allowed_effects=["read_learning_data"])
        self.store.record_model_call("call-1", child["task_id"], root["task_id"],
                                     usage={"input": 70, "output": 30,
                                            "total_tokens": 100})
        _row, created = self.store.record_model_call(
            "call-1", child["task_id"], root["task_id"],
            usage={"input": 70, "output": 30, "total_tokens": 100})
        self.assertFalse(created)
        self.store.record_model_call("call-2", grandchild["task_id"],
                                     root["task_id"],
                                     usage={"input": 40, "output": 10,
                                            "total_tokens": 50})
        totals = self.store.subtree_usage(root["task_id"])
        self.assertEqual(totals["total_tokens"], 150, totals)
        self.assertEqual(totals["model_calls"], 2, totals)


class PreviewAndChainTests(RefinementTestBase):
    """RF-14/RF-15: 跨入口链路组件与真实交互预览失败→修复→重检。"""

    def test_rf15_preview_interaction_failure_then_fix_then_pass(self):
        deck = copy.deepcopy(DECK)
        deck["lessons"][0]["slides"][1]["steps"][1]["target_ref"] = "var-missing"
        task = self._task(constraints={"course_id": "test-course"})
        allow = self._draft_course(task, deck=deck)
        preview = self._handler("course_preview")({}, allow)
        self.assertEqual(preview["status"], "needs_review", preview)
        self.assertEqual(preview.get("interaction_review"), "performed")
        self.assertTrue(any("var-missing" in issue.get("evidence_ref", "")
                            for issue in preview["issues"]), preview)
        self.assertTrue(any(issue.get("slide_id") == "slide-02"
                            for issue in preview["issues"]), preview)
        deck_row = self.store.draft(task["task_id"], "course-deck")
        self._handler("draft_patch")({
            "artifact_id": "course-deck",
            "expected_revision": deck_row["revision"],
            "ops": [{"op": "set", "path": "lessons.0.slides.1.steps.1.target_ref",
                     "value": "var-1"}]}, allow)
        preview2 = self._handler("course_preview")({}, allow)
        self.assertEqual(preview2["status"], "ready", preview2)
        self.assertEqual(preview2.get("visual_review"), "not_performed")
        self.assertEqual(preview2.get("structure_review"), "performed")

    def test_rf14_review_to_course_to_practice_chain_records(self):
        CourseStore(self.root, store=self.store).write_bundle(
            build_capture_beginner())
        thread = self.store.create_thread("local", "course", "capture-beginner:1",
                                          title="课", is_default=0)
        enrollment = self.store.create_enrollment(
            "local", "capture-beginner", 1, thread["thread_id"])
        activity = self.store.create_activity(
            thread["thread_id"], kind="slide",
            enrollment_id=enrollment["enrollment_id"],
            payload={"slide_id": "slide-06", "course_id": "capture-beginner",
                     "course_version": 1})
        # 回到来源的 ContextRef (复盘手数 + 课程页) 先绑定在活动上。
        self.store.update_activity(
            activity["activity_id"],
            return_context={"enrollment_id": enrollment["enrollment_id"],
                            "course_id": "capture-beginner", "course_version": 1,
                            "slide_id": "slide-06", "record_id": "review-1",
                            "move_number": 42})
        learning = LearningStore(self.store, self.courses)
        hinted = learning.record_activity_event(
            activity["activity_id"], "hint_requested", "rf14-hint-1",
            slide_id="slide-06", hint_level=1,
            course_id="capture-beginner", version=1)
        self.assertTrue(hinted["created"])
        hint = learning.next_hint("slide-06", used_levels=0,
                                  course_id="capture-beginner", version=1)
        self.assertTrue(hint.get("hint"), hint)
        answered = learning.record_activity_event(
            activity["activity_id"], "exercise_submitted", "rf14-ans-1",
            slide_id="slide-06", correct=True, hint_level=0,
            course_id="capture-beginner", version=1)
        self.assertTrue(answered["created"])
        outcome = learning.outcome(enrollment["enrollment_id"])
        self.assertTrue(any(item.get("slide_id") == "slide-06"
                            for item in outcome.get("evidence") or []), outcome)
        back = learning.return_context(activity["activity_id"])
        self.assertEqual(back.get("slide_id"), "slide-06")
        self.assertEqual(back.get("move_number"), 42)
        # TransferPacket 带实际资源与版本进入新生成任务的来源引用。
        task = self.store.create_agent_task(
            "local", thread["thread_id"], intent="author_course",
            goal="根据来源页生成微课",
            constraints={"transfer_packet": {"return_context": back,
                                             "course_id": "capture-beginner",
                                             "course_version": 1}},
            source_context_ref=back,
            completion_checks=default_completion_checks("author_course"),
            allowed_effects=default_allowed_effects("author_course"))
        self.assertEqual(task["source_context_ref"].get("slide_id"), "slide-06")
        self.assertEqual(task["constraints"]["transfer_packet"]["course_version"], 1)


class RefinementHttpTests(unittest.TestCase):
    """RF-05/RF-11/RF-12/RF-13: 默认入口、聚合轮询与真实委派衔接 (HTTP+替身模型)。"""

    def setUp(self):
        import shutil
        import threading
        from llmboard.ai_web import Studio
        from llmboard.server import Handler, Hub, _Httpd

        self._Studio = Studio
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(Path(__file__).resolve().parent / "benchmarks",
                        self.root / "benchmarks")
        self.hub = Hub(self.root, state_file=False)
        handler = type("TestRefineHandler", (Handler,),
                       {"hub": self.hub,
                        "web_root": Path(__file__).resolve().parent / "web"})
        self.server = _Httpd(("127.0.0.1", 0), handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join()

    def _call(self, path, data=None):
        import urllib.request
        headers = {"Content-Type": "application/json"} if data is not None else {}
        body = json.dumps(data).encode() if data is not None else None
        with urllib.request.urlopen(
                urllib.request.Request(self.origin + "/api/ai" + path, body, headers),
                timeout=15) as response:
            return json.load(response)

    def _api(self):
        return self.hub.studio().coach_api

    def _with_client(self, client, fn):
        with patch.object(self._Studio, "_client", return_value=client), \
                patch.object(self._Studio, "_config",
                             return_value={"model": "test:fake", "effort": "low"}):
            return fn()

    def _wait_generation(self, run_id, wanted=("succeeded",), timeout=30):
        import time
        deadline = time.monotonic() + timeout
        payload = {}
        while time.monotonic() < deadline:
            payload = self._call(
                "/courses/generations/" + run_id)["generation"]
            if payload.get("status") in wanted:
                return payload
            time.sleep(0.1)
        self.fail(f"生成状态未在限时内到达 {wanted}: {payload.get('status')} "
                  f"/ task={payload.get('task_status')}")

    def test_rf11_default_generation_and_revision_use_agent_loop(self):
        client = HttpFakeClient(author_script())

        def run():
            out = self._call("/courses/generations", {
                "request_id": "rf11-gen", "course_id": "test-course",
                "title": "气与提子", "goal": "找到最后一口气并提子",
                "slide_range": [2, 3]})
            self.assertEqual(out.get("executor_version"), "agent-v2", out)
            self.assertTrue(str(out.get("agent_task_id") or "").startswith("atask-"))
            self.assertEqual(out.get("task_id"), out.get("run_id"))
            payload = self._wait_generation(out["run_id"])
            self.assertEqual(payload.get("executor_version"), "agent-v2")
            self.assertEqual(payload.get("version"), 1)
            self.assertEqual(payload.get("bundle_status"), "ready")
            api = self._api()
            run_row = api.store.run(out["run_id"])
            self.assertEqual(run_row.get("task_id"), out["agent_task_id"])

            client.turns.extend([
                {"tool_calls": [tool_call("load_course_draft",
                                          {"course_id": "test-course", "version": 1},
                                          "v1")]},
                {"tool_calls": [tool_call("draft_patch", {
                    "artifact_id": "course-deck", "expected_revision": 1,
                    "ops": [{"op": "set", "path": "lessons.0.slides.0.narration",
                             "value": "修订后的第一页讲解。"}]}, "v2")]},
                {"tool_calls": [tool_call("course_validate", {}, "v3")]},
                {"tool_calls": [tool_call("course_preview", {}, "v4")]},
                {"tool_calls": [tool_call("course_publish",
                                          {"expected_task_revision": 1}, "v5")]},
                {"tool_calls": [tool_call("task_complete",
                                          {"summary": "修订完成"}, "v6")]},
            ])
            rev = self._call("/courses/test-course/revisions", {
                "request_id": "rf11-rev", "base_version": 1,
                "slide_ids": ["slide-01"], "operation": "edit_slide",
                "instruction": "精简第一页讲解"})
            self.assertEqual(rev.get("executor_version"), "agent-v2", rev)
            payload2 = self._wait_generation(rev["run_id"])
            self.assertEqual(payload2.get("version"), 2, payload2)
            v1 = self._call("/courses/test-course/versions/1")
            v2 = self._call("/courses/test-course/versions/2")
            self.assertNotEqual(v1["lessons"][0]["slides"][0]["narration"],
                                "修订后的第一页讲解。")
            self.assertEqual(v2["lessons"][0]["slides"][0]["narration"],
                             "修订后的第一页讲解。")

        self._with_client(client, run)

    def test_rf12_first_run_partial_aggregated_polling_and_resume(self):
        spec_turn = {"tool_calls": [tool_call("draft_create", {
            "kind": "course-spec", "artifact_id": "course-spec",
            "content": {**SPEC, "prerequisites": ["liberties", "capture"]}}, "p1")]}
        client = HttpFakeClient([spec_turn])

        def run():
            out = self._call("/courses/generations", {
                "request_id": "rf12-gen", "course_id": "test-course",
                "title": "气与提子", "goal": "找到最后一口气并提子"})
            api = self._api()
            import time
            deadline = time.monotonic() + 30
            task = {}
            while time.monotonic() < deadline:
                task = self._call("/coach/tasks/" + out["agent_task_id"])["task"]
                if task.get("status") == "partial":
                    break
                time.sleep(0.1)
            self.assertEqual(task.get("status"), "partial", task)
            # 旧 run_id 轮询返回聚合状态, 不是首个 Run 的终态。
            aggregated = self._call(
                "/courses/generations/" + out["run_id"])["generation"]
            self.assertEqual(aggregated.get("status"), "running", aggregated)
            self.assertEqual(aggregated.get("task_status"), "partial")
            self.assertEqual(aggregated.get("agent_task_id"), out["agent_task_id"])
            self.assertTrue(aggregated.get("current_run_id"))
            # 续跑剩余剧本并最终成功; 旧 ID 轮询能看到新 Run 的聚合结果。
            client.turns.extend(author_script()[2:])
            resumed = self._call("/coach/tasks/" + out["agent_task_id"] + "/resume", {})
            self.assertTrue(resumed.get("resumed"), resumed)
            payload = self._wait_generation(out["run_id"])
            self.assertEqual(payload.get("status"), "succeeded", payload)
            self.assertEqual(payload.get("version"), 1)

        self._with_client(client, run)

    def test_transfer_problem_provision_unseen_then_correct_passes(self):
        # 补齐此前缺失的迁移入口: 抽未见题 → 答错计为已见并换题 → 答对计入迁移通过。
        sgf = "(;GM[1]FF[4]SZ[19];B[pd])"

        def fake_sample(**kwargs):
            return [{"id": "tp-1", "topic": "吃子", "rank": "5k", "question": "第一道",
                     "sgf": sgf, "size": 19, "turn": "b", "seen_before": False},
                    {"id": "tp-2", "topic": "吃子", "rank": "5k", "question": "第二道",
                     "sgf": sgf, "size": 19, "turn": "b", "seen_before": False}]

        def fake_get(pid, reveal=False):
            view = {"id": pid, "topic": "吃子", "rank": "5k", "question": "题",
                    "sgf": sgf, "size": 19, "turn": "b", "seen_before": False}
            if reveal:
                view["answers"] = ["D5"]
            return view

        def run():
            api = self._api()
            CourseStore(self.root, store=api.store).write_bundle(
                build_capture_beginner())
            enrolled = self._call("/enrollments", {
                "course_id": "capture-beginner", "allow_demo": True})
            enrollment_id = enrolled["enrollment"]["enrollment_id"]
            with patch.object(self._Studio, "bank_sample", side_effect=fake_sample), \
                    patch.object(self._Studio, "bank_get", side_effect=fake_get):
                problem = self._call("/enrollments/" + enrollment_id + "/transfer-problem", {})
                self.assertFalse(problem["seen_before"], problem)
                self.assertTrue(problem.get("position"), problem)
                wrong = self._call("/enrollments/" + enrollment_id + "/transfer-grade", {
                    "problem_id": problem["problem_id"], "move": "A1",
                    "request_id": "tp-wrong-1"})
                self.assertFalse(wrong["correct"], wrong)
                # 答错后同一题计为已见: 再抽应换到另一道未见题。
                problem2 = self._call("/enrollments/" + enrollment_id + "/transfer-problem", {})
                self.assertNotEqual(problem2["problem_id"], problem["problem_id"], problem2)
                right = self._call("/enrollments/" + enrollment_id + "/transfer-grade", {
                    "problem_id": problem2["problem_id"], "move": "D5",
                    "request_id": "tp-right-1"})
                self.assertTrue(right["correct"], right)
                self.assertFalse(right["seen_before"], right)
                detail = self._call("/enrollments/" + enrollment_id)
                self.assertTrue(detail["outcome"]["transfer_passed"], detail["outcome"])
                self.assertTrue(any(item["kind"] == "transfer_correct"
                                    for item in detail["outcome"]["evidence"]),
                                detail["outcome"])

        self._with_client(HttpFakeClient([]), run)

    def test_rf05_budget_tree_reservation_and_ledger(self):
        client = HttpFakeClient([])

        def run():
            api = self._api()
            store = api.store
            with patch.object(api, "_start_task_thread", lambda *a: None):
                thread_id = api.author._thread("budget-course", "generation")
                contract = validate_goal_contract(
                    "author_course", "根任务", constraints={"course_id": "budget-course"})
                root = store.create_agent_task(
                    "local", thread_id, intent="author_course", goal="根任务",
                    constraints={"course_id": "budget-course"},
                    completion_checks=contract["completion_checks"],
                    allowed_effects=contract["allowed_effects"],
                    budget={"max_total_tokens": 1000})
                child1 = api.create_agent_task_and_run(
                    intent="author_course", goal="子任务一", parent_task=root,
                    constraints={"course_id": "budget-course"},
                    requested_budget=800,
                    model_config={"model": "test:fake"})
                task1 = store.agent_task(child1["task_id"])
                self.assertEqual((task1.get("budget") or {}).get("max_total_tokens"), 800)
                child2 = api.create_agent_task_and_run(
                    intent="author_course", goal="子任务二", parent_task=root,
                    constraints={"course_id": "budget-course"},
                    requested_budget=800,
                    model_config={"model": "test:fake"})
                task2 = store.agent_task(child2["task_id"])
                # 并发预留不超卖: 第二个被收窄到剩余额度 200。
                self.assertEqual((task2.get("budget") or {}).get("max_total_tokens"), 200)
                self.assertLessEqual(store.reserved_tokens(root["task_id"]), 1000)
                # 孙任务: 额度已满 → budget_exhausted, 不启动。
                with self.assertRaises(CoachError) as raised:
                    api.create_agent_task_and_run(
                        intent="author_course", goal="孙任务", parent_task=task1,
                        constraints={"course_id": "budget-course"},
                        requested_budget=500,
                        model_config={"model": "test:fake"})
                self.assertEqual(raised.exception.code, "budget_exhausted")
                # 账本去重归账到根。
                store.record_model_call("rf05-call-1", task1["task_id"],
                                        root["task_id"],
                                        usage={"input": 70, "output": 30,
                                               "total_tokens": 100})
                _row, created = store.record_model_call(
                    "rf05-call-1", task1["task_id"], root["task_id"],
                    usage={"input": 70, "output": 30, "total_tokens": 100})
                self.assertFalse(created)
                store.record_model_call("rf05-call-2", task2["task_id"],
                                        root["task_id"],
                                        usage={"input": 40, "output": 10,
                                               "total_tokens": 50})
                totals = store.subtree_usage(root["task_id"])
                self.assertEqual(totals["total_tokens"], 150, totals)
                # 取消整棵树后预留释放。
                api._cancel_task_tree(root["task_id"])
                self.assertEqual(store.reserved_tokens(root["task_id"]), 0)

        self._with_client(client, run)

    def test_rf13_delegated_child_product_completes_parent(self):
        parent_client = HttpFakeClient([])

        def run():
            api = self._api()
            store = api.store
            created = self._call("/coach/tasks", {
                "request_id": "rf13-parent", "intent": "author_course",
                "goal": "生成提子微课并汇报成果", "course_id": "test-course",
                "slide_range": [2, 3]})
            parent_id = created["task_id"]

            def _wait_parent_status(wanted, timeout=30):
                import time
                deadline = time.monotonic() + timeout
                last = {}
                while time.monotonic() < deadline:
                    last = self._call("/coach/tasks/" + parent_id)["task"]
                    if last.get("status") in wanted:
                        return last
                    time.sleep(0.1)
                self.fail(f"父任务未到达 {wanted}: {last.get('status')}")

            # 父任务首跑无产物 → partial (替身默认收尾被门禁拒绝到步数上限)。
            _wait_parent_status(("partial", "waiting_task", "succeeded"))
            contract = validate_goal_contract("author_course", "子任务生成提子课",
                                              constraints={"course_id": "test-course"})
            child_thread = api.author._thread("test-course", "generation")
            child = store.create_agent_task(
                "local", child_thread, intent="author_course",
                goal="生成提子微课", constraints={"course_id": "test-course"},
                completion_checks=contract["completion_checks"],
                allowed_effects=contract["allowed_effects"],
                budget={"max_total_tokens": 400000},
                parent_task_id=parent_id, depth=1)
            run_row = api.runtime.create_run(
                child_thread, role="author", task_id=child["task_id"],
                model_config={"model": "test:fake", "effort": "low"},
                config=api._task_run_config("author_course",
                                             {"model": "test:fake"}))
            child_result = api.runtime.execute(
                run_row["run_id"],
                lambda checkpoint: [{"role": "system", "content": "固定系统"},
                                    {"role": "user", "content": child["goal"]}],
                mode="teacher",
                disclosure={"mode": "teacher", "state": "ready",
                            "allow_answer": True, "max_hint_level": 3},
                agent_task_id=child["task_id"],
                responder=ScriptedResponder(author_script()),
                completion_check=lambda t: evaluate_completion(
                    t, store, api.courses))
            self.assertEqual(child_result["status"], "succeeded", child_result)
            # 父任务进入持久等待并由同步逻辑写入类型化子结果后接续完成。
            parent_now = store.agent_task(parent_id)
            merged = dict(parent_now.get("result") or {})
            merged["waiting_on"] = {"kind": "agent_task", "task_id": child["task_id"],
                                    "run_id": run_row["run_id"]}
            store.update_agent_task(parent_id, status="waiting_task", result=merged)
            with patch.object(self._Studio, "_client",
                              return_value=HttpFakeClient(
                                  [{"content": "已引用子任务发布成果。"}])):
                api._sync_waiting_task(store.agent_task(parent_id))
                done = _wait_parent_status(("succeeded",))
            self.assertEqual(done["result"]["child_results"]
                             [child["task_id"]]["terminal_status"], "succeeded")
            published = done["result"]["child_results"][child["task_id"]] \
                ["published_course"]
            self.assertEqual(published["course_id"], "test-course")
            # 父任务没有自己重写课程草稿: 复用子产物, 不重复生成。
            parent_drafts = store.drafts(parent_id)
            self.assertFalse(any(row.get("kind") == "course-deck"
                                 for row in parent_drafts), parent_drafts)
            completion = self._call("/coach/tasks/" + parent_id)["completion"]
            self.assertTrue(completion["ok"], completion)

        self._with_client(parent_client, run)


if __name__ == "__main__":
    unittest.main()
