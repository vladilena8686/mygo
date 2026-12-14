"""教练工作台 API (§13) 的测试: 会话路由、运行、课程与学习事件。"""

import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from llmboard.coach_store import CoachStore
from llmboard.coach_api import wait_for_run
from llmboard.course_store import CourseStore, build_capture_beginner
from llmboard.course_author import ModelCourseDrafter, TemplateCourseDrafter
from llmboard.game import GameError
from llmboard.server import Handler, Hub, _Httpd

ROOT = Path(__file__).resolve().parent


class CoachApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(ROOT / "benchmarks", self.root / "benchmarks")
        self.publish_course()
        self.hub = Hub(self.root, state_file=False)
        handler = type("TestCoachHandler", (Handler,), {"hub": self.hub, "web_root": ROOT / "web"})
        self.server = _Httpd(("127.0.0.1", 0), handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.stop_server)

    def publish_course(self):
        store = CoachStore(self.root)
        self.addCleanup(store.close)
        CourseStore(self.root, store=store).write_bundle(build_capture_beginner())

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join()
        self.hub.studio().coach_api.close()

    def call(self, path="", data=None):
        headers = {"Content-Type": "application/json"} if data is not None else {}
        body = json.dumps(data).encode() if data is not None else None
        with urlopen(Request(self.origin + "/api/ai" + path, body, headers), timeout=15) as response:
            return json.load(response)

    def wait_events(self, run_id, timeout=10):
        """运行在后台线程里跑, 事件要等一会儿才出来。"""
        deadline = time.monotonic() + timeout
        events = []
        while time.monotonic() < deadline:
            events = self.call("/coach/runs/" + run_id + "/events")["events"]
            if events:
                return events
            time.sleep(0.05)
        return events

    def fail_call(self, path="", data=None):
        with self.assertRaises(HTTPError) as bad:
            self.call(path, data)
        return json.load(bad.exception)

    # ------------------------------------------------------------ 会话
    def test_resolve_creates_then_reuses_a_thread(self):
        first = self.call("/coach/resolve", {"kind": "general"})
        self.assertTrue(first["created"])
        second = self.call("/coach/resolve", {"kind": "general"})
        self.assertFalse(second["created"])
        self.assertEqual(first["thread"]["thread_id"], second["thread"]["thread_id"])
        self.assertEqual(second["label"], "综合学习")

    def test_new_topic_switches_the_default_thread(self):
        first = self.call("/coach/resolve", {"kind": "general"})
        second = self.call("/coach/resolve", {"kind": "general", "new_topic": True})
        self.assertNotEqual(first["thread"]["thread_id"], second["thread"]["thread_id"])

    def test_thread_detail_lists_messages_and_runs(self):
        resolved = self.call("/coach/resolve", {"kind": "general"})
        thread_id = resolved["thread"]["thread_id"]
        detail = self.call("/coach/threads/" + thread_id)
        self.assertEqual(detail["thread"]["thread_id"], thread_id)
        self.assertEqual(detail["messages"], [])
        self.assertEqual(detail["runs"], [])
        threads = self.call("/coach/threads")["threads"]
        self.assertTrue(any(item["thread_id"] == thread_id for item in threads))

    def test_thread_detail_rebuilds_reasoning_for_history(self):
        # 思考只存在 run_events 里: 历史详情必须带回去, 否则刷新后思维链消失。
        store = self.hub.studio().coach_api.store
        thread = store.create_thread("local", "general", "reasoning-history",
                                     title="综合学习", is_default=0)
        store.append_message(thread["thread_id"], "user", "这手补哪?")
        run = store.create_run(thread["thread_id"], role="coach")
        store.append_event(run["run_id"], "reasoning.delta", {"content": "先数气。"})
        store.append_event(run["run_id"], "reasoning.delta",
                           {"content": "（该模型仅返回加密推理项，推理原文不可见）",
                            "note": True})
        store.append_message(thread["thread_id"], "assistant", "补在 C3。",
                             run_id=run["run_id"])
        detail = self.call("/coach/threads/" + thread["thread_id"])
        row = next(item for item in detail["runs"] if item["run_id"] == run["run_id"])
        self.assertEqual([item["text"] for item in row["reasoning"]],
                         ["先数气。", "（该模型仅返回加密推理项，推理原文不可见）"])
        self.assertEqual([item["note"] for item in row["reasoning"]], [False, True])

    def test_unknown_thread_is_a_404(self):
        with self.assertRaises(HTTPError) as bad:
            self.call("/coach/threads/thread-none")
        self.assertEqual(bad.exception.code, 404)

    # ------------------------------------------------------------ 多会话 (§6.4)
    def _store_thread(self, text, when=None, learner="local", resource="general",
                      kind="general"):
        store = self.hub.studio().coach_api.store
        row = store.create_thread(learner, kind, resource, title="综合学习",
                                  is_default=0)
        store.append_message(row["thread_id"], "user", text)
        store.append_message(row["thread_id"], "assistant", "好的")
        if when:
            store.write("UPDATE messages SET created_at = ? WHERE thread_id = ?",
                        (when, row["thread_id"]))
        return row["thread_id"]

    def test_general_thread_list_scope_search_and_cursor(self):
        first = self._store_thread("为什么总被双打吃", when="2026-12-12 09:00:00")
        second = self._store_thread("昨天那盘棋", when="2026-12-11 09:00:00")
        self._store_thread("课堂问题", resource="enrollment:e1", kind="course")
        self._store_thread("别人的", learner="other")
        page = self.call("/coach/threads?scope=general&limit=1")
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["threads"][0]["thread_id"], first)
        self.assertTrue(page["next_cursor"])
        rest = self.call("/coach/threads?scope=general&limit=1&cursor=" +
                         page["next_cursor"])
        self.assertEqual(rest["threads"][0]["thread_id"], second)
        found = self.call("/coach/threads?scope=general&search=" +
                          quote("双打吃"))
        self.assertEqual(found["total"], 1)
        self.assertEqual(found["threads"][0]["title"], "为什么总被双打吃")

    def test_thread_rename_archive_restore_and_read(self):
        thread_id = self._store_thread("原始标题来源")
        renamed = self.call("/coach/threads/" + thread_id + "/rename",
                            {"title": "周训练"})
        self.assertEqual(renamed["thread"]["title"], "周训练")
        detail = self.call("/coach/threads/" + thread_id)
        self.assertEqual(detail["thread"]["display_title"], "周训练")
        listed = self.call("/coach/threads?scope=general&search=" + quote("周训练"))
        self.assertEqual(listed["total"], 1)
        self.assertTrue(listed["threads"][0]["unread"])
        self.call("/coach/threads/" + thread_id + "/read", {})
        listed = self.call("/coach/threads?scope=general")
        self.assertFalse(listed["threads"][0]["unread"])
        self.call("/coach/threads/" + thread_id + "/archive", {})
        archived = self.call("/coach/threads?scope=general&status=archived")
        self.assertEqual([t["thread_id"] for t in archived["threads"]], [thread_id])
        # 已归档会话拒绝新消息 (409)
        payload = self.fail_call("/coach/runs", {
            "request_id": "archived-send", "thread_id": thread_id,
            "message": "在吗"})
        self.assertEqual(payload["code"], "context_stale")
        self.call("/coach/threads/" + thread_id + "/restore", {})
        active = self.call("/coach/threads?scope=general&status=active")
        self.assertEqual(active["total"], 1)

    def test_explicit_resolve_unknown_thread_does_not_fall_back(self):
        payload = self.fail_call("/coach/resolve", {"thread_id": "thread-none"})
        self.assertEqual(payload["code"], "resource_missing")

    def test_duplicate_request_id_returns_same_run_once(self):
        studio = self.hub.studio()
        client = SimpleNamespace(chat=lambda messages, limit, tools=None:
                                 {"message": {"content": "回复"},
                                  "usage": {"input": 3, "output": 2}})
        with patch.object(studio, "_config", side_effect=lambda value=None: dict(value or {})), \
                patch.object(studio, "_client", return_value=client):
            resolved = self.call("/coach/resolve", {"kind": "general"})
            thread_id = resolved["thread"]["thread_id"]
            body = {"request_id": "dup-1", "thread_id": thread_id, "message": "计数"}
            first = self.call("/coach/runs", body)
            second = self.call("/coach/runs", body)
            self.assertEqual(second["run_id"], first["run_id"])
            self.assertTrue(second.get("duplicate"))
            wait_for_run(studio.coach_api.store, first["run_id"], timeout=5)
            detail = self.call("/coach/threads/" + thread_id)
            user_texts = [m["content"] for m in detail["messages"]
                          if m["role"] == "user"]
            self.assertEqual(user_texts, ["计数"])

    def test_model_names_new_general_thread_once(self):
        studio = self.hub.studio()
        store = studio.coach_api.store
        calls = {"n": 0}

        def chat(messages, limit, tools=None):
            calls["n"] += 1
            return {"message": {"content": "《双打吃专题》\n"},
                    "usage": {"input": 10, "output": 4}}

        client = SimpleNamespace(chat=chat)
        thread_id = self._store_thread("为什么总被双打吃？")
        with patch.object(studio, "_client", return_value=client):
            title = studio.coach_api._maybe_name_thread(thread_id, {"model": "m"})
        self.assertEqual(title, "双打吃专题")
        self.assertEqual(store.thread(thread_id)["title"], "双打吃专题")
        self.assertEqual(store.thread(thread_id)["manual_title"], 0)
        # 已命名不再重复调用模型
        with patch.object(studio, "_client", return_value=client):
            self.assertEqual(studio.coach_api._maybe_name_thread(thread_id, {"model": "m"}), "")
        self.assertEqual(calls["n"], 1)

    def test_model_naming_skips_manual_title_and_course_threads(self):
        studio = self.hub.studio()
        store = studio.coach_api.store
        calls = {"n": 0}

        def chat(messages, limit, tools=None):
            calls["n"] += 1
            return {"message": {"content": "不应出现"}, "usage": {}}

        client = SimpleNamespace(chat=chat)
        manual_id = self._store_thread("原本的话题")
        store.set_thread_title(manual_id, "我的标题", manual=True)
        course_id = self._store_thread("课堂里的问题", resource="enrollment:e1",
                                       kind="course")
        with patch.object(studio, "_client", return_value=client):
            self.assertEqual(studio.coach_api._maybe_name_thread(manual_id, {"model": "m"}), "")
            self.assertEqual(studio.coach_api._maybe_name_thread(course_id, {"model": "m"}), "")
        self.assertEqual(calls["n"], 0)
        self.assertEqual(store.thread(manual_id)["title"], "我的标题")

    def test_thread_create_is_idempotent_by_client_key(self):
        first = self.call("/coach/threads", {"client_key": "ck-test-1"})
        again = self.call("/coach/threads", {"client_key": "ck-test-1"})
        self.assertTrue(first["created"])
        self.assertFalse(again["created"])
        self.assertEqual(first["thread"]["thread_id"],
                         again["thread"]["thread_id"])
        self.assertFalse(first["thread"]["is_default"])

    # ------------------------------------------------------------ 课程
    def test_courses_are_listed_and_readable(self):
        rows = self.call("/courses")["courses"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["course_id"], "capture-beginner")
        self.assertEqual(rows[0]["slides"], 8)
        view = self.call("/courses/capture-beginner/versions/1")
        self.assertEqual(len(view["lessons"][0]["slides"]), 8)
        self.assertIn("board-atari-01", view["materials"])

    def test_student_view_has_no_teacher_answers(self):
        text = json.dumps(self.call("/courses/capture-beginner/versions/1"))
        self.assertNotIn("correct_moves", text)
        self.assertNotIn("hints", text)

    def test_enrollment_starts_learning(self):
        enrolled = self.call("/enrollments", {"course_id": "capture-beginner", "allow_demo": True})
        self.assertEqual(enrolled["enrollment"]["course_id"], "capture-beginner")
        self.assertEqual(enrolled["enrollment"]["course_version"], 1)
        self.assertEqual(enrolled["activity"]["payload"]["slide_id"], "slide-01")
        detail = self.call("/enrollments/" + enrolled["enrollment"]["enrollment_id"])
        self.assertEqual(detail["progress"]["total_slides"], 8)
        self.assertEqual(detail["progress"]["done_slides"], 0)
        self.assertFalse(detail["outcome"]["passed"])

    def test_enrollment_reuses_same_course_version(self):
        # MC-06: 同课同版本再次开始学习应回到同一 Enrollment, 不新建第二份记录。
        first = self._enrolled()
        again = self.call("/enrollments", {"course_id": "capture-beginner", "allow_demo": True})
        self.assertEqual(again["enrollment"]["enrollment_id"],
                         first["enrollment"]["enrollment_id"])
        self.assertTrue(again.get("resumed"))
        self.assertEqual(again["activity"]["payload"]["slide_id"], "slide-01")

    def test_enrollment_without_a_course_is_rejected(self):
        payload = self.fail_call("/enrollments", {})
        self.assertEqual(payload["code"], "resource_missing")

    def test_demo_cannot_masquerade_as_a_published_coach_course(self):
        row = self.call("/courses")["courses"][0]
        self.assertEqual(row["status"], "demo")
        self.assertEqual(row["provenance"]["source"], "fixture")
        rejected = self.fail_call("/enrollments", {"course_id": "capture-beginner"})
        self.assertEqual(rejected["code"], "validation_failed")

    def test_database_withdrawal_blocks_enrollment_and_preserves_existing_progress(self):
        enrolled = self._enrolled()
        store = self.hub.studio().coach_api.store
        store.write("UPDATE course_versions SET status='withdrawn' WHERE course_id=?",
                    ("capture-beginner",))
        self.assertEqual(self.call("/courses")["courses"][0]["status"], "withdrawn")
        rejected = self.fail_call("/enrollments", {"course_id": "capture-beginner", "allow_demo": True})
        self.assertEqual(rejected["code"], "validation_failed")
        detail = self.call("/enrollments/" + enrolled["enrollment"]["enrollment_id"])
        self.assertEqual(detail["course"]["status"], "withdrawn")
        self.assertEqual(detail["progress"]["total_slides"], 8)

    # ------------------------------------------------------------ 学习事件
    def _enrolled(self):
        return self.call("/enrollments", {"course_id": "capture-beginner", "allow_demo": True})

    def test_activity_event_is_recorded_and_idempotent(self):
        enrolled = self._enrolled()
        activity_id = enrolled["activity"]["activity_id"]
        body = {"request_id": "req-1", "kind": "exercise_submitted", "slide_id": "slide-06",
                "answer": "F3"}
        first = self.call("/activities/" + activity_id + "/events", body)
        self.assertTrue(first["created"])
        self.assertTrue(first["event"]["correct"])
        second = self.call("/activities/" + activity_id + "/events", body)
        self.assertFalse(second["created"])
        self.assertTrue(second["duplicate"])

    def test_answer_is_judged_against_the_teacher_material(self):
        enrolled = self._enrolled()
        activity_id = enrolled["activity"]["activity_id"]
        wrong = self.call("/activities/" + activity_id + "/events",
                           {"request_id": "req-w", "kind": "exercise_submitted",
                            "slide_id": "slide-06", "answer": "F4"})
        self.assertFalse(wrong["event"]["correct"])

    def test_hint_event_returns_the_next_hint(self):
        enrolled = self._enrolled()
        activity_id = enrolled["activity"]["activity_id"]
        out = self.call("/activities/" + activity_id + "/events",
                        {"request_id": "req-h", "kind": "hint_requested",
                         "slide_id": "slide-06", "hint_level": 1})
        self.assertEqual(out["hint"]["level"], 1)
        self.assertTrue(out["hint"]["hint"])

    def test_learning_events_move_the_progress_forward(self):
        enrolled = self._enrolled()
        activity_id = enrolled["activity"]["activity_id"]
        self.call("/activities/" + activity_id + "/events",
                  {"request_id": "req-v", "kind": "page_viewed", "slide_id": "slide-01"})
        detail = self.call("/enrollments/" + enrolled["enrollment"]["enrollment_id"])
        self.assertEqual(detail["progress"]["done_slides"], 1)

    # ------------------------------------------------------------ Run
    def test_run_creation_returns_a_run_id(self):
        resolved = self.call("/coach/resolve", {"kind": "general"})
        out = self.call("/coach/runs", {"request_id": "req-run", "thread_id":
                                        resolved["thread"]["thread_id"],
                                        "message": "这口气还剩几个?"})
        self.assertTrue(out["run_id"])
        detail = self.call("/coach/runs/" + out["run_id"])
        self.assertIn(detail["run"]["status"],
                      ("queued", "running", "failed", "succeeded", "partial"))
        self.assertTrue(self.wait_events(out["run_id"]))

    def test_practice_agent_run_sees_question_context_and_tools(self):
        studio = self.hub.studio()
        seen = {}

        def chat(messages, limit, tools=None):
            seen["messages"] = messages
            seen["tools"] = [tool["function"]["name"] for tool in (tools or [])]
            return {"message": {"content": "先数白棋的气。"},
                    "usage": {"input": 5, "output": 4}}

        client = SimpleNamespace(chat=chat)
        context_ref = {"practice_session_id": "capture-center",
                       "question_id": "capture-center",
                       "selected_coord": "D4", "practice_state": "answering"}
        with patch.object(studio, "_config", side_effect=lambda value=None: dict(value or {})), \
                patch.object(studio, "_client", return_value=client):
            resolved = self.call("/coach/resolve", {
                "kind": "practice", "context_ref": context_ref})
            self.assertEqual(resolved["resource_key"],
                             "practice-session:capture-center")
            self.assertIn("capture-center", resolved["label"])
            self.assertIn("D4", resolved["label"])
            thread_id = resolved["thread"]["thread_id"]
            out = self.call("/coach/runs", {
                "request_id": "practice-q1", "thread_id": thread_id,
                "message": "给我安排训练，并提示这题该怎么想",
                "context_ref": context_ref})
            run = wait_for_run(studio.coach_api.store, out["run_id"], timeout=5)
        self.assertEqual(run["status"], "succeeded", run["error"])
        # 习题页问答不升级成训练/课程任务。
        self.assertEqual(studio.coach_api.store.agent_tasks(thread_id=thread_id), [])
        starter = json.loads((ROOT / "benchmarks" / "go-starter.json").read_text(
            encoding="utf-8-sig"))
        question_text = next(p["question"] for p in starter["problems"]
                             if p["id"] == "capture-center")
        joined = "\n".join(str(m.get("content") or "") for m in seen["messages"])
        self.assertIn("capture-center", joined)
        self.assertIn(question_text, joined)
        self.assertIn("尚未提交", joined)
        self.assertIn("D4", joined)
        self.assertIn("get_problem", seen["tools"])
        self.assertIn("get_position", seen["tools"])

    def test_practice_context_note_reveals_after_attempt_recorded(self):
        studio = self.hub.studio()
        api = studio.coach_api
        ref = {"question_id": "capture-center", "practice_state": "answering"}
        self.assertIn("尚未提交", api._context_note(ref))
        self.assertFalse(api._question_attempted("capture-center"))
        with studio.lock:
            studio.data["attempts"].append(
                {"id": "capture-center", "status": "correct"})
        self.assertTrue(api._question_attempted("capture-center"))
        self.assertIn("已提交本题或已看过解答", api._context_note(ref))

    def test_context_trigger_caps_window_at_setting(self):
        # 设置上限 600k: 模型真实窗口 1M 时触发点按 600k 算 (510k),
        # 模型真实窗口更小时按真实窗口算, 绝不超出。
        studio = self.hub.studio()
        api = studio.coach_api
        with studio.lock:
            studio.data["context_settings"] = {"coach_context_window_tokens": 600_000}
        with patch.object(studio, "_models", return_value=[
                {"id": "big", "context": 1_000_000},
                {"id": "small", "context": 200_000}]):
            self.assertEqual(api._context_trigger({"model": "big"}), 510_000)
            self.assertEqual(api._context_trigger({"model": "small"}), 170_000)
            self.assertEqual(api._context_trigger({"model": "unknown"}), 510_000)

    def test_coach_run_executes_with_explicit_model_and_stable_thread_session(self):
        studio = self.hub.studio()
        config = {"model": "opencode-go:muse-ember-1.1-free", "effort": "medium"}
        client = SimpleNamespace(chat=lambda messages, limit, tools=None:
                                 {"message": {"content": "这是模型回复"},
                                  "usage": {"input": 5, "output": 8}})
        with patch.object(studio, "_config", side_effect=lambda value=None: dict(value or {})), \
                patch.object(studio, "_client", return_value=client) as factory:
            resolved = self.call("/coach/resolve", {"kind": "general"})
            thread_id = resolved["thread"]["thread_id"]
            out = self.call("/coach/runs", {"request_id": "explicit-model", "thread_id": thread_id,
                                            "message": "说明提子条件", "model_config": config})
            run = wait_for_run(studio.coach_api.store, out["run_id"], timeout=5)
        self.assertEqual(run["status"], "succeeded", run["error"])
        self.assertEqual(run["model_config"], config)
        self.assertEqual(run["usage"], {"input": 5, "output": 8})
        self.assertEqual(factory.call_args.args[0], config)
        self.assertEqual(factory.call_args.kwargs["session_id"], thread_id)

    def test_run_without_a_message_is_rejected(self):
        resolved = self.call("/coach/resolve", {"kind": "general"})
        payload = self.fail_call("/coach/runs", {"request_id": "r", "thread_id":
                                                  resolved["thread"]["thread_id"]})
        self.assertEqual(payload["code"], "resource_missing")

    def test_run_without_a_request_id_is_rejected(self):
        resolved = self.call("/coach/resolve", {"kind": "general"})
        payload = self.fail_call("/coach/runs", {"thread_id": resolved["thread"]["thread_id"],
                                                  "message": "你好"})
        self.assertEqual(payload["code"], "resource_missing")

    def test_events_support_a_cursor(self):
        resolved = self.call("/coach/resolve", {"kind": "general"})
        out = self.call("/coach/runs", {"request_id": "req-run-2", "thread_id":
                                        resolved["thread"]["thread_id"], "message": "你好"})
        events = self.wait_events(out["run_id"])
        self.assertTrue(events)
        cursor = events[-1]["seq"]
        again = self.call("/coach/runs/" + out["run_id"] + "/events?since=" + str(cursor))
        self.assertEqual(again["events"], [])

    def test_run_events_missing_run_and_bad_cursor_are_structured_errors(self):
        missing = self.fail_call("/coach/runs/nope/events")
        self.assertEqual(missing["code"], "resource_missing")
        resolved = self.call("/coach/resolve", {"kind": "general"})
        out = self.call("/coach/runs", {"request_id": "req-events-bad", "thread_id":
                                        resolved["thread"]["thread_id"], "message": "你好"})
        bad = self.fail_call("/coach/runs/" + out["run_id"] + "/events?since=abc")
        self.assertEqual(bad["code"], "invalid_request", bad)
        self.assertNotIn("invalid literal", bad["error"])
        # 会话详情里的 runs 不再带 checkpoint.messages (与单查运行详情一致)。
        detail = self.call("/coach/threads/" + resolved["thread"]["thread_id"])
        for run in detail["runs"]:
            self.assertNotIn("messages", run.get("checkpoint") or {})

    def test_cancel_marks_the_run(self):
        resolved = self.call("/coach/resolve", {"kind": "general"})
        out = self.call("/coach/runs", {"request_id": "req-run-3", "thread_id":
                                        resolved["thread"]["thread_id"], "message": "你好"})
        cancelled = self.call("/coach/runs/" + out["run_id"] + "/cancel", {})
        self.assertEqual(cancelled["run"]["status"], "cancelled")

    # ------------------------------------------------------------ 课程生成
    def wait_generation(self, run_id, timeout=30):
        deadline = time.monotonic() + timeout
        payload = {}
        while time.monotonic() < deadline:
            payload = self.call("/courses/generations/" + run_id)["generation"]
            if payload["status"] in ("succeeded", "failed", "partial", "cancelled",
                                     "awaiting_review"):
                return payload
            time.sleep(0.05)
        return payload

    def test_generation_publishes_a_course(self):
        # This test exercises persistence and publication using an explicit fixture.
        author = self.hub.studio().coach_api.author
        author.drafter_factory = None
        author.drafter = TemplateCourseDrafter()
        out = self.call("/courses/generations", {
            # R4 后默认入口是 Agent 路径; 本用例测显式 legacy 兼容流水线 (模板夹具)。
            "executor": "legacy",
            "request_id": "gen-1", "course_id": "capture-drill", "title": "吃子入门",
            "goal": "学会找到棋块的最后一口气, 并在中心、边和角上完成提子。",
            "concept_ids": ["liberties", "capture", "atari"],
            "prerequisites": ["能看懂棋盘坐标"]})
        self.assertTrue(out["run_id"])
        payload = self.wait_generation(out["run_id"])
        self.assertEqual(payload["status"], "succeeded", payload)
        self.assertEqual(payload["executor_version"], "legacy-v1")
        self.assertEqual(payload["bundle_status"], "demo")
        self.assertEqual(payload["version"], 1)
        listed = {item["course_id"] for item in self.call("/courses")["courses"]}
        self.assertIn("capture-drill", listed)
        bundle = self.hub.studio().coach_api.courses.bundle("capture-drill", 1)
        self.assertEqual(bundle.manifest["generation"]["source"], "fixture")

    def test_generation_uses_the_requested_model_config(self):
        # 生成表单选的模型随请求进来后要盖过已保存的默认, 并落到运行记录里。
        author = self.hub.studio().coach_api.author
        author.drafter_factory = None
        author.drafter = TemplateCourseDrafter()
        chosen = {"model": "deepseek:deepseek-v4-pro", "effort": "high"}
        out = self.call("/courses/generations", {
            "executor": "legacy",
            "request_id": "gen-chosen", "course_id": "chosen-model-drill",
            "title": "选模型课", "goal": "学会找到棋块的最后一口气。",
            "model_config": chosen})
        payload = self.wait_generation(out["run_id"])
        self.assertEqual(payload["status"], "succeeded", payload)
        self.assertEqual(payload["model_config"], chosen)

    def test_generation_report_shows_stage_progress_and_timeline(self):
        author = self.hub.studio().coach_api.author
        author.drafter_factory = None
        author.drafter = TemplateCourseDrafter()
        out = self.call("/courses/generations", {
            "executor": "legacy",
            "request_id": "gen-visible", "course_id": "visible-drill",
            "title": "可见课", "goal": "学会找到棋块的最后一口气。"})
        payload = self.wait_generation(out["run_id"])
        self.assertEqual(payload["status"], "succeeded", payload)
        progress = payload["stage_progress"]
        self.assertEqual([item["label"] for item in progress],
                         ["目标解析", "大纲", "素材", "棋理验证", "页面编写", "教学审查", "发布"])
        self.assertTrue(all(item["state"] == "done" for item in progress))
        texts = [line["text"] for line in payload["timeline"]]
        self.assertIn("开始：目标解析", texts)
        self.assertIn("完成：发布", texts)
        self.assertTrue(any(t.startswith("验证（棋理验证）") for t in texts))
        self.assertTrue(any(t.startswith("验证（教学审查）") for t in texts))

    def test_generation_report_survives_course_deletion(self):
        author = self.hub.studio().coach_api.author
        author.drafter_factory = None
        author.drafter = TemplateCourseDrafter()
        out = self.call("/courses/generations", {
            "executor": "legacy",
            "request_id": "gen-deleted", "course_id": "deleted-drill",
            "title": "将被删的课", "goal": "学会找到棋块的最后一口气。"})
        payload = self.wait_generation(out["run_id"])
        self.assertEqual(payload["status"], "succeeded", payload)
        self.hub.studio().coach_api.courses.delete_course("deleted-drill")
        again = self.call("/courses/generations/" + out["run_id"])["generation"]
        self.assertEqual(again["status"], "succeeded")
        self.assertTrue(again["timeline"])

    def test_generation_timeline_aggregates_across_resumed_runs(self):
        # 恢复续跑产生后继 Run 后, 用后继 run_id 查生成详情仍能看到前一跳的过程行,
        # 且顺序是先旧后新 (用户看过程不能在恢复后只剩最新一跳)。
        api = self.hub.studio().coach_api
        store = api.store
        thread = store.create_thread("local", "general", "timeline-agg",
                                     title="t", is_default=0)
        task = store.create_agent_task(
            "local", thread["thread_id"], intent="author_course", goal="续跑课",
            deliverables=["course_version"], allowed_effects=["read_learning_data"])
        first = store.create_run(thread["thread_id"], role="author",
                                 task_id=task["task_id"])
        store.append_event(first["run_id"], "stage.started", {"stage": "spec"})
        store.append_event(first["run_id"], "model.completed",
                           {"input": 10, "cached_input": 5, "total_tokens": 20})
        store.update_run(first["run_id"], status="partial")
        store.update_agent_task(task["task_id"], status="partial",
                                current_run_id=first["run_id"])
        second = api.runtime.resume(first["run_id"])
        store.append_event(second["run_id"], "model.completed",
                           {"input": 30, "cached_input": 0, "total_tokens": 40})
        store.update_agent_task(task["task_id"], status="running",
                                current_run_id=second["run_id"])
        payload = self.call("/courses/generations/" + second["run_id"])["generation"]
        texts = [line["text"] for line in payload["timeline"]]
        self.assertTrue(any(t.startswith("开始") for t in texts), texts)
        self.assertTrue(any("共 20 tokens" in t for t in texts), texts)
        self.assertTrue(any("共 40 tokens" in t for t in texts), texts)
        first20 = next(i for i, t in enumerate(texts) if "共 20 tokens" in t)
        second40 = next(i for i, t in enumerate(texts) if "共 40 tokens" in t)
        self.assertLess(first20, second40)

    def test_generation_without_a_model_fails_instead_of_using_a_template(self):
        studio = self.hub.studio()
        with patch.object(studio, "_client", side_effect=GameError("missing model")):
            out = self.call("/courses/generations", {
                "request_id": "missing-model", "course_id": "must-not-be-authored",
                "title": "吃子入门", "goal": "学习一步提子"})
            result = self.wait_generation(out["run_id"])
        self.assertEqual(result["status"], "failed", result)
        self.assertIn("provider_error", result["error"])
        self.assertNotIn("must-not-be-authored",
                         {item["course_id"] for item in self.call("/courses")["courses"]})

    def test_starting_a_workspace_does_not_publish_developer_authored_courses(self):
        with tempfile.TemporaryDirectory() as folder:
            hub = Hub(Path(folder), state_file=False)
            api = hub.studio().coach_api
            try:
                self.assertEqual(api.courses.versions(), [])
            finally:
                api.close()

    def test_author_uses_saved_coach_model_and_effort(self):
        studio = self.hub.studio()
        api = studio.coach_api
        config = {"model": "deepseek:deepseek-v4-pro", "effort": "high"}
        with patch.object(studio, "_config", return_value=config), \
                patch.object(studio, "_client") as client_factory:
            drafter = api._drafter(config)
            self.assertIsInstance(drafter, ModelCourseDrafter)
            self.assertEqual(drafter.max_tokens, 48000)   # high 强度的单次输出上限
            drafter.client_factory()
            self.assertEqual(client_factory.call_args.args[0], config)
            self.assertEqual(client_factory.call_args.kwargs["timeout"], 300)

    def test_author_max_effort_gets_the_larger_output_cap(self):
        studio = self.hub.studio()
        api = studio.coach_api
        config = {"model": "opencode-go:muse-ember-1.1-free", "effort": "max"}
        with patch.object(studio, "_config", return_value=config), \
                patch.object(studio, "_client"):
            drafter = api._drafter(config)
            self.assertEqual(drafter.max_tokens, 64000)

    def test_generation_needs_a_request_id(self):
        payload = self.fail_call("/courses/generations", {"title": "吃子入门"})
        self.assertEqual(payload["code"], "resource_missing")

    def test_generation_needs_a_goal(self):
        payload = self.fail_call("/courses/generations", {"request_id": "gen-x"})
        self.assertEqual(payload["code"], "resource_missing")

    def test_generated_course_can_be_started(self):
        author = self.hub.studio().coach_api.author
        author.drafter_factory = None
        author.drafter = TemplateCourseDrafter()
        out = self.call("/courses/generations", {
            "executor": "legacy",
            "request_id": "gen-2", "course_id": "capture-drill", "title": "吃子入门",
            "goal": "学会找到棋块的最后一口气, 并完成提子。"})
        self.wait_generation(out["run_id"])
        started = self.call("/enrollments", {"course_id": "capture-drill", "allow_demo": True})
        self.assertTrue(started["enrollment"]["enrollment_id"])

    def test_revision_without_instruction_is_rejected(self):
        payload = self.fail_call("/courses/capture-beginner/revisions",
                                 {"request_id": "rev-x", "base_version": 1})
        self.assertEqual(payload["code"], "resource_missing")

    def test_revision_without_a_model_reports_provider_error(self):
        out = self.call("/courses/capture-beginner/revisions", {
            "request_id": "rev-1", "base_version": 1, "slide_ids": ["slide-01"],
            "operation": "edit_slide", "instruction": "把讲解写短一点"})
        payload = self.wait_generation(out["run_id"])
        self.assertEqual(payload["status"], "failed")
        self.assertIn("provider_error", payload["error"])

    def test_course_needing_review_cannot_be_started(self):
        store = CoachStore(self.root)
        self.addCleanup(store.close)
        bundle = build_capture_beginner()
        bundle.version = 9
        bundle.manifest["version"] = 9
        bundle.verification = {"schema": "llmboard.course-verification.v1",
                               "status": "needs_review"}
        CourseStore(self.root, store=store).write_bundle(bundle, status="needs_review")
        payload = self.fail_call("/enrollments", {"course_id": "capture-beginner",
                                                  "course_version": 9})
        self.assertEqual(payload["code"], "validation_failed")


if __name__ == "__main__":
    unittest.main()
