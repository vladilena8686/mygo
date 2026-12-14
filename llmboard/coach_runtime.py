"""教练的持久运行时: Run 生命周期、工具操作、检查点、事件、取消与恢复。

对应设计稿 docs/coach-harness-upgrade.md §6.2 / §7:
- §7.1 Run 状态 queued/running/waiting_tool/awaiting_review/succeeded/partial/failed/cancelled,
  Activity 状态 ready/active/awaiting_student/submitted/completed/needs_review;
- §7.2 每个步骤: 读检查点 -> 调模型 -> 校验 -> 持久化工具意图 -> 执行 -> 存结果与检查点
  -> 发事件 -> 继续或结束;
- §7.3 检查点保存目标、已完成步骤、待处理工具调用、产物版本、验证结果、活动引用与剩余预算;
- §7.4 RunConfig 决定输出额度、步数、工具次数与截止时间, 预算结束返回 partial。

运行时只管执行与留痕; 会话路由在 coach_context, 领域工具在 tool_registry。
"""

import hashlib
import json
import threading
import time

from .agent_permissions import (AGENT_ROLES, agent_role_for_run,
                                allowed_for_agent)
from .ai import _reasoning_text
from .coach_session import (KEEP_TOKENS, prune_tool_outputs, split_turns,
                            tokens_of)
from .coach_store import CoachError
from .game import GameError

__all__ = ["CoachRuntime", "ToolRegistry", "RunConfig", "RUN_STATES", "ACTIVITY_STATES",
           "EVENT_TYPES"]

RUN_STATES = ("queued", "running", "waiting_tool", "awaiting_review", "succeeded",
              "partial", "failed", "cancelled", "recoverable")
ACTIVITY_STATES = ("ready", "active", "awaiting_student", "submitted", "completed",
                   "needs_review")
EVENT_TYPES = ("run.started", "context.bound", "skill.loaded", "model.delta", "model.completed",
               "model.retry",
               "reasoning.delta", "tool.started", "tool.completed", "artifact.saved",
               "stage.started", "stage.completed",
               "validation.completed", "activity.awaiting_student", "run.finished",
               "task.created", "task.updated", "task.waiting", "task.replanned",
               "task.completed", "observation.saved", "artifact.patched", "plan.updated")

DEFAULT_MAX_OUTPUT_TOKENS = 10_000
PLAN_TOOLS = frozenset({
    "get_learner_summary", "learning_snapshot", "get_course_progress",
    "search_courses", "find_problems", "request_course_generation",
    "task_get", "task_update_plan", "task_record_finding", "task_request_user", "task_complete",
    "draft_create", "draft_patch", "draft_list", "draft_read",
    "training_validate", "training_publish",
})


def is_learning_plan(task):
    return bool(task and task.get("intent") == "training_plan"
                and (task.get("constraints") or {}).get("learning_topic"))


TOOL_RESULT_MAX_CHARS = 12_000     # 单条工具结果进上下文的上限, 超出截断中段并标记


class RunConfig:
    """§7.4 的运行配置。"""

    def __init__(self, max_output_tokens=DEFAULT_MAX_OUTPUT_TOKENS, max_steps=6,
                 max_tool_calls=12, deadline_seconds=1800, token_budget=None):
        self.max_output_tokens = max(1, int(max_output_tokens or DEFAULT_MAX_OUTPUT_TOKENS))
        self.max_steps = max(1, int(max_steps or 6))
        self.max_tool_calls = max(0, int(max_tool_calls if max_tool_calls is not None else 12))
        self.deadline_seconds = max(1, int(deadline_seconds or 1800))
        self.token_budget = token_budget

    def to_dict(self):
        return {"max_output_tokens": self.max_output_tokens, "max_steps": self.max_steps,
                "max_tool_calls": self.max_tool_calls,
                "deadline_seconds": self.deadline_seconds,
                "token_budget": self.token_budget}

    @classmethod
    def from_dict(cls, data):
        data = data or {}
        return cls(max_output_tokens=data.get("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS),
                   max_steps=data.get("max_steps", 6),
                   max_tool_calls=data.get("max_tool_calls", 12),
                   deadline_seconds=data.get("deadline_seconds", 1800),
                   token_budget=data.get("token_budget"))


class ToolRegistry:
    """§6.2 的教学工具注册表: schema、执行函数、角色权限与披露级别。"""

    def __init__(self, enforce_agent_permissions=False):
        self._tools = {}
        # 只有完整的教学注册表 (build_registry 且主教练/作者工具都就绪) 才按
        # §2.3 矩阵执行; 测试或旧链路的局部注册表保持原有角色/披露检查。
        self.enforce_agent_permissions = bool(enforce_agent_permissions)

    def register(self, name, description, parameters, handler, roles=("coach",),
                 min_disclosure="student", cost="", writes=False, limits=""):
        self._tools[name] = {
            "name": name, "description": description, "parameters": parameters or {},
            "handler": handler, "roles": tuple(roles), "min_disclosure": min_disclosure,
            "cost": str(cost or ""), "writes": bool(writes), "limits": str(limits or ""),
        }
        return self

    def get(self, name):
        tool = self._tools.get(name)
        if tool is None:
            raise CoachError("resource_missing", f"未知工具: {name}")
        return tool

    def registered_names(self):
        """全部已注册工具名 (含未分配给任何教学列的工具, 供矩阵完整性检查)。"""
        return list(self._tools)

    @staticmethod
    def _require_agent_role(agent_role):
        if agent_role is not None and agent_role not in AGENT_ROLES:
            raise CoachError("provider_error", f"未知教学角色: {agent_role}")

    def names(self, role="coach", agent_role=None):
        self._require_agent_role(agent_role)
        return [name for name, tool in self._tools.items()
                if role in tool["roles"]
                and (agent_role is None or allowed_for_agent(name, agent_role))]

    def schemas(self, role="coach", names=None, agent_role=None):
        """给模型看的工具声明。"""
        self._require_agent_role(agent_role)
        out = []
        for name in (self.names(role, agent_role=agent_role)
                     if names is None else names):
            if agent_role is not None and not allowed_for_agent(name, agent_role):
                continue
            tool = self._tools[name]
            out.append({"type": "function", "function": {
                "name": name, "description": tool["description"],
                "parameters": tool["parameters"] or {"type": "object", "properties": {}},
            }})
        return out

    def catalog(self, role="coach", agent_role=None):
        """精简目录 (渐进发现第一层): 名称、用途、成本与写入标记, 不带参数 schema。"""
        return [{"name": name, "description": self._tools[name]["description"],
                 "cost": self._tools[name].get("cost") or "",
                 "writes": bool(self._tools[name].get("writes"))}
                for name in self.names(role, agent_role=agent_role)]

    def describe(self, name, role="coach", agent_role=None):
        """单个工具的详细契约 (第二层): 真实 schema、前置与限制。"""
        self._require_agent_role(agent_role)
        if agent_role is not None and not allowed_for_agent(name, agent_role):
            raise CoachError("provider_error", f"{agent_role} 不能调用 {name}")
        tool = self.get(name)
        if role not in tool["roles"]:
            raise CoachError("provider_error", f"角色 {role} 不能调用 {name}")
        return {"name": name, "description": tool["description"],
                "parameters": tool["parameters"] or {"type": "object", "properties": {}},
                "roles": list(tool["roles"]), "min_disclosure": tool["min_disclosure"],
                "cost": tool.get("cost") or "", "writes": bool(tool.get("writes")),
                "limits": tool.get("limits") or ""}

    def allows(self, name, role, disclosure, agent_role=None):
        policy_role = agent_role
        if policy_role is None and isinstance(disclosure, dict):
            policy_role = disclosure.get("agent_role")
        self._require_agent_role(policy_role)
        if policy_role is not None and not allowed_for_agent(name, policy_role):
            raise CoachError("provider_error", f"{policy_role} 不能调用 {name}")
        tool = self.get(name)
        if role not in tool["roles"]:
            raise CoachError("provider_error", f"角色 {role} 不能调用 {name}")
        order = ("student", "teaching", "teacher")
        if order.index(disclosure.get("mode", "student")) < order.index(tool["min_disclosure"]):
            raise CoachError("provider_error", f"当前阶段不能调用 {name}")
        return tool


class CoachRuntime:
    """把一次教练请求变成可追踪、可中断、可恢复的 Run。"""

    def __init__(self, store, registry, client=None, learner_id="local", client_factory=None):
        self.store = store
        self.registry = registry
        self.client = client
        self.client_factory = client_factory
        self.learner_id = learner_id
        self._cancelled = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------ Run
    def create_run(self, thread_id, activity_id=None, role="coach", backend="api",
                   model_config=None, config=None, parent_run_id=None, task_id=None,
                   request_id=None):
        run = self.store.create_run(thread_id, activity_id=activity_id, role=role,
                                    backend=backend, model_config=model_config or {},
                                    budget=(config or RunConfig()).to_dict(),
                                    parent_run_id=parent_run_id, task_id=task_id,
                                    request_id=request_id)
        return run

    def config_of(self, run):
        return RunConfig.from_dict(run.get("budget") or {})

    def cancel(self, run_id):
        """§7.4: 取消只停掉后续派发, 已返回的产物保留。"""
        with self._lock:
            self._cancelled[run_id] = True
        self.store.append_event(run_id, "run.finished", {"status": "cancelled"})
        return self.store.update_run(run_id, status="cancelled")

    def is_cancelled(self, run_id):
        with self._lock:
            return bool(self._cancelled.get(run_id))

    def resume(self, run_id):
        """§7.3: 从最近完整检查点创建后继 Run, 原运行配置保留在父运行里。

        已消耗的步数与工具次数跟着检查点一起继承; 截止时间重新起算,
        免得隔夜恢复的运行一上来就过期。
        """
        run = self.store.run(run_id)
        if run is None:
            raise CoachError("resource_missing", f"运行不存在: {run_id}")
        if run["status"] not in ("failed", "partial", "cancelled", "recoverable", "interrupted"):
            raise CoachError("provider_error", f"当前状态不能恢复: {run['status']}")
        checkpoint = dict(run.get("checkpoint") or {})
        checkpoint["started_monotonic"] = time.monotonic()
        successor = self.create_run(run["thread_id"], activity_id=run.get("activity_id"),
                                    role=run["role"], backend=run["backend"],
                                    model_config=run.get("model_config") or {},
                                    config=self.config_of(run), parent_run_id=run_id,
                                    task_id=run.get("task_id"))
        self.store.update_run(successor["run_id"], checkpoint=checkpoint)
        self.emit(run_id, "run.finished", {"status": "resumed",
                                           "successor": successor["run_id"]})
        return self.store.run(successor["run_id"])

    def recover_interrupted(self):
        """§7.3: 服务重启后把遗留的 running 任务标成可恢复。"""
        rows = self.store.query("SELECT run_id FROM runs WHERE status IN"
                                " ('running','waiting_tool','awaiting_review')")
        for row in rows:
            self.store.update_run(row["run_id"], status="recoverable")
            self.store.append_event(row["run_id"], "run.finished",
                                    {"status": "recoverable", "reason": "service_restart"})
        return len(rows)

    # ------------------------------------------------------------ 事件
    def emit(self, run_id, event_type, payload=None):
        if event_type not in EVENT_TYPES:
            raise CoachError("provider_error", f"未知事件类型: {event_type}")
        return self.store.append_event(run_id, event_type, payload or {})

    def events(self, run_id, since=0):
        return self.store.events(run_id, since=since)

    # ------------------------------------------------------------ 执行
    def execute(self, run_id, build_messages=None, mode="student", responder=None,
                disclosure=None, thread_id=None, goal="", summary="",
                agent_task_id=None, completion_check=None):
        """跑一次 Run。

        build_messages(checkpoint) -> 本轮发给模型的消息 (恢复运行时可省);
        responder(messages, max_tokens, tools) -> {"message": {...}, "usage": {...}}。
        """
        run = self.store.run(run_id)
        if run is None:
            raise CoachError("resource_missing", f"运行不存在: {run_id}")
        if run.get("status") == "cancelled":
            return {"run_id": run_id, "status": "cancelled",
                    "steps": [], "error": run.get("error") or "运行已取消"}
        if run.get("task_id"):
            task = self.store.agent_task(str(run["task_id"]))
            if task is not None and task.get("status") in ("cancelled",):
                self.store.update_run(run_id, status="cancelled",
                                      error="任务已取消,运行未执行")
                return {"run_id": run_id, "status": "cancelled",
                        "steps": [], "error": "任务已取消"}
        config = self.config_of(run)
        checkpoint = dict(run.get("checkpoint") or {})
        allow = disclosure or {"mode": mode, "state": "ready", "allow_answer": False,
                               "max_hint_level": 0}
        # §2.3: 同一份权限矩阵用于 schema 声明与实际调用; 每轮按运行/会话/活动复核。
        # 局部/测试注册表 (没有完整教学工具) 默认不启用矩阵, 保留既有行为。
        policy_on = bool(getattr(self.registry, "enforce_agent_permissions", False)
                         or (isinstance(allow, dict) and allow.get("agent_role")))
        agent_role = (agent_role_for_run(self.store, run, disclosure=allow)
                      if policy_on else None)
        if agent_role is not None:
            allow = {**allow, "agent_role": agent_role}
        self.store.update_run(run_id, status="running")
        self.emit(run_id, "run.started", {"role": run["role"], "budget": config.to_dict()})
        if run.get("activity_id"):
            self.emit(run_id, "context.bound",
                      {"activity_id": run["activity_id"], "checkpoint": _public(checkpoint)})
        client = None
        if responder is None:
            try:
                client = (self.client_factory(dict(run.get("model_config") or {}),
                                              session_id=run["thread_id"])
                          if self.client_factory is not None else self.client)
            except GameError as exc:
                raise CoachError("provider_error", str(exc)) from exc
            if client is None:
                raise CoachError("provider_error", "没有可用的模型客户端")
            try:
                # 传输层重试事件落到本 Run 时间线 (第几次/原因/等待), 不含请求细节。
                client.on_retry = lambda info: self.emit(run_id, "model.retry", info)
            except Exception:                    # noqa: BLE001 - 无回调属性的客户端按原样跑
                pass
            # 客户端构建失败 (无可用模型等) 统一成 provider_error, 与作者链路一致。
            responder = lambda messages, max_tokens, tools: self._client_responder(
                messages, max_tokens, tools, client=client)
        saved = checkpoint.get("messages")
        if isinstance(saved, list) and saved:
            messages = list(saved)                    # 从检查点恢复对话
        elif build_messages is None:
            raise CoachError("provider_error", "没有可用的对话内容, 且检查点里没有历史")
        else:
            messages = list(build_messages(checkpoint))
        # 下面会按当前提供商补齐/剥离 reasoning_content, 先做浅拷贝,
        # 不把这份请求专用的整理结果写回旧检查点。
        messages = [dict(item) if isinstance(item, dict) else item for item in messages]
        # DeepSeek 思考模式带 tools 时, 历史 assistant 的 reasoning_content 必须
        # 原样回传, 否则下一轮直接 400 (官方 thinking-mode 文档)。旧检查点没有存
        # 推理时用空串补齐: 空串能通过校验, 让失败任务至少可以恢复续跑。
        replay_reasoning = _replay_reasoning(run, client)
        if replay_reasoning:
            for item in messages:
                if isinstance(item, dict) and item.get("role") == "assistant" \
                        and not isinstance(item.get("reasoning_content"), str):
                    item["reasoning_content"] = ""
        else:
            # 换到非 DeepSeek 模型时不要把上一家的推理字段带进请求。
            for item in messages:
                if isinstance(item, dict):
                    item.pop("reasoning_content", None)
        done_steps = int(checkpoint.get("steps") or 0)
        tool_calls = int(checkpoint.get("tool_calls") or 0)
        started = checkpoint.get("started_monotonic") or time.monotonic()
        usage = dict(checkpoint.get("usage") or {"input": 0, "output": 0})
        goal = goal or checkpoint.get("goal") or ""
        summary = summary or checkpoint.get("summary") or ""
        artifacts = list(checkpoint.get("artifacts") or [])
        validation = dict(checkpoint.get("validation") or {})
        pending = list(checkpoint.get("pending_tool_calls") or [])
        status = "succeeded"
        error = ""
        answered = False
        steps = []
        overflow_retried = False
        # ---- AgentTask 绑定 (§3/§4/§9): 任务状态跨 Run 持久, 每轮绑最新 revision。
        task_id = agent_task_id or run.get("task_id")
        task_state = {"revision": None, "no_progress": {}, "issue_loop": {}}

        def load_task():
            if not task_id:
                return None
            try:
                return self.store.agent_task(task_id)
            except Exception:                    # noqa: BLE001 - 无任务表时按无绑定跑
                return None

        def task_event(event_type, payload):
            if task_id:
                try:
                    self.store.append_agent_task_event(task_id, event_type, payload)
                except Exception:                # noqa: BLE001
                    pass

        def seen_revision(fresh=None):
            # 模型实际看到的任务版本: 每轮开头注入给模型的 revision (task_state),
            # 不是回复回来后数据库恰好最新的版本 (精炼 §5.3/RF-10)。
            if task_state.get("revision") is not None:
                return int(task_state["revision"])
            current = fresh or load_task()
            return int((current or {}).get("revision") or 0)

        def make_delivery(answer="", purpose="substantive_answer", source="runtime"):
            return {"task_id": task_id, "task_revision": seen_revision(),
                    "run_id": run_id, "message_id": "",
                    "purpose": purpose, "source": source}

        def evaluate(task=None, answer="", delivery=None):
            fresh = task or load_task()
            if fresh is None:
                return {"ok": True, "missing": [], "checks": []}
            probe = dict(fresh)
            if answer or delivery is not None:
                merged = dict(probe.get("result") or {})
                if answer:
                    merged["answer"] = answer
                if delivery is not None:
                    merged["answer_delivery"] = delivery
                probe["result"] = merged
            if completion_check is not None:
                return completion_check(probe)
            from .agent_tasks import evaluate_completion
            return evaluate_completion(probe, self.store)

        def finish_task(new_status, answer="", result_patch=None, delivery=None):
            fresh = load_task()
            if fresh is None:
                return
            merged = dict(fresh.get("result") or {})
            merged.update(result_patch or {})
            if answer:
                # 新一次成功交付覆盖旧会话的答复 (旧主教练任务跨轮复用时)。
                merged["answer"] = answer
            if delivery is not None:
                merged["answer_delivery"] = delivery
            fields = {"status": new_status, "result": merged}
            if new_status in ("failed", "partial"):
                fields["error"] = error or new_status
            try:
                self.store.update_agent_task(task_id, **fields)
            except Exception:                    # noqa: BLE001
                pass
            if new_status in ("succeeded", "partial", "failed", "cancelled"):
                try:
                    self.store.release_task_budget(task_id)
                except Exception:                # noqa: BLE001
                    pass
            task_event("task.completed" if new_status == "succeeded" else "task.updated",
                       {"status": new_status, "run_id": run_id})
        # ---- 调用账本 (精炼 §4.2): 稳定 call_id = run_id/序号, 同一回执重复处理
        # 只计一次; 无 usage 的调用记 unknown, 不默认免费。子树用量按根任务归账。
        _invocation = {"n": 0}
        try:
            _prior_calls = sum(1 for event in self.store.events(run_id, limit=10000)
                               if event.get("type") == "model.completed")
        except Exception:                        # noqa: BLE001
            _prior_calls = 0
        _unknown_at_start = 0

        def root_task_id():
            current = load_task()
            seen = set()
            while current is not None and current.get("parent_task_id") \
                    and current.get("task_id") not in seen:
                seen.add(current.get("task_id"))
                parent = self.store.agent_task(current["parent_task_id"]) \
                    if hasattr(self.store, "agent_task") else None
                if parent is None:
                    break
                current = parent
            return (current or {}).get("task_id") or task_id or ""

        def record_call(usage_payload, status):
            if not task_id:
                return
            _invocation["n"] += 1
            call_id = f"{run_id}/call-{_prior_calls + _invocation['n']}"
            try:
                self.store.record_model_call(call_id, task_id, root_task_id(),
                                             usage=usage_payload, status=status,
                                             run_id=run_id)
            except Exception:                    # noqa: BLE001
                pass
            if status == "unknown":
                try:
                    self.store.add_agent_task_usage(task_id, {"unknown_calls": 1})
                except Exception:                # noqa: BLE001
                    pass

        def invoke_responder(messages_, remaining_, schemas_):
            try:
                outcome = responder(messages_, remaining_, schemas_)
            except Exception:
                record_call(None, "unknown")
                raise
            call_usage = outcome.get("usage") or {}
            numeric = {key: value for key, value in call_usage.items()
                       if isinstance(value, (int, float))}
            record_call(numeric if numeric else None,
                        "reported" if numeric else "unknown")
            return outcome

        # 无进展计数跨 Run 保留 (精炼 §7.1): 从任务 result 恢复, 变化时回写。
        if task_id:
            try:
                saved_result = (load_task() or {}).get("result", {}) or {}
                saved_progress = saved_result.get("no_progress") or {}
                if isinstance(saved_progress, dict):
                    task_state["no_progress"] = dict(saved_progress)
                saved_loop = saved_result.get("issue_loop") or {}
                if isinstance(saved_loop, dict):
                    task_state["issue_loop"] = dict(saved_loop)
            except Exception:                    # noqa: BLE001
                pass

        # 未知用量熔断按本 Run 计 (恢复是一次新的显式尝试); 累计 unknown_calls
        # 仍留在任务用量里不清零。
        if task_id:
            try:
                _unknown_at_start = int(
                    self.store.subtree_usage(root_task_id()).get("unknown_calls") or 0)
            except Exception:                    # noqa: BLE001
                _unknown_at_start = 0

        def persist_no_progress():
            if not task_id or not (task_state["no_progress"]
                                   or task_state.get("issue_loop")):
                return
            fresh = load_task()
            if fresh is None:
                return
            merged = dict(fresh.get("result") or {})
            merged["no_progress"] = dict(task_state["no_progress"])
            merged["issue_loop"] = dict(task_state.get("issue_loop") or {})
            try:
                self.store.update_agent_task(task_id, result=merged)
            except Exception:                    # noqa: BLE001
                pass

        try:
            for _ in range(config.max_steps):
                if self.is_cancelled(run_id):
                    status = "cancelled"
                    break
                if done_steps >= config.max_steps:
                    status = "partial"
                    error = "达到最大步数"
                    break
                if time.monotonic() - started > config.deadline_seconds:
                    status = "partial"
                    error = "超过运行截止时间"
                    break
                if task_id:
                    current_task = load_task()
                    if current_task is None:
                        task_id = None
                    elif current_task.get("status") == "cancelled":
                        status = "cancelled"
                        break
                    else:
                        revision = int(current_task.get("revision") or 0)
                        if task_state["revision"] is None:
                            task_state["revision"] = revision
                        elif revision != task_state["revision"]:
                            # 用户补充已并入新 revision: 注入契约差异 + 补充原文,
                            # 旧动作不得越过新约束 (只注入约束 JSON 时纯文本补充不可见)。
                            task_state["revision"] = revision
                            latest_text = ""
                            for finding in reversed(current_task.get("findings") or []):
                                if isinstance(finding, dict) \
                                        and finding.get("kind") == "user_input":
                                    latest_text = str(finding.get("text") or "")[:500]
                                    break
                            messages.append({"role": "system", "content":
                                "任务已更新到 revision " + str(revision) + ", 用户约束: "
                                + json.dumps(current_task.get("constraints") or {},
                                             ensure_ascii=False)
                                + (("。用户补充原文: " + latest_text) if latest_text else "")
                                + "。仍有效的草稿继续使用; 与新约束冲突的动作必须先重读"
                                  "任务状态 (task_get) 再执行, 发布时带最新 expected_task_revision。"})
                            self.emit(run_id, "task.updated",
                                      {"task_id": task_id, "revision": revision})
                        budget = current_task.get("budget") or {}
                        cap = budget.get("max_total_tokens") or budget.get("token_budget")
                        used = current_task.get("usage") or {}
                        # 预算按计费口径 (新增输入+输出), 缓存命中部分不重复计。
                        total_used = _billable_tokens(used)
                        if cap and total_used >= int(cap):
                            status = "partial"
                            error = "任务累计 token 预算耗尽, 草稿已保留"
                            break
                        # 子树预算 (精炼 §4.2): 祖先的去重用量 + 兄弟的活跃预留
                        # 一起约束派发; 子任务自身预留额就是它能用的上限。
                        root_id = root_task_id()
                        if root_id:
                            subtree = self.store.subtree_usage(root_id)
                            if int(subtree.get("unknown_calls") or 0) - _unknown_at_start >= 5:
                                status = "partial"
                                error = "未知用量的模型调用过多, 停止派发以免绕过预算 (记录为 unknown)"
                                break
                            root_task = self.store.agent_task(root_id) or {}
                            root_budget = root_task.get("budget") or {}
                            root_cap = root_budget.get("max_total_tokens") \
                                or root_budget.get("token_budget")
                            if root_cap:
                                reserved = self.store.reserved_tokens(root_id)
                                own = self.store.budget_reservation(task_id)
                                own_active = int(own.get("reserved_tokens") or 0) \
                                    if own and own.get("status") == "active" else 0
                                subtree_billable = int(
                                    subtree.get("billable_tokens")
                                    or _billable_tokens(subtree))
                                if subtree_billable \
                                        + max(0, reserved - own_active) >= int(root_cap):
                                    status = "partial"
                                    error = "任务树预算耗尽 (祖先用量与兄弟预留合计已达根上限), 草稿已保留"
                                    break
                                # own_active 只用于把自己的预留从 reserved 中扣除:
                                # 兄弟预留占满根额度时本任务也不能再派发。
                # 工具预算用尽后仍允许模型收尾, 只是不再下发工具。
                allow_tools = tool_calls < config.max_tool_calls
                schemas = (self.registry.schemas(run["role"], agent_role=agent_role)
                           if allow_tools else [])
                if task_id and is_learning_plan(current_task):
                    schemas = [s for s in schemas if s["function"]["name"] in PLAN_TOOLS]
                elif task_id or not allow.get("plan_base_key"):
                    schemas = [s for s in schemas if s["function"]["name"] != "revise_study_plan"]
                # opencode 式裁剪: 更早的工具输出正文可清时清掉 (保护最近两轮,
                # 省下不足阈值时 prune 自己就放弃, 不扰动前缀缓存)。
                messages, _pruned = prune_tool_outputs(messages)
                remaining = max(256, config.max_output_tokens - int(usage.get("output") or 0))
                try:
                    result = invoke_responder(messages, remaining, schemas)
                except GameError as exc:
                    # 服务端报上下文超限时压缩一次再重试 (官方 harness 的溢出处理);
                    # 只重试一次, 再失败就按正常失败落盘, 不无限循环。
                    if overflow_retried or not _is_context_overflow(exc):
                        raise
                    overflow_retried = True
                    messages, dropped = _compact_overflow(messages)
                    self.emit(run_id, "context.bound",
                              {"compacted": True, "reason": "overflow",
                               "dropped_messages": dropped})
                    result = invoke_responder(messages, remaining, schemas)
                message = result.get("message") or {}
                usage = _merge_usage(usage, result.get("usage"))
                # 可读推理才发事件给前端 (加密项跳过): 前端据此显示思考步骤,
                # 没有明文推理的模型只显示状态与工具步骤, 不假装有思考内容。
                reasoning, encrypted = _reasoning_text(
                    message.get("reasoning_content"), message.get("reasoning"),
                    message.get("reasoning_details"))
                # 回传给 API 的必须是该回合原始的 reasoning_content; 拼接后的
                # reasoning 只用于界面展示 (可能夹了网关摘要/加密提示)。
                reasoning_text = message.get("reasoning_content")
                if not isinstance(reasoning_text, str):
                    reasoning_text = ""
                if reasoning:
                    self.emit(run_id, "reasoning.delta", {"content": reasoning})
                elif encrypted:
                    # 透明说明而不是假装没有思考: 网关只回加密推理项时原文不可见。
                    self.emit(run_id, "reasoning.delta",
                              {"note": True,
                               "content": "（该模型仅返回加密推理项，推理原文不可见）"})
                # 规划时，草拟的文字可能仍会被完成检查拒绝。通过后才向会话交付。
                planning = bool(task_id and is_learning_plan(current_task))
                if not planning:
                    self.emit(run_id, "model.delta", {"content": message.get("content") or ""})
                # 逐调用用量事件: 前端能逐条看到这一步的输入与缓存命中,
                # 不必只看运行结束时一个被冷启动/增量拉低的聚合百分比。
                call_usage = result.get("usage") or {}
                model_id = str((run.get("model_config") or {}).get("model") or "")
                model_part = model_id.partition(":")[2] or model_id
                self.emit(run_id, "model.completed", {
                    "input": call_usage.get("input") or 0,
                    "output": call_usage.get("output") or 0,
                    "cached_input": call_usage.get("cached_input") or 0,
                    "total_tokens": call_usage.get("total_tokens") or 0,
                    "context": _context_breakdown(messages, schemas),
                    "model": model_part,
                    "output_hash": "sha256:" + hashlib.sha256(json.dumps(
                        message, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest(),
                    "finish_reason": result.get("finish_reason")
                    or message.get("finish_reason") or "stop"})
                if task_id and call_usage:
                    delta = {key: value for key, value in call_usage.items()
                             if isinstance(value, (int, float))}
                    delta["model_calls"] = delta.get("model_calls", 0) + 1
                    try:
                        self.store.add_agent_task_usage(task_id, delta)
                    except Exception:            # noqa: BLE001
                        pass
                if self.is_cancelled(run_id):
                    status = "cancelled"
                    break
                # 每轮最多执行 4 个工具调用: 必须在落盘助手消息之前截断,
                # 否则历史里留下无 tool 结果的悬空 tool_calls, 下一轮请求被
                # 提供商以 HTTP 400 拒绝 (与旧 coach_agent 的截断顺序一致)。
                calls = (message.get("tool_calls") or [])[:4]
                if planning:
                    # 等待作者或完成后本轮立即停止，不能留下无返回值的并列工具调用。
                    for i, call in enumerate(calls):
                        if (call.get("function") or {}).get("name") in (
                                "request_course_generation", "task_request_user", "task_complete"):
                            calls = calls[:i+1]
                            break
                if not calls:
                    answer = (message.get("content") or "").strip()
                    if not answer:
                        status = "failed"
                        error = "模型没有给出结论"
                        break
                    if task_id:
                        # §4/AG-10: 文字收尾不等于任务完成, 先过服务端完成检查。
                        # 交付绑定在生成当时签发 (seen_revision = 模型实际看到的版本)。
                        delivery = make_delivery(answer, source="runtime_final_text")
                        evaluation = evaluate(answer=answer, delivery=delivery)
                        if not evaluation.get("ok"):
                            done_steps += 1
                            missing = evaluation.get("missing") or []
                            steps.append({"kind": "completion_rejected",
                                          "missing": missing, "content": answer})
                            self.emit(run_id, "task.updated",
                                      {"task_id": task_id, "completion_rejected": missing})
                            messages.append({"role": "system", "content":
                                "完成检查未通过, 缺少: " + "、".join(missing)
                                + "。不要声称任务已经完成; 请继续调用工具补齐产物与验证"
                                  "(可用 task_get 查看缺口与已有回执), 然后再提交完成。"})
                            continue
                        saved_message = self._save_message(
                            run, "assistant", answer,
                            task_revision=delivery.get("task_revision") or 0,
                            reasoning=reasoning_text if replay_reasoning else None)
                        delivery["message_id"] = saved_message.get("message_id") or ""
                        if planning:
                            self.emit(run_id, "model.delta", {"content": answer})
                        finish_task("succeeded", answer=answer, delivery=delivery)
                    else:
                        self._save_message(run, "assistant", answer,
                                           reasoning=reasoning_text if replay_reasoning
                                           else None)
                    steps.append({"kind": "answer", "content": answer})
                    done_steps += 1
                    answered = True
                    break
                self._save_message(run, "assistant", "" if planning else message.get("content") or "",
                                   tool_calls=calls,
                                   task_revision=seen_revision() if task_id else 0,
                                   reasoning=reasoning_text if replay_reasoning else None)
                assistant_message = {"role": "assistant", "content": message.get("content") or "",
                                     "tool_calls": calls}
                if replay_reasoning:
                    assistant_message["reasoning_content"] = reasoning_text
                messages.append(assistant_message)
                if not allow_tools:
                    status = "partial"
                    error = "达到最大工具调用次数"
                    pending = [call.get("function") or {} for call in calls]
                    break
                pending = [call.get("function") or {} for call in calls]
                self._save_checkpoint(run, config, goal, done_steps, tool_calls, started,
                                      usage, pending, artifacts, validation, summary,
                                      messages)
                task_stop = ""
                for call in calls:
                    if self.is_cancelled(run_id):
                        status = "cancelled"
                        break
                    tool_calls += 1
                    outcome = self._run_tool(run_id, run, call, allow)
                    result_obj = outcome.get("result") or {}
                    tool_name = outcome.get("tool") or ""
                    # ---- AgentTask 专用拦截 (§4): 完成提交、等待用户、持久等待子任务。
                    if task_id and tool_name == "task_complete":
                        arguments = {}
                        try:
                            arguments = json.loads(
                                (call.get("function") or {}).get("arguments") or "{}")
                        except ValueError:
                            arguments = {}
                        delivery = make_delivery(
                            str(arguments.get("summary") or ""),
                            purpose=str(arguments.get("purpose") or "substantive_answer"),
                            source="task_complete")
                        evaluation = evaluate(
                            answer=str(arguments.get("summary") or ""),
                            delivery=delivery)
                        if evaluation.get("ok"):
                            if planning:
                                self.emit(run_id, "model.delta", {"content": str(arguments.get("summary") or "")})
                            finish_task("succeeded",
                                        answer=str(arguments.get("summary") or ""),
                                        delivery=delivery)
                            outcome = {**outcome, "ok": True,
                                       "result": {**result_obj, "status": "ok",
                                                  "evaluation": evaluation,
                                                  "summary": "完成条件全部通过"}}
                            task_stop = "completed"
                        else:
                            outcome = {**outcome, "ok": False,
                                       "result": {"status": "incomplete",
                                                  "summary": "完成检查未通过, 继续补齐缺口",
                                                  "missing": evaluation.get("missing") or [],
                                                  "checks": evaluation.get("checks") or [],
                                                  "recoverable": True,
                                                  "adjustments": ["按 missing 逐项补齐产物与验证后重新提交完成, 不要重做已成功的部分"]}}
                            result_obj = outcome["result"]
                    elif task_id and isinstance(result_obj, dict) and \
                            result_obj.get("status") == "waiting_user":
                        task_stop = "waiting_user"
                    elif task_id and isinstance(result_obj, dict) and \
                            result_obj.get("status") == "waiting_task":
                        task_stop = "waiting_task"
                    # ---- 无进展检测 (§4.1): 原样重复且无新结果不能无限重试。
                    if task_id:
                        fn = call.get("function") or {}
                        key = "|".join((tool_name, fn.get("arguments") or "",
                                        json.dumps(result_obj, ensure_ascii=False,
                                                   sort_keys=True)[:300]))
                        count = task_state["no_progress"].get(key, 0) + 1
                        task_state["no_progress"][key] = count
                        if count >= 2:
                            persist_no_progress()
                        if count >= 3 and isinstance(result_obj, dict):
                            outcome["result"] = {**result_obj,
                                                 "adjustments": list(result_obj.get("adjustments") or [])
                                                 + ["no_progress: 同一调用已原样重复多次且无新结果,"
                                                    "请换方法或记录具体缺口, 不要继续原样重试"]}
                            result_obj = outcome["result"]
                            self.emit(run_id, "task.replanned",
                                      {"task_id": task_id, "tool": tool_name, "repeats": count})
                    # 同码问题循环保护: 验证类工具同一诊断码连续多轮出现,
                    # 先注入换方法指引, 仍不收敛就停在 partial (草稿保留可续跑),
                    # 不再靠新建变体草稿无限绕圈烧轮次。
                    if task_id and tool_name in (
                            "course_validate", "material_verify",
                            "blueprint_check", "course_preview") \
                            and isinstance(result_obj, dict):
                        _issues = result_obj.get("issues")
                        _codes_now = set()
                        if isinstance(_issues, list):
                            for _item in _issues:
                                if not isinstance(_item, dict):
                                    continue
                                # 优先用稳定码; 旧验证器/旧草稿可能只有证据文本,
                                # 那就取冒号前的诊断标题当码 (证据里的坐标/动作名每次不同,
                                # 不能直接用整句, 否则同类问题永远数不到一起)。
                                _code = str(_item.get("code") or _item.get("check") or "")
                                if not _code:
                                    _evidence = str(_item.get("evidence_ref") or "")
                                    _code = _evidence.split(":", 1)[0].split("：", 1)[0].strip()[:60]
                                if _code:
                                    _codes_now.add(_code)
                        _loop = task_state.setdefault("issue_loop", {})
                        _worst_code, _worst_count = "", 0
                        for _key in list(_loop):
                            if _key.startswith(tool_name + "|") \
                                    and _key.split("|", 1)[1] not in _codes_now:
                                del _loop[_key]
                        for _code in _codes_now:
                            _key = f"{tool_name}|{_code}"
                            _loop[_key] = int(_loop.get(_key) or 0) + 1
                            if _loop[_key] > _worst_count:
                                _worst_code, _worst_count = _code, _loop[_key]
                        if _worst_count >= 3:
                            persist_no_progress()
                            if isinstance(outcome.get("result"), dict):
                                _adj = list(outcome["result"].get("adjustments") or [])
                                _adj.append(
                                    f"loop_guard: 同类问题 {_worst_code} 已连续出现 "
                                    f"{_worst_count} 次验证仍未消除。请换方法: 按棋盘事实直接"
                                    "修正对应字段或更换创建方式, 不要新建变体草稿绕圈; "
                                    "确实无法修复时记录 finding 并缩小当前步骤目标后继续。")
                                outcome["result"] = {**outcome["result"],
                                                     "adjustments": _adj}
                                result_obj = outcome["result"]
                            self.emit(run_id, "task.replanned",
                                      {"task_id": task_id, "tool": tool_name,
                                       "issue_code": _worst_code,
                                       "repeats": _worst_count})
                        if _worst_count >= 6:
                            task_stop = "issue_loop"
                    if task_id and isinstance(outcome.get("result"), dict):
                        outcome["result"] = _envelope(outcome["result"], outcome.get("ok"))
                        if outcome.get("operation_id"):
                            outcome["result"]["operation_id"] = outcome["operation_id"]
                        result_obj = outcome["result"]
                    steps.append(outcome)
                    content = json.dumps(outcome.get("result") or {}, ensure_ascii=False)
                    if len(content) > TOOL_RESULT_MAX_CHARS:
                        half = TOOL_RESULT_MAX_CHARS // 2
                        tail = "…（工具输出过长已截断）…\n"
                        if outcome.get("operation_id"):
                            tail += (f"完整结果已保存, 可用 get_operation_result "
                                     f"operation_id={outcome['operation_id']} 按路径分段读取。\n")
                        content = content[:half] + "\n" + tail + content[-half:]
                    messages.append({"role": "tool", "tool_call_id": call.get("id") or "",
                                     "content": content})
                    # 工具结果一并落盘: 下一轮按 DB 历史重建消息时, 与本轮实际
                    # 发给模型的序列逐字一致, 前缀缓存才不至于在第一条工具
                    # 结果处断裂 (以前只存 assistant, 跨轮命中率只剩系统提示)。
                    self._save_message(run, "tool", content,
                                       tool_call_id=call.get("id") or "",
                                       task_revision=seen_revision() if task_id else 0)
                    if outcome.get("awaiting_student"):
                        status = "awaiting_review"
                    if task_stop:
                        break
                pending = []
                done_steps += 1
                self._save_checkpoint(run, config, goal, done_steps, tool_calls, started,
                                      usage, pending, artifacts, validation, summary,
                                      messages)
                if task_stop == "completed":
                    if planning:
                        self._save_message(run, "assistant", str(arguments.get("summary") or ""),
                                           task_revision=seen_revision(),
                                           reasoning=reasoning_text if replay_reasoning
                                           else None)
                    answered = True
                    status = "succeeded"
                    break
                if task_stop == "waiting_user":
                    status = "awaiting_review"
                    self.emit(run_id, "task.waiting",
                              {"task_id": task_id, "reason": "waiting_user"})
                    break
                if task_stop == "waiting_task":
                    status = "waiting_tool"
                    fresh = load_task()
                    if fresh is not None and isinstance(result_obj, dict):
                        merged = dict(fresh.get("result") or {})
                        merged["waiting_on"] = result_obj.get("waiting_on") or {}
                        try:
                            if fresh.get("status") != "cancelled":
                                self.store.update_agent_task(task_id, status="waiting_task", result=merged)
                        except Exception:        # noqa: BLE001
                            pass
                    self.emit(run_id, "task.waiting",
                              {"task_id": task_id, "reason": "waiting_task"})
                    break
                if task_stop == "issue_loop":
                    status = "partial"
                    error = "验证循环不收敛: 同类问题连续多轮未消除, 草稿已保留 (按诊断修复后可续跑)"
                    self.emit(run_id, "task.replanned",
                              {"task_id": task_id, "reason": "issue_loop"})
                    break
                if status == "awaiting_review":
                    break
        except CoachError as exc:
            status = "failed"
            error = f"{exc.code}: {exc.message}"
        except Exception as exc:            # noqa: BLE001 - 兜底成 failed, 不吞栈
            status = "failed"
            error = str(exc)
        if status == "succeeded" and not answered:
            # 步数用完还没给出结论, 算部分完成。
            status = "partial"
            error = error or "达到最大步数"
        if task_id and status in ("partial", "failed", "cancelled"):
            finish_task(status)
        if "cached_input" in usage:
            usage = dict(usage)
            usage["cache_hit_rate"] = _cache_hit_rate(usage)
        self._save_checkpoint(run, config, goal, done_steps, tool_calls, started, usage,
                              pending, artifacts, validation, summary, messages)
        self.store.update_run(run_id, status=status, usage=usage, error=error)
        self.emit(run_id, "run.finished", {"status": status, "usage": usage, "error": error})
        result = self.store.run(run_id)
        result["steps"] = steps
        return result

    # ------------------------------------------------------------ 内部
    def _client_responder(self, messages, max_tokens, tools, client=None):
        client = client if client is not None else self.client
        if client is None:
            raise CoachError("provider_error", "没有可用的模型客户端")
        payload = client.chat(messages, max_tokens, tools=tools or None)
        return {"message": payload.get("message") or {}, "usage": payload.get("usage") or {}}

    def _save_message(self, run, role, content, tool_calls=None, tool_call_id="",
                      task_revision=0, reasoning=None):
        return self.store.append_message(run["thread_id"], role, content,
                                          context=run.get("checkpoint") or {},
                                          tool_calls=tool_calls or [], run_id=run["run_id"],
                                          tool_call_id=tool_call_id,
                                          task_revision=int(task_revision or 0),
                                          reasoning=reasoning)

    def _save_checkpoint(self, run, config, goal, steps, tool_calls, started, usage,
                         pending, artifacts, validation, summary, messages):
        """§7.3: 检查点保存目标、步骤、待处理工具、产物、验证、活动与剩余预算。"""
        checkpoint = {
            "goal": goal,
            "steps": steps,
            "tool_calls": tool_calls,
            "pending_tool_calls": pending or [],
            "artifacts": artifacts or [],
            "validation": validation or {},
            "activity_id": run.get("activity_id") or "",
            "model_config": run.get("model_config") or {},
            "budget_remaining": {
                "max_steps": max(0, config.max_steps - steps),
                "max_tool_calls": max(0, config.max_tool_calls - tool_calls),
                "output_tokens": max(0, config.max_output_tokens
                                     - int((usage or {}).get("output") or 0)),
            },
            "summary": summary,
            "usage": usage or {},
            "messages": messages or [],
            "started_monotonic": started,
        }
        return self.store.update_run(run["run_id"], checkpoint=checkpoint)

    def _root_run_id(self, run_id):
        """沿父运行链找到根运行: 恢复出来的后继运行与原运行共用幂等键空间。"""
        seen = set()
        current = run_id
        while current and current not in seen:
            seen.add(current)
            row = self.store.run(current)
            if row is None:
                return current
            parent = row.get("parent_run_id")
            if not parent:
                return current
            current = parent
        return current or run_id

    def _run_tool(self, run_id, run, call, allow):
        """§7.2 第 3 到 5 步: 校验 -> 落意图 -> 执行 -> 存结果。"""
        function = call.get("function") or {}
        name = function.get("name") or ""
        try:
            args = json.loads(function.get("arguments") or "{}")
            if not isinstance(args, dict):
                raise ValueError("不是对象")
        except ValueError:
            return {"tool": name, "ok": False,
                    "result": {"error": "工具参数不是合法的 JSON 对象"}}
        try:
            if run.get("task_id") and is_learning_plan(self.store.agent_task(run["task_id"])):
                if name not in PLAN_TOOLS or (name == "draft_create" and args.get("kind") != "training_plan"):
                    raise CoachError("provider_error", "主教练只编排学习方案。请选课、委派缺课或组织题单。")
            tool = self.registry.allows(name, run["role"], allow,
                                        agent_role=allow.get("agent_role"))
        except CoachError as exc:
            return {"tool": name, "ok": False, "result": exc.to_dict()}
        # §3.2 MA08: 取消后不再产生新的工具写入, 即使工作者在取消瞬间才走到这里。
        current_run = self.store.run(run_id) or run
        current_task = self.store.agent_task(str(run["task_id"])) \
            if run.get("task_id") else None
        if current_run.get("status") == "cancelled" \
                or (current_task or {}).get("status") == "cancelled":
            return {"tool": name, "ok": False, "result": {
                "error": "任务或运行已取消, 工具未执行", "code": "context_stale"}}
        required = (tool.get("parameters") or {}).get("required") or []
        missing = [field for field in required if args.get(field) in (None, "")]
        if missing:
            return {"tool": name, "ok": False, "result": {
                "error": f"缺少必填参数: {missing}", "code": "resource_missing",
                "missing_fields": missing, "recoverable": True,
                "adjustments": ["只补齐缺失参数后重试该工具, 不要重做整项任务"]}}
        key = f"{self._root_run_id(run_id)}:{call.get('id') or name}:{name}"
        operation, created = self.store.begin_operation(run_id, run["thread_id"], name, args,
                                                        idempotency_key=key)
        if not created:
            # 幂等: 同一次工具调用的重放直接用旧结果。
            stored = operation.get("result")
            return {"tool": name, "ok": operation.get("status") == "done",
                    "result": stored if isinstance(stored, (dict, list)) else {"result": stored},
                    "operation_id": operation["operation_id"], "replayed": True}
        self.emit(run_id, "tool.started", {"tool": name, "operation_id": operation["operation_id"]})
        try:
            extra_allow = {"role": run["role"], "agent_role": allow.get("agent_role")}
            if run.get("task_id"):
                try:
                    extra_allow = {"task": self.store.agent_task(run["task_id"]),
                                   "task_id": run["task_id"], "role": run["role"],
                                   "agent_role": allow.get("agent_role")}
                except Exception:                # noqa: BLE001
                    extra_allow = {}
            result = tool["handler"](args, {**allow, **extra_allow, "run_id": run_id,
                                            "thread_id": run["thread_id"],
                                            "model_config": dict(run.get("model_config") or {})})
        except CoachError as exc:
            result = exc.to_dict()
        except Exception as exc:            # noqa: BLE001
            result = {"error": str(exc)}
        self.store.finish_operation(operation["operation_id"], result)
        info = result if isinstance(result, dict) else {}
        event = {"tool": name, "operation_id": operation["operation_id"],
                 "ok": "error" not in info and info.get("status") != "error"}
        if name in ("training_publish", "revise_study_plan") and info.get("plan_id"):
            event["plan_change"] = {k: result.get(k) for k in ("plan_id", "applied", "reason")}
        self.emit(run_id, "tool.completed", event)
        outcome = {"tool": name, "ok": "error" not in result, "result": result,
                   "operation_id": operation["operation_id"]}
        if isinstance(result, dict) and result.get("awaiting_student"):
            outcome["awaiting_student"] = True
            if run.get("activity_id"):
                self.store.update_activity(run["activity_id"], state="awaiting_student")
            self.emit(run_id, "activity.awaiting_student",
                      {"activity_id": run.get("activity_id")})
        return outcome


def _public(checkpoint):
    """给事件用的检查点摘要: 不带完整对话。"""
    out = dict(checkpoint or {})
    out.pop("messages", None)
    return out


def _replay_reasoning(run, client=None):
    """DeepSeek 思考模式带 tools 时必须回传历史 assistant 的 reasoning_content。

    官方文档: 请求带 tools 时, 之前所有回合的推理原文都要原样带回上下文;
    只回 content/tool_calls 会被 HTTP 400 拒绝。其他提供商没有这个字段。
    """
    config = (run or {}).get("model_config") or {}
    kind = str(getattr(client, "kind", "") or "")
    effort = str(getattr(client, "effort", "") or "")
    if not kind:
        provider, _, name = str(config.get("model") or "").partition(":")
        kind = provider if name else ""
        effort = str(config.get("effort") or "none")
    return kind == "deepseek" and effort not in ("", "none")


def _is_context_overflow(exc):
    """服务端上下文超限类错误 (各家话术不同): 命中才触发压缩重试。"""
    text = str(exc).lower()
    return any(mark in text for mark in (
        "context_length", "context length", "maximum context",
        "content_length_exceeded", "too long"))


def _compact_overflow(messages):
    """溢出自救压缩: 保留头部 system 前缀与最近 KEEP_TOKENS 轮次。

    返回 (新消息列表, 丢弃条数); 本来就不超限时原样返回、丢弃 0 条。
    """
    head = []
    index = 0
    while index < len(messages) and (messages[index].get("role") == "system"):
        head.append(messages[index])
        index += 1
    rest = messages[index:]
    kept = []
    total = 0
    for turn in reversed(split_turns(rest)):
        size = tokens_of(turn)
        if kept and total + size > KEEP_TOKENS:
            break
        kept.append(turn)
        total += size
    kept.reverse()
    flat = [message for turn in kept for message in turn]
    return head + flat, len(rest) - len(flat)


def _cache_hit_rate(usage):
    """缓存命中率 = 缓存命中的输入 token / 输入 token (服务端报了才算)。"""
    usage = usage or {}
    cached = float(usage.get("cached_input") or 0)
    total_input = float(usage.get("input") or 0)
    return round(cached / total_input, 4) if total_input > 0 else 0.0


_ENVELOPE_STATUSES = ("ok", "error", "incomplete", "waiting_user", "waiting_task",
                      "needs_review", "ready", "published")


def _context_breakdown(messages, schemas):
    """单次调用的上下文体量 (精炼 §7.1): 字符数估算与提供商实报用量分开记录,
    不把估算当账单。供定位工具 schema/任务状态/草稿/工具结果各占多少。"""
    system_chars = tool_chars = other_chars = 0
    for message in messages or []:
        content = message.get("content") if isinstance(message, dict) else None
        size = len(content) if isinstance(content, str) else 0
        role = message.get("role") if isinstance(message, dict) else ""
        if role == "system":
            system_chars += size
        elif role == "tool":
            tool_chars += size
        else:
            other_chars += size
    schema_chars = len(json.dumps(schemas or [], ensure_ascii=False))
    return {"chars": system_chars + tool_chars + other_chars,
            "system_chars": system_chars, "tool_result_chars": tool_chars,
            "other_chars": other_chars, "tool_schema_chars": schema_chars,
            "estimated_tokens": (system_chars + tool_chars + other_chars
                                 + schema_chars) // 4}


def _envelope(result, ok):
    """任务运行的统一工具结果信封 (§5.1): 补 status/summary/recoverable, 不改原字段。"""
    if not isinstance(result, dict):
        return {"status": "ok" if ok else "error", "data": result,
                "summary": "", "recoverable": not ok, "adjustments": []}
    out = dict(result)
    status = out.get("status")
    if status not in _ENVELOPE_STATUSES:
        status = "error" if (not ok or "error" in out) else "ok"
    out["status"] = status
    out.setdefault("summary", "")
    out.setdefault("recoverable", status in ("error", "incomplete", "needs_review")
                   or bool(out.get("recoverable")))
    out.setdefault("adjustments", [])
    out.setdefault("capability_limits", [])
    return out


def _billable_tokens(usage):
    """预算计量口径: 只计新增输入 (总输入减缓存命中) + 输出。

    前缀缓存命中的历史每轮都重发, 按全价计入会让长任务在真实消耗很小
    时先耗尽名义上限 (实测: 510 万计量中缓存占 97.8%)。旧用量无缓存字段
    时退回 total_tokens 口径。
    """
    usage = usage or {}
    inp = int(usage.get("input") or 0)
    cached = int(usage.get("cached_input") or 0)
    out = int(usage.get("output") or 0)
    if inp or cached or out:
        return max(0, inp - cached) + out
    return int(usage.get("total_tokens") or 0)


def _merge_usage(base, extra):
    out = dict(base or {})
    for key, value in (extra or {}).items():
        if isinstance(value, (int, float)):
            out[key] = (out.get(key) or 0) + value
    return out
