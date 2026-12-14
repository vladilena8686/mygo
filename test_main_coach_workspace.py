"""主教练工作区 (docs/main-coach-workspace-plan.md) 的后端测试: 不联网。

覆盖 MC-01 (零数据不拒绝)、MC-02/MC-03 (自然诉求的语义修正)、
MC-04 的入口侧意图 (真实生成走统一任务的契约在 coach_api 测试里) 与
工作区首页聚合端点。使用临时 Hub/Studio, 不触碰真实工作区数据。
"""

import json
from uuid import uuid4
import tempfile
from llmboard.coach_store import CoachError
import unittest
from pathlib import Path
from unittest import mock

from llmboard.ai_web import Studio, refine_task_intent
from llmboard.game import GameError
from llmboard.server import Hub


class MatchCourseTests(unittest.TestCase):
    def test_unique_title_match_wins(self):
        from llmboard.ai_web import _match_course_for_step
        catalog = [
            {"course_id": "liberty-connect", "version": 1, "title": "数气与连接",
             "concept_ids": ["liberties"]},
            {"course_id": "capture-intro", "version": 2, "title": "吃子入门",
             "concept_ids": ["capture"]},
        ]
        hit = _match_course_for_step("数气专项：只数气、标打吃点，不落子", [], catalog)
        self.assertEqual(hit["course_id"], "liberty-connect")

    def test_ambiguous_match_returns_none(self):
        from llmboard.ai_web import _match_course_for_step
        catalog = [
            {"course_id": "a", "version": 1, "title": "气入门", "concept_ids": []},
            {"course_id": "b", "version": 1, "title": "气进阶", "concept_ids": []},
        ]
        # 两门标题都包含步骤文本中的关键词且长度相同 -> 不唯一, 不猜。
        self.assertIsNone(_match_course_for_step("气", [], catalog))


class ThreadListTests(unittest.TestCase):
    """多会话列表 (§6.4/MC-24~25): 过滤、排序、搜索、游标、归档、已读、分页。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        from llmboard.coach_store import CoachStore
        self.store = CoachStore(Path(self.temp.name))
        self.addCleanup(self.store.close)

    def _general(self, text, when=None, thread_id=None, title="综合学习"):
        row = self.store.create_thread("local", "general", "general", title=title,
                                       is_default=0, thread_id=thread_id)
        self.store.append_message(row["thread_id"], "user", text)
        self.store.append_message(row["thread_id"], "assistant", "好的")
        if when:
            self.store.write(
                "UPDATE messages SET created_at = ? WHERE thread_id = ?",
                (when, row["thread_id"]))
        return row["thread_id"]

    def test_summaries_filter_scope_and_content(self):
        keep = self._general("本周训练计划怎么排")
        empty = self.store.create_thread("local", "general", "general", title="", is_default=0)
        course = self.store.create_thread("local", "course", "enrollment:e1")["thread_id"]
        self.store.append_message(course, "user", "课堂问题")
        legacy = self.store.create_thread(
            "local", "general", "legacy-coach:x", is_default=0,
            thread_id="legacy-coach:1")["thread_id"]
        self.store.append_message(legacy, "user", "旧会话")
        other = self.store.create_thread("other", "general", "general", is_default=0)["thread_id"]
        self.store.append_message(other, "user", "别人的会话")
        rows, total = self.store.thread_summaries("local")
        ids = [row["thread_id"] for row in rows]
        self.assertEqual(total, 1)
        self.assertEqual(ids, [keep])
        self.assertEqual(rows[0]["title"], "本周训练计划怎么排")

    def test_order_by_activity_then_stable_id_and_rename_keeps_order(self):
        older = self._general("昨天的讨论", when="2026-12-10 09:00:00")
        newer = self._general("今天的讨论", when="2026-12-12 09:00:00")
        rows, _ = self.store.thread_summaries("local")
        self.assertEqual([r["thread_id"] for r in rows], [newer, older])
        self.store.set_thread_title(older, "手动改名", manual=True)
        rows, _ = self.store.thread_summaries("local")
        self.assertEqual([r["thread_id"] for r in rows], [newer, older])
        self.assertEqual(rows[1]["title"], "手动改名")

    def test_search_matches_first_user_message(self):
        self._general("为什么总被双打吃")
        self._general("昨天那盘棋")
        rows, total = self.store.thread_summaries("local", search="双打吃")
        self.assertEqual(total, 1)
        self.assertIn("双打吃", rows[0]["title"])

    def test_cursor_pagination_and_archive_filter(self):
        first = self._general("甲", when="2026-12-12 09:00:00")
        second = self._general("乙", when="2026-12-11 09:00:00")
        page1, total = self.store.thread_summaries("local", limit=1)
        self.assertEqual(total, 2)
        cursor = (page1[0]["activity_at"], page1[0]["thread_id"])
        page2, _ = self.store.thread_summaries("local", limit=1, cursor=cursor)
        self.assertEqual(page2[0]["thread_id"], second)
        self.assertNotEqual(page1[0]["thread_id"], page2[0]["thread_id"])
        self.store.set_thread_status(second, "archived")
        active, total_active = self.store.thread_summaries("local", status="active")
        archived, total_arch = self.store.thread_summaries("local", status="archived")
        self.assertEqual([r["thread_id"] for r in active], [first])
        self.assertEqual(total_active, 1)
        self.assertEqual([r["thread_id"] for r in archived], [second])
        self.assertEqual(total_arch, 1)

    def test_unread_and_mark_read(self):
        tid = self._general("新消息")
        rows, _ = self.store.thread_summaries("local")
        self.assertTrue(rows[0]["unread"])
        self.store.mark_thread_read(tid)
        rows, _ = self.store.thread_summaries("local")
        self.assertFalse(rows[0]["unread"])

    def test_messages_page_walks_backwards(self):
        tid = self.store.create_thread("local", "general", "general", is_default=0)["thread_id"]
        for index in range(5):
            self.store.append_message(tid, "user", f"第{index}句")
        latest, has_more, latest_seq = self.store.messages_page(tid, limit=2)
        self.assertEqual([m["seq"] for m in latest], [4, 5])
        self.assertTrue(has_more)
        older, has_more2, _ = self.store.messages_page(
            tid, before_seq=latest[0]["seq"], limit=2)
        self.assertEqual([m["seq"] for m in older], [2, 3])
        self.assertTrue(has_more2)
        oldest, has_more3, _ = self.store.messages_page(
            tid, before_seq=older[0]["seq"], limit=2)
        self.assertEqual([m["seq"] for m in oldest], [1])
        self.assertFalse(has_more3)
        self.assertEqual(latest_seq, 5)

    def test_client_key_creation_is_idempotent(self):
        first, created1 = self.store.create_thread_idempotent("local", "key-a")
        again, created2 = self.store.create_thread_idempotent("local", "key-a")
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(first["thread_id"], again["thread_id"])
        self.assertEqual(int(first["is_default"]), 0)

    def test_run_request_id_recorded_for_dedupe(self):
        tid = self._general("你好")
        run = self.store.create_run(tid, request_id="req-1")
        found = self.store.run_by_request_id("req-1")
        self.assertEqual(found["run_id"], run["run_id"])


class RefineIntentTests(unittest.TestCase):
    def test_capability_question_does_not_open_author_task(self):
        self.assertIsNone(refine_task_intent(
            "你能不能生成课程", {}, ("author_course", {})))
        self.assertIsNone(refine_task_intent(
            "如何生成课程？", {}, ("author_course", {})))

    def test_evaluation_question_does_not_open_task(self):
        self.assertIsNone(refine_task_intent("这门课怎么样", {}, None))
        self.assertIsNone(refine_task_intent("这门课质量如何", {}, None))

    def test_imperative_course_request_is_author_course(self):
        intent, _ = refine_task_intent("给我做一节吃子课", {}, None)
        self.assertEqual(intent, "author_course")
        # 原短语表已识别的说法不被改写。
        self.assertEqual(refine_task_intent("生成课程", {}, ("author_course", {}))[0],
                         "author_course")

    def test_training_arrangement_request_detected(self):
        intent, constraints = refine_task_intent("给我安排接下来两天的训练，每天15分钟", {}, None)
        self.assertEqual(intent, "training_plan")
        self.assertEqual(constraints["days"], 2)
        self.assertEqual(constraints["evidence_basis"], "user_goal")

    def test_main_learning_goals_always_require_a_plan(self):
        for catalog in (None, [], [{"course_id": "eyes", "version": 2, "title": "真假眼入门",
                                   "status": "ready"}], [{"title": "数气", "status": "needs_review"}]):
            for message in ("教我吃子", "我想学真假眼的判断", "教我数气"):
                intent, constraints = refine_task_intent(message, {}, None, catalog)
                self.assertEqual(intent, "training_plan")
                self.assertIn("learning_topic", constraints)
        self.assertIsNone(refine_task_intent("帮我调整训练计划", {}, ("training_plan", {})))
        self.assertIsNone(refine_task_intent("给我调整学习计划", {}, None))

    def test_learning_goal_guards_continuation_questions_and_enrollment(self):
        catalog = []
        self.assertIsNone(refine_task_intent(
            "接着上次教我", {}, None, catalog=catalog))
        self.assertIsNone(refine_task_intent(
            "什么是真假眼？", {}, None, catalog=catalog))
        self.assertIsNone(refine_task_intent(
            "怎么判断真假眼吗", {}, None, catalog=catalog))
        # 课程语境 (有 enrollment 引用) 就地续教, 不另开生成任务。
        self.assertIsNone(refine_task_intent(
            "我想学真假眼的判断", {"enrollment_id": "enr-1"}, None, catalog=catalog))

    def test_current_page_revision_with_enrollment_ref(self):
        ref = {"enrollment_id": "enr-1", "course_id": "capture-1",
               "course_version": 2, "slide_id": "slide-03"}
        intent, constraints = refine_task_intent("把这页改简单并保存", ref, None)
        self.assertEqual(intent, "revise_course")
        self.assertEqual(constraints["course_id"], "capture-1")
        self.assertEqual(constraints["target_slide_ids"], ["slide-03"])
        # 没有 enrollment 引用时无法确定基线, 不凭空修订。
        self.assertIsNone(refine_task_intent("把这页改简单并保存", {}, None))


class MainCoachStudioTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        hub = Hub(self.root, state_file=False)
        self.studio = Studio(hub)
        self.addCleanup(self._close_studio)

    def _close_studio(self):
        api = getattr(self.studio, "_coach_api", None)
        if api is not None:
            api.close()

    def test_zero_data_coach_agent_is_not_rejected_by_gate(self):
        # 没有棋谱也没有作答: 不应再以 "先下一盘或做几道习题" 拒绝。
        # 此处只验证门槛不存在 —— 后续失败应来自模型配置/客户端, 而非门槛文案。
        with mock.patch.object(Studio, "_client",
                               side_effect=GameError("模型替身: 未联网")):
            with self.assertRaises(GameError) as raised:
                self.studio._coach_agent({"question": "我想学吃子"})
        self.assertNotIn("先下一盘或做几道习题", str(raised.exception))
        self.assertNotIn("还没有棋谱或答题记录", str(raised.exception))

    def test_workspace_endpoint_reports_zero_data_honestly(self):
        packet = self.studio.get(["coach", "workspace"], {}, "http://127.0.0.1")
        self.assertEqual(packet["counts"], {"records": 0, "attempts": 0})
        self.assertEqual(packet["continue"], [])
        self.assertEqual(packet["active_tasks"], [])

    def test_main_thread_unbound_run_gets_answer_step_budget(self):
        # MC-02 真实链路回归: general Thread 的未绑定 Run 默认步数从 6 提升
        # 到 16; 资源 Thread (如课程) 保持默认, 已绑定任务不受此包装影响。
        store = self.studio.coach_api.store
        general = store.create_thread("local", "general", "general",
                                      title="综合学习")
        run = self.studio.coach_api.runtime.create_run(general["thread_id"])
        self.assertEqual(run["budget"]["max_steps"], 16)
        other = store.create_thread("local", "course", "enrollment:e1",
                                    title="课程学习")
        run2 = self.studio.coach_api.runtime.create_run(other["thread_id"])
        self.assertEqual(run2["budget"]["max_steps"], 6)

    def test_learning_goal_lifecycle_and_workspace(self):
        # MC2 轻量目标: 新建即取代旧 active, workspace 返回当前目标, 可标记完成。
        created = self.studio.post(["coach", "goals"],
                                   {"text": "学会找最后一口气"}, "http://127.0.0.1")
        goal = created["goal"]
        self.assertEqual(goal["status"], "active")
        packet = self.studio.get(["coach", "workspace"], {}, "http://127.0.0.1")
        self.assertEqual(packet["goal"]["goal_id"], goal["goal_id"])
        second = self.studio.post(["coach", "goals"],
                                  {"text": "学会连接"}, "http://127.0.0.1")["goal"]
        goals = self.studio.get(["coach", "goals"], {}, "http://127.0.0.1")["goals"]
        self.assertEqual([g["goal_id"] for g in goals], [second["goal_id"]])
        done = self.studio.post(["coach", "goals", second["goal_id"], "complete"],
                                {}, "http://127.0.0.1")["goal"]
        self.assertEqual(done["status"], "completed")
        packet = self.studio.get(["coach", "workspace"], {}, "http://127.0.0.1")
        self.assertIsNone(packet["goal"])
        with self.assertRaises(GameError):
            self.studio.post(["coach", "goals"], {"text": "x"}, "http://127.0.0.1")

    def test_plan_lifecycle_and_assignment_attempts(self):
        # MC-16/17/18 后端面: 方案候选→采用→题单作答幂等→进度投影。
        with mock.patch.object(Studio, "_problem", return_value=(None, {})):
            created = self.studio.post(["coach", "plans"], {
                "title": "两天数气计划", "start_date": "2026-12-12",
                "steps": [
                    {"date": "2026-12-12", "purpose": "认识气", "kind": "note"},
                    {"date": "2026-12-12", "purpose": "数气题单", "kind": "assignment",
                     "resource": {"problem_ids": ["p1", "p2"]}},
                ]}, "http://127.0.0.1")
        plan = created["plan"]
        self.assertEqual(plan["status"], "candidate")
        assignment_link = plan["steps"][1]["link"]
        self.assertEqual(assignment_link["type"], "assignment")
        assignment_id = assignment_link["assignment_id"]
        # 采用方案后成为当前方案, workspace 可见。
        activated = self.studio.post(
            ["coach", "plans", plan["plan_id"], "activate"], {}, "http://127.0.0.1")
        self.assertEqual(activated["plan"]["status"], "current")
        packet = self.studio.get(["coach", "workspace"], {}, "http://127.0.0.1")
        self.assertEqual(packet["plan"]["plan_id"], plan["plan_id"])
        # 题单作答: 同一 request_id 只记一次; 不属于题单的题目被拒。
        # (作答会触发 MC-20 调整检查, 用替身顶掉真实建任务线程。)
        body = {"problem_id": "p1", "request_id": "req-1", "correct": True, "hint_level": 0}
        with mock.patch.object(self.studio.coach_api, "create_agent_task_and_run",
                               return_value={"task_id": "adj-x"}):
            first = self.studio.post(["coach", "assignments", assignment_id, "attempts"],
                                     body, "http://127.0.0.1")
        self.assertTrue(first["created"])
        again = self.studio.post(["coach", "assignments", assignment_id, "attempts"],
                                 body, "http://127.0.0.1")
        self.assertFalse(again["created"])
        self.assertEqual(again["progress"]["answered"], 1)
        with self.assertRaises(GameError):
            self.studio.post(["coach", "assignments", assignment_id, "attempts"],
                             {"problem_id": "nope", "request_id": "req-2"},
                             "http://127.0.0.1")

    def test_memory_upsert_forget_and_suppression(self):
        # MC-22 记忆面: 稳定偏好可写; 遗忘后迟到写入不复活 (抑制标记)。
        saved = self.studio.post(["coach", "memories"], {
            "key": "daily_minutes", "kind": "preference", "value": {"minutes": 15}},
            "http://127.0.0.1")
        self.assertTrue(saved["applied"])
        forgotten = self.studio.post(["coach", "memories", "forget"],
                                     {"key": "daily_minutes"}, "http://127.0.0.1")
        self.assertEqual(forgotten["memory"]["status"], "suppressed")
        late = self.studio.post(["coach", "memories"], {
            "key": "daily_minutes", "kind": "preference", "value": {"minutes": 5}},
            "http://127.0.0.1")
        self.assertFalse(late["applied"])
        listed = self.studio.get(["coach", "memories"], {}, "http://127.0.0.1")
        self.assertEqual(listed["memories"], [])

    def test_materialize_published_training_plan(self):
        # MC-16/17 交接面: 已定稿 training_plan 草稿物化为版本化方案步骤,
        # 题单步在物化时建题单并解析出可打开链接。
        import json as _json
        store = self.studio.coach_api.store
        thread = store.create_thread("local", "general", "general", title="综合学习")
        task = store.create_agent_task(
            "local", thread["thread_id"], intent="training_plan", goal="两天训练",
            deliverables=["training_plan"], completion_checks=["answer_delivered"],
            allowed_effects=["read_learning_data", "finalize_training_plan"])
        store.update_agent_task(task["task_id"], status="succeeded", result={
            "published_training_plan": {"artifact_id": "plan-draft-1", "revision": 1}})
        store.write(
            "INSERT INTO draft_artifacts(task_id, artifact_id, kind, revision, content,"
            " content_hash, source_refs, dependencies, validation_refs, meta,"
            " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (task["task_id"], "plan-draft-1", "training_plan", 1,
             _json.dumps({"basis": "user_goal", "days": [
                 {"items": [{"title": "认识气", "minutes": 8},
                            {"title": "数气题单", "minutes": 7,
                             "problem_ids": ["p1", "p2"]}]}]}, ensure_ascii=False),
             "sha256:x", "[]", "[]", "[]", "{}", "2026-12-12 09:00:00", "2026-12-12 09:00:00"))
        with mock.patch.object(Studio, "_problem", return_value=(None, {})):
            out = self.studio.post(["coach", "plans", "materialize"],
                                   {"task_id": task["task_id"],
                                    "start_date": "2026-12-12"}, "http://127.0.0.1")
        plan = out["plan"]
        self.assertEqual(plan["source_task_id"], task["task_id"])
        kinds = [s["kind"] for s in plan["steps"]]
        self.assertEqual(kinds, ["note", "assignment"])
        self.assertIsNotNone(plan["steps"][1]["link"]["assignment_id"])

    def test_adjust_check_and_auto_activation_locks_started_steps(self):
        # MC-20: 有新作答证据才建调整任务; auto 模式下新版自动采用且已开始步骤锁定。
        import json as _json
        store = self.studio.coach_api.store
        api = self.studio.coach_api

        def fake_create(intent=None, goal="", constraints=None, **kwargs):
            thread = store.create_thread("local", "general", "general", title="调整")
            task = store.create_agent_task(
                "local", thread["thread_id"], intent=intent, goal=goal,
                constraints=constraints or {}, deliverables=["training_plan"],
                completion_checks=["answer_delivered"],
                allowed_effects=["read_learning_data", "finalize_training_plan"])
            return {"task_id": task["task_id"], "run_id": "run-x",
                    "thread_id": thread["thread_id"], "budget": {}}

        with mock.patch.object(Studio, "_problem", return_value=(None, {})):
            plan = self.studio.post(["coach", "plans"], {
                "title": "基准方案", "update_mode": "auto", "activate": True,
                "steps": [
                    {"step_id": "s1", "date": "2026-12-12", "purpose": "数气题单",
                     "kind": "assignment", "resource": {"problem_ids": ["p1", "p2"]}},
                    {"step_id": "s2", "date": "2026-12-13", "purpose": "复习提子",
                     "kind": "note"},
                ]}, "http://127.0.0.1")["plan"]
        assignment_id = plan["steps"][0]["link"]["assignment_id"]
        # 无新证据不建任务。
        check = self.studio.post(["coach", "plans", plan["plan_id"], "adjust-check"],
                                 {}, "http://127.0.0.1")
        self.assertFalse(check["adjusted"])
        # 记一次作答 (触发器与 adjust-check 共用同一幂等) 并手动检查。
        with mock.patch.object(api, "create_agent_task_and_run", fake_create):
            self.studio.post(["coach", "assignments", assignment_id, "attempts"],
                             {"problem_id": "p1", "request_id": "adj-req-1",
                              "correct": True, "hint_level": 0}, "http://127.0.0.1")
            # 作答端点已触发一次调整任务; 手动检查应识别已处理而非重复建任务。
            check = self.studio.post(
                ["coach", "plans", plan["plan_id"], "adjust-check"], {}, "http://127.0.0.1")
        self.assertFalse(check["adjusted"])
        self.assertEqual(check["reason"], "already_handled")
        adjust_task_id = check["task_id"]
        adjust_task = store.agent_task(adjust_task_id)
        self.assertEqual((adjust_task.get("constraints") or {}).get("locked_step_ids"), ["s1"])
        # 已处理过的证据不再重复建任务。
        check2 = self.studio.post(["coach", "plans", plan["plan_id"], "adjust-check"],
                                  {}, "http://127.0.0.1")
        self.assertFalse(check2["adjusted"])
        # 模拟调整草稿定稿: s1 标题被改写, 物化时应被锁定恢复; auto 自动采用。
        store.update_agent_task(adjust_task_id, status="succeeded", result={
            "published_training_plan": {"artifact_id": "adj-draft", "revision": 1}})
        store.write(
            "INSERT INTO draft_artifacts(task_id, artifact_id, kind, revision, content,"
            " content_hash, source_refs, dependencies, validation_refs, meta,"
            " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (adjust_task_id, "adj-draft", "training_plan", 1,
             _json.dumps({"basis": "user_goal", "days": [{"items": [
                 {"step_id": "s1", "title": "被改写的标题", "minutes": 99},
                 {"step_id": "s2", "title": "新的复习安排", "minutes": 12}]}]},
                 ensure_ascii=False),
             "sha256:y", "[]", "[]", "[]", "{}", "2026-12-12 10:00:00", "2026-12-12 10:00:00"))
        current = self.studio.get(["coach", "plans", "current"], {}, "http://127.0.0.1")["plan"]
        self.assertEqual(current["revision"], 2)
        by_id = {s["step_id"]: s for s in current["steps"]}
        self.assertEqual(by_id["s1"]["purpose"], "数气题单")
        self.assertEqual(by_id["s2"]["purpose"], "新的复习安排")

    def test_memory_scope_expiry_and_hypothesis_lifecycle(self):
        # MC-22: 日期作用域过期后不再被读取; 假设条目可随新证据更新状态。
        from datetime import date, timedelta
        store = self.studio.coach_api.store
        today = date.today().isoformat()
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        store.upsert_memory("local", "daily_minutes", {"minutes": 15},
                            kind="preference", scope="ongoing")
        store.upsert_memory("local", "today_only", {"minutes": 5},
                            kind="preference", scope=today)
        store.upsert_memory("local", "old_temp", {"minutes": 30},
                            kind="preference", scope=yesterday)
        keys = {row["key"] for row in store.memories("local")}
        self.assertIn("daily_minutes", keys)
        self.assertIn("today_only", keys)
        self.assertNotIn("old_temp", keys)
        # 假设生命周期: 未验证 -> 被新证据推翻, revision 递增且状态可读回。
        store.upsert_memory("local", "liberty_miscount", {
            "statement": "漏数连接处共享气", "status": "unverified",
            "evidence": ["evt-1"]}, kind="hypothesis", source="coach")
        updated, applied = store.upsert_memory("local", "liberty_miscount", {
            "statement": "漏数连接处共享气", "status": "refuted",
            "evidence": ["evt-2"]}, kind="hypothesis", source="coach")
        self.assertTrue(applied)
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(updated["value"]["status"], "refuted")

    def test_generation_step_backfills_published_course(self):
        # MC-16/23 回填: generation 步完成任务发布后, 解析出具体课程版本链接。
        store = self.studio.coach_api.store
        thread = store.create_thread("local", "general", "general", title="综合学习")
        author_task = store.create_agent_task(
            "local", thread["thread_id"], intent="author_course", goal="枷吃入门课",
            constraints={"course_id": "shackle-intro"}, deliverables=["course_version"],
            completion_checks=["answer_delivered"],
            allowed_effects=["publish_new_course_version"])
        plan = self.studio.post(["coach", "plans"], {
            "title": "含备课步的计划",
            "steps": [{"step_id": "g1", "date": "2026-12-13", "purpose": "枷吃入门",
                       "kind": "generation", "resource": {"task_id": author_task["task_id"]}}]},
            "http://127.0.0.1")["plan"]
        self.assertEqual(plan["steps"][0]["link"]["task_status"], "queued")
        store.update_agent_task(author_task["task_id"], status="succeeded", result={
            "published_course": {"course_id": "shackle-intro", "version": 3}})
        resolved = self.studio._resolved_plan(store.plan(plan["plan_id"]))
        link = resolved["steps"][0]["link"]
        self.assertEqual(link["course_id"], "shackle-intro")
        self.assertEqual(link["version"], 3)

    def test_note_step_without_course_gets_assignment_link(self):
        # 无课程匹配的步骤自动备真实题单作入口, 且只建一次 (幂等)。
        plan = self.studio.post(["coach", "plans"], {
            "title": "眼形计划", "activate": True,
            "steps": [{"step_id": "e1", "date": "2026-12-13",
                       "purpose": "真假眼判别：逐眼标注并写依据", "kind": "note"}]},
            "http://127.0.0.1")["plan"]
        catalog = {"r1": {"topic": "做眼"}, "r2": {"topic": "提子"}}
        with mock.patch.object(Studio, "_catalog", return_value=catalog), \
                mock.patch.object(Studio, "bank_sample",
                                  return_value=[{"id": "eye-1"}, {"id": "eye-2"}]) as sample:
            current = self.studio.get(["coach", "plans", "current"], {}, "http://127.0.0.1")["plan"]
            step = current["steps"][0]
            self.assertEqual(step["link"]["type"], "assignment")
            self.assertEqual(sample.call_args.kwargs.get("topic"), "做眼")
            again = self.studio.get(["coach", "plans", "current"], {}, "http://127.0.0.1")["plan"]
            self.assertEqual(again["steps"][0]["link"]["assignment_id"],
                             step["link"]["assignment_id"])

    def test_intent_wrapper_installed_on_coach_api(self):
        detect = self.studio.coach_api._detect_task_intent
        self.assertIsNone(detect("你能不能生成课程", {}))
        self.assertEqual(detect("给我做一节吃子课", {})[0], "author_course")
        self.assertEqual(detect("生成课程", {})[0], "author_course")
        self.assertEqual(detect("教我吃子", {})[0], "training_plan")

    def _chat(self, thread_id, message, responses):
        api = self.studio.coach_api
        body = dict(thread_id=thread_id, message=message, request_id="req-" + thread_id)
        with mock.patch("llmboard.coach_api.threading.Thread.start"):
            packet = api._create_run(body)
        client = mock.Mock()
        client.chat.side_effect = [{"message": m, "usage": {"input": 22, "output": 10}}
                                   for m in responses]
        with mock.patch.object(api.runtime, "client_factory", return_value=client), \
                mock.patch.object(api, "_maybe_name_thread"):
            api._run_worker(packet["run_id"], thread_id, message, body)
        run = api.store.run(packet["run_id"])
        operations = api.store.query("SELECT name, result FROM tool_operations WHERE run_id=?",
                                     (run["run_id"],))
        self.assertTrue(client.chat.called, run.get("error"))
        schemas = {r["function"]["name"] for r in client.chat.call_args_list[0].kwargs["tools"]}
        return run, operations, schemas, client

    @staticmethod
    def _call(name, **args):
        return {"tool_calls": [{"id": "call-" + uuid4().hex, "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)}}]}

    def _session(self):
        return self.studio.coach_api.store.create_thread(
            "local", "general", "general", is_default=0)["thread_id"]

    def test_chat_plan_commits_real_resources_and_rejects_text_only(self):
        api = self.studio.coach_api
        call = self._call
        content = {"basis": "user_goal", "days": [{"day": 1, "items": [
            {"title": "真假眼", "course_id": "eyes", "course_version": 1},
            {"title": "判断练习", "problem_ids": ["p1"]}]}]}
        with mock.patch.object(api.courses, "publication", return_value={"status": "ready"}), \
                mock.patch.object(api.courses, "list_courses", return_value=[
                    {"course_id": "eyes", "title": "真假眼", "version": 1, "status": "ready"}]), \
                mock.patch.object(self.studio, "_problem", return_value=({}, {})):
            run, ops, schemas, client = self._chat(self._session(), "我想学真假眼的判断", [
                {"content": "先在聊天里猜一道题。"},
                call("search_courses"),
                call("draft_create", kind="training_plan", artifact_id="plan-test", content=content),
                call("training_validate"), call("training_publish", expected_task_revision=1),
                {"content": "按右侧安排先学习课程，再打开题单。"}])
            task = api.store.agent_task(run["task_id"])
            self.assertEqual(task["status"], "succeeded", (ops, run.get("error"), task.get("result")))
            self.assertFalse({"inspect_eyes", "course_publish", "revise_study_plan"} & schemas)
            self.assertIn("request_course_generation", schemas)
            plan = self.studio._current_plan()
            self.assertEqual([s["link"]["type"] for s in plan["steps"]], ["course", "assignment"])
            self.assertEqual(plan["plan_id"], task["result"]["published_training_plan"]["plan_id"])
            self.assertEqual(len(api.store.plans("local")), 1)
            reuse = {"basis": "user_goal", "days": [{"day": 1, "items": [
                {"title": step["purpose"], "existing_step_id": step["step_id"]} for step in plan["steps"]]}]}
            run, ops, _, _ = self._chat(self._session(), "我想学真假眼的判断", [
                call("search_courses"),
                call("draft_create", kind="training_plan", artifact_id="same-goal", content=reuse),
                call("training_validate"), call("training_publish", expected_task_revision=1),
                {"content": "当前方案已有这门课和配套练习，按原安排继续。"}])
            second = api.store.agent_task(run["task_id"])
            self.assertEqual(second["status"], "succeeded", ops)
            self.assertTrue(second["result"]["published_training_plan"]["reused"])
            self.assertEqual(len(api.store.plans("local")), 1)
            self.assertEqual(len(api.store.assignments()), 1)
            with self.assertRaises(CoachError):
                api.planner.prepare_goal({**task, "constraints": {"plan_base_key": api.planner.current()["key"]}},
                                         {"days": [{"items": [{"title": "只有文字"}]}]})

    def test_missing_course_delegates_after_lookup(self):
        api = self.studio.coach_api
        api._poller_stop.set()
        api._poller.join(timeout=2)
        call = self._call
        with mock.patch.object(api.courses, "list_courses", return_value=[]), \
                mock.patch.object(api, "_start_task_thread") as start:
            run, ops, _, _ = self._chat(self._session(), "我想学真假眼的判断", [
                call("inspect_eyes"), call("request_course_generation", goal="先检查目录"),
                call("search_courses"), call("request_course_generation", goal="真假眼的判断", title="真假眼")])
        task = api.store.agent_task(run["task_id"])
        self.assertEqual(task["status"], "waiting_task", (ops, run.get("error")))
        self.assertNotIn("inspect_eyes", [op["name"] for op in ops])
        child = api.store.agent_task(task["result"]["waiting_on"]["task_id"])
        self.assertEqual(child["intent"], "author_course")
        self.assertEqual(child["parent_task_id"], task["task_id"])
        start.assert_called_once()
        self.assertFalse(api.store.plans("local"))
        api.store.update_agent_task(child["task_id"], status="succeeded",
                                    result={"published_course": {"course_id": "eyes", "version": 2}})
        with mock.patch.object(api, "_start_task_thread") as resume:
            api._sync_waiting_task(task)
        resume.assert_called_once()
        client = mock.Mock()
        content = {"basis": "user_goal", "days": [{"items": [
            {"title": "真假眼", "course_id": "eyes", "course_version": 2},
            {"title": "判断练习", "problem_ids": ["p1"]}]}]}
        client.chat.side_effect = [{"message": m, "usage": {"input": 22, "output": 10}} for m in (
            call("draft_create", kind="training_plan", artifact_id="after-delegation", content=content),
            call("training_validate"), call("training_publish", expected_task_revision=1),
            call("task_complete", summary="已安排课程和练习，请在当前学习中查看。"))]
        with mock.patch.object(api.runtime, "client_factory", return_value=client), \
                mock.patch.object(api.courses, "publication", return_value={"status": "ready"}), \
                mock.patch.object(self.studio, "_problem", return_value=({}, {})):
            api._agent_task_worker(*resume.call_args.args)
            done = api.store.agent_task(task["task_id"])
            self.assertEqual(done["status"], "succeeded", done.get("error"))
            self.assertEqual(api.planner.current()["steps"][0]["link"]["version"], 2)
            self.assertEqual(len(api.store.plans("local")), 1)

    def test_two_main_sessions_share_progress_but_not_stale_writes(self):
        api = self.studio.coach_api
        store = api.store
        a, b = self._session(), self._session()
        with mock.patch.object(self.studio, "_problem", return_value=({}, {})):
            plan = self.studio.post(["coach", "plans"], {
                "title": "测试", "activate": True, "steps": [
                    {"date": "2026-12-12", "purpose": pid, "kind": "assignment",
                     "resource": {"problem_ids": [pid]}} for pid in ("p1", "p2")]},
                "http://127.0.0.1")["plan"]
        first, second = plan["steps"]
        aid = first["link"]["assignment_id"]
        store.record_assignment_attempt(aid, "p1", "done-1", True)
        key = api.planner.current()["key"]
        stale = dict(thread_id=b, plan_base_key=key, run_id="stale")
        args = {"changes": [{"step_id": second["step_id"], "minutes": 17}], "reason": "增加练习时间"}
        with self.assertRaises(CoachError):
            api.planner.revise({**args, "changes": [{"step_id": first["step_id"], "minutes": 20}]}, stale)
        run, ops, schemas, client = self._chat(a, "第二步改成17分钟", [
            self._call("revise_study_plan", **args), {"content": "请确认这项调整。"}])
        self.assertIn("revise_study_plan", schemas)
        self.assertIn(second["step_id"], str(client.chat.call_args_list[0].args[0]))
        self.assertEqual(api.planner.current()["key"], key)
        packet = self.studio.get(["coach", "workspace"], {}, "http://127.0.0.1")
        self.assertTrue(packet["plan_candidates"], ops)
        candidate = packet["plan_candidates"][0]
        self.assertEqual(candidate["change"]["thread_id"], a)
        self.assertFalse(candidate["change"]["applied"])
        api.planner.activate(candidate["plan_id"])
        with self.assertRaises(CoachError):
            api.planner.revise(args, stale)
        store.set_plan_update_mode(candidate["plan_id"], "auto")
        args["changes"][0] = {"step_id": second["step_id"], "date": "2026-12-15"}
        run, ops, schemas, client = self._chat(b, "第二步推迟到15号", [
            self._call("revise_study_plan", **args), {"content": "已更新。"}])
        plan = api.planner.current()
        self.assertEqual(plan["steps"][1]["date"], "2026-12-15", ops)
        self.assertEqual(plan["steps"][1]["minutes"], 17)
        self.assertEqual(plan["steps"][0]["link"]["assignment_id"], aid)
        self.assertEqual(plan["steps"][0]["progress"]["answered"], 1)
        self.assertEqual(len(store.plans("local", status="current")), 1)

    def test_candidate_is_private_until_accepted_and_expires_on_progress(self):
        api = self.studio.coach_api
        store = api.store
        thread = self._session()
        with mock.patch.object(self.studio, "_problem", return_value=({}, {})):
            plan = self.studio._create_plan({
                "title": "测试", "activate": True, "steps": [
                    {"date": "2026-12-12", "purpose": "练习", "kind": "assignment",
                     "resource": {"problem_ids": ["p1", "p2"]}}]})["plan"]
        step = plan["steps"][0]
        change = {"changes": [{"step_id": step["step_id"], "date": "2026-12-18"}], "reason": "周末练习"}
        result = api.planner.revise(change, dict(thread_id=thread, run_id="one",
                                                plan_base_key=api.planner.current()["key"]))
        self.assertEqual([a["date"] for a in store.assignments()], ["2026-12-12"])
        store.record_assignment_attempt(step["link"]["assignment_id"], "p1", "first", True)
        self.assertTrue(self.studio._coach_workspace()["plan_candidates"][0]["change"]["stale"])
        with self.assertRaises(CoachError):
            api.planner.activate(result["plan_id"])
        self.studio.post(["coach", "plans", result["plan_id"], "dismiss"], {}, "http://127.0.0.1")
        self.assertFalse(store.plans("local", "candidate"))
        self.assertEqual(api.planner.current()["plan_id"], plan["plan_id"])
        with self.assertRaises(CoachError):
            api.planner.activate(result["plan_id"])

    def test_read_only_requests_do_not_authorize_changes(self):
        self.studio._create_plan({"title": "当前安排", "activate": True,
                                  "steps": [{"date": "2026-12-12", "purpose": "回顾"}]})
        for thread, text in [(self._session(), "只查看，不要改我的计划"),
                             (self.studio.coach_api.store.create_thread(
                                 "local", "course", "enrollment:e1")["thread_id"], "帮我分析当前局面")]:
            _, _, tools, _ = self._chat(thread, text, [{"content": "未作调整。"}])
            self.assertNotIn("revise_study_plan", tools)


if __name__ == "__main__":
    unittest.main()
