"""三个教学 Agent 的工具权限矩阵 (§2.3): 列、默认拒绝与运行时整合。"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from llmboard.agent_permissions import (AGENT_ROLE_LIMITS, AGENT_ROLES,
                                        PermissionMatrixError, agent_role_for_run,
                                        assert_complete, column_tools)
from llmboard.coach_context import CoachContext
from llmboard.coach_runtime import CoachRuntime, RunConfig, ToolRegistry
from llmboard.coach_store import CoachError, CoachStore
from llmboard.coach_tools import build_registry

EXPECTED = {
    "head_coach": frozenset({
        "list_tools", "describe_tool", "get_operation_result",
        "get_learning_context", "load_teaching_skill", "query_knowledge_graph",
        "get_position", "inspect_groups", "inspect_eyes", "prove_life",
        "replay_variation", "search_courses", "find_problems",
        "task_get", "task_update_plan", "task_record_finding", "task_request_user",
        "task_complete", "draft_create", "draft_read", "draft_patch", "draft_list",
        "get_learner_summary", "learning_snapshot", "get_attempts",
        "get_training_stats", "get_course_progress", "list_records", "get_review",
        "get_stats", "request_course_generation", "training_validate",
        "training_publish", "revise_study_plan", "write_note",
    }),
    "author": frozenset({
        "list_tools", "describe_tool", "get_operation_result",
        "get_learning_context", "load_teaching_skill", "query_knowledge_graph",
        "get_position", "inspect_groups", "inspect_eyes", "prove_life",
        "replay_variation", "get_problem", "search_courses", "find_problems",
        "task_get", "task_update_plan", "task_record_finding", "task_request_user",
        "task_complete", "draft_create", "draft_read", "draft_patch", "draft_list",
        "adopt_bank_problem", "get_evidence", "material_create", "material_verify",
        "blueprint_check", "experiment_position", "experiment_replay",
        "list_interactions", "load_course_draft", "course_validate",
        "course_preview", "course_publish", "delegate_course_generation",
    }),
    "practice_coach": frozenset({
        "list_tools", "describe_tool", "get_operation_result",
        "get_learning_context", "load_teaching_skill", "query_knowledge_graph",
        "get_position", "inspect_groups", "inspect_eyes", "prove_life",
        "replay_variation", "get_problem", "get_course_progress", "grade_problem",
        "submit_learning_event",
    }),
}
ALL_TOOLS = frozenset().union(*EXPECTED.values())
ROLE_FOR = {"head_coach": "coach", "author": "author", "practice_coach": "coach"}


class StubAgent:
    def call_tool(self, name, args, scope=None):
        return {"tool": name, "args": args, "scope": scope}


class FakeResponder:
    """记录第一次下发的工具声明, 然后直接收尾。"""

    def __init__(self):
        self.tools = None

    def __call__(self, messages, max_tokens, tools):
        if self.tools is None:
            self.tools = [item["function"]["name"] for item in tools]
        return {"message": {"content": "好"}, "usage": {"input": 3, "output": 2}}


class FullRegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = CoachStore(Path(self.temp.name))
        self.addCleanup(self.store.close)
        self.ctx = CoachContext(self.store)
        self.api = SimpleNamespace(
            planner=SimpleNamespace(revise=lambda *args, **kwargs: {}))
        self.registry = build_registry(self.store, self.ctx, agent=StubAgent(),
                                       api=self.api)

    def _all_registered(self):
        names = []
        for role in ("coach", "author", "teacher"):
            for name in self.registry.names(role):
                if name not in names:
                    names.append(name)
        return set(names)

    def _schema_names(self, agent_role):
        return {item["function"]["name"] for item in
                self.registry.schemas(ROLE_FOR[agent_role], agent_role=agent_role)}

    def test_full_registry_has_exactly_the_51_matrix_tools(self):
        names = self._all_registered()
        self.assertEqual(len(names), 51)
        self.assertEqual(names, ALL_TOOLS)
        self.assertTrue(assert_complete(names))

    def test_each_column_matches_the_published_matrix(self):
        for agent_role in AGENT_ROLES:
            with self.subTest(agent_role=agent_role):
                column = set(column_tools(agent_role))
                self.assertEqual(len(column), AGENT_ROLE_LIMITS[agent_role])
                self.assertEqual(column, EXPECTED[agent_role])

    def test_declared_and_executable_permissions_agree_for_all_51_times_3(self):
        declared = self._all_registered()
        self.assertEqual(len(declared), 51)
        for agent_role in AGENT_ROLES:
            role = ROLE_FOR[agent_role]
            visible = self._schema_names(agent_role)
            for name in sorted(declared):
                expected = name in EXPECTED[agent_role]
                with self.subTest(agent_role=agent_role, tool=name):
                    self.assertEqual(name in visible, expected)
                    if expected:
                        tool = self.registry.allows(
                            name, role, {"mode": "teacher"}, agent_role=agent_role)
                        self.assertEqual(tool["name"], name)
                        # allow 字典携带 agent_role 时也必须得到同一结论。
                        self.registry.allows(
                            name, role, {"mode": "teacher", "agent_role": agent_role})
                    else:
                        with self.assertRaises(CoachError) as caught:
                            self.registry.allows(
                                name, role, {"mode": "teacher"}, agent_role=agent_role)
                        self.assertEqual(caught.exception.code, "provider_error")

    def test_cross_column_tool_boundaries(self):
        # 主教练选题只看检索结果; 题面与参考解只给作者和习题教练。
        self.assertNotIn("get_problem", self._schema_names("head_coach"))
        self.assertIn("get_problem", self._schema_names("author"))
        self.assertIn("get_problem", self._schema_names("practice_coach"))
        self.registry.allows("get_problem", "author", {"mode": "teacher"},
                             agent_role="author")
        self.registry.allows("get_problem", "coach", {"mode": "teacher"},
                             agent_role="practice_coach")
        with self.assertRaises(CoachError):
            self.registry.allows("get_problem", "coach", {"mode": "teacher"},
                                 agent_role="head_coach")

        # 只有作者能发布课程; 主教练委派, 习题教练都不能触及。
        self.registry.allows("course_publish", "author", {"mode": "teacher"},
                             agent_role="author")
        for agent_role, role in (("head_coach", "coach"),
                                 ("practice_coach", "coach")):
            with self.assertRaises(CoachError):
                self.registry.allows("course_publish", role, {"mode": "teacher"},
                                     agent_role=agent_role)

        # 委派备课与方案定稿只属于主教练。
        for name in ("request_course_generation", "training_publish"):
            self.registry.allows(name, "coach", {"mode": "teacher"},
                                 agent_role="head_coach")
            for agent_role in ("author", "practice_coach"):
                with self.assertRaises(CoachError):
                    self.registry.allows(name, ROLE_FOR[agent_role],
                                         {"mode": "teacher"}, agent_role=agent_role)

    def test_list_and_describe_tools_respect_agent_role(self):
        list_tools = self.registry.get("list_tools")["handler"]
        describe = self.registry.get("describe_tool")["handler"]

        practice_allow = {"role": "coach", "agent_role": "practice_coach",
                          "mode": "student"}
        catalog = list_tools({}, practice_allow)
        names = {item["name"] for item in catalog["tools"]}
        self.assertEqual(names, set(EXPECTED["practice_coach"]))
        self.assertNotIn("search_courses", names)
        self.assertNotIn("task_get", names)
        self.assertEqual(describe({"name": "get_problem"}, practice_allow)["name"],
                         "get_problem")
        with self.assertRaises(CoachError):
            describe({"name": "search_courses"}, practice_allow)

        author_allow = {"role": "author", "agent_role": "author", "mode": "teacher"}
        author_names = {item["name"] for item in list_tools({}, author_allow)["tools"]}
        self.assertIn("course_publish", author_names)
        self.assertIn("material_create", author_names)
        self.assertNotIn("learning_snapshot", author_names)
        self.assertEqual(describe({"name": "course_publish"}, author_allow)["name"],
                         "course_publish")

    def test_unlisted_registered_tool_is_default_denied(self):
        registry = ToolRegistry()
        registry.register("rogue_tool", "未列入矩阵的新工具。", {"type": "object"},
                          lambda args, allow: {"ok": True}, roles=("coach",))
        # 未启用 agent_role 时保持旧行为。
        self.assertEqual(registry.names("coach"), ["rogue_tool"])
        registry.allows("rogue_tool", "coach", {"mode": "teacher"})
        # 启用教学列后, 未列出的工具既不可见也不可执行。
        self.assertEqual(registry.names("coach", agent_role="head_coach"), [])
        self.assertEqual(registry.schemas("coach", agent_role="head_coach"), [])
        self.assertEqual(registry.catalog("coach", agent_role="head_coach"), [])
        with self.assertRaises(CoachError) as caught:
            registry.allows("rogue_tool", "coach", {"mode": "teacher"},
                            agent_role="head_coach")
        self.assertEqual(caught.exception.code, "provider_error")
        with self.assertRaises(CoachError):
            registry.describe("rogue_tool", "coach", agent_role="head_coach")
        with self.assertRaises(PermissionMatrixError):
            assert_complete(registry.names("coach"))
        with self.assertRaises(CoachError):
            registry.names("coach", agent_role="root")


class ResolutionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = CoachStore(Path(self.temp.name))
        self.addCleanup(self.store.close)

    def _run(self, thread_id, role="coach", activity_id=None):
        return self.store.create_run(thread_id, activity_id=activity_id, role=role)

    def test_author_role_comes_from_the_run(self):
        thread = self.store.create_thread("local", "general", "author-thread")
        run = self._run(thread["thread_id"], role="author")
        self.assertEqual(agent_role_for_run(self.store, run), "author")

    def test_explicit_agent_role_wins_over_thread_heuristics(self):
        thread = self.store.create_thread("local", "practice",
                                          "practice-session:q-1")
        run = self._run(thread["thread_id"])
        self.assertEqual(agent_role_for_run(
            self.store, run, disclosure={"agent_role": "head_coach"}), "head_coach")
        self.assertEqual(agent_role_for_run(self.store, run), "practice_coach")

    def test_practice_and_enrollment_threads_are_practice_coach(self):
        for kind, key in (("practice", "practice-session:q-2"),
                          ("course", "enrollment:enr-1")):
            thread = self.store.create_thread("local", kind, key)
            run = self._run(thread["thread_id"])
            self.assertEqual(agent_role_for_run(self.store, run), "practice_coach")

    def test_activity_marks_a_course_or_practice_run(self):
        thread = self.store.create_thread("local", "general", "activity-thread")
        activity = self.store.create_activity(thread["thread_id"], kind="slide")
        run = self._run(thread["thread_id"], activity_id=activity["activity_id"])
        self.assertEqual(agent_role_for_run(self.store, run), "practice_coach")

    def test_missing_rows_and_invalid_explicit_role_fall_back_to_head_coach(self):
        self.assertEqual(agent_role_for_run(
            None, {"role": "coach", "thread_id": "thread-missing"}), "head_coach")
        self.assertEqual(agent_role_for_run(
            self.store, {"role": "coach", "thread_id": "thread-missing"}), "head_coach")
        self.assertEqual(agent_role_for_run(
            self.store, {"role": "coach", "thread_id": "thread-missing",
                         "activity_id": "act-missing"},
            disclosure={"agent_role": "root"}), "head_coach")

        class NullKindStore:
            def thread(self, thread_id):
                return None

            def activity(self, activity_id):
                return {"kind": None}

        self.assertEqual(agent_role_for_run(
            NullKindStore(), {"role": "coach", "thread_id": "t",
                              "activity_id": "a"}), "head_coach")


class RuntimeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = CoachStore(Path(self.temp.name))
        self.addCleanup(self.store.close)
        self.ctx = CoachContext(self.store)
        self.api = SimpleNamespace(
            planner=SimpleNamespace(revise=lambda *args, **kwargs: {}))
        self.registry = build_registry(self.store, self.ctx, agent=StubAgent(),
                                       api=self.api)
        self.runtime = CoachRuntime(self.store, self.registry)

    def _execute(self, run, disclosure=None, agent_task_id=None,
                 completion_check=None):
        responder = FakeResponder()
        result = self.runtime.execute(
            run["run_id"], lambda checkpoint: [{"role": "user", "content": "开始"}],
            disclosure=disclosure, responder=responder,
            agent_task_id=agent_task_id, completion_check=completion_check)
        return result, set(responder.tools or [])

    def test_general_coach_run_gets_the_head_coach_tools(self):
        thread = self.store.create_thread("local", "general", "general")
        run = self.store.create_run(thread["thread_id"], role="coach",
                                    budget=RunConfig(max_steps=2).to_dict())
        result, names = self._execute(
            run, disclosure={"mode": "teaching", "plan_base_key": "plan:1"})
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(names, set(EXPECTED["head_coach"]))
        self.assertIn("revise_study_plan", names)
        self.assertIn("request_course_generation", names)

    def test_practice_thread_run_gets_only_the_practice_tools(self):
        thread = self.store.create_thread("local", "practice",
                                          "practice-session:q-1")
        run = self.store.create_run(thread["thread_id"], role="coach",
                                    budget=RunConfig(max_steps=2).to_dict())
        result, names = self._execute(run)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(names, set(EXPECTED["practice_coach"]))
        self.assertNotIn("search_courses", names)
        self.assertNotIn("task_get", names)
        self.assertNotIn("revise_study_plan", names)
        self.assertIn("grade_problem", names)
        self.assertIn("submit_learning_event", names)

    def test_author_task_run_gets_the_author_tools(self):
        thread = self.store.create_thread("local", "general", "author-task-thread")
        task = self.store.create_agent_task(
            "local", thread["thread_id"], intent="author_course", goal="做一门课")
        run = self.store.create_run(thread["thread_id"], role="author",
                                    budget=RunConfig(max_steps=2).to_dict(),
                                    task_id=task["task_id"])
        result, names = self._execute(
            run, disclosure={"mode": "teacher"}, agent_task_id=task["task_id"],
            completion_check=lambda current: {"ok": True, "missing": [], "checks": []})
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(names, set(EXPECTED["author"]))
        self.assertIn("course_publish", names)
        self.assertIn("material_create", names)
        self.assertNotIn("learning_snapshot", names)
        self.assertNotIn("training_validate", names)
        self.assertNotIn("training_publish", names)


if __name__ == "__main__":
    unittest.main()
