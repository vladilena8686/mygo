"""轻量围棋教练 agent: 读棋谱复盘与习题记录、按需调工具、把结论写成 markdown 笔记。

权限边界:
- 只读「我的棋谱」复盘缓存 (list_records / get_review / get_stats)
- 只读 Go Bench 答题记录 (get_attempts / get_training_stats)
- 只写 player_runs/coach/ 下的 .md 笔记 (write_note), 不触碰棋谱文件与题库

上下文: 由 coach_session 维护 append-only 历史。本模块只负责把
「固定 system + 冻结摘要 + 历史 + 本轮问题」拼成一次请求, 动态筛选
放在最后一条 user 消息里, 保证前缀稳定、可命中服务端缓存。
"""

import json

from .ai import ModelOutputError
from .game import GameError
from .util import safe_stem, write_text_atomic

__all__ = ["CoachAgent", "NOTE_DIR", "SYSTEM_PROMPT", "TOOLS", "prefix_messages"]

NOTE_DIR = ("player_runs", "coach")
MAX_STEPS = 6
MAX_NOTE_CHARS = 200_000
SUMMARY_PREFIX = "此前对话摘要（已压缩）：\n"

SYSTEM_PROMPT = (
    "你是围棋教练, 面向一位业余棋手。你手上有两类数据: ①「我的棋谱」里的对局与 KataGo 复盘; "
    "②Go Bench 的答题记录。\n"
    "评级口径: perfect = 命中一选(落子前胜率最高的选点); great = 胜率波动<2% 且排前三 且 目差波动<1.5; "
    "good = 胜率波动<3% 且 目差波动<3; 其余为 bad。落子不在 AI 前十选时, 用落子后的胜率重新与落子前候选排序, "
    "以免 AI 盲点误判。\n"
    "工作方式: 先用 get_stats 看棋谱整体、用 get_training_stats 看习题整体, 再按需读细节 "
    "(get_review 读某盘关键手, get_attempts 读具体错题)。所有数字必须来自工具返回, 不要凭空编造; "
    "引用时标明来源是棋谱还是习题。\n"
    "这是一个持续会话: 上文的结论可以直接引用。早期轮次会被压缩成摘要, 摘要里的数字若需精确核对, "
    "重新调用工具取一次。\n"
    "当用户要求留档、复盘总结或训练计划时, 用 write_note 把结论写成 markdown 笔记。\n"
    "回答用中文, 先给结论, 再给依据 (棋谱引用第几手与胜率/目差变化, 习题引用题号与题型), "
    "最后给可执行的训练建议。"
)

_FILTER_PROPS = {
    "platform": {"type": "string", "description": "平台标签, 如 星阵 / 野狐"},
    "account": {"type": "string", "description": "按账号或棋手名模糊匹配黑白任一方"},
    "my_color": {"type": "string", "enum": ["b", "w"], "description": "我执黑 b / 执白 w"},
    "q": {"type": "string", "description": "按标题、赛事、棋手、备注模糊搜索"},
    "analyzed": {"type": "string", "enum": ["1", "0"], "description": "1 只看已复盘, 0 只看未复盘"},
}

_QUIZ_PROPS = {
    "topic": {"type": "string", "description": "按题型过滤, 如 布局 / 手筋 / 死活"},
    "rank": {"type": "string", "description": "按级别过滤, 如 starter / 18k / 1d"},
    "status": {"type": "string", "enum": ["correct", "wrong", "illegal"],
               "description": "只看某种作答结果"},
}

TOOLS = [
    {"type": "function", "function": {
        "name": "list_records",
        "description": "列出「我的棋谱」里已结束的对局及各自的复盘指标。",
        "parameters": {"type": "object", "properties": dict(_FILTER_PROPS)},
    }},
    {"type": "function", "function": {
        "name": "get_review",
        "description": "读一盘棋的复盘详情: 双方指标、胜率曲线、损失最大的几手, 可选某一段逐手数据。",
        "parameters": {"type": "object", "properties": {
            "id": {"type": "string", "description": "棋谱 ID, 形如 g-xxxx 或 u-xxxx"},
            "worst": {"type": "integer", "description": "返回损失最大的前几手, 默认 10, 最多 30"},
            "from_move": {"type": "integer", "description": "可选: 只看从第几手开始"},
            "to_move": {"type": "integer", "description": "可选: 只看到第几手"},
        }, "required": ["id"]},
    }},
    {"type": "function", "function": {
        "name": "get_stats",
        "description": "棋谱跨盘汇总: 一选率、三选率、单手平均下降目差、评级分布与最差的几手。",
        "parameters": {"type": "object", "properties": {
            **_FILTER_PROPS,
            "worst": {"type": "integer", "description": "返回损失最大的前几手, 默认 12"},
        }},
    }},
    {"type": "function", "function": {
        "name": "get_attempts",
        "description": "读 Go Bench 的答题记录: 题号、题型、级别、作答与判定结果。",
        "parameters": {"type": "object", "properties": {
            **_QUIZ_PROPS,
            "limit": {"type": "integer", "description": "最多返回多少条, 默认 30, 最多 80"},
        }},
    }},
    {"type": "function", "function": {
        "name": "get_training_stats",
        "description": "习题跨题汇总: 答题次数、正确率、各题型与各级别的表现。",
        "parameters": {"type": "object", "properties": dict(_QUIZ_PROPS)},
    }},
    {"type": "function", "function": {
        "name": "write_note",
        "description": "把结论写成 markdown 笔记, 保存在 player_runs/coach/ 下。",
        "parameters": {"type": "object", "properties": {
            "filename": {"type": "string", "description": "笔记文件名, 不带目录, 例如 2026-12-复盘总结"},
            "content": {"type": "string", "description": "markdown 正文"},
        }, "required": ["filename", "content"]},
    }},
    {"type": "function", "function": {
        "name": "query_knowledge_graph",
        "description": "查围棋知识图谱 (设置默认关闭, 未启用拒答): operation=resolve_term 术语消歧 / "
                       "explain_technique 手法机制与成立失败条件 / search_terms / get_concept / "
                       "get_prerequisites / get_examples / search_positions / related / "
                       "learning_path 八阶段进程 / stage_competencies 阶段能力 / "
                       "next_objectives 按已掌握能力算下一步 / remediation 补先修缺口。",
        "parameters": {"type": "object", "required": ["operation"], "properties": {
            "operation": {"type": "string", "enum": ["resolve_term", "explain_technique",
                            "search_terms", "get_concept", "get_prerequisites",
                            "get_examples", "search_positions", "related",
                            "learning_path", "stage_competencies", "next_objectives", "remediation"]},
            "term": {"type": "string"}, "query": {"type": "string"},
            "language": {"type": "string"}, "concept_id": {"type": "string"},
            "stage_id": {"type": "string"}, "path_id": {"type": "string"},
            "mastered_competency_ids": {"type": "array", "items": {"type": "string"}},
            "practiced_competency_ids": {"type": "array", "items": {"type": "string"}},
            "concept_ids": {"type": "array", "items": {"type": "string"}},
            "difficulty": {"type": "integer"}, "depth": {"type": "integer"},
        }},
    }},
]

_SCOPE_LABELS = (("platform", "平台"), ("account", "账号"), ("my_color", "我执"),
                 ("q", "关键词"), ("analyzed", "复盘状态"), ("topic", "题型"), ("rank", "级别"))


def _scope_note(scope):
    parts = []
    for key, label in _SCOPE_LABELS:
        value = scope.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        text = value.strip()
        if key == "my_color":
            text = "黑" if text == "b" else "白"
        elif key == "analyzed":
            text = "已复盘" if text == "1" else "未复盘"
        parts.append(label + "=" + text)
    return "本轮筛选：" + "；".join(parts) if parts else ""


def prefix_messages(summary=""):
    """每轮请求的固定前缀。压缩时的摘要请求也复用它, 才能命中同一段缓存。"""
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    if summary:
        messages.append({"role": "system", "content": SUMMARY_PREFIX + summary})
    return messages


class CoachAgent:
    def __init__(self, records, root, client, quiz=None, max_steps=MAX_STEPS, max_output_tokens=10000,
                 knowledge_graph_enabled=None):
        self.records = records
        self.root = root
        self.client = client
        self.quiz = quiz
        # 知识图谱开关 (设置默认关闭): callable 时每次调用现查, None/False 为关。
        self.knowledge_graph_enabled = knowledge_graph_enabled
        self.max_steps = max(1, min(int(max_steps or MAX_STEPS), 10))
        self.max_output_tokens = max(1, int(max_output_tokens))
        self.note_dir = self.root.joinpath(*NOTE_DIR)

    # ------------------------------------------------------------ 工具
    @staticmethod
    def _side(sides, color):
        side = (sides or {}).get(color) or {}
        if not side.get("moves"):
            return None
        return {key: side.get(key) for key in
                ("moves", "perfect", "great", "good", "bad", "top1_rate", "top3_rate",
                 "avg_score_drop", "avg_winrate_drop")}

    def _brief(self, row):
        return {
            "id": row["id"], "title": row["title"], "date": row["date"], "event": row["event"],
            "black": row["black"], "white": row["white"], "result": row["result"],
            "moves": row["moves"], "size": row["size"], "komi": row["komi"], "rules": row["rules"],
            "platform": row["platform"], "platform_id": row["platform_id"],
            "black_id": row["black_id"], "white_id": row["white_id"],
            "my_color": row["my_color"], "note": row["note"],
            "analyzed": row["analyzed"], "stale": row["stale"],
            "sides": {color: self._side(row.get("sides"), color) for color in ("b", "w")},
        }

    @staticmethod
    def _filters(args, scope):
        merged = dict(scope)
        for key in _FILTER_PROPS:
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                merged[key] = value.strip()
        return merged

    @staticmethod
    def _quiz_filters(args):
        return {key: args[key].strip() for key in _QUIZ_PROPS
                if isinstance(args.get(key), str) and args[key].strip()}

    @staticmethod
    def _curve(points, limit=40):
        points = [row for row in (points or []) if row.get("black_winrate") is not None]
        if len(points) <= limit:
            return points
        step = max(1, len(points) // limit)
        kept = points[::step]
        if kept[-1] is not points[-1]:
            kept.append(points[-1])
        return kept

    def _review_payload(self, args):
        record = self.records.get(str(args.get("id") or ""))
        review = record.get("review") or {}
        if not record["analyzed"]:
            return {"record": self._brief(record), "analyzed": False, "stale": record["stale"],
                    "error": "这份棋谱还没有有效复盘, 请先在「我的棋谱」里运行 KataGo 复盘"}
        moves = review.get("moves") or []
        worst = sorted((row for row in moves if row.get("grade") and (row.get("score_drop") or 0) > 0),
                       key=lambda row: -(row["score_drop"] or 0))
        wanted = max(1, min(int(args.get("worst") or 10), 30))
        payload = {
            "record": self._brief(record),
            "analyzed": True,
            "engine": review.get("engine"), "visits": review.get("visits"),
            "analyzed_at": review.get("analyzed_at"), "thresholds": review.get("thresholds"),
            "summary": review.get("summary"),
            "sides": {color: self._side(review.get("sides"), color) for color in ("b", "w")},
            "curve": self._curve(review.get("curve")),
            "worst": [{key: row.get(key) for key in
                       ("n", "color", "coord", "grade", "rank", "source", "winrate",
                        "best_move", "best_winrate", "winrate_drop", "score_drop")}
                      for row in worst[:wanted]],
        }
        start, end = args.get("from_move"), args.get("to_move")
        if isinstance(start, int) or isinstance(end, int):
            low = start if isinstance(start, int) else 1
            high = end if isinstance(end, int) else len(moves)
            payload["moves"] = [{key: row.get(key) for key in
                                 ("n", "color", "coord", "grade", "rank", "winrate", "score_lead",
                                  "best_move", "best_winrate", "best_score_lead",
                                  "winrate_drop", "score_drop")}
                                for row in moves if low <= (row.get("n") or 0) <= high][:200]
        return payload

    def _write_note(self, filename, content):
        if not isinstance(content, str) or not content.strip():
            return {"error": "笔记内容不能为空"}
        if len(content) > MAX_NOTE_CHARS:
            return {"error": "笔记过长, 请精简后再写"}
        name = safe_stem(str(filename or "教练笔记"), fallback="教练笔记", limit=60)
        if not name.lower().endswith(".md"):
            name += ".md"
        path = self.note_dir / name
        if path.resolve().parent != self.note_dir.resolve():
            return {"error": "笔记只能写在 player_runs/coach/ 目录下"}
        text = content if content.endswith("\n") else content + "\n"
        write_text_atomic(path, text)
        return {"path": path.relative_to(self.root).as_posix(), "chars": len(text)}

    def call_tool(self, name, args, scope=None):
        """公开入口: 给持久运行时复用这批既有工具。"""
        return self._call_tool(name, args or {}, scope or {})

    def _call_tool(self, name, args, scope):
        if name == "list_records":
            rows = self.records.list(self._filters(args, scope))["records"][:50]
            return {"count": len(rows), "records": [self._brief(row) for row in rows]}
        if name == "get_review":
            return self._review_payload(args)
        if name == "get_stats":
            return self.records.stats(self._filters(args, scope),
                                      worst=max(1, min(int(args.get("worst") or 12), 30)))
        if name == "get_attempts":
            if self.quiz is None:
                return {"error": "当前工作区没有习题记录"}
            limit = max(1, min(int(args.get("limit") or 30), 80))
            rows = self.quiz.attempts(self._quiz_filters(args), limit)
            return {"count": len(rows), "attempts": rows}
        if name == "get_training_stats":
            if self.quiz is None:
                return {"error": "当前工作区没有习题记录"}
            return self.quiz.stats(self._quiz_filters(args))
        if name == "write_note":
            return self._write_note(args.get("filename"), args.get("content"))
        if name == "query_knowledge_graph":
            enabled = self.knowledge_graph_enabled() if callable(self.knowledge_graph_enabled) \
                else bool(self.knowledge_graph_enabled)
            if not enabled:
                return {"error": "知识图谱未启用（默认关闭）: 请在设置 › 通用设置中开启「围棋知识图谱」后再查询。",
                        "code": "feature_disabled"}
            from .go_knowledge import query as kg_query
            try:
                return kg_query(str(args.get("operation") or ""), args)
            except KeyError as exc:
                return {"error": f"知识图谱中没有概念: {exc.args[0] if exc.args else ''}",
                        "code": "resource_missing"}
            except ValueError as exc:
                return {"error": str(exc), "code": "invalid_request"}
        return {"error": f"未知工具: {name}"}

    # ------------------------------------------------------------ 循环
    def run(self, question, scope=None, history=None, summary=None):
        scope = {key: value.strip() for key, value in (scope or {}).items()
                 if isinstance(value, str) and value.strip()}
        messages = prefix_messages(summary)
        messages.extend(history or [])
        note = _scope_note(scope)
        messages.append({"role": "user", "content": question + ("\n" + note if note else "")})
        start = len(messages) - 1
        steps = []
        notes = []
        for _ in range(self.max_steps):
            message = self.client.chat(messages, self.max_output_tokens, tools=TOOLS)["message"]
            calls = message.get("tool_calls") or []
            if not calls:
                answer = (message.get("content") or "").strip()
                if not answer:
                    raise ModelOutputError("教练没有给出结论, 请重试")
                turn = messages[start:]
                turn.append({"role": "assistant", "content": answer})
                return {"answer": answer, "steps": steps, "notes": notes,
                        "messages": turn, "summary": summary or "",
                        "usage": self.client.usage()}
            turn_calls = calls[:4]
            assistant = {"role": "assistant", "content": message.get("content") or "",
                         "tool_calls": turn_calls, "steps": []}
            messages.append(assistant)
            for call in turn_calls:
                function = call.get("function") or {}
                name = function.get("name") or ""
                try:
                    args = json.loads(function.get("arguments") or "{}")
                    if not isinstance(args, dict):
                        raise ValueError("not an object")
                except ValueError:
                    args, result = {}, {"error": "工具参数不是合法的 JSON 对象"}
                else:
                    try:
                        result = self._call_tool(name, args, scope)
                    except GameError as exc:
                        result = {"error": str(exc)}
                if name == "write_note" and result.get("path"):
                    notes.append(result["path"])
                step = {"tool": name, "args": args, "ok": "error" not in result}
                steps.append(step)
                assistant["steps"].append(step)
                messages.append({"role": "tool", "tool_call_id": call.get("id") or "",
                                 "content": json.dumps(result, ensure_ascii=False)})
        raise GameError("教练在限定步数内没有给出结论, 请把问题问得更具体")
