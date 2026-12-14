"""一局棋里每一方的 API 会话: 按教练侧的三段式组装发请求, 吃提供商前缀缓存。

请求布局 (与 coach_api._build_messages 同一设计, 两次压缩之间逐字不变):

    [system]  固定前缀: 落子契约常量 (MOVE_SYSTEM)
    [system]  冻结摘要: 战略记忆检查点 (SUMMARY_PREFIX + summary_text),
              只在压缩时刷新, 平时逐字不变
    [history] 逐字尾巴: 上轮起保存的 user/assistant 消息原样重建
              (含 reasoning_content), 新一轮只在末尾追加
    [user]    本轮盘面提示词 (动态尾巴; 发送后原样落盘进历史)

估算超过重置阈值 (match_context_reset_tokens) 时压缩而不是清空: 把当前
战略记忆冻结为摘要、丢弃逐字尾巴 —— 每回合都重发完整盘面, 不丢棋局状态;
摘要之外的判断由后续回合的 assistant 回复重新沉淀。

与 GoBench 的差异: 我们的落子契约是 JSON ({"move": "D4"}), 所以提示词末尾要求
返回该 JSON, 但 Legal moves 列表照旧给出, 模型只能从中选点。
"""

import json

from .game import EMPTY, Board, parse_coord, vertex_to_human

__all__ = ["CONTEXT_RESET_TOKENS", "MOVE_SYSTEM", "SUMMARY_PREFIX",
           "Conversation", "ConversationStore", "legal_points", "move_prompt"]

CONTEXT_RESET_TOKENS = 250_000     # 压缩触发线 (设置页可改), 与 GoBench 旧上限一致
MOVE_SYSTEM = (
    "You are a Go player in an ongoing game against another bot. "
    "Coordinates: columns left to right skipping I, rows top to bottom; "
    "B = Black, W = White, Z = empty. "
    "Each turn you receive the full current board, the recent moves, the ko "
    "point, and the authoritative Legal moves list. "
    'Reply with exactly one JSON object: {"move":"D4","memory":{...}}. '
    "The move must be copied exactly from Legal moves. "
    "The memory fields (opening, groups, objective, threats, plan) are your "
    "strategic checkpoint: revise where the position has changed, keep what "
    "still holds, one short sentence per field."
)
SUMMARY_PREFIX = ("Strategic checkpoint summary from earlier play "
                  "(frozen; later turns in the history supersede it):\n")
MEMORY_FIELDS = ("opening", "groups", "objective", "threats", "plan")
MEMORY_LABELS = {"opening": "Opening strategy", "groups": "Important groups",
                 "objective": "Current objective", "threats": "Opponent's threats",
                 "plan": "Planned variations"}
MEMORY_FIELD_CHARS = 240           # 单项上限, 防止把记忆写成复盘
RECENT_MOVES = 5                   # 提示词里回看的最近手数
MAX_TURNS = 400                    # 防御性上限, 正常对局到不了
BYTES_PER_TOKEN = 4                # 没有 usage 时的保守折算


def byte_estimate(value):
    """按 UTF-8 字节数估算 token: 比真实分词偏保守, 不会低估。"""
    try:
        raw = json.dumps(value, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        raw = str(value).encode("utf-8")
    return len(raw) // BYTES_PER_TOKEN + 256


def board_from_state(state):
    board = Board(state["size"])
    board.grid = [row[:] for row in state["board"]]
    ko = state.get("ko")
    if ko:
        board.ko = parse_coord(ko, state["size"])
    return board


def legal_points(board, color):
    """当前盘面上该方所有合法着点 (人类坐标, 已排除自杀与劫禁)。"""
    points = []
    for y in range(board.size):
        for x in range(board.size):
            if board.grid[y][x] != EMPTY:
                continue
            trial = board.clone()
            try:
                trial.play(color, x, y)
            except ValueError:
                continue
            points.append(vertex_to_human((x, y), board.size))
    return points


_COLUMNS = "ABCDEFGHJKLMNOPQRST"


def _board_text(state):
    size = state["size"]
    columns = _COLUMNS[:size]
    lines = [columns]
    for y, row in enumerate(state["board"]):
        cells = "".join("Z" if value == EMPTY else ("B" if value == 1 else "W") for value in row)
        lines.append(f"{size - y} {cells}")
    return "\n".join(lines)


def _recent_text(state):
    moves = state.get("path") or []
    recent = moves[-RECENT_MOVES:]
    if not recent:
        return "none"
    return ", ".join(f"{'B' if move.get('color') == 'b' else 'W'} {move.get('coord')}"
                     for move in recent)


def _rules_text(state):
    info = state.get("game_info") or {}
    komi = info.get("KM") or "6.5"
    rules = info.get("RU") or "Chinese"
    return f"Rules: {rules} area scoring, komi {komi}, simple ko, passing allowed."


def normalize_memory(value):
    """收敛模型返回的战略记忆: 只留已知字段, 单项截断; 无效返回 None。"""
    if isinstance(value, str):
        value = {"objective": value}
    if not isinstance(value, dict):
        return None
    memory = {}
    for field in MEMORY_FIELDS:
        text = value.get(field)
        if not isinstance(text, str):
            continue
        text = " ".join(text.split())[:MEMORY_FIELD_CHARS]
        if text:
            memory[field] = text
    return memory or None


def memory_text(memory):
    lines = [f"{index}. {MEMORY_LABELS[field]}: {memory[field]}"
             for index, field in enumerate(MEMORY_FIELDS, 1) if memory.get(field)]
    return "\n".join(lines)


def move_prompt(state, color, legal, memory=None):
    """一回合的 user 消息: 完整盘面 + 最近五手 + 禁着点 + 合法着点。"""
    size = state["size"]
    side = "Black" if color == "b" else "White"
    ko = state.get("ko") or "none"
    legal_text = ", ".join([*legal, "pass"]) if legal else "pass"
    return (
        f"You are playing {side} in an ongoing {size}x{size} Go game against another bot. "
        f"It is {side} to move.\n\n"
        f"{_rules_text(state)}\n\n"
        f"Coordinates: columns A-{_COLUMNS[size - 1]} left to right (I is skipped); "
        f"rows {size} through 1 top to bottom. B = Black, W = White, "
        f"Z = empty.\n\n"
        f"{_board_text(state)}\n\n"
        f"Recent {RECENT_MOVES} moves (oldest to newest): {_recent_text(state)}\n\n"
        f"Currently illegal because of ko: {ko}\n\n"
        f"Legal moves: {legal_text}\n\n"
        "Legal moves is authoritative for the current position and already accounts "
        "for ko.\n\n"
        + (f"Your strategic memory from previous turns://n{memory_text(memory)}//n//n"
           "Revise it where the position has changed; keep what still holds.\n\n"
           if memory else
           "You have no strategic memory yet; start one this turn.\n\n")
        + 'Answer with one JSON object and nothing else: {"move":"D4","memory":'
        '{"opening":"...","groups":"...","objective":"...","threats":"...","plan":"..."}}. '
        "The move value must be one entry copied exactly from Legal moves. "
        "Keep each memory field to one short sentence."
    )


class Conversation:
    """单方(黑或白)在一局棋里的对话历史。"""

    def __init__(self, color, model, history=None, session=1, resets=0, observed=0,
                 memory=None, reset_tokens=None, summary_text="", turn_count=None):
        self.color = color
        self.model = model
        self.history = list(history or [])
        self.session = session
        self.resets = resets
        self.observed = observed
        self.memory = dict(memory or {})
        # 冻结摘要 (压缩检查点): 只在压缩时由最新战略记忆刷新, 平时不变。
        self.summary_text = str(summary_text or "")
        self.turn_count = int(turn_count) if type(turn_count) is int else sum(
            1 for item in self.history if item.get("role") == "user")
        # 压缩触发线可由设置页覆盖 (Studio._conversation 每次取会话时刷新);
        # 缺省仍是 CONTEXT_RESET_TOKENS。
        try:
            override = int(reset_tokens) if reset_tokens is not None else 0
        except (TypeError, ValueError):
            override = 0
        self.reset_tokens = override if override > 0 else CONTEXT_RESET_TOKENS

    # -- 固定前缀 ----------------------------------------------------------
    def _prefix_messages(self):
        """逐字不变的头部: 系统契约 + (有则) 冻结摘要。与教练固定前缀同构。"""
        out = [{"role": "system", "content": MOVE_SYSTEM}]
        if self.summary_text:
            out.append({"role": "system",
                        "content": SUMMARY_PREFIX + self.summary_text})
        return out

    # -- 估算 ------------------------------------------------------------
    def tokens(self, extra=None):
        if self.observed:
            return self.observed + byte_estimate(extra or "")
        return byte_estimate(self._prefix_messages() + self.history) \
            + byte_estimate(extra or "")

    def turns(self):
        return self.turn_count

    # -- 读写 ------------------------------------------------------------
    def prepare(self, prompt):
        """组装本轮请求: 固定前缀 + 逐字历史尾巴 + 本轮盘面 (动态尾巴)。

        估算达到触发线时先压缩: 当前战略记忆冻结为摘要、逐字历史清空
        (下一轮起只是新尾巴, 完整盘面照常重发)。压缩之间前缀不变,
        服务端前缀缓存可命中整段历史共同前缀。
        """
        threshold = getattr(self, "reset_tokens", CONTEXT_RESET_TOKENS) or CONTEXT_RESET_TOKENS
        if self.history and self.tokens(prompt) >= threshold:
            self._compact()
        return [*self._prefix_messages(), *self.history,
                {"role": "user", "content": prompt}]

    def _compact(self):
        """压缩检查点: 冻结最新战略记忆为摘要, 丢弃逐字尾巴 (状态靠盘面重发)。"""
        frozen = memory_text(self.memory)
        if frozen:
            self.summary_text = frozen
        self.history = []
        self.session += 1
        self.resets += 1
        self.observed = 0

    def reset(self):
        """硬重置 (测试/手动): 历史与冻结摘要一起清零, 记忆字典保留。"""
        self.history = []
        self.summary_text = ""
        self.session += 1
        self.resets += 1
        self.observed = 0
        # 记忆是模型自己写的战略状态, 与历史无关; 重置上下文时保留,
        # 否则每到触发线就要它重新从零建立判断。

    def update_memory(self, value):
        """用模型这一轮给出的记忆覆盖旧记忆; 没给就沿用旧的。"""
        memory = normalize_memory(value)
        if memory:
            self.memory = memory
        return self.memory

    def accept(self, prompt, content, reasoning, observed=0):
        """把这一轮写进历史尾巴; 推理内容原样保留, 下一轮逐字重建发出。"""
        self.history.append({"role": "user", "content": prompt})
        message = {"role": "assistant", "content": content}
        if reasoning:
            message["reasoning_content"] = reasoning
        self.history.append(message)
        self.turn_count += 1
        self.observed = observed or 0
        if len(self.history) > MAX_TURNS * 2:
            self.history = self.history[-MAX_TURNS * 2:]
            self.observed = 0

    # -- 持久化 ----------------------------------------------------------
    def to_dict(self):
        return {"color": self.color, "model": self.model, "history": self.history,
                "session": self.session, "resets": self.resets, "observed": self.observed,
                "memory": self.memory, "summary_text": self.summary_text,
                "turn_count": self.turn_count,
                "reset_tokens": getattr(self, "reset_tokens", CONTEXT_RESET_TOKENS)}

    @classmethod
    def from_dict(cls, row):
        if not isinstance(row, dict):
            return None
        history = [item for item in (row.get("history") or [])
                   if isinstance(item, dict) and item.get("role") in ("user", "assistant")]
        return cls(row.get("color") or "b", row.get("model") or "", history,
                   int(row.get("session") or 1), int(row.get("resets") or 0),
                   int(row.get("observed") or 0), normalize_memory(row.get("memory")),
                   reset_tokens=row.get("reset_tokens"),
                   summary_text=str(row.get("summary_text") or ""),
                   turn_count=row.get("turn_count")
                   if type(row.get("turn_count")) is int else None)


class ConversationStore:
    """一局棋两份会话 (黑/白), 存在 .llmboard/conversations/<gid>.json。"""

    def __init__(self, root):
        self.root = root
        self.dir = root / ".llmboard" / "conversations"

    def path(self, gid):
        return self.dir / f"{gid}.json"

    def load(self, gid):
        try:
            data = json.loads(self.path(gid).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {color: row for color, row in ((c, Conversation.from_dict(data.get(c)))
                                              for c in ("b", "w")) if row is not None}

    def get(self, gid, color, model):
        rows = self.load(gid)
        found = rows.get(color)
        if found is None or found.model != model:
            return Conversation(color, model)
        return found

    def save(self, gid, conversations):
        self.dir.mkdir(parents=True, exist_ok=True)
        payload = {color: conv.to_dict() for color, conv in conversations.items() if conv}
        tmp = self.path(gid).with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path(gid))

    def drop(self, gid):
        try:
            self.path(gid).unlink()
        except OSError:
            pass
