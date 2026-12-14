"""通用 AgentTask 离线测试 (§12): 用脚本替身模型验证状态机、完成门禁、修订冲突、
取消、恢复、幂等与预算; 替身结果明确只是测试, 不冒充真实模型验收。"""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from llmboard.agent_tasks import apply_task_input, evaluate_completion
from llmboard.coach_context import CoachContext
from llmboard.coach_runtime import CoachRuntime, RunConfig, ToolRegistry
from llmboard.coach_store import CoachError, CoachStore
from llmboard.coach_tools import build_registry
from llmboard.course_store import CourseLibrary


def tool_call(name, args=None, call_id="call-1"):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args or {})}}


class ScriptedResponder:
    """按剧本回放的替身模型; on_call(index) 可在指定轮次注入外部事件 (如用户补充)。"""

    def __init__(self, script, on_call=None):
        self.script = list(script)
        self.on_call = on_call
        self.calls = []

    def __call__(self, messages, max_tokens, tools):
        index = len(self.calls)
        self.calls.append({"messages": list(messages),
                           "tools": [t["function"]["name"] for t in tools]})
        if self.on_call is not None:
            self.on_call(index)
        if index >= len(self.script):
            return {"message": {"content": "收尾"}, "usage": {"input": 1, "output": 1}}
        item = self.script[index]
        if isinstance(item, Exception):
            raise item
        return {"message": item, "usage": {"input": 11, "output": 7}}


SPEC = {"course_id": "test-course", "title": "气与提子",
        "goal": "找到最后一口气并提子", "concept_ids": ["capture", "liberties"],
        "prerequisites": ["liberties", "capture"],
        "slide_range": [2, 3], "slide_count": 2}

MATERIAL = {"material_id": "board-01",
            "intent": {"coord": "D6", "color": "b", "liberties": ["D5"]},
            "targets": [{"name": "group-target", "coord": "D6", "color": "b"}],
            "variations": [{"variation_id": "var-1", "moves": ["D5"],
                            "expect_captures": 1}]}

DECK = {"lessons": [{"lesson_id": "lesson-01", "title": "气与提子", "slides": [
    {"slide_id": "slide-01", "type": "concept", "title": "找最后一口气",
     "concept_ids": ["liberties"], "board_ref": "board-01",
     "narration": "黑棋只剩一口气时, 对方下在那口气上就能把黑棋提掉。",
     "steps": [{"id": "step-01", "action": "highlight_group", "target_ref": "group-target"},
               {"id": "step-02", "action": "mark_liberties", "target_ref": "D6"}],
     "completion": {"kind": "viewed_steps", "step_ids": ["step-01", "step-02"]}},
    {"slide_id": "slide-02", "type": "exercise", "title": "自己提一次",
     "concept_ids": ["capture", "liberties"], "board_ref": "board-01",
     "narration": "白棋下在哪里, 能一次提掉这块黑棋? 先点出它的气。",
     "steps": [{"id": "step-01", "action": "ask_question", "target_ref": "slide-02"},
               {"id": "step-02", "action": "play_variation", "target_ref": "var-1"}],
     "completion": {"kind": "answered", "step_ids": ["step-01"]}},
]}]}

TEACHER = {"slides": {"slide-02": {
    "goal": "独立找到最后一口气并提子",
    "hints": ["先数黑棋相邻的空点。",
              "只有一个空点时, 下在那个空点就能提掉整块棋。"],
    "answer": "D5", "correct_moves": ["D5"],
    "feedback": {"wrong": "再数一遍黑棋周围的空点。", "correct": "对, 下在最后一口气上提子。"}}}}


BLUEPRINT = {"steps": [
    {"step_id": "s-count", "concept": "liberties", "objective": "数出棋块的气",
     "prerequisites": [],
     "board_requirements": {"required": True, "features": ["one_liberty"]},
     "learner_action": "标出气点", "expected_observation": "只剩一口气",
     "assessment": "标气练习", "page_ids": ["slide-01"]},
    {"step_id": "s-capture", "concept": "capture", "objective": "在最后一口气落子提子",
     "prerequisites": ["s-count"],
     "board_requirements": {"required": True, "features": ["capture_variation"]},
     "learner_action": "落子", "expected_observation": "整块被提掉",
     "assessment": "独立提子", "page_ids": ["slide-02"]}]}


def author_script(publish_revision=1, crash_after_publish=False):
    script = [
        {},  # task_complete 过早提交 -> 被门禁拒绝并继续
        {"tool_calls": [tool_call("draft_create", {
            "kind": "course-spec", "artifact_id": "course-spec",
            "content": {**SPEC, "prerequisites": ["liberties", "capture"]}}, "c1")]},
        {"tool_calls": [tool_call("draft_create", {
            "kind": "course-blueprint", "artifact_id": "course-blueprint",
            "content": BLUEPRINT}, "c1b")]},
        {"tool_calls": [tool_call("material_create",
                                  {"material": MATERIAL, "step_id": "s-capture"}, "c2")]},
        {"tool_calls": [tool_call("material_verify", {}, "c3")]},
        {"tool_calls": [tool_call("draft_create", {
            "kind": "course-deck", "artifact_id": "course-deck",
            "content": DECK}, "c4")]},
        {"tool_calls": [tool_call("draft_create", {
            "kind": "course-teacher", "artifact_id": "course-teacher",
            "content": TEACHER}, "c5")]},
        {"tool_calls": [tool_call("course_validate", {}, "c6")]},
        {"tool_calls": [tool_call("course_preview", {}, "c7")]},
        {"tool_calls": [tool_call("course_publish",
                                  {"expected_task_revision": publish_revision}, "c8")]},
    ]
    # 第一项先放一个过早的 task_complete (占位 {} 时上层替换为真实调用)。
    script[0] = {"tool_calls": [tool_call(
        "task_complete", {"summary": "过早完成"}, "c0")]}
    if crash_after_publish:
        script.append(RuntimeError("进程在发布后退出 (模拟崩溃)"))
    else:
        script.append({"tool_calls": [tool_call(
            "task_complete", {"summary": "课程已发布"}, "c9")]})
    return script


class AgentTaskTests(unittest.TestCase):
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

    def _task(self, intent="author_course", goal="生成一门提子微课", **task_kwargs):
        from llmboard.agent_tasks import (default_allowed_effects,
                                          default_completion_checks)
        thread = self.store.create_thread("local", "general",
                                          f"task-{intent}-{id(task_kwargs)}x{goal[:2]}",
                                          title="t", is_default=0)
        defaults = {"deliverables": [], "completion_checks": None,
                    "allowed_effects": None, "constraints": {}, "budget": {}}
        defaults.update(task_kwargs)
        deliverables = defaults.pop("deliverables")
        checks = defaults.pop("completion_checks") or default_completion_checks(intent, deliverables)
        effects = defaults.pop("allowed_effects") or default_allowed_effects(intent, deliverables)
        return self.store.create_agent_task(
            "local", thread["thread_id"], intent=intent, goal=goal,
            deliverables=deliverables, completion_checks=checks,
            allowed_effects=effects, **defaults)

    def _execute(self, task, script, on_call=None, role="author", mode="teacher"):
        run = self.runtime.create_run(task["thread_id"], role=role, task_id=task["task_id"],
                                      model_config={"model": "test:fake", "effort": "low"},
                                      config=RunConfig(max_steps=32, max_tool_calls=64,
                                                       max_output_tokens=32000,
                                                       deadline_seconds=120))
        responder = ScriptedResponder(script, on_call=on_call)

        def build(checkpoint):
            return [{"role": "system", "content": "固定系统"},
                    {"role": "user", "content": task["goal"]}]

        result = self.runtime.execute(
            run["run_id"], build, mode=mode,
            agent_task_id=task["task_id"], responder=responder,
            completion_check=lambda t: evaluate_completion(t, self.store, self.courses))
        return result, responder

    def _handler(self, name):
        return self.registry.get(name)["handler"]

    # ------------------------------------------------------------ AG-10 + A3 作者全流程
    def test_author_flow_completes_only_after_publish(self):
        task = self._task()
        result, _ = self._execute(task, author_script())
        self.assertEqual(result["status"], "succeeded", result.get("error"))
        fresh = self.store.agent_task(task["task_id"])
        self.assertEqual(fresh["status"], "succeeded")
        self.assertEqual(self.courses.versions("test-course"), [1])
        bundle = self.courses.bundle("test-course", 1)
        self.assertEqual(len(bundle.slides()), 2)
        self.assertEqual(self.courses.publication("test-course", 1)["status"], "ready")
        # 第一次过早 task_complete 的结果应是 incomplete 而不是成功。
        first_complete = result["steps"][0]
        self.assertEqual(first_complete["tool"], "task_complete")
        self.assertFalse(first_complete["ok"])
        self.assertEqual(first_complete["result"]["status"], "incomplete")
        self.assertIn("local_publication", first_complete["result"]["missing"])

    def test_training_plan_requires_evidence_then_publishes(self):
        task = self._task(intent="training_plan", goal="根据表现制定三天安排",
                          deliverables=["training_plan"])
        # 精炼 §5: 证据必须可解析到真实学习事件; 先种一条真实事件再让剧本引用它。
        seeded, _created = self.store.add_learning_event(
            "local", "problem_answer", "seed-training-1",
            concept_ids=["liberties"], correct=False,
            payload={"problem_id": "seed-1", "move": "D5"})
        script = [
            {"content": "三天安排: 第一天数气 (未经取数, 不应被接受为完成)。"},
            {"tool_calls": [tool_call("draft_create", {
                "kind": "training_plan", "artifact_id": "plan-1",
                "content": {"days": [{"day": 1, "items": [{"title": "数气练习"}]}]}}, "t1")]},
            {"tool_calls": [tool_call("training_validate", {}, "t2")]},
            {"tool_calls": [tool_call("draft_patch", {
                "artifact_id": "plan-1", "expected_revision": 1,
                "ops": [{"op": "set", "path": "days.0.items.0.evidence_refs",
                         "value": [f"learning_event:{seeded['event_id']}"]},
                        {"op": "set", "path": "days.0.items.0.concept_ids",
                         "value": ["liberties"]}]}, "t3")]},
            {"tool_calls": [tool_call("training_validate", {}, "t4")]},
            {"tool_calls": [tool_call("training_publish",
                                      {"expected_task_revision": 1}, "t5")]},
            {"content": "已按证据定稿: 第一天数气练习 (依据 liberties 表现)。"},
        ]
        result, _ = self._execute(task, script, role="coach", mode="teaching")
        self.assertEqual(result["status"], "succeeded", result.get("error"))
        fresh = self.store.agent_task(task["task_id"])
        self.assertEqual(fresh["status"], "succeeded")
        self.assertEqual(fresh["result"]["published_training_plan"]["artifact_id"], "plan-1")
        rejected = [s for s in result["steps"] if s.get("kind") == "completion_rejected"]
        self.assertTrue(rejected, "第一段纯文字收尾应被完成门禁拒绝")

    # ------------------------------------------------------------ AG-05 修订冲突
    def test_stale_publish_revision_is_rejected_then_fresh_succeeds(self):
        task = self._task()

        def inject_input(index):
            if index == 2:
                apply_task_input(self.store, task["task_id"],
                                 constraints_patch={"slide_range": [2, 2]})

        script = author_script(publish_revision=1)
        # 在旧 revision 发布被拒后用新 revision 重试发布, 再提交完成。
        # (author_script 自蓝图步插入后发布在 index 9, 重试插在它之后。)
        script.insert(10, {"tool_calls": [tool_call(
            "course_publish", {"expected_task_revision": 2}, "c8b")]})
        result, _ = self._execute(task, script, on_call=inject_input)
        self.assertEqual(result["status"], "succeeded", result.get("error"))
        publish_steps = [s for s in result["steps"] if s.get("tool") == "course_publish"]
        self.assertEqual(publish_steps[0]["result"]["code"], "revision_conflict")
        self.assertEqual(publish_steps[1]["result"]["status"], "published")
        self.assertEqual(self.courses.versions("test-course"), [1])

    # ------------------------------------------------------------ AG-07 取消
    def test_cancel_blocks_late_publish(self):
        task = self._task()

        def cancel(index):
            if index == 2:
                self.store.update_agent_task(task["task_id"], status="cancelled")

        result, _ = self._execute(task, author_script(), on_call=cancel)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.courses.versions("test-course"), [])
        # 取消后循环在下一轮开始前即停: 发布工具不再被派发, 迟到结果不能落盘。
        publish_steps = [s for s in result["steps"] if s.get("tool") == "course_publish"]
        self.assertEqual(publish_steps, [])

    # ------------------------------------------------------------ AG-08 发布后崩溃恢复/幂等
    def test_crash_after_publish_resumes_without_duplicate_version(self):
        task = self._task()
        crashed, _ = self._execute(task, author_script(crash_after_publish=True))
        self.assertEqual(crashed["status"], "failed")
        self.assertEqual(self.courses.versions("test-course"), [1])
        # 恢复: 新 Run 只提交完成, 不应再发布一个重复版本。
        result, _ = self._execute(
            self.store.agent_task(task["task_id"]),
            [{"tool_calls": [tool_call("task_complete",
                                       {"summary": "恢复后确认完成"}, "r1")]}])
        self.assertEqual(result["status"], "succeeded", result.get("error"))
        self.assertEqual(self.courses.versions("test-course"), [1])
        self.assertEqual(self.store.agent_task(task["task_id"])["status"], "succeeded")

    # ------------------------------------------------------------ AG-06 等待用户后补充续做
    def test_waiting_user_then_input_resumes(self):
        task = self._task(intent="answer", goal="这盘棋的问题在哪?")
        script = [{"tool_calls": [tool_call(
            "task_request_user", {"question": "需要看哪盘棋的复盘?"}, "w1")]}]
        first, _ = self._execute(task, script, role="coach", mode="student")
        self.assertEqual(first["status"], "awaiting_review")
        self.assertEqual(self.store.agent_task(task["task_id"])["status"], "waiting_user")
        updated = apply_task_input(self.store, task["task_id"],
                                   text="看最近一盘已复盘的棋",
                                   answer_question=True)
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(updated["open_questions"], [])
        second, _ = self._execute(
            self.store.agent_task(task["task_id"]),
            [{"content": "最近一盘的关键问题是中盘接触战的断点。"}],
            role="coach", mode="student")
        self.assertEqual(second["status"], "succeeded")
        self.assertEqual(self.store.agent_task(task["task_id"])["status"], "succeeded")

    # ------------------------------------------------------------ AG-04 无进展重规划提示
    def test_repeated_no_progress_call_is_flagged(self):
        self.registry.register("unsupported_tool", "总是返回不支持。", {"type": "object"},
                               lambda args, allow: {"error": "unsupported"})
        task = self._task(intent="answer", goal="试验这个能力")
        same = {"text": "x"}
        script = [
            {"tool_calls": [tool_call("unsupported_tool", same, "n1")]},
            {"tool_calls": [tool_call("unsupported_tool", same, "n2")]},
            {"tool_calls": [tool_call("unsupported_tool", same, "n3")]},
            {"content": "该能力不支持, 已改用已有信息回答。"},
        ]
        result, _ = self._execute(task, script, role="coach", mode="student")
        self.assertEqual(result["status"], "succeeded")
        flagged = [s for s in result["steps"]
                   if any("no_progress" in str(a)
                          for a in (s.get("result") or {}).get("adjustments") or [])]
        self.assertTrue(flagged)

    def test_validation_issue_loop_stops_even_without_stable_codes(self):
        # 回归: 验证器过去不返回 code, 熔断只按 code 计数, 于是“动作不在白名单”
        # 这类同类问题可以无限重复 (实测烧掉 240 万 tokens 仍在跑)。现在按诊断
        # 标题兜底取码, 同类问题连续多轮必须停在 partial 并保留草稿。
        self.registry.register(
            "course_validate", "校验课件。", {"type": "object"},
            lambda args, allow: {"status": "needs_review", "issues": [
                {"issue_id": "deck-issue-01", "slide_id": "slide-01",
                 "severity": "error",
                 "evidence_ref": "动作不在白名单内: observe",
                 "suggested_fix": "动作只能是 highlight_group 之一"},
                {"issue_id": "deck-issue-02", "slide_id": "slide-02",
                 "severity": "error",
                 "evidence_ref": "动作不在白名单内: place_stone",
                 "suggested_fix": "动作只能是 highlight_group 之一"}]},
            roles=("coach", "author", "teacher"))
        task = self._task(intent="author_course", goal="生成课程")
        script = [{"tool_calls": [tool_call("course_validate", {}, f"v{i}")]}
                  for i in range(1, 8)] + [{"content": "还在改"}]
        result, _ = self._execute(task, script)
        self.assertEqual(result["status"], "partial")
        self.assertIn("验证循环不收敛", result.get("error") or "")
        self.assertEqual(self.store.agent_task(task["task_id"])["status"], "partial")

    # ------------------------------------------------------------ AG-15 预算耗尽保留草稿
    def test_task_token_budget_ends_partial_and_keeps_draft(self):
        task = self._task(intent="training_plan", goal="制定安排",
                          deliverables=["training_plan"],
                          budget={"max_total_tokens": 10})
        script = [
            {"tool_calls": [tool_call("draft_create", {
                "kind": "training_plan", "artifact_id": "plan-b",
                "content": {"days": [{"day": 1, "items": [{"title": "数气"}]}]}}, "b1")]},
            {"content": "还没完成。"},
        ]
        result, _ = self._execute(task, script, role="coach", mode="teaching")
        self.assertEqual(result["status"], "partial")
        fresh = self.store.agent_task(task["task_id"])
        self.assertEqual(fresh["status"], "partial")
        self.assertIsNotNone(self.store.draft(task["task_id"], "plan-b"))

    # ------------------------------------------------------------ 持久等待子任务
    def test_waiting_task_stops_run_without_blocking(self):
        self.registry.register(
            "spawn_child", "启动一个子任务并返回等待引用。", {"type": "object"},
            lambda args, allow: {"status": "waiting_task",
                                 "waiting_on": {"kind": "agent_task",
                                                "task_id": "atask-child"}},
            roles=("coach", "author", "teacher"))
        task = self._task(intent="author_course", goal="生成课程")
        # 子任务结束状态由处理器直接写回任务 (模拟委派工具的持久等待登记)。
        original = self.registry.get("spawn_child")["handler"]

        def handler(args, allow):
            out = original(args, allow)
            self.store.update_agent_task(task["task_id"], status="waiting_task")
            return out

        self.registry.get("spawn_child")["handler"] = handler
        script = [{"tool_calls": [tool_call("spawn_child", {}, "s1")]}]
        result, _ = self._execute(task, script)
        self.assertEqual(result["status"], "waiting_tool")
        fresh = self.store.agent_task(task["task_id"])
        self.assertEqual(fresh["status"], "waiting_task")
        self.assertEqual(fresh["result"]["waiting_on"]["task_id"], "atask-child")

    # ------------------------------------------------------------ 草稿补丁与教师脱敏 (AG-03/AG-12)
    def test_draft_patch_conflict_and_teacher_redaction(self):
        task = self._task(intent="author_course", goal="写课件")
        allow = {"task_id": task["task_id"], "mode": "teacher", "allow_answer": True}
        created = self._handler("draft_create")({
            "kind": "course-teacher", "artifact_id": "course-teacher",
            "content": TEACHER}, allow)
        self.assertEqual(created["revision"], 1)
        with self.assertRaises(CoachError) as malformed:
            self._handler("draft_create")({
                "kind": "course-teacher", "artifact_id": "bad-teacher",
                "content": {"pages": [{"slide_id": "s1"}], "answer_key": {}}}, allow)
        self.assertEqual(malformed.exception.code, "resource_missing")
        with self.assertRaises(CoachError) as bad:
            self._handler("draft_patch")({
                "artifact_id": "course-teacher", "expected_revision": 9,
                "ops": [{"op": "set", "path": "slides.slide-02.answer",
                         "value": "E5"}]}, allow)
        self.assertEqual(bad.exception.code, "revision_conflict")
        patched = self._handler("draft_patch")({
            "artifact_id": "course-teacher", "expected_revision": 1,
            "ops": [{"op": "set", "path": "slides.slide-02.answer", "value": "E5"}]}, allow)
        self.assertEqual(patched["revision"], 2)
        student = self._handler("draft_read")(
            {"artifact_id": "course-teacher"},
            {"task_id": task["task_id"], "mode": "student", "allow_answer": False})
        self.assertTrue(student["redacted"])
        self.assertNotIn("E5", json.dumps(student, ensure_ascii=False))
        teacher = self._handler("draft_read")({"artifact_id": "course-teacher"}, allow)
        self.assertEqual(teacher["content"]["slides"]["slide-02"]["answer"], "E5")

    def test_load_course_draft_copies_baseline_for_local_revision(self):
        from llmboard.course_store import CourseStore, build_capture_beginner
        CourseStore(self.root, store=self.store).write_bundle(build_capture_beginner())
        task = self._task(intent="revise_course", goal="精简第3页",
                          constraints={"course_id": "capture-beginner", "base_version": 1,
                                       "target_slide_ids": ["slide-03"]})
        allow = {"task_id": task["task_id"], "mode": "teacher", "allow_answer": True}
        loaded = self._handler("load_course_draft")(
            {"course_id": "capture-beginner", "version": 1}, allow)
        self.assertEqual(loaded["version"], 1)
        self.assertEqual(len(loaded["slide_ids"]), 8)
        deck = self.store.draft(task["task_id"], "course-deck")
        self.assertEqual(len(deck["content"]["lessons"][0]["slides"]), 8)
        patched = self._handler("draft_patch")({
            "artifact_id": "course-deck", "expected_revision": deck["revision"],
            "ops": [{"op": "set", "path": "lessons.0.slides.2.narration",
                     "value": "精简后的第三页讲解。"}]}, allow)
        self.assertEqual(patched["revision"], deck["revision"] + 1)
        # 基线版本本身未被改动。
        base = self.courses.bundle("capture-beginner", 1)
        self.assertNotEqual(base.slide("slide-03")["narration"], "精简后的第三页讲解。")

    # ------------------------------------------------------------ 存储层契约
    def test_task_input_revision_conflict_and_event_cursor(self):
        task = self._task(intent="answer", goal="回答")
        with self.assertRaises(CoachError) as bad:
            apply_task_input(self.store, task["task_id"], text="补充",
                             expected_revision=99)
        self.assertEqual(bad.exception.code, "revision_conflict")
        updated = apply_task_input(self.store, task["task_id"], text="补充约束",
                                   constraints_patch={"days": 3}, expected_revision=1)
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(updated["constraints"]["days"], 3)
        events = self.store.agent_task_events(task["task_id"])
        self.assertTrue(events)
        self.assertEqual(self.store.agent_task_events(task["task_id"], since=events[-1]["seq"]), [])
        _ = evaluate_completion(updated, self.store, self.courses)

    # ------------------------------------------------------------ 既有工具改为异步等待
    def test_request_course_generation_is_async_by_default(self):
        registry = build_registry(self.store, self.context, api=self.fake_api)
        handler = registry.get("request_course_generation")["handler"]
        out = handler({"title": "吃子", "goal": "学会提子"},
                      {"model_config": {"model": "m"}, "run_id": "coach-1"})
        self.assertEqual(out["status"], "waiting_task")
        self.assertEqual(out["waiting_on"]["kind"], "generation_run")
        self.assertEqual(self.fake_api.start_generation.call_args.kwargs["wait"], 0)
        self.fake_api.generation_report.assert_not_called()

    def test_get_operation_result_pages_saved_result(self):
        task = self._task(intent="answer", goal="取回长结果")
        run = self.runtime.create_run(task["thread_id"], role="coach", task_id=task["task_id"])
        operation, created = self.store.begin_operation(
            run["run_id"], task["thread_id"], "big_tool", {},
            idempotency_key="op-test-1")
        self.assertTrue(created)
        self.store.finish_operation(operation["operation_id"],
                                    {"items": list(range(20)), "note": "完整结果"})
        handler = self._handler("get_operation_result")
        page = handler({"operation_id": operation["operation_id"],
                        "path": "items", "offset": 5, "limit": 3}, {})
        self.assertEqual(page["result"], [5, 6, 7])
        self.assertEqual(page["total"], 20)

    # ------------------------------------------------------------ 工具发现两层
    def test_tool_discovery_layers(self):
        task = self._task(intent="answer", goal="查工具")
        allow = {"task_id": task["task_id"], "role": "coach"}
        catalog = self._handler("list_tools")({}, allow)
        names = [item["name"] for item in catalog["tools"]]
        self.assertIn("draft_patch", names)
        described = self._handler("describe_tool")({"name": "draft_patch"}, allow)
        self.assertIn("expected_revision",
                      described["parameters"]["properties"])


class HttpFakeClient:
    """HTTP 层替身模型客户端: 按剧本返回 tool_calls / 正文。"""

    def __init__(self, turns):
        self.turns = list(turns)

    def chat(self, messages, max_tokens, tools=None):
        item = self.turns.pop(0) if self.turns else {"content": "收尾"}
        return {"message": item, "usage": {"input": 3, "output": 2}}

    def usage(self):
        return {"input": 3, "output": 2}


class AgentTaskHttpTests(unittest.TestCase):
    """统一任务入口的 HTTP 契约: 建任务、查状态、等待与取消 (§11)。"""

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
        handler = type("TestTaskHandler", (Handler,),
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

    def _wait_status(self, task_id, wanted, timeout=15):
        import time
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self._call("/coach/tasks/" + task_id)["task"]
            if last["status"] in wanted:
                return last
            time.sleep(0.1)
        self.fail(f"任务状态未在限时内到达 {wanted}: {last and last['status']}")

    def _with_client(self, client, fn):
        from unittest.mock import patch
        with patch.object(self._Studio, "_client", return_value=client), \
                patch.object(self._Studio, "_config",
                             return_value={"model": "test:fake", "effort": "low"}):
            return fn()

    def test_create_training_task_and_poll_to_success(self):
        # 精炼 §5: 种一条真实学习事件, 剧本引用它的 event_id (假 evt-1 会被拒)。
        seed_store = CoachStore(self.root)
        seeded, _created = seed_store.add_learning_event(
            "local", "problem_answer", "seed-http-1",
            concept_ids=["liberties"], correct=False,
            payload={"problem_id": "seed-http", "move": "D5"})
        seed_store.close()
        client = HttpFakeClient([
            {"tool_calls": [tool_call("draft_create", {
                "kind": "training_plan", "artifact_id": "plan-http",
                "content": {"days": [{"day": 1, "items": [{
                    "title": "数气练习", "concept_ids": ["liberties"],
                    "evidence_refs": [seeded["event_id"]]}]}]}}, "h1")]},
            {"tool_calls": [tool_call("training_validate", {}, "h2")]},
            {"tool_calls": [tool_call("training_publish",
                                      {"expected_task_revision": 1}, "h3")]},
            {"content": "三天安排的第一天: 数气练习。"},
        ])

        def run():
            created = self._call("/coach/tasks", {
                "request_id": "req-http-1", "intent": "training_plan",
                "goal": "根据答题表现制定训练安排", "deliverables": ["training_plan"]})
            self.assertTrue(created["task_id"].startswith("atask-"))
            self.assertTrue(created["run_id"])
            done = self._wait_status(created["task_id"], ("succeeded",))
            self.assertEqual(done["result"]["published_training_plan"]["artifact_id"],
                             "plan-http")
            detail = self._call("/coach/tasks/" + created["task_id"])
            self.assertTrue(detail["completion"]["ok"])
            kinds = {row["kind"] for row in detail["task"]["drafts"]}
            self.assertIn("training_plan", kinds)
            events = self._call("/coach/tasks/" + created["task_id"] + "/events")
            self.assertTrue(events["events"])

        self._with_client(client, run)

    def test_waiting_user_then_cancel(self):
        client = HttpFakeClient([
            {"tool_calls": [tool_call(
                "task_request_user", {"question": "需要哪份复盘数据?"}, "w1")]},
        ])

        def run():
            created = self._call("/coach/tasks", {
                "request_id": "req-http-2", "intent": "answer",
                "goal": "分析这盘棋的问题"})
            waiting = self._wait_status(created["task_id"], ("waiting_user",))
            self.assertEqual(waiting["open_questions"][0]["question"], "需要哪份复盘数据?")
            cancelled = self._call("/coach/tasks/" + created["task_id"] + "/cancel", {})
            self.assertEqual(cancelled["task"]["status"], "cancelled")

        self._with_client(client, run)


if __name__ == "__main__":
    unittest.main()
