"""教练会话: 持久化多轮对话, 并按 opencode 式两级压缩管理上下文。

请求布局 (两次压缩之间逐字节不变, 便于服务端前缀缓存):

    [system]   固定教练指令 (常量)
    [system]   会话检查点摘要 (压缩时由模型生成, 之后冻结)
    [history]  append-only 历史
    [user]     本轮问题 + 本轮筛选 (唯一动态尾巴)

两级压缩, 与 opencode 的 session/compaction 对应:

1. prune_tool_outputs: 从最新往回累计工具输出, 最近 PRUNE_PROTECT tokens 保留,
   更早的正文替换成占位符; 清理量不足 PRUNE_MINIMUM 就不动手 —— 省下的 token
   抵不过前缀缓存失效的重算成本。最近两轮永远不动。
2. compact: 用量超过「窗口 - 预留」时, 用模型按固定模板生成结构化检查点,
   只保留最近 KEEP_TOKENS tokens 逐字; 已有检查点时改为合并更新, 而不是重写。

模型调用失败时退回确定性摘要, 并在 mode 里标成 fallback, 不阻塞本轮回答。
"""

import copy
import json
import math
import re
import secrets
import threading

from .game import GameError
from .util import now_str, read_text, write_text_atomic

__all__ = [
    "CoachSessionStore", "CLEARED", "KEEP_TOKENS", "PRUNE_MINIMUM", "PRUNE_PROTECT",
    "SUMMARY_MAX_TOKENS", "TRIGGER_TOKENS", "WINDOW_TOKENS",
    "compact", "estimate_tokens", "needs_compaction", "prefix_tokens",
    "prune_tool_outputs", "sanitize", "split_turns", "tokens_of", "turns_of",
]

MAX_SESSIONS = 40
MAX_STORED = 600                 # 单会话最多保留的消息条数 (仅裁剪已被摘要覆盖的部分)
WINDOW_TOKENS = 128_000          # 按 128k 窗口估算; 实际窗口不同就改这一个常量
RESERVE_SHARE = 0.15             # 预留 15% 给最后一轮回答与摘要本身
RESERVE_MIN = 16_000
RESERVE_TOKENS = max(int(WINDOW_TOKENS * RESERVE_SHARE), RESERVE_MIN)
TRIGGER_TOKENS = WINDOW_TOKENS - RESERVE_TOKENS
KEEP_TOKENS = 8_000              # 摘要之外逐字保留的最近对话
PRUNE_PROTECT = 40_000           # 最近这么多 token 的工具输出不清
PRUNE_MINIMUM = 20_000           # 清理量不到这个数就放弃
TOOL_OUTPUT_MAX_CHARS = 2_000    # 写摘要时单条工具输出的保留上限
SUMMARY_MAX_TOKENS = 2_000
SUMMARY_MAX_CHARS = 12_000
SUMMARY_CLIP = 8_000             # 摘要请求里单条工具输出的安全上限 (正常输出远小于它)
CHARS_PER_TOKEN = 1.5            # 中英混排的保守估计
CLEARED = "[旧工具输出已清理]"

SUMMARY_TEMPLATE = """## 目标
- [用户想达成什么，一两句]

## 用户要求
- [用户提出的约束、偏好、范围，或「（无）」]

## 已得结论
- [结论 + 来源（棋谱第几手 / 题号或题型）+ 关键数字]

## 未解决
- [仍未回答或仍待处理的问题；已解决的不要重复]

## 下一步
1. [按顺序列出下一步动作，或「（无）」]

## 关键数据
- [必须精确保留的数值与标识：棋谱 ID、题号、坐标、一选率、平均目差下降、题型正确率]"""

SUMMARY_RULES = """规则：
- 每个条目只写一行，简短，不要嵌套列表。
- 保留精确的棋谱 ID（g-/u- 开头）、题号、坐标、百分比与目数，不要改写或估算。
- 只保留仍未解决的用户请求；已被后续回答解决的不要带过来。
- 不要提到摘要或压缩这件事，不要复述系统指令。
- 不要调用工具，不要继续任务。"""


def estimate_tokens(text):
    if not text:
        return 0
    return int(math.ceil(len(text) / CHARS_PER_TOKEN))


def _text(message):
    content = message.get("content")
    text = content if isinstance(content, str) else ""
    # DeepSeek 思考回合回传的 reasoning_content 也占上下文预算。
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str):
        text += reasoning
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        text += str(function.get("arguments") or "")
    return text


def tokens_of(messages, summary=""):
    return estimate_tokens(summary) + sum(estimate_tokens(_text(message)) for message in messages)


def prefix_tokens(messages, summary=""):
    """最后一条 user 之前的 token 数, 即可复用缓存的前缀长度。"""
    index = len(messages)
    for position in range(len(messages) - 1, -1, -1):
        if messages[position].get("role") == "user":
            index = position
            break
    return tokens_of(messages[:index], summary)


def turns_of(messages):
    return sum(1 for message in messages if message.get("role") == "user")


def split_turns(messages):
    """按 user 消息切轮; user 之前的零散消息并进第一轮。"""
    turns = []
    for message in messages:
        if message.get("role") == "user" or not turns:
            turns.append([message])
        else:
            turns[-1].append(message)
    return turns


def sanitize(messages):
    """只保留模型可读字段, 并丢弃 tool_calls 与 tool 结果不配对的残轮。"""
    clean = []
    index = 0
    total = len(messages)
    while index < total:
        message = messages[index]
        role = message.get("role")
        if role == "user":
            clean.append({"role": "user", "content": str(message.get("content") or "")})
            index += 1
            continue
        if role == "system":
            # 历史里落盘的上下文注记原样保留 (与上轮发送序列对齐, 保住前缀缓存);
            # 固定前缀里的 system 不从这里来, 不会重复。
            if str(message.get("content") or ""):
                clean.append({"role": "system",
                              "content": str(message.get("content") or "")})
            index += 1
            continue
        if role != "assistant":
            index += 1  # 孤立的 tool / 未知角色直接丢弃
            continue
        content = str(message.get("content") or "")
        calls = [call for call in (message.get("tool_calls") or []) if isinstance(call, dict)]
        if not calls:
            if content.strip():
                chat = {"role": "assistant", "content": content}
                if isinstance(message.get("reasoning_content"), str):
                    chat["reasoning_content"] = message["reasoning_content"]
                clean.append(chat)
            index += 1
            continue
        results = []
        cursor = index + 1
        while cursor < total and messages[cursor].get("role") == "tool":
            results.append(messages[cursor])
            cursor += 1
        answered = {result.get("tool_call_id") for result in results}
        if any(call.get("id") not in answered for call in calls):
            index = cursor  # 残轮: 连同它的 tool 结果一起跳过
            continue
        assistant = {"role": "assistant", "content": content, "tool_calls": calls}
        # DeepSeek 思考模式带 tools 时必须原样回传推理原文, 不能在这里丢掉。
        if isinstance(message.get("reasoning_content"), str):
            assistant["reasoning_content"] = message["reasoning_content"]
        clean.append(assistant)
        for result in results:
            clean.append({"role": "tool", "tool_call_id": result.get("tool_call_id"),
                          "content": str(result.get("content") or "")})
        index = cursor
    return clean


def needs_compaction(messages, summary="", trigger=TRIGGER_TOKENS):
    return tokens_of(messages, summary) >= trigger


def prune_tool_outputs(messages, protect=PRUNE_PROTECT, minimum=PRUNE_MINIMUM):
    """清掉较早的工具输出正文, 返回 (messages, 省下的 token 数)。

    只清 role=tool 的 content, tool_call_id 与调用签名原样保留, 让模型仍知道
    自己查过什么; 最近两轮与已清理过的条目跳过, 保证幂等。
    """
    turns = split_turns(messages)
    protected_from = max(0, len(turns) - 2)
    budget = 0
    targets = []
    for turn_index in range(len(turns) - 1, -1, -1):
        for message in reversed(turns[turn_index]):
            if message.get("role") != "tool":
                continue
            content = str(message.get("content") or "")
            if content == CLEARED:
                continue
            size = estimate_tokens(content)
            budget += size
            if budget <= protect:
                continue
            if turn_index >= protected_from:
                continue
            targets.append((turn_index, message, size))
    saved = sum(size for _, _, size in targets)
    if saved < minimum:
        return messages, 0
    cleared = {id(message) for _, message, _ in targets}
    result = [{**message, "content": CLEARED} if id(message) in cleared else message
              for message in messages]
    return result, saved


def _keep_tail(messages, keep=KEEP_TOKENS):
    """保留最近 keep tokens 的完整轮次, 至少留一轮; 返回 (起始轮下标, 保留消息)。"""
    turns = split_turns(messages)
    kept = []
    total = 0
    for turn in reversed(turns):
        size = tokens_of(turn)
        if kept and total + size > keep:
            break
        kept.append(turn)
        total += size
    kept.reverse()
    return len(turns) - len(kept), [message for turn in kept for message in turn]


def _clip(text, limit=TOOL_OUTPUT_MAX_CHARS):
    text = str(text or "")
    if len(text) <= limit:
        return text
    half = max(1, limit // 2)
    return text[:half] + "\n…（已截断）…\n" + text[-half:]


def _transcript(messages, limit=SUMMARY_CLIP):
    """写摘要用的对话副本: 去掉展示字段, 工具输出截断, 避免摘要请求本身过大。"""
    rows = []
    for message in sanitize(messages):
        if message.get("role") == "tool":
            rows.append({**message, "content": _clip(message.get("content"), limit)})
        else:
            # 摘要请求不带 tools: 推理原文不会被使用, 只白占额度。
            row = dict(message)
            row.pop("reasoning_content", None)
            rows.append(row)
    return rows


def _summary_prompt(update):
    head = ("上面是一个围棋教练会话。请把它压缩成一份检查点摘要，供后续轮次在没有完整历史的情况下继续工作。"
            if not update else
            "上面是一份已有的检查点摘要和之后的对话。请把它们合并成一份完整的新检查点摘要。")
    lines = [head,
             "最新的若干轮会在摘要之外逐字保留，所以重点覆盖更早、但仍影响后续判断的内容。",
             "按下面的 Markdown 骨架输出，章节顺序不变，不适用的章节写「（无）」：",
             SUMMARY_TEMPLATE,
             SUMMARY_RULES]
    if update:
        lines.insert(2, "新对话优先于旧摘要：冲突时以新对话为准，已完成的从「未解决」里移走，仍然成立的结论与数值保留。")
    lines.append("只输出摘要本身，不要开场白、解释或代码块围栏。")
    return "\n\n".join(lines)


def _digest(turn):
    """模型摘要失败时的兜底: 每轮一行问答。"""
    question = next((message.get("content") for message in turn
                     if message.get("role") == "user"), "")
    answer = next((message.get("content") for message in reversed(turn)
                   if message.get("role") == "assistant" and (message.get("content") or "").strip()), "")
    tools = [step.get("tool") for message in turn
             for step in (message.get("steps") or []) if step.get("tool")]

    def one(text, limit):
        line = re.sub(r"\s+", " ", str(text or "")).strip()
        line = re.sub(r"^[#>\-*\s]+", "", line)
        return line[:limit] + ("…" if len(line) > limit else "")

    lines = ["- 问：" + one(question, 160)]
    if answer:
        lines.append("  答：" + one(answer, 200))
    if tools:
        lines.append("  查：" + "、".join(dict.fromkeys(tools)))
    return "\n".join(lines)


def compact(messages, summary, client, keep=KEEP_TOKENS, prefix=None,
            max_summary_tokens=None):
    """调模型生成检查点, 只保留最近 keep tokens 原文。

    prefix 传入与正常请求完全相同的固定前缀 (system + 摘要), 摘要请求就能复用
    上一轮已经处理过的前缀缓存; 不传时退化为只带摘要的裸请求。

    返回 {"messages", "summary", "dropped", "mode"}; mode 为 model 或 fallback。
    """
    turns = split_turns(messages)
    if len(turns) <= 1:
        return {"messages": messages, "summary": summary or "", "dropped": 0, "mode": "model"}
    start, kept = _keep_tail(messages, keep)
    older = [message for turn in turns[:start] for message in turn]
    if not older:
        return {"messages": messages, "summary": summary or "", "dropped": 0, "mode": "model"}
    request = list(prefix or [])
    if summary and not prefix:
        request.append({"role": "system", "content": "已有检查点摘要：\n" + summary})
    request.extend(_transcript(older))
    request.append({"role": "user", "content": _summary_prompt(bool(summary))})
    text = ""
    try:
        try:
            summary_cap = int(max_summary_tokens) if max_summary_tokens is not None else 0
        except (TypeError, ValueError):
            summary_cap = 0
        message = client.chat(request, summary_cap if summary_cap > 0
                              else SUMMARY_MAX_TOKENS, plain=True)["message"]
        text = (message.get("content") or "").strip()
    except GameError:
        text = ""
    mode = "model" if text else "fallback"
    if not text:
        merged = "\n".join(part for part in (summary, *[_digest(turn) for turn in turns[:start]]) if part)
        text = merged[-SUMMARY_MAX_CHARS:]
    return {"messages": kept, "summary": text[:SUMMARY_MAX_CHARS],
            "dropped": len(older), "mode": mode}


class CoachSessionStore:
    """多会话持久化。读写都在锁内, 返回深拷贝, 避免调用方改到内存里的存档。"""

    def __init__(self, root):
        self.path = root / ".llmboard" / "coach-sessions.json"
        self.lock = threading.RLock()
        self.data = self._read()

    def _read(self):
        try:
            data = json.loads(read_text(self.path))
        except (OSError, ValueError):
            return {"sessions": []}
        if not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
            raise GameError("教练会话文件格式无效")
        data["sessions"] = [row for row in data["sessions"]
                            if isinstance(row, dict) and isinstance(row.get("id"), str)]
        for row in data["sessions"]:
            row.setdefault("title", "新的会话")
            row.setdefault("created", "")
            row.setdefault("updated", row.get("created") or "")
            row.setdefault("scope", {})
            row.setdefault("summary", "")
            row.setdefault("compactions", 0)
            row.setdefault("compacted", 0)
            if not isinstance(row.get("messages"), list):
                row["messages"] = []
        return data

    def _save(self):
        write_text_atomic(self.path, json.dumps(self.data, ensure_ascii=False, indent=2))

    def _row(self, sid):
        row = next((item for item in self.data["sessions"] if item["id"] == sid), None)
        if row is None:
            raise GameError("找不到这个教练会话")
        return row

    def _sorted(self):
        return sorted(self.data["sessions"], key=lambda row: row.get("updated") or "", reverse=True)

    @staticmethod
    def summary(row):
        messages = row.get("messages") or []
        last = next((message.get("content") for message in reversed(messages)
                     if message.get("role") == "assistant" and (message.get("content") or "").strip()), "")
        preview = re.sub(r"\s+", " ", last).strip()
        return {
            "id": row["id"], "title": row.get("title") or "新的会话",
            "created": row.get("created") or "", "updated": row.get("updated") or "",
            "turns": turns_of(messages), "compactions": row.get("compactions") or 0,
            "compacted": min(int(row.get("compacted") or 0), len(messages)),
            "preview": preview[:48] + ("…" if len(preview) > 48 else ""),
        }

    def list(self):
        with self.lock:
            rows = self._sorted()[:MAX_SESSIONS]
            return {"sessions": [self.summary(row) for row in rows]}

    def get(self, sid=""):
        with self.lock:
            if sid:
                return copy.deepcopy(self._row(str(sid)))
            rows = self._sorted()
            return copy.deepcopy(rows[0]) if rows else None

    def create(self, scope=None):
        session = {"id": "c-" + secrets.token_hex(4), "title": "新的会话",
                   "created": now_str(), "updated": now_str(), "scope": scope or {},
                   "summary": "", "messages": [], "compactions": 0, "compacted": 0}
        with self.lock:
            self.data["sessions"].insert(0, session)
            self.data["sessions"] = self._sorted()[:MAX_SESSIONS]
            self._save()
            return copy.deepcopy(session)

    def append(self, sid, messages, history=None, summary=None, scope=None,
               compactions=None, compacted=None):
        """history 非空时整体替换历史; compacted 为检查点覆盖的消息条数。"""
        with self.lock:
            row = self._row(str(sid))
            if history is not None:
                row["messages"] = copy.deepcopy(list(history))
            row["messages"].extend(copy.deepcopy(list(messages)))
            if summary is not None:
                row["summary"] = summary
            if isinstance(scope, dict) and scope:
                row["scope"] = scope
            if isinstance(compactions, int) and compactions:
                row["compactions"] = (row.get("compactions") or 0) + compactions
            if isinstance(compacted, int):
                row["compacted"] = max(0, min(compacted, len(row["messages"])))
            covered = min(int(row.get("compacted") or 0), len(row["messages"]))
            excess = len(row["messages"]) - MAX_STORED
            if excess > 0 and covered:
                # 只丢已经被摘要覆盖的旧消息, 避免摘要与逐字历史之间出现空洞。
                cut = min(excess, covered)
                row["messages"] = row["messages"][cut:]
                row["compacted"] = covered - cut
            row["updated"] = now_str()
            if row.get("title") in ("", "新的会话"):
                first = next((message.get("content") for message in row["messages"]
                              if message.get("role") == "user"), "")
                if first:
                    row["title"] = re.sub(r"\s+", " ", first)[:30]
            self._save()
            return copy.deepcopy(row)

    def rename(self, sid, title):
        name = str(title or "").strip()
        if not 1 <= len(name) <= 40:
            raise GameError("会话名称限 1 到 40 字")
        with self.lock:
            row = self._row(str(sid))
            row["title"] = name
            row["updated"] = now_str()
            self._save()
            return copy.deepcopy(row)

    def delete(self, sid):
        with self.lock:
            row = self._row(str(sid))
            self.data["sessions"].remove(row)
            self._save()
        return {"removed": sid}
