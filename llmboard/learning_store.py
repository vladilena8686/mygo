"""学习闭环: 分级提示、作答判定、知识点表现重算与通过规则。

对应设计稿 §11.3 与 §8.1:
- 每个目标配置必做检查题、迁移题、提示使用和重试记录;
- 首次正确、提示后完成、重试完成和跳过分别记录;
- 首版通过规则: "至少两道不同棋形的独立检查通过, 其中包含一道未见迁移题";
- 知识点表现包含证据数量与最近时间;
- 活动事件 (§13): 选择、落子、提示请求与翻页。

学习事件是唯一的证据来源, 知识点表现在事件之后重算, 不在事件里增量维护。
"""

from .coach_store import CoachError, now_ts

__all__ = ["LearningStore", "PASS_RULE", "EVENT_KINDS"]

# §11.3 的首版产品规则 (可配置)
PASS_RULE = {
    "kind": "two_distinct_shapes_with_transfer",
    "min_independent_correct": 2,
    "require_transfer": True,
    "description": "至少两道不同棋形的独立检查通过, 其中包含一道未见迁移题",
}

# §11.3 要求分别记录的四类完成方式
EVENT_KINDS = ("exercise_submitted", "hint_requested", "page_viewed", "skipped",
               "transfer_submitted")


class LearningStore:
    """学习证据的写入、判定与汇总。"""

    def __init__(self, store, courses=None, learner_id="local"):
        self.store = store
        self.courses = courses
        self.learner_id = learner_id

    # ------------------------------------------------------------ 事件
    def record(self, kind, request_id, activity_id=None, slide_id=None,
               concept_ids=None, correct=None, hint_level=0, seen_before=False,
               transfer=False, answer=None, payload=None, evidence_refs=None,
               course_id=None, version=None):
        """写一条学习事件。同一个 request_id 只产生一条 (§18 A06)。

        slide_id 在各门课里重名, 查知识点必须带 course_id/version 作用域,
        否则会串到另一门课的同名页 (判题/提示/归属三处同理)。
        """
        if not request_id:
            raise CoachError("resource_missing", "学习事件需要 request_id")
        body = dict(payload or {})
        body.update({
            "slide_id": slide_id,
            "answer": answer,
            "hint_level": int(hint_level or 0),
            "transfer": bool(transfer),
            "seen_before": bool(seen_before),
        })
        if course_id:
            body["course_id"] = course_id
        if slide_id and not concept_ids:
            concept_ids = self.concepts_of_slide(slide_id, course_id=course_id,
                                                 version=version)
        event, created = self.store.add_learning_event(
            self.learner_id, kind, request_id, activity_id=activity_id, payload=body,
            concept_ids=concept_ids or [], evidence_refs=evidence_refs or [],
            hint_level=int(hint_level or 0), correct=correct,
            seen_before=bool(seen_before))
        if created:
            self.recompute_concepts()
        return {"event": event, "created": created, "duplicate": not created}

    def record_activity_event(self, activity_id, kind, request_id, **kwargs):
        """§13: 活动事件。写完顺手把活动状态推进一格。"""
        activity = self.store.activity(str(activity_id))
        if activity is None:
            raise CoachError("resource_missing", f"活动不存在: {activity_id}")
        result = self.record(kind, request_id, activity_id=str(activity_id), **kwargs)
        if result["created"]:
            self._advance(activity, kind, kwargs)
        return result

    def _advance(self, activity, kind, kwargs):
        """按事件类型推进活动状态 (ready/active/awaiting_student/submitted/completed)。"""
        state = activity.get("state") or "ready"
        if kind == "exercise_submitted":
            state = "submitted"
        elif kind == "hint_requested":
            state = state if state in ("awaiting_student",) else "active"
        elif kind == "page_viewed":
            state = "active"
        elif kind == "skipped":
            state = "submitted"
        payload = dict(activity.get("payload") or {})
        slide_id = kwargs.get("slide_id")
        if slide_id:
            slides = dict(payload.get("slides") or {})
            entry = dict(slides.get(slide_id) or {})
            entry["seen"] = True
            if kind == "exercise_submitted":
                entry["answered"] = True
                entry["correct"] = bool(kwargs.get("correct"))
                entry["hint_level"] = int(kwargs.get("hint_level") or 0)
            if kind == "hint_requested":
                entry["hint_level"] = max(int(entry.get("hint_level") or 0),
                                          int(kwargs.get("hint_level") or 0))
            slides[slide_id] = entry
            payload["slides"] = slides
        self.store.update_activity(activity["activity_id"], state=state, payload=payload)

    # ------------------------------------------------------------ 提示
    def hints_for(self, slide_id, course_id=None, version=None):
        """取某一页的分级提示。"""
        note = self._teacher_note(slide_id, course_id, version)
        return list(note.get("hints") or [])

    def next_hint(self, slide_id, used_levels=0, course_id=None, version=None,
                  max_level=None):
        """按服务端已下发级别给下一级提示; 用完了就不再给。

        used_levels 必须来自服务端记录 (活动条目已下发最大级别), 不能信任客户端
        自报 —— 否则一次请求就能跳到最后一级提示 (披露绕过)。max_level 按互动
        披露策略封顶 (如 independent 策略在首次提交前只给一级)。
        """
        hints = self.hints_for(slide_id, course_id, version)
        level = int(used_levels or 0)
        cap = len(hints) if max_level is None else min(len(hints), int(max_level))
        if level >= cap:
            return {"level": level, "hint": "", "exhausted": True, "total": len(hints)}
        return {"level": level + 1, "hint": hints[level], "exhausted": False,
                "total": len(hints)}

    # ------------------------------------------------------------ 判定
    def check_answer(self, slide_id, answer, course_id=None, version=None):
        """对照教师材料判题 (单坐标 any-of, 兼容路径)。"""
        note = self._teacher_note(slide_id, course_id, version)
        expected = [str(item).strip().upper() for item in (note.get("correct_moves") or [])]
        if not expected:
            return {"correct": None, "expected": [], "answer": answer,
                    "note": "这一页没有标准答案"}
        given = str(answer or "").strip().upper()
        return {"correct": given in expected, "expected": expected, "answer": given}

    def teacher_feedback(self, slide_id, course_id=None, version=None):
        """教师侧对/错反馈模板 (可公开文本, 不含答案坐标)。"""
        note = self._teacher_note(slide_id, course_id, version)
        feedback = note.get("feedback") if isinstance(note.get("feedback"), dict) else {}
        return {str(key): str(value) for key, value in feedback.items()}

    def _slide_bundle(self, slide_id, course_id=None, version=None):
        if self.courses is None:
            return None, None
        course_id = course_id or self._course_of_slide(slide_id)
        if not course_id:
            return None, None
        try:
            bundle = self.courses.bundle(course_id, version)
        except CoachError:
            return None, None
        return bundle, bundle.slide(slide_id)

    def check_response(self, slide_id, response, course_id=None, version=None):
        """结构化作答判定 (UI1 互动契约): 返回 verdict 而非只有对错。

        response: {"type":"coord","coord":..} | {"type":"coords","coords":[..]} |
        {"type":"count","value":int} | {"type":"choice","value":id} | 纯字符串 (单坐标)。
        verdict ∈ correct | wrong | illegal | unknown; detail 只含计数等可公开反馈,
        绝不回标准答案集合。教师判定模式由 teacher.grading 决定, 缺省单坐标 any-of。
        """
        from .ai import normalize_move
        from .course_store import board_view as _board_view

        note = self._teacher_note(slide_id, course_id, version)
        grading = note.get("grading") if isinstance(note.get("grading"), dict) else {}
        mode = str(grading.get("mode") or "")
        if not mode:
            if grading.get("correct_points"):
                mode = "set_equals"
            elif grading.get("correct_count") is not None:
                mode = "count_equals"
            elif grading.get("correct_choice"):
                mode = "choice_equals"
            else:
                mode = "any_of"
        if isinstance(response, str):
            response = {"type": "coord", "coord": response}
        if not isinstance(response, dict):
            return {"correct": None, "verdict": "unknown", "mode": mode,
                    "detail": {}, "note": "作答格式无法判定"}
        bundle, slide = self._slide_bundle(slide_id, course_id, version)
        start = None
        size = 19
        if bundle is not None and slide is not None:
            material = bundle.materials.get(str(slide.get("board_ref") or "")) or {}
            if material.get("sgf"):
                start = _board_view(material["sgf"], None, material.get("turn") or "b")
                if start:
                    size = int(start.get("size") or 19)
        grid = (start or {}).get("board") or []

        def is_occupied(coord):
            if not grid:
                return False
            from .game import parse_coord
            try:
                vx, vy = parse_coord(coord, size)
            except (ValueError, TypeError):
                return False
            return bool(grid[vy][vx])

        def norm(raw):
            return normalize_move(str(raw or "").strip(), size)

        if mode == "set_equals":
            expected_raw = grading.get("correct_points") or []
            if not expected_raw:
                return {"correct": None, "verdict": "unknown", "mode": mode, "detail": {}}
            try:
                expected = {norm(p) for p in expected_raw}
            except Exception:                                    # noqa: BLE001
                return {"correct": None, "verdict": "unknown", "mode": mode, "detail": {}}
            given_raw = response.get("coords")
            if given_raw is None and response.get("coord"):
                given_raw = [response["coord"]]
            if not isinstance(given_raw, list):
                return {"correct": False, "verdict": "illegal", "mode": mode,
                        "detail": {"reason": "需要提交一组坐标"}}
            given = set()
            for raw in given_raw:
                try:
                    point = norm(raw)
                except Exception:                                # noqa: BLE001
                    return {"correct": False, "verdict": "illegal", "mode": mode,
                            "detail": {"reason": f"{raw} 不是合法坐标"}}
                if is_occupied(point):
                    return {"correct": False, "verdict": "illegal", "mode": mode,
                            "detail": {"reason": f"{point} 上已有棋子, 不能标为气/落点"}}
                given.add(point)
            detail = {"given_count": len(given), "expected_count": len(expected),
                      "missing_count": len(expected - given),
                      "extra_count": len(given - expected)}
            ok = given == expected
            return {"correct": ok, "verdict": "correct" if ok else "wrong",
                    "mode": mode, "detail": detail}
        if mode == "count_equals":
            if grading.get("correct_count") is None:
                return {"correct": None, "verdict": "unknown", "mode": mode, "detail": {}}
            try:
                value = int(response.get("value"))
            except (TypeError, ValueError):
                return {"correct": False, "verdict": "illegal", "mode": mode,
                        "detail": {"reason": "数量需要填一个整数"}}
            ok = value == int(grading["correct_count"])
            return {"correct": ok, "verdict": "correct" if ok else "wrong",
                    "mode": mode, "detail": {"given": value}}
        if mode == "choice_equals":
            if not grading.get("correct_choice"):
                return {"correct": None, "verdict": "unknown", "mode": mode, "detail": {}}
            ok = str(response.get("value") or "") == str(grading["correct_choice"])
            return {"correct": ok, "verdict": "correct" if ok else "wrong",
                    "mode": mode, "detail": {}}
        # any_of: 单坐标
        expected = [str(item).strip().upper() for item in (note.get("correct_moves") or [])]
        if not expected:
            return {"correct": None, "verdict": "unknown", "mode": mode, "detail": {}}
        try:
            point = norm(response.get("coord") if response.get("coord") is not None
                         else response.get("value"))
        except Exception:                                        # noqa: BLE001
            return {"correct": False, "verdict": "illegal", "mode": mode,
                    "detail": {"reason": "坐标不合法 (注意列字母跳过 I)"}}
        if is_occupied(point):
            return {"correct": False, "verdict": "illegal", "mode": mode,
                    "detail": {"reason": f"{point} 上已有棋子"}}
        expected_norm = set()
        for item in expected:
            try:
                expected_norm.add(norm(item))
            except Exception:                                    # noqa: BLE001
                continue
        ok = point in expected_norm
        return {"correct": ok, "verdict": "correct" if ok else "wrong",
                "mode": mode, "detail": {"given": point}}

    def _teacher_note(self, slide_id, course_id=None, version=None):
        if self.courses is None:
            return {}
        course_id = course_id or self._course_of_slide(slide_id)
        if not course_id:
            return {}
        try:
            bundle = self.courses.bundle(course_id, version)
        except CoachError:
            return {}
        return bundle.teacher_note(slide_id)

    def _course_of_slide(self, slide_id):
        if self.courses is None:
            return None
        for course_id, _version in self.courses.versions():
            for version in self.courses.versions(course_id):
                try:
                    bundle = self.courses.bundle(course_id, version)
                except CoachError:
                    continue
                if bundle.slide(slide_id) is not None:
                    return course_id
        return None

    def concepts_of_slide(self, slide_id, course_id=None, version=None):
        if self.courses is None:
            return []
        course_id = course_id or self._course_of_slide(slide_id)
        if not course_id:
            return []
        try:
            bundle = self.courses.bundle(course_id, version)
        except CoachError:
            return []
        slide = bundle.slide(slide_id)
        return list((slide or {}).get("concept_ids") or [])

    def board_of_slide(self, slide_id, course_id=None, version=None):
        """页面用的棋形标识: 通过规则要按不同棋形计数。"""
        if self.courses is None:
            return ""
        course_id = course_id or self._course_of_slide(slide_id)
        if not course_id:
            return ""
        try:
            bundle = self.courses.bundle(course_id, version)
        except CoachError:
            return ""
        slide = bundle.slide(slide_id)
        return (slide or {}).get("board_ref") or ""

    # ------------------------------------------------------------ 知识点表现
    def recompute_concepts(self, learner_id=None):
        """从学习事件重算知识点表现 (§12: concept_progress 由事件重算)。

        按时间顺序回放事件, 区分四种完成方式:
        首次正确 (第一次就答对)、提示后完成、重试完成与跳过。
        """
        learner_id = learner_id or self.learner_id
        rows = {}
        events = list(reversed(self.store.learning_events(learner_id, limit=1000)))
        tried = {}
        for event in events:
            payload = event.get("payload") or {}
            slide_id = payload.get("slide_id") or ""
            concept_ids = event.get("concept_ids") or []
            if not concept_ids or event.get("kind") == "skipped":
                continue
            first_try = tried.get(slide_id, 0) == 0
            tried[slide_id] = tried.get(slide_id, 0) + 1
            hint_level = int(event.get("hint_level") or 0)
            correct = bool(event.get("correct"))
            for concept_id in concept_ids:
                row = rows.setdefault(concept_id, {
                    "attempts": 0, "first_correct": 0, "hints": 0, "seen": 0,
                    "transfer_attempts": 0, "transfer_correct": 0,
                    "last_practiced": "", "evidence": 0})
                row["attempts"] += 1
                row["evidence"] += 1
                if hint_level > 0:
                    row["hints"] += 1
                if payload.get("seen_before"):
                    row["seen"] += 1
                if payload.get("transfer"):
                    row["transfer_attempts"] += 1
                    if correct:
                        row["transfer_correct"] += 1
                if correct and hint_level == 0 and first_try:
                    row["first_correct"] += 1
                if event.get("created_at") > (row["last_practiced"] or ""):
                    row["last_practiced"] = event.get("created_at")
        for concept_id, row in rows.items():
            self.store.update_concept_progress(
                learner_id, concept_id, attempts=row["attempts"],
                first_correct=row["first_correct"], hints=row["hints"], seen=row["seen"],
                transfer_attempts=row["transfer_attempts"],
                transfer_correct=row["transfer_correct"],
                last_practiced=row["last_practiced"])
        return rows

    def concept_report(self, learner_id=None, concept_ids=None):
        learner_id = learner_id or self.learner_id
        self.recompute_concepts(learner_id)
        rows = self.store.concept_progress(learner_id)
        if concept_ids:
            rows = [row for row in rows if row["concept_id"] in concept_ids]
        return rows

    # ------------------------------------------------------------ 通过规则
    def outcome(self, enrollment_id, concept_ids=None, rule=None):
        """按通过规则评估一次课程学习。"""
        enrollment = self.store.enrollment(str(enrollment_id))
        if enrollment is None:
            raise CoachError("resource_missing", f"课程学习记录不存在: {enrollment_id}")
        rule = dict(rule or PASS_RULE)
        course_id = enrollment["course_id"]
        version = enrollment["course_version"]
        bundle = None
        if self.courses is not None:
            try:
                bundle = self.courses.bundle(course_id, version)
            except CoachError:
                bundle = None
        events = self.store.learning_events(self.learner_id, limit=1000)
        targets = set(concept_ids or [])
        if not targets and bundle is not None:
            targets = set(bundle.manifest.get("concept_ids") or [])
        evidence = []
        for event in events:
            payload = event.get("payload") or {}
            # 课内迁移题 (题库未见题, 经 /enrollments/{id}/transfer-grade 入账):
            # 没有 slide_id 但带 enrollment 绑定, 按迁移证据计入本课判定。
            if payload.get("transfer") and payload.get("problem_id"):
                if str(payload.get("enrollment_id") or "") not in ("", enrollment_id):
                    continue
                correct = bool(event.get("correct"))
                hint_level = int(event.get("hint_level") or 0)
                seen_before = bool(event.get("seen_before")) \
                    or bool(payload.get("seen_before"))
                if correct and hint_level == 0:
                    kind = "transfer_correct"
                elif correct:
                    kind = "transfer_hint_completed"
                else:
                    kind = "retry"
                evidence.append({
                    "slide_id": f"迁移题·{payload.get('topic') or payload.get('problem_id')}",
                    "kind": kind, "board_ref": str(payload.get("problem_id")),
                    "concept_ids": sorted(event.get("concept_ids") or []),
                    "hint_level": hint_level, "correct": correct,
                    "transfer": True, "seen_before": seen_before,
                    "created_at": event.get("created_at")})
                continue
            slide_id = payload.get("slide_id") or ""
            if not slide_id:
                continue
            concepts = set(event.get("concept_ids") or [])
            if targets and not (concepts & targets):
                continue
            if event.get("kind") == "skipped":
                evidence.append({"slide_id": slide_id, "kind": "skipped",
                                 "board_ref": self._board_ref(bundle, slide_id),
                                 "concept_ids": sorted(concepts), "correct": False})
                continue
            correct = bool(event.get("correct"))
            hint_level = int(event.get("hint_level") or 0)
            transfer = bool(payload.get("transfer"))
            seen_before = bool(payload.get("seen_before"))
            if correct and hint_level == 0:
                kind = "transfer_correct" if transfer else "independent_correct"
            elif correct and transfer:
                kind = "transfer_hint_completed"
            elif correct:
                kind = "hint_completed"
            else:
                kind = "retry"
            evidence.append({"slide_id": slide_id, "kind": kind,
                             "board_ref": self._board_ref(bundle, slide_id),
                             "concept_ids": sorted(concepts),
                             "hint_level": hint_level, "correct": correct,
                             "transfer": transfer, "seen_before": seen_before,
                             "created_at": event.get("created_at")})
        independent = [item for item in evidence if item["kind"] == "independent_correct"]
        shapes = {item["board_ref"] for item in independent if item["board_ref"]}
        transfer_ok = [item for item in evidence
                       if item["kind"] == "transfer_correct" and not item["seen_before"]]
        passed = len(shapes) >= int(rule.get("min_independent_correct") or 2)
        if rule.get("require_transfer"):
            passed = passed and bool(transfer_ok)
        missing = []
        if len(shapes) < int(rule.get("min_independent_correct") or 2):
            missing.append(f"还差 {int(rule.get('min_independent_correct') or 2) - len(shapes)}"
                           " 道不同棋形的独立检查")
        if rule.get("require_transfer") and not transfer_ok:
            missing.append("还差一道未见过的迁移题")
        return {"enrollment_id": enrollment["enrollment_id"],
                "course_id": course_id, "course_version": version,
                "passed": passed, "rule": rule, "evidence": evidence,
                "independent_shapes": sorted(shapes),
                "transfer_passed": bool(transfer_ok),
                "missing": missing}

    @staticmethod
    def _board_ref(bundle, slide_id):
        if bundle is None:
            return ""
        slide = bundle.slide(slide_id)
        return (slide or {}).get("board_ref") or ""

    # ------------------------------------------------------------ 进度
    def progress(self, enrollment_id):
        """一次课程学习的进度: 每页状态与完成情况。"""
        enrollment = self.store.enrollment(str(enrollment_id))
        if enrollment is None:
            raise CoachError("resource_missing", f"课程学习记录不存在: {enrollment_id}")
        bundle = None
        if self.courses is not None:
            try:
                bundle = self.courses.bundle(enrollment["course_id"],
                                             enrollment["course_version"])
            except CoachError:
                bundle = None
        slides = []
        # 每页状态按真实事件分类 (浏览/尝试/提示后完成/独立完成分开, UX-01 目录):
        # 只统计本 enrollment 活动下的事件, 避免同名页在别门课的记录串扰。
        activity_ids = {str(item.get("activity_id"))
                        for item in self.store.activities(
                            enrollment_id=enrollment["enrollment_id"])}
        rank = {"none": 0, "viewed": 1, "seen_hint": 2, "attempted": 3,
                "hinted": 4, "independent": 5}
        state_by_slide = {}
        bundle_slide_ids = ({str(s.get("slide_id")) for s in bundle.slides()}
                            if bundle is not None else set())
        for event in self.store.learning_events(self.learner_id, limit=1000):
            payload = event.get("payload") or {}
            sid = payload.get("slide_id")
            if not sid:
                continue
            # 无作用域的历史事件 (无活动、无课程) 只按本课页名计入 (兼容旧记录口径)。
            unscoped = not event.get("activity_id") and not payload.get("course_id")
            if str(event.get("activity_id") or "") not in activity_ids \
                    and payload.get("course_id") != enrollment["course_id"] \
                    and not (unscoped and sid in bundle_slide_ids):
                continue
            kind = event.get("kind")
            correct = bool(event.get("correct"))
            hints_used = int(event.get("hint_level") or payload.get("hint_level") or 0)
            if kind == "exercise_submitted" and correct and hints_used == 0:
                state = "independent"
            elif kind == "exercise_submitted" and correct:
                state = "hinted"
            elif kind == "exercise_submitted":
                state = "attempted"
            elif kind == "hint_requested":
                state = "seen_hint"
            elif kind == "page_viewed":
                state = "viewed"
            else:
                continue
            if rank[state] > rank.get(state_by_slide.get(sid, "none"), 0):
                state_by_slide[sid] = state
        total = 0
        done = 0
        if bundle is not None:
            for slide in bundle.slides():
                sid = slide.get("slide_id")
                total += 1
                state = state_by_slide.get(sid, "none")
                is_done = state != "none"
                if is_done:
                    done += 1
                slides.append({"slide_id": sid, "type": slide.get("type"),
                               "title": slide.get("title"), "done": is_done,
                               "state": state})
        payload = dict(enrollment.get("progress") or {})
        payload.update({"total_slides": total, "done_slides": done, "slides": slides})
        # 学员手动标记已学完 (mark_learned): 页面进度视为全学完, 但每页的
        # 作答状态仍按真实事件 (不伪造浏览/作答证据, outcome 通过判定不受影响)。
        if payload.get("self_learned") and total:
            payload["done_slides"] = total
        self.store.update_enrollment(enrollment["enrollment_id"], progress=payload)
        return payload

    def mark_learned(self, enrollment_id, learned=True):
        """手动标记/撤销“本课已学完”(学员自述, 非证据判定)。

        只写 enrollment.progress 的 self_learned 标记, 不写任何学习事件:
        done_slides 随之视为全量 (工作区/方案步骤据此显示完成), 而
        outcome 的“已通过”仍只认真实作答证据, 两者严格分开。
        """
        enrollment = self.store.enrollment(str(enrollment_id))
        if enrollment is None:
            raise CoachError("resource_missing", f"课程学习记录不存在: {enrollment_id}")
        payload = dict(self.progress(enrollment["enrollment_id"]))
        if learned:
            payload["self_learned"] = True
            payload["self_learned_at"] = now_ts()
        else:
            payload.pop("self_learned", None)
            payload.pop("self_learned_at", None)
        self.store.update_enrollment(enrollment["enrollment_id"], progress=payload)
        return self.progress(enrollment["enrollment_id"])

    # ------------------------------------------------------------ 回到来源
    def return_context(self, activity_id):
        """§8/§18 A03: 回到来源 (复盘或课程) 的上下文引用。"""
        activity = self.store.activity(str(activity_id))
        if activity is None:
            raise CoachError("resource_missing", f"活动不存在: {activity_id}")
        return activity.get("return_context_ref") or {}

    def set_return_context(self, activity_id, context):
        return self.store.update_activity(str(activity_id), return_context=context)
