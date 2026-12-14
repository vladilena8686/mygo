"""课程包 (course_store) 的测试: 版本化落盘、六种页面与确定性验证器。"""

import json
import os
import tempfile
import unittest
from pathlib import Path

from llmboard.coach_store import CoachError, CoachStore
from llmboard.course_store import (SEED_COURSE_ID, SEED_COURSE_VERSION, CourseLibrary,
                                   CourseStore, build_capture_beginner, verify_bundle)
from llmboard.evidence import attach_evidence


class CourseStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = CoachStore(self.root)
        self.addCleanup(self.store.close)
        self.courses = CourseStore(self.root, store=self.store)

    # ------------------------------------------------------------ 种子课程
    def test_seed_course_has_the_eight_pages_of_the_spec(self):
        bundle = build_capture_beginner()
        slides = bundle.slides()
        self.assertEqual(len(slides), 8)
        kinds = [slide["type"] for slide in slides]
        self.assertEqual(kinds, ["concept", "concept", "concept", "comparison",
                                 "concept", "exercise", "demonstration", "prediction"])

    def test_seed_course_passes_the_verifier(self):
        report = verify_bundle(build_capture_beginner())
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["issues"], [])

    def test_seed_course_facts_match_the_boards(self):
        bundle = build_capture_beginner()
        by_id = {slide["slide_id"]: slide for slide in bundle.slides()}
        self.assertEqual(by_id["slide-01"]["facts"]["liberties"],
                         ["C6", "D5", "D7", "E6"])
        self.assertEqual(by_id["slide-04"]["facts"]["liberties"], ["D5", "E6"])
        self.assertEqual(by_id["slide-08"]["facts"]["liberties"], ["A4"])
        self.assertEqual(by_id["slide-07"]["facts"]["stone_count"], 2)

    # ------------------------------------------------------------ 验证器
    def test_wrong_liberty_count_is_caught(self):
        bundle = build_capture_beginner()
        bundle.slide("slide-01")["facts"]["liberty_count"] = 3
        report = verify_bundle(bundle)
        self.assertEqual(report["status"], "needs_review")
        self.assertTrue(any(item["slide_id"] == "slide-01"
                            for item in report["issues"]))

    def test_illegal_move_in_a_variation_is_caught(self):
        bundle = build_capture_beginner()
        bundle.material("board-atari-01")["variations"][0]["moves"] = ["C6"]
        report = verify_bundle(bundle)
        self.assertEqual(report["status"], "needs_review")
        self.assertTrue(any("变化" in item["evidence_ref"] for item in report["issues"]))

    def test_wrong_capture_count_in_a_variation_is_caught(self):
        bundle = build_capture_beginner()
        bundle.material("board-atari-01")["variations"][0]["expect_captures"] = 3
        report = verify_bundle(bundle)
        self.assertEqual(report["status"], "needs_review")
        self.assertTrue(any("提子" in item["evidence_ref"] for item in report["issues"]))

    def test_action_outside_the_whitelist_is_caught(self):
        bundle = build_capture_beginner()
        bundle.slide("slide-01")["steps"][0]["action"] = "destroy_board"
        report = verify_bundle(bundle)
        self.assertEqual(report["status"], "needs_review")
        self.assertTrue(any(item["severity"] == "error" for item in report["issues"]))

    def test_missing_material_is_caught(self):
        bundle = build_capture_beginner()
        bundle.slide("slide-01")["board_ref"] = "board-not-here"
        report = verify_bundle(bundle)
        self.assertEqual(report["status"], "needs_review")

    def test_exercise_without_an_answer_is_caught(self):
        bundle = build_capture_beginner()
        bundle.teacher["slides"].pop("slide-06")
        report = verify_bundle(bundle)
        self.assertEqual(report["status"], "needs_review")
        self.assertTrue(any(item["slide_id"] == "slide-06" for item in report["issues"]))

    def test_completion_pointing_at_a_missing_step_is_caught(self):
        bundle = build_capture_beginner()
        bundle.slide("slide-01")["completion"]["step_ids"] = ["step-99"]
        report = verify_bundle(bundle)
        self.assertEqual(report["status"], "needs_review")

    # ------------------------------------------------------------ 证据关口 (§10.3)
    def _evidence_bundle(self, level, required=True):
        bundle = build_capture_beginner()
        if required:
            bundle.manifest["evidence_required"] = True
        if level:
            for body in bundle.materials.values():
                attach_evidence(body, level)
        return bundle

    def test_evidence_required_blocks_materials_without_evidence(self):
        report = verify_bundle(self._evidence_bundle(None))
        self.assertEqual(report["status"], "needs_review")
        hits = [c for c in report["checks"] if c["check"] == "evidence_level"]
        self.assertTrue(hits and all(c["status"] == "fail" for c in hits))
        self.assertTrue(any("仍待验证" in i["evidence_ref"] for i in report["issues"]))

    def test_evidence_required_blocks_draft_level(self):
        report = verify_bundle(self._evidence_bundle("draft"))
        self.assertEqual(report["status"], "needs_review")

    def test_engine_reviewed_goes_to_content_review(self):
        report = verify_bundle(self._evidence_bundle("engine_reviewed"))
        self.assertEqual(report["status"], "needs_review")
        self.assertTrue(any("进入内容复核" in i["evidence_ref"] for i in report["issues"]))

    def _proven_rhombus_bundle(self):
        """带真实证书绑定的单素材课程包 (v2 关口要求证书与题面一致)。"""
        from llmboard import life
        from llmboard.course_author import material_from_intent
        from llmboard.course_store import CourseBundle
        from llmboard.game import Game
        from llmboard.life_problem import history_of
        sgf = material_from_intent(
            {"size": 9, "color": "b", "turn": "w",
             "group": ["A1", "B1", "C1", "A2", "C2", "A3", "B3", "C3"],
             "liberties": ["B2"]})
        game = Game.from_sgf(sgf)
        game.goto_end()
        board, _meta = game.replay(with_history=True)
        hist = history_of(game)
        outcome = life.solve(board, "A2", "w", goal_kind="force_clean_capture",
                             to_play="w", ko_rule=game.ko_rule,
                             history={"hashes": hist["hashes"],
                                      "turns": hist["turns"], "_status": "known"})
        self.assertEqual(outcome["query_verdict"], "proven", outcome.get("reason_code"))
        material = {"material_id": "m1", "sgf": sgf, "turn": "w",
                    "targets": {"g": {"coord": "A2", "color": "b"}},
                    "notes": [], "variations": []}
        attach_evidence(
            material, "proven",
            life={"target": "A2", "attacker": "w", "result": "dead",
                  "claimed": "dead", "query_verdict": "proven",
                  "position_status": "dead"},
            certificate=outcome["certificate_full"],
            certificate_hash=outcome["certificate_full"]["hash"],
            problem_hash=outcome["problem_hash"],
            variation=outcome["variation"],
            conditions=outcome["conditions"])
        bundle = CourseBundle(
            "evidence-test", 1,
            manifest={"schema": "llmboard.course-manifest.v1",
                      "course_id": "evidence-test", "version": 1,
                      "title": "证据关口", "goal": "验证 proven 绑定",
                      "evidence_required": True},
            deck={"schema": "llmboard.course-deck.v1", "lessons": [{
                "lesson_id": "lesson-01", "slides": [{
                    "schema": "llmboard.lesson-slide.v1", "slide_id": "slide-01",
                    "type": "concept", "title": "菱形", "board_ref": "m1",
                    "narration": "看菱形", "steps": [],
                    "completion": {"kind": "viewed", "step_ids": []},
                    "verification_ref": "verification-slide-01"}]}]},
            teacher={"schema": "llmboard.course-teacher.v1", "slides": {}},
            materials={"m1": material})
        return bundle

    def test_canonical_and_proven_pass_the_gate(self):
        # canonical: 须有可信审定来源标记 (v2, §7)
        bundle = self._evidence_bundle(None)
        for body in bundle.materials.values():
            attach_evidence(body, "canonical", source="bank:golaxy-test")
        report = verify_bundle(bundle)
        self.assertEqual(report["status"], "ready", report["issues"])
        # proven: 须有与素材题面绑定并独立核验通过的证书
        report = verify_bundle(self._proven_rhombus_bundle())
        self.assertEqual(report["status"], "ready", report["issues"])

    def test_forged_proven_without_certificate_fails_the_gate(self):
        bundle = self._proven_rhombus_bundle()
        body = bundle.material("m1")
        body["evidence"].pop("certificate", None)
        body["evidence"].pop("certificate_hash", None)
        report = verify_bundle(bundle)
        self.assertEqual(report["status"], "needs_review")

    def test_gate_only_applies_when_manifest_asks_for_it(self):
        report = verify_bundle(self._evidence_bundle("draft", required=False))
        self.assertEqual(report["status"], "ready")

    # ------------------------------------------------------------ 落盘
    def test_write_bundle_creates_the_version_directory(self):
        bundle = build_capture_beginner()
        result = self.courses.write_bundle(bundle)
        self.assertEqual(result["status"], "ready")
        path = Path(result["path"])
        self.assertTrue((path / "manifest.json").is_file())
        self.assertTrue((path / "deck.json").is_file())
        self.assertTrue((path / "teacher.json").is_file())
        self.assertTrue((path / "verification.json").is_file())
        self.assertTrue((path / "materials" / "board-atari-01.json").is_file())

    def test_write_bundle_commits_the_database_reference(self):
        self.courses.write_bundle(build_capture_beginner())
        row = self.store.course_version(SEED_COURSE_ID, SEED_COURSE_VERSION)
        self.assertEqual(row["status"], "ready")
        self.assertEqual(row["title"], "吃子入门")
        self.assertTrue(row["manifest_hash"].startswith("sha256:"))
        self.assertIn("deck.json", row["files"])

    def test_published_version_cannot_be_rewritten(self):
        self.courses.write_bundle(build_capture_beginner())
        with self.assertRaises(CoachError) as bad:
            self.courses.write_bundle(build_capture_beginner())
        self.assertEqual(bad.exception.code, "revision_conflict")

    def test_read_bundle_round_trips(self):
        self.courses.write_bundle(build_capture_beginner())
        bundle = self.courses.read_bundle(SEED_COURSE_ID, SEED_COURSE_VERSION)
        self.assertEqual(bundle.manifest["course_id"], SEED_COURSE_ID)
        self.assertEqual(len(bundle.slides()), 8)
        self.assertIn("board-atari-01", bundle.materials)
        self.assertEqual(bundle.verification["status"], "ready")

    def test_reading_a_missing_version_is_a_resource_error(self):
        with self.assertRaises(CoachError) as bad:
            self.courses.read_bundle("nope", 9)
        self.assertEqual(bad.exception.code, "resource_missing")

    def test_incomplete_writes_are_found_and_can_be_discarded(self):
        course_dir = self.courses.version_dir(SEED_COURSE_ID)
        os.makedirs(course_dir, exist_ok=True)
        stray = os.path.join(course_dir, ".tmp-half-written")
        os.makedirs(stray, exist_ok=True)
        found = self.courses.scan_incomplete()
        self.assertEqual(len(found), 1)
        self.assertEqual(self.courses.discard_incomplete(), 1)
        self.assertEqual(self.courses.scan_incomplete(), [])

    # ------------------------------------------------------------ 读取侧
    def test_library_serves_materials_and_slides(self):
        self.courses.write_bundle(build_capture_beginner())
        library = CourseLibrary(self.root, store=self.store)
        self.assertIn("AB[dd]", library.material_sgf("board-atari-01"))
        self.assertTrue(library.check_slide(SEED_COURSE_ID, "slide-01"))
        with self.assertRaises(CoachError) as bad:
            library.check_slide(SEED_COURSE_ID, "slide-99")
        self.assertEqual(bad.exception.code, "resource_missing")

    def test_library_lists_published_courses(self):
        self.courses.write_bundle(build_capture_beginner())
        library = CourseLibrary(self.root, store=self.store)
        rows = library.list_courses()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["course_id"], SEED_COURSE_ID)
        self.assertEqual(rows[0]["slides"], 8)
        self.assertEqual(rows[0]["status"], "demo")
        self.assertEqual(rows[0]["provenance"]["source"], "fixture")

    def _write_second_version(self):
        bundle = build_capture_beginner()
        bundle.version = 2
        bundle.manifest = dict(bundle.manifest, version=2)
        return self.courses.write_bundle(bundle)

    def test_delete_course_removes_all_versions_files_and_db_rows(self):
        self.courses.write_bundle(build_capture_beginner())
        self._write_second_version()
        thread = self.store.create_thread("local", "course", "enrollment:x:1")
        enrollment = self.store.create_enrollment(
            "local", SEED_COURSE_ID, 1, thread["thread_id"])
        activity = self.store.create_activity(
            thread["thread_id"], enrollment_id=enrollment["enrollment_id"])
        result = self.courses.delete_course(SEED_COURSE_ID)
        self.assertEqual(result["versions"], [1, 2])
        self.assertEqual(self.courses.list_versions(SEED_COURSE_ID), [])
        self.assertFalse(os.path.exists(self.courses.version_dir(SEED_COURSE_ID)))
        self.assertIsNone(self.store.course_version(SEED_COURSE_ID, 1))
        self.assertIsNone(self.store.course_version(SEED_COURSE_ID, 2))
        self.assertIsNone(self.store.enrollment(enrollment["enrollment_id"]))
        self.assertIsNone(self.store.activity(activity["activity_id"]))

    def test_delete_course_single_version_keeps_the_rest(self):
        self.courses.write_bundle(build_capture_beginner())
        self._write_second_version()
        result = self.courses.delete_course(SEED_COURSE_ID, version=1)
        self.assertEqual(result["versions"], [1])
        self.assertEqual(self.courses.list_versions(SEED_COURSE_ID),
                         [(SEED_COURSE_ID, 2)])
        self.assertIsNone(self.store.course_version(SEED_COURSE_ID, 1))
        self.assertIsNotNone(self.store.course_version(SEED_COURSE_ID, 2))

    def test_delete_missing_course_is_a_resource_error(self):
        with self.assertRaises(CoachError) as bad:
            self.courses.delete_course("no-such-course")
        self.assertEqual(bad.exception.code, "resource_missing")
        with self.assertRaises(CoachError):
            self.courses.delete_course("../escape")
        with self.assertRaises(CoachError):
            self.courses.delete_course("a/b")

    def test_student_view_keeps_pages_but_drops_teacher_files(self):
        self.courses.write_bundle(build_capture_beginner())
        library = CourseLibrary(self.root, store=self.store)
        view = library.student_view(SEED_COURSE_ID)
        self.assertEqual(len(view["lessons"][0]["slides"]), 8)
        text = json.dumps(view)
        self.assertNotIn("correct_moves", text)
        self.assertNotIn("hints", text)
        self.assertIn("board-atari-01", view["materials"])


if __name__ == "__main__":
    unittest.main()
