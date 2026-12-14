"""外部 Harness 协议 (§14) 的测试: lease、幂等提交、课程草稿共用验证器、复核与证据接口、题库工具。"""

import contextlib
import io
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from unittest.mock import patch

from llmboard.ai import _cached_tokens
from llmboard.cli import build_parser, cmd_coach
from llmboard.coach_agent import SUMMARY_PREFIX
from llmboard.coach_api import CoachApi
from llmboard.coach_session import TRIGGER_TOKENS, estimate_tokens
from llmboard.coach_store import CoachError, CoachStore
from llmboard.coach_tools import build_registry
from llmboard.course_store import CourseBundle, build_capture_beginner
from llmboard.evidence import EvidenceLedger
from llmboard.game import GameError
from llmboard.server import Handler, Hub, _Httpd

ROOT = Path(__file__).resolve().parent


def bundle_dict(bundle):
    return {"course_id": bundle.course_id, "version": bundle.version,
            "manifest": dict(bundle.manifest), "deck": bundle.deck,
            "teacher": bundle.teacher, "materials": bundle.materials}


class FakeStudio:
    """CoachApi 只需要工作区根与模型配置入口; 不接模型 (生成不在这里测)。"""

    def __init__(self, root):
        self.hub = SimpleNamespace(root=root)
        self.records = None
        self.quiz = None
        self.data = {"model_config": {}}

    def _config(self, value=None):
        return value if isinstance(value, dict) else {}

    def _context_settings(self):
        # 模拟真实 Studio._context_settings 补齐默认值后的字典 (产品默认 600k 窗口上限)。
        return {"coach_context_window_tokens": 600_000}

    def _client(self, *args, **kwargs):
        raise GameError("测试没有模型")


class StoreProtocolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = CoachStore(self.temp.name)
        self.addCleanup(self.store.close)

    def test_lease_lifecycle_and_mutual_exclusion(self):
        task = self.store.create_task(kind="course_revision", title="改课件")
        self.assertEqual(task["status"], "pending")
        self.assertEqual(task["revision"], 1)
        claimed = self.store.claim_task(task["task_id"], "alice")
        self.assertEqual(claimed["status"], "leased")
        with self.assertRaises(CoachError) as bad:
            self.store.claim_task(task["task_id"], "bob")
        self.assertEqual(bad.exception.code, "revision_conflict")
        with self.assertRaises(CoachError):
            self.store.renew_task(task["task_id"], "bob")
        renewed = self.store.renew_task(task["task_id"], "alice", ttl=60)
        self.assertGreater(renewed["lease_expires"], 0)

    def test_expired_lease_can_be_taken_over(self):
        task = self.store.create_task(title="短租")
        self.store.claim_task(task["task_id"], "alice", ttl=0)
        claimed = self.store.claim_task(task["task_id"], "bob", ttl=60)
        self.assertEqual(claimed["lease_owner"], "bob")

    def test_submit_checks_owner_and_revision_and_is_idempotent(self):
        task = self.store.create_task(title="提交测试")
        tid = task["task_id"]
        self.store.claim_task(tid, "alice")
        with self.assertRaises(CoachError) as bad:
            self.store.submit_task(tid, "bob", "op-bob", result={})
        self.assertEqual(bad.exception.code, "revision_conflict")
        with self.assertRaises(CoachError) as bad:
            self.store.submit_task(tid, "alice", "op-1", expected_revision=99, result={})
        self.assertEqual(bad.exception.code, "revision_conflict")
        done = self.store.submit_task(tid, "alice", "op-1", expected_revision=1,
                                      result={"draft": 1})
        self.assertFalse(done["idempotent"])
        self.assertEqual(done["task"]["status"], "done")
        self.assertEqual(done["task"]["revision"], 2)
        repeat = self.store.submit_task(tid, "alice", "op-1", expected_revision=1,
                                        result={"draft": 2})
        self.assertTrue(repeat["idempotent"])
        self.assertEqual(len(self.store.task_ops(tid)), 1)

    def test_claiming_a_finished_task_fails(self):
        task = self.store.create_task(title="已结束")
        self.store.claim_task(task["task_id"], "alice")
        self.store.submit_task(task["task_id"], "alice", "op-1", result={})
        with self.assertRaises(CoachError) as bad:
            self.store.claim_task(task["task_id"], "bob")
        self.assertEqual(bad.exception.code, "revision_conflict")


class ApiProtocolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.api = CoachApi(FakeStudio(Path(self.temp.name)))
        self.addCleanup(self.api.close)

    def test_task_routes_create_claim_submit(self):
        created = self.api.post(["harness", "tasks"],
                                {"kind": "course_revision", "title": "外部任务"}, "")
        task = created["task"]
        listed = self.api.get(["harness", "tasks"], {"status": "pending"})
        self.assertEqual([row["task_id"] for row in listed["tasks"]], [task["task_id"]])
        claimed = self.api.post(["harness", "tasks", task["task_id"], "claim"],
                                {"owner": "cli", "ttl": 120}, "")
        self.assertEqual(claimed["task"]["status"], "leased")
        detail = self.api.get(["harness", "tasks", task["task_id"]], {})
        self.assertEqual(detail["task"]["lease_owner"], "cli")
        submitted = self.api.post(
            ["harness", "tasks", task["task_id"], "submit"],
            {"owner": "cli", "operation_id": "op-api-1", "expected_revision": 1,
             "result": {"ok": True}}, "")
        self.assertFalse(submitted["idempotent"])
        again = self.api.post(
            ["harness", "tasks", task["task_id"], "submit"],
            {"owner": "cli", "operation_id": "op-api-1", "expected_revision": 1,
             "result": {"ok": True}}, "")
        self.assertTrue(again["idempotent"])

    def test_harness_course_uses_the_same_verifier_and_stays_a_candidate(self):
        result = self.api.post(["harness", "courses"],
                               {"bundle": bundle_dict(build_capture_beginner())}, "")
        self.assertEqual(result["verification_status"], "ready")
        self.assertEqual(result["bundle_status"], "needs_review")
        publication = self.api.courses.publication(result["course_id"], result["version"])
        self.assertEqual(publication["status"], "needs_review")
        self.assertNotEqual(publication["provenance"]["source"], "builtin-coach")
        # 同一版本再交一次: 不重写已存在的版本。
        duplicate = self.api.post(["harness", "courses"],
                                  {"bundle": bundle_dict(build_capture_beginner())}, "")
        self.assertEqual(duplicate["bundle_status"], "exists")

    def test_harness_course_with_broken_reference_fails_verification(self):
        body = bundle_dict(build_capture_beginner())
        del body["materials"]["board-atari-01"]
        result = self.api.post(["harness", "courses"], {"bundle": body}, "")
        self.assertEqual(result["verification_status"], "needs_review")
        self.assertTrue(any("素材不存在" in i["evidence_ref"]
                            for i in result["verification"]["issues"]))

    def test_harness_course_evidence_gate_blocks_draft_materials(self):
        body = bundle_dict(build_capture_beginner())
        body["manifest"]["evidence_required"] = True
        result = self.api.post(["harness", "courses"], {"bundle": body}, "")
        self.assertEqual(result["verification_status"], "needs_review")
        checks = result["verification"]["checks"]
        self.assertTrue(any(c["check"] == "evidence_level" and c["status"] == "fail"
                            for c in checks))

    def test_activity_judging_is_scoped_to_the_enrolled_course(self):
        # 两门课同名 slide-06 答案不同 (F3 vs F6): 判题/提示必须按 enrollment 作用域。
        self.api.courses.write_bundle(build_capture_beginner(), status="demo")
        other = json.loads(json.dumps(bundle_dict(build_capture_beginner())))
        other["course_id"] = "other-course"
        other["manifest"]["course_id"] = "other-course"
        other["teacher"]["slides"]["slide-06"]["answer"] = "F6"
        other["teacher"]["slides"]["slide-06"]["correct_moves"] = ["F6"]
        other["teacher"]["slides"]["slide-06"]["hints"] = ["本题独有提示-one", "本题独有提示-two"]
        bundle2 = CourseBundle("other-course", 1, manifest=other["manifest"],
                               deck=other["deck"], teacher=other["teacher"],
                               materials=other["materials"])
        self.api.courses.write_bundle(bundle2, status="demo")
        enrolled = self.api.post(["enrollments"],
                                 {"course_id": "other-course", "allow_demo": True}, "")
        activity_id = enrolled["activity"]["activity_id"]
        judged = self.api._activity_event(
            activity_id, {"kind": "exercise_submitted", "request_id": "scope-1",
                          "slide_id": "slide-06", "answer": "F6"})
        self.assertTrue(judged["event"]["correct"])
        hinted = self.api._activity_event(
            activity_id, {"kind": "hint_requested", "request_id": "scope-2",
                          "slide_id": "slide-06", "hint_level": 1})
        self.assertIn("本题独有提示", hinted["hint"]["hint"])

    def test_delete_course_route_removes_the_course(self):
        self.api.courses.write_bundle(build_capture_beginner(), status="demo")
        deleted = self.api.post(["courses", "capture-beginner", "delete"], {}, "")
        self.assertTrue(deleted["deleted"])
        self.assertEqual(deleted["versions"], [1])
        self.assertEqual(self.api.courses.list_courses(), [])
        with self.assertRaises(CoachError) as bad:
            self.api.post(["courses", "capture-beginner", "delete"], {}, "")
        self.assertEqual(bad.exception.code, "resource_missing")

    def test_delete_course_route_can_target_one_version(self):
        self.api.courses.write_bundle(build_capture_beginner(), status="demo")
        second = build_capture_beginner()
        second.version = 2
        second.manifest = dict(second.manifest, version=2)
        self.api.courses.write_bundle(second, status="demo")
        deleted = self.api.post(["courses", "capture-beginner", "delete"],
                                {"version": 2}, "")
        self.assertEqual(deleted["versions"], [2])
        self.assertEqual([c["version"] for c in self.api.courses.list_courses()], [1])

    def test_review_and_evidence_routes(self):
        # v2 (§7): API 裸登记 proven 无证书绑定 -> 有效等级 draft, 不凭字符串授予
        recorded = self.api.post(["evidence"], {"material_id": "mx", "level": "proven"}, "")
        self.assertEqual(recorded["level"], "draft")
        self.assertTrue(recorded["entries"])
        self.api.evidence.enqueue("mx2", title="待复核")
        queue = self.api.get(["review", "queue"], {"status": "pending"})
        self.assertEqual(len(queue["items"]), 1)
        item_id = queue["items"][0]["item_id"]
        decided = self.api.post(["review", "items", item_id, "decide"],
                                {"decision": "approve", "decided_by": "tester"}, "")
        self.assertEqual(decided["level"], "canonical")
        detail = self.api.get(["evidence"], {"material_id": "mx2"})
        self.assertEqual(detail["level"], "canonical")
        self.assertTrue(detail["entries"])


class BankToolTests(unittest.TestCase):
    """教练通过题库工具取题 (§6.2): 学生阶段不回答案。"""

    class FakeBank:
        ROW = {"id": "p1", "topic": "吃子", "rank": "starter",
               "question": "黑棋只剩几口气?", "sgf": "(;SZ[9]AB[dd])",
               "size": 9, "turn": "w", "seen_before": False}

        def bank_sample(self, topic=None, rank=None, count=3, exclude_ids=None,
                        exclude_seen=False, max_stones=None, max_size=None,
                        allowed_ranks=None, deterministic=False):
            return [dict(self.ROW)]

        def bank_get(self, pid, reveal=False):
            self.last_reveal = reveal
            row = dict(self.ROW)
            if reveal:
                row["answers"] = ["D5"]
            return row

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = CoachStore(self.temp.name)
        self.addCleanup(self.store.close)
        self.bank = self.FakeBank()
        api = SimpleNamespace(studio=self.bank)
        self.registry = build_registry(self.store, SimpleNamespace(), api=api)

    def test_find_problems_returns_student_view(self):
        handler = self.registry.get("find_problems")["handler"]
        result = handler({"topic": "吃子"}, {"mode": "student", "allow_answer": False})
        self.assertEqual(result["problems"][0]["id"], "p1")
        self.assertNotIn("answers", result["problems"][0])

    def test_get_problem_hides_answer_from_students(self):
        handler = self.registry.get("get_problem")["handler"]
        result = handler({"problem_id": "p1", "reveal": True},
                         {"mode": "student", "allow_answer": False})
        self.assertTrue(result["reveal_denied"])
        self.assertNotIn("answers", result)
        self.assertEqual(result["board_ref"]["sgf"], self.FakeBank.ROW["sgf"])

    def test_get_problem_reveals_answer_to_teachers(self):
        handler = self.registry.get("get_problem")["handler"]
        result = handler({"problem_id": "p1", "reveal": True},
                         {"mode": "teacher", "allow_answer": True})
        self.assertEqual(result["answers"], ["D5"])

    def test_grade_problem_records_verdict_once_per_request(self):
        handler = self.registry.get("grade_problem")["handler"]
        allow = {"mode": "student", "allow_answer": False}
        first = handler({"problem_id": "p1", "move": "d5", "request_id": "grade-1"}, allow)
        self.assertTrue(first["correct"])
        self.assertTrue(first["recorded"])
        self.assertNotIn("answers", first)
        again = handler({"problem_id": "p1", "move": "d5", "request_id": "grade-1"}, allow)
        self.assertTrue(again["correct"])
        self.assertFalse(again["recorded"])
        events = [e for e in self.store.learning_events("local")
                  if e["kind"] == "problem_answer"]
        self.assertEqual(len(events), 1)

    def test_grade_problem_wrong_move_and_invalid_coord(self):
        handler = self.registry.get("grade_problem")["handler"]
        allow = {"mode": "student", "allow_answer": False}
        wrong = handler({"problem_id": "p1", "move": "A1", "request_id": "grade-2"}, allow)
        self.assertFalse(wrong["correct"])
        with self.assertRaises(CoachError):
            handler({"problem_id": "p1", "move": "??", "request_id": "grade-3"}, allow)


class CliCoachTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def run_cli(self, *argv):
        args = build_parser().parse_args(["--offline", "coach", *argv])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cmd_coach(args, root=self.root)
        text = out.getvalue()
        payload = None
        try:
            payload = json.loads(text)
        except ValueError:
            pass
        return code, text, payload

    def test_task_claim_submit_cycle_and_idempotency(self):
        code, _text, payload = self.run_cli("create-task", "--title", "cli任务", "--json")
        self.assertEqual(code, 0, payload)
        task_id = payload["task"]["task_id"]
        code, _text, payload = self.run_cli("claim", task_id, "--owner", "cli", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(payload["task"]["status"], "leased")
        draft = self.root / "draft.json"
        draft.write_text(json.dumps({"note": "产物"}), encoding="utf-8")
        code, _text, payload = self.run_cli(
            "submit", task_id, "--owner", "cli", "--operation-id", "op-cli-1",
            "--file", str(draft), "--json")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["task"]["status"], "done")
        self.assertFalse(payload["idempotent"])
        code, _text, payload = self.run_cli(
            "submit", task_id, "--owner", "cli", "--operation-id", "op-cli-1",
            "--file", str(draft), "--json")
        self.assertEqual(code, 0)
        self.assertTrue(payload["idempotent"])
        code, text, _payload = self.run_cli(
            "submit", task_id, "--owner", "cli", "--operation-id", "op-cli-2",
            "--expected-revision", "1", "--file", str(draft), "--json")
        self.assertEqual(code, 1)
        self.assertIn("revision_conflict", text)

    def test_evidence_and_review_cli(self):
        code, _text, payload = self.run_cli(
            "evidence", "--material", "m1", "--level", "canonical", "--json")
        self.assertEqual(code, 0)
        # v2: 无可信来源的 canonical 裸登记降为 draft (人工复核路径仍可 canonical)
        self.assertEqual(payload["level"], "draft")
        store = CoachStore(self.root)
        try:
            EvidenceLedger(store).enqueue("m2", title="待复核")
        finally:
            store.close()
        code, _text, payload = self.run_cli("review", "--json")
        self.assertEqual(code, 0)
        item_id = payload["items"][0]["item_id"]
        code, _text, payload = self.run_cli(
            "decide", item_id, "--decision", "approve", "--by", "tester", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(payload["level"], "canonical")

    def test_delete_course_cli(self):
        from llmboard.course_store import CourseLibrary
        CourseLibrary(self.root).write_bundle(
            build_capture_beginner(), status="demo")
        code, _text, payload = self.run_cli(
            "delete-course", "capture-beginner", "--json")
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["deleted"])
        self.assertEqual(payload["deleted_versions"], 1)
        self.assertEqual(CourseLibrary(self.root).list_courses(), [])
        code, text, _payload = self.run_cli("delete-course", "capture-beginner")
        self.assertEqual(code, 1)
        self.assertIn("resource_missing", text)

    def test_verify_cli_uses_the_shared_verifier(self):
        bundle = build_capture_beginner()
        good = self.root / "good.json"
        good.write_text(json.dumps(bundle_dict(bundle), ensure_ascii=False), encoding="utf-8")
        code, text, _payload = self.run_cli("verify", "--file", str(good))
        self.assertEqual(code, 0, text)
        bad_body = bundle_dict(build_capture_beginner())
        del bad_body["materials"]["board-atari-01"]
        bad = self.root / "bad.json"
        bad.write_text(json.dumps(bad_body, ensure_ascii=False), encoding="utf-8")
        code, text, _payload = self.run_cli("verify", "--file", str(bad))
        self.assertEqual(code, 1)
        self.assertIn("素材不存在", text)


class HttpHarnessTests(unittest.TestCase):
    """经真实 HTTP 路由的冒烟: ai_web 分发到 CoachApi 的新分支 (含题库工具)。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "benchmarks").mkdir(parents=True)
        shutil.copyfile(ROOT / "benchmarks" / "go-starter.json",
                        self.root / "benchmarks" / "go-starter.json")
        self.hub = Hub(self.root, state_file=False)
        handler = type("TestHarnessHandler", (Handler,), {"hub": self.hub, "web_root": ROOT / "web"})
        self.server = _Httpd(("127.0.0.1", 0), handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join()
        self.hub.studio().coach_api.close()

    def call(self, path="", data=None):
        headers = {"Content-Type": "application/json"} if data is not None else {}
        body = json.dumps(data).encode() if data is not None else None
        with urlopen(Request(self.origin + "/api/ai" + path, body, headers), timeout=15) as resp:
            return json.load(resp)

    def fail_call(self, path="", data=None):
        with self.assertRaises(HTTPError) as bad:
            self.call(path, data)
        return json.load(bad.exception)

    def test_task_routes_over_http(self):
        created = self.call("/harness/tasks", {"kind": "course_revision", "title": "HTTP任务"})
        task_id = created["task"]["task_id"]
        listed = self.call("/harness/tasks?status=pending")
        self.assertTrue(any(row["task_id"] == task_id for row in listed["tasks"]))
        self.call(f"/harness/tasks/{task_id}/claim", {"owner": "http-cli", "ttl": 120})
        rejected = self.fail_call(
            f"/harness/tasks/{task_id}/submit",
            {"owner": "http-cli", "operation_id": "op-http-1",
             "expected_revision": 99, "result": {}})
        self.assertEqual(rejected["code"], "revision_conflict")

    def test_bank_tools_with_real_studio(self):
        studio = self.hub.studio()
        api = studio.coach_api
        find = api.registry.get("find_problems")["handler"]
        result = find({"count": 2}, {"mode": "student", "allow_answer": False})
        self.assertTrue(result["problems"])
        first = result["problems"][0]
        self.assertNotIn("answers", first)
        self.assertTrue(first["sgf"].startswith("(;"))
        get = api.registry.get("get_problem")["handler"]
        problem = get({"problem_id": first["id"], "reveal": True},
                      {"mode": "student", "allow_answer": False})
        self.assertTrue(problem["reveal_denied"])
        self.assertNotIn("answers", problem)
        self.assertEqual(problem["board_ref"]["sgf"], first["sgf"])


class ContextManagementTests(unittest.TestCase):
    """Runtime 路径的上下文管理 (§5): 固定前缀 + 冻结摘要 + 水位 + 预算尾部。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.api = CoachApi(FakeStudio(Path(self.temp.name)))
        self.addCleanup(self.api.close)
        resolved = self.api._resolve({"kind": "general"})
        self.thread_id = resolved["thread"]["thread_id"]

    def say(self, role, content):
        self.api.store.append_message(self.thread_id, role, content)

    def test_summary_is_injected_right_after_the_system_prompt(self):
        self.say("user", "第一问")
        self.say("assistant", "第一答")
        built = self.api._build_messages(self.thread_id, summary="冻结要点",
                                         budget_tokens=10 ** 9)
        self.assertEqual(built[0]["role"], "system")
        self.assertTrue(built[1]["content"].startswith(SUMMARY_PREFIX))
        self.assertIn("冻结要点", built[1]["content"])
        self.assertEqual([m["content"] for m in built[2:]], ["第一问", "第一答"])

    def test_budget_keeps_only_the_tail_turns(self):
        for index in range(6):
            self.say("user", f"第{index}轮问题" + "问" * 3000)
            self.say("assistant", f"第{index}轮回答" + "答" * 3000)
        built = self.api._build_messages(self.thread_id, budget_tokens=9000)
        texts = " ".join(m["content"] for m in built)
        self.assertNotIn("第0轮", texts)
        self.assertIn("第5轮", texts)
        total = estimate_tokens("".join(m["content"] for m in built))
        self.assertLessEqual(total, 9000 + 2100)   # 前缀 + 按轮截断的一轮 slack

    def test_prefix_is_stable_as_history_grows(self):
        self.say("user", "问一")
        self.say("assistant", "答一")
        first = self.api._build_messages(self.thread_id, summary="摘要",
                                         budget_tokens=10 ** 9)
        self.say("user", "问二")
        self.say("assistant", "答二")
        second = self.api._build_messages(self.thread_id, summary="摘要",
                                          budget_tokens=10 ** 9)
        self.assertEqual(second[:len(first)], first)

    def test_prepare_context_compacts_and_watermarks(self):
        class FailingClient:
            def chat(self, messages, max_tokens=None, **kwargs):
                raise GameError("模型不可用, 走确定性摘要")

        class CompactStudio(FakeStudio):
            def _client(self, *args, **kwargs):
                return FailingClient()

        api = CoachApi(CompactStudio(Path(self.temp.name)))
        self.addCleanup(api.close)
        tid = api._resolve({"kind": "general"})["thread"]["thread_id"]
        for index in range(6):
            api.store.append_message(tid, "user", f"第{index}轮问题" + "问" * 6000)
            api.store.append_message(tid, "assistant", f"第{index}轮回答" + "答" * 6000)
        with patch("llmboard.coach_api.needs_compaction", return_value=True):
            summary = api._prepare_context(tid, model_config={"model": "m", "effort": "low"})
        self.assertIn("第0轮问题", summary)          # fallback 摘要覆盖了被丢弃的轮次
        segments = api.store.segments(tid)
        self.assertGreater(segments[-1].get("compacted_seq") or 0, 0)
        built = api._build_messages(tid, budget_tokens=10 ** 9)
        texts = " ".join(m["content"] for m in built[2:])
        self.assertNotIn("第0轮问题" + "问" * 100, texts)
        self.assertIn("第5轮问题", texts)

    def test_context_note_binds_the_current_slide_board(self):
        self.api.courses.write_bundle(build_capture_beginner(), status="demo")
        enrollment = self.api.store.create_enrollment(
            "local", "capture-beginner", 1, self.thread_id)
        note = self.api._context_note({
            "enrollment_id": enrollment["enrollment_id"],
            "slide_id": "slide-01", "selected_coord": "D6"})
        self.assertIn("board-iso-center-01", note)
        self.assertIn("D6", note)
        self.assertIn("get_position", note)
        self.say("user", "这块棋有几口气？")
        built = self.api._build_messages(
            self.thread_id, summary="", budget_tokens=10 ** 9,
            context_ref={"enrollment_id": enrollment["enrollment_id"],
                         "slide_id": "slide-01", "selected_coord": "D6"})
        # 注记在整段最后 (当前问题之后), 不插进历史中间破坏跨轮前缀。
        self.assertEqual(built[-2]["content"], "这块棋有几口气？")
        self.assertEqual(built[-1]["role"], "system")
        self.assertIn("当前讨论对象", built[-1]["content"])
        self.assertIn("本轮选中的交叉点：D6", built[-1]["content"])

    def test_history_rebuild_keeps_tool_calls_and_results_for_the_cache_prefix(self):
        # 跨轮重建的历史必须与上轮实际发送序列逐字一致 (含 tool_calls 与
        # 工具结果), 否则前缀在第一条工具调用处断裂, 命中率只剩系统提示。
        self.say("user", "第一问")
        calls = [{"id": "c1", "type": "function",
                  "function": {"name": "inspect_groups", "arguments": "{}"}}]
        self.api.store.append_message(self.thread_id, "assistant", "先读盘。",
                                      tool_calls=calls, run_id="run-x")
        self.api.store.append_message(self.thread_id, "tool", '{"liberties": ["D5"]}',
                                      run_id="run-x", tool_call_id="c1")
        self.say("assistant", "结论如下。")
        self.say("user", "第二问")
        built = self.api._build_messages(self.thread_id, summary="",
                                         budget_tokens=10 ** 9)
        roles = [m["role"] for m in built]
        self.assertEqual(roles, ["system", "user", "assistant", "tool",
                                 "assistant", "user"])
        self.assertEqual(built[2]["tool_calls"], calls)
        self.assertEqual(built[3], {"role": "tool", "tool_call_id": "c1",
                                    "content": '{"liberties": ["D5"]}'})

    def test_persisted_context_note_is_not_duplicated_when_rebuilt(self):
        # _create_run 落盘的注记下一轮重建时已在历史里, 组装不该再追加同一条。
        self.api.courses.write_bundle(build_capture_beginner(), status="demo")
        enrollment = self.api.store.create_enrollment(
            "local", "capture-beginner", 1, self.thread_id)
        ref = {"enrollment_id": enrollment["enrollment_id"], "slide_id": "slide-01"}
        note = self.api._note_message(ref)
        self.say("user", "第一问")
        self.api.store.append_message(self.thread_id, "system", note["content"],
                                      run_id="run-x")
        self.say("assistant", "第一答")
        self.say("user", "第二问")
        # _create_run 的真实顺序: 当轮注记落盘在当轮用户消息之后再建消息。
        self.api.store.append_message(self.thread_id, "system", note["content"],
                                      run_id="run-y")
        built = self.api._build_messages(self.thread_id, summary="",
                                         budget_tokens=10 ** 9, context_ref=ref)
        hits = [m for m in built
                if m["role"] == "system" and m["content"] == note["content"]]
        # 两轮各一条 (位置与发送序列对齐), 组装时不该再追加第三条。
        self.assertEqual(len(hits), 2)
        self.assertEqual(built[-1]["content"], note["content"])

    def test_context_trigger_uses_the_model_window_when_known(self):
        # 有设置时: 未知模型只用设置上限 (600k - 15% = 510000)。
        self.assertEqual(self.api._context_trigger({"model": "unknown"}), 510_000)
        # 已知模型窗口更小时取较小者: min(600k, 256k) - 38400 = 217600。
        self.api.studio._models = lambda: [{"id": "big-1", "context": 256000}]
        self.assertEqual(self.api._context_trigger({"model": "big-1"}), 256000 - 38400)
        # 用户自定义小窗口优先于模型窗口: 100000 - max(15%, 16000) = 84000。
        self.api.studio._context_settings = lambda: {"coach_context_window_tokens": 100_000}
        self.assertEqual(self.api._context_trigger({"model": "big-1"}), 84_000)
        # 无设置 (取设置失败) 回落模块常量 128k 窗口, 与 TRIGGER_TOKENS 一致。
        self.api.studio._context_settings = None
        self.assertEqual(TRIGGER_TOKENS, 108_800)
        self.assertEqual(self.api._context_trigger({"model": "big-1"}), TRIGGER_TOKENS)


class CachedTokenTests(unittest.TestCase):
    def test_cached_tokens_from_each_providers_usage_shape(self):
        self.assertEqual(_cached_tokens({"prompt_cache_hit_tokens": 42}), 42)
        self.assertEqual(_cached_tokens({"prompt_tokens_details": {"cached_tokens": 7}}), 7)
        self.assertEqual(_cached_tokens({"cache_read_input_tokens": 9}), 9)
        self.assertEqual(_cached_tokens({"prompt_tokens": 100}), 0)
        self.assertEqual(_cached_tokens({}), 0)


if __name__ == "__main__":
    unittest.main()
