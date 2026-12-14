"""死活判别: 描述性眼形报告 + 结构化题面求解的兼容入口。

两层分工 (方案 §5.1/§9):
- 描述层 eye_report/eye_spaces: 读盘面报事实 (眼位空间、真/假眼候选、气数),
  字段是描述性候选, 不作证明; 其中 pass_alive 是 Benson 严格判定,
  alive_by_eyes 与 pass_alive 同值 (旧字段名保留, 语义已改为严格判定,
  旧启发式单独放在 legacy_alive_by_eyes)。
- 求解层 solve: 旧单坐标签名变成 LifeProblem 的适配器 —— 目标链为
  提净对象 (或稳定存活对象), 攻方为 prover, 行棋方可用 to_play 覆盖默认
  的攻方先行, 规则/历史/区域/预算显式记录在 conditions 与 v2 字段里。

旧版固定深度 6、防守不得 pass、终点只认初始子集等错误约定已移除:
搜索是三值 AND/OR (life_search), 结论必过独立证书核验 (life_proof)
才返回 proven 对应的 dead/alive; 拿不到完整证明返回 unknown。
死活结论的正式语义以 v2 字段 (query_verdict/position_status/
certificate) 为准, result/line/variation 是兼容投影。
"""

from .game import BLACK, EMPTY, WHITE, Board, Game, parse_coord, vertex_to_human
from .life_rules import BensonResult

__all__ = ["EYE_TRUE", "EYE_FALSE", "eye_spaces", "eye_report", "independent_true_eyes",
           "alive_by_eyes", "local_region", "solve", "replay", "board_from_sgf",
           "solve_problem", "solve_with_cross_check"]

EYE_TRUE = "true"
EYE_FALSE = "false"

# 兼容常量: 旧默认深度只是历史上限, 新语义下 None 表示不设手数上限,
# 改由节点/时间预算收束 (方案 §5.3)。保留键名防旧调用方读取报错。
DEFAULT_LIMITS = {"max_depth": None, "max_nodes": 200000, "max_seconds": 5.0}


# --------------------------------------------------------------- 棋盘 ---

def board_from_sgf(sgf_text):
    """读素材里的 SGF, 返回终局棋盘 (读不出来返回 None)。"""
    if not sgf_text:
        return None
    try:
        game = Game.from_sgf(sgf_text)
    except Exception:                    # noqa: BLE001
        return None
    game.goto_end()
    board, _meta = game.replay()
    return board


def _diagonals(board, x, y):
    out = []
    for dx in (-1, 1):
        for dy in (-1, 1):
            nx, ny = x + dx, y + dy
            if 0 <= nx < board.size and 0 <= ny < board.size:
                out.append((nx, ny))
    return out


# --------------------------------------------------------------- 眼形 ---

def eye_spaces(board, stones):
    """描述性眼位空间: 一块连通空地, 外围正交邻居全属于这枚棋块。

    真/假只是描述标签 (斜角同色与否), 不作生死证明 —— 证明走 Benson
    (pass_alive) 与结构化搜索。
    """
    stones = set(stones)
    if not stones:
        return []
    seen = set()
    spaces = []
    for sx, sy in sorted(stones):
        for nx, ny in board.neighbors(sx, sy):
            if board.grid[ny][nx] != EMPTY or (nx, ny) in seen:
                continue
            region = set()
            stack = [(nx, ny)]
            while stack:
                px, py = stack.pop()
                if (px, py) in region or board.grid[py][px] != EMPTY:
                    continue
                region.add((px, py))
                for qx, qy in board.neighbors(px, py):
                    if board.grid[qy][qx] == EMPTY and (qx, qy) not in region:
                        stack.append((qx, qy))
            enclosed = True
            for px, py in region:
                for qx, qy in board.neighbors(px, py):
                    if board.grid[qy][qx] == EMPTY:
                        continue
                    if (qx, qy) not in stones:
                        enclosed = False
                        break
                if not enclosed:
                    break
            if not enclosed:
                continue
            if not all(any((qx, qy) in stones for qx, qy in board.neighbors(px, py))
                       for px, py in region):
                continue
            seen |= region
            true_eye = True
            for px, py in region:
                for qx, qy in _diagonals(board, px, py):
                    if (qx, qy) not in stones:
                        true_eye = False
                        break
                if not true_eye:
                    break
            spaces.append({
                "points": sorted(region, key=lambda p: (p[1], p[0])),
                "coords": sorted(vertex_to_human(p, board.size) for p in region),
                "size": len(region),
                "kind": EYE_TRUE if true_eye else EYE_FALSE,
            })
    return spaces


def _touch_edge(board, stones):
    size = board.size
    for x, y in stones:
        if x in (0, size - 1) or y in (0, size - 1):
            return True
    return False


def independent_true_eyes(board, stones):
    """独立真眼的个数 (描述性计数): 真眼空间之间斜相邻的算同一组。"""
    spaces = [item for item in eye_spaces(board, stones) if item["kind"] == EYE_TRUE]
    parent = list(range(len(spaces)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(spaces)):
        for j in range(i + 1, len(spaces)):
            clash = any(abs(px - qx) == 1 and abs(py - qy) == 1
                        for px, py in spaces[i]["points"]
                        for qx, qy in spaces[j]["points"])
            if clash:
                parent[find(i)] = find(j)
    return len({find(i) for i in range(len(spaces))})


def _legacy_alive_by_eyes(board, stones):
    """旧启发式 (≥2 独立真眼且不贴边)。仅作描述对照, 不是定理。"""
    if _touch_edge(board, stones):
        return False
    return independent_true_eyes(board, stones) >= 2


def alive_by_eyes(board, stones):
    """严格判定: stones 所在棋块是否 Benson pass-alive (任意位置含边角)。"""
    stones = set(stones)
    if not stones or board is None:
        return False
    x, y = next(iter(stones))
    if board.grid[y][x] == EMPTY:
        return False
    result = BensonResult(board, board.grid[y][x])
    return result.is_alive_at((x, y))


def eye_report(board, coord):
    """给一个点, 报出它所在棋块的眼形事实与 Benson 严格判定。"""
    if board is None:
        return None
    try:
        x, y = parse_coord(coord, board.size)
    except ValueError:
        return None
    if x is None or board.grid[y][x] == EMPTY:
        return None
    stones, libs = board.chain(x, y)
    spaces = eye_spaces(board, stones)
    benson = BensonResult(board, board.grid[y][x])
    pass_alive = benson.is_alive_at((x, y))
    return {
        "coord": coord,
        "color": "b" if board.grid[y][x] == BLACK else "w",
        "stone_count": len(stones),
        "liberties": sorted(vertex_to_human(p, board.size) for p in libs),
        "liberty_count": len(libs),
        "eyes": spaces,
        "true_eyes": independent_true_eyes(board, stones),
        "false_eyes": len([item for item in spaces if item["kind"] == EYE_FALSE]),
        # alive_by_eyes 已改为严格语义 (Benson), 与 pass_alive 同值;
        # certified 明示此字段是严格判定而非启发式。
        "alive_by_eyes": pass_alive,
        "pass_alive": pass_alive,
        "certified": pass_alive,
        "legacy_alive_by_eyes": _legacy_alive_by_eyes(board, stones),
        "benson_alive_regions": [sorted(vertex_to_human(p, board.size) for p in region)
                                for region in benson.alive_regions],
    }


# --------------------------------------------------------------- 局部 ---

def local_region(board, stones, pad=1):
    """旧口径局部点集 (初始空点)。solve 的新区域计算见
    life_problem.make_problem / life_rules.compute_region (含被占点,
    提子后可继续落子); 本函数保留给只读调用方报"初始气点附近"。"""
    if not stones:
        return []
    xs = [p[0] for p in stones]
    ys = [p[1] for p in stones]
    liberties = set()
    for x, y in stones:
        for nx, ny in board.neighbors(x, y):
            if board.grid[ny][nx] == EMPTY:
                xs.append(nx)
                ys.append(ny)
                liberties.add((nx, ny))
    bx0, bx1, by0, by1 = min(xs), max(xs), min(ys), max(ys)
    x0 = max(0, bx0 - pad)
    x1 = min(board.size - 1, bx1 + pad)
    y0 = max(0, by0 - pad)
    y1 = min(board.size - 1, by1 + pad)
    anchors = set(stones) | liberties
    out = []
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            if board.grid[y][x] != EMPTY:
                continue
            inside = bx0 <= x <= bx1 and by0 <= y <= by1
            near = any((qx, qy) in anchors for qx, qy in board.neighbors(x, y))
            if inside or near:
                out.append((x, y))
    return out


# --------------------------------------------------------------- 搜索 ---

def solve_problem(problem):
    """结构化题面求解入口 (v2 结果)。"""
    from .life_search import search_problem
    return search_problem(problem)


def _invalid_result(board, limits, error, target=None, attacker=None):
    return {
        "schema": "llmboard.life-result.v2",
        "query_verdict": "invalid",
        "position_status": "unresolved",
        "scope": "declared_local_game",
        "reason_code": "invalid_problem",
        "problem_hash": None,
        "certificate": None,
        "display_variation": [],
        "display_kind": "none",
        "result": "unknown", "line": [], "variation": [], "nodes": 0,
        "depth": limits.get("max_depth"), "error": error,
        "conditions": {"rules": "simple-ko", "ko_rule": "simple",
                       "defender_may_pass": True, **limits},
    }


def solve(board, target, attacker, max_depth=None, max_nodes=None, region=None,
          first_moves=None, to_play=None, targets=None, goal_kind=None,
          ko_rule=None, history=None, max_seconds=None, budget=None,
          allowed_sacrifice=(), candidate_mode=None):
    """求解单目标死活 (兼容旧签名, 语义升级为 §3 的结构化命题)。

    默认命题: 攻方 (attacker) 能否净提目标链的全部原子
    (force_clean_capture, prover=attacker)。结果投影:
    - proven -> result=dead (净杀对目标链成立);
    - refuted 且防守方策略终点全部是 Benson 稳定活 -> result=alive;
    - 其余 (unknown / 仅阻止提净但非稳定活) -> result=unknown,
      细节看 query_verdict/position_status/reason_code。
    to_play: 实际行棋方, 缺省攻方先行 (旧惯例)。targets: 多个目标坐标
    (每坐标所在链的原子并集为目标集)。goal_kind 可选
    force_stable_life (prover 改防守方, attacker 仅作对照记录)。
    variation 是已核验证书树抽出的显示线, 与根结论一致 (方案 §6)。
    """
    from .life_problem import INTERACTIVE_BUDGET, make_problem
    from .life_search import search_problem

    limits = dict(DEFAULT_LIMITS)
    if max_depth is not None:
        limits["max_depth"] = int(max_depth)
    if max_nodes is not None:
        limits["max_nodes"] = int(max_nodes)
    if max_seconds is not None:
        limits["max_seconds"] = float(max_seconds)
    budget = dict(budget or {})
    for key in ("max_depth", "max_nodes", "max_seconds"):
        if key in budget:
            limits[key] = budget[key]
    try:
        x, y = parse_coord(target, board.size)
    except ValueError:
        return _invalid_result(board, limits, f"坐标不合法: {target}")
    if x is None or board.grid[y][x] == EMPTY:
        return _invalid_result(board, limits, f"{target} 上没有棋子")
    if attacker not in ("b", "w"):
        return _invalid_result(board, limits, f"攻方颜色不合法: {attacker}")
    target_color = "b" if board.grid[y][x] == BLACK else "w"
    if goal_kind is None:
        goal_kind = "force_clean_capture"
    # 目标原子集: 默认取 target 所在链; targets 给多坐标时取各链并集
    target_coords = [target]
    if targets:
        target_coords.extend(str(t).strip().upper() for t in targets if str(t).strip())
    stone_set = set()
    for coord in target_coords:
        try:
            vx, vy = parse_coord(coord, board.size)
        except ValueError:
            return _invalid_result(board, limits, f"坐标不合法: {coord}")
        if vx is None or board.grid[vy][vx] == EMPTY:
            return _invalid_result(board, limits, f"{coord} 上没有棋子")
        if ("b" if board.grid[vy][vx] == BLACK else "w") != target_color:
            return _invalid_result(board, limits, "多目标不能混色")
        stones, _libs = board.chain(vx, vy)
        stone_set |= stones
    stones_sorted = sorted(stone_set, key=lambda p: (p[1], p[0]))
    stone_coords = [vertex_to_human(p, board.size) for p in stones_sorted]
    sacrifice_coords = [str(c).strip().upper() for c in (allowed_sacrifice or [])]
    if goal_kind == "force_stable_life":
        prover = target_color
        capture_targets = []
        required = [c for c in stone_coords if c not in sacrifice_coords]
    elif goal_kind == "prevent_capture":
        prover = target_color
        capture_targets = []
        required = stone_coords
    else:
        goal_kind = "force_clean_capture"
        prover = attacker
        capture_targets = stone_coords
        required = []
    if goal_kind == "force_clean_capture" and attacker == target_color:
        return _invalid_result(board, limits, "攻方不能攻自己的棋")
    region_coords = None
    if region is not None:
        region_coords = []
        for point in region:
            if isinstance(point, str):
                region_coords.append(point)
            else:
                region_coords.append(vertex_to_human(tuple(point), board.size))
    rules = {"ko_rule": ko_rule or "simple", "suicide": "illegal",
             "pass": "allowed",
             "history_status": (history or {}).get("_status")
             or ("known" if history and not history.get("_degraded") else "unknown")}
    history_in = {k: v for k, v in (history or {}).items() if not k.startswith("_")}
    history_in.setdefault("hashes", [])
    history_in.setdefault("turns", [])
    try:
        problem = make_problem(
            board,
            to_move=(to_play or attacker) if goal_kind == "force_clean_capture"
            else (to_play or attacker),
            goal_kind=goal_kind, prover=prover,
            capture_targets=capture_targets,
            required_survivors=required,
            allowed_sacrifice=sacrifice_coords,
            rules=rules, history=history_in,
            budget=limits, region=region_coords,
            candidate_mode=candidate_mode,
            first_moves=first_moves,
            first_moves_side=attacker if goal_kind == "force_clean_capture" else prover)
    except ValueError as exc:
        return _invalid_result(board, limits, str(exc))
    outcome = search_problem(problem)
    verdict = outcome.get("query_verdict")
    position = outcome.get("position_status")
    display = outcome.get("display_variation") or []
    # 显示线着法着色: 首手 = to_move, 之后交替 (pass 也占一手)
    first_color = problem["to_move"]
    other = "w" if first_color == "b" else "b"
    variation = []
    for idx, coord in enumerate(display):
        variation.append({"side": first_color if idx % 2 == 0 else other,
                          "coord": coord})
    cert = outcome.get("certificate_full") or {}
    terminal_kinds = {node.get("terminal_kind") for node in
                      (cert.get("nodes") or {}).values()
                      if node.get("kind") == "terminal"}
    benson_only = bool(terminal_kinds) and terminal_kinds <= {
        "benson_alive", "benson_prevents_capture"}
    if goal_kind == "force_clean_capture":
        if verdict == "proven":
            legacy = "dead"
        elif verdict == "refuted" and benson_only:
            legacy = "alive"
        else:
            legacy = "unknown"
    elif goal_kind == "force_stable_life":
        legacy = "alive" if verdict == "proven" else (
            "dead" if position == "dead" else "unknown")
    else:  # prevent_capture
        legacy = "alive" if (verdict == "proven" and benson_only) else "unknown"
    result = dict(outcome)
    result.update({
        "result": legacy,
        "line": [dict(item) for item in variation if item.get("side") == attacker],
        "variation": variation,
        "nodes": (outcome.get("stats") or {}).get("nodes", 0),
        "depth": limits.get("max_depth"),
        "plies": len(variation),
        "conditions": {
            "rules": "%s-ko" % (ko_rule or "simple"),
            "ko_rule": ko_rule or "simple",
            "history_status": rules["history_status"],
            "region": problem["boundary"]["region"],
            "defender_may_pass": True,
            "scope": problem["boundary"]["scope"],
            "goal_kind": goal_kind,
            "attacker": attacker,
            "target": target,
            **limits,
        },
    })
    if first_moves:
        result["conditions"]["first_moves"] = result["conditions"].get(
            "first_moves") or [str(c).strip().upper() for c in first_moves]
    return result


def solve_with_cross_check(board, target, attacker, probe_engine=None,
                           probe_visits=800, use_probe=True, **solve_kw):
    """稳定组合入口: 精确求解优先, 未知时附 KataGo 小棋盘交叉核验。

    返回 solve() 的全部字段, 另加:
    - cross_check: 小棋盘 ownership 探针结果 (engine_reviewed 级别) 或 None;
    - usable_verdict: dead_proven / alive_proven (精确证书结论) ——
      unknown 时至多 dead_engine_reviewed_unproven /
      alive_engine_reviewed_unproven, 绝不把引擎提示升格为证明 (§7);
    - evidence_level: proven (精确且证书通过) / engine_reviewed / draft。
    精确结果已 proven/refuted 时不跑探针 (省时且避免引擎噪声干扰结论)。
    """
    outcome = solve(board, target, attacker, **solve_kw)
    result = dict(outcome)
    verdict = outcome.get("query_verdict")
    cross = None
    if use_probe and verdict == "unknown" and not outcome.get("error"):
        try:
            from .life_probe import probe_position
            tx, ty = parse_coord(target, board.size)
            stones, _libs = board.chain(tx, ty)
            to_move = solve_kw.get("to_play") or attacker
            cross = probe_position(board, sorted(stones), turn=to_move,
                                   visits=probe_visits, engine=probe_engine)
        except Exception as exc:                    # noqa: BLE001
            cross = {"ok": False, "error": f"交叉核验失败: {exc}"}
    result["cross_check"] = cross
    legacy = outcome.get("result")
    if verdict == "proven" and legacy in ("dead", "alive"):
        usable = f"{legacy}_proven" if legacy == "dead" else "alive_proven"
        if outcome.get("goal_kind") == "force_stable_life" and legacy == "alive":
            usable = "alive_proven"
        level = "proven"
    elif verdict == "refuted" and legacy == "alive":
        usable = "alive_proven"
        level = "proven"
    elif cross and cross.get("ok"):
        # ownership 为黑视角正值; 按目标棋色换算死活倾向 (探针 criterion
        # 以白目标命名, 这里用均值+目标色重新判定, 两种颜色都成立)
        mean = cross.get("target_ownership_mean")
        tx, ty = parse_coord(target, board.size)
        target_is_white = board.grid[ty][tx] == WHITE
        if mean is None:
            usable = "unknown"
        elif target_is_white:
            usable = ("engine_suggests_dead_unproven" if mean > 0 else
                      "engine_suggests_alive_unproven" if mean < -0.5 else "unknown")
        else:
            usable = ("engine_suggests_dead_unproven" if mean < -0.5 else
                      "engine_suggests_alive_unproven" if mean > 0 else "unknown")
        level = "engine_reviewed"
    else:
        usable = "unknown"
        level = "draft"
    result["usable_verdict"] = usable
    result["evidence_level"] = level
    return result


# --------------------------------------------------------------- 重放 ---

def replay(board, moves, first_color="b"):
    """重放检查: 按着法走一遍, 记下每手之后的盘面与提子。

    first_color 是第一手的颜色 (素材的行棋方), 缺省黑先。
    """
    if board is None:
        return {"ok": False, "error": "棋盘读取失败", "steps": []}
    work = board.clone()
    color = BLACK if str(first_color or "b").strip().lower() != "w" else WHITE
    steps = []
    captured_total = 0
    for coord in moves or []:
        try:
            vertex = parse_coord(coord, work.size)
        except ValueError as exc:
            return {"ok": False, "error": f"坐标不合法: {coord} ({exc})", "steps": steps}
        if vertex is None:
            color = WHITE if color == BLACK else BLACK
            steps.append({"coord": coord, "pass": True})
            continue
        x, y = vertex
        try:
            captured = work.play(color, x, y)
        except ValueError as exc:
            return {"ok": False, "error": f"{coord} 这一手不合法: {exc}", "steps": steps}
        captured_total += len(captured)
        steps.append({"coord": coord, "side": "b" if color == BLACK else "w",
                      "captured": len(captured),
                      "captured_points": [vertex_to_human(p, work.size) for p in captured]})
        color = WHITE if color == BLACK else BLACK
    return {"ok": True, "steps": steps, "captured": captured_total,
            "final": {"grid": ["".join(".XO"[v] for v in row) for row in work.grid]}}
