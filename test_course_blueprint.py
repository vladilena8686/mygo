"""增量教学蓝图 (Plan–Execute–Verify–Repair) 回归。

覆盖: DAG 结构检查、概念/前置覆盖、页面映射与顺序、盘面特征事实核对、
就绪调度与失效传播、三轮降级阶梯、结构化修复操作, 以及工具作者路径下
严格策略的发布关口 (缺蓝图挡发布, 生成阶段 blueprint_check 不阻塞)。
"""

import unittest

from llmboard.course_author import (CourseSpec, _material_board_features,
                                    apply_blueprint_fallback, bind_blueprint_pages,
                                    blueprint_dependents, blueprint_ready_steps,
                                    blueprint_repair_operations,
                                    check_derivation_plan, derive_blueprint_from_outline,
                                    invalidate_blueprint_steps, normalize_blueprint)
from test_agent_refinement import RefinementTestBase

ISO_CENTER = {"sgf": "(;FF[4]GM[1]SZ[9]AB[dd]PL[b])", "turn": "b",
              "targets": [{"name": "g", "coord": "D6", "color": "b"}], "variations": []}
ISO_EDGE = {"sgf": "(;FF[4]GM[1]SZ[9]AB[ad]PL[b])", "turn": "b",
            "targets": [{"name": "g", "coord": "A6", "color": "b"}], "variations": []}
# L 形三子 D6/E6/D5: 气点 E5 同时挨 E6 与 D5 -> shared_liberties。
L_SHAPE = {"sgf": "(;FF[4]GM[1]SZ[9]AB[dd][ed][de]PL[b])", "turn": "b",
           "targets": [{"name": "g", "coord": "D6", "color": "b"}], "variations": []}
ATARI = {"sgf": "(;FF[4]GM[1]SZ[9]AB[dd]AW[cd][ed][dc]PL[w])", "turn": "w",
         "targets": [{"name": "g", "coord": "D6", "color": "b"}],
         "variations": [{"variation_id": "v1", "moves": ["D5"], "expect_captures": 1}]}


def _spec(concepts=("liberties", "capture"), prerequisites=()):
    return CourseSpec(course_id="bp", goal="学会数气与提子",
                      concept_ids=list(concepts), prerequisites=list(prerequisites),
                      slide_range=[2, 12])


def _step(step_id, concept, prerequisites=(), features=(), page_ids=(), objective="会做"):
    return {"step_id": step_id, "concept": concept, "objective": objective,
            "prerequisites": list(prerequisites),
            "board_requirements": {"required": True, "features": list(features)},
            "learner_action": "数一数", "expected_observation": "能数出气",
            "assessment": "对应练习", "page_ids": list(page_ids)}


def _codes(plan):
    return {(i.get("code"), i.get("severity")) for i in plan["issues"]}


def _slide(slide_id, kind, board_ref, concepts, step_id=None):
    slide = {"slide_id": slide_id, "type": kind, "board_ref": board_ref,
             "concept_ids": list(concepts),
             "steps": [{"id": "s1", "action": "highlight_group", "target_ref": "g"}]}
    if step_id:
        slide["step_id"] = step_id
    return slide


def _deck(*slides):
    return {"lessons": [{"lesson_id": "l1", "slides": list(slides)}]}


class BlueprintStructureTests(unittest.TestCase):
    def test_normalize_defaults_and_status(self):
        bp = normalize_blueprint({"steps": [
            {"step_id": "a", "concept": "liberties", "objective": "数气",
             "status": "weird", "features": ["isolated_stone"]}]})
        step = bp["steps"][0]
        self.assertEqual(step["status"], "planned")
        self.assertEqual(step["board_requirements"],
                         {"required": True, "features": ["isolated_stone"]})
        self.assertEqual(step["retry_count"], 0)

    def test_missing_blueprint_always_error(self):
        # 统一严格: 缺蓝图不再有宽松 warning 档, strict 入参也不降级。
        strict_plan = check_derivation_plan(_spec(), None, strict=True)
        self.assertIn(("derivation_missing", "error"), _codes(strict_plan))
        loose = check_derivation_plan(_spec(), None, strict=False)
        self.assertIn(("derivation_missing", "error"), _codes(loose))
        self.assertEqual(loose["status"], "needs_review")

    def test_cycle_is_always_error(self):
        bp = normalize_blueprint({"steps": [
            _step("a", "liberties", ["b"]), _step("b", "capture", ["a"])]})
        plan = check_derivation_plan(_spec(), bp)
        self.assertIn(("derivation_cycle", "error"), _codes(plan))

    def test_unknown_prerequisite_step_is_error(self):
        bp = normalize_blueprint({"steps": [_step("a", "liberties", ["ghost"])]})
        plan = check_derivation_plan(_spec(), bp)
        self.assertIn(("derivation_unknown_prerequisite", "error"), _codes(plan))

    def test_uncovered_core_concept_blocked(self):
        bp = normalize_blueprint({"steps": [_step("a", "liberties")]})
        strict_plan = check_derivation_plan(_spec(), bp, strict=True)
        self.assertIn(("derivation_concept_uncovered", "error"), _codes(strict_plan))
        loose = check_derivation_plan(_spec(), bp, strict=False)
        self.assertIn(("derivation_concept_uncovered", "error"), _codes(loose))

    def test_capture_before_liberties_step_flagged(self):
        bp = normalize_blueprint({"steps": [
            _step("c1", "capture"), _step("l1", "liberties")]})
        plan = check_derivation_plan(_spec(), bp, strict=True)
        self.assertIn(("derivation_missing_prerequisite", "error"), _codes(plan))
        ops = blueprint_repair_operations(plan["issues"], bp)
        insert = [op for op in ops if op["operation"] == "insert_step"]
        self.assertTrue(insert)
        self.assertEqual(insert[0]["insert_before_step_id"], "c1")


class BlueprintExecutionTests(unittest.TestCase):
    def test_board_features_from_real_board(self):
        self.assertIn("center_stone", _material_board_features(ISO_CENTER))
        self.assertIn("isolated_stone", _material_board_features(ISO_CENTER))
        self.assertIn("edge_corner_stone", _material_board_features(ISO_EDGE))
        l_feats = _material_board_features(L_SHAPE)
        self.assertIn("connected_stones", l_feats)
        self.assertIn("shared_liberties", l_feats)
        a_feats = _material_board_features(ATARI)
        self.assertIn("one_liberty", a_feats)
        self.assertIn("capture_variation", a_feats)

    def test_declared_feature_mismatch_is_fact_error(self):
        bp = normalize_blueprint({"steps": [
            _step("l1", "liberties", features=["connected_stones"], page_ids=["s1"]),
            _step("c1", "capture", ["l1"], features=["capture_variation"],
                  page_ids=["s2"])]})
        deck = _deck(_slide("s1", "concept", "iso", ["liberties"], "l1"),
                     _slide("s2", "exercise", "atari", ["capture"], "c1"))
        plan = check_derivation_plan(_spec(), bp, deck=deck,
                                     materials={"iso": ISO_CENTER, "atari": ATARI})
        self.assertIn(("derivation_board_feature", "error"), _codes(plan))
        ops = blueprint_repair_operations(plan["issues"], bp)
        replace = [op for op in ops
                   if op["operation"] == "replace_material_for_step"]
        self.assertTrue(replace)
        self.assertEqual(replace[0]["step_id"], "l1")

    def test_unmapped_slide_and_order_violation(self):
        bp = normalize_blueprint({"steps": [
            _step("l1", "liberties", page_ids=["s2"]),
            _step("c1", "capture", ["l1"], page_ids=["s1"])]})
        deck = _deck(_slide("s1", "exercise", "atari", ["capture"]),
                     _slide("s2", "concept", "iso", ["liberties"]),
                     _slide("s3", "concept", "iso", ["liberties"]))
        plan = check_derivation_plan(_spec(), bp, deck=deck, strict=True)
        self.assertIn(("derivation_order", "error"), _codes(plan))
        self.assertIn(("derivation_slide_unmapped", "error"), _codes(plan))

    def test_ready_steps_parallel_after_common_prerequisite(self):
        bp = normalize_blueprint({"steps": [
            _step("intro", "liberties"),
            _step("center", "liberties", ["intro"]),
            _step("edge", "liberties", ["intro"]),
            _step("connected", "liberties", ["center", "edge"])]})
        self.assertEqual(blueprint_ready_steps(bp), ["intro"])
        self.assertEqual(blueprint_ready_steps(bp, completed_ids={"intro"}),
                         ["center", "edge"])
        self.assertEqual(blueprint_ready_steps(
            bp, completed_ids={"intro", "center", "edge"}), ["connected"])

    def test_invalidate_only_dependents(self):
        bp = normalize_blueprint({"steps": [
            _step("a", "liberties"), _step("b", "liberties", ["a"]),
            _step("c", "capture", ["b"]), _step("d", "liberties")]})
        for step in bp["steps"]:
            step["status"] = "completed"
        updated, affected = invalidate_blueprint_steps(bp, "b")
        self.assertEqual(affected, ["b", "c"])
        by_id = {s["step_id"]: s for s in updated["steps"]}
        self.assertEqual(by_id["a"]["status"], "completed")
        self.assertEqual(by_id["d"]["status"], "completed")
        self.assertEqual(by_id["b"]["status"], "planned")
        self.assertEqual(updated["version"], bp["version"] + 1)
        self.assertEqual(blueprint_dependents(bp, "a"), ["b", "c"])

    def test_fallback_ladder_local_replace_drop_shrink(self):
        bp = normalize_blueprint({"steps": [
            _step("x", "liberties"), _step("y", "liberties"),
            _step("z", "capture", ["x"])]})
        bp, op1 = apply_blueprint_fallback(bp, "x", _spec())
        self.assertEqual(op1["operation"], "regenerate_step")
        bp, op2 = apply_blueprint_fallback(bp, "x", _spec())
        self.assertEqual(op2["operation"], "replace_material_for_step")
        bp, op3 = apply_blueprint_fallback(bp, "x", _spec())
        self.assertEqual(op3["operation"], "drop_step")
        by_id = {s["step_id"]: s for s in bp["steps"]}
        self.assertEqual(by_id["x"]["status"], "dropped")
        self.assertEqual(by_id["z"]["status"], "planned")
        # z 是 capture 的唯一覆盖: 第三振次缩小目标而不是整门失败。
        bp2 = normalize_blueprint({"steps": [_step("z", "capture")]})
        bp2["steps"][0]["retry_count"] = 2
        bp2, op4 = apply_blueprint_fallback(bp2, "z", _spec())
        self.assertEqual(op4["operation"], "shrink_step_objective")
        self.assertEqual(bp2["steps"][0]["objective_scope"], "reduced")

    def test_derive_and_bind_from_outline(self):
        outline = {"lessons": [{"lesson_id": "l1", "slides": [
            {"slide_id": "s1", "type": "concept", "title": "孤子数气",
             "goal": "数四气", "concept_ids": ["liberties"]},
            {"slide_id": "s2", "type": "exercise", "title": "提子",
             "goal": "填最后一气", "concept_ids": ["capture", "liberties"]}]}]}
        bp = derive_blueprint_from_outline(_spec(), outline)
        self.assertEqual([s["page_ids"] for s in bp["steps"]], [["s1"], ["s2"]])
        self.assertEqual(bp["steps"][1]["prerequisites"], [bp["steps"][0]["step_id"]])
        bound = bind_blueprint_pages(
            normalize_blueprint({"steps": [_step("l1", "liberties"),
                                           _step("c1", "capture")]}), outline)
        by_id = {s["step_id"]: s for s in bound["steps"]}
        self.assertEqual(by_id["l1"]["page_ids"], ["s1"])
        self.assertEqual(by_id["c1"]["page_ids"], ["s2"])


class BlueprintToolIntegrationTests(RefinementTestBase):
    """工具作者路径: 生成阶段增量反馈 + 严格发布关口。"""

    def _strict_task(self):
        return self._task(constraints={"course_id": "test-course",
                                       "slide_range": [2, 2],
                                       "quality_policy_version": 2})

    def _draft_without_blueprint(self, task):
        # 共享夹具 _draft_course 已带蓝图; 缺蓝图场景需手动组装 (规格/素材/页面)。
        import copy as _copy
        from test_agent_tasks import DECK, MATERIAL, SPEC, TEACHER
        allow = self._allow(task)
        self._handler("draft_create")({
            "kind": "course-spec", "artifact_id": "course-spec",
            "content": dict(SPEC)}, allow)
        self._handler("material_create")({"material": _copy.deepcopy(MATERIAL)}, allow)
        self._handler("material_verify")({}, allow)
        self._handler("draft_create")({
            "kind": "course-deck", "artifact_id": "course-deck",
            "content": _copy.deepcopy(DECK)}, allow)
        self._handler("draft_create")({
            "kind": "course-teacher", "artifact_id": "course-teacher",
            "content": _copy.deepcopy(TEACHER)}, allow)
        return allow

    def test_missing_blueprint_blocks_strict_publish_gate(self):
        task = self._strict_task()
        allow = self._draft_without_blueprint(task)
        result = self._handler("course_validate")({}, allow)
        self.assertEqual(result["status"], "needs_review")
        codes = {(i.get("code"), i.get("severity")) for i in result["issues"]}
        self.assertIn(("derivation_missing", "error"), codes)
        ops = {op.get("operation") for op in result.get("repair_operations") or []}
        self.assertIn("create_blueprint", ops)

    def test_singleton_blueprint_uses_canonical_artifact_id(self):
        # 模型给蓝图起别名 (blueprint2 等) 时强制落到规范名, 组装不读漏。
        task = self._strict_task()
        allow = self._draft_without_blueprint(task)
        created = self._handler("draft_create")({
            "kind": "course-blueprint", "artifact_id": "blueprint2",
            "content": {"steps": [_step("s1", "liberties")]}}, allow)
        self.assertEqual(created["artifact_id"], "course-blueprint")
        self.assertIsNotNone(self.store.draft(task["task_id"], "course-blueprint"))
        self.assertIsNone(self.store.draft(task["task_id"], "blueprint2"))

    def test_blueprint_check_incremental_then_material_step_check(self):
        task = self._strict_task()
        allow = self._draft_without_blueprint(task)
        # 没有蓝图时增量检查只产诊断, 不抛错阻塞写作。
        checked = self._handler("blueprint_check")({}, allow)
        self.assertEqual(checked["status"], "needs_review")
        self.assertTrue(checked["issues"])
        blueprint = {"steps": [
            {"step_id": "s-liberties", "concept": "liberties",
             "objective": "数出棋块的气", "prerequisites": [],
             "board_requirements": {"required": True, "features": ["one_liberty"]},
             "learner_action": "标出气点", "expected_observation": "只剩一口气",
             "assessment": "标气练习", "page_ids": ["slide-01"]},
            {"step_id": "s-capture", "concept": "capture",
             "objective": "在最后一口气落子提子", "prerequisites": ["s-liberties"],
             "board_requirements": {"required": True,
                                    "features": ["capture_variation"]},
             "learner_action": "落子", "expected_observation": "整块被提掉",
             "assessment": "独立提子", "page_ids": ["slide-02"]}]}
        created = self._handler("draft_create")({
            "kind": "course-blueprint", "artifact_id": "course-blueprint",
            "content": blueprint}, allow)
        self.assertIn("derivation_check", created)
        checked2 = self._handler("blueprint_check")({}, allow)
        self.assertEqual(checked2["status"], "ready", checked2["issues"])
        self.assertEqual(checked2["ready_steps"], ["s-liberties"])
        # 按步造素材: 工具按盘面实际特征核对该步声明。
        from test_agent_tasks import MATERIAL
        import copy as _copy
        made = self._handler("material_create")(
            {"material": _copy.deepcopy(MATERIAL), "step_id": "s-capture"}, allow)
        self.assertEqual(made["step_check"]["status"], "ready", made["step_check"])
        self.assertIn("capture_variation", made["step_check"]["observed_features"])


if __name__ == "__main__":
    unittest.main()
