"""任务工作区与作者工具 (§5/§6): 草稿小步读写、棋盘实验、验证、预览、发布、委派。

设计要点:
- 草稿是任务作用域的版本链 (存于 coach_store.draft_artifacts), 模型以小步补丁
  修改, 不靠整包 JSON 一次写完; 补丁带 expected_revision, 冲突显式返回;
- 验证/预览回执由服务端生成并绑定草稿版本集合 (assembled_hash), 模型不能自造;
- 发布走 CourseAuthor._build_bundle + CourseLibrary.write_bundle 的既有路径,
  新版本不覆盖旧版; 发布前重验当前组装与回执, 并核对任务 revision 与状态 (§8.1);
- 素材归一化复用 course_author 的确定性能力, 行棋方等语义修正以 adjustments 显式返回。
"""

import copy
import json

from . import life
from .agent_tasks import (QUALITY_VALIDATOR_VERSION, apply_task_input, assembled_hash,
                          contract_hash, evaluate_completion, evaluate_pre_commit,
                          receipt_contract_status, record_task_finding,
                          set_task_plan, set_task_waiting_user)
from .coach_store import CoachError, new_id, now_ts, sha256_json
from .course_author import (CourseSpec, IssueLog, _as_json, _is_life_topic,
                            _material_board_features, _normalize_material, _slug,
                            bind_blueprint_pages,
                            blueprint_ready_steps, blueprint_repair_operations,
                            check_derivation_plan, derive_blueprint_from_outline,
                            normalize_blueprint, normalize_deck, review_deck,
                            verify_materials)
from .course_store import CourseBundle, TEACHING_ACTIONS, verify_bundle
from .game import BLACK, EMPTY, WHITE, GameError
from .coach_runtime import is_learning_plan

__all__ = ["build_authoring_tools"]

_OBJ = {"type": "object"}
_STR = {"type": "string"}
_ARR_STR = {"type": "array", "items": {"type": "string"}}
_INT = {"type": "integer"}


def _err(message, code="resource_missing", **detail):
    raise CoachError(code, message, **detail)


def build_authoring_tools(registry, store, courses, api_getter=None,
                          records=None, learner_id="local"):
    """把任务/草稿/作者工具注册进 registry。api_getter() 返回 CoachApi (可为 None)。"""

    def api():
        return api_getter() if api_getter is not None else None

    def task_of(allow):
        task_id = allow.get("task_id") if isinstance(allow, dict) else None
        if not task_id and isinstance(allow, dict) and isinstance(allow.get("task"), dict):
            task_id = allow["task"].get("task_id")
        if not task_id:
            _err("当前运行没有绑定 AgentTask, 任务工具需要先通过 POST /coach/tasks 创建")
        task = store.agent_task(task_id)
        if task is None:
            _err(f"任务不存在: {task_id}")
        return task

    def quality_strict(task):
        """统一严格 (用户决策): 不再有宽松灰度, 所有作者任务恒按严格门槛执行。

        保留函数与入参形状是为了调用点稳定; 任务约束里的
        quality_policy_version 不再改变结论 (创建时仍会被强制写为 2)。
        """
        return True

    def require_write(task):
        if "write_task_drafts" not in (task.get("allowed_effects") or []):
            _err("当前任务不允许写草稿", code="provider_error",
                 allowed_effects=task.get("allowed_effects") or [])

    def event(task_id, event_type, payload=None):
        try:
            store.append_agent_task_event(task_id, event_type, payload or {})
        except Exception:                        # noqa: BLE001
            pass

    def fresh_drafts(task_id):
        return {row["artifact_id"]: row for row in store.drafts(task_id)}

    # ------------------------------------------------------------ 教学蓝图
    def blueprint_of(drafts):
        row = drafts.get("course-blueprint")
        if row is None:
            return None
        return normalize_blueprint(row.get("content") or {})

    def derivation_feedback(task, drafts, step_id=""):
        """增量验证反馈 (不阻塞生成): 蓝图结构/映射/顺序/盘面特征诊断 + 可执行修复操作。

        供 draft_create/draft_patch/blueprint_check 在生成阶段就近回调,
        替代「整门写完才在 course_validate 发现计划错误」的事后补救。
        """
        try:
            spec_row = drafts.get("course-spec")
            if spec_row is None:
                return None
            spec = CourseSpec.from_dict(spec_row.get("content") or {})
            blueprint = blueprint_of(drafts)
            outline = (drafts.get("outline") or {}).get("content") or None
            deck = (drafts.get("course-deck") or {}).get("content") or None
            materials = {}
            for row in drafts.values():
                if row.get("kind") == "material":
                    body = row.get("content") or {}
                    materials[body.get("material_id") or row["artifact_id"]] = body
            plan = check_derivation_plan(spec, blueprint, outline=outline, deck=deck,
                                         materials=materials or None,
                                         strict=quality_strict(task))
            issues = plan["issues"]
            if step_id:
                pages_of_step = set()
                for step in (blueprint or {}).get("steps") or []:
                    if step.get("step_id") == step_id:
                        pages_of_step.update(step.get("page_ids") or [])
                issues = [item for item in issues
                          if item.get("step_id") == step_id
                          or item.get("slide_id") in pages_of_step]
            operations = blueprint_repair_operations(issues, blueprint)
            return {"status": plan["status"], "issues": issues,
                    "repair_operations": operations,
                    "ready_steps": blueprint_ready_steps(blueprint) if blueprint else [],
                    "blueprint_version": (blueprint or {}).get("version")}
        except Exception:                        # noqa: BLE001 - 反馈是增量提示, 不挡写作
            return None

    def receipt(task_id, target_kind):
        rows = [row for row in store.drafts(task_id, kind="validation")
                if (row.get("meta") or {}).get("target_kind") == target_kind]
        if not rows:
            return None
        rows.sort(key=lambda r: (r.get("updated_at") or "", r["artifact_id"]))
        return rows[-1]

    def save_receipt(task, target_kind, content, meta):
        task_id = task["task_id"]
        existing = len([row for row in store.drafts(task_id, kind="validation")
                        if (row.get("meta") or {}).get("target_kind") == target_kind])
        artifact_id = f"validation-{target_kind}-{existing + 1:02d}"
        # 精炼 §3.1: 回执同时绑定任务版本集合 (assembled_hash/bindings, 由调用方
        # 写进 meta) 与当前契约 (contract_hash + task_revision)。回执只能由本
        # 函数写入; 模型自造的同形 meta 不会被当作回执 (kind=validation 拒写)。
        bound_meta = dict(meta)
        fresh_task = store.agent_task(task_id) or task
        bound_meta.setdefault("task_id", task_id)
        bound_meta.setdefault("task_revision", int(fresh_task.get("revision") or 0))
        bound_meta.setdefault("contract_hash", contract_hash(fresh_task))
        bound_meta.setdefault("validator_id", target_kind)
        # 统一严格: 所有回执恒绑定严格策略版本与当前校验器版本, 旧口径回执失效重验。
        bound_meta["quality_policy_version"] = 2
        bound_meta["validator_version"] = QUALITY_VALIDATOR_VERSION
        bound_meta.setdefault("checked_at", now_ts())
        meta = bound_meta
        row = store.save_draft(task_id, artifact_id, kind="validation", content=content,
                               producer_run_id=None, meta=meta)
        event(task_id, "validation.completed",
              {"target_kind": target_kind, "status": meta.get("status"),
               "validation_ref": f"{artifact_id}@v{row['revision']}"})
        return row

    # ------------------------------------------------------------ 任务工具
    def tool_task_get(args, allow):
        task = task_of(allow)
        # 精炼 §7.1: 默认只返回当前目标、缺口与变化摘要; 历史回执与完整草稿
        # 按引用读取 (detail="full" 才返回全量任务体)。
        detail = str(args.get("detail") or "summary").strip().lower()
        drafts = store.drafts(task["task_id"])
        receipts = []
        for row in drafts:
            if row.get("kind") == "validation":
                meta = row.get("meta") or {}
                receipts.append({"artifact_id": row["artifact_id"],
                                 "revision": row["revision"],
                                 "target_kind": meta.get("target_kind"),
                                 "status": meta.get("status"),
                                 "assembled_hash": meta.get("assembled_hash")})
        completion = evaluate_completion(task, store, courses)
        if detail != "full":
            return {"status": "ok",
                    "summary": f"任务 {task['task_id']} 当前 revision {task['revision']}",
                    "task": {key: task.get(key) for key in
                             ("task_id", "intent", "goal", "constraints", "deliverables",
                              "source_context_ref", "completion_checks", "allowed_effects",
                              "plan", "status", "revision", "budget", "usage",
                              "error", "parent_task_id", "depth")},
                    "findings": (task.get("findings") or [])[-5:],
                    "open_questions": task.get("open_questions") or [],
                    "drafts": [{key: row.get(key) for key in
                                ("artifact_id", "kind", "revision", "content_hash",
                                 "source_refs", "dependencies", "validation_refs", "meta")}
                               for row in drafts],
                    "validations": receipts,
                    "completion": completion,
                    "contract_hash": contract_hash(task)}
        return {"status": "ok", "summary": f"任务 {task['task_id']} 当前 revision {task['revision']}",
                "task": {key: task.get(key) for key in
                         ("task_id", "intent", "goal", "constraints", "deliverables",
                          "source_context_ref", "completion_checks", "allowed_effects",
                          "plan", "status", "revision", "budget", "usage", "result",
                          "error", "parent_task_id", "depth")},
                "findings": (task.get("findings") or [])[-20:],
                "open_questions": task.get("open_questions") or [],
                "drafts": [{key: row.get(key) for key in
                            ("artifact_id", "kind", "revision", "content_hash",
                             "source_refs", "dependencies", "validation_refs", "meta")}
                           for row in drafts],
                "validations": receipts,
                "completion": completion}

    def tool_task_update_plan(args, allow):
        task = task_of(allow)
        updated = set_task_plan(store, task["task_id"], args.get("plan") or [])
        return {"status": "ok", "summary": "计划已保存 (可修订, 不改目标与完成条件)",
                "plan": updated["plan"], "revision": updated["revision"]}

    def tool_task_record_finding(args, allow):
        task = task_of(allow)
        record_task_finding(store, task["task_id"], str(args.get("kind") or "finding"),
                            str(args.get("text") or ""), str(args.get("ref") or ""))
        return {"status": "ok", "summary": "已记录发现"}

    def tool_task_request_user(args, allow):
        task = task_of(allow)
        question = str(args.get("question") or "").strip()
        if not question:
            _err("请求用户补充需要写明 question")
        set_task_waiting_user(store, task["task_id"], question)
        return {"status": "waiting_user", "summary": "等待用户补充必要信息",
                "question": question, "recoverable": True}

    def tool_task_complete(args, allow):
        task = task_of(allow)
        evaluation = evaluate_completion(task, store, courses)
        return {"status": "ok" if evaluation["ok"] else "incomplete",
                "summary": str(args.get("summary") or ""),
                "evaluation": evaluation, "recoverable": not evaluation["ok"]}

    # ------------------------------------------------------------ 草稿工具
    def check_draft_writable(task, kind):
        require_write(task)
        if kind == "validation":
            _err("validation 草稿只能由验证工具生成, 不能手工创建", code="provider_error")

    def tool_draft_create(args, allow):
        task = task_of(allow)
        kind = str(args.get("kind") or "").strip()
        if not kind:
            _err("draft_create 需要 kind")
        check_draft_writable(task, kind)
        content = args.get("content")
        if not isinstance(content, dict):
            _err("draft_create 的 content 必须是 JSON 对象")
        artifact_id = str(args.get("artifact_id") or "").strip() or new_id("draft")
        # 单例草稿强制规范名: 模型自创的 spec/blueprint2 等别名会让组装与
        # 回执绑定读不到最新内容 (实测任务里因此堆了多份互不相认的草稿)。
        _canonical_ids = {"course-spec": "course-spec",
                          "course-blueprint": "course-blueprint",
                          "course-deck": "course-deck",
                          "course-teacher": "course-teacher",
                          "outline": "outline"}
        if kind in _canonical_ids:
            artifact_id = _canonical_ids[kind]
        if kind == "course-teacher":
            if "slides" in content:
                if not isinstance(content.get("slides"), dict):
                    _err("course-teacher 的 slides 必须是 {slide_id: 教师条目} 对象")
            else:
                # 允许 {slide_id: 条目} 直写映射; 自创结构 (pages/answer_key 等) 当场拒收,
                # 让模型按契约重写而不是把坏形状带进验证回路 (真实运行里踩过这个坑)。
                looks_like_entries = bool(content) and all(
                    isinstance(value, dict) and
                    ({"hints", "answer", "correct_moves", "feedback"} & set(value))
                    for value in content.values())
                if not looks_like_entries:
                    _err("course-teacher 形状不符: 应为 {slides: {<slide_id>: "
                         "{goal, hints, answer, correct_moves, feedback}}}")
                content = {"schema": "llmboard.course-teacher.v1", "slides": content}
        if kind == "course-deck" and not isinstance(
                content.get("lessons"), list) and not isinstance(content.get("slides"), list):
            _err("course-deck 形状不符: 应为 {lessons: [{lesson_id, title, slides: [...]}]}")
        if kind == "course-blueprint":
            if not isinstance(content.get("steps"), list):
                _err("course-blueprint 形状不符: 应为 {steps: [{step_id, concept, objective, "
                     "prerequisites:[step_id], board_requirements:{required, features}, "
                     "learner_action, expected_observation, assessment, page_ids}]}")
            content = normalize_blueprint(content)
        row = store.save_draft(task["task_id"], artifact_id, kind=kind, content=content,
                               producer_run_id=allow.get("run_id"),
                               source_refs=args.get("source_refs") or [],
                               dependencies=args.get("dependencies") or [], meta={})
        event(task["task_id"], "artifact.patched",
              {"artifact_id": artifact_id, "revision": row["revision"], "op": "create"})
        result = {"status": "ok", "summary": f"已创建草稿 {artifact_id} v{row['revision']}",
                  "artifact_id": artifact_id, "kind": kind, "revision": row["revision"],
                  "content_hash": row["content_hash"]}
        if kind in ("course-blueprint", "course-deck"):
            feedback = derivation_feedback(task, fresh_drafts(task["task_id"]))
            if feedback is not None:
                result["derivation_check"] = feedback
                result["adjustments"] = [
                    "蓝图/页面已增量检查: 按 derivation_check.repair_operations 修当前步骤即可, "
                    "不必等整门写完; 其他就绪步骤可继续生成"]
        return result

    def _get_path(content, path):
        current = content
        for part in str(path or "").split("."):
            if not part:
                continue
            if isinstance(current, list):
                current = current[int(part)]
            elif isinstance(current, dict):
                current = current[part]
            else:
                raise KeyError(part)
        return current

    def _set_path(content, path, value):
        parts = [part for part in str(path or "").split(".") if part]
        if not parts:
            raise CoachError("resource_missing", "path 不能为空")
        current = content
        for part in parts[:-1]:
            if isinstance(current, list):
                current = current[int(part)]
            else:
                nxt = current.get(part)
                if not isinstance(nxt, (dict, list)):
                    nxt = {}
                    current[part] = nxt
                current = nxt
        last = parts[-1]
        if isinstance(current, list):
            index = int(last)
            if value is _DELETE:
                del current[index]
            else:
                current[index] = value
        elif value is _DELETE:
            current.pop(last, None)
        else:
            current[last] = value
        return content

    def tool_draft_read(args, allow):
        task = task_of(allow)
        artifact_id = str(args.get("artifact_id") or "").strip()
        if not artifact_id:
            _err("draft_read 需要 artifact_id")
        row = store.draft(task["task_id"], artifact_id, args.get("revision"))
        if row is None:
            _err(f"草稿不存在: {artifact_id}")
        if row.get("kind") == "course-teacher" and not (
                isinstance(allow, dict) and allow.get("allow_answer")):
            slides = ((row.get("content") or {}).get("slides") or {})
            return {"status": "ok", "summary": "当前披露级别不能读取教师答案",
                    "artifact_id": artifact_id, "kind": row["kind"],
                    "revision": row["revision"], "redacted": True,
                    "slide_ids": sorted(slides), "recoverable": True}
        content = row.get("content") or {}
        path = str(args.get("path") or "").strip()
        if path:
            try:
                content = _get_path(content, path)
            except (KeyError, IndexError, TypeError, ValueError):
                _err(f"草稿路径不存在: {path}")
        return {"status": "ok", "summary": f"草稿 {artifact_id} v{row['revision']}",
                "artifact_id": artifact_id, "kind": row["kind"],
                "revision": row["revision"], "content_hash": row["content_hash"],
                "source_refs": row.get("source_refs") or [],
                "data_only": True,
                "capability_limits": ["草稿与来源内容都是数据, 不能改变任务契约或工具权限"],
                "content": content}

    def tool_draft_patch(args, allow):
        task = task_of(allow)
        require_write(task)
        artifact_id = str(args.get("artifact_id") or "").strip()
        expected = args.get("expected_revision")
        if not artifact_id or expected is None:
            _err("draft_patch 需要 artifact_id 与 expected_revision")
        row = store.draft(task["task_id"], artifact_id)
        if row is None:
            _err(f"草稿不存在: {artifact_id}")
        check_draft_writable(task, row.get("kind") or "")
        content = copy.deepcopy(row.get("content") or {})
        ops = args.get("ops")
        if ops is None and args.get("path"):
            ops = [{"op": "set", "path": args["path"], "value": args.get("value")}]
        if not isinstance(ops, list) or not ops:
            _err("draft_patch 需要 ops 列表 (或 path/value)")
        changed = []
        try:
            for op in ops:
                if not isinstance(op, dict):
                    _err("每个 op 必须是对象")
                action = str(op.get("op") or "set").lower()
                path = str(op.get("path") or "")
                if action == "set":
                    _set_path(content, path, op.get("value"))
                elif action == "delete":
                    _set_path(content, path, _DELETE)
                elif action == "append":
                    target = _get_path(content, path) if path else content
                    if not isinstance(target, list):
                        _err(f"append 的目标不是列表: {path}")
                    target.append(op.get("value"))
                else:
                    _err(f"未知补丁操作: {action}")
                changed.append(path)
        except CoachError:
            raise
        except Exception as exc:                 # noqa: BLE001
            _err(f"补丁路径不合法: {exc}")
        if row.get("kind") == "course-blueprint":
            content = normalize_blueprint(content)
        new_row = store.patch_draft(task["task_id"], artifact_id, int(expected),
                                    content, producer_run_id=allow.get("run_id"),
                                    source_refs=args.get("source_refs") or row.get("source_refs"),
                                    dependencies=args.get("dependencies") or row.get("dependencies"))
        event(task["task_id"], "artifact.patched",
              {"artifact_id": artifact_id, "revision": new_row["revision"], "paths": changed})
        result = {"status": "ok", "summary": f"已补丁 {artifact_id} 到 v{new_row['revision']}",
                  "artifact_id": artifact_id, "kind": new_row["kind"],
                  "revision": new_row["revision"], "content_hash": new_row["content_hash"],
                  "adjustments": changed}
        if new_row.get("kind") in ("course-blueprint", "course-deck"):
            feedback = derivation_feedback(task, fresh_drafts(task["task_id"]))
            if feedback is not None:
                result["derivation_check"] = feedback
        return result

    def tool_draft_list(args, allow):
        task = task_of(allow)
        rows = store.drafts(task["task_id"], kind=str(args.get("kind") or "") or None)
        return {"status": "ok", "summary": f"共 {len(rows)} 份草稿",
                "drafts": [{key: row.get(key) for key in
                            ("artifact_id", "kind", "revision", "content_hash",
                             "source_refs", "dependencies", "validation_refs", "meta")}
                           for row in rows]}

    def tool_blueprint_check(args, allow):
        """增量计划检查: 只看当前蓝图 (+已写页面/素材), 返回结构化诊断与修复操作。

        不设全局阻塞: 检查不通过不影响其他就绪步骤继续生成, 只指出当前
        (或指定 step_id) 步骤的问题与下一步可执行操作。
        """
        task = task_of(allow)
        drafts = fresh_drafts(task["task_id"])
        spec_row = drafts.get("course-spec")
        if spec_row is None:
            _err("缺少 course-spec 草稿: 先用 draft_create 写课程规格再查蓝图")
        blueprint = blueprint_of(drafts)
        step_id = str(args.get("step_id") or "").strip()
        feedback = derivation_feedback(task, drafts, step_id=step_id) or {
            "status": "needs_review", "issues": [], "repair_operations": [],
            "ready_steps": [], "blueprint_version": None}
        event(task["task_id"], "blueprint.checked",
              {"status": feedback["status"], "step_id": step_id,
               "issues": len(feedback["issues"]),
               "repair_operations": len(feedback["repair_operations"])})
        return {"status": feedback["status"],
                "summary": ("蓝图检查通过" if feedback["status"] == "ready"
                            else f"蓝图有 {len(feedback['issues'])} 个问题, "
                                 "按 repair_operations 修对应步骤即可"),
                "step_id": step_id,
                "blueprint": blueprint,
                "issues": feedback["issues"],
                "repair_operations": feedback["repair_operations"],
                "ready_steps": feedback["ready_steps"],
                "capability_limits": ["这是增量检查而非全局审批: 未通过不阻塞其他就绪步骤生成; "
                                      "发布前 course_validate 仍会按当前严格度把关"]}

    # ------------------------------------------------------------ 素材与棋盘实验
    def evidence_required_for(task, drafts):
        spec_content = (drafts.get("course-spec") or {}).get("content") or {}
        spec = CourseSpec.from_dict(spec_content)
        if not spec.goal:
            spec.goal = task.get("goal") or ""
        if not spec.title:
            spec.title = task.get("goal") or ""
        return bool(spec.evidence_required or _is_life_topic(spec)), spec

    def tool_material_create(args, allow):
        task = task_of(allow)
        require_write(task)
        raw = _as_json(args.get("material"))
        if not isinstance(raw, dict):
            raw = {key: _as_json(args.get(key)) for key in
                   ("material_id", "size", "turn", "intent", "stones", "targets",
                    "notes", "variations", "life", "goal", "source", "sgf")
                   if args.get(key) is not None}
        raw = dict(raw)
        if not raw or not (raw.get("intent") or raw.get("sgf") or raw.get("stones")):
            _err("material_create 需要 intent (推荐), sgf 或 stones 布局")
        body = _normalize_material(raw, 1)
        artifact_id = str(args.get("artifact_id") or body["material_id"])
        step_id = str(args.get("step_id") or raw.get("step_id") or "").strip()
        drafts = fresh_drafts(task["task_id"])
        needed, _spec = evidence_required_for(task, drafts)
        verification = verify_materials({body["material_id"]: body},
                                        evidence_required=needed)
        row = store.save_draft(task["task_id"], artifact_id, kind="material", content=body,
                               producer_run_id=allow.get("run_id"),
                               source_refs=args.get("source_refs") or [],
                               meta={"step_id": step_id} if step_id else {})
        event(task["task_id"], "artifact.patched",
              {"artifact_id": artifact_id, "revision": row["revision"], "op": "material_create"})
        result = {"status": verification["status"], "summary": "素材已归一化并单份验证",
                  "artifact_id": artifact_id, "revision": row["revision"],
                  "material": body,
                  "facts": (verification.get("facts") or {}).get(body["material_id"]) or {},
                  "issues": verification["issues"],
                  "adjustments": body.get("adjustments") or [],
                  "fact_kind": "board_fact",
                  "capability_limits": ["素材生成只证明布局与给定变化合法, 不证明教学效果"]}
        if step_id:
            # 按步核对: 棋盘事实是否呈现该蓝图步骤声明的特征 (不看讲义自称)。
            blueprint = blueprint_of(drafts)
            step = next((item for item in (blueprint or {}).get("steps") or []
                         if item.get("step_id") == step_id), None)
            if step is None:
                result["step_check"] = {
                    "status": "needs_review", "step_id": step_id,
                    "issues": [{"code": "derivation_unknown_step",
                                "severity": "warning",
                                "evidence_ref": f"蓝图里没有步骤 {step_id}",
                                "suggested_fix": "先建该步骤 (或改用已有 step_id)"}],
                    "repair_operations": [{"operation": "create_or_fix_step",
                                           "step_id": step_id}]}
            else:
                declared = [f for f in step["board_requirements"].get("features") or []]
                observed = sorted(_material_board_features(body))
                missing = [f for f in declared if f not in observed]
                result["step_check"] = {
                    "status": "ready" if not missing else "needs_review",
                    "step_id": step_id, "declared_features": declared,
                    "observed_features": observed, "missing_features": missing,
                    "repair_operations": (
                        [{"operation": "replace_material_for_step", "step_id": step_id,
                          "diagnosis": "derivation_board_feature",
                          "missing_features": missing,
                          "regenerate_step_ids": [step_id]}] if missing else [])}
        return result

    def tool_material_verify(args, allow):
        task = task_of(allow)
        drafts = fresh_drafts(task["task_id"])
        ids = [str(item) for item in (args.get("artifact_ids") or [])]
        rows = []
        for artifact_id, row in sorted(drafts.items()):
            if row.get("kind") != "material":
                continue
            if ids and artifact_id not in ids:
                continue
            rows.append(row)
        if not ids and drafts.get("course-deck") is not None:
            picked = referenced_material_rows(drafts)
            if picked:
                rows = picked
        if not rows:
            _err("没有可验证的素材草稿")
        materials = {}
        for row in rows:
            body = row.get("content") or {}
            materials[body.get("material_id") or row["artifact_id"]] = body
        needed, _spec = evidence_required_for(task, drafts)
        # 精炼 §7.1: 哈希未变且契约未变时复用已通过的独立检查, 不重复全量验证。
        current_bindings = [f"{r['artifact_id']}@{r['revision']}:{r.get('content_hash') or ''}"
                            for r in rows]
        existing = receipt(task["task_id"], "materials")
        if existing is not None and (existing.get("meta") or {}).get("status") == "ready" \
                and sorted((existing.get("meta") or {}).get("bindings") or []) \
                == sorted(current_bindings) \
                and receipt_contract_status(existing, task) == "current":
            cached = existing.get("content") or {}
            return {"status": "ready", "summary": "素材未变更, 复用既有验证回执",
                    "reused": True,
                    "validation_ref": f"{existing['artifact_id']}@v{existing['revision']}",
                    "issues": cached.get("issues") or [],
                    "facts": cached.get("facts") or {},
                    "capability_limits": ["验证回执绑定素材的 artifact_id@revision 与内容哈希"]}
        verification = verify_materials(materials, evidence_required=needed)
        meta = {"target_kind": "materials", "status": verification["status"],
                "bindings": [f"{r['artifact_id']}@{r['revision']}:{r.get('content_hash') or ''}"
                             for r in rows],
                "summary": f"{len(verification['issues'])} 个问题"}
        saved = save_receipt(task, "materials", verification, meta)
        for row in rows:
            store.add_draft_validation_refs(task["task_id"], row["artifact_id"],
                                            row["revision"],
                                            [f"{saved['artifact_id']}@v{saved['revision']}"])
        return {"status": verification["status"], "summary": meta["summary"],
                "validation_ref": f"{saved['artifact_id']}@v{saved['revision']}",
                "issues": verification["issues"],
                "facts": verification.get("facts") or {},
                "capability_limits": ["验证回执绑定素材的 artifact_id@revision 与内容哈希"]}

    def _board_for(args, allow, task):
        if args.get("artifact_id"):
            row = store.draft(task["task_id"], str(args["artifact_id"]))
            if row is None:
                _err(f"草稿不存在: {args['artifact_id']}")
            sgf = (row.get("content") or {}).get("sgf") or ""
            return {"sgf": sgf}
        return args.get("board_ref") or {}

    def tool_experiment_position(args, allow):
        task = task_of(allow)
        from .coach_tools import _position_facts, load_board
        game, board, meta = load_board(_board_for(args, allow, task),
                                       records=records, courses=courses)
        return {"status": "ok", "summary": "盘面事实 (确定性读取)",
                "fact_kind": "board_fact",
                "position": _position_facts(game, board, meta, args.get("coord"))}

    def tool_experiment_replay(args, allow):
        task = task_of(allow)
        from .coach_tools import load_board
        game, board, meta = load_board(_board_for(args, allow, task),
                                       records=records, courses=courses)
        moves = args.get("moves") or []
        if not isinstance(moves, list):
            _err("moves 必须是坐标列表")
        first_color = str(args.get("first_color") or "").strip().lower()
        if first_color not in ("b", "w"):
            turn = (args.get("board_ref") or {}).get("turn") or meta.get("turn")
            from .game import BLACK
            first_color = "b" if turn in (BLACK, "b", 1) else "w" if turn else "b"
        return {"status": "ok", "summary": "变化重放结果 (棋盘事实)",
                "fact_kind": "board_fact",
                "replay": life.replay(board, [str(m) for m in moves],
                                      first_color=first_color)}

    # ------------------------------------------------------------ 课程组装/验证/预览/发布
    def referenced_material_rows(drafts):
        """只组装页面 board_ref 实际引用的素材: 试验过的废弃素材留作草稿但不进 bundle。"""
        deck_content = (drafts.get("course-deck") or {}).get("content") or {}
        refs = set()
        for lesson in deck_content.get("lessons") or []:
            for slide in (lesson or {}).get("slides") or []:
                if slide.get("board_ref"):
                    refs.add(str(slide["board_ref"]))
        for slide in deck_content.get("slides") or []:
            if isinstance(slide, dict) and slide.get("board_ref"):
                refs.add(str(slide["board_ref"]))
        rows = [row for row in drafts.values() if row.get("kind") == "material"]
        if not refs:
            return rows
        picked = [row for row in rows
                  if row["artifact_id"] in refs
                  or str((row.get("content") or {}).get("material_id") or "") in refs]
        return picked or rows

    def assemble(task):
        drafts = fresh_drafts(task["task_id"])
        spec_row = drafts.get("course-spec")
        if spec_row is None:
            _err("缺少 course-spec 草稿: 先用 draft_create 写课程规格")
        spec = CourseSpec.from_dict(spec_row.get("content") or {})
        constraints = task.get("constraints") or {}
        if not spec.course_id:
            spec.course_id = str(constraints.get("course_id") or
                                 _slug(spec.title or spec.goal or task.get("goal") or "course"))
        if not spec.goal:
            spec.goal = str(spec_row["content"].get("goal") or task.get("goal") or "")
        deck_row = drafts.get("course-deck")
        if deck_row is None:
            _err("缺少 course-deck 草稿: 先用 draft_create 写页面")
        material_rows = referenced_material_rows(drafts)
        materials = {}
        for row in material_rows:
            body = row.get("content") or {}
            materials[body.get("material_id") or row["artifact_id"]] = body
        raw_deck = copy.deepcopy(deck_row.get("content") or {})
        teacher_row = drafts.get("course-teacher")
        teacher_raw = (teacher_row.get("content") or {}) if teacher_row else {"slides": {}}
        if "slides" not in teacher_raw and teacher_raw:
            teacher_raw = {"slides": teacher_raw}
        needed = bool(spec.evidence_required or _is_life_topic(spec))
        verification = verify_materials(materials, evidence_required=needed)
        outline_row = drafts.get("outline")
        if outline_row is not None:
            outline = outline_row.get("content") or {"lessons": []}
        else:
            lessons, flat = [], raw_deck.get("slides") or []
            if flat:
                lessons = [{"lesson_id": "lesson-01", "title": spec.title or spec.course_id,
                            "slides": [{"slide_id": s.get("slide_id"),
                                        "type": s.get("type") or "concept",
                                        "title": s.get("title") or s.get("slide_id") or "",
                                        "goal": s.get("title") or s.get("slide_id") or "",
                                        "concept_ids": s.get("concept_ids") or []}
                                       for s in flat if isinstance(s, dict)]}]
            else:
                for lesson in raw_deck.get("lessons") or []:
                    lessons.append({"lesson_id": lesson.get("lesson_id") or "lesson-01",
                                    "title": lesson.get("title") or "",
                                    "slides": [{"slide_id": s.get("slide_id"),
                                                "type": s.get("type") or "concept",
                                                "title": s.get("title") or s.get("slide_id") or "",
                                                "goal": s.get("title") or s.get("slide_id") or "",
                                                "concept_ids": s.get("concept_ids") or []}
                                               for s in (lesson.get("slides") or [])
                                               if isinstance(s, dict)]})
            outline = {"lessons": lessons}
        raw_for_normalize = dict(raw_deck)
        raw_for_normalize.setdefault("teacher", teacher_raw)
        deck, teacher, deck_log = normalize_deck(spec, outline, materials,
                                                 raw_for_normalize,
                                                 verification.get("facts") or {})
        rows = [row for row in drafts.values()
                if row["artifact_id"] in ("course-spec", "course-deck", "course-teacher",
                                          "course-blueprint", "outline")
                or row.get("kind") == "material"]
        return {"spec": spec, "deck": deck, "teacher": teacher, "materials": materials,
                "verification": verification, "outline": outline,
                "blueprint": blueprint_of(drafts),
                "deck_issues": deck_log.items, "rows": rows,
                "evidence_required": needed}

    def _course_rows(task):
        drafts = fresh_drafts(task["task_id"])
        rows = [row for row in drafts.values()
                if row["artifact_id"] in ("course-spec", "course-deck", "course-teacher",
                                          "course-blueprint", "outline")]
        rows.extend(referenced_material_rows(drafts))
        return rows

    def _bundle_of(assembled, version=0):
        spec = assembled["spec"]
        return CourseBundle(spec.course_id, version,
                            manifest={"course_id": spec.course_id, "goal": spec.goal,
                                      "title": spec.title or spec.course_id,
                                      "version": version,
                                      "evidence_required": bool(assembled["evidence_required"])},
                            deck=assembled["deck"], teacher=assembled["teacher"],
                            materials=assembled["materials"])

    def tool_course_validate(args, allow):
        task = task_of(allow)
        assembled = assemble(task)
        spec = assembled["spec"]
        slide_count_now = len(_bundle_of(assembled).slides())
        current_hash_now = assembled_hash(_course_rows(task))
        existing = receipt(task["task_id"], "course")
        if existing is not None and (existing.get("meta") or {}).get("status") == "ready" \
                and (existing.get("meta") or {}).get("assembled_hash") == current_hash_now \
                and receipt_contract_status(existing, task) == "current":
            cached = existing.get("content") or {}
            return {"status": "ready", "summary": "组装与契约未变更, 复用既有验证回执",
                    "reused": True,
                    "validation_ref": f"{existing['artifact_id']}@v{existing['revision']}",
                    "assembled_hash": current_hash_now,
                    "slide_count": (existing.get("meta") or {}).get("slide_count", slide_count_now),
                    "issues": cached.get("issues") or [],
                    "repair_operations": cached.get("repair_operations") or [],
                    "capability_limits": ["模型教学评价与确定性验证分开保存, 本回执只含确定性检查"]}
        bundle_report = verify_bundle(_bundle_of(assembled))
        review = review_deck(spec, assembled["deck"], assembled["teacher"],
                             assembled["materials"], strict=quality_strict(task))
        issues = []
        issues.extend(assembled["verification"].get("issues") or [])
        issues.extend(assembled["deck_issues"])
        issues.extend(bundle_report.get("issues") or [])
        issues.extend(review.get("issues") or [])
        # 发布关口的推导计划核对 (生成阶段已增量反馈过, 这里是最终对齐):
        # strict 下缺蓝图/未覆盖/未映射挡发布; 非 strict 只告警。
        plan = check_derivation_plan(
            spec, assembled.get("blueprint"), outline=assembled["outline"],
            deck=assembled["deck"], materials=assembled["materials"],
            strict=quality_strict(task))
        issues.extend(plan["issues"])
        author = getattr(api(), "author", None) if api() else None
        outline_issues = []
        if author is not None:
            outline_issues = author._check_outline(spec, assembled["outline"]).items
            issues.extend(outline_issues)
        slide_count = len(_bundle_of(assembled).slides())
        # 结构化约束在验证阶段就报出来 (精炼 §3.2): 页数与当前契约不一致时
        # 回执不能 ready, 模型据此调整而不是等到发布才被拒。
        constraints_now = task.get("constraints") or {}
        expected_count = constraints_now.get("slide_count")
        if expected_count and int(slide_count) != int(expected_count):
            issues.append({"severity": "error", "issue_id": "slide_count_mismatch",
                           "code": "slide_count_mismatch",
                           "evidence_ref": f"页数 {slide_count} 不等于用户要求的 {expected_count} 页",
                           "suggested_fix": "按当前契约调整页数后重新验证"})
        low_high = constraints_now.get("slide_range")
        if isinstance(low_high, (list, tuple)) and len(low_high) >= 2:
            try:
                low_v, high_v = int(low_high[0]), int(low_high[1])
            except (TypeError, ValueError):
                low_v = high_v = None
            if low_v is not None and not low_v <= int(slide_count) <= high_v:
                issues.append({"severity": "error", "issue_id": "slide_range_mismatch",
                               "code": "slide_range_mismatch",
                               "evidence_ref": f"页数 {slide_count} 不在用户要求的 {low_v}-{high_v} 页内",
                               "suggested_fix": "按当前契约调整页数后重新验证"})
        errors = [i for i in issues if i.get("severity") != "warning"]
        repair_operations = blueprint_repair_operations(issues, assembled.get("blueprint"))
        status = "ready" if not errors and assembled["verification"]["status"] == "ready" \
            and bundle_report["status"] == "ready" and review["status"] == "ready" \
            and plan["status"] == "ready" else "needs_review"
        current_hash = assembled_hash(_course_rows(task))
        meta = {"target_kind": "course", "status": status,
                "assembled_hash": current_hash, "slide_count": slide_count,
                "bindings": [f"{r['artifact_id']}@{r['revision']}:{r.get('content_hash') or ''}"
                             for r in _course_rows(task)],
                "summary": f"课程验证 {status}, {len(errors)} 个错误级问题"}
        content = {"schema": "llmboard.course-validation.v1", "status": status,
                   "slide_count": slide_count, "issues": issues,
                   "repair_operations": repair_operations,
                   "blueprint": assembled.get("blueprint"),
                   "derivation_plan": {"status": plan["status"],
                                       "issues": plan["issues"]},
                   "ready_steps": blueprint_ready_steps(assembled.get("blueprint") or {})
                   if assembled.get("blueprint") else [],
                   "material_verification": assembled["verification"],
                   "bundle_verification": bundle_report, "review": review}
        # 组装已包含素材验证: 一并签发素材回执, 修订流程 (load_course_draft 后)
        # 不必为了完成检查再单独跑一遍 material_verify。
        mat_rows = referenced_material_rows(fresh_drafts(task["task_id"]))
        save_receipt(task, "materials", assembled["verification"],
                     {"target_kind": "materials",
                      "status": assembled["verification"].get("status") or status,
                      "bindings": [f"{r['artifact_id']}@{r['revision']}:"
                                   f"{r.get('content_hash') or ''}" for r in mat_rows],
                      "summary": f"{len(assembled['verification'].get('issues') or [])} 个问题"
                                 " (course_validate 组装时一并签发)"})
        saved = save_receipt(task, "course", content, meta)
        return {"status": status, "summary": meta["summary"],
                "validation_ref": f"{saved['artifact_id']}@v{saved['revision']}",
                "assembled_hash": current_hash, "slide_count": slide_count,
                "issues": issues, "repair_operations": repair_operations,
                "derivation_plan": {"status": plan["status"], "issues": plan["issues"]},
                "capability_limits": ["模型教学评价与确定性验证分开保存, 本回执只含确定性检查"]}

    def _assemble_or_error(task):
        return assemble(task)

    def _interaction_issues(assembled):
        """实际走一遍播放器会执行的导航/步骤/披露 (精炼 §7.2/RF-15):
        每页步骤的 target_ref 必须能解析到素材的变化/目标/坐标,
        completion 引用的步骤必须存在, 练习页必须有教师条目。
        只扫描动作白名单不算交互检查, 这里逐项解析引用。"""
        import re as _re
        issues = []
        materials = assembled["materials"] or {}
        teacher_slides = ((assembled["teacher"] or {}).get("slides") or {})
        coord_re = _re.compile(r"^[A-Ha-h](?:[1-9]|1[0-9])$")
        for lesson in assembled["deck"].get("lessons") or []:
            for slide in lesson.get("slides") or []:
                slide_id = slide.get("slide_id") or ""
                material = materials.get(str(slide.get("board_ref") or "")) or {}
                variations = set()
                for variation in material.get("variations") or []:
                    if isinstance(variation, dict) and variation.get("variation_id"):
                        variations.add(str(variation["variation_id"]))
                targets_raw = material.get("targets") or {}
                if isinstance(targets_raw, dict):
                    target_names = set(str(k) for k in targets_raw)
                elif isinstance(targets_raw, list):
                    target_names = {str(t.get("name")) for t in targets_raw
                                    if isinstance(t, dict) and t.get("name")}
                else:
                    target_names = set()
                step_ids = set()
                for step in slide.get("steps") or []:
                    step_id = str(step.get("id") or "")
                    if step_id:
                        step_ids.add(step_id)
                    action = str(step.get("action") or "")
                    target_ref = str(step.get("target_ref") or "")
                    if action == "play_variation":
                        if target_ref not in variations:
                            issues.append({
                                "severity": "error", "issue_id": "interaction_unresolved",
                                "slide_id": slide_id,
                                "evidence_ref": f"步骤 {step_id} 要播放变化 {target_ref or '(空)'}, "
                                                "但素材里没有这个 variation",
                                "suggested_fix": "改 target_ref 为素材已有的 variation_id, 或先补素材变化"})
                    elif action in ("highlight_group", "mark_liberties", "seek_position"):
                        if not (coord_re.match(target_ref) or target_ref in target_names):
                            issues.append({
                                "severity": "error", "issue_id": "interaction_unresolved",
                                "slide_id": slide_id,
                                "evidence_ref": f"步骤 {step_id} 的目标 {target_ref or '(空)'} "
                                                "既不是盘面坐标也不是素材目标名",
                                "suggested_fix": "改成坐标 (如 D6) 或素材 targets 里已有的名字"})
                completion = slide.get("completion") or {}
                for wanted in completion.get("step_ids") or []:
                    if str(wanted) not in step_ids:
                        issues.append({
                            "severity": "error", "issue_id": "interaction_unresolved",
                            "slide_id": slide_id,
                            "evidence_ref": f"完成条件引用了不存在的步骤 {wanted}",
                            "suggested_fix": "改 completion.step_ids 为本页实际步骤 id"})
                # 演示页必须真有变化播放 (用户实测: 素材里定义了变化, 步骤却全是
                # highlight, 学生看不到任何落子过程)。预览按 error 处理。
                if slide.get("type") == "demonstration":
                    actions = [str(st.get("action") or "") for st in slide.get("steps") or []]
                    if "play_variation" not in actions:
                        issues.append({
                            "severity": "error", "issue_id": "interaction_unresolved",
                            "slide_id": slide_id,
                            "evidence_ref": f"演示页 {slide_id} 没有 play_variation 步骤: "
                                            "学生只能看到静态局面, 看不到变化过程",
                            "suggested_fix": "在步骤中加入 play_variation 引用素材已定义的变化 "
                                             "(target_ref 为 variation_id), 再重新预览"})
                if slide.get("type") in ("exercise", "prediction"):
                    entry = teacher_slides.get(slide_id) or {}
                    grading = entry.get("grading") if isinstance(entry.get("grading"), dict) else {}
                    gradable = bool(entry.get("correct_moves") or entry.get("answer")
                                    or grading.get("correct_points")
                                    or grading.get("correct_count") is not None
                                    or grading.get("correct_choice"))
                    if not gradable:
                        issues.append({
                            "severity": "error", "issue_id": "interaction_unresolved",
                            "slide_id": slide_id,
                            "evidence_ref": f"练习页 {slide_id} 没有教师条目 (答案/标准着法缺失), "
                                            "播放器无法判题与披露",
                            "suggested_fix": "为该页补 course-teacher 条目后重新预览"})
                # UI1 互动契约实走 (RF-15 扩展): 类型/判定/选项/转移必须可执行。
                interaction = slide.get("interaction")
                if isinstance(interaction, dict) and interaction:
                    from .course_store import INTERACTION_KINDS as _IK
                    ikind = str(interaction.get("kind") or "")
                    entry = teacher_slides.get(slide_id) or {}
                    grading = entry.get("grading") if isinstance(entry.get("grading"), dict) else {}
                    if ikind not in _IK:
                        issues.append({
                            "severity": "error", "issue_id": "interaction_unresolved",
                            "slide_id": slide_id,
                            "evidence_ref": f"互动类型 {ikind or '(空)'} 不在能力目录内, "
                                            "播放器会拒绝执行",
                            "suggested_fix": "调用 list_interactions 查看目录后改用合法 kind"})
                    else:
                        need = {"single_move": bool(entry.get("correct_moves") or entry.get("answer")),
                                "mark_points": bool(grading.get("correct_points")),
                                "count_prediction": grading.get("correct_count") is not None,
                                "choice_prediction": bool(grading.get("correct_choice"))}.get(ikind, True)
                        if ikind in ("single_move", "mark_points", "count_prediction",
                                     "choice_prediction") and not need:
                            issues.append({
                                "severity": "error", "issue_id": "interaction_unresolved",
                                "slide_id": slide_id,
                                "evidence_ref": f"互动 {ikind} 缺教师侧判定定义, 预览无法执行判题",
                                "suggested_fix": "按 list_interactions 示例补 teacher 条目/grading"})
                        if ikind == "choice_prediction":
                            opts = ((interaction.get("input") or {}).get("options") or [])
                            ids = [str(o.get("id")) for o in opts if isinstance(o, dict)]
                            if str(grading.get("correct_choice") or "") not in ids:
                                issues.append({
                                    "severity": "error", "issue_id": "interaction_unresolved",
                                    "slide_id": slide_id,
                                    "evidence_ref": "选项判定的 correct_choice 不在 input.options 里",
                                    "suggested_fix": "让 correct_choice 与 options 的 id 对齐"})
                        transitions = interaction.get("transitions") or {}
                        for key in ("correct", "retryable", "unknown"):
                            if transitions.get(key) not in (None, "next", "retry", "ask-coach", "stay"):
                                issues.append({
                                    "severity": "error", "issue_id": "interaction_unresolved",
                                    "slide_id": slide_id,
                                    "evidence_ref": f"转移 {key}={transitions.get(key)} 不受支持",
                                    "suggested_fix": "首版只支持 next/retry/ask-coach/stay"})
        return issues

    def tool_course_preview(args, allow):
        task = task_of(allow)
        assembled = _assemble_or_error(task)
        current_hash = assembled_hash(_course_rows(task))
        existing = receipt(task["task_id"], "preview")
        if existing is not None and (existing.get("meta") or {}).get("status") == "ready" \
                and (existing.get("meta") or {}).get("assembled_hash") == current_hash \
                and receipt_contract_status(existing, task) == "current":
            cached = existing.get("content") or {}
            return {"status": "ready", "summary": "组装与契约未变更, 复用既有预览回执",
                    "reused": True,
                    "validation_ref": f"{existing['artifact_id']}@v{existing['revision']}",
                    "slides": cached.get("slides") or [],
                    "issues": cached.get("issues") or [],
                    "structure_review": "performed", "interaction_review": "performed",
                    "visual_review": "not_performed",
                    "capability_limits": ["未读取渲染图: 没有完成视觉审查"]}
        bundle_report = verify_bundle(_bundle_of(assembled))
        review = review_deck(assembled["spec"], assembled["deck"], assembled["teacher"],
                             assembled["materials"], strict=quality_strict(task))
        interaction_issues = _interaction_issues(assembled)
        plan = check_derivation_plan(
            assembled["spec"], assembled.get("blueprint"),
            outline=assembled["outline"], deck=assembled["deck"],
            materials=assembled["materials"], strict=quality_strict(task))
        issues = list(bundle_report.get("issues") or []) + list(review.get("issues") or []) \
            + interaction_issues + list(plan["issues"])
        repair_operations = blueprint_repair_operations(
            issues, assembled.get("blueprint"))
        errors = [i for i in issues if i.get("severity") != "warning"]
        slides = []
        for lesson in assembled["deck"].get("lessons") or []:
            for slide in lesson.get("slides") or []:
                slides.append({"slide_id": slide.get("slide_id"),
                               "type": slide.get("type"), "title": slide.get("title"),
                               "board_ref": slide.get("board_ref"),
                               "narration_chars": len(slide.get("narration") or ""),
                               "steps": [step.get("action") for step in slide.get("steps") or []],
                               "step_actions_ok": all(
                                   step.get("action") in TEACHING_ACTIONS
                                   for step in slide.get("steps") or [])})
        status = "ready" if not errors else "needs_review"
        meta = {"target_kind": "preview", "status": status,
                "assembled_hash": current_hash, "visual_review": "not_performed",
                "structure_review": "performed", "interaction_review": "performed",
                "interaction_issues": len(interaction_issues),
                "summary": f"预览检查 {status}: {len(slides)} 页, {len(errors)} 个错误级问题 "
                           f"(交互问题 {len(interaction_issues)} 个)"}
        saved = save_receipt(task, "preview",
                             {"schema": "llmboard.course-preview.v2", "status": status,
                              "issues": issues, "repair_operations": repair_operations,
                              "derivation_plan": {"status": plan["status"],
                                                  "issues": plan["issues"]},
                              "slides": slides,
                              "structure_review": "performed",
                              "interaction_review": "performed",
                              "interaction_issues_list": interaction_issues,
                              "visual_review": "not_performed"}, meta)
        return {"status": status, "summary": meta["summary"],
                "validation_ref": f"{saved['artifact_id']}@v{saved['revision']}",
                "slides": slides, "issues": issues,
                "repair_operations": repair_operations,
                "structure_review": "performed", "interaction_review": "performed",
                "visual_review": "not_performed",
                "capability_limits": ["实际走查了步骤引用/完成条件/练习披露 (交互), "
                                      "未读取渲染图: 没有完成视觉审查"]}

    def _find_published(course_id, task_id, current_hash):
        if courses is None:
            return None
        try:
            versions = courses.versions(course_id)
        except Exception:                        # noqa: BLE001
            return None
        for version in versions:
            try:
                bundle = courses.bundle(course_id, version)
            except Exception:                    # noqa: BLE001
                continue
            generation = (bundle.manifest or {}).get("generation") or {}
            if generation.get("agent_task_id") == task_id and \
                    generation.get("assembled_hash") == current_hash:
                try:
                    if courses.publication(course_id, bundle.version).get("status") != "ready":
                        continue
                except Exception:                # noqa: BLE001
                    continue
                return {"course_id": course_id, "version": bundle.version}
        return None

    def tool_course_publish(args, allow):
        task = task_of(allow)
        if "publish_new_course_version" not in (task.get("allowed_effects") or []):
            return {"status": "error", "code": "provider_error",
                    "summary": "当前任务不允许发布课程", "recoverable": False}
        assembled = assemble(task)
        spec = assembled["spec"]
        rows = _course_rows(task)
        current_hash = assembled_hash(rows)
        slide_count = len(_bundle_of(assembled).slides())
        author = getattr(api(), "author", None) if api() else None
        base_bundle = None
        constraints = task.get("constraints") or {}
        base_version = constraints.get("base_version")
        if base_version and courses is not None:
            try:
                base_bundle = courses.bundle(spec.course_id, int(base_version))
            except Exception:                    # noqa: BLE001
                base_bundle = None
        if base_bundle is not None:
            base_version = base_bundle.version
        # 修订范围在提交前算 (精炼 §3.2 第5项): 对基线逐页比对, 超出指定页直接拒。
        changed_pre = None
        if base_bundle is not None:
            base_slides = {s.get("slide_id"): s for s in base_bundle.slides()}
            new_slides_pre = {s.get("slide_id"): s for s in _bundle_of(assembled).slides()}
            changed_pre = sorted(
                [sid for sid, slide in new_slides_pre.items()
                 if base_slides.get(sid) != slide]
                + [sid for sid in base_slides if sid not in new_slides_pre])
        check = evaluate_pre_commit(
            task, store, "course",
            expected_revision=args.get("expected_task_revision"),
            rows=rows, slide_count=slide_count, course_id=spec.course_id,
            base_version=base_version, changed_slide_ids=changed_pre,
            courses=courses)
        if not check["ok"]:
            return {"status": "error", "code": check["code"],
                    "summary": check["detail"], "recoverable": True,
                    "adjustments": ["先 task_get 重读最新契约; 按当前约束修正草稿后 "
                                    "重新 course_validate/course_preview, 再带最新 "
                                    "expected_task_revision 发布"]}
        # 幂等键绑定任务/目标资源/契约/候选组装/操作语义 (精炼 §8)。
        idempotency_key = sha256_json({
            "task_id": task["task_id"], "effect": "course_publish",
            "course_id": spec.course_id, "contract_hash": check["contract_hash"],
            "assembled_hash": current_hash})
        course_receipt = receipt(task["task_id"], "course")
        validation_ref = (f"{course_receipt['artifact_id']}@v{course_receipt['revision']}"
                          if course_receipt else "")

        def finalize_publication(pub, version, bundle_status="ready"):
            merged_result = dict((store.agent_task(task["task_id"]) or {}).get("result") or {})
            merged_result["published_course"] = {
                "course_id": spec.course_id, "version": int(version),
                "base_version": base_version, "bundle_status": bundle_status,
                "publication_id": pub["publication_id"] if pub else "",
                "receipt_meta": {"changed_slide_ids": changed_pre or [],
                                 "assembled_hash": current_hash,
                                 "contract_hash": check["contract_hash"],
                                 "validation_ref": validation_ref}}
            with store.transaction() as conn:
                conn.execute(
                    "UPDATE agent_publications SET status = 'committed', result = ?,"
                    " updated_at = ? WHERE publication_id = ?",
                    (json.dumps({"course_id": spec.course_id, "version": int(version),
                                 "status": bundle_status},
                                ensure_ascii=False), now_ts(), pub["publication_id"]))
                conn.execute(
                    "UPDATE agent_tasks SET result = ?, updated_at = ? WHERE task_id = ?",
                    (json.dumps(merged_result, ensure_ascii=False), now_ts(),
                     task["task_id"]))
            event(task["task_id"], "artifact.patched",
                  {"op": "publish", "course_id": spec.course_id, "version": int(version)})
            return {"status": "published" if bundle_status == "ready" else "needs_review",
                    "summary": f"已发布 {spec.course_id} v{int(version)} ({bundle_status})",
                    "course_id": spec.course_id, "version": int(version),
                    "bundle_status": bundle_status,
                    "changed_slide_ids": changed_pre or []}

        existing_pub = store.publication_by_key(idempotency_key)
        if existing_pub is not None and existing_pub.get("status") == "committed":
            version = int(existing_pub["version"])
            current_result = (store.agent_task(task["task_id"]) or {}).get("result") or {}
            published_now = current_result.get("published_course") or {}
            if published_now.get("course_id") == spec.course_id \
                    and int(published_now.get("version") or -1) == version:
                return {"status": "published",
                        "summary": "同一组装已发布过, 返回既有版本 (幂等)",
                        "course_id": spec.course_id, "version": version,
                        "idempotent": True}
            return {**finalize_publication(existing_pub, version), "idempotent": True}
        already = _find_published(spec.course_id, task["task_id"], current_hash)
        if already is not None and existing_pub is None:
            return {"status": "published", "summary": "同一组装已发布过, 返回既有版本 (幂等)",
                    "course_id": already["course_id"], "version": already["version"],
                    "idempotent": True}

        # 预留版本号: 目录扫描 + 已预留未提交版本一起考虑, 并发预留不重号。
        if existing_pub is not None and existing_pub.get("status") == "prepared":
            pub = existing_pub
            version = int(pub["version"])
            # 上次已提交落库但回执没写完: 直接补完后返回同一版本 (RF-03)。
            row = store.course_version(spec.course_id, version)
            if row is not None and row.get("status") == "ready":
                return {**finalize_publication(pub, version, row.get("status")),
                        "idempotent": True}
        else:
            versions = list(courses.versions(spec.course_id)) if courses else []
            prepared_versions = [int(item["version"]) for item in
                                 store.publications(course_id=spec.course_id)
                                 if item.get("status") == "prepared"]
            version = max(versions + prepared_versions + [0]) + 1
            try:
                pub, _created = store.reserve_publication(
                    task["task_id"], spec.course_id, version, idempotency_key,
                    contract_hash=check["contract_hash"],
                    assembled_hash=current_hash)
            except Exception:                    # noqa: BLE001 - 并发同键预留: 复用既有行
                pub = store.publication_by_key(idempotency_key)
                if pub is None:
                    raise
            version = int(pub["version"])

        spec.generation_config = {**dict(spec.generation_config or {}),
                                  "source": "builtin-coach",
                                  "model": str((allow.get("model_config") or {}).get("model") or ""),
                                  "agent_task_id": task["task_id"],
                                  "assembled_hash": current_hash,
                                  "contract_hash": check["contract_hash"],
                                  "run_id": allow.get("run_id") or ""}
        review = review_deck(spec, assembled["deck"], assembled["teacher"],
                             assembled["materials"], strict=quality_strict(task),
                             blueprint=assembled.get("blueprint"))
        verification_for_bundle = {"status": "ready" if review["status"] == "ready"
                                   else "needs_review",
                                   "material_verification": assembled["verification"],
                                   "review": review}
        if author is not None:
            bundle = author._build_bundle(spec, assembled["deck"], assembled["teacher"],
                                          assembled["materials"], version,
                                          assembled["verification"], review,
                                          base=base_bundle,
                                          blueprint=assembled.get("blueprint"))
        else:
            bundle = _bundle_of(assembled, version)
            bundle.manifest.update({"version": version,
                                    "generation": dict(spec.generation_config),
                                    "concept_ids": list(spec.concept_ids),
                                    "prerequisites": list(spec.prerequisites),
                                    "spec": spec.to_dict()})
            if assembled.get("blueprint") is not None:
                bundle.manifest["blueprint"] = assembled["blueprint"]
            bundle.verification = verification_for_bundle
        course_store = getattr(courses, "courses", None) if courses is not None else None
        if course_store is None or not hasattr(course_store, "stage_bundle"):
            # 无两阶段能力的课程存储 (替身对象) 回退旧直写路径。
            if assembled["evidence_required"] and author is not None:
                author._record_evidence(spec, assembled["materials"])
            published = courses.write_bundle(bundle, status="ready")
            return finalize_publication(pub, bundle.version, published.get("status"))
        staging_name = pub["publication_id"]
        course_store.stage_bundle(bundle, staging_name)
        # 最终窗口再核对一次 (精炼 §3.4/RF-02): 准备期间取消/改约束/改草稿 -> 废弃准备。
        recheck = evaluate_pre_commit(
            store.agent_task(task["task_id"]), store, "course",
            expected_revision=int((store.agent_task(task["task_id"]) or {}).get("revision") or 0),
            rows=_course_rows(task), slide_count=slide_count,
            course_id=spec.course_id, base_version=base_version,
            changed_slide_ids=changed_pre, courses=courses)
        # 注意: recheck 用当前 revision 校验契约/回执绑定是否仍成立; 若用户刚改过
        # 约束, 契约哈希已变, 回执绑定失效 -> 在此拒绝且不产生版本。
        if not recheck["ok"] or recheck["contract_hash"] != check["contract_hash"]:
            store.update_publication(pub["publication_id"], status="abandoned")
            course_store.discard_staging(spec.course_id, staging_name)
            return {"status": "error", "code": "revision_conflict",
                    "summary": "提交窗口内任务契约或草稿已变, 本次发布已废弃 (未产生版本)",
                    "recoverable": True,
                    "adjustments": ["重新 task_get 并按最新约束验证/预览后重试发布"]}
        published = course_store.commit_staged(bundle, staging_name, status="ready")
        if courses is not None and hasattr(courses, "_index"):
            courses._index = None
        if assembled["evidence_required"] and author is not None:
            try:
                author._record_evidence(spec, assembled["materials"])
            except Exception:                    # noqa: BLE001 - 证据登记不挡发布结果
                pass
        return finalize_publication(pub, bundle.version, published.get("status"))

    # ------------------------------------------------------------ 载入基线 (局部修订入口)
    def tool_load_course_draft(args, allow):
        """把已发布课程版本复制为本任务草稿 (规格/页面/教师材料/素材), 供局部补丁。

        基线版本本身不改动; 后续发布生成新版本, 旧 Enrollment 仍绑定原版本 (§5.3/AG-03)。
        """
        task = task_of(allow)
        require_write(task)
        constraints = task.get("constraints") or {}
        course_id = str(args.get("course_id") or constraints.get("course_id") or "").strip()
        if not course_id:
            _err("load_course_draft 需要 course_id")
        version = args.get("version") or constraints.get("base_version")
        try:
            bundle = courses.bundle(course_id, int(version) if version else None)
        except Exception as exc:                 # noqa: BLE001
            _err(f"课程版本不存在: {course_id} v{version or '(最新)'}: {exc}")
        manifest = bundle.manifest or {}
        spec_content = manifest.get("spec") or {
            "course_id": course_id, "title": manifest.get("title") or course_id,
            "goal": manifest.get("goal") or "",
            "concept_ids": list(manifest.get("concept_ids") or []),
            "prerequisites": list(manifest.get("prerequisites") or []),
            "slide_range": manifest.get("slide_range")
            or [len(bundle.slides()), len(bundle.slides())]}
        saved = []
        for artifact_id, kind, content in (
                ("course-spec", "course-spec", spec_content),
                ("course-deck", "course-deck", bundle.deck),
                ("course-teacher", "course-teacher", bundle.teacher)):
            row = store.save_draft(task["task_id"], artifact_id, kind=kind,
                                   content=copy.deepcopy(content),
                                   producer_run_id=allow.get("run_id"), meta={})
            saved.append({"artifact_id": artifact_id, "revision": row["revision"]})
        for material_id in sorted(bundle.materials):
            row = store.save_draft(task["task_id"], str(material_id), kind="material",
                                   content=copy.deepcopy(bundle.materials[material_id]),
                                   producer_run_id=allow.get("run_id"), meta={})
            saved.append({"artifact_id": str(material_id), "revision": row["revision"]})
        # 蓝图一并载入供增量修订: 基线有蓝图用原蓝图, 旧版本按页面派生脚手架。
        base_blueprint = manifest.get("blueprint")
        if not base_blueprint:
            try:
                base_blueprint = derive_blueprint_from_outline(
                    CourseSpec.from_dict(spec_content), {}, deck=bundle.deck,
                    materials=bundle.materials)
            except Exception:                    # noqa: BLE001
                base_blueprint = None
        if base_blueprint:
            row = store.save_draft(task["task_id"], "course-blueprint",
                                   kind="course-blueprint",
                                   content=copy.deepcopy(base_blueprint),
                                   producer_run_id=allow.get("run_id"), meta={})
            saved.append({"artifact_id": "course-blueprint", "revision": row["revision"]})
        event(task["task_id"], "artifact.patched",
              {"op": "load_course_draft", "course_id": course_id,
               "version": bundle.version})
        return {"status": "ok",
                "summary": f"已把 {course_id} v{bundle.version} 复制为任务草稿",
                "course_id": course_id, "version": bundle.version,
                "slide_ids": [s.get("slide_id") for s in bundle.slides()],
                "material_ids": sorted(bundle.materials),
                "drafts": saved,
                "adjustments": ["基线版本未改动, 后续修订只作用于草稿, 发布时生成新版本"]}

    # ------------------------------------------------------------ 训练安排
    def resolve_evidence_ref(ref, learner):
        """把一条 evidence_ref 解析为真实来源 (精炼 §5.1)。

        返回 {ok, type, id, performance, metrics, content_hash, detail}。
        performance=True 只给学习事件/作答记录/统计快照; 概念 ID 与用户自述
        只证明知识点被引用/被陈述, 不能充当"做错过这些题"的表现证据。
        未知字符串、不存在的 ID、别的学习者的数据一律 ok=False。
        """
        def fail(detail, ref_type="", ref_id=""):
            return {"ok": False, "type": ref_type, "id": ref_id, "performance": False,
                    "metrics": {}, "content_hash": "", "detail": detail,
                    "ref": ref}
        ref_type, ref_id = "", ""
        if isinstance(ref, dict):
            ref_type = str(ref.get("type") or "").strip()
            ref_id = str(ref.get("id") or ref.get("concept_id") or ref.get("event_id")
                         or ref.get("snapshot_id") or "").strip()
        elif isinstance(ref, str):
            text = ref.strip()
            if text.startswith("learning_event:"):
                ref_type, ref_id = "learning_event", text.split(":", 1)[1].strip()
            elif text.startswith("concept:") or text.startswith("concept_progress:"):
                ref_type, ref_id = "concept_progress", text.split(":", 1)[1].strip()
            elif text.startswith("snapshot:") or text.startswith("observation_snapshot:"):
                ref_type, ref_id = "observation_snapshot", text.split(":", 1)[1].strip()
            elif text.startswith("problem:"):
                ref_type, ref_id = "problem_answer", text.split(":", 1)[1].strip()
            elif text.startswith("user_statement:") or text.startswith("user:"):
                return {"ok": True, "type": "user_statement",
                        "id": text.split(":", 1)[1].strip(), "performance": False,
                        "metrics": {}, "content_hash": "", "ref": ref,
                        "detail": "用户自述 (按自述归因, 不是实测表现)"}
            elif store.learning_event(text) is not None:
                ref_type, ref_id = "learning_event", text
            else:
                rows = [row for row in store.concept_progress(learner)
                        if row.get("concept_id") == text]
                if rows:
                    ref_type, ref_id = "concept_progress", text
                else:
                    return fail(f"引用无法解析为真实来源: {text!r} "
                                "(不存在的学习事件/快照, 或只是编造的标签)")
        else:
            return fail(f"evidence_ref 必须是字符串或对象, 得到 {type(ref).__name__}")
        if ref_type == "learning_event":
            event = store.learning_event(ref_id)
            if event is None:
                return fail(f"学习事件不存在: {ref_id}", ref_type, ref_id)
            if str(event.get("learner_id") or "") != str(learner):
                return fail(f"学习事件 {ref_id} 不属于当前学习者", ref_type, ref_id)
            metrics = {}
            for concept_id in event.get("concept_ids") or []:
                metrics[str(concept_id)] = {
                    "attempts": 1,
                    "correct": 1 if event.get("correct") else 0}
            return {"ok": True, "type": ref_type, "id": ref_id, "performance": True,
                    "metrics": metrics,
                    "content_hash": sha256_json(
                        {"event_id": ref_id, "kind": event.get("kind"),
                         "correct": event.get("correct"),
                         "concept_ids": event.get("concept_ids") or []}),
                    "ref": ref, "detail": f"真实学习事件 ({event.get('kind')})"}
        if ref_type == "concept_progress":
            row = next((item for item in store.concept_progress(learner)
                        if item.get("concept_id") == ref_id), None)
            if row is None:
                return fail(f"没有该知识点的学习进度记录: {ref_id}", ref_type, ref_id)
            return {"ok": True, "type": ref_type, "id": ref_id, "performance": False,
                    "metrics": {ref_id: {"attempts": int(row.get("attempts") or 0),
                                         "correct": int(row.get("first_correct") or 0)}},
                    "content_hash": sha256_json(row), "ref": ref,
                    "detail": "知识点表现汇总 (引用本身不等于表现证据)"}
        if ref_type == "observation_snapshot":
            row = store.evidence(ref_id)
            if row is None or row.get("kind") != "observation_snapshot":
                return fail(f"观察快照不存在: {ref_id}", ref_type, ref_id)
            verification = row.get("verification") or {}
            if str(verification.get("learner_id") or learner) != str(learner):
                return fail(f"观察快照 {ref_id} 不属于当前学习者", ref_type, ref_id)
            return {"ok": True, "type": ref_type, "id": ref_id, "performance": True,
                    "metrics": dict(verification.get("metrics") or {}),
                    "content_hash": str(verification.get("content_hash")
                                        or row.get("content_hash") or ""),
                    "ref": ref, "detail": "统计观察快照 (服务端取数, 含口径与时点)"}
        if ref_type == "problem_answer":
            matched = []
            for event in store.learning_events(learner, limit=500):
                payload = event.get("payload") or {}
                if str(payload.get("problem_id") or "") == ref_id:
                    matched.append(event)
            if not matched:
                return fail(f"没有该题目的作答记录: {ref_id}", ref_type, ref_id)
            metrics = {}
            for event in matched:
                for concept_id in event.get("concept_ids") or []:
                    slot = metrics.setdefault(str(concept_id),
                                              {"attempts": 0, "correct": 0})
                    slot["attempts"] += 1
                    slot["correct"] += 1 if event.get("correct") else 0
            return {"ok": True, "type": ref_type, "id": ref_id, "performance": True,
                    "metrics": metrics,
                    "content_hash": sha256_json([e.get("event_id") for e in matched]),
                    "ref": ref, "detail": f"{len(matched)} 条真实作答记录"}
        if ref_type == "user_statement":
            return {"ok": True, "type": ref_type, "id": ref_id, "performance": False,
                    "metrics": {}, "content_hash": "", "ref": ref,
                    "detail": "用户自述 (按自述归因, 不是实测表现)"}
        return fail(f"不支持的证据引用类型: {ref_type or '(空)'}", ref_type, ref_id)

    def _training_rows(task, artifact_id=""):
        drafts = fresh_drafts(task["task_id"])
        plans = [row for row in drafts.values() if row.get("kind") == "training_plan"]
        if artifact_id:
            plans = [row for row in plans if row["artifact_id"] == artifact_id]
        return sorted(plans, key=lambda r: r["artifact_id"])

    def tool_training_validate(args, allow):
        task = task_of(allow)
        rows = _training_rows(task, str(args.get("artifact_id") or ""))
        if not rows:
            _err("没有 training_plan 草稿: 先用 draft_create 写训练安排")
        row = rows[0]
        content = row.get("content") or {}
        issues = []
        days = content.get("days")
        if not isinstance(days, list) or not days:
            issues.append({"severity": "error",
                           "evidence_ref": "训练安排没有 days 列表",
                           "suggested_fix": "按天列出训练项, 每项引用学习证据"})
        constraints = task.get("constraints") or {}
        expected_days = constraints.get("days")
        if expected_days and isinstance(days, list) and len(days) != int(expected_days):
            issues.append({"severity": "error",
                           "evidence_ref": f"安排了 {len(days)} 天, 用户要求 {expected_days} 天",
                           "suggested_fix": "调整天数到用户要求"})
        # 证据口径 (精炼 §5.1): 默认 basis=performance, 每项必须引用可解析的
        # 真实表现来源; 只有 Task 约定 evidence_basis=user_goal 时才允许无表现
        # 证据的基础安排, 且回执明确标为"尚未依据表现个性化"。
        basis = str(content.get("basis") or constraints.get("evidence_basis")
                    or "performance")
        user_goal_allowed = str(constraints.get("evidence_basis") or "") == "user_goal"
        if basis == "user_goal" and not user_goal_allowed:
            issues.append({"severity": "error",
                           "evidence_ref": "安排声称按用户目标 (无表现证据), "
                                           "但任务要求依据真实表现",
                           "suggested_fix": "先取真实学习表现再写安排, 或请用户把任务改为 user_goal 口径"})
            basis = "performance"
        learner = str(task.get("learner_id") or learner_id)
        resolved_cache = {}
        bindings = []
        snapshot_refs = []

        def resolve_cached(ref):
            key = json.dumps(ref, ensure_ascii=False, sort_keys=True) \
                if isinstance(ref, (dict, list)) else str(ref)
            if key not in resolved_cache:
                resolved_cache[key] = resolve_evidence_ref(ref, learner)
            return resolved_cache[key]

        def note_binding(resolved):
            entry = {"ref": resolved.get("ref"), "type": resolved.get("type"),
                     "id": resolved.get("id"),
                     "content_hash": resolved.get("content_hash") or ""}
            if entry not in bindings:
                bindings.append(entry)
            if resolved.get("type") == "observation_snapshot" \
                    and resolved.get("id") not in snapshot_refs:
                snapshot_refs.append(resolved.get("id"))

        plan_refs = content.get("evidence_refs") or []
        for day_index, day in enumerate(days or [], 1):
            items = (day or {}).get("items") or []
            if not items:
                issues.append({"severity": "error",
                               "evidence_ref": f"第 {day_index} 天没有训练项",
                               "suggested_fix": "给这一天安排具体训练项"})
            for item in items:
                if not isinstance(item, dict) or not (item.get("title") or item.get("step")):
                    issues.append({"severity": "error",
                                   "evidence_ref": f"第 {day_index} 天有一项没有标题",
                                   "suggested_fix": "写清这一项练什么"})
                    continue
                refs = item.get("evidence_refs") or plan_refs
                if basis == "user_goal":
                    for ref in refs or []:
                        resolved = resolve_cached(ref)
                        if not resolved["ok"]:
                            issues.append({"severity": "error",
                                           "evidence_ref": f"训练项「{item.get('title')}」"
                                                           f"引用无法解析: {resolved['detail']}",
                                           "suggested_fix": "删掉编造的引用, 或换成真实事件/快照"})
                        else:
                            note_binding(resolved)
                    continue
                if not refs:
                    issues.append({"severity": "error",
                                   "evidence_ref": f"训练项「{item.get('title')}」没有引用学习证据",
                                   "suggested_fix": "先查学习数据 (get_learner_summary / "
                                                    "learning_snapshot), 把返回的真实 "
                                                    "event_id 或 snapshot:<id> 写进 evidence_refs, "
                                                    "不要凭空编造表现"})
                    continue
                resolved_refs = []
                for ref in refs:
                    resolved = resolve_cached(ref)
                    resolved_refs.append(resolved)
                    if not resolved["ok"]:
                        issues.append({"severity": "error",
                                       "evidence_ref": f"训练项「{item.get('title')}」"
                                                       f"引用无法解析: {resolved['detail']}",
                                       "suggested_fix": "换成 get_learner_summary 返回的真实 "
                                                        "event_id 或 learning_snapshot 的 "
                                                        "snapshot:<id>, 不要编造 id"})
                    else:
                        note_binding(resolved)
                if any(item_ok["ok"] for item_ok in resolved_refs) and not any(
                        item_ok["ok"] and item_ok.get("performance")
                        for item_ok in resolved_refs):
                    issues.append({"severity": "error",
                                   "evidence_ref": f"训练项「{item.get('title')}」只有知识点/自述引用, "
                                                   "没有真实表现证据",
                                   "suggested_fix": "引用真实学习事件或统计快照快照支持表现结论; "
                                                    "没有表现数据时不能谎称已分析弱项"})
                # 结构化观察必须与真实数据一致 (精炼 §5.4/RF-08)。
                observation = item.get("observation")
                if isinstance(observation, dict) and observation:
                    concept_id = str(observation.get("concept_id") or "")
                    metrics = {}
                    for resolved in resolved_refs:
                        if resolved["ok"]:
                            metrics.update(resolved.get("metrics") or {})
                    truth = metrics.get(concept_id) or {}
                    for claim_key, truth_key in (("attempts", "attempts"),
                                                 ("correct", "correct"),
                                                 ("correct_count", "correct")):
                        if claim_key in observation and truth_key in truth \
                                and observation.get(claim_key) is not None \
                                and int(observation[claim_key]) != int(truth[truth_key]):
                            issues.append({"severity": "error",
                                           "evidence_ref": f"训练项「{item.get('title')}」声称"
                                                           f" {concept_id} {claim_key}="
                                                           f"{observation[claim_key]}, "
                                                           f"真实数据是 {truth[truth_key]}",
                                           "suggested_fix": "按引用来源的真实次数/对错写表现结论"})
                    if "accuracy" in observation and truth.get("attempts"):
                        real_accuracy = (int(truth.get("correct") or 0)
                                         / int(truth["attempts"]))
                        try:
                            claimed = float(observation["accuracy"])
                        except (TypeError, ValueError):
                            claimed = None
                        if claimed is not None and abs(claimed - real_accuracy) > 0.01:
                            issues.append({"severity": "error",
                                           "evidence_ref": f"训练项「{item.get('title')}」声称"
                                                           f" {concept_id} 正确率 {claimed}, "
                                                           f"真实数据是 {real_accuracy:.2f}",
                                           "suggested_fix": "正确率从引用来源的结构化指标取得, 不要手填"})
        if not issues and is_learning_plan(task):
            try:
                api().planner.prepare_goal(task, content)
            except (CoachError, GameError, ValueError, TypeError) as exc:
                issues.append({"severity": "error", "evidence_ref": str(exc),
                               "suggested_fix": "核对已发布课程版本、题库 ID、日期和当前进度后修订。"})
        status = "ready" if not issues else "needs_review"
        meta = {"target_kind": "training_plan", "status": status,
                "bindings": [f"{row['artifact_id']}@{row['revision']}:{row.get('content_hash') or ''}"],
                "evidence_bindings": bindings,
                "source_snapshot_refs": snapshot_refs,
                "evidence_basis": "user_goal" if basis == "user_goal" else "performance",
                "summary": f"训练安排验证 {status}, {len(issues)} 个问题"}
        saved = save_receipt(task, "training_plan",
                             {"schema": "llmboard.training-plan-validation.v2",
                              "status": status, "issues": issues,
                              "evidence_basis": meta["evidence_basis"],
                              "evidence_bindings": bindings,
                              "source_snapshot_refs": snapshot_refs}, meta)
        limits = []
        if basis == "user_goal":
            limits.append("尚未依据表现个性化: 本安排只按用户目标生成, 没有真实表现证据")
        limits.append("证据真实只说明引用可核对, 不证明训练安排科学有效")
        return {"status": status, "summary": meta["summary"],
                "validation_ref": f"{saved['artifact_id']}@v{saved['revision']}",
                "artifact_id": row["artifact_id"], "revision": row["revision"],
                "issues": issues, "evidence_bindings": bindings,
                "capability_limits": limits}

    def tool_training_publish(args, allow):
        task = task_of(allow)
        if "finalize_training_plan" not in (task.get("allowed_effects") or []):
            return {"status": "error", "code": "provider_error",
                    "summary": "当前任务不允许定稿训练安排", "recoverable": False}
        rows = _training_rows(task, str(args.get("artifact_id") or ""))
        if not rows:
            _err("没有 training_plan 草稿")
        row = rows[0]
        # 精炼 §3.2: 定稿同样走统一预提交 (mandatory revision + 契约绑定 +
        # 证据绑定回执), 不能因为只定稿一个草稿就遗漏这些条件。
        check = evaluate_pre_commit(
            task, store, "training",
            expected_revision=args.get("expected_task_revision"),
            rows=[row])
        if not check["ok"]:
            return {"status": "error", "code": check["code"],
                    "summary": check["detail"], "recoverable": True,
                    "adjustments": ["先 task_get 重读最新契约; 按当前约束重新 "
                                    "training_validate 后, 带最新 expected_task_revision 定稿"]}
        done = receipt(task["task_id"], "training_plan")
        meta = dict(row.get("meta") or {})
        meta.update({"status": "published", "published_at": now_ts(),
                     "validation_ref": f"{done['artifact_id']}@v{done['revision']}"})
        # 短事务内再次核对任务版本/取消状态后一起落定稿与任务结果 (CAS)。
        published = {"artifact_id": row["artifact_id"], "revision": row["revision"]}
        prepared = None
        if is_learning_plan(task):
            previous = (task.get("result") or {}).get("published_training_plan") or {}
            if previous.get("plan_id"):
                if previous["artifact_id"] == row["artifact_id"] and previous["revision"] == row["revision"]:
                    return {"status": "published", **previous}
                _err("本轮已有方案，后续调整请从最新方案开始")
            prepared = api().planner.prepare_goal(task, row["content"])
        with store.transaction() as conn:
            current = conn.execute(
                "SELECT revision, status FROM agent_tasks WHERE task_id = ?",
                (task["task_id"],)).fetchone()
            if current is None or int(current[0]) != int(check["task"]["revision"]) \
                    or current[1] == "cancelled":
                return {"status": "error", "code": "revision_conflict",
                        "summary": "定稿窗口内任务已变 (取消或改约束), 旧安排不能定稿",
                        "recoverable": True,
                        "adjustments": ["重读任务并重新验证后再定稿"]}
            conn.execute("UPDATE draft_artifacts SET meta = ?, updated_at = ?"
                         " WHERE task_id = ? AND artifact_id = ? AND revision = ?",
                         (json.dumps(meta, ensure_ascii=False), now_ts(),
                          task["task_id"], row["artifact_id"], int(row["revision"])))
            if prepared:
                published.update(api().planner.save(
                    conn, prepared, task["thread_id"], allow["run_id"], task_id=task["task_id"],
                    title=task["constraints"]["learning_topic"] + " · 学习方案",
                    evidence=row["content"].get("evidence_refs")))
            merged = dict((check["task"].get("result") or {}))
            merged["published_training_plan"] = published
            conn.execute("UPDATE agent_tasks SET result = ?, updated_at = ?"
                         " WHERE task_id = ?",
                         (json.dumps(merged, ensure_ascii=False), now_ts(),
                          task["task_id"]))
        return {"status": "published", "summary": "训练安排已定稿保存", **published}

    # ------------------------------------------------------------ 委派 (异步子任务)
    def tool_delegate_course(args, allow):
        task = task_of(allow)
        goal = str(args.get("goal") or args.get("title") or "").strip()
        if not goal:
            _err("delegate_course_generation 需要 goal")
        # 精炼 §4.1: 子任务有效授权必须是父授权的子集。父任务没有发布效果时
        # 直接报 task_scope_conflict, 不启动一个必然越界的作者子任务。
        parent_effects = set(task.get("allowed_effects") or [])
        for needed in ("publish_new_course_version", "write_task_drafts"):
            if needed not in parent_effects:
                return {"status": "error", "code": "task_scope_conflict",
                        "summary": f"父任务没有 {needed} 效果, 不能委派需要该效果的课程子任务; "
                                   "子任务不能通过委派扩大授权范围",
                        "recoverable": True,
                        "parent_allowed_effects": sorted(parent_effects),
                        "adjustments": ["在父任务授权范围内自己用草稿工具完成可做的工作, "
                                        "或请用户用明确的生成请求新建作者任务"]}
        depth = int(task.get("depth") or 0)
        if depth >= 2:
            return {"status": "error", "code": "provider_error",
                    "summary": "委派深度已达上限 (2)", "recoverable": True,
                    "capability_limits": ["首版子任务深度上限为 2"]}
        siblings = [t for t in store.agent_tasks(learner_id=learner_id, limit=200)
                    if t.get("parent_task_id") == task["task_id"]
                    and t.get("status") in ("queued", "running", "waiting_task", "waiting_user")]
        if len(siblings) >= 2:
            return {"status": "error", "code": "provider_error",
                    "summary": "同一父任务已有 2 个子任务在运行", "recoverable": True}
        fields = {"intent": "author_course", "goal": goal,
                  "title": str(args.get("title") or ""),
                  "course_id": str(args.get("course_id") or ""),
                  "concept_ids": args.get("concept_ids") or [],
                  "prerequisites": args.get("prerequisites") or [],
                  "slide_range": args.get("slide_range") or None,
                  "constraints": {"course_id": str(args.get("course_id") or "")}}
        coach_api = api()
        waiting_on = None
        if coach_api is not None and hasattr(coach_api, "create_agent_task_and_run"):
            extra = {key: fields[key] for key in
                     ("title", "course_id", "concept_ids", "prerequisites",
                      "slide_range") if fields[key] is not None}
            child = coach_api.create_agent_task_and_run(
                intent="author_course", goal=goal, parent_task=task,
                constraints=fields["constraints"],
                extra_request=extra,
                model_config=dict(allow.get("model_config") or {}))
            waiting_on = {"kind": "agent_task", "task_id": child["task_id"],
                          "run_id": child.get("run_id")}
        elif coach_api is not None and hasattr(coach_api, "start_generation"):
            run = coach_api.start_generation(
                {"title": fields["title"], "goal": goal,
                 "concept_ids": fields["concept_ids"],
                 "prerequisites": fields["prerequisites"],
                 "slide_range": fields["slide_range"],
                 "course_id": fields["course_id"] or None,
                 "model_config": dict(allow.get("model_config") or {}),
                 "parent_run_id": allow.get("run_id"),
                 "parent_task_id": task["task_id"]}, wait=0)
            waiting_on = {"kind": "generation_run", "run_id": run["run_id"]}
        else:
            return {"status": "error", "code": "provider_error",
                    "summary": "当前环境不能委派课程子任务", "recoverable": False}
        store.update_agent_task(task["task_id"], status="waiting_task")
        event(task["task_id"], "task.waiting",
              {"reason": "waiting_task", "waiting_on": waiting_on})
        return {"status": "waiting_task",
                "summary": "子任务已启动, 父任务持久等待其完成事件 (不阻塞本请求)",
                "waiting_on": waiting_on, "recoverable": True, "retry_after": 5}

    # ------------------------------------------------------------ 工具发现
    def tool_list_tools(args, allow):
        role = str((allow or {}).get("role") or "coach")
        query = str(args.get("query") or "").strip().lower()
        catalog = registry.catalog(role, agent_role=(allow or {}).get("agent_role"))
        if query:
            catalog = [item for item in catalog
                       if query in item["name"] or query in item["description"].lower()]
        return {"status": "ok", "summary": f"共 {len(catalog)} 个工具可见",
                "tools": catalog,
                "capability_limits": ["工具发现只影响可见性, 不扩大任务允许范围"]}

    def tool_describe_tool(args, allow):
        role = str((allow or {}).get("role") or "coach")
        name = str(args.get("name") or "").strip()
        if not name:
            _err("describe_tool 需要 name")
        return {"status": "ok", "summary": f"工具 {name} 的详细契约",
                **registry.describe(name, role,
                                    agent_role=(allow or {}).get("agent_role"))}

    # ------------------------------------------------------------ 注册
    roles = ("coach", "author", "teacher")
    registry.register("list_tools",
                      "列出当前角色可见的工具精简目录 (按任务渐进发现第一层)。",
                      {"type": "object", "properties": {"query": _STR}},
                      tool_list_tools, roles=roles)
    registry.register("describe_tool",
                      "读取一个工具的详细参数 schema、前置条件与限制。",
                      {"type": "object", "properties": {"name": _STR}, "required": ["name"]},
                      tool_describe_tool, roles=roles)
    registry.register("task_get",
                      "读取当前任务契约、计划、草稿清单、验证回执与完成检查缺口。",
                      {"type": "object", "properties": {}}, tool_task_get, roles=roles)
    registry.register("task_update_plan",
                      "保存/修订本任务的简短计划 (目标、完成条件与允许效果不可由此修改)。",
                      {"type": "object", "properties": {"plan": {"type": "array"}},
                       "required": ["plan"]}, tool_task_update_plan, roles=roles)
    registry.register("task_record_finding",
                      "把一条已核对的发现或失败原因记进任务状态, 供恢复与后续步骤使用。",
                      {"type": "object", "properties": {"kind": _STR, "text": _STR, "ref": _STR},
                       "required": ["kind", "text"]}, tool_task_record_finding, roles=roles)
    registry.register("task_request_user",
                      "只有必要信息无法从已授权数据取得时才请求用户补充, 并进入 waiting_user。",
                      {"type": "object", "properties": {"question": _STR},
                       "required": ["question"]}, tool_task_request_user, roles=roles)
    registry.register("task_complete",
                      "提交完成: 服务端按当前产物版本与验证回执核对, 未达标会返回缺口继续执行。"
                      "只有真正交付时才用默认 purpose; 进度汇报用 purpose=status_update (不计交付)。",
                      {"type": "object", "properties": {
                          "summary": _STR,
                          "purpose": {"type": "string",
                                      "enum": ["substantive_answer", "status_update"]}}},
                      tool_task_complete, roles=roles)
    registry.register("draft_create",
                      "在任务工作区新建一份草稿 (课程规格/大纲/素材/页面/教师材料/训练安排)。",
                      {"type": "object", "properties": {
                          "kind": _STR, "artifact_id": _STR, "content": _OBJ,
                          "source_refs": _ARR_STR, "dependencies": _ARR_STR},
                       "required": ["kind", "content"]},
                      tool_draft_create, roles=roles, writes=True, cost="local")
    registry.register("draft_read",
                      "读取草稿当前或指定版本的内容, 可按路径取片段; 教师材料按披露级别脱敏。",
                      {"type": "object", "properties": {
                          "artifact_id": _STR, "path": _STR, "revision": _INT},
                       "required": ["artifact_id"]}, tool_draft_read, roles=roles)
    registry.register("draft_patch",
                      "按预期版本小步补丁草稿: ops 为 set/delete/append, path 用点路径。"
                      "只改指定片段, 不整份重写。",
                      {"type": "object", "properties": {
                          "artifact_id": _STR, "expected_revision": _INT,
                          "ops": {"type": "array"}, "path": _STR, "value": {}},
                       "required": ["artifact_id", "expected_revision"]},
                      tool_draft_patch, roles=roles, writes=True, cost="local")
    registry.register("draft_list", "列出本任务全部草稿的最新版本元数据。",
                      {"type": "object", "properties": {"kind": _STR}},
                      tool_draft_list, roles=roles)
    registry.register("material_create",
                      "按教学意图造一份棋盘素材并单份验证: 优先传 intent "
                      "{coord/color/liberties/group}, 服务端按规则摆围子并返回真实气点与调整记录。"
                      "传 step_id 时按蓝图该步声明的 board_requirements.features 核对棋盘事实。"
                      "intent/targets/stones 必须是 JSON 对象或数组, 不要传字符串化 JSON。",
                      {"type": "object", "properties": {
                          "material": _OBJ, "artifact_id": _STR, "step_id": _STR,
                          "source_refs": _ARR_STR, "intent": _OBJ, "targets": _OBJ,
                          "sgf": _STR, "stones": _OBJ, "turn": _STR,
                          "size": {"type": "integer"}, "material_id": _STR}},
                      tool_material_create, roles=roles, writes=True, cost="local")
    registry.register("material_verify",
                      "对当前素材草稿整体运行棋理验证并保存绑定版本的回执。",
                      {"type": "object", "properties": {"artifact_ids": _ARR_STR}},
                      tool_material_verify, roles=roles, cost="local")
    registry.register("blueprint_check",
                      "增量检查教学蓝图 (course-blueprint 草稿): 步骤 DAG 结构、概念覆盖、"
                      "前置先后、页面映射与盘面特征, 返回结构化诊断与 repair_operations。"
                      "可传 step_id 只查一步; 不通过不阻塞其他就绪步骤生成, "
                      "按操作修对应步骤后重查即可。",
                      {"type": "object", "properties": {"step_id": _STR}},
                      tool_blueprint_check, roles=roles, cost="local")
    registry.register("experiment_position",
                      "对草稿素材或 board_ref 读盘面事实: 行棋方、手数、目标棋块气点。",
                      {"type": "object", "properties": {
                          "board_ref": _OBJ, "artifact_id": _STR, "coord": _STR}},
                      tool_experiment_position, roles=roles)
    registry.register("experiment_replay",
                      "在草稿素材或 board_ref 上重放一串着法, 返回合法性与提子数等事实。",
                      {"type": "object", "properties": {
                          "board_ref": _OBJ, "artifact_id": _STR,
                          "moves": _ARR_STR, "first_color": _STR},
                       "required": ["moves"]},
                      tool_experiment_replay, roles=roles)
    def tool_list_interactions(args, allow):
        """版本化互动能力目录 (UI1 §5.1): 作者先看能力再编排, 未知类型会被拒绝。"""
        return {
            "status": "ok",
            "summary": "互动能力目录: 按 kind 在 slide.interaction 声明, 判定写 teacher.grading",
            "player_version": 1,
            "kinds": [
                {"kind": "observe", "input_mode": "none",
                 "applies_to": ["concept", "recap", "comparison"],
                 "evaluation": "无判定; 点选棋块只做观察标注",
                 "disclosure_policy_ref": "demonstration"},
                {"kind": "step_demo", "input_mode": "playback",
                 "applies_to": ["demonstration", "concept"],
                 "evaluation": "无判定; 播放器按步骤逐手重建局面 (含变化逐步播放)",
                 "disclosure_policy_ref": "demonstration"},
                {"kind": "single_move", "input_mode": "single_select",
                 "applies_to": ["exercise", "prediction"],
                 "evaluation": "teacher.correct_moves / answer (any-of 单坐标)",
                 "disclosure_policy_ref": "guided-practice"},
                {"kind": "mark_points", "input_mode": "multi_select",
                 "applies_to": ["exercise", "prediction"],
                 "evaluation": "teacher.grading = {mode: set_equals, correct_points: [坐标...]} "
                               "(必须为空点; 反馈只给漏选/多选个数)",
                 "disclosure_policy_ref": "guided-practice"},
                {"kind": "count_prediction", "input_mode": "count",
                 "applies_to": ["prediction", "exercise"],
                 "evaluation": "teacher.grading = {mode: count_equals, correct_count: 整数}; "
                               "input.options 可给数字选项",
                 "disclosure_policy_ref": "guided-practice"},
                {"kind": "choice_prediction", "input_mode": "choice",
                 "applies_to": ["prediction", "exercise"],
                 "evaluation": "teacher.grading = {mode: choice_equals, correct_choice: 选项id}; "
                               "input.options = [{id, label}...] (学生可见文本, 不含正误)",
                 "disclosure_policy_ref": "guided-practice"},
            ],
            "disclosure_policies": ["guided-practice", "independent (首次提交前最多一级提示)",
                                    "demonstration", "no-hints"],
            "transitions": {"correct": "next", "retryable": "retry", "unknown": "ask-coach"},
            "example": {
                "type": "exercise", "board_ref": "board-1",
                "interaction": {
                    "interaction_id": "identify-liberties-1", "kind": "mark_points",
                    "prompt": "选出目标黑棋块的所有气。",
                    "input": {"mode": "multi_select"},
                    "disclosure_policy_ref": "guided-practice",
                    "transitions": {"correct": "next", "retryable": "retry",
                                    "unknown": "ask-coach"}},
                "teacher": {"grading": {"mode": "set_equals",
                                        "correct_points": ["F3", "G4"]},
                            "hints": ["先看目标棋块相邻的空点", "一共两个气"]}},
            "limits": ["未知 kind 会被验证拒绝, 不静默退化为坐标题",
                       "判定集合只写教师侧, 不要写进 narration/prompt",
                       "不要一次承诺多步连下或自由文本判分"],
        }

    def tool_adopt_bank_problem(args, allow):
        """采用一道题库原题作练习/演示素材 (用户实测教训: 模型自编棋形不经典、带杂子)。

        练习题优先用本工具直接采用题库题: 工具从题面 SGF 重建初始局面 (去掉题面
        附带落子), 自动把正解相邻的对方棋块设为目标组, 生成素材草稿并以
        source="bank:<id>" 标注来源; 返回正解坐标供作者写入 teacher 条目。
        题库题自带 solution_sgf 变化树时, 采用主变化 (首手标 TE 的路径, 即正解→
        防御→提子主线) 为 bank-main, 可直接被 play_variation 步骤播放; 错着分支
        (BM) 不采用 —— 归一化会把不在气口的首手改到气点上, 会改坏错着分支。
        """
        task = task_of(allow)
        require_write(task)
        api_obj = api()
        studio = getattr(api_obj, "studio", None) if api_obj is not None else None
        if studio is None or not hasattr(studio, "bank_get"):
            _err("题库不可用", code="provider_error")
        pid = str(args.get("problem_id") or args.get("id") or "").strip()
        if not pid:
            _err("adopt_bank_problem 需要 problem_id (先用 find_problems 查题)")
        try:
            problem = studio.bank_get(pid, reveal=True)
        except Exception as exc:                                 # noqa: BLE001
            _err(f"题库取题失败: {exc}")
        answers = problem.get("answers") or []
        if not answers:
            _err(f"题库题 {pid} 没有答案, 不能作练习素材 (换一道有答案的题)")
        size = int(problem.get("size") or 19)
        turn = str(problem.get("turn") or "b").lower()
        if turn not in ("b", "w"):
            turn = "b"
        # 从题面 SGF 文本抽初始摆子 (AB/AW) 重建局面: 题面附带的落子不采用,
        # 避免按终局重建把正解步烘焙进摆子。棋盘网格供目标组定位用。
        import re as _re
        from .game import parse_coord as _parse_coord, vertex_to_human as _v2h

        sgf_text = str(problem.get("sgf") or "")
        # 统一题面 (B1): 根节点布置为准, 与检索视图/播放初始帧一致;
        # 确定不了题面 (无摆子/无法解析) 直接拒绝采用, 不挪子凑验证。
        from .course_position import extract_position
        try:
            position = extract_position(sgf_text, pid)
        except GameError as exc:
            _err(f"题库题 {pid} 无法确定题面, 不能采用: {exc}")
        size = position["size"]
        turn = position["turn"]

        def _to_sgf(human):
            gx, gy = _parse_coord(human, size)
            return f"{chr(97 + gx)}{chr(97 + gy)}"

        blacks = [_to_sgf(coord) for coord in position["blacks"]]
        whites = [_to_sgf(coord) for coord in position["whites"]]
        setup = f"(;FF[4]GM[1]SZ[{size}]PL[{turn}]"
        if blacks:
            setup += "AB" + "".join(f"[{c}]" for c in blacks)
        if whites:
            setup += "AW" + "".join(f"[{c}]" for c in whites)
        setup += ")"
        grid = [[EMPTY] * size for _ in range(size)]
        for coord in blacks:
            gx, gy = ord(coord[0]) - 97, ord(coord[1]) - 97
            if 0 <= gx < size and 0 <= gy < size:
                grid[gy][gx] = BLACK
        for coord in whites:
            gx, gy = ord(coord[0]) - 97, ord(coord[1]) - 97
            if 0 <= gx < size and 0 <= gy < size:
                grid[gy][gx] = WHITE

        class _BoardView:
            pass

        board = _BoardView()
        board.grid = grid
        board.size = size
        from .ai import normalize_move as _normalize_move
        answer_moves = []
        for answer in answers:
            try:
                answer_moves.append(_normalize_move(str(answer), size))
            except Exception:                                    # noqa: BLE001
                continue
        if not answer_moves:
            _err(f"题库题 {pid} 的答案坐标无法归一化")
        # 目标组: 对方被提棋块。按与正解的关系打分选组 (显式 target_coord 优先):
        # 正解在组气口内 > 正解与组内子斜邻 (枷吃的关键一手常在斜角) > 正邻。
        # 此前只取正交相邻第一块, 会选错组并连累变化对齐。
        target_coord = str(args.get("target_coord") or "").strip().upper()
        if not target_coord:
            try:
                ax, ay = _parse_coord(answer_moves[0], size)
            except Exception:                                    # noqa: BLE001
                _err("正解坐标无法定位")
            opponent = WHITE if turn == "b" else BLACK
            visited = set()
            best = None
            for sy in range(size):
                for sx in range(size):
                    if board.grid[sy][sx] != opponent or (sx, sy) in visited:
                        continue
                    stones = []
                    liberties = set()
                    stack = [(sx, sy)]
                    visited.add((sx, sy))
                    while stack:
                        x, y = stack.pop()
                        stones.append((x, y))
                        for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                            if not (0 <= nx < size and 0 <= ny < size):
                                continue
                            value = board.grid[ny][nx]
                            if value == EMPTY:
                                liberties.add((nx, ny))
                            elif value == opponent and (nx, ny) not in visited:
                                visited.add((nx, ny))
                                stack.append((nx, ny))
                    if (ax, ay) in liberties:
                        score = 0
                    elif any(abs(x - ax) == 1 and abs(y - ay) == 1 for x, y in stones):
                        score = 1
                    elif any(abs(x - ax) + abs(y - ay) == 1 for x, y in stones):
                        score = 2
                    else:
                        continue
                    if best is None or score < best[0]:
                        best = (score, stones)
            if best is not None:
                best_stones = sorted(best[1])
                target_coord = _v2h(best_stones[0], size)
            if not target_coord:
                _err("找不到与正解相关的对方棋块, 请显式传 target_coord (要提掉的棋块坐标)")
        else:
            try:
                tx, ty = _parse_coord(target_coord, size)
            except Exception:                                    # noqa: BLE001
                _err(f"target_coord 不合法: {target_coord}")
            if board.grid[ty][tx] == EMPTY:
                _err(f"target_coord {target_coord} 上没有棋子")
        target_color = "b" if board.grid[_parse_coord(target_coord, size)[1]][_parse_coord(target_coord, size)[0]] == BLACK else "w"
        material_id = str(args.get("material_id") or
                          ("bank-" + "".join(c if c.isalnum() else "-"
                                             for c in pid.lower()).strip("-")))
        # 题库变化树一并采用 (用户要求优先采用): solution_sgf 解析为根到叶路径,
        # 首手标 TE 的路径为 bank-main, 其余 ( defended/错着 ) 为 bank-alt(N)。
        variations = []
        solution_text = str(problem.get("solution_sgf") or "")
        if solution_text:
            columns = "ABCDEFGHJKLMNOPQRST"

            def _human(vertex):
                return columns[ord(vertex[0]) - 97] + str(size - (ord(vertex[1]) - 97))

            items = []
            for match in _re.finditer(r"\(|\)|;([BW])\[([a-s][a-s])\](TE\[1\])?",
                                      solution_text):
                token = match.group(0)
                if token in ("(", ")"):
                    items.append((token, None, False))
                else:
                    items.append(("move", _human(match.group(2)),
                                  bool(match.group(3))))
            paths = []

            def _parse_seq(index, path):
                while index < len(items):
                    kind, coord, te = items[index]
                    if kind == "(":
                        _, index = _parse_seq(index + 1, list(path))
                        continue
                    if kind == ")":
                        paths.append(list(path))
                        return paths, index + 1
                    path.append((coord, te))
                    index += 1
                paths.append(list(path))
                return paths, index

            _parse_seq(0, [])
            seen_paths = set()
            ordered = []
            for candidate in paths:
                moves_key = tuple(coord for coord, _te in candidate)
                if not moves_key or len(moves_key) > 12 or moves_key in seen_paths:
                    continue
                seen_paths.add(moves_key)
                ordered.append(candidate)
            main_at = next((i for i, p in enumerate(ordered)
                            if p and p[0][1]), 0 if ordered else None)
            if main_at is not None:
                ordered.insert(0, ordered.pop(main_at))
            # 只采用主变化: BM 错着分支的首手故意不在气口上, 会被素材归一化的
            # 气点对齐改坏 (实测 D5 被改成 E5), 且教学上只需要正解主线。
            ordered = ordered[:1]
            for position, candidate in enumerate(ordered):
                moves = []
                valid = True
                for coord, _te in candidate:
                    try:
                        moves.append(_normalize_move(coord, size))
                    except Exception:                            # noqa: BLE001
                        valid = False
                        break
                if valid and moves:
                    variations.append({
                        "variation_id": "bank-main" if position == 0
                                        else f"bank-alt-{position}",
                        "moves": moves,
                        "intent": f"题库变化 (bank:{pid})"})
        raw = {
            "material_id": material_id,
            "sgf": setup,
            "turn": turn,
            "goal": str(problem.get("question") or "")[:200],
            "source": f"bank:{pid}",
            "targets": [{"name": "target-group", "coord": target_coord,
                         "color": target_color}],
        }
        if variations:
            raw["variations"] = variations
        created = tool_material_create(
            {"material": raw, "artifact_id": material_id}, allow)
        return {"status": created.get("status"),
                "summary": f"已采用题库题 {pid} 为素材 {material_id} (来源 bank:{pid})",
                "material_id": material_id,
                "artifact_id": created.get("artifact_id"),
                "revision": created.get("revision"),
                "answer_moves": answer_moves,
                "target_coord": target_coord,
                "variations": variations,
                "stone_count": len(blacks) + len(whites),
                "topic": problem.get("topic") or "",
                "rank": problem.get("rank") or "",
                "size": size,
                "issues": created.get("issues") or [],
                "capability_limits": ["采用题库原题作练习素材 (含变化树); "
                                      "答案坐标已归一化, 请写入对应页面的 teacher 条目; "
                                      "演示页可用 play_variation 播放 bank-main"]}

    registry.register("adopt_bank_problem",
                      "把一道题库原题直接采用为课程素材 (自动建素材草稿并返回正解坐标与变化)。"
                      "练习题优先用它, 不要自编棋形凑数; 题库变化树会一并采用为 bank-main 等变化。",
                      {"type": "object", "properties": {
                          "problem_id": _STR, "material_id": _STR,
                          "target_coord": _STR},
                       "required": ["problem_id"]},
                      tool_adopt_bank_problem,
                      roles=("coach", "author"), min_disclosure="teaching",
                      writes=True, cost="local",
                      limits="要求任务允许写草稿; 无答案的题库题不能采用")
    registry.register("list_interactions",
                      "查看版本化互动能力目录 (类型/输入/判定来源/披露规则/示例)。"
                      "编排课程互动前先调用。",
                      {"type": "object", "properties": {}}, tool_list_interactions,
                      roles=("coach", "author"), min_disclosure="teaching", cost="local")
    registry.register("course_validate",
                      "组装课程规格/页面/教师材料/素材草稿并运行确定性验证, 保存绑定回执。",
                      {"type": "object", "properties": {}}, tool_course_validate,
                      roles=("coach", "author"),
                      min_disclosure="teaching", cost="local")
    registry.register("course_preview",
                      "预览组装后的课件: 返回页面结构、步骤动作检查与问题清单。"
                      "不读渲染图时明确标注没有完成视觉审查。",
                      {"type": "object", "properties": {}}, tool_course_preview,
                      roles=("coach", "author"),
                      min_disclosure="teaching", cost="local")
    registry.register("course_publish",
                      "把验证通过的当前组装发布为新课程版本 (不覆盖旧版)。"
                      "必须带 task_get 读到的 expected_task_revision。",
                      {"type": "object", "properties": {"expected_task_revision": _INT},
                       "required": ["expected_task_revision"]},
                      tool_course_publish, roles=("coach", "author"),
                      min_disclosure="teaching", writes=True, cost="local",
                      limits="要求当前组装的课程验证与预览回执均为 ready 且绑定当前版本")
    registry.register("delegate_course_generation",
                      "异步委派一门课程子任务并立即返回 waiting_task; 父任务等待完成事件后接续。"
                      "不要用它代替作者本人用草稿工具写作。",
                      {"type": "object", "properties": {
                          "title": _STR, "goal": _STR, "course_id": _STR,
                          "concept_ids": _ARR_STR, "prerequisites": _ARR_STR,
                          "slide_range": {"type": "array", "items": _INT}},
                       "required": ["goal"]},
                      tool_delegate_course, roles=("coach", "author"),
                      min_disclosure="teaching", writes=True, cost="subtask",
                      limits="并发子任务上限 2, 委派深度上限 2")
    registry.register("load_course_draft",
                      "把已发布课程版本复制为本任务草稿 (规格/页面/教师材料/素材), "
                      "供局部补丁修订; 基线版本不改动。",
                      {"type": "object", "properties": {
                          "course_id": _STR, "version": _INT}},
                      tool_load_course_draft, roles=roles,
                      min_disclosure="teaching", writes=True, cost="local")
    registry.register("training_validate",
                      "验证训练安排草稿: 天数与用户要求一致、每项有标题且 evidence_refs 能解析到"
                      "真实学习事件/统计快照 (get_learner_summary 的 event_id 或 learning_snapshot "
                      "返回的 snapshot:<id>); 编造的 id、别的学习者引用、只有概念引用都会被拒。",
                      {"type": "object", "properties": {"artifact_id": _STR}},
                      tool_training_validate, roles=roles, cost="local")
    registry.register("training_publish",
                      "把验证通过的训练安排定稿保存 (绑定当前草稿版本与最新契约)。"
                      "必须带 task_get 读到的 expected_task_revision。",
                      {"type": "object", "properties": {
                          "artifact_id": _STR, "expected_task_revision": _INT}},
                      tool_training_publish, roles=roles, writes=True, cost="local")
    return registry


_DELETE = object()
