"""通用 AgentTask 的目标契约与完成条件检查。

对应 docs/builtin-coach-agent-upgrade-plan.md §3 / §4 / §11:
- GoalContract 由用户目标与注册的领域检查共同确定, 模型不能自行降低验收标准;
- `task_complete` 与"模型本轮回复结束"都不直接等于完成: 服务端按当前草稿版本、
  验证回执与发布记录核对, 未达标返回缺口继续执行 (AG-10);
- 完成检查只看结构化状态与验证回执, 不采信模型自填的 done 标记。
"""

import json

from .coach_store import CoachError, now_ts, sha256_json

__all__ = ["INTENTS", "KNOWN_CHECKS", "default_completion_checks",
           "default_allowed_effects", "validate_goal_contract", "evaluate_completion",
           "evaluate_pre_commit", "contract_hash", "assembled_hash",
           "apply_task_input", "record_task_finding",
           "set_task_plan", "set_task_waiting_user", "public_task"]

# 结构化约束注册表 (精炼 §3.2): 发布前检查逐项核对下列键; 未注册的约束键
# 会在预提交结果里列出, 不静默忽略, 但不因此放行任何检查。
KNOWN_CONSTRAINTS = ("slide_count", "slide_range", "course_id", "base_version",
                     "target_slide_ids", "operation", "instruction", "days",
                     "concept_ids", "prerequisites", "evidence_basis",
                     "evidence_required", "delivery", "title", "learning_topic", "plan_base_key",
                     "quality_policy_version", "course_mode", "learner_rank",
                     "minutes_per_lesson")

INTENTS = ("answer", "analysis", "training_plan", "author_course", "revise_course")

KNOWN_CHECKS = ("answer_delivered", "goal_coverage", "material_validation",
                "course_validation", "course_preview", "local_publication",
                "training_plan_validated", "training_plan_published", "revise_scope")

_COURSE_CHECKS = ("goal_coverage", "material_validation", "course_validation",
                  "course_preview", "local_publication")


def default_completion_checks(intent, deliverables=None):
    deliverables = list(deliverables or [])
    if intent in ("author_course", "revise_course") or "course_version" in deliverables:
        checks = list(_COURSE_CHECKS)
        if intent == "revise_course":
            checks.append("revise_scope")
        return checks
    if intent == "training_plan" or "training_plan" in deliverables:
        return ["training_plan_validated", "training_plan_published", "answer_delivered"]
    return ["answer_delivered"]


def default_allowed_effects(intent, deliverables=None):
    effects = ["read_learning_data", "write_task_drafts"]
    if intent in ("author_course", "revise_course") or "course_version" in (deliverables or []):
        effects.append("publish_new_course_version")
    if intent == "training_plan" or "training_plan" in (deliverables or []):
        effects.append("finalize_training_plan")
    return effects


def validate_goal_contract(intent, goal, deliverables=None, completion_checks=None,
                           allowed_effects=None, constraints=None):
    """创建任务时的服务端校验: 目标必填, 检查名必须在注册表内, 模型无权改这三项。"""
    if intent not in INTENTS:
        raise CoachError("resource_missing", f"未知任务意图: {intent}",
                         available=list(INTENTS))
    if not str(goal or "").strip():
        raise CoachError("resource_missing", "任务需要明确的 goal (用户目标)")
    deliverables = [str(item) for item in (deliverables or [])]
    checks = list(completion_checks) if completion_checks else \
        default_completion_checks(intent, deliverables)
    unknown = [name for name in checks if name not in KNOWN_CHECKS]
    if unknown:
        raise CoachError("resource_missing", f"未知完成条件: {unknown}",
                         available=list(KNOWN_CHECKS))
    effects = list(allowed_effects) if allowed_effects else \
        default_allowed_effects(intent, deliverables)
    return {"intent": intent, "goal": str(goal).strip(),
            "deliverables": deliverables, "completion_checks": checks,
            "allowed_effects": effects, "constraints": dict(constraints or {})}


# ------------------------------------------------------------------ 哈希绑定

def _binding(row):
    return f"{row['artifact_id']}@{row['revision']}:{row.get('content_hash') or ''}"


def assembled_hash(rows):
    """按 (artifact_id, revision, content_hash) 钉住一组草稿的当前版本集合。"""
    return sha256_json([_binding(row) for row in sorted(rows or [],
                                                        key=lambda r: r["artifact_id"])])


def _latest(store, task_id):
    return {row["artifact_id"]: row for row in store.drafts(task_id)}


def _validation_drafts(store, task_id):
    return [row for row in store.drafts(task_id, kind="validation")]


def contract_hash(task):
    """契约的标准化哈希 (精炼 §3.1): 覆盖 goal/intent/约束/交付物/完成条件/
    允许效果/来源快照, 稳定 JSON 编码。用户补充改契约后旧回执据此失效。"""
    task = task or {}
    return sha256_json({
        "intent": task.get("intent") or "",
        "goal": task.get("goal") or "",
        "constraints": task.get("constraints") or {},
        "deliverables": list(task.get("deliverables") or []),
        "completion_checks": list(task.get("completion_checks") or []),
        "allowed_effects": list(task.get("allowed_effects") or []),
        "source_context_ref": task.get("source_context_ref") or {},
    })


QUALITY_VALIDATOR_VERSION = "course-quality-v3"


def receipt_contract_status(receipt, task):
    """回执与当前契约的绑定状态: 'current' | 'stale' | 'legacy' | 'missing'。

    质量策略版本一并绑定 (B4): 回执记录签发时的 quality_policy_version,
    任务已升到 v2 时旧回执 (含无该字段的) 判 stale 必须重验; v2 回执还须
    带当前校验器版本, 只改任务约束凑哈希不能沿用旧回执。
    """
    if receipt is None:
        return "missing"
    meta = receipt.get("meta") or {}
    if "contract_hash" not in meta:
        return "legacy"
    if str(meta.get("task_id") or "") != str(task.get("task_id") or ""):
        return "stale"
    if str(meta.get("contract_hash") or "") != contract_hash(task):
        return "stale"
    if int(meta.get("task_revision") or -1) != int(task.get("revision") or 0):
        return "stale"

    def _policy(source):
        # 统一严格: 缺省/旧回执按严格策略 2 计, 无策略字段的旧回执据此失效。
        try:
            return int(source or 2)
        except (TypeError, ValueError):
            return 2

    receipt_policy = _policy(meta.get("quality_policy_version"))
    current_policy = 2
    if receipt_policy != current_policy:
        return "stale"
    if current_policy >= 2 and meta.get("validator_version") != QUALITY_VALIDATOR_VERSION:
        return "stale"
    return "current"


def _latest_receipt(store, task_id, target_kind):
    receipts = [row for row in _validation_drafts(store, task_id)
                if (row.get("meta") or {}).get("target_kind") == target_kind]
    if not receipts:
        return None
    receipts.sort(key=lambda r: (r.get("updated_at") or "", r["artifact_id"]))
    return receipts[-1]


def _receipt_bindings_match(receipt, rows):
    want = sorted((receipt.get("meta") or {}).get("bindings") or [])
    return want == sorted(_binding(row) for row in rows)


def usable_child_publication(task, store, courses):
    """父任务可复用的子任务发布引用 (精炼 §4.3): 只认服务端写入的
    child_results 且经重新核对子任务归属、终态与课程 ready/来源的记录。"""
    result = (task or {}).get("result") or {}
    for record in (result.get("child_results") or {}).values():
        if not isinstance(record, dict):
            continue
        child_id = str(record.get("child_task_id") or "")
        published = record.get("published_course") or {}
        course_id = str(published.get("course_id") or "")
        version = published.get("version")
        if not child_id or not course_id or version is None:
            continue
        if record.get("terminal_status") != "succeeded":
            continue
        child = store.agent_task(child_id) if store is not None else None
        if child is None or child.get("parent_task_id") != task.get("task_id"):
            continue
        if child.get("status") != "succeeded":
            continue
        if courses is None:
            return {"child_task_id": child_id, "course_id": course_id,
                    "version": int(version), "record": record, "bundle": None}
        try:
            bundle = courses.bundle(course_id, int(version))
            status = courses.publication(course_id, int(version)).get("status")
        except Exception:                        # noqa: BLE001
            continue
        generation = (bundle.manifest or {}).get("generation") or {}
        if status != "ready" or generation.get("agent_task_id") != child_id:
            continue
        return {"child_task_id": child_id, "course_id": course_id,
                "version": int(version), "record": record, "bundle": bundle}
    return None


# ------------------------------------------------------------------ 完成检查

def evaluate_completion(task, store, courses=None):
    """按任务的完成条件逐项核对当前版本产物与验证回执。

    返回 {"ok", "missing", "checks": [{"check", "status", "detail"}]}。
    """
    task_id = task["task_id"]
    drafts = _latest(store, task_id)
    result = task.get("result") or {}
    checks = []

    def record(name, ok, detail):
        checks.append({"check": name, "status": "pass" if ok else "fail",
                       "detail": detail})
        return ok

    def check_answer_delivered():
        # 精炼 §5.3: 答复必须属于当前任务且在当前目标版本下生成。裸 result.answer
        # 或同 Thread 里别的任务的助手消息都不算交付。
        answer = str(result.get("answer") or "").strip()
        delivery = result.get("answer_delivery") or {}
        if delivery:
            if delivery.get("purpose") == "status_update":
                return record("answer_delivered", False,
                              "这条只是进度回复 (status_update), 不能代替实质答复")
            if str(delivery.get("task_id") or "") != task_id:
                return record("answer_delivered", False,
                              "答复交付记录不属于当前任务")
            if int(delivery.get("task_revision") or -1) != int(task.get("revision") or 0):
                return record("answer_delivered", False,
                              "答复生成时的目标版本已不是当前版本, 需按新约束重新交付")
            run_id = str(delivery.get("run_id") or "")
            run = store.run(run_id) if run_id and hasattr(store, "run") else None
            if run is None or run.get("task_id") != task_id:
                return record("answer_delivered", False,
                              "答复交付记录的运行不属于当前任务")
            return record("answer_delivered", bool(answer),
                          "已有属于当前任务的交付答复" if answer else
                          "交付记录没有答复正文")
        if answer:
            return record("answer_delivered", False,
                          "答复缺少任务/版本绑定记录 (裸字符串不能作为交付)")
        # 消息回退: 只认本任务 Run 在当前 revision 生成的无工具调用助手文本。
        for message in reversed(store.messages(task["thread_id"], limit=100)):
            if message.get("role") != "assistant" or not str(message.get("content") or "").strip():
                continue
            if message.get("tool_calls"):
                continue
            if int(message.get("task_revision") or 0) != int(task.get("revision") or 0) \
                    or int(message.get("task_revision") or 0) <= 0:
                continue
            run_id = str(message.get("run_id") or "")
            run = store.run(run_id) if run_id and hasattr(store, "run") else None
            if run is not None and run.get("task_id") == task_id:
                return record("answer_delivered", True,
                              "已有属于当前任务的交付答复 (消息记录)")
        return record("answer_delivered", False,
                      "还没有给用户的答复 (完成需要先给出结论或保存产物说明)")

    def check_goal_coverage():
        child = usable_child_publication(task, store, courses) \
            if courses is not None else None
        if child is not None and child.get("bundle") is not None:
            required = {str(c) for c in ((task.get("constraints") or {}).get("concept_ids") or [])}
            covered = set()
            for slide in child["bundle"].slides():
                covered.update(str(c) for c in (slide.get("concept_ids") or []))
            manifestation = (child["bundle"].manifest or {}).get("concept_ids") or []
            required.update(str(c) for c in manifestation)
            ok = required <= covered
            return record("goal_coverage", ok,
                          f"子任务 {child['child_task_id']} 已发布课程的知识点覆盖" if ok else
                          f"子任务课程未覆盖目标知识点: {sorted(required - covered)}")
        spec = (drafts.get("course-spec") or {}).get("content") or {}
        deck = (drafts.get("course-deck") or {}).get("content") or {}
        # 精炼 §3.2: 用户/任务明确的知识点 (constraints.concept_ids) 与模型自填的
        # spec.concept_ids 都参与覆盖核对, 不能只查模型自证。
        concepts = {str(c) for c in (spec.get("concept_ids") or [])}
        concepts.update(str(c) for c in (((task.get("constraints") or {}).get("concept_ids")) or []))
        covered = set()
        for lesson in deck.get("lessons") or []:
            for slide in (lesson or {}).get("slides") or []:
                covered.update(str(c) for c in (slide.get("concept_ids") or []))
        for slide in deck.get("slides") or []:
            if isinstance(slide, dict):
                covered.update(str(c) for c in (slide.get("concept_ids") or []))
        ok = bool(spec.get("goal")) and concepts <= covered
        detail = "目标知识点均有页面覆盖" if ok else (
            "缺少课程规格草稿 (course-spec) 或教学目标" if not spec.get("goal") else
            f"知识点未被页面覆盖: {sorted(concepts - covered)}")
        return record("goal_coverage", ok, detail)

    def _referenced_materials():
        refs = set()
        deck = (drafts.get("course-deck") or {}).get("content") or {}
        for lesson in deck.get("lessons") or []:
            for slide in (lesson or {}).get("slides") or []:
                if slide.get("board_ref"):
                    refs.add(str(slide["board_ref"]))
        for slide in deck.get("slides") or []:
            if isinstance(slide, dict) and slide.get("board_ref"):
                refs.add(str(slide["board_ref"]))
        rows = [row for row in drafts.values() if row.get("kind") == "material"]
        if not refs:
            return rows
        picked = [row for row in rows if row["artifact_id"] in refs
                  or str((row.get("content") or {}).get("material_id") or "") in refs]
        return picked or rows

    def check_material_validation():
        if courses is not None and usable_child_publication(task, store, courses) is not None:
            return record("material_validation", True,
                          "子任务已发布课程通过验证, 父任务引用其产物")
        materials = _referenced_materials()
        receipt = _latest_receipt(store, task_id, "materials")
        if receipt is None:
            return record("material_validation", False,
                          "没有素材验证回执: 先用 material_create/material_verify 检查素材")
        if (receipt.get("meta") or {}).get("status") != "ready":
            return record("material_validation", False,
                          f"最近的素材验证未通过: {(receipt.get('meta') or {}).get('summary') or ''}")
        if receipt_contract_status(receipt, task) == "stale":
            return record("material_validation", False,
                          "素材验证回执绑定的契约版本已过期, 需按当前约束重新验证")
        # 回执可以覆盖比当前引用集更多的素材 (先验证后组装), 但每一份被引用的
        # 素材当前版本必须在回执绑定内; 被引用素材改过版即失效。
        bound = set((receipt.get("meta") or {}).get("bindings") or [])
        ok = all(_binding(row) in bound for row in materials)
        return record("material_validation", ok,
                      "素材验证回执绑定当前被引用素材版本" if ok else
                      "被引用的素材草稿已变更, 旧验证回执不再适用, 需要重新验证")

    def _course_rows():
        rows = []
        for artifact_id in ("course-spec", "course-deck", "course-teacher",
                            "course-blueprint", "outline"):
            if artifact_id in drafts:
                rows.append(drafts[artifact_id])
        rows.extend(_referenced_materials())
        return rows

    def check_course_validation():
        if courses is not None and usable_child_publication(task, store, courses) is not None:
            return record("course_validation", True,
                          "子任务已发布课程通过验证, 父任务引用其产物")
        receipt = _latest_receipt(store, task_id, "course")
        if receipt is None:
            return record("course_validation", False,
                          "没有课程验证回执: 先用 course_validate 检查组装后的课件")
        meta = receipt.get("meta") or {}
        if meta.get("status") != "ready":
            return record("course_validation", False,
                          f"最近的课程验证未通过: {meta.get('summary') or ''}")
        if receipt_contract_status(receipt, task) == "stale":
            return record("course_validation", False,
                          "课程验证回执绑定的契约版本已过期 (约束已变), 需按当前约束重新验证")
        if meta.get("assembled_hash") != assembled_hash(_course_rows()):
            return record("course_validation", False,
                          "课件草稿已变更, 旧验证回执不再适用, 需要重新验证")
        slide_count = meta.get("slide_count")
        constraints = task.get("constraints") or {}
        low_high = constraints.get("slide_range")
        if isinstance(low_high, (list, tuple)) and len(low_high) >= 2 and slide_count is not None:
            try:
                low, high = int(low_high[0]), int(low_high[1])
            except (TypeError, ValueError):
                low = high = None
            if low is not None and not low <= int(slide_count) <= high:
                return record("course_validation", False,
                              f"页数 {slide_count} 不在用户要求的 {low}-{high} 页内")
        expected = constraints.get("slide_count")
        if expected and slide_count is not None and int(slide_count) != int(expected):
            return record("course_validation", False,
                          f"页数 {slide_count} 不等于用户要求的 {expected} 页")
        return record("course_validation", True, "课程验证回执绑定当前组装版本且通过")

    def check_course_preview():
        if courses is not None and usable_child_publication(task, store, courses) is not None:
            return record("course_preview", True,
                          "子任务已发布课程带预览回执, 父任务引用其产物")
        receipt = _latest_receipt(store, task_id, "preview")
        if receipt is None:
            return record("course_preview", False,
                          "没有预览回执: 先用 course_preview 运行结构与交互检查")
        meta = receipt.get("meta") or {}
        if meta.get("assembled_hash") != assembled_hash(_course_rows()):
            return record("course_preview", False,
                          "课件草稿已变更, 预览回执已过期, 需要重新预览")
        if receipt_contract_status(receipt, task) == "stale":
            return record("course_preview", False,
                          "预览回执绑定的契约版本已过期, 需要重新预览")
        parts = [f"structure_review={meta.get('structure_review') or 'performed'}",
                 f"interaction_review={meta.get('interaction_review') or 'not_performed'}",
                 f"visual_review={meta.get('visual_review') or 'not_performed'}"]
        return record("course_preview", True,
                      "预览回执绑定当前组装版本 (" + ", ".join(parts) + ")")

    def check_local_publication():
        published = result.get("published_course") or {}
        if not published.get("course_id") or not published.get("version"):
            child = usable_child_publication(task, store, courses) \
                if courses is not None else None
            if child is not None:
                return record("local_publication", True,
                              f"子任务 {child['child_task_id']} 已发布 "
                              f"{child['course_id']} v{child['version']} (ready)")
            return record("local_publication", False,
                          "还没有发布记录: 用 course_publish 发布新版本后才能完成")
        if courses is not None:
            try:
                status = courses.publication(published["course_id"],
                                               int(published["version"])).get("status")
            except Exception:                    # noqa: BLE001 - 课程被删等情形按未发布计
                status = ""
            ok = status == "ready"
            return record("local_publication", ok,
                          f"已发布 {published['course_id']} v{published['version']} ({status})" if ok
                          else f"已发布版本状态不是 ready: {status or '缺失'}")
        return record("local_publication", True,
                      f"已发布 {published['course_id']} v{published['version']}")

    def check_training_validated():
        plans = [row for row in drafts.values() if row.get("kind") == "training_plan"]
        receipt = _latest_receipt(store, task_id, "training_plan")
        if receipt is None:
            return record("training_plan_validated", False,
                          "没有训练安排验证回执: 先用 training_validate 检查")
        if (receipt.get("meta") or {}).get("status") != "ready":
            return record("training_plan_validated", False, "最近的训练安排验证未通过")
        if receipt_contract_status(receipt, task) == "stale":
            return record("training_plan_validated", False,
                          "训练验证回执绑定的契约版本已过期, 需按当前约束重新验证")
        meta = receipt.get("meta") or {}
        if "evidence_bindings" not in meta and meta.get("evidence_basis") != "user_goal":
            return record("training_plan_validated", False,
                          "旧训练验证回执没有证据绑定, 需重新验证 (不能按旧回执定稿)")
        ok = bool(plans) and _receipt_bindings_match(receipt, plans)
        return record("training_plan_validated", ok,
                      "验证回执绑定当前训练安排版本" if ok else
                      "训练安排已变更或不存在, 需要重新验证")

    def check_training_published():
        published = result.get("published_training_plan") or {}
        plans = [row for row in drafts.values() if row.get("kind") == "training_plan"]
        ok = bool(published.get("artifact_id")) and any(
            row["artifact_id"] == published.get("artifact_id")
            and int(row["revision"]) == int(published.get("revision") or -1)
            and (row.get("meta") or {}).get("status") == "published" for row in plans)
        if ok and (task.get("constraints") or {}).get("learning_topic"):
            plan = store.plan(published.get("plan_id") or "")
            ok = bool(plan and (plan.get("source_task_id") == task["task_id"] or published.get("reused")))
        return record("training_plan_published", ok,
                      "训练安排已定稿保存" if ok else
                      "训练安排还没定稿: 用 training_publish 保存当前版本")

    def check_revise_scope():
        child = usable_child_publication(task, store, courses) \
            if courses is not None else None
        if child is not None:
            targets = {str(s) for s in ((task.get("constraints") or {}).get("target_slide_ids") or [])}
            changed = set((child["record"].get("published_course") or {}).get("changed_slide_ids") or [])
            if targets and not changed <= targets:
                return record("revise_scope", False,
                              f"子任务修订超出了指定页面: {sorted(changed - targets)}")
            return record("revise_scope", True, "子任务修订范围记录合格")
        published = result.get("published_course") or {}
        receipt_meta = published.get("receipt_meta") or {}
        changed = set(receipt_meta.get("changed_slide_ids") or [])
        targets = {str(s) for s in ((task.get("constraints") or {}).get("target_slide_ids") or [])}
        if targets and not changed <= targets:
            return record("revise_scope", False,
                          f"修订超出了指定页面: {sorted(changed - targets)}")
        if courses is None or not published.get("base_version"):
            return record("revise_scope", True, "修订范围记录合格 (未做基线比对)")
        try:
            base = courses.bundle(published["course_id"], int(published["base_version"]))
        except Exception:                        # noqa: BLE001
            return record("revise_scope", False, "基线版本读取不到, 无法确认修订范围")
        deck = (drafts.get("course-deck") or {}).get("content") or {}
        current = {s.get("slide_id"): s for lesson in deck.get("lessons") or []
                   for s in (lesson or {}).get("slides") or []}
        base_slides = {s.get("slide_id"): s for s in base.slides()}
        touched = set(changed)
        if targets:
            touched |= targets
        # 草稿页面允许缺 schema/completion/facts 等服务端归一化字段: 只比对
        # 草稿实际写了的创作字段与基线是否一致, 归一化差异不算改动。
        ignored = {"schema", "completion", "facts", "verification_ref"}
        for slide_id, slide in base_slides.items():
            if slide_id in touched:
                continue
            draft_slide = current.get(slide_id)
            if draft_slide is None:
                return record("revise_scope", False,
                              f"未指定修改的页面 {slide_id} 被删除了")
            drift = [key for key, value in (draft_slide or {}).items()
                     if key not in ignored and slide.get(key) != value]
            if drift:
                return record("revise_scope", False,
                              f"未指定修改的页面 {slide_id} 的字段变了: {drift}")
        for slide_id in current:
            if slide_id not in base_slides and slide_id not in touched:
                return record("revise_scope", False,
                              f"新增了未指定的页面 {slide_id}")
        return record("revise_scope", True, "只改了指定页面, 其余页面与基线一致")

    dispatch = {
        "answer_delivered": check_answer_delivered,
        "goal_coverage": check_goal_coverage,
        "material_validation": check_material_validation,
        "course_validation": check_course_validation,
        "course_preview": check_course_preview,
        "local_publication": check_local_publication,
        "training_plan_validated": check_training_validated,
        "training_plan_published": check_training_published,
        "revise_scope": check_revise_scope,
    }
    for name in task.get("completion_checks") or []:
        fn = dispatch.get(name)
        if fn is None:
            record(name, False, "该完成条件未在服务端注册")
        else:
            fn()
    missing = [item["check"] for item in checks if item["status"] != "pass"]
    return {"ok": not missing, "missing": missing, "checks": checks}


def evaluate_pre_commit(task, store, kind, expected_revision=None,
                        expected_contract_hash=None, rows=None, slide_count=None,
                        course_id=None, base_version=None, changed_slide_ids=None,
                        courses=None):
    """发布/定稿前的统一检查 (精炼 §3.2): 与"整个任务完成"分开, 不要求
    local_publication 先通过 (避免循环依赖), 但契约版本、回执绑定与结构化
    约束必须在产生副作用之前全部核对。总是重读最新任务行, 不采信调用方快照。

    kind: 'course' | 'training'。rows: 候选产物草稿行 (course 为组装行集合,
    training 为 [plan 行])。返回 {ok, code, missing, detail, contract_hash,
    unregistered_constraints}。
    """
    task_id = (task or {}).get("task_id") if isinstance(task, dict) else task
    fresh = store.agent_task(str(task_id or "")) if task_id else None
    missing = []
    current_hash = contract_hash(fresh) if fresh else ""
    unregistered = sorted(set((fresh.get("constraints") or {}).keys())
                          - set(KNOWN_CONSTRAINTS)) if fresh else []

    def fail(code, detail):
        return {"ok": False, "code": code, "missing": missing or [code],
                "detail": detail, "contract_hash": current_hash,
                "unregistered_constraints": unregistered, "task": fresh}

    if fresh is None:
        return fail("resource_missing", f"任务不存在: {task_id}")
    if fresh.get("status") == "cancelled":
        missing.append("task_cancelled")
        return fail("revision_conflict", "任务已取消, 迟到结果不能提交副作用")
    if fresh.get("status") == "succeeded":
        missing.append("task_terminal")
        return fail("revision_conflict", "任务已完成, 不能再提交新的发布/定稿效果")
    if expected_revision is None:
        missing.append("expected_task_revision_required")
        return fail("resource_missing",
                    "提交必须带 expected_task_revision (先 task_get 读当前 revision)")
    if int(expected_revision) != int(fresh.get("revision") or 0):
        missing.append("task_revision_conflict")
        return fail("revision_conflict",
                    f"任务 revision 已变 (当前 {fresh.get('revision')}), "
                    "旧发布不能越过新约束; 请重读任务后按最新契约重新验证与发布")
    if expected_contract_hash and str(expected_contract_hash) != current_hash:
        missing.append("contract_hash_mismatch")
        return fail("revision_conflict",
                    "提交的契约哈希与当前契约不符, 旧产物不能按新约束生效")

    def receipt_ok(target_kind):
        receipt = _latest_receipt(store, fresh["task_id"], target_kind)
        if receipt is None:
            missing.append(f"{target_kind}_receipt_missing")
            return None, f"没有 {target_kind} 验证回执"
        status = receipt_contract_status(receipt, fresh)
        if status == "legacy":
            missing.append(f"{target_kind}_receipt_legacy")
            return None, f"{target_kind} 回执是旧版本 (无契约绑定), 需重新验证后才能提交"
        if status == "stale":
            missing.append(f"{target_kind}_receipt_stale")
            return None, f"{target_kind} 回执绑定的契约/目标版本已过期, 需重新验证"
        if (receipt.get("meta") or {}).get("status") != "ready":
            missing.append(f"{target_kind}_receipt_not_ready")
            return None, f"{target_kind} 最近一次验证未通过"
        return receipt, ""

    constraints = fresh.get("constraints") or {}
    if kind == "course":
        receipt, detail = receipt_ok("course")
        if receipt is None:
            return fail("validation_failed", detail)
        meta = receipt.get("meta") or {}
        if rows is not None and meta.get("assembled_hash") != assembled_hash(rows):
            missing.append("assembled_hash_mismatch")
            return fail("validation_failed",
                        "候选产物已变更, 验证回执不再绑定当前组装; 请重新验证")
        count = slide_count if slide_count is not None else meta.get("slide_count")
        expected_count = constraints.get("slide_count")
        if expected_count and count is not None and int(count) != int(expected_count):
            missing.append("slide_count_mismatch")
            return fail("validation_failed",
                        f"页数 {count} 不等于当前契约要求的 {expected_count} 页, "
                        "旧产物不能发布; 请按新约束调整并重新验证")
        low_high = constraints.get("slide_range")
        if isinstance(low_high, (list, tuple)) and len(low_high) >= 2 and count is not None:
            try:
                low, high = int(low_high[0]), int(low_high[1])
            except (TypeError, ValueError):
                low = high = None
            if low is not None and not low <= int(count) <= high:
                missing.append("slide_range_mismatch")
                return fail("validation_failed",
                            f"页数 {count} 不在当前契约要求的 {low}-{high} 页内, "
                            "旧产物不能发布; 请按新约束调整并重新验证")
        want_course = str(constraints.get("course_id") or "")
        if want_course and course_id and str(course_id) != want_course:
            missing.append("course_id_mismatch")
            return fail("validation_failed",
                        f"候选课程 {course_id} 与契约要求的 {want_course} 不一致")
        want_base = constraints.get("base_version")
        if want_base is not None and base_version is not None \
                and int(base_version) != int(want_base):
            missing.append("base_version_mismatch")
            return fail("validation_failed",
                        f"候选基线版本 {base_version} 与契约要求的 {want_base} 不一致")
        targets = {str(s) for s in (constraints.get("target_slide_ids") or [])}
        if targets and changed_slide_ids is not None:
            extra = {str(s) for s in changed_slide_ids} - targets
            if extra:
                missing.append("revise_scope_mismatch")
                return fail("validation_failed",
                            f"修订改到了指定页面之外: {sorted(extra)}, 提交前拒绝")
        if "course_preview" in (fresh.get("completion_checks") or []):
            preview, detail = receipt_ok("preview")
            if preview is None:
                return fail("validation_failed", detail)
            pmeta = preview.get("meta") or {}
            if rows is not None and pmeta.get("assembled_hash") != assembled_hash(rows):
                missing.append("preview_stale")
                return fail("validation_failed",
                            "预览回执不再绑定当前组装, 请重新预览")
            if pmeta.get("interaction_review") not in (None, "performed"):
                missing.append("interaction_review_missing")
                return fail("validation_failed",
                            "预览回执没有实际交互检查 (interaction_review), "
                            "请重新运行 course_preview")
    elif kind == "training":
        receipt, detail = receipt_ok("training_plan")
        if receipt is None:
            return fail("validation_failed", detail)
        meta = receipt.get("meta") or {}
        plan_rows = list(rows or [])
        if not plan_rows or not _receipt_bindings_match(receipt, plan_rows):
            missing.append("training_binding_mismatch")
            return fail("validation_failed",
                        "训练安排已变更或不存在, 验证回执不再绑定当前版本; 请重新验证")
        if "evidence_bindings" not in meta and meta.get("evidence_basis") != "user_goal":
            missing.append("evidence_bindings_missing")
            return fail("validation_failed",
                        "训练验证回执没有证据绑定, 不能定稿; 请重新验证")
        expected_days = constraints.get("days")
        if expected_days:
            days = (plan_rows[0].get("content") or {}).get("days") or []
            if len(days) != int(expected_days):
                missing.append("days_mismatch")
                return fail("validation_failed",
                            f"安排了 {len(days)} 天, 当前契约要求 {expected_days} 天, "
                            "旧安排不能定稿")
    else:
        return fail("resource_missing", f"未知提交类型: {kind}")
    return {"ok": True, "code": "ok", "missing": [], "detail": "预提交检查通过",
            "contract_hash": current_hash,
            "unregistered_constraints": unregistered, "task": fresh}


# ------------------------------------------------------------------ 任务更新

def _emit(store, task_id, event_type, payload):
    try:
        store.append_agent_task_event(task_id, event_type, payload)
    except Exception:                            # noqa: BLE001 - 事件落盘失败不挡主流程
        pass


def apply_task_input(store, task_id, text="", constraints_patch=None,
                     expected_revision=None, answer_question=False):
    """并入用户补充: 约束合并进契约并 bump revision, 有效草稿保留。

    expected_revision 给定时与当前 revision 不符直接报 revision_conflict (§8.1)。
    """
    task = store.agent_task(task_id)
    if task is None:
        raise CoachError("resource_missing", f"任务不存在: {task_id}")
    constraints = dict(task.get("constraints") or {})
    for key, value in (constraints_patch or {}).items():
        if value is None:
            constraints.pop(key, None)
        else:
            constraints[key] = value
    findings = list(task.get("findings") or [])
    if text:
        findings.append({"kind": "user_input", "text": str(text), "at": now_ts()})
    questions = list(task.get("open_questions") or [])
    if answer_question:
        questions = []
    updated = store.update_agent_task(
        task_id, expected_revision=expected_revision, bump=True,
        constraints=constraints, findings=findings, open_questions=questions)
    _emit(store, task_id, "task.updated",
          {"source": "user_input", "revision": updated["revision"],
           "constraints": constraints})
    return updated


def record_task_finding(store, task_id, kind, text, ref=""):
    task = store.agent_task(task_id)
    if task is None:
        raise CoachError("resource_missing", f"任务不存在: {task_id}")
    findings = list(task.get("findings") or [])
    findings.append({"kind": str(kind or "finding"), "text": str(text or ""),
                     "ref": str(ref or ""), "at": now_ts()})
    updated = store.update_agent_task(task_id, findings=findings[-200:])
    _emit(store, task_id, "observation.saved",
          {"kind": str(kind or "finding"), "ref": str(ref or "")})
    return updated


def set_task_plan(store, task_id, plan):
    """保存可修订的简短计划; 计划不改契约三项 (目标/完成条件/允许效果)。"""
    if not isinstance(plan, list):
        raise CoachError("resource_missing", "plan 必须是列表")
    cleaned = []
    for item in plan[:30]:
        if isinstance(item, str):
            cleaned.append({"step": item, "status": "pending"})
        elif isinstance(item, dict):
            cleaned.append({"step": str(item.get("step") or item.get("title") or ""),
                            "status": str(item.get("status") or "pending"),
                            "note": str(item.get("note") or "")})
    updated = store.update_agent_task(task_id, plan=cleaned)
    _emit(store, task_id, "plan.updated", {"plan": cleaned})
    return updated


def set_task_waiting_user(store, task_id, question):
    task = store.agent_task(task_id)
    if task is None:
        raise CoachError("resource_missing", f"任务不存在: {task_id}")
    questions = list(task.get("open_questions") or [])
    entry = {"question": str(question or ""), "at": now_ts()}
    if entry not in questions:
        questions.append(entry)
    updated = store.update_agent_task(task_id, status="waiting_user",
                                      open_questions=questions)
    _emit(store, task_id, "task.waiting",
          {"reason": "waiting_user", "question": str(question or "")})
    return updated


def public_task(task, store=None, include_drafts=False):
    out = dict(task or {})
    if store is not None and task:
        rows = store.drafts(task["task_id"])
        out["drafts"] = rows if include_drafts else [
            {key: row.get(key) for key in
             ("artifact_id", "kind", "revision", "content_hash", "producer_run_id",
              "source_refs", "dependencies", "validation_refs", "meta",
              "created_at", "updated_at")} for row in rows]
        out["events_cursor"] = (store.agent_task_events(task["task_id"], limit=1)
                                and store.agent_task_events(task["task_id"])[-1]["seq"]
                                if store.agent_task_events(task["task_id"]) else 0)
    return out
