"""目标导向的 AND/OR 三值证明搜索 (方案 §5.2)。

节点以"命题证明方 (prover)"为基准:
- OR (prover 行棋): 有一个子 proven 即 proven; 全部子 refuted 才 refuted;
- AND (对手行棋): 全部子 proven 才 proven; 有一个子 refuted 即 refuted;
- 任一子 unknown 时父节点 unknown; 预算耗尽的子节点是 unknown,
  绝不当作反证 (§5.2 硬要求, 回归 LD-09)。

搜索只排序不删着: 启发式排序候选, 合法着法全枚举 (pass 恒在内)。
循环沿路径检测 -> 该分支 unknown (reason=cycle), 不判任何一方失败。
完成后从已定值子树抽策略 DAG 成证书, 再过 life_proof 独立核验;
核验不过的结论一律降回 unknown (reason=certificate_invalid)。
"""

import sys
import time

from .game import BLACK, EMPTY, WHITE, parse_coord, vertex_to_human
from .life_problem import goal_core_points, points_of, problem_hash
from .life_proof import (CERT_SCHEMA, PROVER_VERSION, evaluate_terminal,
                         node_state_hash, position_status_of, root_state,
                         verify_certificate, certificate_hash)
from .life_rules import (BensonResult, apply_move, board_bytes, board_hash,
                         chain_at, legal_moves, other_color)
from .life_problem import OFFLINE_BUDGET, INTERACTIVE_BUDGET

__all__ = ["search_problem", "solve_problem", "display_variation_from_cert",
           "BUDGET_TIERS"]

BUDGET_TIERS = {"interactive": INTERACTIVE_BUDGET, "offline": OFFLINE_BUDGET}

_UNKNOWN = None


def _letter(color):
    return "b" if color == BLACK else "w"


def _color(letter):
    return BLACK if str(letter).strip().lower() == "b" else WHITE


class _Search:
    def __init__(self, problem):
        self.problem = problem
        self.goal = problem["goal"]
        self.prover = _color(self.goal.get("prover") or "b")
        self.size = problem["position"]["size"]
        budget = dict(problem.get("budget") or INTERACTIVE_BUDGET)
        self.max_nodes = int(budget.get("max_nodes") or 200000)
        self.max_seconds = float(budget.get("max_seconds") or 5.0)
        # max_depth: 旧调用显式给的 ply 上限才生效 (None=不设手数上限,
        # 由节点/时间预算与有限局部游戏收束); 给了就是不同的有条件查询
        # 的一部分 —— 它进 problem_hash 的 budget 之外单独由调用方记录,
        # 这里只作截断: 超深分支 unknown。
        md = budget.get("max_depth")
        self.max_depth = int(md) if md else None
        self.nodes = 0
        self.memo = {}
        self.cert_nodes = {}
        self.next_id = 0
        self.exhausted = False
        self.cycle_seen = False
        self.deadline = None
        self.benson_cache = {}
        self.region_points = points_of(
            (problem.get("boundary") or {}).get("region") or [], self.size)
        self.include_contact = (
            (problem.get("boundary") or {}).get("candidate_mode")
            == "contact_liberties")
        self.core_points = goal_core_points(problem)
        fm = problem.get("first_moves")
        self.first_set = set(points_of(fm, self.size)) if fm else None
        self.first_side = _color(problem.get("first_moves_side")
                                 or self.goal.get("prover") or "b")
        self._terminal_cache = {}

    # -- 终点 (带缓存, 与核验器同一谓词) --
    def terminal(self, state):
        key = (board_bytes(state.board), state.present_original(),
               state.captured, min(state.passes, 2))
        hit = self._terminal_cache.get(key)
        if hit is not None:
            return hit
        result = evaluate_terminal(self.problem, state, _Cache(self.benson_cache))
        self._terminal_cache[key] = result
        return result

    def new_node(self, record):
        self.next_id += 1
        node_id = "n%d" % self.next_id
        record = dict(record)
        record["id"] = node_id
        self.cert_nodes[node_id] = record
        return node_id

    def over_budget(self):
        if self.nodes >= self.max_nodes:
            self.exhausted = True
            return True
        if self.deadline is not None and (self.nodes & 0x3FF) == 0:
            if time.monotonic() > self.deadline:
                self.exhausted = True
                return True
        return self.exhausted

    def ordered_moves(self, state, moves):
        """启发排序 (不删着)。分数高优先: 提核心子 > 提子 > 填气/连点 >
        眼内分点 > 一般落子; pass 最后。"""
        board = state.board
        mover = state.to_move
        scored = []
        core_set = set(self.core_points)
        for point, child, captured in moves:
            if point is None:
                scored.append((10 ** 6, 0, 0, point, child, captured))
                continue
            score = 0
            captured_orig = [p for p in (captured or [])
                             if tuple(p) in core_set]
            score += 400 * len(captured_orig) + 60 * len(captured or [])
            x, y = point
            own_chains = set()
            lib_of_core = False
            joins = 0
            for qx, qy in board.neighbors(x, y):
                value = board.grid[qy][qx]
                if value == EMPTY:
                    continue
                chain = chain_at(board, (qx, qy))
                marker = (value, frozenset(chain))
                if marker in own_chains:
                    continue
                own_chains.add(marker)
                if value == mover:
                    joins += 1
                if chain & core_set:
                    lib_of_core = True
            if lib_of_core:
                score += 30
            if joins >= 2:
                score += 25 * joins
            # 眼内点: 落点四邻全是同一色链 -> 分眼手段优先
            neighbors = [(qx, qy) for qx, qy in board.neighbors(x, y)]
            if neighbors and all(board.grid[qy][qx] == mover
                                 or (qx, qy) in core_set for qx, qy in neighbors):
                score += 15
            scored.append((-score, y, x, point, child, captured))
        scored.sort(key=lambda item: (item[0], item[1], item[2]))
        return [(item[3], item[4], item[5]) for item in scored]

    def dfs(self, state, path_keys, first_pending, ply):
        """返回 (outcome True/False/None, cert_node_id_or_None)。"""
        self.nodes += 1
        outcome, term_kind = self.terminal(state)
        if outcome is not None:
            node_id = self.new_node({
                "kind": "terminal", "outcome": bool(outcome),
                "terminal_kind": term_kind,
                "state_hash": node_state_hash(state),
                "to_move": _letter(state.to_move), "children": {}})
            return outcome, node_id
        if self.over_budget():
            return _UNKNOWN, None
        if self.max_depth is not None and ply >= self.max_depth:
            return _UNKNOWN, None
        key = state.key()
        memo_key = (key, bool(first_pending and self.first_set is not None))
        if memo_key in self.memo:
            return self.memo[memo_key]
        if key in path_keys:
            self.cycle_seen = True
            return _UNKNOWN, None
        moves = legal_moves(state, self.region_points, self.core_points,
                            include_contact=self.include_contact)
        if first_pending and self.first_set is not None and \
                state.to_move == self.first_side:
            moves = [item for item in moves if item[0] in self.first_set]
            if not moves:
                self.memo[memo_key] = (_UNKNOWN, None)
                return _UNKNOWN, None
        moves = self.ordered_moves(state, moves)
        is_prover_turn = state.to_move == self.prover
        next_path = path_keys | {key}
        next_first = first_pending and not (
            self.first_set is not None and state.to_move == self.first_side)
        child_results = {}   # move_key -> (outcome, node_id)
        decided = None
        for point, child, _cap in moves:
            child_outcome, child_node = self.dfs(
                child, next_path, next_first, ply + 1)
            mkey = "pass" if point is None else vertex_to_human(point, self.size)
            child_results[mkey] = (child_outcome, child_node)
            if is_prover_turn and child_outcome is True:
                decided = True
                break
            if not is_prover_turn and child_outcome is False:
                decided = False
                break
            if self.exhausted:
                break
        if decided is None:
            outcomes = [v[0] for v in child_results.values()
                        if v[0] is not None]
            if child_results and len(outcomes) == len(child_results):
                # 全部子已定值且无短路裁决
                if is_prover_turn:
                    decided = False   # 全 False (True 已短路)
                else:
                    decided = True    # 全 True (False 已短路)
        if decided is None:
            # unknown: 不进置换表 (预算/深度耗尽不是可复用的定值),
            # 除非是循环缺口 —— 含 cycle 的 unknown 同样不缓存。
            return _UNKNOWN, None
        # 建证书节点: OR 成功只留胜着; OR 失败留全部; AND 成功留全部;
        # AND 失败只留反证着。
        keep = {}
        if is_prover_turn:
            if decided:
                keep = {k: v for k, v in child_results.items() if v[0] is True}
                keep = {k: v[1] for k, v in keep.items() if v[1]}
            else:
                keep = {k: v[1] for k, v in child_results.items() if v[1]}
        else:
            if decided:
                keep = {k: v[1] for k, v in child_results.items() if v[1]}
            else:
                keep = {k: v[1] for k, v in child_results.items()
                        if v[0] is False and v[1]}
        if decided and is_prover_turn and not keep:
            return _UNKNOWN, None
        if decided and not is_prover_turn and not keep:
            return _UNKNOWN, None
        node_id = self.new_node({
            "kind": "or" if is_prover_turn else "and",
            "outcome": bool(decided),
            "state_hash": node_state_hash(state),
            "to_move": _letter(state.to_move),
            "children": keep})
        result = (bool(decided), node_id)
        self.memo[memo_key] = result
        return result


class _Cache:
    """给 evaluate_terminal 的 Benson 缓存适配器 (键同谓词内部)。"""

    def __init__(self, store):
        self.store = store

    def alive_points(self, board, color):
        key = (board_bytes(board), color)
        result = self.store.get(key)
        if result is None:
            from .life_rules import safe_window
            result = BensonResult(board, color,
                                  window=safe_window(board, color)).alive_points
            self.store[key] = result
        return result


def display_variation_from_cert(certificate):
    """从已核验策略树抽显示线。返回 (moves, kind_label)。

    kind: forced_capture_line (攻方证成提净的主变)、
    defender_success_line (守方证成核心存活的主变)、
    prevention_line (阻止提净成立但非稳定活棋)。错误示例线不从证明树出。
    """
    if not certificate:
        return [], "none"
    nodes = certificate.get("nodes") or {}
    root = nodes.get(certificate.get("root") or "")
    if not root:
        return [], "none"
    moves = []
    node = root
    seen = set()
    while node and node.get("kind") != "terminal" and node.get("id") not in seen:
        seen.add(node.get("id"))
        children = node.get("children") or {}
        if not children:
            break
        # OR 取胜着 (outcome True 的第一个排序键); AND 取第一个应手。
        chosen_key = None
        if node.get("kind") == "or":
            for key in sorted(children):
                child = nodes.get(children[key]) or {}
                if child.get("outcome") is True:
                    chosen_key = key
                    break
        if chosen_key is None:
            chosen_key = sorted(children)[0]
        moves.append(chosen_key)
        node = nodes.get(children[chosen_key]) or {}
    goal_kind = (certificate.get("goal") or {}).get("kind")
    verdict = certificate.get("query_verdict")
    if goal_kind == "force_clean_capture" and verdict == "proven":
        label = "forced_capture_line"
    elif goal_kind == "force_stable_life" and verdict == "proven":
        label = "defender_success_line"
    elif verdict == "refuted":
        label = "prevention_line"
    else:
        label = "unknown_line"
    return moves, label


def search_problem(problem):
    """对结构化题面搜索。返回 v2 结果字典 (§3.2)。

    先搜索成策略候选证书, 再用独立核验器过一遍; 核验不过降级 unknown。
    """
    if sys.getrecursionlimit() < 10000:
        sys.setrecursionlimit(10000)
    engine = _Search(problem)
    engine.deadline = time.monotonic() + engine.max_seconds
    start = time.monotonic()
    root0 = root_state(problem)
    cache = _Cache(engine.benson_cache)
    outcome, root_kind = evaluate_terminal(problem, root0, cache)
    status0 = position_status_of(problem, root0, cache)
    certificate = None
    verdict = "unknown"
    reason = None
    if outcome is not None:
        # 根上即终点: 建单节点证书并过核验
        node_id = engine.new_node({
            "kind": "terminal", "outcome": bool(outcome),
            "terminal_kind": root_kind,
            "state_hash": node_state_hash(root0),
            "to_move": _letter(root0.to_move), "children": {}})
        certificate = _finish_certificate(problem, node_id, engine, outcome)
        if certificate and certificate.get("_verified"):
            verdict = "proven" if outcome else "refuted"
        else:
            certificate = None
            reason = "certificate_invalid"
    else:
        outcome2, root_id = engine.dfs(
            root0, frozenset(), engine.first_set is not None, 0)
        if outcome2 is not None and root_id:
            certificate = _finish_certificate(
                problem, root_id, engine, outcome2)
            if certificate and certificate.get("_verified"):
                verdict = "proven" if outcome2 else "refuted"
            else:
                certificate = None
                reason = "certificate_invalid"
        else:
            if engine.exhausted:
                reason = "budget_exhausted"
            elif engine.cycle_seen:
                reason = "cycle_unresolved"
            elif engine.max_depth is not None:
                reason = "depth_exhausted"
            else:
                reason = "search_incomplete"
    elapsed_ms = int((time.monotonic() - start) * 1000)
    if verdict == "unknown" and reason is None:
        reason = "budget_exhausted" if engine.exhausted else "search_incomplete"
    assumptions = []
    boundary = problem.get("boundary") or {}
    if boundary.get("scope") == "declared_local_game":
        assumptions.append("declared_local_game: 区域外不落子, 结论不外推整盘")
    if boundary.get("assumptions"):
        assumptions.extend(str(a) for a in boundary["assumptions"])
    rules = problem.get("rules") or {}
    if rules.get("history_status") != "known":
        assumptions.append("history_status=%s: 历史不完整, 遇劫回环按 unresolved 降级"
                           % rules.get("history_status"))
    cert_ref = None
    if certificate and verdict in ("proven", "refuted"):
        cert_ref = {"id": certificate["id"], "hash": certificate["hash"],
                    "verified": True}
    moves_disp, disp_kind = display_variation_from_cert(certificate) \
        if certificate else ([], "none")
    clean = {k: v for k, v in (certificate or {}).items() if not k.startswith("_")}
    result = {
        "schema": "llmboard.life-result.v2",
        "query_verdict": verdict,
        "position_status": status0 if verdict == "unknown" else _status_after(
            problem, verdict, certificate, status0),
        "scope": boundary.get("scope") or "declared_local_game",
        "reason_code": reason or ("goal_proven" if verdict == "proven"
                                  else "goal_refuted" if verdict == "refuted"
                                  else "unknown"),
        "problem_hash": problem_hash(problem),
        "problem": problem,
        "certificate": cert_ref,
        "certificate_full": clean or None,
        "strategy": {"root": certificate["root"]} if certificate else None,
        "display_variation": moves_disp,
        "display_kind": disp_kind,
        "assumptions": assumptions,
        "stats": {"nodes": engine.nodes, "elapsed_ms": elapsed_ms,
                  "peak_memory": 0, "exhausted": engine.exhausted},
        "budget": dict(problem.get("budget") or {}),
    }
    return result


def _status_after(problem, verdict, certificate, status0):
    if not certificate:
        return status0
    nodes = certificate.get("nodes") or {}
    root = nodes.get(certificate.get("root") or "")
    term = _terminal_kind_in_tree(certificate)
    if term == "clean_capture":
        return "dead"
    if term in ("benson_alive", "benson_prevents_capture"):
        goal_kind = (problem.get("goal") or {}).get("kind")
        if goal_kind == "force_clean_capture" and verdict == "refuted":
            return "alive"
        if goal_kind == "force_stable_life" and verdict == "proven":
            return "alive"
        return status0
    return status0


def _terminal_kind_in_tree(certificate):
    nodes = certificate.get("nodes") or {}
    for node in nodes.values():
        if node.get("kind") == "terminal":
            return node.get("terminal_kind")
    return None


def _reachable_nodes(nodes, root_id):
    keep = {}
    stack = [root_id]
    while stack:
        node_id = stack.pop()
        if node_id in keep or node_id not in nodes:
            continue
        keep[node_id] = nodes[node_id]
        stack.extend((nodes[node_id].get("children") or {}).values())
    return keep


def _finish_certificate(problem, root_id, engine, outcome):
    certificate = {
        "schema": CERT_SCHEMA,
        "id": "cert-" + problem_hash(problem)[:12],
        "problem_hash": problem_hash(problem),
        "prover_version": PROVER_VERSION,
        "goal": dict(problem.get("goal") or {}),
        "rules": dict(problem.get("rules") or {}),
        "boundary": {"scope": (problem.get("boundary") or {}).get("scope"),
                     "region": list((problem.get("boundary") or {}).get("region")
                                    or [])},
        "query_verdict": "proven" if outcome else "refuted",
        "root": root_id,
        "nodes": _reachable_nodes(engine.cert_nodes, root_id),
    }
    certificate["hash"] = certificate_hash(certificate)
    check = verify_certificate(problem, certificate)
    certificate["_verified"] = bool(check.get("ok"))
    certificate["_verify_errors"] = check.get("errors") or []
    return certificate


def solve_problem(problem):
    """search_problem 的别名 (调用方直觉命名)。"""
    return search_problem(problem)
