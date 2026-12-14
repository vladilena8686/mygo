"""学习闭环 (learning_store) 的测试: 分级提示、判题、知识点表现与通过规则。"""

import tempfile
import unittest
from pathlib import Path

from llmboard.coach_store import CoachError, CoachStore
from llmboard.course_store import CourseLibrary, CourseStore, build_capture_beginner
from llmboard.learning_store import PASS_RULE, LearningStore


class LearningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = CoachStore(self.root)
        self.addCleanup(self.store.close)
        self.courses = CourseStore(self.root, store=self.store)
        self.courses.write_bundle(build_capture_beginner())
        self.library = CourseLibrary(self.root, store=self.store)
        self.learning = LearningStore(self.store, courses=self.library)
        self.thread = self.store.create_thread("local", "course", "enrollment:enr-1")
        self.enrollment = self.store.create_enrollment("local", "capture-beginner", 1,
                                                      self.thread["thread_id"])

    # ------------------------------------------------------------ 事件
    def test_the_same_request_id_produces_one_event(self):
        first = self.learning.record("exercise_submitted", "req-1", slide_id="slide-06",
                                     correct=True, answer="F3")
        second = self.learning.record("exercise_submitted", "req-1", slide_id="slide-06",
                                      correct=True, answer="F3")
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(len(self.store.learning_events("local")), 1)

    def test_a_request_id_is_required(self):
        with self.assertRaises(CoachError) as bad:
            self.learning.record("exercise_submitted", "")
        self.assertEqual(bad.exception.code, "resource_missing")

    def test_concepts_are_taken_from_the_slide(self):
        self.learning.record("exercise_submitted", "req-2", slide_id="slide-06",
                              correct=True, answer="F3")
        event = self.store.learning_events("local")[0]
        self.assertIn("capture", event["concept_ids"])

    # ------------------------------------------------------------ 提示
    def test_hints_are_graded_one_by_one(self):
        first = self.learning.next_hint("slide-06")
        self.assertEqual(first["level"], 1)
        self.assertTrue(first["hint"])
        second = self.learning.next_hint("slide-06", used_levels=1)
        self.assertEqual(second["level"], 2)
        third = self.learning.next_hint("slide-06", used_levels=2)
        self.assertEqual(third["level"], 3)
        self.assertFalse(third["exhausted"])
        fourth = self.learning.next_hint("slide-06", used_levels=3)
        self.assertTrue(fourth["exhausted"])
        self.assertEqual(fourth["hint"], "")

    def test_hint_use_is_recorded(self):
        self.learning.record("hint_requested", "req-h1", slide_id="slide-06", hint_level=1)
        report = self.learning.concept_report()
        row = [item for item in report if item["concept_id"] == "capture"][0]
        self.assertEqual(row["hints"], 1)

    # ------------------------------------------------------------ 判题
    def test_answer_checking_uses_the_teacher_material(self):
        ok = self.learning.check_answer("slide-06", "F3")
        self.assertTrue(ok["correct"])
        self.assertEqual(ok["expected"], ["F3"])
        bad = self.learning.check_answer("slide-06", "f4")
        self.assertFalse(bad["correct"])

    def test_a_slide_without_an_answer_is_not_judged(self):
        out = self.learning.check_answer("slide-01", "D5")
        self.assertIsNone(out["correct"])

    # ------------------------------------------------------------ 知识点表现
    def test_concept_progress_separates_first_correct_from_hints(self):
        self.learning.record("exercise_submitted", "r1", slide_id="slide-06", correct=False,
                              answer="F4")
        self.learning.record("exercise_submitted", "r2", slide_id="slide-06", correct=True,
                              answer="F3", hint_level=1)
        report = self.learning.concept_report()
        row = [item for item in report if item["concept_id"] == "capture"][0]
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["hints"], 1)
        self.assertEqual(row["first_correct"], 0)

    def test_first_correct_needs_no_hint_and_the_first_try(self):
        self.learning.record("exercise_submitted", "r1", slide_id="slide-06", correct=True,
                              answer="F3")
        report = self.learning.concept_report()
        row = [item for item in report if item["concept_id"] == "capture"][0]
        self.assertEqual(row["first_correct"], 1)

    def test_transfer_attempts_are_counted_apart(self):
        self.learning.record("exercise_submitted", "r1", slide_id="slide-08", correct=True,
                              answer="A4", transfer=True, seen_before=False)
        report = self.learning.concept_report()
        row = [item for item in report if item["concept_id"] == "capture"][0]
        self.assertEqual(row["transfer_attempts"], 1)
        self.assertEqual(row["transfer_correct"], 1)

    def test_skipped_slides_do_not_count_as_attempts(self):
        self.learning.record("skipped", "r1", slide_id="slide-06")
        report = self.learning.concept_report()
        rows = [item for item in report if item["concept_id"] == "capture"]
        self.assertEqual(rows, [])
        # 跳过本身留了记录, 只是没有算成一次作答。
        kinds = [event["kind"] for event in self.store.learning_events("local")]
        self.assertEqual(kinds, ["skipped"])

    # ------------------------------------------------------------ 通过规则
    def _passing_evidence(self):
        self.learning.record("exercise_submitted", "p1", slide_id="slide-08", correct=True,
                              answer="A4")
        self.learning.record("exercise_submitted", "p2", slide_id="slide-06", correct=True,
                              answer="F3")
        self.learning.record("exercise_submitted", "p3", slide_id="slide-08", correct=True,
                              answer="A4", transfer=True, seen_before=False)

    def test_the_rule_needs_two_shapes_and_one_transfer(self):
        self._passing_evidence()
        out = self.learning.outcome(self.enrollment["enrollment_id"])
        self.assertTrue(out["passed"])
        self.assertEqual(len(out["independent_shapes"]), 2)
        self.assertTrue(out["transfer_passed"])
        self.assertEqual(out["missing"], [])

    def test_one_shape_is_not_enough(self):
        self.learning.record("exercise_submitted", "p1", slide_id="slide-06", correct=True,
                              answer="F3")
        self.learning.record("exercise_submitted", "p2", slide_id="slide-08", correct=True,
                              answer="A4", transfer=True, seen_before=False)
        out = self.learning.outcome(self.enrollment["enrollment_id"])
        self.assertFalse(out["passed"])
        self.assertTrue(out["missing"])

    def test_a_seen_transfer_question_does_not_count(self):
        self.learning.record("exercise_submitted", "p1", slide_id="slide-08", correct=True,
                              answer="A4")
        self.learning.record("exercise_submitted", "p2", slide_id="slide-06", correct=True,
                              answer="F3")
        self.learning.record("exercise_submitted", "p3", slide_id="slide-08", correct=True,
                              answer="A4", transfer=True, seen_before=True)
        out = self.learning.outcome(self.enrollment["enrollment_id"])
        self.assertFalse(out["passed"])
        self.assertFalse(out["transfer_passed"])

    def test_the_rule_is_configurable(self):
        self._passing_evidence()
        rule = dict(PASS_RULE)
        rule["min_independent_correct"] = 1
        rule["require_transfer"] = False
        out = self.learning.outcome(self.enrollment["enrollment_id"], rule=rule)
        self.assertTrue(out["passed"])

    def test_outcome_of_an_unknown_enrollment_is_a_resource_error(self):
        with self.assertRaises(CoachError) as bad:
            self.learning.outcome("enr-none")
        self.assertEqual(bad.exception.code, "resource_missing")

    # ------------------------------------------------------------ 进度与活动
    def test_progress_counts_the_slides(self):
        self.learning.record("page_viewed", "g1", slide_id="slide-01")
        progress = self.learning.progress(self.enrollment["enrollment_id"])
        self.assertEqual(progress["total_slides"], 8)
        self.assertEqual(progress["done_slides"], 1)

    def test_mark_learned_counts_all_pages_without_faking_evidence(self):
        # 手动标记已学完: 页面进度全量, 但不写学习事件、不改变通过判定。
        self.learning.record("page_viewed", "g1", slide_id="slide-01")
        events_before = len(self.store.learning_events("local"))
        progress = self.learning.mark_learned(self.enrollment["enrollment_id"])
        self.assertTrue(progress["self_learned"])
        self.assertEqual(progress["done_slides"], progress["total_slides"])
        self.assertEqual(len(self.store.learning_events("local")), events_before)
        out = self.learning.outcome(self.enrollment["enrollment_id"])
        self.assertFalse(out["passed"])
        # 标记后再次 progress() 仍保持全量 (标记位持久化在 enrollment.progress)。
        again = self.learning.progress(self.enrollment["enrollment_id"])
        self.assertEqual(again["done_slides"], again["total_slides"])
        # 课程列表状态为 learned (已学习), 不是 passed (已通过)。
        row = [c for c in self.library.list_courses()
               if c["course_id"] == "capture-beginner"][0]
        self.assertEqual(row["learning_state"], "learned")
        self.assertFalse(row["passed"])

    def test_mark_learned_can_be_undone(self):
        self.learning.record("page_viewed", "g1", slide_id="slide-01")
        self.learning.mark_learned(self.enrollment["enrollment_id"])
        progress = self.learning.mark_learned(
            self.enrollment["enrollment_id"], learned=False)
        self.assertNotIn("self_learned", progress)
        self.assertEqual(progress["done_slides"], 1)
        row = [c for c in self.library.list_courses()
               if c["course_id"] == "capture-beginner"][0]
        self.assertEqual(row["learning_state"], "in_progress")

    def test_mark_learned_unknown_enrollment_is_a_resource_error(self):
        with self.assertRaises(CoachError) as bad:
            self.learning.mark_learned("enr-none")
        self.assertEqual(bad.exception.code, "resource_missing")

    def test_activity_state_moves_forward(self):
        activity = self.store.create_activity(self.thread["thread_id"], kind="slide",
                                              enrollment_id=self.enrollment["enrollment_id"])
        self.learning.record_activity_event(activity["activity_id"], "page_viewed", "a1",
                                            slide_id="slide-01")
        self.assertEqual(self.store.activity(activity["activity_id"])["state"], "active")
        self.learning.record_activity_event(activity["activity_id"], "exercise_submitted",
                                            "a2", slide_id="slide-06", correct=True,
                                            answer="F3")
        self.assertEqual(self.store.activity(activity["activity_id"])["state"], "submitted")

    def test_return_context_keeps_the_source(self):
        activity = self.store.create_activity(self.thread["thread_id"], kind="slide",
                                              enrollment_id=self.enrollment["enrollment_id"])
        self.learning.set_return_context(activity["activity_id"],
                                         {"record_id": "g-1", "move_number": 43})
        out = self.learning.return_context(activity["activity_id"])
        self.assertEqual(out["record_id"], "g-1")
        self.assertEqual(out["move_number"], 43)


if __name__ == "__main__":
    unittest.main()
