"""结构化死活题面 LifeProblem (方案 §3)。

旧单坐标接口 (life.solve 的 target/attacker) 只能表达"一张目标棋块、
攻方先行", 表达不了: 多块目标、核心与辅助子、实际行棋方、完整规则与
历史、局部边界来源。本模块把这些做成显式字段; 旧接口是它上面的一个
兼容适配器 (见 life.solve_problem 的 legacy 构建)。

题面字典全部可 JSON 序列化, problem_hash 对规范化题面取 sha256 ——
证书、结果与证据台账绑定的就是这个哈希, 改任何字段 (规则/历史/目标/
边界/预算档之外的语义字段) 都会让哈希变化。
"""

import hashlib
import json

from .game import BLACK, EMPTY, WHITE, Board, Game, parse_coord, vertex_to_human
from .life_rules import board_from_rows, board_hash, compute_region, grid_rows

__all__ = [
    "PROBLEM_SCHEMA", "GOAL_KINDS", "make_problem", "problem_hash",
    "board_of", "coords_of", "points_of", "from_game", "from_sgf",
    "history_of",
    "goal_core_points", "validate_problem", "INTERACTIVE_BUDGET",
    "OFFLINE_BUDGET",
]

PROBLEM_SCHEMA = "llmboard.life-problem.v2"

GOAL_KINDS = ("force_clean_capture", "force_stable_life", "prevent_capture")

# §5.3 初始预算档 (待实测调整; 不是性能承诺)。节点/时间/内存三限独立生效。
INTERACTIVE_BUDGET = {"max_nodes": 200000, "max_seconds": 5.0, "max_depth": None}
OFFLINE_BUDGET = {"max_nodes": 5000000, "max_seconds": 60.0, "max_depth": None}


def _human(point, size):
    return vertex_to_human(point, size)


def points_of(coords, size):
    out = []
    for coord in coords or []:
        vertex = parse_coord(str(coord).strip().upper(), size)
        if vertex is not None:
            out.append(vertex)
    return out


def coords_of(points, size):
    return sorted(_human(tuple(p), size) for p in points)


def _sort_key(point):
    return (point[1], point[0])


def problem_hash(problem):
    """题面语义哈希 (不含 budget 的执行档参数; 含 first_moves 限制——
    那是不同的有条件查询, §5.2)。"""
    core = {key: problem.get(key) for key in
            ("schema", "position", "rules", "to_move", "targets", "goal",
             "boundary", "history", "first_moves")}
    payload = json.dumps(core, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def board_of(problem):
    return board_from_rows(problem["position"]["grid"])


def goal_core_points(problem):
    """目标追踪的全部核心坐标 (元组点): 提净目标 ∪ 必须存活 ∪ 允许弃子。"""
    goal = problem.get("goal") or {}
    size = problem["position"]["size"]
    pts = []
    for key in ("capture_targets", "required_survivors", "allowed_sacrifice"):
        pts.extend(points_of(goal.get(key) or [], size))
    return tuple(dict.fromkeys(pts))


def make_problem(board, to_move="b", goal_kind="force_clean_capture",
                 prover="b", capture_targets=(), required_survivors=(),
                 allowed_sacrifice=(), targets=None, rules=None,
                 history=None, boundary=None, budget=None,
                 first_moves=None, first_moves_side=None, region=None,
                 pad=1, source_refs=(), candidate_mode=None):
    """组装题面字典。坐标一律接受人类坐标字符串列表。

    targets: {name: [coords]} 额外登记的命名目标块 (可多块/暂未连接),
    每个块的原子列表进字典备份; 终点只看 goal 三组坐标, 互为校验。
    region: 给定点列表 (坐标字符串) 时直接采用为声明区域; 否则由
    compute_region 在依赖闭包上计算。
    """
    size = board.size
    to_move = "b" if str(to_move).strip().lower() != "w" else "w"
    prover = "b" if str(prover).strip().lower() != "w" else "w"
    if goal_kind not in GOAL_KINDS:
        raise ValueError(f"未知目标类型: {goal_kind}")
    goal = {
        "kind": goal_kind,
        "prover": prover,
        "capture_targets": coords_of(points_of(capture_targets, size), size),
        "required_survivors": coords_of(points_of(required_survivors, size), size),
        "allowed_sacrifice": coords_of(points_of(allowed_sacrifice, size), size),
        "accept_seki": False,
        "accept_ko": False,
    }
    rules = dict(rules or {})
    rules.setdefault("ko_rule", "simple")
    rules.setdefault("suicide", "illegal")
    rules.setdefault("pass", "allowed")
    rules.setdefault("history_status", "unknown")
    history = dict(history or {})
    history.setdefault("hashes", [])
    history.setdefault("turns", [])
    seed_points = goal_core_points({"position": {"size": size}, "goal": goal})
    if region is None:
        region_points = compute_region(board, seed_points, pad=pad)
        scope = "declared_local_game"
        boundary_src = "dependency_closure"
    else:
        region_points = points_of(region, size)
        scope = "declared_local_game"
        boundary_src = "explicit"
    boundary = dict(boundary or {})
    boundary.setdefault("scope", scope)
    boundary.setdefault("outside", "not_playable_in_declared_game")
    boundary.setdefault("source", boundary_src)
    boundary.setdefault("assumptions", [])
    # candidate_mode: core_relevance (缺省, 围墙固定) | contact_liberties
    # (接触棋块的气可下, 如 N19 提 O19); 进 problem_hash, 不可事后更改。
    boundary.setdefault("candidate_mode", candidate_mode or "core_relevance")
    boundary["region"] = coords_of(region_points, size)
    budget = dict(budget or INTERACTIVE_BUDGET)
    problem = {
        "schema": PROBLEM_SCHEMA,
        "position": {
            "size": size,
            "grid": grid_rows(board),
            "ko": _human(board.ko, size) if board.ko else None,
        },
        "rules": rules,
        "history": history,
        "to_move": to_move,
        "targets": {str(name): {"stones": coords_of(points_of(coords, size), size)}
                    for name, coords in (targets or {}).items()},
        "goal": goal,
        "boundary": boundary,
        "budget": budget,
        "source_refs": list(source_refs or ()),
    }
    if first_moves_from(first_moves) is not None:
        problem["first_moves"] = coords_of(points_of(first_moves, size), size)
        problem["first_moves_side"] = (
            first_moves_side or prover)
    elif first_moves:
        raise ValueError("first_moves 给定后不能为空集合")
    # 目标块的石头必须落在同色子上; 校验失败显式报错不静默降级。
    validate_problem(problem)
    return problem


def first_moves_from(value):
    if value is None:
        return None
    return list(value)


def validate_problem(problem):
    """题面自洽检查: 核心坐标在盘内、是目标颜色的原石、目标组不重叠冲突。"""
    size = problem["position"]["size"]
    board = board_of(problem)
    goal = problem["goal"]
    defender = None
    for key in ("capture_targets", "required_survivors", "allowed_sacrifice"):
        for point in points_of(goal.get(key) or [], size):
            value = board.grid[point[1]][point[0]]
            if value == EMPTY:
                raise ValueError(f"目标坐标 {_human(point, size)} 上没有棋子")
            if defender is None:
                defender = value
            elif value != defender:
                raise ValueError("同一题面的目标核心不能混黑白两色")
    overlap = (set(goal.get("required_survivors") or [])
               & set(goal.get("allowed_sacrifice") or []))
    if overlap:
        raise ValueError(f"必须存活与允许弃子重叠: {sorted(overlap)}")
    overlap = (set(goal.get("capture_targets") or [])
               & set(goal.get("required_survivors") or []))
    if overlap:
        raise ValueError(f"提净目标与必须存活重叠: {sorted(overlap)}")
    return True


def history_of(game):
    """沿 Game 当前路径按求解器口径重算同形历史 (hashes/turns)。"""
    board, meta = game.replay(with_history=True)
    size = board.size
    # 历史哈希按 life_rules 口径沿 Game 当前路径重算 (Game._pos_hash 是逐点
    # 字节串, 与求解器口径不同不能混用)。镜像 Game.replay 的记账点: 初始
    # 局面 + 每节点处理后各记一次, 口径对齐 (pos_all 忽略行棋方,
    # pos_turn 记下手方)。非法的记录手尽力回放, 与 Game 一致。
    from .game import EMPTY as _E
    from .life_rules import board_hash as _bh
    hashes = []
    turns = []
    walk = Board(size)
    game._apply_setup(walk, game.root)
    turn = BLACK
    try:
        ha = int(game.root.get("HA") or 0)
    except ValueError:
        ha = 0
    if ha >= 2:
        turn = WHITE
    elif not ha and game.root.props.get("AB") and not game.root.props.get("AW") \
            and len(game.root.props["AB"]) >= 2:
        turn = WHITE

    def _record():
        h = _bh(walk, None)
        hashes.append(h)
        turns.append([h, "b" if turn == BLACK else "w"])

    _record()
    for nd in game.path():
        if nd is not game.root:
            game._apply_setup(walk, nd)
        mv = game._move_of(nd)
        if mv is not None:
            key, xy = mv
            color = BLACK if key == "b" else WHITE
            if xy is not None:
                try:
                    walk.play(color, xy[0], xy[1])
                except ValueError:
                    pass
            else:
                walk.ko = None
            turn = WHITE if color == BLACK else BLACK
        pl = (nd.get("PL") or "").lower()
        if pl in ("b", "w"):
            turn = BLACK if pl == "b" else WHITE
        _record()
    hashes = sorted(set(hashes))
    turns = [list(item) for item in sorted({tuple(item) for item in turns})]
    return {"hashes": hashes, "turns": turns,
            "turn": "b" if meta.get("turn") == BLACK else "w"}


def from_game(game, **kw):
    """从 Game 当前节点建题面: 规则/历史/行棋方全部取真实值 (方案 §4.1)。

    kw 同 make_problem; 未给的 rules/history/to_move 自动补:
    ko_rule ← Game.ko_rule; history ← history_of(game);
    to_move ← meta turn (除非 kw 显式覆盖, 覆盖要能被证书记录)。
    """
    board, meta = game.replay(with_history=True)
    hist = history_of(game)
    rules = dict(kw.pop("rules", None) or {})
    rules.setdefault("ko_rule", game.ko_rule)
    rules.setdefault("history_status", "known")
    kw.setdefault("to_move", hist.pop("turn"))
    kw.setdefault("history", hist)
    kw.setdefault("source_refs", ("sgf-game",))
    return make_problem(board, rules=rules, **kw)


def from_sgf(sgf_text, **kw):
    from .life import board_from_sgf  # 延迟导入避免循环
    game = Game.from_sgf(sgf_text)
    game.goto_end()
    return from_game(game, **kw)
