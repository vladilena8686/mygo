"""教练工作区存储层 (coach_store / coach_migrate) 的测试。"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from llmboard.coach_migrate import migrate_legacy
from llmboard.coach_store import CoachError, CoachStore, context_ref, sha256_json


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = CoachStore(self.root)
        self.addCleanup(self.store.close)
        self.store.ensure_learner("local", "小王")

    def test_schema_has_every_designed_table(self):
        names = {row["name"] for row in self.store.query(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in ("learners", "threads", "segments", "messages", "runs", "run_events",
                      "tool_operations", "activities", "enrollments", "learning_events",
                      "concept_progress", "course_versions", "artifacts", "evidence",
                      "migrations"):
            self.assertIn(table, names)

    def test_foreign_keys_and_wal_are_on(self):
        conn = self.store.connect()
        self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")

    def test_learner_is_created_once(self):
        first = self.store.ensure_learner("local", "小王")
        second = self.store.ensure_learner("local", "小王")
        self.assertEqual(first["learner_id"], second["learner_id"])
        self.assertEqual(len(self.store.query("SELECT * FROM learners")), 1)

    def test_only_one_default_thread_per_resource(self):
        first = self.store.create_thread("local", "general", "general", title="综合学习")
        self.assertEqual(first["is_default"], 1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.create_thread("local", "general", "general", title="又一个默认")
        # 换成默认后, 旧的自动让位。
        with self.store.transaction() as conn:
            conn.execute("UPDATE threads SET is_default = 0 WHERE thread_id = ?", (first["thread_id"],))
        second = self.store.create_thread("local", "general", "general", title="新话题")
        self.assertEqual(self.store.default_thread("local", "general")["thread_id"],
                         second["thread_id"])

    def test_messages_keep_sequence_per_thread(self):
        thread = self.store.create_thread("local", "general", "general")
        self.store.append_message(thread["thread_id"], "user", "问题一")
        self.store.append_message(thread["thread_id"], "assistant", "回答一")
        other = self.store.create_thread("local", "general", "review:1")
        self.store.append_message(other["thread_id"], "user", "另一盘的问题")
        rows = self.store.messages(thread["thread_id"])
        self.assertEqual([row["seq"] for row in rows], [1, 2])
        self.assertEqual(rows[1]["content"], "回答一")

    def test_message_reasoning_round_trips(self):
        # DeepSeek 思考回合要原样回传 reasoning_content, 落盘不能只留正文。
        thread = self.store.create_thread("local", "general", "general")
        message = self.store.append_message(
            thread["thread_id"], "assistant", "",
            tool_calls=[{"id": "c1", "type": "function",
                         "function": {"name": "echo", "arguments": "{}"}}],
            reasoning="先回显再回答。")
        self.assertEqual(message["reasoning"], "先回显再回答。")
        self.assertEqual(self.store.message(message["message_id"])["reasoning"],
                         "先回显再回答。")
        plain = self.store.append_message(thread["thread_id"], "assistant", "普通回答")
        self.assertIsNone(plain["reasoning"])

    def test_run_events_are_append_only_with_cursor(self):
        thread = self.store.create_thread("local", "general", "general")
        run = self.store.create_run(thread["thread_id"], budget={"max_output_tokens": 10000})
        self.assertEqual(run["status"], "queued")
        self.store.append_event(run["run_id"], "run.started", {"model": "x"})
        self.store.append_event(run["run_id"], "model.delta", {"text": "你好"})
        first = self.store.events(run["run_id"])
        self.assertEqual([row["seq"] for row in first], [1, 2])
        later = self.store.events(run["run_id"], since=1)
        self.assertEqual([row["type"] for row in later], ["model.delta"])
        self.store.update_run(run["run_id"], status="succeeded", usage={"output": 12})
        self.assertEqual(self.store.run(run["run_id"])["status"], "succeeded")
        # runs() 列表也要把 JSON 列解码 (前端历史脚注直接读 usage 数字, 给字符串会全空)。
        listed = self.store.runs(thread["thread_id"])
        self.assertEqual(listed[0]["usage"], {"output": 12})
        self.assertEqual(listed[0]["budget"], {"max_output_tokens": 10000})
        tool_msg = self.store.append_message(
            thread["thread_id"], "tool", "工具结果", run_id=run["run_id"],
            tool_call_id="c1")
        self.assertEqual(tool_msg["tool_call_id"], "c1")

    def test_tool_operation_is_idempotent(self):
        thread = self.store.create_thread("local", "general", "general")
        run = self.store.create_run(thread["thread_id"])
        op, made = self.store.begin_operation(run["run_id"], thread["thread_id"], "write_note",
                                              {"filename": "a"}, idempotency_key="k1")
        self.assertTrue(made)
        again, made_again = self.store.begin_operation(run["run_id"], thread["thread_id"],
                                                        "write_note", {"filename": "a"},
                                                        idempotency_key="k1")
        self.assertFalse(made_again)
        self.assertEqual(again["operation_id"], op["operation_id"])

    def test_activity_revision_conflict_is_reported(self):
        thread = self.store.create_thread("local", "general", "general")
        activity = self.store.create_activity(thread["thread_id"], kind="lesson")
        self.assertEqual(activity["revision"], 1)
        with self.assertRaises(CoachError) as clash:
            self.store.update_activity(activity["activity_id"], state="active", revision=99)
        self.assertEqual(clash.exception.code, "revision_conflict")
        self.store.update_activity(activity["activity_id"], state="active", revision=1)
        self.assertEqual(self.store.activity(activity["activity_id"])["state"], "active")

    def test_learning_event_deduplicates_by_request_id(self):
        event, made = self.store.add_learning_event("local", "exercise_answer", "req-1",
                                                    correct=True, concept_ids=["liberties"])
        self.assertTrue(made)
        again, made_again = self.store.add_learning_event("local", "exercise_answer", "req-1",
                                                          correct=True)
        self.assertFalse(made_again)
        self.assertEqual(again["event_id"], event["event_id"])
        self.assertEqual(len(self.store.learning_events("local")), 1)

    def test_concept_progress_keeps_counts(self):
        self.store.update_concept_progress("local", "liberties", attempts=2, first_correct=1,
                                           hints=1, seen=3)
        row = self.store.concept_progress("local")[0]
        self.assertEqual(row["concept_id"], "liberties")
        self.assertEqual((row["attempts"], row["first_correct"], row["hints"]), (2, 1, 1))
        self.store.update_concept_progress("local", "liberties", attempts=3)
        self.assertEqual(self.store.concept_progress("local")[0]["attempts"], 3)

    def test_context_ref_keeps_known_fields_and_types(self):
        ref = context_ref({"slide_id": "slide-05", "course_version": 3, "bogus": "x",
                           "move_number": 43})
        self.assertEqual(ref, {"slide_id": "slide-05", "course_version": 3, "move_number": 43})
        with self.assertRaises(CoachError) as bad:
            context_ref({"course_version": "3"})
        self.assertEqual(bad.exception.code, "context_stale")
        with self.assertRaises(CoachError) as bad2:
            context_ref({"move_number": "43"})
        self.assertEqual(bad2.exception.code, "context_stale")

    def test_enrollment_binds_course_version_and_thread(self):
        thread = self.store.create_thread("local", "course", "enrollment:enr-1")
        enrollment = self.store.create_enrollment("local", "capture-beginner", 3,
                                                  thread["thread_id"])
        self.assertEqual(enrollment["course_version"], 3)
        self.store.update_enrollment(enrollment["enrollment_id"], progress={"slide_id": "s2"})
        self.assertEqual(self.store.enrollment(enrollment["enrollment_id"])["progress"],
                         {"slide_id": "s2"})


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / ".llmboard").mkdir(parents=True, exist_ok=True)
        self.store = CoachStore(self.root)
        self.addCleanup(self.store.close)

    def write_legacy(self, sessions):
        (self.root / ".llmboard" / "coach-sessions.json").write_text(
            json.dumps({"sessions": sessions}, ensure_ascii=False), encoding="utf-8")

    def test_legacy_sessions_keep_id_title_and_messages(self):
        self.write_legacy([
            {"id": "c-abc123", "title": "三月复盘", "summary": "上次的结论",
             "messages": [{"role": "user", "content": "我最近怎么样"},
                          {"role": "assistant", "content": "布局偏缓"}]},
            {"id": "c-def456", "title": "习题诊断", "messages": []},
        ])
        report = migrate_legacy(self.store, self.root)
        self.assertEqual(report["stats"]["threads"], 2)
        self.assertEqual(report["stats"]["messages"], 2)
        thread = self.store.thread("c-abc123")
        self.assertIsNotNone(thread)
        self.assertEqual(thread["title"], "三月复盘")
        messages = self.store.messages("c-abc123")
        self.assertEqual([row["content"] for row in messages], ["我最近怎么样", "布局偏缓"])
        self.assertEqual(len(self.store.segments("c-abc123")), 1)

    def test_migration_is_idempotent(self):
        self.write_legacy([{"id": "c-abc123", "title": "三月复盘", "messages": []}])
        migrate_legacy(self.store, self.root)
        again = migrate_legacy(self.store, self.root)
        self.assertTrue(again["skipped"])
        self.assertEqual(len(self.store.query("SELECT * FROM threads")), 1)

    def test_legacy_default_slot_is_left_for_resolve(self):
        self.write_legacy([{"id": "c-abc123", "title": "旧会话", "messages": []}])
        migrate_legacy(self.store, self.root)
        self.assertIsNone(self.store.default_thread("local", "general"))
        self.assertEqual(self.store.thread("c-abc123")["is_default"], 0)


if __name__ == "__main__":
    unittest.main()
