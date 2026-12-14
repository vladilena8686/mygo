"""三个教学 Agent 的工具权限矩阵 (P0, 对应测试修复方案 §2.3)。

矩阵是服务端的唯一真相: 注册表声明、工具发现、实际调用都按同一份映射过滤。
未列出的工具默认拒绝; 新增注册工具时 `assert_complete` 会报告缺失项。

三个教学 Agent 共用现有运行角色:
- head_coach 主教练: general/主教练会话, 运行角色 coach;
- author 课程作者: 运行角色 author;
- practice_coach 习题教练: 习题与课内会话, 运行角色 coach。
"""

from .coach_store import CoachError

__all__ = ["AGENT_ROLES", "AGENT_ROLE_LIMITS", "AGENT_PERMISSIONS",
           "agent_role_for_run", "allowed_for_agent", "assert_complete",
           "column_tools", "missing_tools", "PermissionMatrixError"]

AGENT_ROLES = ("head_coach", "author", "practice_coach")

# 每列工具上限 (§2.3): 主教练 35、课程作者 36、习题教练 15。
AGENT_ROLE_LIMITS = {"head_coach": 35, "author": 36, "practice_coach": 15}

_ALL = AGENT_ROLES
_HEAD_AUTHOR = ("head_coach", "author")
_HEAD_PRACTICE = ("head_coach", "practice_coach")
_HEAD = ("head_coach",)
_AUTHOR = ("author",)
_PRACTICE = ("practice_coach",)

# 工具 ID -> 可以获得授权的列。共享工具分别计入各 Agent 的上限。
AGENT_PERMISSIONS = {
    # 工具目录与结果
    "list_tools": _ALL,
    "describe_tool": _ALL,
    "get_operation_result": _ALL,
    # 当前对象与教学技能
    "get_learning_context": _ALL,
    "load_teaching_skill": _ALL,
    # 知识图谱
    "query_knowledge_graph": _ALL,
    # 棋盘事实
    "get_position": _ALL,
    "inspect_groups": _ALL,
    "inspect_eyes": _ALL,
    # 死活与变化
    "prove_life": _ALL,
    "replay_variation": _ALL,
    # 题面与参考解
    "get_problem": ("author", "practice_coach"),
    # 课程与题库检索
    "search_courses": _HEAD_AUTHOR,
    "find_problems": _HEAD_AUTHOR,
    # 任务工作区
    "task_get": _HEAD_AUTHOR,
    "task_update_plan": _HEAD_AUTHOR,
    "task_record_finding": _HEAD_AUTHOR,
    "task_request_user": _HEAD_AUTHOR,
    "task_complete": _HEAD_AUTHOR,
    # 任务草稿
    "draft_create": _HEAD_AUTHOR,
    "draft_read": _HEAD_AUTHOR,
    "draft_patch": _HEAD_AUTHOR,
    "draft_list": _HEAD_AUTHOR,
    # 档案与表现
    "get_learner_summary": _HEAD,
    "learning_snapshot": _HEAD,
    "get_attempts": _HEAD,
    "get_training_stats": _HEAD,
    # 学习进度
    "get_course_progress": _HEAD_PRACTICE,
    # 实战复盘
    "list_records": _HEAD,
    "get_review": _HEAD,
    "get_stats": _HEAD,
    # 委派备课
    "request_course_generation": _HEAD,
    # 方案定稿
    "training_validate": _HEAD,
    "training_publish": _HEAD,
    # 调整与笔记
    "revise_study_plan": _HEAD,
    "write_note": _HEAD,
    # 选材与证据
    "adopt_bank_problem": _AUTHOR,
    "get_evidence": _AUTHOR,
    # 制作与验证素材
    "material_create": _AUTHOR,
    "material_verify": _AUTHOR,
    "blueprint_check": _AUTHOR,
    # 草稿试验
    "experiment_position": _AUTHOR,
    "experiment_replay": _AUTHOR,
    # 课页与修订
    "list_interactions": _AUTHOR,
    "load_course_draft": _AUTHOR,
    # 课程交付
    "course_validate": _AUTHOR,
    "course_preview": _AUTHOR,
    "course_publish": _AUTHOR,
    # 拆分备课
    "delegate_course_generation": _AUTHOR,
    # 判题与学习事件
    "grade_problem": _PRACTICE,
    "submit_learning_event": _PRACTICE,
}


class PermissionMatrixError(CoachError, ValueError):
    """工具权限矩阵不完整 (同时是 ValueError, 便于构建期断言)。"""

    def __init__(self, message):
        super().__init__("provider_error", message)


def column_tools(agent_role):
    """返回某一列的全部工具名 (按矩阵顺序)。未知列返回空元组。"""
    if agent_role not in AGENT_ROLES:
        return ()
    return tuple(name for name, columns in AGENT_PERMISSIONS.items()
                 if agent_role in columns)


def allowed_for_agent(tool_name, agent_role):
    """该工具是否在指定教学列的映射里; 未知工具或列一律 False (默认拒绝)。"""
    if agent_role not in AGENT_ROLES:
        return False
    return agent_role in AGENT_PERMISSIONS.get(str(tool_name or ""), ())


def missing_tools(tool_names):
    """已注册但未列入矩阵的工具名: 默认拒绝, 并用于构建期报告。"""
    known = set(AGENT_PERMISSIONS)
    return sorted({str(name) for name in (tool_names or ()) if name not in known})


def assert_complete(tool_names):
    """校验注册表里的每个工具都在矩阵中; 缺项立即报错, 不允许默认放行。"""
    missing = missing_tools(tool_names)
    if missing:
        raise PermissionMatrixError(
            "工具权限矩阵缺少注册工具: " + ", ".join(missing)
            + "。未列出的工具默认拒绝, 请先在 llmboard/agent_permissions.py 分配列。")
    return True


def _row(store, getter_name, ident):
    """容错读取会话/活动行: 缺少 store、方法或记录时返回 None。"""
    if store is None or not ident:
        return None
    getter = getattr(store, getter_name, None)
    if not callable(getter):
        return None
    try:
        row = getter(ident)
    except Exception:                            # noqa: BLE001 - 解析权限不能因读表失败中断
        return None
    return row if isinstance(row, dict) else None


def agent_role_for_run(store, run, disclosure=None):
    """按运行角色、显式声明、会话资源与活动解析本轮使用的教学列。

    优先级: 作者运行 -> 显式且合法的 agent_role -> 习题/课内会话 -> 有活动的运行
    -> 主教练。缺行、缺 store 或读表失败都按后续规则继续, 不阻断执行。
    """
    run = run or {}
    if str(run.get("role") or "") == "author":
        return "author"
    allow = disclosure if isinstance(disclosure, dict) else {}
    explicit = str(allow.get("agent_role") or "").strip()
    if explicit in AGENT_ROLES:
        return explicit
    thread = _row(store, "thread", run.get("thread_id"))
    resource_key = str((thread or {}).get("resource_key") or "")
    if resource_key.startswith(("practice-session:", "enrollment:")):
        return "practice_coach"
    activity = _row(store, "activity", run.get("activity_id"))
    if activity is not None and activity.get("kind") is not None:
        return "practice_coach"
    return "head_coach"
