"""内置 Coach 页面交互 (docs/coach-page-interaction-plan.md) 离线验收。

覆盖 UI0/UI1 的服务端契约面: 学生投影不泄露判定 (UX-07)、结构化作答判定
(UX-03/05)、提示顺序披露 (UX-06)、上下文多选/互动绑定 (UX-13)、
进度状态分级 (UX-01)。真实生成课程与浏览器行为在交付报告中单独记录。
"""

import tempfile
import unittest
from pathlib import Path

from llmboard.coach_context import CoachContext
from llmboard.coach_store import CoachError, CoachStore, context_ref
from llmboard.course_store import (CourseLibrary, CourseStore,
                                   build_capture_beginner, board_view)
from llmboard.learning_store import LearningStore


def _all_keys(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _all_keys(value)
    elif isinstance(node, list):
        for item in node:
            yield from _all_keys(item)


class PageInteractionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = CoachStore(self.root)
        self.addCleanup(self.store.close)
        self.writer = CourseStore(self.root, store=self.store)
        self.library = CourseLibrary(self.root, store=self.store)
        self.learning = LearningStore(self.store, courses=self.library)
        self.thread = self.store.create_thread("local", "course", "enrollment:enr-page")
        self.enrollment = self.store.create_enrollment(
            "local", "capture-beginner", 1, self.thread["thread_id"])

    def _write(self, mutate=None):
        bundle = build_capture_beginner()
        if mutate:
            mutate(bundle)
        self.writer.write_bundle(bundle)
        return bundle

    def _slide06_points(self, bundle=None):
        bundle = bundle or self.library.bundle("capture-beginner", 1)
        slide = bundle.slide("slide-06")
        material = bundle.materials[slide["board_ref"]]
        view = board_view(material["sgf"], None, material.get("turn") or "b")
        grid = view["board"]
        size = view["size"]
        cols = "ABCDEFGHJKLMNOPQRST"
        empties = [cols[x] + str(size - y) for y in range(size) for x in range(size)
                   if not grid[y][x]][:3]
        stones = [cols[x] + str(size - y) for y in range(size) for x in range(size)
                  if grid[y][x]][:2]
        return empties, stones

    def _write_with_grading(self, grading):
        """构建全新 bundle, 写入教师判定后单次落盘 (已发布版本不可重写)。"""
        bundle = build_capture_beginner()
        empties, stones = self._slide06_points(bundle)
        bundle.teacher["slides"]["slide-06"]["grading"] = grading(empties, stones)
        self.writer.write_bundle(bundle)
        return empties, stones

    # ------------------------------------------------------------ UX-01/07 投影
    def test_student_projection_hides_answers_and_derives_interaction(self):
        self._write()
        view = self.library.student_view("capture-beginner", 1)
        banned = {"correct_moves", "correct_points", "correct_count",
                  "correct_choice", "grading", "answer"}
        leaked = banned & set(_all_keys(view))
        self.assertEqual(leaked, set(), f"学生响应泄露判定字段: {leaked}")
        slides = {s["slide_id"]: s for lesson in view["lessons"] for s in lesson["slides"]}
        exercise = slides["slide-06"]
        self.assertEqual(exercise["interaction"]["kind"], "single_move")
        board = exercise["board"]
        for variation in board["variations"]:
            self.assertNotIn("moves", variation)
            self.assertLessEqual(len(variation["states"]), 1)
        for target in board["targets"].values():
            self.assertEqual(target.get("liberties"), [])
        # 讲解页的 board 仍完整 (同一素材讲解/作答分开投影)。
        concept = slides["slide-03"]
        self.assertEqual(concept["interaction"]["kind"], "observe")
        self.assertTrue(any(t.get("liberties") for t in concept["board"]["targets"].values()))

    def test_verify_rejects_mark_points_on_occupied_point(self):
        from llmboard.course_store import verify_bundle

        bundle = build_capture_beginner()
        _, stones = self._slide06_points(bundle)
        # 占位点作标气答案必须被发布门拒绝。
        bundle.teacher["slides"]["slide-06"]["grading"] = {
            "mode": "set_equals", "correct_points": [stones[0]]}
        for lesson in bundle.deck["lessons"]:
            for slide in lesson["slides"]:
                if slide["slide_id"] == "slide-06":
                    slide["interaction"] = {
                        "interaction_id": "mark-1", "kind": "mark_points",
                        "prompt": "选出所有气。", "input": {"mode": "multi_select"}}
        report = verify_bundle(bundle)
        self.assertEqual(report["status"], "needs_review", report["issues"])
        self.assertTrue(any("不是空点" in str(i) for i in report["issues"]),
                        report["issues"])

    # ------------------------------------------------------------ UX-03/05 判定
    def test_mark_points_grading_counts_and_illegal(self):
        empties, stones = self._write_with_grading(
            lambda e, s: {"mode": "set_equals", "correct_points": e[:2]})

        ok = self.learning.check_response(
            "slide-06", {"type": "coords", "coords": empties[:2]},
            course_id="capture-beginner", version=1)
        self.assertEqual((ok["correct"], ok["verdict"]), (True, "correct"), ok)
        self.assertNotIn("expected", ok)

        missing = self.learning.check_response(
            "slide-06", {"type": "coords", "coords": empties[:1]},
            course_id="capture-beginner", version=1)
        self.assertEqual(missing["verdict"], "wrong")
        self.assertEqual(missing["detail"]["missing_count"], 1)
        self.assertEqual(missing["detail"]["extra_count"], 0)

        extra = self.learning.check_response(
            "slide-06", {"type": "coords", "coords": empties[:3]},
            course_id="capture-beginner", version=1)
        self.assertEqual(extra["verdict"], "wrong")
        self.assertEqual(extra["detail"]["extra_count"], 1)

        occupied = self.learning.check_response(
            "slide-06", {"type": "coords", "coords": [stones[0]]},
            course_id="capture-beginner", version=1)
        self.assertEqual(occupied["verdict"], "illegal", occupied)

        garbage = self.learning.check_response(
            "slide-06", {"type": "coords", "coords": ["Z9"]},
            course_id="capture-beginner", version=1)
        self.assertEqual(garbage["verdict"], "illegal", garbage)

    def test_count_prediction_verdicts(self):
        self._write_with_grading(
            lambda e, s: {"mode": "count_equals", "correct_count": 3})
        ok = self.learning.check_response(
            "slide-06", {"type": "count", "value": 3},
            course_id="capture-beginner", version=1)
        self.assertEqual(ok["verdict"], "correct")
        bad = self.learning.check_response(
            "slide-06", {"type": "count", "value": "三"},
            course_id="capture-beginner", version=1)
        self.assertEqual(bad["verdict"], "illegal")

    def test_choice_prediction_and_unknown_verdicts(self):
        self._write_with_grading(
            lambda e, s: {"mode": "choice_equals", "correct_choice": "b"})
        pick = self.learning.check_response(
            "slide-06", {"type": "choice", "value": "b"},
            course_id="capture-beginner", version=1)
        self.assertEqual(pick["verdict"], "correct")

        unknown = self.learning.check_response(
            "slide-01", {"type": "coord", "coord": "D5"},
            course_id="capture-beginner", version=1)
        self.assertEqual(unknown["verdict"], "unknown")
        self.assertIsNone(unknown["correct"])

    # ------------------------------------------------------------ UX-13 上下文
    def test_context_ref_multi_select_and_interaction_binding(self):
        ref = context_ref({"selected_coords": ["d5", "D5", " e4 ", ""],
                           "interaction_id": "x-1", "step_index": 2,
                           "unknown_field": "drop me"})
        self.assertEqual(ref["selected_coords"], ["D5", "E4"])
        self.assertNotIn("unknown_field", ref)

        self._write()
        ctx = CoachContext(self.store, courses=self.library)
        bound = ctx.bind({"enrollment_id": self.enrollment["enrollment_id"],
                          "slide_id": "slide-06",
                          "interaction_id": "slide-06-single_move",
                          "selected_coords": ["F3"]})
        self.assertEqual(bound["selected_coords"], ["F3"])
        with self.assertRaises(CoachError) as bad:
            ctx.bind({"enrollment_id": self.enrollment["enrollment_id"],
                      "slide_id": "slide-06", "interaction_id": "不是本页的互动"})
        self.assertEqual(bad.exception.code, "context_stale")
        with self.assertRaises(CoachError):
            ctx.bind({"enrollment_id": self.enrollment["enrollment_id"],
                      "slide_id": "slide-06", "selected_coords": ["Z9"]})
        label = ctx.context_label(bound)
        self.assertIn("F3", label)

    # ------------------------------------------------------------ UX-01 进度状态
    def test_progress_states_are_distinguished(self):
        self._write()
        activity = self.store.create_activity(
            self.thread["thread_id"], kind="slide",
            enrollment_id=self.enrollment["enrollment_id"])
        aid = activity["activity_id"]
        self.learning.record_activity_event(aid, "page_viewed", "p-view-1",
                                            slide_id="slide-01",
                                            course_id="capture-beginner", version=1)
        self.learning.record_activity_event(aid, "exercise_submitted", "p-wrong-1",
                                            slide_id="slide-06", correct=False,
                                            course_id="capture-beginner", version=1)
        progress = self.learning.progress(self.enrollment["enrollment_id"])
        states = {s["slide_id"]: s["state"] for s in progress["slides"]}
        self.assertEqual(states["slide-01"], "viewed")
        self.assertEqual(states["slide-06"], "attempted")
        self.assertEqual(states["slide-02"], "none")


    # ------------------------------------------------------------ 等级筛选/学习状态/概念聚焦
    def test_list_courses_marks_learning_state(self):
        self._write()
        rows = {r["course_id"]: r for r in self.library.list_courses()
                if r["course_id"] == "capture-beginner"}
        row = rows["capture-beginner"]
        # setUp 已建 enrollment 但无作答证据: 学习中, 不是已通过。
        self.assertEqual(row["learning_state"], "in_progress", row)
        self.assertFalse(row["passed"])
        self.assertTrue(row["enrollment_id"])

    def test_review_warns_when_exercises_reuse_same_shape(self):
        # 用户实测: 三块素材白块形状/位置几乎一样 (换黑子凑数) 也算伪多样。
        from types import SimpleNamespace
        from llmboard.course_author import review_deck

        sgf1 = "(;GM[1]FF[4]SZ[9]KM[0]AB[de][ed][fd][ge][gf][eg][gg][fh]AW[ee][fe][ef][ff])"
        sgf2 = "(;GM[1]FF[4]SZ[9]KM[0]AB[de][ed][fd][ge][df][fg][dg][eh]AW[ee][fe][ef][ff])"
        sgf3 = "(;GM[1]FF[4]SZ[9]KM[0]AB[fe][ef][df][ce][cd][ec][cc][db]AW[dd][ed][de][ee])"
        materials = {
            "f1": {"sgf": sgf1, "targets": {"white-group": {"coord": "E5", "color": "w"}}},
            "f2": {"sgf": sgf2, "targets": {"white-group": {"coord": "E5", "color": "w"}}},
            "f3": {"sgf": sgf3, "targets": {"white-group": {"coord": "D5", "color": "w"}}},
        }
        slides = []
        teacher = {"slides": {}}
        for i, ref in enumerate(("f1", "f2", "f3"), 1):
            sid = f"ex{i}"
            slides.append({"slide_id": sid, "type": "exercise", "title": f"练习{i}",
                           "narration": "找到最后一口气并提子。",
                           "concept_ids": ["atari"], "board_ref": ref, "steps": []})
            teacher["slides"][sid] = {
                "goal": "独立提子", "hints": ["先数气", "只剩一口气时下在那里"],
                "answer": "D4", "correct_moves": ["D4"]}
        spec = SimpleNamespace(slide_range=(3, 3), concept_ids=["atari"],
                               title="t", course_id="c")
        deck = {"lessons": [{"lesson_id": "l1", "title": "t", "slides": slides}]}
        report = review_deck(spec, deck, teacher, materials)
        div = [c for c in report["checks"] if c["check"] == "material_diversity"]
        self.assertTrue(div and div[0]["status"] == "fail", report["checks"])

    def test_review_warns_when_one_material_used_on_many_pages(self):
        from types import SimpleNamespace
        from llmboard.course_author import review_deck

        slides = []
        teacher = {"slides": {}}
        for i, kind in enumerate(("concept", "demonstration", "exercise", "recap"), 1):
            sid = f"s{i}"
            slides.append({"slide_id": sid, "type": kind, "title": f"页{i}",
                           "narration": "讲解这一页的内容。", "concept_ids": ["liberties"],
                           "board_ref": "only-board", "steps": []})
            teacher["slides"][sid] = {"goal": "g", "hints": ["提示一", "提示二更具体"],
                                      "answer": "D5", "correct_moves": ["D5"]}
        spec = SimpleNamespace(slide_range=(4, 4), concept_ids=["liberties"],
                               title="t", course_id="c")
        deck = {"lessons": [{"lesson_id": "l1", "title": "t", "slides": slides}]}
        report = review_deck(spec, deck, teacher, {})
        reuse = [c for c in report["checks"] if c["check"] == "material_reuse"]
        self.assertTrue(reuse and reuse[0]["status"] == "fail", report["checks"])

    def test_preview_rejects_demonstration_without_variation(self):
        # 素材定义了变化但演示页步骤全是 highlight: 预览必须 error (用户实测变化图缺失)。
        import copy as _copy
        from types import SimpleNamespace
        from unittest.mock import Mock
        from llmboard.agent_tasks import (default_allowed_effects,
                                          default_completion_checks)
        from llmboard.coach_tools import build_registry
        from test_agent_tasks import DECK, MATERIAL, SPEC, TEACHER

        with tempfile.TemporaryDirectory() as temp:
            store = CoachStore(Path(temp))
            courses = CourseLibrary(Path(temp), store=store)
            ctx = CoachContext(store, courses=courses)
            fake_api = SimpleNamespace(
                start_generation=Mock(return_value={"run_id": "gen-run"}),
                generation_report=Mock(return_value={"status": "succeeded"}),
                author=None)
            registry = build_registry(store, ctx, courses=courses, api=fake_api)
            thread = store.create_thread("local", "general", "demo-var-thread")
            task = store.create_agent_task(
                "local", thread["thread_id"], intent="author_course",
                goal="生成微课", deliverables=["course_version"],
                completion_checks=default_completion_checks(
                    "author_course", ["course_version"]),
                allowed_effects=default_allowed_effects(
                    "author_course", ["course_version"]),
                constraints={"course_id": "test-course"})
            allow = {"task_id": task["task_id"], "mode": "teacher",
                     "allow_answer": True, "run_id": "test-run"}

            def handler(name):
                return registry.get(name)["handler"]

            handler("draft_create")({"kind": "course-spec",
                                     "artifact_id": "course-spec",
                                     "content": dict(SPEC)}, allow)
            handler("material_create")({"material": _copy.deepcopy(MATERIAL)}, allow)
            deck = _copy.deepcopy(DECK)
            # 第一页改成演示页但只高亮不播放变化。
            first = deck["lessons"][0]["slides"][0]
            first["type"] = "demonstration"
            first["steps"] = [{"id": "step-01", "action": "highlight_group",
                               "target_ref": "group-target"}]
            handler("draft_create")({"kind": "course-deck",
                                     "artifact_id": "course-deck",
                                     "content": deck}, allow)
            handler("draft_create")({"kind": "course-teacher",
                                     "artifact_id": "course-teacher",
                                     "content": _copy.deepcopy(TEACHER)}, allow)
            out = handler("course_preview")({}, allow)
            self.assertNotEqual(out.get("status"), "ready", out)
            hits = [i for i in out.get("issues") or []
                    if "play_variation" in str(i.get("evidence_ref") or "")]
            self.assertTrue(hits, out.get("issues"))
            store.close()

    def test_review_warns_on_multi_concept_short_course(self):
        from types import SimpleNamespace
        from llmboard.course_author import review_deck
        from test_agent_tasks import DECK, TEACHER

        spec = SimpleNamespace(slide_range=(2, 3),
                               concept_ids=["liberties", "connect"])
        deck = {"lessons": DECK["lessons"]}
        teacher = {"slides": TEACHER["slides"]}
        report = review_deck(spec, deck, teacher)
        focus = [c for c in report["checks"] if c["check"] == "concept_focus"]
        self.assertTrue(focus and focus[0]["status"] == "fail", report["checks"])


class TransferLevelTests(unittest.TestCase):
    """迁移题按课程等级筛选: 初学课不抽 13 路高段分断题 (用户实测超纲)。"""

    def setUp(self):
        import shutil
        from llmboard.server import Hub

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(Path(__file__).resolve().parent / "benchmarks",
                        self.root / "benchmarks")
        self.hub = Hub(self.root, state_file=False)
        self.api = self.hub.studio().coach_api
        self.addCleanup(self.api.close)
        CourseStore(self.root, store=self.api.store).write_bundle(build_capture_beginner())
        enrolled = self.api.post(["enrollments"], {"course_id": "capture-beginner",
                                                  "allow_demo": True}, None)
        self.enrollment_id = enrolled["enrollment"]["enrollment_id"]

    def test_beginner_course_gets_beginner_sized_problem(self):
        from unittest.mock import patch

        sgf9 = "(;GM[1]FF[4]SZ[9];B[pd])"
        sgf13 = "(;GM[1]FF[4]SZ[13];B[pd])"

        def fake_sample(**kwargs):
            return [
                {"id": "adv-13", "topic": "连接和分断", "rank": "1d", "question": "难",
                 "sgf": sgf13, "size": 13, "turn": "b", "seen_before": False},
                {"id": "beg-9", "topic": "数气", "rank": "18k", "question": "易",
                 "sgf": sgf9, "size": 9, "turn": "b", "seen_before": False},
            ]

        def fake_get(pid, reveal=False):
            if pid == "adv-13":
                return {"id": pid, "topic": "连接和分断", "rank": "1d",
                        "question": "难", "sgf": sgf13, "size": 13, "turn": "b",
                        "seen_before": False}
            return {"id": pid, "topic": "数气", "rank": "18k", "question": "易",
                    "sgf": sgf9, "size": 9, "turn": "b", "seen_before": False}

        studio = self.api.studio
        with patch.object(type(studio), "bank_sample", side_effect=fake_sample), \
                patch.object(type(studio), "bank_get", side_effect=fake_get):
            problem = self.api.post(
                ["enrollments", self.enrollment_id, "transfer-problem"], {}, None)
        self.assertEqual(problem["problem_id"], "beg-9", problem)
        self.assertTrue(problem["level_restricted"], problem)
        self.assertEqual(problem["size"], 9)

    def test_transfer_keywords_prefer_course_title_bigrams(self):
        # 《枷吃入门》迁移应优先枷吃主题题, 而不是按 capture 映射的吃子题:
        # 此前关键词只有概念映射 (capture->吃子), 与本课主题完全无关。
        from unittest.mock import patch

        bundle = build_capture_beginner()
        bundle.version = 2
        bundle.manifest["version"] = 2
        bundle.manifest["title"] = "枷吃入门"
        CourseStore(self.root, store=self.api.store).write_bundle(bundle)
        enrolled = self.api.post(["enrollments"], {
            "course_id": "capture-beginner", "course_version": 2,
            "allow_demo": True}, None)
        enrollment_id = enrolled["enrollment"]["enrollment_id"]
        sgf9 = "(;GM[1]FF[4]SZ[9];B[pd])"

        def fake_sample(**kwargs):
            return [
                {"id": "eat-9", "topic": "吃子", "rank": "18k", "question": "吃",
                 "sgf": sgf9, "size": 9, "turn": "b", "seen_before": False},
                {"id": "jia-9", "topic": "枷吃", "rank": "15k", "question": "枷",
                 "sgf": sgf9, "size": 9, "turn": "b", "seen_before": False},
            ]

        def fake_get(pid, reveal=False):
            topic = "枷吃" if pid == "jia-9" else "吃子"
            return {"id": pid, "topic": topic, "rank": "15k", "question": "题",
                    "sgf": sgf9, "size": 9, "turn": "b", "seen_before": False}

        studio = self.api.studio
        with patch.object(type(studio), "bank_sample", side_effect=fake_sample), \
                patch.object(type(studio), "bank_get", side_effect=fake_get):
            problem = self.api.post(
                ["enrollments", enrollment_id, "transfer-problem"], {}, None)
        self.assertEqual(problem["problem_id"], "jia-9", problem)
        self.assertEqual(problem["topic"], "枷吃", problem)


class ActivityEventHttpTests(unittest.TestCase):
    """经 CoachApi._activity_event: 服务端判定为准 + 提示顺序 (UX-05/06)。"""

    def setUp(self):
        import shutil
        from llmboard.server import Hub

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(Path(__file__).resolve().parent / "benchmarks",
                        self.root / "benchmarks")
        self.hub = Hub(self.root, state_file=False)
        self.api = self.hub.studio().coach_api
        self.addCleanup(self.api.close)
        CourseStore(self.root, store=self.api.store).write_bundle(build_capture_beginner())
        enrolled = self.api.post(["enrollments"], {"course_id": "capture-beginner",
                                                  "allow_demo": True}, None)
        self.enrollment_id = enrolled["enrollment"]["enrollment_id"]
        detail = self.api.post(["enrollments", self.enrollment_id], {}, None) \
            if False else self.api.get(["enrollments", self.enrollment_id], {})
        self.activity_id = detail["activities"][0]["activity_id"]

    def _event(self, body):
        return self.api.post(["activities", self.activity_id, "events"], body, None)

    def test_client_correct_cannot_override_server_verdict(self):
        out = self._event({
            "request_id": "evt-wrong-1", "kind": "exercise_submitted",
            "slide_id": "slide-06", "response": {"type": "coord", "coord": "A1"},
            "correct": True, "hint_level": 0})
        self.assertEqual(out["verdict"], "wrong", out)
        self.assertFalse(out["event"]["correct"], out)

    def test_author_task_note_requires_broad_bank_review_first(self):
        note = self.api._task_note({
            "intent": "author_course", "goal": "枷吃入门", "constraints": {}})
        self.assertIn("至少 5 道", note)
        self.assertIn("count=10", note)
        self.assertIn("task_record_finding", note)
        self.assertIn("至少比较 3 道候选", note)

    def test_generation_timeline_reads_agent_usage_keys(self):
        # Agent 运行时事件用 input/cached_input, 旧流水线用 input_tokens/cached_tokens:
        # 时间线两种都必须读到 (此前 agent 路径全显示 输入 0 · 缓存 0)。
        thread = self.api.store.create_thread("local", "general", "timeline-thread")
        run = self.api.store.create_run(thread["thread_id"])
        self.api.store.append_event(run["run_id"], "model.completed", {
            "input": 4157, "output": 0, "cached_input": 3000, "total_tokens": 4157})
        self.api.store.append_event(run["run_id"], "model.completed", {
            "input_tokens": 4355, "cached_tokens": 0, "total_tokens": 4355})
        lines = self.api._generation_timeline(run["run_id"])
        texts = [line["text"] for line in lines]
        self.assertIn("模型调用 · 输入 4157 · 缓存 3000 · 共 4157 tokens", texts)
        self.assertIn("模型调用 · 输入 4355 · 缓存 0 · 共 4355 tokens", texts)
        # 运行中 run.usage 未落库时, 生成报告用 checkpoint 实时用量 (顶部计数不显示 0)。
        self.api.store.update_run(run["run_id"], checkpoint={
            "usage": {"input": 4157, "cached_input": 3000, "output": 12,
                      "total_tokens": 4169, "model_calls": 3}})
        report = self.api.generation_report(run["run_id"])
        self.assertEqual(report["usage"]["model_calls"], 3, report["usage"])

    def test_hints_served_sequentially_regardless_of_client_level(self):
        first = self._event({
            "request_id": "evt-hint-1", "kind": "hint_requested",
            "slide_id": "slide-06", "hint_level": 99})
        self.assertEqual(first["hint"]["level"], 1, first)
        retry = self._event({
            "request_id": "evt-hint-1", "kind": "hint_requested",
            "slide_id": "slide-06", "hint_level": 99})
        self.assertEqual(retry["hint"]["level"], 1, retry)
        second = self._event({
            "request_id": "evt-hint-2", "kind": "hint_requested",
            "slide_id": "slide-06", "hint_level": 1})
        self.assertEqual(second["hint"]["level"], 2, second)
        self.assertEqual(second["hint_level"], 2)


class AuthorBankLookupTests(unittest.TestCase):
    """作者角色能用 find_problems 查题库典型棋形 (此前仅 coach/teacher 可见工具)。"""

    def test_author_role_can_find_problems_without_answers(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from llmboard.coach_tools import build_registry

        with tempfile.TemporaryDirectory() as temp:
            store = CoachStore(Path(temp))
            courses = CourseLibrary(Path(temp), store=store)
            ctx = CoachContext(store, courses=courses)
            fake_studio = SimpleNamespace(
                bank_sample=lambda **kw: [{
                    "id": "golaxy-11k-003-001", "topic": "枷吃", "rank": "11k",
                    "question": "黑先", "sgf": "(;GM[1]FF[4]SZ[9];B[pd])",
                    "size": 9, "turn": "b", "seen_before": False}])
            fake_api = SimpleNamespace(
                start_generation=Mock(return_value={"run_id": "gen-run"}),
                generation_report=Mock(return_value={"status": "succeeded"}),
                author=None, studio=fake_studio)
            registry = build_registry(store, ctx, courses=courses, api=fake_api)
            author_tools = [t["function"]["name"]
                            for t in registry.schemas("author")]
            self.assertIn("find_problems", author_tools)
            handler = registry.get("find_problems")["handler"]
            out = handler({"topic": "枷吃", "count": 1},
                          {"role": "author", "allow_answer": False})
            problems = out["problems"]
            self.assertEqual(problems[0]["topic"], "枷吃")
            self.assertIn("sgf", problems[0])
            self.assertNotIn("answers", problems[0])
            store.close()


    def test_adopt_bank_problem_creates_material_from_bank(self):
        # 练习优先采用题库原题: 工具重建初始局面并回正解, 不让模型自编棋形。
        from types import SimpleNamespace
        from unittest.mock import Mock
        from llmboard.agent_tasks import (default_allowed_effects,
                                          default_completion_checks)
        from llmboard.coach_tools import build_registry

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            store = CoachStore(Path(temp))
            courses = CourseLibrary(Path(temp), store=store)
            ctx = CoachContext(store, courses=courses)
            fake_studio = SimpleNamespace(
                bank_sample=lambda **kw: [],
                bank_get=lambda pid, reveal=False: {
                    "id": pid, "topic": "打吃", "rank": "15k", "question": "黑先提子",
                    "sgf": "(;GM[1]FF[4]SZ[9]PL[B]AB[dd]AB[fd]AB[ec]AW[ed];B[ee])",
                    "solution_sgf": "(;FF[4]SZ[9]PL[B]AB[dd]AB[fd]AB[ec]AW[ed]"
                                    " (;B[ee]TE[1] ;W[de]) (;B[de]BM[1] ;W[ee]))",
                    "size": 9, "turn": "b", "seen_before": False,
                    "answers": ["e5"] if reveal else []})
            fake_api = SimpleNamespace(
                start_generation=Mock(return_value={"run_id": "gen-run"}),
                generation_report=Mock(return_value={"status": "succeeded"}),
                author=None, studio=fake_studio)
            registry = build_registry(store, ctx, courses=courses, api=fake_api)
            names = [t["function"]["name"] for t in registry.schemas("author")]
            self.assertIn("adopt_bank_problem", names)
            thread = store.create_thread("local", "general", "adopt-thread")
            task = store.create_agent_task(
                "local", thread["thread_id"], intent="author_course",
                goal="生成微课", deliverables=["course_version"],
                completion_checks=default_completion_checks(
                    "author_course", ["course_version"]),
                allowed_effects=default_allowed_effects(
                    "author_course", ["course_version"]),
                constraints={"course_id": "adopt-course"})
            allow = {"task_id": task["task_id"], "mode": "teacher",
                     "allow_answer": True, "run_id": "test-run"}
            handler = registry.get("adopt_bank_problem")["handler"]
            out = handler({"problem_id": "bank-test-1"}, allow)
            self.assertEqual(out["answer_moves"], ["E5"], out)
            self.assertEqual(out["target_coord"], "E6", out)
            self.assertEqual(out["material_id"], "bank-bank-test-1", out)
            row = store.draft(task["task_id"], out["material_id"])
            self.assertIsNotNone(row, out)
            sgf = row["content"]["sgf"]
            self.assertEqual(row["content"].get("source"), "bank:bank-test-1")
            # 重建为纯摆子局面: 只有一个分号开头, 无附带落子。
            self.assertEqual(sgf.count(";"), 1, sgf)
            self.assertIn("AW[ed]", sgf)
            # 题库变化树采用主变化 (TE 路径); BM 错着分支不采用 (会被归一化改坏)。
            variations = out["variations"]
            self.assertEqual(len(variations), 1, variations)
            self.assertEqual(variations[0]["variation_id"], "bank-main")
            self.assertEqual(variations[0]["moves"], ["E5", "D5"])
            draft_vars = [(v["variation_id"], v["moves"])
                          for v in row["content"]["variations"]]
            self.assertEqual(draft_vars, [("bank-main", ["E5", "D5"])])
            store.close()


    def test_bank_variation_skips_liberty_alignment(self):
        # 题库主变化是校对过的正解: 归一化不得按气口改写其首手 (枷吃正解在斜角)。
        from llmboard.course_author import _align_variation_moves
        from llmboard.game import Game

        game = Game.from_sgf("(;FF[4]SZ[9]PL[B]AB[dd]AB[fd]AB[ec]AW[ed])")
        game.goto_end()
        board, _meta = game.replay()
        targets = {"t": {"coord": "E6", "color": "w"}}
        variations = [
            {"variation_id": "bank-main", "moves": ["A9", "B9"]},
            {"variation_id": "authored", "moves": ["A9", "B9"]},
        ]
        aligned, _notes = _align_variation_moves(board, targets, variations)
        self.assertEqual(aligned[0]["moves"], ["A9", "B9"])
        self.assertNotEqual(aligned[1]["moves"][0], "A9")


class BusySupplementInjectionTests(unittest.TestCase):
    """UX-09: 运行中用户补充文本必须注入下一轮上下文 (不只约束 JSON)。"""

    def test_user_supplement_text_reaches_next_model_call(self):
        from llmboard.agent_tasks import (apply_task_input,
                                          default_allowed_effects,
                                          default_completion_checks,
                                          evaluate_completion)
        from llmboard.coach_runtime import CoachRuntime, RunConfig
        from llmboard.coach_tools import build_registry
        from types import SimpleNamespace
        from unittest.mock import Mock
        from test_agent_tasks import ScriptedResponder

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = CoachStore(root)
            courses = CourseLibrary(root, store=store)
            ctx = CoachContext(store, courses=courses)
            fake_api = SimpleNamespace(
                start_generation=Mock(return_value={"run_id": "gen-run"}),
                generation_report=Mock(return_value={"status": "succeeded"}),
                author=None)
            registry = build_registry(store, ctx, courses=courses, api=fake_api)
            runtime = CoachRuntime(store, registry)
            thread = store.create_thread("local", "general", "ux09-thread")
            task = store.create_agent_task(
                "local", thread["thread_id"], intent="author_course",
                goal="生成一门五页微课",
                deliverables=["course_version"],
                completion_checks=default_completion_checks(
                    "author_course", ["course_version"]),
                allowed_effects=default_allowed_effects(
                    "author_course", ["course_version"]),
                constraints={"course_id": "ux09-course"})

            def inject(index):
                if index == 1:
                    apply_task_input(store, task["task_id"], text="只改第三页, 其他页保持不变")

            responder = ScriptedResponder(
                [{"content": "先规划"}, {"content": "已收到新要求"}, {"content": "继续"}],
                on_call=inject)
            run = runtime.create_run(
                thread["thread_id"], role="author", task_id=task["task_id"],
                model_config={"model": "test:fake", "effort": "low"},
                config=RunConfig(max_steps=4, max_tool_calls=8,
                                 max_output_tokens=8000, deadline_seconds=60))

            def build(checkpoint):
                return [{"role": "system", "content": "固定系统"},
                        {"role": "user", "content": "生成微课"}]

            try:
                runtime.execute(
                    run["run_id"], build, mode="teacher",
                    agent_task_id=task["task_id"], responder=responder,
                    completion_check=lambda t: evaluate_completion(t, store, courses))
            except Exception:
                pass  # 无产物任务不会完成; 只断言注入消息
            self.assertGreaterEqual(len(responder.calls), 3)
            third_messages = responder.calls[2]["messages"]
            joined = "\n".join(str(m.get("content") or "") for m in third_messages)
            self.assertIn("只改第三页", joined)
            self.assertIn("用户补充原文", joined)
            store.close()


if __name__ == "__main__":
    unittest.main()
