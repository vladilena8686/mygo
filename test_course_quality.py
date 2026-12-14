"""课程质量检查回归 (修复方案 B): 颜色坐标、重复考题、答案集、互动下限。

夹具全部用内存 SGF 构造, 不依赖本机题库与数据库。统一严格 (用户决策):
质量门不再区分宽松/严格, strict-gated 规则恒为 error 挡发布。
"""

import unittest

from llmboard.agent_tasks import (QUALITY_VALIDATOR_VERSION, contract_hash,
                                  receipt_contract_status)
from llmboard.course_author import CourseSpec, _position_fingerprint, review_deck
from llmboard.course_position import extract_position

# 黑 D6 一子被白 C6/E6/D7 围住, 只剩 D5 一气; 行棋方白。
SGF_ATARI = "(;FF[4]GM[1]SZ[9]AB[dd]AW[cd][ed][dc]PL[w])"
# 上局旋 180°: 黑 F4, 白 G4/E4/F3; 正解随之旋到 F5。
SGF_ATARI_ROT = "(;FF[4]GM[1]SZ[9]AB[ff]AW[gf][ef][fg]PL[w])"
# 另一块干净棋形: 黑 F4 被白 E4/G4/F5 围住, 只剩 F3 (与上局指纹不同)。
SGF_OTHER = "(;FF[4]GM[1]SZ[9]AB[ff]AW[ef][gf][fe]PL[w])"


def _material(sgf, correct="D5", variation_id="bank-main"):
    return {"sgf": sgf, "turn": "w",
            "targets": [{"name": "group-black-01", "coord": "D6", "color": "b"}],
            "variations": [{"variation_id": variation_id, "moves": [correct],
                            "expect_captures": 1}]}


def _slide(slide_id, kind, board_ref, narration="观察棋块的气, 再选择落点。",
           steps=None, concepts=("capture",)):
    return {"slide_id": slide_id, "type": kind, "title": slide_id,
            "board_ref": board_ref, "narration": narration,
            "concept_ids": list(concepts),
            "steps": steps if steps is not None
            else [{"id": "s1", "action": "highlight_group", "target_ref": "group-black-01"}]}


def _teacher(slide_id, correct="D5", first_hint="先数一数棋块还剩几口气。"):
    return {slide_id: {"goal": "独立完成", "hints": [first_hint, "只有一个空点可以下。"],
                       "answer": correct, "correct_moves": [correct],
                       "feedback": {"wrong": "再数一遍。", "correct": "对了。"}}}


def _deck(slides):
    return {"lessons": [{"lesson_id": "lesson-01", "slides": slides}]}


def _spec(count):
    return CourseSpec(course_id="q", goal="学会提子", concept_ids=["capture"],
                      slide_range=[count, count])


def _codes(report):
    return {(i.get("code"), i.get("severity")) for i in report["issues"]}


class TurnMatchTests(unittest.TestCase):
    def test_narration_color_mismatch_is_blocked(self):
        # 旧案例复现: 讲义说黑下 D5, 素材行棋方与变化第一手都是白。
        slides = [_slide("s1", "demonstration", "m1",
                         narration="黑棋下 D5, 当场提掉黑子。",
                         steps=[{"id": "s1", "action": "play_variation",
                                 "target_ref": "bank-main"}]),
                  _slide("s2", "exercise", "m2")]
        materials = {"m1": _material(SGF_ATARI), "m2": _material(SGF_OTHER, correct="F3")}
        teacher = {"slides": _teacher("s2", correct="F3")}
        report = review_deck(_spec(2), _deck(slides), teacher, materials)
        self.assertEqual(report["status"], "needs_review")
        self.assertIn(("turn_mismatch", "error"), _codes(report))

    def test_correct_color_claim_passes(self):
        slides = [_slide("s1", "demonstration", "m1",
                         narration="白棋下 D5, 当场提掉黑子。",
                         steps=[{"id": "s1", "action": "play_variation",
                                 "target_ref": "bank-main"}]),
                  _slide("s2", "exercise", "m2")]
        materials = {"m1": _material(SGF_ATARI), "m2": _material(SGF_OTHER, correct="F3")}
        teacher = {"slides": _teacher("s2", correct="F3")}
        report = review_deck(_spec(2), _deck(slides), teacher, materials)
        self.assertNotIn(("turn_mismatch", "error"), _codes(report))


class AssessmentDuplicateTests(unittest.TestCase):
    def _two_exercises(self, second_board, second_correct="D5"):
        slides = [_slide("s1", "exercise", "m1"), _slide("s2", "exercise", second_board)]
        teacher = {"slides": {**_teacher("s1"), **_teacher("s2", correct=second_correct)}}
        materials = {"m1": _material(SGF_ATARI), "m2": _material(SGF_OTHER, correct="F3")}
        if second_board == "m1":
            materials = {"m1": _material(SGF_ATARI)}
        elif second_board == "m-rot":
            materials["m-rot"] = _material(SGF_ATARI_ROT, correct="F5", variation_id="v1")
        return slides, teacher, materials

    def test_same_board_for_two_exercises_blocked(self):
        # 统一严格: 同素材两次作答无宽松模式, 默认即 error 且挡发布。
        slides, teacher, materials = self._two_exercises("m1")
        report = review_deck(_spec(2), _deck(slides), teacher, materials)
        self.assertEqual(report["status"], "needs_review")
        self.assertIn(("assessment_duplicate", "error"), _codes(report))

    def test_rotated_same_position_is_still_duplicate(self):
        slides, teacher, materials = self._two_exercises("m-rot", second_correct="F5")
        report = review_deck(_spec(2), _deck(slides), teacher, materials, strict=True)
        self.assertIn(("assessment_duplicate", "error"), _codes(report))

    def test_fingerprint_ignores_rotation_and_mirror(self):
        self.assertEqual(_position_fingerprint(_material(SGF_ATARI)),
                         _position_fingerprint(_material(SGF_ATARI_ROT)))
        self.assertNotEqual(_position_fingerprint(_material(SGF_ATARI)),
                            _position_fingerprint(_material(SGF_OTHER, correct="F3")))


class AnswerAndHintTests(unittest.TestCase):
    def test_first_hint_leaking_the_move_is_blocked(self):
        slides = [_slide("s1", "exercise", "m1")]
        teacher = {"slides": _teacher("s1", first_hint="直接下 D5 就能提子。")}
        report = review_deck(_spec(1), _deck(slides), teacher,
                             {"m1": _material(SGF_ATARI)})
        self.assertIn(("hint_leak", "error"), _codes(report))

    def test_terse_first_hint_without_move_passes(self):
        slides = [_slide("s1", "exercise", "m1")]
        teacher = {"slides": _teacher("s1")}
        report = review_deck(_spec(1), _deck(slides), teacher,
                             {"m1": _material(SGF_ATARI)})
        self.assertNotIn(("hint_leak", "error"), _codes(report))

    def test_self_authored_illegal_move_is_blocked(self):
        # E6 上已有白子: 教师答案落在已有棋子上必拦。
        slides = [_slide("s1", "exercise", "m1")]
        teacher = {"slides": _teacher("s1", correct="E6")}
        report = review_deck(_spec(1), _deck(slides), teacher,
                             {"m1": _material(SGF_ATARI, variation_id="v1")})
        self.assertIn(("answer_set_mismatch", "error"), _codes(report))

    def test_self_authored_move_must_capture_atari_target(self):
        # A1 是合法空点但提不掉单气目标 D6: 枚举解集后仍须拦截。
        slides = [_slide("s1", "exercise", "m1")]
        teacher = {"slides": _teacher("s1", correct="A1")}
        report = review_deck(_spec(1), _deck(slides), teacher,
                             {"m1": _material(SGF_ATARI, variation_id="v1")})
        self.assertIn(("answer_set_mismatch", "error"), _codes(report))

    def test_count_prediction_must_match_real_liberty_count(self):
        slides = [_slide("s1", "exercise", "m1")]
        entry = _teacher("s1")
        entry["s1"]["grading"] = {"correct_count": 2}
        report = review_deck(_spec(1), _deck(slides), {"slides": entry},
                             {"m1": _material(SGF_ATARI, variation_id="v1")})
        self.assertIn(("answer_set_mismatch", "error"), _codes(report))

    def test_bank_answer_must_include_bank_first_move(self):
        slides = [_slide("s1", "exercise", "m1")]
        teacher = {"slides": _teacher("s1", correct="E5")}
        report = review_deck(_spec(1), _deck(slides), teacher,
                             {"m1": _material(SGF_ATARI)})
        self.assertIn(("answer_set_mismatch", "error"), _codes(report))


class PrerequisiteChainTests(unittest.TestCase):
    def _iso(self):
        return {"sgf": "(;FF[4]GM[1]SZ[9]AB[dd]PL[b])", "turn": "b",
                "targets": [{"name": "group-black-01", "coord": "D6", "color": "b"}],
                "variations": []}

    def test_capture_before_liberties_is_blocked_in_strict(self):
        slides = [_slide("s1", "exercise", "m2")]
        teacher = {"slides": _teacher("s1", correct="F3")}
        materials = {"m2": _material(SGF_OTHER, correct="F3")}
        spec = CourseSpec(course_id="q", goal="g", concept_ids=["capture"],
                          slide_range=[1, 1])
        report = review_deck(spec, _deck(slides), teacher, materials, strict=True)
        self.assertIn(("prerequisite_missing", "error"), _codes(report))

    def test_taught_prerequisites_pass_in_order(self):
        two_steps = [{"id": "s1", "action": "highlight_group", "target_ref": "group-black-01"},
                     {"id": "s2", "action": "mark_liberties", "target_ref": "D5"}]
        slides = [_slide("s1", "concept", "iso", steps=two_steps, concepts=("liberties",)),
                  _slide("s2", "concept", "m1", steps=two_steps,
                         concepts=("liberties", "capture")),
                  _slide("s3", "exercise", "m2", steps=two_steps, concepts=("capture",))]
        teacher = {"slides": _teacher("s3", correct="F3")}
        materials = {"iso": self._iso(), "m1": _material(SGF_ATARI, variation_id="v1"),
                     "m2": _material(SGF_OTHER, correct="F3")}
        spec = CourseSpec(course_id="q", goal="g", concept_ids=["liberties", "capture"],
                          slide_range=[3, 3])
        report = review_deck(spec, _deck(slides), teacher, materials, strict=True)
        self.assertNotIn(("prerequisite_missing", "error"), _codes(report))

    def test_spec_prerequisites_satisfy_the_chain(self):
        slides = [_slide("s1", "exercise", "m2")]
        teacher = {"slides": _teacher("s1", correct="F3")}
        materials = {"m2": _material(SGF_OTHER, correct="F3")}
        spec = CourseSpec(course_id="q", goal="g", concept_ids=["capture"],
                          prerequisites=["liberties"], slide_range=[1, 1])
        report = review_deck(spec, _deck(slides), teacher, materials, strict=True)
        self.assertNotIn(("prerequisite_missing", "error"), _codes(report))


class SameShapeExerciseTests(unittest.TestCase):
    def _two_same_shape_exercises(self):
        slides = [_slide("s1", "exercise", "m1"), _slide("s2", "exercise", "m2")]
        teacher = {"slides": {**_teacher("s1"), **_teacher("s2", correct="F3")}}
        other = {"sgf": SGF_OTHER, "turn": "w",
                 "targets": [{"name": "group-black-01", "coord": "F4", "color": "b"}],
                 "variations": [{"variation_id": "v1", "moves": ["F3"],
                                 "expect_captures": 1}]}
        materials = {"m1": _material(SGF_ATARI, variation_id="v1"), "m2": other}
        return slides, teacher, materials

    def test_same_normalized_shape_blocked_by_default(self):
        # 中心与边上同为单子一气: 归一化同形, 对学习者就是同一道题换地方。
        slides, teacher, materials = self._two_same_shape_exercises()
        report = review_deck(_spec(2), _deck(slides), teacher, materials)
        self.assertEqual(report["status"], "needs_review")
        self.assertIn(("material_diversity", "error"), _codes(report))

    def test_same_normalized_shape_blocked_in_strict(self):
        slides, teacher, materials = self._two_same_shape_exercises()
        report = review_deck(_spec(2), _deck(slides), teacher, materials, strict=True)
        self.assertEqual(report["status"], "needs_review")
        self.assertIn(("material_diversity", "error"), _codes(report))


class InteractionMinimumTests(unittest.TestCase):
    def _deck_with_thin_concept(self):
        two_steps = [{"id": "s1", "action": "highlight_group", "target_ref": "group-black-01"},
                     {"id": "s2", "action": "mark_liberties", "target_ref": "group-black-01"}]
        slides = [_slide("s1", "concept", "m1"),          # 只有 1 步
                  _slide("s2", "exercise", "m2", steps=two_steps)]
        teacher = {"slides": _teacher("s2", correct="F3")}
        materials = {"m1": _material(SGF_ATARI), "m2": _material(SGF_OTHER, correct="F3")}
        return slides, teacher, materials

    def test_thin_concept_blocked_by_default(self):
        # 统一严格: 概念页只有一步互动默认即 error (旧宽松 warning 已取消)。
        slides, teacher, materials = self._deck_with_thin_concept()
        report = review_deck(_spec(2), _deck(slides), teacher, materials)
        self.assertEqual(report["status"], "needs_review")
        self.assertIn(("interaction_too_few", "error"), _codes(report))
        strict_report = review_deck(_spec(2), _deck(slides), teacher, materials, strict=True)
        self.assertEqual(strict_report["status"], "needs_review")
        self.assertIn(("interaction_too_few", "error"), _codes(strict_report))

    def test_boardless_concept_with_board_steps_is_flagged(self):
        # 复现截图问题: 概念页无 board_ref 却有 ask_question 步骤 -> 空棋盘孤点。
        # 服务端恒禁止 (非封面首页): 非 strict 也必须是 error。
        slides = [_slide("s0", "exercise", "m2"),
                  _slide("s1", "concept", ""),
                  _slide("s2", "exercise", "m2")]
        teacher = {"slides": {**_teacher("s0", correct="F3"), **_teacher("s2", correct="F3")}}
        materials = {"m2": _material(SGF_OTHER, correct="F3")}
        report = review_deck(_spec(3), _deck(slides), teacher, materials)
        self.assertIn(("missing_board", "error"), _codes(report))

    def test_boardless_text_concept_without_steps_is_allowed(self):
        slides = [_slide("s1", "concept", "", steps=[]),
                  _slide("s2", "exercise", "m2")]
        teacher = {"slides": _teacher("s2", correct="F3")}
        materials = {"m2": _material(SGF_OTHER, correct="F3")}
        report = review_deck(_spec(2), _deck(slides), teacher, materials, strict=True)
        self.assertNotIn(("missing_board", "error"), _codes(report))
        self.assertNotIn(("missing_board", "warning"), _codes(report))

    def test_first_liberty_concept_must_be_isolated_stone(self):
        # 截图复现: 讲气第一页就用被黑子围死的白子 (只剩1气), 跳过了孤子数四气。
        two_steps = [{"id": "s1", "action": "highlight_group", "target_ref": "group-black-01"},
                     {"id": "s2", "action": "mark_liberties", "target_ref": "D5"}]
        slides = [_slide("s1", "concept", "m1", steps=two_steps, concepts=("liberties",)),
                  _slide("s2", "exercise", "m2", steps=two_steps,
                         concepts=("liberties", "capture"))]
        teacher = {"slides": _teacher("s2", correct="F3")}
        materials = {"m1": _material(SGF_ATARI, variation_id="v1"),
                     "m2": _material(SGF_OTHER, correct="F3")}
        spec = CourseSpec(course_id="q", goal="g", concept_ids=["liberties", "capture"],
                          slide_range=[2, 2])
        report = review_deck(spec, _deck(slides), teacher, materials, strict=True)
        self.assertIn(("concept_sequence", "error"), _codes(report))

    def test_first_liberty_concept_with_isolated_stone_passes(self):
        iso = {"sgf": "(;FF[4]GM[1]SZ[9]AB[dd]PL[b])", "turn": "b",
               "targets": [{"name": "group-black-01", "coord": "D6", "color": "b"}],
               "variations": []}
        two_steps = [{"id": "s1", "action": "highlight_group", "target_ref": "group-black-01"},
                     {"id": "s2", "action": "mark_liberties", "target_ref": "D5"}]
        slides = [_slide("s1", "concept", "iso", steps=two_steps, concepts=("liberties",)),
                  _slide("s2", "exercise", "m2", steps=two_steps,
                         concepts=("liberties", "capture"))]
        teacher = {"slides": _teacher("s2", correct="F3")}
        materials = {"iso": iso, "m2": _material(SGF_OTHER, correct="F3")}
        spec = CourseSpec(course_id="q", goal="g", concept_ids=["liberties", "capture"],
                          slide_range=[2, 2])
        report = review_deck(spec, _deck(slides), teacher, materials, strict=True)
        self.assertNotIn(("concept_sequence", "error"), _codes(report))

    def test_liberty_progression_in_order_passes(self):
        # 六小步齐全: 中心孤子 → 边角孤子 → 连子并集 → 异色减气 → 一气 → 提子演示。
        def _mat(sgf, coord, color="b"):
            return {"sgf": sgf, "turn": "b" if color == "b" else "w",
                    "targets": [{"name": "group-black-01", "coord": coord, "color": color}],
                    "variations": []}

        two_steps = [{"id": "s1", "action": "highlight_group", "target_ref": "group-black-01"},
                     {"id": "s2", "action": "mark_liberties", "target_ref": "D5"}]
        demo_steps = [{"id": "s1", "action": "highlight_group", "target_ref": "group-black-01"},
                      {"id": "s2", "action": "play_variation", "target_ref": "v1"}]
        slides = [_slide("s1", "concept", "iso", steps=two_steps, concepts=("liberties",)),
                  _slide("s2", "concept", "edge", steps=two_steps, concepts=("liberties",)),
                  _slide("s3", "concept", "chain", steps=two_steps, concepts=("liberties",)),
                  _slide("s4", "concept", "opp", steps=two_steps, concepts=("liberties",)),
                  _slide("s5", "concept", "m1", steps=two_steps, concepts=("liberties",)),
                  _slide("s6", "demonstration", "m1", steps=demo_steps,
                         concepts=("liberties", "capture")),
                  _slide("s7", "exercise", "m2", steps=two_steps,
                         concepts=("liberties", "capture"))]
        teacher = {"slides": _teacher("s7", correct="F3")}
        materials = {
            "iso": _mat("(;FF[4]GM[1]SZ[9]AB[dd]PL[b])", "D6"),
            "edge": _mat("(;FF[4]GM[1]SZ[9]AB[ad]PL[b])", "A6"),
            "chain": _mat("(;FF[4]GM[1]SZ[9]AB[dd][ed]PL[b])", "D6"),
            "opp": _mat("(;FF[4]GM[1]SZ[9]AB[cd][ed]AW[dd]PL[b])", "D6", color="w"),
            "m1": _material(SGF_ATARI, variation_id="v1"),
            "m2": _material(SGF_OTHER, correct="F3"),
        }
        spec = CourseSpec(course_id="q", goal="g", concept_ids=["liberties", "capture"],
                          slide_range=[7, 7])
        report = review_deck(spec, _deck(slides), teacher, materials, strict=True)
        self.assertNotIn(("concept_sequence", "error"), _codes(report))

    def test_liberty_stage_regression_blocked_in_strict(self):
        iso = {"sgf": "(;FF[4]GM[1]SZ[9]AB[dd]PL[b])", "turn": "b",
               "targets": [{"name": "group-black-01", "coord": "D6", "color": "b"}],
               "variations": []}
        two_steps = [{"id": "s1", "action": "highlight_group", "target_ref": "group-black-01"},
                     {"id": "s2", "action": "mark_liberties", "target_ref": "D5"}]
        slides = [_slide("s1", "concept", "iso", steps=two_steps, concepts=("liberties",)),
                  _slide("s2", "concept", "m1", steps=two_steps, concepts=("liberties",)),
                  _slide("s3", "concept", "iso", steps=two_steps, concepts=("liberties",)),
                  _slide("s4", "exercise", "m2", steps=two_steps,
                         concepts=("liberties", "capture"))]
        teacher = {"slides": _teacher("s4", correct="F3")}
        materials = {"iso": iso, "m1": _material(SGF_ATARI, variation_id="v1"),
                     "m2": _material(SGF_OTHER, correct="F3")}
        spec = CourseSpec(course_id="q", goal="g", concept_ids=["liberties", "capture"],
                          slide_range=[4, 4])
        report = review_deck(spec, _deck(slides), teacher, materials, strict=True)
        self.assertIn(("concept_sequence", "error"), _codes(report))

    def test_board_used_on_four_slides_blocks_in_strict(self):
        two_steps = [{"id": "s1", "action": "highlight_group", "target_ref": "group-black-01"},
                     {"id": "s2", "action": "mark_liberties", "target_ref": "group-black-01"}]
        slides = [_slide("s1", "concept", "m1", steps=two_steps),
                  _slide("s2", "comparison", "m1", steps=two_steps),
                  _slide("s3", "demonstration", "m1",
                         steps=[{"id": "s1", "action": "play_variation",
                                 "target_ref": "bank-main"}]),
                  _slide("s4", "recap", "m1"),
                  _slide("s5", "exercise", "m2", steps=two_steps)]
        teacher = {"slides": _teacher("s5", correct="F3")}
        materials = {"m1": _material(SGF_ATARI), "m2": _material(SGF_OTHER, correct="F3")}
        report = review_deck(_spec(5), _deck(slides), teacher, materials, strict=True)
        self.assertIn(("material_overuse", "error"), _codes(report))


class ReceiptBindingTests(unittest.TestCase):
    def _task(self):
        task = {"task_id": "t1", "intent": "author_course", "goal": "学会提子",
                "constraints": {"course_id": "c", "quality_policy_version": 2},
                "deliverables": ["course_version"],
                "completion_checks": ["course_validation"],
                "allowed_effects": ["write_task_drafts"], "revision": 3}
        return task

    def _receipt(self, task, **meta):
        bound = {"task_id": "t1", "contract_hash": contract_hash(task),
                 "task_revision": 3}
        bound.update(meta)
        return {"meta": bound}

    def test_v2_receipt_is_current_for_v2_task(self):
        task = self._task()
        receipt = self._receipt(task, quality_policy_version=2,
                                validator_version=QUALITY_VALIDATOR_VERSION)
        self.assertEqual(receipt_contract_status(receipt, task), "current")

    def test_pre_policy_receipt_is_stale_for_v2_task(self):
        # 无 quality_policy_version / 旧校验器版本的回执必须重验, 不能沿用 ready。
        task = self._task()
        receipt = self._receipt(task, validator_version="refinement-v2")
        self.assertEqual(receipt_contract_status(receipt, task), "stale")


class UnifiedPositionTests(unittest.TestCase):
    def test_extract_position_uses_root_setup_only(self):
        # 根布置后跟一手着手 (解法内容): 题面仍只是根布局那 4 子。
        sgf = SGF_ATARI[:-1] + ";W[de])"
        position = extract_position(sgf, "p1")
        self.assertEqual(position["size"], 9)
        self.assertEqual(position["turn"], "w")
        self.assertEqual(position["blacks"], ["D6"])
        self.assertEqual(sorted(position["whites"]), ["C6", "D7", "E6"])
        self.assertEqual(position["stone_count"], 4)
        self.assertTrue(position["position_hash"].startswith("sha256:"))

    def test_extract_position_rejects_empty_board(self):
        from llmboard.game import GameError
        with self.assertRaises(GameError):
            extract_position("(;FF[4]GM[1]SZ[9]PL[b])")


if __name__ == "__main__":
    unittest.main()
