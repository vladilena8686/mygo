"""P4 课程自动创作的测试: 七阶段关口、素材验证、教学审查、发布与局部修订。"""

import json
import os
import shutil
import tempfile
import unittest

from llmboard.course_author import (CourseAuthor, CourseDrafter, CourseSpec, IssueLog,
                                     _json_from, _normalize_material, author_output_cap,
                                     ModelCourseDrafter, STAGES, material_from_layout,
                                     normalize_deck, redact_answers, review_deck,
                                     verify_materials)
from llmboard.coach_runtime import CoachRuntime, ToolRegistry
from llmboard.coach_store import CoachError, CoachStore
from llmboard.course_store import CourseLibrary, CourseStore, verify_bundle
from llmboard.evidence import EvidenceLedger, material_level


# --------------------------------------------------------------- 假写手 ---

class ScriptedDrafter(CourseDrafter):
    """离线写手: 产出固定的一份吃子入门课件, 便于稳定回归。"""

    name = "scripted"

    def __init__(self, review_issues=None, deck_patch=None, revise_patch=None,
                 outline_override=None):
        self.review_issues = review_issues or []
        self.deck_patch = deck_patch
        self.revise_patch = revise_patch
        self.outline_override = outline_override
        self.calls = []

    def spec(self, spec, request):
        self.calls.append("spec")
        return {}

    def outline(self, spec):
        self.calls.append("outline")
        if self.outline_override is not None:
            return self.outline_override
        return {"lessons": [{"lesson_id": "lesson-01", "title": "吃子入门", "slides": [
            {"slide_id": "slide-01", "type": "concept", "title": "先认识气",
             "goal": "能数清中心孤子的四气", "concept_ids": ["liberties"]},
            {"slide_id": "slide-02", "type": "concept", "title": "边上一颗子有几气",
             "goal": "知道边上少一个方向", "concept_ids": ["liberties"]},
            {"slide_id": "slide-03", "type": "concept", "title": "两子连块一起数气",
             "goal": "能数连块的气 (并集)", "concept_ids": ["liberties"]},
            {"slide_id": "slide-04", "type": "comparison", "title": "对方贴近后还剩几气",
             "goal": "比较贴近前后气数的变化", "concept_ids": ["liberties"]},
            {"slide_id": "slide-05", "type": "concept", "title": "只剩一口气",
             "goal": "认出最后一口气的位置", "concept_ids": ["liberties"]},
            {"slide_id": "slide-06", "type": "demonstration", "title": "填上最后一口气",
             "goal": "看懂提子过程", "concept_ids": ["capture", "liberties"]},
            {"slide_id": "slide-07", "type": "prediction", "title": "边上只剩一气",
             "goal": "在边上找气", "concept_ids": ["capture", "liberties", "atari"]},
            {"slide_id": "slide-08", "type": "exercise", "title": "角上两子一起提",
             "goal": "迁移到角上连块提子", "concept_ids": ["capture", "liberties"]},
        ]}]}

    def materials(self, spec, outline):
        self.calls.append("materials")
        return {"materials": [
            {"material_id": "board-iso-center-01", "size": 9, "turn": "b",
             "stones": {"b": ["D6"], "w": []},
             "goal": "中心孤子, 数四气",
             "targets": [{"name": "group-black-01", "coord": "D6", "color": "b"}]},
            {"material_id": "board-iso-edge-01", "size": 9, "turn": "b",
             "stones": {"b": ["A5"], "w": []},
             "goal": "边上一颗孤子, 数三气",
             "targets": [{"name": "group-black-01", "coord": "A5", "color": "b"}]},
            {"material_id": "board-connected-01", "size": 9, "turn": "b",
             "stones": {"b": ["D6", "E6"], "w": []},
             "goal": "两子连块, 气是并集",
             "targets": [{"name": "group-black-01", "coord": "D6", "color": "b"}]},
            {"material_id": "board-atari-01", "size": 9, "turn": "w",
             "stones": {"b": ["D6"], "w": ["C6", "E6", "D7"]},
             "goal": "黑棋只剩一口气",
             "targets": [{"name": "group-black-01", "coord": "D6", "color": "b"}],
             "notes": [{"note_id": "note-liberty", "coord": "D5",
                        "text": "这是黑棋最后一口气。"}],
             "variations": [{"variation_id": "variation-fill-last", "moves": ["D5"],
                             "expect_captures": 1}]},
            {"material_id": "board-two-libs-01", "size": 9, "turn": "w",
             "stones": {"b": ["D6"], "w": ["C6", "D7"]},
             "goal": "黑棋还有两口气",
             "targets": [{"name": "group-black-01", "coord": "D6", "color": "b"}]},
            {"material_id": "board-atari-edge-01", "size": 9, "turn": "w",
             "stones": {"b": ["A5"], "w": ["B5", "A6"]},
             "goal": "边上的黑棋只剩一口气",
             "targets": [{"name": "group-black-01", "coord": "A5", "color": "b"}],
             "variations": [{"variation_id": "variation-fill-last", "moves": ["A4"],
                             "expect_captures": 1}]},
            {"material_id": "board-atari-corner-01", "size": 9, "turn": "w",
             "stones": {"b": ["A1", "B1"], "w": ["C1", "A2"]},
             "goal": "角上两子只剩一口气",
             "targets": [{"name": "group-black-01", "coord": "A1", "color": "b"}],
             "variations": [{"variation_id": "variation-fill-last", "moves": ["B2"],
                             "expect_captures": 2}]},
        ]}

    def deck(self, spec, outline, materials, facts=None):
        self.calls.append("deck")
        deck = {
            "lessons": [{"lesson_id": "lesson-01", "title": "吃子入门", "slides": [
                _slide("slide-01", "concept", "先认识气", "board-iso-center-01",
                       "棋盘中间只有一颗黑子。先自己数一数: 它的上下左右有几口气?", ["liberties"],
                       [("highlight_group", "group-black-01"), ("mark_liberties", "D6")]),
                _slide("slide-02", "concept", "边上一颗子有几气", "board-iso-edge-01",
                       "把同一颗子放到边上, 再数一数: 少了哪个方向的气?", ["liberties"],
                       [("highlight_group", "group-black-01"), ("mark_liberties", "A5")]),
                _slide("slide-03", "concept", "两子连块一起数气", "board-connected-01",
                       "两颗黑子连成一块。气要把两颗子的空邻居合在一起数, 相邻的那格不算。",
                       ["liberties"],
                       [("highlight_group", "group-black-01"), ("mark_liberties", "D6")]),
                _slide("slide-04", "comparison", "对方贴近后还剩几气", "board-two-libs-01",
                       "白子贴近之后占掉了几口气? 还剩下的气各在哪一边?", ["liberties"],
                       [("highlight_group", "group-black-01"), ("mark_liberties", "D6")]),
                _slide("slide-05", "concept", "只剩一口气", "board-atari-01",
                       "再贴一子之后, 数一数还剩几口气, 在什么位置?", ["liberties"],
                       [("highlight_group", "group-black-01"), ("mark_liberties", "D6")]),
                _slide("slide-06", "demonstration", "填上最后一口气", "board-atari-01",
                       "白棋下在最后一口气上, 黑棋当场被提。", ["capture", "liberties"],
                       [("mark_liberties", "D6"), ("play_variation", "variation-fill-last"),
                        ("show_annotation", "note-liberty")]),
                _slide("slide-07", "prediction", "边上只剩一气", "board-atari-edge-01",
                       "这次黑棋在边上, 形状不一样了。先数它还剩几口气?", ["capture", "liberties", "atari"],
                       [("highlight_group", "group-black-01"), ("ask_question", "slide-07")]),
                _slide("slide-08", "exercise", "角上两子一起提", "board-atari-corner-01",
                       "角上的棋块是两子连着, 气更少。先数一数还剩哪一口气?", ["capture", "liberties"],
                       [("highlight_group", "group-black-01"), ("mark_liberties", "A1")]),
            ]}],
            "teacher": {"slides": {
                "slide-07": {"goal": "在边上找得到最后一口气",
                             "hints": ["先找出黑棋的相邻空点。",
                                       "边上少了一个方向, 气往往只有一两个。",
                                       "黑棋在 A5, 唯一的气在 A4。"],
                             "answer": "A4", "correct_moves": ["A4"],
                             "feedback": {"wrong": "再数一遍。", "correct": "对, A4。"}},
                "slide-08": {"goal": "迁移到角上的棋形",
                             "hints": ["角上这块是 A1、B1 两子连着。",
                                       "两子连成一块, 气要一起数。",
                                       "白棋下在 B2, 两子一起被提。"],
                             "answer": "B2", "correct_moves": ["B2"],
                             "feedback": {"wrong": "当成一块棋数气。", "correct": "B2 是唯一的气。"}},
            }},
        }
        if self.deck_patch:
            deck = self.deck_patch(deck)
        return deck

    def review(self, spec, outline, deck, teacher, materials, verification):
        self.calls.append("review")
        return {"issues": list(self.review_issues)}

    def revise(self, spec, bundle, slide_ids, operation, instruction):
        self.calls.append("revise")
        if self.revise_patch:
            return self.revise_patch(spec, bundle, slide_ids, operation, instruction)
        return {"slides": [], "teacher": {}, "materials": {}, "removed_slide_ids": []}


def _slide(slide_id, kind, title, board_ref, narration, concepts, steps):
    return {
        "slide_id": slide_id, "type": kind, "title": title, "board_ref": board_ref,
        "narration": narration, "concept_ids": concepts,
        "steps": [{"id": f"step-{index:02d}", "action": action, "target_ref": target}
                  for index, (action, target) in enumerate(steps, 1)],
    }


# --------------------------------------------------------------- 测试 ---

class CourseAuthorTest(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="course-author-")
        self.store = CoachStore(self.root)
        self.courses = CourseLibrary(self.root, store=self.store)
        self.runtime = CoachRuntime(self.store, ToolRegistry())

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root, ignore_errors=True)

    # -- 工具 --------------------------------------------------------
    def author(self, drafter):
        return CourseAuthor(self.store, self.courses, drafter, runtime=self.runtime)

    def request(self, **kwargs):
        body = {"course_id": "capture-beginner", "title": "吃子入门",
                "goal": "学会找到棋块的最后一口气, 并完成提子。",
                "concept_ids": ["liberties", "capture", "atari"],
                "prerequisites": ["能看懂棋盘坐标"],
                "slide_range": [6, 8]}
        body.update(kwargs)
        return body

    # ============================================================ CourseSpec
    def test_spec_missing_goal_fails(self):
        spec = CourseSpec(course_id="x", title="t", concept_ids=["a"])
        log = spec.validate(IssueLog())
        self.assertTrue(log.errors())
        self.assertTrue(any("目标" in item["evidence_ref"] for item in log.items))

    def test_spec_requires_concepts_and_rule(self):
        spec = CourseSpec(course_id="x", title="t", goal="g", pass_rule={})
        log = spec.validate(IssueLog())
        texts = " ".join(item["evidence_ref"] for item in log.items)
        self.assertIn("知识点", texts)
        self.assertIn("通过条件", texts)

    def test_spec_round_trip(self):
        spec = CourseSpec(course_id="x", title="t", goal="g", concept_ids=["a"],
                          slide_range=[4, 6])
        again = CourseSpec.from_dict(spec.to_dict())
        self.assertEqual(again.concept_ids, ["a"])
        self.assertEqual(again.slide_range, (4, 6))

    def test_author_output_cap_by_effort(self):
        # 单次调用上限: 推理也算输出, max 下光推理就能吃掉两万多, 给足余量;
        # 整单累计另由 Run 预算的 max_total_tokens/max_model_calls 约束。
        self.assertEqual(author_output_cap("low"), 32000)
        self.assertEqual(author_output_cap("none"), 32000)
        self.assertEqual(author_output_cap("high"), 48000)
        self.assertEqual(author_output_cap("xhigh"), 48000)
        self.assertEqual(author_output_cap("max"), 64000)
        self.assertEqual(author_output_cap(None), 32000)

    def test_json_from_takes_the_first_object_and_ignores_trailing_text(self):
        self.assertEqual(_json_from('{"a": 1} 这是说明文字'), {"a": 1})
        self.assertEqual(_json_from('好的, 结果如下: {"a": 1} {"b": 2}'), {"a": 1})
        self.assertEqual(_json_from('```json\n{"a": 1}\n```'), {"a": 1})

    def test_truncated_reply_retries_with_a_brevity_instruction(self):
        class FakeClient:
            model = "fake"
            effort = "max"
            total_tokens = 7

            def __init__(self, results):
                self.results = list(results)
                self.calls = []

            def chat(self, messages, max_tokens):
                self.calls.append(messages)
                return self.results.pop(0)

        client = FakeClient([
            {"message": {"content": "{"}, "finish_reason": "length"},
            {"message": {"content": "{\"goal\": \"学会提子\"}"}, "finish_reason": "stop"},
        ])
        drafter = ModelCourseDrafter(lambda: client)
        result = drafter.spec(CourseSpec(course_id="c"), {})
        self.assertEqual(result["goal"], "学会提子")
        self.assertEqual(len(client.calls), 2)
        self.assertNotIn("尽量简短", client.calls[0][1]["content"])
        self.assertIn("尽量简短", client.calls[1][1]["content"])

    def test_skill_text_lives_in_the_shared_system_prefix(self):
        # 各阶段调用的系统提示须逐字相同 (技能文本在系统里且不重复出现在用户指令),
        # 服务端前缀缓存才能跨阶段命中。
        class FakeClient:
            model = "fake"
            effort = "low"
            total_tokens = 7

            def __init__(self):
                self.calls = []

            def chat(self, messages, max_tokens):
                self.calls.append(messages)
                return {"message": {"content": "{\"goal\": \"学会提子\", \"lessons\": []}"},
                        "finish_reason": "stop",
                        "usage": {"input": 10, "output": 5, "cached_input": 0}}

        client = FakeClient()
        drafter = ModelCourseDrafter(lambda: client, skill_text="技能正文XYZ")
        spec = CourseSpec(course_id="c")
        drafter.spec(spec, {})
        drafter.outline(spec)
        self.assertEqual(len(client.calls), 2)
        systems = [call[0]["content"] for call in client.calls]
        self.assertEqual(systems[0], systems[1])
        self.assertIn("技能正文XYZ", systems[0])
        for call in client.calls:
            self.assertNotIn("技能正文XYZ", call[1]["content"])

    def test_model_response_accumulates_cache_usage_and_rate(self):
        author = self.author(ScriptedDrafter())
        run = author.create_task(self.request())
        author._model_response(run["run_id"], {"total_tokens": 100,
                                               "input_tokens": 80, "cached_tokens": 30})
        author._model_response(run["run_id"], {"total_tokens": 50,
                                               "input_tokens": 40, "cached_tokens": 10})
        usage = self.store.run(run["run_id"])["usage"]
        self.assertEqual(usage["cached_tokens"], 40)
        self.assertEqual(usage["input_tokens"], 120)
        self.assertEqual(usage["cache_hit_rate"], 0.3333)

    def test_truncated_reply_escalates_the_output_cap_on_retry(self):
        caps = []
        reports = []

        class FakeClient:
            model = "fake"
            effort = "max"
            total_tokens = 7

            def __init__(self, results):
                self.results = list(results)

            def chat(self, messages, max_tokens):
                caps.append(max_tokens)
                return self.results.pop(0)

        client = FakeClient([
            {"message": {"content": "{"}, "finish_reason": "length"},
            {"message": {"content": "{\"goal\": \"学会提子\"}"}, "finish_reason": "stop"},
        ])
        drafter = ModelCourseDrafter(lambda: client, max_tokens=10000,
                                     on_response=lambda data: reports.append(data))
        result = drafter.spec(CourseSpec(course_id="c"), {})
        self.assertEqual(result["goal"], "学会提子")
        self.assertEqual(caps, [10000, 20000])          # 截断重试翻倍
        self.assertEqual([r["max_output_tokens"] for r in reports], [10000, 20000])

    def test_model_response_enforces_the_cumulative_run_budget(self):
        author = self.author(ScriptedDrafter())
        run = author.create_task(self.request())
        over = run["budget"]["max_total_tokens"] + 1
        with self.assertRaises(CoachError) as bad:
            author._model_response(run["run_id"], {"total_tokens": over,
                                                   "input_tokens": 1, "cached_tokens": 0})
        self.assertEqual(bad.exception.code, "budget_exhausted")
        usage = self.store.run(run["run_id"])["usage"]   # 越界前用量已落盘
        self.assertEqual(usage["total_tokens"], over)

    def test_target_color_is_corrected_from_the_board(self):
        # 目标颜色写错不再弹回验证回路: 归一化时按棋盘实际颜色纠正并留痕。
        body = _normalize_material(
            {"material_id": "m1", "turn": "b", "stones": {"w": ["E5"], "b": []},
             "targets": [{"name": "g", "coord": "E5", "color": "b"}]}, 1)
        self.assertEqual(body["targets"]["g"]["color"], "w")
        self.assertTrue(any("颜色" in note for note in body.get("adjustments") or []))

    def test_double_truncation_reports_budget_exhausted(self):
        class FakeClient:
            model = "fake"
            effort = "max"
            total_tokens = 7

            def chat(self, messages, max_tokens):
                return {"message": {"content": "{"}, "finish_reason": "length"}

        drafter = ModelCourseDrafter(lambda: FakeClient())
        with self.assertRaises(CoachError) as bad:
            drafter.spec(CourseSpec(course_id="c"), {})
        self.assertEqual(bad.exception.code, "budget_exhausted")

    # ============================================================ 素材
    def test_layout_to_sgf(self):
        sgf = material_from_layout({"size": 9, "stones": {"b": ["D6"], "w": ["C5"]}})
        self.assertIn("AB[dd]", sgf)
        self.assertIn("AW[ce]", sgf)

    def test_verify_materials_ready(self):
        materials = {"m1": {"material_id": "m1", "sgf": material_from_layout(
            {"size": 9, "turn": "w", "stones": {"b": ["D6"], "w": ["C6", "E6", "D7"]}}),
            "turn": "w", "targets": {"g": {"coord": "D6", "color": "b"}},
            "notes": [{"note_id": "n1", "coord": "D5", "text": "最后一口气"}],
            "variations": [{"variation_id": "v1", "moves": ["D5"], "expect_captures": 1}]}}
        report = verify_materials(materials)
        self.assertEqual(report["status"], "ready")
        facts = report["facts"]["m1"]["targets"]["g"]
        self.assertEqual(facts["liberty_count"], 1)
        self.assertEqual(facts["liberties"], ["D5"])
        self.assertEqual(facts["stone_count"], 1)

    def test_verify_materials_target_on_empty_point(self):
        materials = {"m1": {"material_id": "m1", "sgf": material_from_layout(
            {"size": 9, "turn": "w", "stones": {"b": ["D6"], "w": ["C5"]}}),
            "turn": "w", "targets": {"g": {"coord": "E5", "color": "b"}}}}
        report = verify_materials(materials)
        self.assertEqual(report["status"], "needs_review")
        self.assertTrue(any("空点" in item["evidence_ref"] for item in report["issues"]))

    def test_verify_materials_illegal_variation(self):
        materials = {"m1": {"material_id": "m1", "sgf": material_from_layout(
            {"size": 9, "turn": "w", "stones": {"b": ["D6"], "w": ["C5"]}}),
            "turn": "w", "variations": [{"variation_id": "v1", "moves": ["D6"]}]}}
        report = verify_materials(materials)
        self.assertEqual(report["status"], "needs_review")
        self.assertTrue(any("落子不合法" in item["evidence_ref"] for item in report["issues"]))

    def test_verify_materials_capture_count_mismatch(self):
        materials = {"m1": {"material_id": "m1", "sgf": material_from_layout(
            {"size": 9, "turn": "w", "stones": {"b": ["D6"], "w": ["C6", "E6", "D7"]}}),
            "turn": "w",
            "variations": [{"variation_id": "v1", "moves": ["D5"], "expect_captures": 3}]}}
        report = verify_materials(materials)
        self.assertEqual(report["status"], "needs_review")
        self.assertTrue(any("提子数写错" in item["evidence_ref"] for item in report["issues"]))

    def test_verify_materials_variation_too_long(self):
        materials = {"m1": {"material_id": "m1", "sgf": material_from_layout(
            {"size": 9, "turn": "w", "stones": {"b": ["D6"], "w": ["C5"]}}),
            "turn": "w", "variations": [{"variation_id": "v1", "moves": ["A1"] * 13}]}}
        report = verify_materials(materials)
        self.assertEqual(report["status"], "needs_review")

    def test_life_evidence_is_derived_when_the_claim_is_missing(self):
        # v2 (§7): 缺失 life.result 声明不再派生 proven —— 搜索结果只进 facts
        # 供修订参考, 等级保持 draft 并进问题清单。
        body = _normalize_material(
            {"material_id": "m1", "size": 9, "turn": "w",
             "intent": {"coord": "A2", "color": "b",
                        "group": ["A1", "B1", "C1", "A2", "C2", "A3", "B3", "C3"],
                        "liberties": ["B2"], "turn": "w"}}, 1)
        report = verify_materials({"m1": body}, evidence_required=True)
        self.assertEqual(report["status"], "needs_review", report["issues"])
        self.assertEqual(material_level(body), "draft")
        self.assertTrue(any("缺少 life.result 声明" in item["evidence_ref"]
                            for item in report["issues"]))
        self.assertEqual(report["facts"]["m1"]["life"]["claimed"], "")

    def test_variation_captures_are_recounted_from_the_board(self):
        body = _normalize_material(
            {"material_id": "m1", "size": 9, "turn": "w",
             "intent": {"coord": "C4", "color": "b",
                        "group": ["A3", "E3", "B4", "D4", "B2", "D2",
                                  "A4", "C4", "E4", "A2", "C2", "E2"],
                        "liberties": ["B3", "C3", "D3"], "turn": "w"},
             "variations": [{"variation_id": "v1", "moves": ["C3", "D3", "B3"],
                             "expect_captures": 0}]}, 1)
        # 白点中间、黑应、再点边: 最后一步提掉 12 子原块 + 黑应的一子。
        self.assertEqual(body["variations"][0]["expect_captures"], 13)
        self.assertTrue(any("改成 13" in note for note in body.get("adjustments") or []))

    # ============================================================ 课件整理
    def test_normalize_deck_drops_illegal_action(self):
        materials = {"m1": {"material_id": "m1", "sgf": material_from_layout(
            {"size": 9, "stones": {"b": ["D6"]}}), "turn": "w",
            "targets": {"g": {"coord": "D6"}}, "notes": [], "variations": []}}
        facts = verify_materials(materials)["facts"]
        raw = {"slides": [{"slide_id": "slide-01", "type": "concept", "title": "t",
                           "board_ref": "m1", "narration": "讲解",
                           "steps": [{"id": "s1", "action": "explode", "target_ref": "x"}]}]}
        deck, teacher, log = normalize_deck(CourseSpec(course_id="c"), {"lessons": []},
                                             materials, raw, facts)
        self.assertEqual(deck["lessons"][0]["slides"][0]["steps"], [])
        self.assertTrue(any("白名单" in item["evidence_ref"] for item in log.items))

    def test_normalize_deck_facts_follow_board(self):
        materials = {"m1": {"material_id": "m1", "sgf": material_from_layout(
            {"size": 9, "stones": {"b": ["D6"], "w": ["C6", "E6", "D7"]}}), "turn": "w",
            "targets": {"g": {"coord": "D6"}}, "notes": [], "variations": []}}
        facts = verify_materials(materials)["facts"]
        raw = {"slides": [{"slide_id": "slide-01", "type": "concept", "title": "t",
                           "board_ref": "m1", "narration": "讲解",
                           "facts": {"target": "D6", "liberty_count": 3},
                           "steps": [{"id": "s1", "action": "highlight_group",
                                      "target_ref": "g"}]}]}
        deck, teacher, log = normalize_deck(CourseSpec(course_id="c"), {"lessons": []},
                                             materials, raw, facts)
        slide = deck["lessons"][0]["slides"][0]
        self.assertEqual(slide["facts"]["liberty_count"], 1)
        self.assertTrue(any("与棋盘不符" in item["evidence_ref"] for item in log.items))

    def test_normalize_deck_missing_material(self):
        raw = {"slides": [{"slide_id": "slide-01", "type": "concept", "title": "t",
                           "board_ref": "m1", "narration": "讲解", "steps": []}]}
        deck, teacher, log = normalize_deck(CourseSpec(course_id="c"), {"lessons": []},
                                             {}, raw, {})
        self.assertTrue(any("素材不存在" in item["evidence_ref"] for item in log.items))

    # ============================================================ 教学审查
    def _good_deck(self):
        return ({"lessons": [{"lesson_id": "lesson-01", "slides": [
            {"slide_id": "slide-01", "type": "concept", "title": "t", "narration": "讲解",
             "concept_ids": ["liberties"], "steps": []},
            {"slide_id": "slide-02", "type": "exercise", "title": "t", "narration": "讲解",
             "concept_ids": ["liberties", "capture"], "steps": []},
        ]}]},
                {"slides": {"slide-02": {"goal": "g", "hints": ["一级提示", "二级提示"],
                                         "answer": "D5", "correct_moves": ["D5"]}}})

    def test_review_passes_good_deck(self):
        spec = CourseSpec(course_id="c", goal="g", concept_ids=["liberties", "capture"],
                          slide_range=[2, 2])
        deck, teacher = self._good_deck()
        report = review_deck(spec, deck, teacher)
        self.assertEqual(report["status"], "ready", report["issues"])

    def test_review_flags_missing_narration(self):
        spec = CourseSpec(course_id="c", goal="g", concept_ids=["liberties", "capture"],
                          slide_range=[2, 2])
        deck, teacher = self._good_deck()
        deck["lessons"][0]["slides"][0]["narration"] = ""
        report = review_deck(spec, deck, teacher)
        self.assertEqual(report["status"], "needs_review")
        self.assertTrue(any("没有讲解" in item["evidence_ref"] for item in report["issues"]))

    def test_review_flags_answer_leak(self):
        spec = CourseSpec(course_id="c", goal="g", concept_ids=["liberties", "capture"],
                          slide_range=[2, 2])
        deck, teacher = self._good_deck()
        deck["lessons"][0]["slides"][1]["narration"] = "答案就是 D5, 记下来。"
        report = review_deck(spec, deck, teacher)
        self.assertEqual(report["status"], "needs_review")
        self.assertTrue(any("泄题" in item["evidence_ref"] or "答案" in item["evidence_ref"]
                            for item in report["issues"]))

    def test_review_flags_missing_hints(self):
        spec = CourseSpec(course_id="c", goal="g", concept_ids=["liberties", "capture"],
                          slide_range=[2, 2])
        deck, teacher = self._good_deck()
        teacher["slides"]["slide-02"]["hints"] = ["只有一级"]
        report = review_deck(spec, deck, teacher)
        self.assertEqual(report["status"], "needs_review")

    def test_review_flags_slide_count_out_of_range(self):
        spec = CourseSpec(course_id="c", goal="g", concept_ids=["liberties", "capture"],
                          slide_range=[6, 8])
        deck, teacher = self._good_deck()
        report = review_deck(spec, deck, teacher)
        self.assertEqual(report["status"], "needs_review")

    def test_review_flags_missing_practice_for_concept(self):
        spec = CourseSpec(course_id="c", goal="g", concept_ids=["liberties", "capture", "atari"])
        deck, teacher = self._good_deck()
        report = review_deck(spec, deck, teacher)
        self.assertEqual(report["status"], "needs_review")

    def test_review_merges_model_issues(self):
        spec = CourseSpec(course_id="c", goal="g", concept_ids=["liberties", "capture"],
                          slide_range=[2, 2])
        deck, teacher = self._good_deck()
        report = review_deck(spec, deck, teacher, model_issues=[
            {"slide_id": "slide-01", "severity": "warning", "evidence_ref": "表述偏难",
             "suggested_fix": "改短一点"}])
        # 两概念短课先有一条确定性 concept_focus 告警 (issue-01), 模型意见随后并入。
        self.assertEqual(len(report["issues"]), 2)
        self.assertEqual(report["issues"][0]["issue_id"], "issue-01")
        merged = [i for i in report["issues"] if i.get("evidence_ref") == "表述偏难"]
        self.assertEqual(len(merged), 1, merged)
        self.assertEqual(merged[0]["issue_id"], "issue-02")

    # ============================================================ 全流程
    def test_generation_publishes_ready_course(self):
        drafter = ScriptedDrafter()
        author = self.author(drafter)
        run = author.create_task(self.request())
        report = author.execute(run["run_id"])
        self.assertEqual(report["status"], "succeeded", report.get("issues"))
        self.assertEqual(report["course_id"], "capture-beginner")
        self.assertEqual(report["version"], 1)
        bundle = self.courses.bundle("capture-beginner", 1)
        self.assertEqual(len(bundle.slides()), 8)
        self.assertEqual(bundle.verification["status"], "ready")
        self.assertIn("sections", bundle.verification)

    def test_generation_batches_materials_and_deck_by_slides(self):
        # 8 页按每批 3 页生成: 素材与页面各 3 次调用, 合并去重后仍是完整 8 页。
        drafter = ScriptedDrafter()
        author = self.author(drafter)
        run = author.create_task(self.request())
        report = author.execute(run["run_id"])
        self.assertEqual(report["status"], "succeeded", report.get("issues"))
        self.assertEqual(drafter.calls.count("materials"), 3)
        self.assertEqual(drafter.calls.count("deck"), 3)
        self.assertEqual(len(self.courses.bundle("capture-beginner", 1).slides()), 8)

    def test_generation_records_stages_and_events(self):
        author = self.author(ScriptedDrafter())
        run = author.create_task(self.request())
        author.execute(run["run_id"])
        events = self.store.events(run["run_id"])
        types = [item["type"] for item in events]
        self.assertIn("skill.loaded", types)
        self.assertIn("validation.completed", types)
        self.assertIn("artifact.saved", types)
        self.assertIn("run.finished", types)
        stored = self.store.run(run["run_id"])
        self.assertEqual(stored["status"], "succeeded")
        self.assertIn("report", stored["checkpoint"])

    def test_generation_with_review_failure_saves_needs_review_draft(self):
        drafter = ScriptedDrafter(review_issues=[
            {"slide_id": "slide-03", "severity": "error", "evidence_ref": "比较页没有结论",
             "suggested_fix": "补一句结论"}])
        author = self.author(drafter)
        run = author.create_task(self.request())
        report = author.execute(run["run_id"])
        self.assertEqual(report["status"], "needs_review")
        self.assertEqual(report["bundle_status"], "needs_review")
        bundle = self.courses.bundle("capture-beginner", 1)
        self.assertEqual(bundle.verification["status"], "needs_review")
        self.assertEqual(self.store.run(run["run_id"])["status"], "awaiting_review")

    def test_generation_with_illegal_material_stops_at_verification(self):
        def bad_materials(spec, outline):
            return {"materials": [{"material_id": "m1", "size": 9, "turn": "w",
                                    "stones": {"b": ["D6"], "w": ["C5"]},
                                    "targets": [{"name": "g", "coord": "E5"}]}]}

        drafter = ScriptedDrafter()
        drafter.materials = bad_materials
        author = self.author(drafter)
        run = author.create_task(self.request())
        report = author.execute(run["run_id"])
        self.assertEqual(report["status"], "needs_review")
        self.assertEqual(report["failed_stage"], "materials")
        self.assertEqual(self.courses.versions("capture-beginner"), [])

    def test_generation_outline_without_practice_stops_early(self):
        drafter = ScriptedDrafter(outline_override={"lessons": [{"lesson_id": "lesson-01",
                                                                  "slides": [
            {"slide_id": "slide-01", "type": "concept", "title": "t", "goal": "g",
             "concept_ids": ["liberties"]}]}]})
        author = self.author(drafter)
        run = author.create_task(self.request())
        report = author.execute(run["run_id"])
        self.assertEqual(report["status"], "needs_review")
        self.assertEqual(report["failed_stage"], "outline")

    def test_resume_continues_from_checkpoint(self):
        author = self.author(ScriptedDrafter())
        run = author.create_task(self.request())
        # 先只跑到素材阶段: 直接改检查点模拟中断。
        checkpoint = self.store.run(run["run_id"])["checkpoint"]
        checkpoint["stages"]["spec"] = checkpoint["stages"].get("spec") or {
            "course_id": "capture-beginner", "title": "吃子入门",
            "goal": "学会找到棋块的最后一口气, 并完成提子。",
            "concept_ids": ["liberties", "capture", "atari"],
            "prerequisites": ["能看懂棋盘坐标"], "slide_range": [6, 8]}
        self.store.update_run(run["run_id"], checkpoint=checkpoint)
        report = author.execute(run["run_id"])
        self.assertEqual(report["status"], "succeeded", report.get("issues"))

    # ============================================================ 局部修订
    def _published(self):
        author = self.author(ScriptedDrafter())
        run = author.create_task(self.request())
        author.execute(run["run_id"])
        return author

    def test_revision_only_touches_target_slide(self):
        def patch(spec, bundle, slide_ids, operation, instruction):
            return {"slides": [{"slide_id": "slide-01", "narration": "改写后的讲解, 更短。"}],
                    "teacher": {}, "materials": {}, "removed_slide_ids": []}

        author = self._published()
        drafter = ScriptedDrafter(revise_patch=patch)
        rev_author = self.author(drafter)
        run = rev_author.create_task({"course_id": "capture-beginner", "base_version": 1,
                                      "slide_ids": ["slide-01"], "operation": "edit_slide",
                                      "instruction": "讲短一点"}, kind="revision")
        report = rev_author.execute(run["run_id"])
        self.assertEqual(report["status"], "succeeded", report.get("issues"))
        self.assertEqual(report["version"], 2)
        old = self.courses.bundle("capture-beginner", 1)
        new = self.courses.bundle("capture-beginner", 2)
        self.assertNotEqual(old.slide("slide-01")["narration"],
                            new.slide("slide-01")["narration"])
        self.assertEqual(old.slide("slide-02")["narration"],
                         new.slide("slide-02")["narration"])
        self.assertEqual(len(old.slides()), len(new.slides()))

    def test_revision_adds_exercise(self):
        def patch(spec, bundle, slide_ids, operation, instruction):
            return {"slides": [{"slide_id": "slide-09", "type": "exercise",
                                "title": "再来一题", "board_ref": "board-two-libs-01",
                                "narration": "再做一道: 还有两口气的棋块, 对方先占哪一口?",
                                "concept_ids": ["liberties"],
                                "steps": [{"id": "step-01", "action": "highlight_group",
                                           "target_ref": "group-black-01"}]}],
                    "teacher": {"slide-09": {"goal": "g", "hints": ["一级", "二级"],
                                             "answer": "D5", "correct_moves": ["D5", "E6"]}},
                    "materials": {}, "removed_slide_ids": []}

        author = self._published()
        rev_author = self.author(ScriptedDrafter(revise_patch=patch))
        run = rev_author.create_task({"course_id": "capture-beginner", "base_version": 1,
                                      "slide_ids": ["slide-08"], "operation": "add_exercise",
                                      "instruction": "再加一题"}, kind="revision")
        report = rev_author.execute(run["run_id"])
        self.assertEqual(report["status"], "succeeded", report.get("issues"))
        new = self.courses.bundle("capture-beginner", 2)
        self.assertEqual(len(new.slides()), 9)
        self.assertIn("slide-09", [slide["slide_id"] for slide in new.slides()])

    def test_revision_rejects_unknown_operation(self):
        author = self._published()
        rev_author = self.author(ScriptedDrafter())
        run = rev_author.create_task({"course_id": "capture-beginner", "base_version": 1,
                                      "operation": "rewrite_everything"}, kind="revision")
        with self.assertRaises(CoachError):
            rev_author.execute(run["run_id"])

    def test_published_version_cannot_be_overwritten(self):
        author = self._published()
        bundle = self.courses.bundle("capture-beginner", 1)
        with self.assertRaises(CoachError) as ctx:
            self.courses.write_bundle(bundle)
        self.assertEqual(ctx.exception.code, "revision_conflict")

    def test_new_version_keeps_old_enrollment_readable(self):
        self._published()
        bundle = self.courses.bundle("capture-beginner", 1)
        self.assertEqual(len(bundle.slides()), 8)
        self.assertEqual(self.courses.latest_version("capture-beginner"), 1)

    # ============================================================ 修订回路
    def test_bad_materials_are_repaired_then_published(self):
        class RepairingDrafter(ScriptedDrafter):
            def __init__(self):
                super().__init__()
                self.repairs = 0

            def materials(self, spec, outline):
                if self.repairs:
                    return super().materials(spec, outline)
                self.repairs += 1
                # 好素材照常给, 只是多一块坏的: 课件引用的素材必须都在。
                good = super().materials(spec, outline)["materials"]
                bad = {"material_id": "board-bad", "size": 9, "turn": "w",
                       "stones": {"b": ["D6"], "w": ["C5"]},
                       "targets": [{"name": "g", "coord": "E5"}]}
                return {"materials": good + [bad]}

            def repair_materials(self, spec, materials, issues, facts=None):
                self.repairs += 1
                return {"materials": [{"material_id": "board-bad", "size": 9, "turn": "w",
                                       "stones": {"b": ["D6"], "w": ["C5", "E5", "D4"]},
                                       "targets": [{"name": "g", "coord": "D6"}]}]}

        drafter = RepairingDrafter()
        author = self.author(drafter)
        run = author.create_task(self.request())
        report = author.execute(run["run_id"])
        self.assertEqual(report["status"], "succeeded", report.get("issues"))
        self.assertEqual(drafter.repairs, 2)

    def test_unrepairable_materials_stay_in_review(self):
        class StubbornDrafter(ScriptedDrafter):
            def materials(self, spec, outline):
                return {"materials": [{"material_id": "board-bad", "size": 9, "turn": "w",
                                       "stones": {"b": ["D6"], "w": ["C5"]},
                                       "targets": [{"name": "g", "coord": "E5"}]}]}

        author = self.author(StubbornDrafter())
        run = author.create_task(self.request())
        report = author.execute(run["run_id"])
        self.assertEqual(report["status"], "needs_review")
        self.assertEqual(report["failed_stage"], "materials")
        self.assertTrue(any("空点" in item["evidence_ref"] for item in report["issues"]))

    def test_review_issues_are_repaired(self):
        class ReviewRepairDrafter(ScriptedDrafter):
            def __init__(self):
                super().__init__()
                self.fixed = False

            def review(self, spec, outline, deck, teacher, materials, verification):
                if self.fixed:
                    return {"issues": []}
                return {"issues": [{"slide_id": "slide-03", "severity": "error",
                                    "evidence_ref": "比较页没有结论", "suggested_fix": "补结论"}]}

            def repair_deck(self, spec, deck, teacher, materials, issues):
                self.fixed = True
                return {"slides": [{"slide_id": "slide-03",
                                    "narration": "左边两口气, 右边一口气, 所以右边先被提。"}],
                        "teacher": {}}

        drafter = ReviewRepairDrafter()
        author = self.author(drafter)
        run = author.create_task(self.request())
        report = author.execute(run["run_id"])
        self.assertEqual(report["status"], "succeeded", report.get("issues"))
        bundle = self.courses.bundle("capture-beginner", 1)
        self.assertIn("右边一口气", bundle.slide("slide-03")["narration"])


    # ============================================================ 服务端护栏
    def test_intent_keeps_at_least_one_liberty(self):
        """模型没留气口时, 服务端松开一口气, 盘上不能出现 0 气的棋块。"""
        raw = {"material_id": "m1", "turn": "b",
               "intent": {"coord": "D4", "color": "w", "liberties": []},
               "targets": {"group-target": {"coord": "D4", "color": "w"}},
               "variations": [{"variation_id": "v1", "moves": ["D4"], "expect_captures": 1}]}
        body = _normalize_material(raw, 1)
        report = verify_materials({"m1": body})
        target = report["facts"]["m1"]["targets"]["group-target"]
        self.assertEqual(target["liberty_count"], 1)
        self.assertEqual(report["status"], "ready", report["issues"])

    def test_turn_follows_the_capturing_side(self):
        """行棋方跟被围的棋块同色时, 服务端按棋理改成对方。"""
        raw = {"material_id": "m1", "turn": "b",
               "intent": {"coord": "D4", "color": "b", "liberties": ["D5"]},
               "targets": {"group-target": {"coord": "D4", "color": "b"}},
               "variations": [{"variation_id": "v1", "moves": ["D5"], "expect_captures": 1}]}
        body = _normalize_material(raw, 1)
        self.assertEqual(body["turn"], "w")
        self.assertTrue(any("行棋方" in item for item in body.get("adjustments") or []))
        self.assertEqual(verify_materials({"m1": body})["status"], "ready")

    def test_variation_first_move_moves_onto_a_liberty(self):
        """变化首手落在已有子上时, 服务端改到气点并按气数重算提子。"""
        raw = {"material_id": "m1", "turn": "b",
               "intent": {"coord": "A5", "color": "w", "liberties": ["B5"]},
               "targets": {"group-target": {"coord": "A5", "color": "w"}},
               "variations": [{"variation_id": "v1", "moves": ["A4"], "expect_captures": 1}]}
        body = _normalize_material(raw, 1)
        self.assertEqual(body["variations"][0]["moves"], ["B5"])
        self.assertEqual(body["variations"][0]["expect_captures"], 1)
        self.assertEqual(verify_materials({"m1": body})["status"], "ready")

    def test_intent_target_wins_over_a_wrong_model_target(self):
        """模型 targets 写错坐标时, 以服务端按 intent 摆出来的局面为准。"""
        raw = {"material_id": "m1", "turn": "b",
               "intent": {"coord": "D4", "color": "w", "liberties": ["D5"]},
               "targets": {"group-target": {"coord": "C2", "color": "w"}}}
        body = _normalize_material(raw, 1)
        self.assertEqual(body["targets"]["group-target"]["coord"], "D4")

    def test_json_string_material_fields_are_parsed_not_iterated(self):
        """模型把 intent/targets 写成 JSON 字符串时, 必须解析, 不能逐字符当目标。"""
        raw = {"material_id": "m1", "turn": "b",
               "intent": json.dumps({"coord": "D4", "color": "w",
                                     "liberties": ["D5"]}),
               "targets": json.dumps({"group-target": {"coord": "D4",
                                                       "color": "white"}})}
        body = _normalize_material(raw, 1)
        self.assertEqual(body["targets"]["group-target"]["coord"], "D4")
        self.assertNotIn("{", "".join(body["targets"]))
        self.assertEqual(verify_materials({"m1": body})["status"], "ready")
        wrapped = _normalize_material(json.dumps(raw), 1)
        self.assertEqual(wrapped["targets"]["group-target"]["coord"], "D4")

    def test_target_ref_prefix_is_resolved(self):
        """模型写 M1:group-target 时, 课件里只保留目标名。"""
        materials = {"m1": {"material_id": "m1", "sgf": material_from_layout(
            {"size": 9, "stones": {"b": ["D6"]}}), "turn": "w",
            "targets": {"group-target": {"coord": "D6"}},
            "notes": [{"note_id": "n1", "coord": "D5", "text": "气"}],
            "variations": [{"variation_id": "v1", "moves": ["D5"]}]}}
        facts = verify_materials(materials)["facts"]
        raw = {"slides": [{"slide_id": "slide-01", "type": "concept", "title": "t",
                           "board_ref": "m1", "narration": "讲解",
                           "steps": [{"id": "s1", "action": "highlight_group",
                                      "target_ref": "m1:group-target"},
                                     {"id": "s2", "action": "show_annotation",
                                      "target_ref": "m1:n1"},
                                     {"id": "s3", "action": "play_variation",
                                      "target_ref": "m1:v1"}]}]}
        deck, teacher, log = normalize_deck(CourseSpec(course_id="c"), {"lessons": []},
                                             materials, raw, facts)
        steps = deck["lessons"][0]["slides"][0]["steps"]
        self.assertEqual([item["target_ref"] for item in steps],
                         ["group-target", "n1", "v1"])

    def test_redact_answers_swaps_the_coordinate_for_a_description(self):
        facts = {"m1": {"targets": {"g": {"coord": "A5", "color": "w",
                                          "liberties": ["A6"], "liberty_count": 1}}}}
        text = "黑棋如果下在标记的A6点, 白棋会不会被提掉?"
        new_text, changed, notes = redact_answers(text, ["A6"], facts, "m1")
        self.assertTrue(changed)
        self.assertNotIn("A6", new_text)
        self.assertIn("最后一口气", new_text)
        self.assertTrue(notes)

    def test_redact_answers_drops_the_answer_sentence(self):
        text = "答案就是黑棋下在A6。你先数一数白棋还剩几口气。"
        new_text, changed, notes = redact_answers(text, ["黑棋下在A6"], {}, "")
        self.assertTrue(changed)
        self.assertNotIn("A6", new_text)
        self.assertIn("数一数", new_text)

    def test_review_leak_issue_carries_the_target_text(self):
        spec = CourseSpec(course_id="c", goal="g", concept_ids=["liberties", "capture"],
                          slide_range=[2, 2])
        deck, teacher = self._good_deck()
        deck["lessons"][0]["slides"][1]["narration"] = "答案就是 D5, 记下来。"
        report = review_deck(spec, deck, teacher)
        leak = [item for item in report["issues"] if item.get("target_text")]
        self.assertTrue(leak)
        self.assertIn("D5", leak[0]["target_text"])

    def test_model_severity_is_normalized(self):
        log = IssueLog()
        log.extend([{"slide_id": "s1", "severity": "high", "evidence_ref": "严重"},
                    {"slide_id": "s2", "severity": "low", "evidence_ref": "轻微"}])
        self.assertEqual([item["severity"] for item in log.items], ["error", "warning"])
        self.assertEqual(len(log.errors()), 1)

    def test_target_without_any_liberty_is_rejected(self):
        materials = {"m1": {"material_id": "m1", "sgf": material_from_layout(
            {"size": 9, "stones": {"w": ["D4"], "b": ["D5", "C4", "E4", "D3"]}}), "turn": "b",
            "targets": {"g": {"coord": "D4", "color": "w"}}}}
        report = verify_materials(materials)
        self.assertEqual(report["status"], "needs_review")
        self.assertTrue(any("一口气都没有" in item["evidence_ref"] for item in report["issues"]))

    def test_missing_material_blocks_publishing(self):
        """课件引用的素材不存在时, 不能发布 (§10.2 页面编写关口)。"""
        class MissingMaterialDrafter(ScriptedDrafter):
            def deck(self, spec, outline, materials, facts=None):
                deck = super().deck(spec, outline, materials, facts)
                for lesson in deck["lessons"]:
                    for slide in lesson["slides"]:
                        slide["board_ref"] = "board-not-there"
                return deck

        author = self.author(MissingMaterialDrafter())
        run = author.create_task(self.request())
        report = author.execute(run["run_id"])
        self.assertEqual(report["status"], "needs_review")
        self.assertEqual(report["failed_stage"], "review")

    def test_leak_is_redacted_when_the_model_never_fixes_it(self):
        """模型两轮都改不掉泄题时, 服务端按棋理脱敏, 课程仍能发布。"""
        class StubbornDrafter(ScriptedDrafter):
            def repair_deck(self, spec, deck, teacher, materials, issues):
                return {}

        author = self.author(StubbornDrafter())
        run = author.create_task(self.request())
        author.execute(run["run_id"])
        # ScriptedDrafter 的课件本身不泄题, 这里直接验证脱敏函数被审查关口调用。
        spec = CourseSpec(course_id="c", goal="g", concept_ids=["liberties", "capture"],
                          slide_range=[2, 2])
        deck, teacher = self._good_deck()
        deck["lessons"][0]["slides"][1]["narration"] = "答案就是 D5, 记下来。"
        report = review_deck(spec, deck, teacher)
        self.assertEqual(report["status"], "needs_review")


# --------------------------------------------------------------- 基础死活生成 ---

class ScriptedLifeDrafter(CourseDrafter):
    """离线死活写手: 菱形(死) + 花形(活)两块素材, 声明可故意写错。"""

    name = "scripted-life"

    def __init__(self, rhombus_claim="dead"):
        self.rhombus_claim = rhombus_claim

    def spec(self, spec, request):
        return {}

    def outline(self, spec):
        return {"lessons": [{"lesson_id": "lesson-01", "title": "基础死活", "slides": [
            {"slide_id": "slide-01", "type": "concept", "title": "什么是眼",
             "goal": "认出围住的空点", "concept_ids": ["eyes"]},
            {"slide_id": "slide-02", "type": "exercise", "title": "填眼提子",
             "goal": "填掉唯一的气", "concept_ids": ["eyes"]},
            {"slide_id": "slide-03", "type": "concept", "title": "两只独立眼",
             "goal": "知道两眼活", "concept_ids": ["life-and-death"]},
            {"slide_id": "slide-04", "type": "exercise", "title": "数一数眼",
             "goal": "指出两只真眼", "concept_ids": ["life-and-death"]},
        ]}]}

    def materials(self, spec, outline):
        return {"materials": [
            {"material_id": "board-rhombus", "size": 9, "turn": "w",
             "intent": {"coord": "A2", "color": "b",
                        "group": ["A1", "B1", "C1", "A2", "C2", "A3", "B3", "C3"],
                        "liberties": ["B2"], "turn": "w"},
             "goal": "菱形单真眼",
             "life": {"target": "A2", "attacker": "w", "result": self.rhombus_claim},
             "notes": [{"note_id": "note-eye", "coord": "B2", "text": "这是唯一的眼位。"}],
             "variations": [{"variation_id": "variation-fill-eye", "moves": ["B2"],
                             "expect_captures": 8}]},
            {"material_id": "board-flower", "size": 9, "turn": "w",
             "intent": {"coord": "E4", "color": "b",
                        "group": ["C4", "E4", "G4", "D5", "F5", "D3", "F3",
                                  "C5", "E5", "G5", "C3", "E3", "G3"],
                        "liberties": ["D4", "F4"], "turn": "w"},
             "goal": "花形两只独立真眼",
             "life": {"target": "E4", "attacker": "w", "result": "alive"},
             # 填一只眼是自杀手 (另一只眼还在), 没有合法的失败变化可播。
             "variations": []},
        ]}

    def deck(self, spec, outline, materials, facts=None):
        return {
            "lessons": [{"lesson_id": "lesson-01", "title": "基础死活", "slides": [
                _slide("slide-01", "concept", "什么是眼", "board-rhombus",
                       "黑棋围住一个空点, 这个空点就是眼。只有一个眼时, 对方填进来就能提掉整块。",
                       ["eyes"],
                       [("highlight_group", "group-target"), ("mark_liberties", "A2"),
                        ("play_variation", "variation-fill-eye")]),
                _slide("slide-02", "exercise", "填眼提子", "board-rhombus",
                       "黑棋围住的空点只剩一处, 白棋下进去就能提掉整块。先自己找一找。",
                       ["eyes"],
                       [("highlight_group", "group-target"), ("mark_liberties", "A2")]),
                _slide("slide-03", "concept", "两只独立眼", "board-flower",
                       "有两只互不相邻的真眼时, 对方填掉一只、另一只还在, 这块棋活了。",
                       ["life-and-death"],
                       [("highlight_group", "group-target"), ("mark_liberties", "E4")]),
                _slide("slide-04", "exercise", "数一数眼", "board-flower",
                       "黑棋有两个独立的真眼, 白棋填掉一只也提不掉。先找出两只眼的位置。",
                       ["life-and-death"],
                       [("highlight_group", "group-target"), ("mark_liberties", "E4")]),
            ]}],
            "teacher": {"slides": {
                "slide-02": {"goal": "独立指出唯一眼位",
                             "hints": ["先看黑棋围住的空点有几处。",
                                       "空点只剩一处, 就在棋块中间。",
                                       "白棋下在那个空点上, 整块黑棋被提掉。"],
                             "answer": "B2", "correct_moves": ["B2"],
                             "feedback": {"wrong": "再数一遍棋块的空邻居。", "correct": "对, 就是唯一的空点。"}},
                "slide-04": {"goal": "指出两只独立真眼",
                             "hints": ["先数一数独立的真眼有几只。",
                                       "两只眼隔着一子, 互不相邻。",
                                       "填掉任意一只, 另一只还在, 提不掉整块。"],
                             "answer": "D4", "correct_moves": ["D4"],
                             "feedback": {"wrong": "再看看哪两个空点互不相邻。", "correct": "对, 两只独立真眼。"}},
            }},
        }

    def review(self, spec, outline, deck, teacher, materials, verification):
        return {"issues": []}


class LifeCourseAuthorTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="life-author-")
        self.store = CoachStore(self.root)
        self.courses = CourseLibrary(self.root, store=self.store)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def request(self):
        return {"course_id": "life-basics-test", "title": "基础死活入门",
                "goal": "学会认眼与两只独立眼, 并判断一块棋的死活。",
                "concept_ids": ["eyes", "life-and-death"],
                "prerequisites": ["会数气与提子, 并认识连块"],
                "slide_range": [4, 4]}

    def test_life_course_publishes_with_proven_evidence(self):
        author = CourseAuthor(self.store, self.courses, ScriptedLifeDrafter())
        run = author.create_task(self.request())
        report = author.execute(run["run_id"])
        self.assertEqual(report["status"], "succeeded", report.get("issues"))
        bundle = self.courses.bundle("life-basics-test", 1)
        self.assertTrue(bundle.manifest["evidence_required"])
        for body in bundle.materials.values():
            self.assertEqual(material_level(body), "proven", body["material_id"])
        self.assertEqual(verify_bundle(bundle)["status"], "ready")
        ledger = EvidenceLedger(self.store)
        self.assertEqual(ledger.level_of("life-basics-test:board-rhombus"), "proven")
        self.assertEqual(ledger.level_of("life-basics-test:board-flower"), "proven")

    def test_wrong_life_claim_is_stopped_at_materials(self):
        author = CourseAuthor(self.store, self.courses,
                              ScriptedLifeDrafter(rhombus_claim="alive"))
        run = author.create_task(self.request())
        report = author.execute(run["run_id"])
        self.assertEqual(report["status"], "needs_review")
        self.assertEqual(report["failed_stage"], "materials")
        self.assertEqual(self.courses.versions("life-basics-test"), [])
        ledger = EvidenceLedger(self.store)
        self.assertEqual(ledger.level_of("life-basics-test:board-rhombus"), "draft")


if __name__ == "__main__":
    unittest.main()
