"""教练会话的路由与上下文: 按入口恢复 Thread、绑定 ContextRef、生成 TransferPacket。

对应设计稿 docs/coach-harness-upgrade.md §4 / §5.3:
- §4.1 每种入口有固定的 resource_key, 同一个资源恢复同一个默认会话;
- §4.2 请求解析顺序: 活动 → Enrollment → 资源引用 → 新话题 → 绑定 ContextRef → 建 Run;
- §4.3 教练输入框顶部显示"正在讨论"的资源标签;
- §5.3 披露策略: 工具层按 mode 与活动状态决定能返回什么。
"""

import hashlib
import json

from .coach_store import CoachError, context_ref

__all__ = ["CoachContext", "RESOURCE_KINDS", "DISCLOSURE"]

# §4.1 路由表: 入口种类 -> resource_key 前缀
RESOURCE_KINDS = {
    "general": "general",
    "course": "enrollment",
    "practice": "practice-session",
    "review": "review",
    "game": "game",
    "report": "report",
}

# §5.3 披露策略: mode -> 活动状态 -> (能否看完整答案, 允许的提示级别)
DISCLOSURE = {
    # 学生做题阶段: 提交前不给答案, 提交后可以复盘自己的答案
    "student": {
        "ready": (False, 0), "active": (False, 0), "awaiting_student": (False, 1),
        "submitted": (True, 2), "completed": (True, 2), "needs_review": (True, 2),
    },
    # 教学阶段: 概念页可以讲, 练习页按阶段给提示
    "teaching": {
        "ready": (False, 0), "active": (False, 0), "awaiting_student": (False, 1),
        "submitted": (True, 2), "completed": (True, 2), "needs_review": (True, 2),
    },
    # 写作与审查角色: 可以读教师答案
    "teacher": {
        "ready": (True, 3), "active": (True, 3), "awaiting_student": (True, 3),
        "submitted": (True, 3), "completed": (True, 3), "needs_review": (True, 3),
    },
}


def _hash_text(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


class CoachContext:
    """把入口、资源与活动翻译成"该用哪个会话、讨论的是哪个对象"。"""

    def __init__(self, store, records=None, quiz=None, learner_id="local", courses=None):
        self.store = store
        self.records = records
        self.quiz = quiz
        self.courses = courses
        self.learner_id = learner_id

    # ------------------------------------------------------------ resource_key
    def resource_key(self, kind, **identifiers):
        """按 §4.1 生成资源键; 缺关键标识就报 resource_missing。"""
        prefix = RESOURCE_KINDS.get(kind)
        if prefix is None:
            raise CoachError("resource_missing", f"未知的入口种类: {kind}")
        if prefix == "general":
            return "general"
        if prefix == "enrollment":
            key = identifiers.get("enrollment_id")
        elif prefix == "review":
            key = identifiers.get("record_id")
            if not key:
                raise CoachError("resource_missing", "复盘入口需要 record_id")
            return f"review:{key}:{identifiers.get('sgf_hash') or self.record_hash(key)}"
        else:
            field = {"enrollment": "enrollment_id", "practice-session": "practice_session_id",
                     "game": "game_id", "report": "report_id"}[prefix]
            key = identifiers.get(field)
        if not key:
            raise CoachError("resource_missing", f"{kind} 入口缺少资源标识")
        return f"{prefix}:{key}"

    def record_hash(self, record_id):
        """复盘会话键里带棋谱快照 hash, 同一盘不同版本是不同会话。"""
        if self.records is None:
            return ""
        try:
            row = self.records.get(str(record_id))
        except Exception:            # noqa: BLE001 - 棋谱缺失不该让路由崩掉
            return ""
        blob = json.dumps({key: row.get(key) for key in
                           ("id", "title", "date", "moves", "result", "size")},
                          ensure_ascii=False, sort_keys=True)
        return _hash_text(blob)

    # ------------------------------------------------------------ 解析
    def resolve(self, kind="general", activity_id=None, enrollment_id=None, resource=None,
                new_topic=False, context=None, learner_id=None, title=""):
        """§4.2 的请求解析顺序; 返回 thread 与绑定后的 ContextRef。"""
        learner_id = learner_id or self.learner_id
        self.store.ensure_learner(learner_id)
        thread = None
        resource_key = None

        # 1) 活动优先: 活动自带 thread_id。
        if activity_id:
            activity = self.store.activity(str(activity_id))
            if activity is None:
                raise CoachError("resource_missing", f"活动不存在: {activity_id}")
            thread = self.store.thread(activity["thread_id"])
            resource_key = thread["resource_key"] if thread else None

        # 2) Enrollment 次之 (还没建 Enrollment 时按资源标识开新会话)。
        if thread is None and enrollment_id:
            enrollment = self.store.enrollment(str(enrollment_id))
            if enrollment is not None:
                thread = self.store.thread(enrollment["thread_id"])
                resource_key = thread["resource_key"] if thread else None
            else:
                resource_key = self.resource_key("course", enrollment_id=enrollment_id)

        # 3) 资源引用。
        if thread is None and resource:
            resource_key = resource.get("resource_key") if isinstance(resource, dict) else None
            if not resource_key:
                identifiers = resource if isinstance(resource, dict) else {}
                resource_key = self.resource_key(kind, **identifiers)
            thread = self.store.default_thread(learner_id, resource_key)

        # 4) 还没有就按资源键新建默认会话。习题入口没有单独的 resource 参
        # 数时, 每道题一份独立训练会话: 会话标识取上下文里的
        # practice_session_id, 缺省用 question_id (前端按题传入, 两者一致),
        # 再缺省 "local", 不再硬失败。每道题的默认 Thread 互不干扰。
        created = False
        if thread is None:
            if not resource_key and kind == "practice":
                session_id = ""
                if isinstance(context, dict):
                    session_id = str(context.get("practice_session_id")
                                     or context.get("question_id") or "")
                resource_key = self.resource_key(
                    "practice", practice_session_id=session_id or "local")
            resource_key = resource_key or self.resource_key(kind)
            thread = self.store.default_thread(learner_id, resource_key)
            if thread is None:
                thread = self.store.create_thread(
                    learner_id, kind if kind in RESOURCE_KINDS else "general", resource_key,
                    title=title or self._default_title(resource_key))
                created = True

        # 5) "新话题": 同一资源下换一个新默认会话, 旧会话留在历史里。
        if new_topic:
            thread = self.store.new_default_thread(
                learner_id, thread["kind"], thread["resource_key"],
                title=thread["title"] or self._default_title(thread["resource_key"]),
                origin={"from_thread": thread["thread_id"], "reason": "new_topic"})
            created = True

        bound = self.bind(context, thread=thread)
        return {"thread": thread, "context": bound, "created": created,
                "resource_key": thread["resource_key"],
                "segments": self.store.segments(thread["thread_id"]),
                "label": self.context_label(bound)}

    @staticmethod
    def _default_title(resource_key):
        if resource_key.startswith("enrollment:"):
            return "课程学习"
        if resource_key.startswith("review:"):
            return "棋谱复盘"
        if resource_key.startswith("practice-session:"):
            return "独立训练"
        if resource_key.startswith("game:"):
            return "训练对局"
        if resource_key.startswith("report:"):
            return "Bench 报告"
        return "综合学习"

    # ------------------------------------------------------------ 上下文绑定
    def bind(self, context, thread=None):
        """§4.2 第 6 步: 从服务端读真实对象, 校验版本。"""
        ref = context_ref(context)
        if not ref:
            return ref
        if ref.get("enrollment_id"):
            enrollment = self.store.enrollment(ref["enrollment_id"])
            if enrollment is None:
                raise CoachError("resource_missing", f"课程学习记录不存在: {ref['enrollment_id']}")
            version = ref.get("course_version")
            if version is not None and int(version) != int(enrollment["course_version"]):
                raise CoachError("context_stale", "课程版本已经变了, 请刷新后继续",
                                 expected=int(enrollment["course_version"]), got=int(version))
            ref.setdefault("course_id", enrollment["course_id"])
            ref["course_version"] = int(enrollment["course_version"])
        if ref.get("record_id") and self.records is not None:
            try:
                row = self.records.get(str(ref["record_id"]))
            except Exception as exc:     # noqa: BLE001
                raise CoachError("resource_missing", f"找不到棋谱: {ref['record_id']}") from exc
            move = ref.get("move_number")
            if move is not None and int(move) > int(row.get("moves") or 0):
                raise CoachError("context_stale", "手数超出了这盘棋的范围",
                                 expected=int(row.get("moves") or 0), got=int(move))
        if ref.get("slide_id") and self.courses is not None:
            self.courses.check_slide(ref.get("course_id"), ref.get("slide_id"))
            # 互动/多选引用必须能对上真实页面 (前端新字段不被静默接受后丢弃, §7.1):
            # interaction_id 与本页投影一致; selected_coords 每个坐标在盘面范围内。
            if ref.get("interaction_id") or ref.get("selected_coords"):
                try:
                    from .course_store import student_interaction
                    bundle = self.courses.bundle(ref.get("course_id"),
                                                  ref.get("course_version"))
                    slide = bundle.slide(ref["slide_id"])
                except Exception:                                    # noqa: BLE001
                    bundle = slide = None
                if slide is not None:
                    projected = student_interaction(
                        slide, bundle.teacher_note(ref["slide_id"]))
                    if ref.get("interaction_id") \
                            and ref["interaction_id"] != projected["interaction_id"]:
                        raise CoachError(
                            "context_stale",
                            f"interaction_id 与当前页面不符: {ref['interaction_id']}",
                            expected=projected["interaction_id"],
                            got=ref["interaction_id"])
                    if ref.get("selected_coords"):
                        from .game import parse_coord
                        size = 19
                        material = bundle.materials.get(
                            str(slide.get("board_ref") or "")) or {}
                        if material.get("sgf"):
                            from .course_store import board_view as _bv
                            view = _bv(material["sgf"], None,
                                       material.get("turn") or "b")
                            if view:
                                size = int(view.get("size") or 19)
                        for coord in ref["selected_coords"]:
                            try:
                                parse_coord(coord, size)
                            except (ValueError, TypeError) as exc:
                                raise CoachError(
                                    "context_stale",
                                    f"所指坐标不合法: {coord}") from exc
        if ref.get("question_id"):
            # 习题引用必须能对上真实题库 (前端新字段不被静默接受后丢弃):
            # 查得到题面才放行, 所指坐标落在该题盘面范围内。
            state = ref.get("practice_state")
            if state and state not in ("answering", "submitted", "solution_shown",
                                       "locked_correct"):
                raise CoachError("context_stale",
                                 f"practice_state 不合法: {state}")
            studio = getattr(self.quiz, "studio", None)
            if studio is not None and hasattr(studio, "bank_get"):
                try:
                    problem_view = studio.bank_get(ref["question_id"], reveal=False)
                except Exception as exc:             # noqa: BLE001
                    raise CoachError(
                        "resource_missing",
                        f"找不到习题: {ref['question_id']}") from exc
                coords = list(ref.get("selected_coords") or [])
                if ref.get("selected_coord") and ref["selected_coord"] not in coords:
                    coords.append(ref["selected_coord"])
                if coords:
                    from .game import parse_coord
                    size = int(problem_view.get("size") or 19)
                    for coord in coords:
                        try:
                            parse_coord(coord, size)
                        except (ValueError, TypeError) as exc:
                            raise CoachError(
                                "context_stale",
                                f"所选坐标不合法: {coord}") from exc
        if thread is not None and ref.get("resource_key"):
            if ref["resource_key"] != thread["resource_key"]:
                raise CoachError("context_stale", "讨论对象与当前会话不一致",
                                 expected=thread["resource_key"], got=ref["resource_key"])
        return ref

    def _course_title_and_slide(self, ref):
        """课程名/页标题 (查不到时返回空, 调用方回退到标识符)。"""
        course_id = ref.get("course_id")
        if not course_id or self.courses is None:
            return "", ""
        try:
            view = self.courses.student_view(str(course_id),
                                             ref.get("course_version"))
        except Exception:                    # noqa: BLE001 - 标签只是展示, 不挡会话
            return "", ""
        title = str(view.get("title") or "").strip()
        slide_title = ""
        slide_id = ref.get("slide_id")
        if slide_id:
            for lesson in view.get("lessons") or []:
                for slide in lesson.get("slides") or []:
                    if slide.get("slide_id") == slide_id:
                        slide_title = str(slide.get("title") or "").strip()
                        break
                if slide_title:
                    break
        return title, slide_title

    def context_label(self, ref):
        """§4.3 输入框顶部的"正在讨论"标签。"""
        ref = ref or {}
        if ref.get("slide_id"):
            course_title, slide_title = self._course_title_and_slide(ref)
            course = course_title or ref.get("course_id") or "课程"
            page = slide_title or ref.get("slide_id")
            label = f"{course} · {page}"
            if ref.get("step_index") is not None:
                label += f" · 第{int(ref['step_index']) + 1}步"
            coords = ref.get("selected_coords") or (
                [ref["selected_coord"]] if ref.get("selected_coord") else [])
            if coords:
                label += " · 已指 " + "、".join(str(c) for c in coords[:6])
                if len(coords) > 6:
                    label += f" 等{len(coords)}个"
            return label
        if ref.get("lesson_id"):
            course_title, _ = self._course_title_and_slide(ref)
            return f"{course_title or ref.get('course_id') or '课程'} · {ref['lesson_id']}"
        if ref.get("record_id"):
            move = ref.get("move_number")
            return f"棋谱 {ref['record_id']}" + (f" · 第 {move} 手" if move else "")
        if ref.get("question_id"):
            label = f"习题 {ref['question_id']}"
            coords = ref.get("selected_coords") or (
                [ref["selected_coord"]] if ref.get("selected_coord") else [])
            if coords:
                label += " · 已选 " + "、".join(str(c) for c in coords[:6])
            state_names = {"answering": "作答中", "submitted": "已提交",
                           "solution_shown": "已看解答", "locked_correct": "已答对"}
            state_name = state_names.get(ref.get("practice_state") or "")
            if state_name:
                label += " · " + state_name
            return label
        if ref.get("game_id"):
            return f"对局 {ref['game_id']}"
        if ref.get("report_id"):
            return f"Bench 报告 {ref['report_id']}"
        if ref.get("enrollment_id"):
            return f"课程学习 {ref['enrollment_id']}"
        return "综合学习"

    # ------------------------------------------------------------ TransferPacket
    def transfer_packet(self, source_thread_id, source_context, learning_goal,
                        concept_ids=None, evidence_refs=None, disclosure="teaching"):
        """§4.4: 复盘进微课时, 把来源、目标与证据打包传给新课程会话。"""
        packet = {
            "source_thread_id": source_thread_id,
            "source_context": context_ref(source_context),
            "learning_goal": learning_goal or "",
            "concept_ids": list(concept_ids or []),
            "evidence_refs": list(evidence_refs or []),
            "disclosure": disclosure if disclosure in DISCLOSURE else "teaching",
        }
        packet["transfer_id"] = "transfer-" + _hash_text(json.dumps(packet, ensure_ascii=False,
                                                                    sort_keys=True))[:10]
        return packet

    # ------------------------------------------------------------ 披露策略
    def disclosure(self, mode, activity_state="ready", activity=None):
        """§5.3: 按 mode 与活动状态给出这一轮允许返回什么。"""
        mode = mode if mode in DISCLOSURE else "student"
        state = activity_state or "ready"
        table = DISCLOSURE[mode]
        allow_answer, max_hint = table.get(state, table["ready"])
        if activity is not None:
            state = activity.get("state") or state
            allow_answer, max_hint = table.get(state, (allow_answer, max_hint))
        return {"mode": mode, "state": state,
                "allow_answer": bool(allow_answer), "max_hint_level": int(max_hint)}

    def practice_disclosure(self, ref, attempted=False, mode="student"):
        """习题页披露: 未提交时只许一层提示、不给答案; 已提交/看过解答后可复盘。

        ``attempted`` 是服务端题库作答记录 (前端 practice_state 只作辅助),
        服务端有记录时一律按已提交处理, 不采信前端单方声明的未答状态。
        """
        ref = ref or {}
        revealed = bool(attempted) or ref.get("practice_state") in (
            "submitted", "solution_shown", "locked_correct")
        return self.disclosure(mode, "submitted" if revealed else "awaiting_student")
