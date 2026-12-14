"""历史纠偏的回归检查：发布状态、来源与学习数据保存。"""

import hashlib
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path

from llmboard.coach_store import CoachStore
from llmboard.coach_runtime import CoachRuntime, ToolRegistry
from llmboard.course_author import CourseAuthor, ModelCourseDrafter
from llmboard.course_store import CourseLibrary, build_capture_beginner
from repair_course_publication import repair


class CourseProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = CoachStore(self.root)
        self.addCleanup(self.store.close)
        self.library = CourseLibrary(self.root, self.store)

    def publish(self, generation=None, model="seed-authored-v1"):
        bundle = build_capture_beginner()
        bundle.manifest["model_version"] = model
        if generation:
            bundle.manifest["generation"] = generation
        self.library.write_bundle(bundle)
        return bundle

    def test_seed_is_a_demo_even_when_board_verification_passes(self):
        self.publish()
        self.assertEqual(self.library.list_courses()[0]["status"], "demo")
        self.assertEqual(self.library.student_view("capture-beginner")["provenance"]["source"], "fixture")

    def test_generic_historical_model_label_does_not_prove_authorship(self):
        self.publish(model="model-authored")
        self.assertEqual(self.library.publication("capture-beginner")["status"], "needs_review")

    def model_bundle(self):
        self.store.ensure_learner()
        thread = self.store.create_thread("local", "course-author", "course-test", is_default=0)
        run = self.store.create_run(thread["thread_id"], role="author",
                                    model_config={"model": "test:model", "effort": "low"})
        self.store.append_event(run["run_id"], "model.completed",
                                {"model": "model", "finish_reason": "stop", "output_hash": "test-fixture-hash"})
        self.publish({"source": "builtin-coach", "run_id": run["run_id"], "model": "test:model"}, "test:model")
        return run

    def test_builtin_source_requires_a_matching_model_run(self):
        self.publish({"source": "builtin-coach", "run_id": "missing", "model": "test:model"}, "test:model")
        self.assertEqual(self.library.publication("capture-beginner")["status"], "needs_review")

    def test_builtin_with_recorded_run_can_be_published(self):
        self.model_bundle()
        self.assertEqual(self.library.publication("capture-beginner")["status"], "ready")

    def test_real_model_adapter_records_call_without_exposing_credentials(self):
        run = self.model_bundle()
        client = SimpleNamespace(model="model", effort="low", total_tokens=123,
                                 chat=lambda messages, limit: {"message": {"content": '{"title":"test"}'},
                                                                "finish_reason": "stop"})
        runtime = CoachRuntime(self.store, ToolRegistry())
        author = CourseAuthor(self.store, self.library, runtime=runtime,
                              drafter_factory=lambda config: ModelCourseDrafter(lambda: client))
        drafter = author._pick_drafter(run["model_config"], run["run_id"])
        self.assertEqual(drafter._ask("test", {})["title"], "test")
        record = self.store.run(run["run_id"])
        self.assertEqual(record["usage"], {"model_calls": 1, "total_tokens": 123,
                                           "input_tokens": 0, "cached_tokens": 0,
                                           "billable_tokens": 123})
        event = self.store.events(run["run_id"])[-1]
        self.assertEqual(event["type"], "model.completed")
        self.assertEqual(event["payload"]["max_output_tokens"], 32000)
        self.assertEqual(len(event["payload"]["output_hash"].split(":")[-1]), 64)

    def test_matching_config_without_model_call_does_not_prove_authorship(self):
        run = self.model_bundle()
        self.store.write("DELETE FROM run_events WHERE run_id=?", (run["run_id"],))
        self.assertEqual(self.library.publication("capture-beginner")["status"], "needs_review")

    def test_database_withdrawal_is_effective_despite_ready_files(self):
        self.model_bundle()
        self.store.write("UPDATE course_versions SET status='withdrawn'")
        self.assertEqual(self.library.list_courses()[0]["status"], "withdrawn")

    def test_correction_is_idempotent_and_keeps_files_progress_and_backup(self):
        self.publish()
        self.store.ensure_learner()
        thread = self.store.create_thread("local", "course", "sample")
        self.store.create_enrollment("local", "capture-beginner", 1, thread["thread_id"])
        before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in (self.root / ".llmboard/courses").rglob("*.json")}
        enrollments = self.store.query("SELECT * FROM enrollments")
        first = repair(self.root, apply=True)
        second = repair(self.root, apply=True)
        self.assertEqual(first["changed"], 1)
        self.assertEqual(second["changed"], 0)
        self.assertTrue((Path(first["backup"]) / "coach.db").exists())
        self.assertEqual(enrollments, self.store.query("SELECT * FROM enrollments"))
        after = {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in (self.root / ".llmboard/courses").rglob("*.json")}
        self.assertEqual(before, after)
        self.assertEqual(len(self.store.artifacts("course-publication-audit:capture-beginner:1")), 1)


if __name__ == "__main__":
    unittest.main()
