"""教练会话路由与上下文 (coach_context) 的测试: 恢复、切换、绑定与披露。"""

import tempfile
import unittest
from pathlib import Path

from llmboard.coach_context import CoachContext
from llmboard.coach_store import CoachError, CoachStore


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = CoachStore(self.root)
        self.addCleanup(self.store.close)
        self.ctx = CoachContext(self.store)

    def test_resource_keys_follow_the_routing_table(self):
        self.assertEqual(self.ctx.resource_key("general"), "general")
        self.assertEqual(self.ctx.resource_key("course", enrollment_id="enr-1"),
                         "enrollment:enr-1")
        self.assertEqual(self.ctx.resource_key("practice", practice_session_id="ps-1"),
                         "practice-session:ps-1")
        self.assertEqual(self.ctx.resource_key("game", game_id="live-1"), "game:live-1")
        self.assertEqual(self.ctx.resource_key("report", report_id="r-1"), "report:r-1")
        with self.assertRaises(CoachError) as bad:
            self.ctx.resource_key("review")
        self.assertEqual(bad.exception.code, "resource_missing")

    def test_review_key_uses_the_same_record_hash(self):
        first = self.ctx.resource_key("review", record_id="g-1")
        second = self.ctx.resource_key("review", record_id="g-1")
        self.assertEqual(first, second)
        self.assertTrue(first.startswith("review:g-1:"))

    def test_resolve_reuses_the_default_thread(self):
        first = self.ctx.resolve(kind="general")
        second = self.ctx.resolve(kind="general")
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(first["thread"]["thread_id"], second["thread"]["thread_id"])

    def test_new_topic_switches_the_default_and_keeps_the_old_thread(self):
        first = self.ctx.resolve(kind="general")
        second = self.ctx.resolve(kind="general", new_topic=True)
        self.assertNotEqual(first["thread"]["thread_id"], second["thread"]["thread_id"])
        self.assertEqual(self.store.default_thread("local", "general")["thread_id"],
                         second["thread"]["thread_id"])
        self.assertEqual(self.store.thread(first["thread"]["thread_id"])["is_default"], 0)
        self.assertEqual(second["thread"]["origin"]["from_thread"], first["thread"]["thread_id"])

    def test_different_resources_get_different_threads(self):
        general = self.ctx.resolve(kind="general")
        course = self.ctx.resolve(kind="course", enrollment_id="enr-1")
        self.assertNotEqual(general["thread"]["thread_id"], course["thread"]["thread_id"])
        self.assertEqual(course["resource_key"], "enrollment:enr-1")

    def test_activity_resumes_its_own_thread(self):
        thread = self.ctx.resolve(kind="general")["thread"]
        activity = self.store.create_activity(thread["thread_id"], kind="lesson")
        resumed = self.ctx.resolve(activity_id=activity["activity_id"])
        self.assertEqual(resumed["thread"]["thread_id"], thread["thread_id"])

    def test_enrollment_resumes_the_course_thread(self):
        thread = self.ctx.resolve(kind="course", enrollment_id="enr-1")["thread"]
        enrollment = self.store.create_enrollment("local", "capture-beginner", 3,
                                                  thread["thread_id"])
        resumed = self.ctx.resolve(enrollment_id=enrollment["enrollment_id"])
        self.assertEqual(resumed["thread"]["thread_id"], thread["thread_id"])

    def test_unknown_activity_is_a_resource_error(self):
        with self.assertRaises(CoachError) as bad:
            self.ctx.resolve(activity_id="act-none")
        self.assertEqual(bad.exception.code, "resource_missing")

    def test_stale_course_version_is_reported(self):
        thread = self.ctx.resolve(kind="course", enrollment_id="enr-1")["thread"]
        enrollment = self.store.create_enrollment("local", "capture-beginner", 3,
                                                  thread["thread_id"])
        with self.assertRaises(CoachError) as bad:
            self.ctx.resolve(enrollment_id=enrollment["enrollment_id"],
                             context={"enrollment_id": enrollment["enrollment_id"],
                                      "course_version": 2})
        self.assertEqual(bad.exception.code, "context_stale")

    def test_transfer_packet_carries_source_and_goal(self):
        packet = self.ctx.transfer_packet(
            "thread-review-01",
            {"record_id": "record-01", "move_number": 43, "position_hash": "sha256:example"},
            "被打吃后能先数气，再判断逃子方法",
            concept_ids=["liberties", "atari", "escape"],
            evidence_refs=["evidence-record-01-move-43"])
        self.assertEqual(packet["source_thread_id"], "thread-review-01")
        self.assertEqual(packet["source_context"]["move_number"], 43)
        self.assertEqual(packet["concept_ids"], ["liberties", "atari", "escape"])
        self.assertEqual(packet["disclosure"], "teaching")
        self.assertTrue(packet["transfer_id"].startswith("transfer-"))

    def test_disclosure_hides_the_answer_before_submission(self):
        student = self.ctx.disclosure("student", "awaiting_student")
        self.assertFalse(student["allow_answer"])
        self.assertEqual(student["max_hint_level"], 1)
        after = self.ctx.disclosure("student", "completed")
        self.assertTrue(after["allow_answer"])
        teacher = self.ctx.disclosure("teacher", "awaiting_student")
        self.assertTrue(teacher["allow_answer"])
        self.assertEqual(teacher["max_hint_level"], 3)

    def test_practice_resolve_uses_session_from_context_and_reuses_thread(self):
        ctx_ref = {"practice_session_id": "q-1", "question_id": "q-1",
                   "practice_state": "answering"}
        first = self.ctx.resolve(kind="practice", context=ctx_ref)
        second = self.ctx.resolve(kind="practice", context=ctx_ref)
        self.assertEqual(first["resource_key"], "practice-session:q-1")
        self.assertEqual(first["thread"]["thread_id"], second["thread"]["thread_id"])
        self.assertNotEqual(first["thread"]["thread_id"],
                            self.ctx.resolve(kind="general")["thread"]["thread_id"])
        # 每道题一份独立会话: 只带 question_id 时按题派生会话标识。
        third = self.ctx.resolve(kind="practice", context={"question_id": "q-2"})
        self.assertEqual(third["resource_key"], "practice-session:q-2")
        self.assertNotEqual(third["thread"]["thread_id"],
                            first["thread"]["thread_id"])
        again = self.ctx.resolve(kind="practice", context={"question_id": "q-1"})
        self.assertEqual(again["thread"]["thread_id"], first["thread"]["thread_id"])
        # 显式 practice_session_id 优先于 question_id 派生结果。
        explicit = self.ctx.resolve(kind="practice", context={
            "practice_session_id": "local", "question_id": "q-3"})
        self.assertEqual(explicit["resource_key"], "practice-session:local")

    def test_practice_label_and_disclosure_follow_answer_state(self):
        label = self.ctx.context_label(
            {"question_id": "q-1", "selected_coord": "D4",
             "practice_state": "answering"})
        self.assertIn("q-1", label)
        self.assertIn("D4", label)
        self.assertIn("作答中", label)
        answering = self.ctx.practice_disclosure({"practice_state": "answering"})
        self.assertFalse(answering["allow_answer"])
        self.assertEqual(answering["max_hint_level"], 1)
        submitted = self.ctx.practice_disclosure({"practice_state": "submitted"})
        self.assertTrue(submitted["allow_answer"])
        self.assertEqual(submitted["max_hint_level"], 2)
        # 服务端有作答记录时覆盖前端的未答声明。
        forced = self.ctx.practice_disclosure(
            {"practice_state": "answering"}, attempted=True)
        self.assertTrue(forced["allow_answer"])

    def test_practice_bind_validates_question_and_selected_coord(self):
        from types import SimpleNamespace

        class FakeStudio:
            def bank_get(self, pid, reveal=False):
                if pid != "q-1":
                    raise Exception("no such problem")
                return {"id": pid, "size": 9, "turn": "b"}

        ctx = CoachContext(self.store, quiz=SimpleNamespace(studio=FakeStudio()))
        bound = ctx.bind({"question_id": "q-1", "selected_coord": "D4",
                          "practice_state": "answering"})
        self.assertEqual(bound["question_id"], "q-1")
        with self.assertRaises(CoachError) as bad:
            ctx.bind({"question_id": "q-missing"})
        self.assertEqual(bad.exception.code, "resource_missing")
        with self.assertRaises(CoachError) as bad:
            ctx.bind({"question_id": "q-1", "selected_coord": "Z9"})
        self.assertEqual(bad.exception.code, "context_stale")
        with self.assertRaises(CoachError) as bad:
            ctx.bind({"question_id": "q-1", "practice_state": "guessed"})
        self.assertEqual(bad.exception.code, "context_stale")

    def test_context_label_describes_the_subject(self):
        self.assertEqual(self.ctx.context_label({"slide_id": "slide-05",
                                                 "course_id": "capture-beginner"}),
                         "capture-beginner · slide-05")
        self.assertEqual(self.ctx.context_label({"record_id": "g-1", "move_number": 43}),
                         "棋谱 g-1 · 第 43 手")
        self.assertEqual(self.ctx.context_label({}), "综合学习")


if __name__ == "__main__":
    unittest.main()
