"""证明证书与独立核验 (方案 §6)。

搜索器 (life_search) 输出策略树/DAG; 本模块的 verify_certificate 不看
搜索器的结论布尔值, 从题面出发逐步重放:
1. 核对 problem_hash 与证书哈希;
2. 每步重放动作, 检查轮次/合法性/目标身份;
3. 需要全称覆盖的节点 (AND 的证明、OR 的反证) 重新枚举声明游戏的全部
   合法着法, 缺一个分支就拒绝;
4. 终点 (提净/Benson/耗尽) 重新计算, 不信节点自报;
5. 循环、缺失引用、错误哈希、不完整分支一律拒绝。

终点谓词 evaluate_terminal 是题面语义的一部分 (与搜索共用定义, 但核验
时独立重算局面状态后调用同一谓词 —— 谓词只看重放出的真实局面)。
"""

import hashlib
import json

from .game import BLACK, WHITE, parse_coord, vertex_to_human
from .life_rules import (BensonResult, RulesState, apply_move, board_bytes,
                         board_hash, legal_moves, other_color)
from .life_problem import points_of, problem_hash as problem_hash_of

__all__ = ["CERT_SCHEMA", "PROVER_VERSION", "evaluate_terminal",
           "node_state_hash", "root_state", "verify_certificate",
           "certificate_hash", "position_status_of"]

CERT_SCHEMA = "llmboard.life-certificate.v2"
PROVER_VERSION = "life-v2-andor-1"


def _letter(color):
    return "b" if color == BLACK else "w"


def _color(letter):
    return BLACK if str(letter).strip().lower() == "b" else WHITE


def root_state(problem):
    """由题面建规则状态 (历史按题面登记的集合口径转回)。"""
    from .life_problem import board_of, goal_core_points
    board = board_of(problem)
    if problem["position"].get("ko"):
        board.ko = parse_coord(problem["position"]["ko"], board.size)
    rules = problem.get("rules") or {}
    history = problem.get("history") or {}
    turns = frozenset((h, _color(t)) for h, t in (history.get("turns") or []))
    # turns 里存的是 [hash, letter]; letter 是"下一手行棋方颜色" (记账口径)
    state = RulesState(
        board, _color(problem.get("to_move") or "b"),
        ko_rule=rules.get("ko_rule") or "simple",
        tracked_points=goal_core_points(problem),
        history_hashes=frozenset(history.get("hashes") or []),
        history_turns=turns,
        history_status=rules.get("history_status") or "unknown")
    return state


def node_state_hash(state):
    payload = "|".join([
        board_hash(state.board, state.board.ko),
        _letter(state.to_move),
        ",".join(sorted("%d,%d" % p for p in state.present_original())),
        ",".join(sorted("%d,%d" % p for p in state.captured)),
        str(min(state.passes, 2)),
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def certificate_hash(certificate):
    body = {k: v for k, v in certificate.items() if k != "hash"}
    payload = json.dumps(body, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class _BensonCache:
    def __init__(self):
        self.cache = {}

    def alive_points(self, board, color):
        key = (board_bytes(board), color)
        result = self.cache.get(key)
        if result is None:
            from .life_rules import safe_window
            result = BensonResult(board, color,
                                  window=safe_window(board, color))
            self.cache[key] = result
        return result.alive_points


def evaluate_terminal(problem, state, cache=None):
    """终点判定 (prover 视角返回值)。

    返回 (outcome, kind):
    - outcome True/False/None(未终局)
    - kind: clean_capture | required_captured | protect_captured |
      benson_alive | benson_prevents_capture | benson_prevents_clean |
      local_exhaustion | local_exhaustion_not_stable
    """
    goal = problem["goal"]
    kind = goal["kind"]
    size = problem["position"]["size"]
    present = state.present_original()
    captured = state.captured
    defender = None
    if state.tracked:
        x, y = state.tracked[0]
        value = state.board.grid[y][x]
        # 防守色取题面核心点首子的现色 (原色子被提后同点可能换色子, 不能用现色);
        # 由 goal 的 prover 与种类反推更可靠:
    prover = _color(goal.get("prover") or "b")
    # 防守方 (目标持有方): clean_capture 的对手; stable/prevent 的 prover 本身
    if kind == "force_clean_capture":
        defender = other_color(prover)
    else:
        defender = prover
    cache = cache or _BensonCache()
    alive = cache.alive_points(state.board, defender) if state.tracked else set()

    def _pts(name):
        return set(points_of(goal.get(name) or [], size))

    if kind == "force_clean_capture":
        targets = _pts("capture_targets")
        if targets and targets <= captured:
            return True, "clean_capture"
        remaining = targets & present
        if remaining and remaining <= alive:
            return False, "benson_prevents_capture"
        if state.passes >= 2 and remaining:
            return False, "local_exhaustion"
        if state.passes >= 2 and not remaining and targets:
            # 目标全被提的单调记录已在 captured; 走到这里说明 targets 中有
            # 从未登记为原子 (校验保证不存在) —— 保守当未终局交回搜索。
            return None, None
        return None, None
    if kind == "force_stable_life":
        required = _pts("required_survivors")
        if required & captured:
            return False, "required_captured"
        if required and required <= present and required <= alive:
            return True, "benson_alive"
        if state.passes >= 2:
            return False, "local_exhaustion_not_stable"
        return None, None
    # prevent_capture: 保护 required_survivors 不被整批提掉
    protect = _pts("required_survivors")
    remaining = protect & present
    if protect and not remaining:
        return False, "protect_captured"
    if remaining and remaining <= alive:
        return True, "benson_alive"
    if state.passes >= 2 and remaining:
        return True, "local_exhaustion"
    return None, None


def position_status_of(problem, state, cache=None):
    """棋理状态 (与命题结论分离, §3.2): alive/dead/unresolved。
    ko_dependent/seki 首版不假装判定: 循环/劫争议以 unresolved + reason
    表达 (由搜索结果 reason_code 给出), 本函数只做终点事实判断。"""
    goal = problem["goal"]
    size = problem["position"]["size"]
    present = state.present_original()
    captured = state.captured
    targets = set(points_of(goal.get("capture_targets") or [], size))
    required = set(points_of(goal.get("required_survivors") or [], size))
    if targets and targets <= captured:
        return "dead"
    focus = required or targets
    if focus and focus <= present:
        defender = _color(goal.get("prover") or "b")
        if goal["kind"] == "force_clean_capture":
            defender = other_color(defender)
        alive = (cache or _BensonCache()).alive_points(state.board, defender)
        if focus <= alive:
            return "alive"
    return "unresolved"


# --------------------------------------------------------------- 核验 ---

def verify_certificate(problem, certificate):
    """独立核验入口。返回 {ok, verified, verdict, errors, nodes_checked}。"""
    errors = []
    if not isinstance(certificate, dict):
        return {"ok": False, "verified": False, "verdict": None,
                "errors": ["证书不是对象"], "nodes_checked": 0}
    if certificate.get("schema") != CERT_SCHEMA:
        errors.append("证书 schema 不符")
    expected_hash = problem_hash_of(problem)
    if certificate.get("problem_hash") != expected_hash:
        errors.append("problem_hash 与当前题面不一致")
    if not certificate.get("hash"):
        errors.append("证书缺 hash")
    else:
        try:
            if certificate_hash(certificate) != certificate.get("hash"):
                errors.append("证书 hash 校验失败 (内容被改动)")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"证书 hash 计算失败: {exc}")
    nodes = certificate.get("nodes") or {}
    root_id = certificate.get("root")
    if root_id not in nodes:
        errors.append("证书根节点缺失")
        return {"ok": False, "verified": False, "verdict": None,
                "errors": errors, "nodes_checked": 0}
    goal = problem["goal"]
    prover = _color(goal.get("prover") or "b")
    size = problem["position"]["size"]
    region_points = points_of((problem.get("boundary") or {}).get("region") or [], size)
    from .life_problem import goal_core_points
    core_points = goal_core_points(problem)
    first_moves = problem.get("first_moves")
    first_side = _color(problem.get("first_moves_side") or goal.get("prover") or "b")
    first_set = set(points_of(first_moves, size)) if first_moves else None
    cache = _BensonCache()
    memo = {}
    visited = set()
    checked = [0]

    def move_key(point):
        return "pass" if point is None else vertex_to_human(point, size)

    def parse_key(key):
        if key == "pass":
            return None
        return parse_coord(key, size)

    include_contact = (problem.get("boundary") or {}).get("candidate_mode") \
        == "contact_liberties"

    def enum_legal(state, first_pending):
        moves = legal_moves(state, region_points, core_points,
                            include_contact=include_contact)
        if first_pending and first_set is not None and state.to_move == first_side:
            moves = [item for item in moves if item[0] in first_set]
        return moves

    def outcome_of(state, first_pending):
        return evaluate_terminal(problem, state, cache)

    def check(node_id, state, path_keys, first_pending):
        if node_id not in nodes:
            errors.append(f"引用缺失: 节点 {node_id}")
            return None
        node = nodes[node_id]
        checked[0] += 1
        visited.add(node_id)
        key = state.key()
        if key in path_keys:
            errors.append(f"证书路径出现状态循环 (节点 {node_id})")
            return None
        memo_key = (node_id, key, bool(first_pending))
        if memo_key in memo and memo[memo_key] is not None:
            return memo[memo_key]
        if node.get("state_hash") not in (None, node_state_hash(state)):
            errors.append(f"节点 {node_id} state_hash 与重放局面不一致")
            memo[memo_key] = None
            return None
        outcome, term_kind = outcome_of(state, first_pending)
        node_outcome = node.get("outcome")
        node_bool = None if node_outcome is None else bool(node_outcome)
        if node.get("kind") == "terminal":
            if outcome is None:
                errors.append(f"节点 {node_id} 自报终点但重算不是终点")
            elif node_bool != outcome or node.get("terminal_kind") != term_kind:
                errors.append(f"节点 {node_id} 终点结论与重算不一致")
            memo[memo_key] = outcome
            return outcome
        if outcome is not None:
            errors.append(f"节点 {node_id} 已是终点 ({term_kind}) 却还有子分支")
            memo[memo_key] = None
            return None
        # 非终点: 必须是 or/and 分支节点
        legal = enum_legal(state, first_pending)
        legal_keys = {move_key(p) for p, _c, _cap in legal}
        children = node.get("children") or {}
        is_prover_turn = state.to_move == prover
        expected_kind = "or" if is_prover_turn else "and"
        if node.get("kind") != expected_kind:
            errors.append(f"节点 {node_id} 类型应为 {expected_kind} 是 {node.get('kind')}")
            memo[memo_key] = None
            return None
        for child_key in children:
            if child_key not in legal_keys:
                errors.append(f"节点 {node_id} 的分支 {child_key} 不是合法着法")
        def child_outcomes():
            results = {}
            for mv_key, child_id in sorted(children.items()):
                try:
                    point = parse_key(mv_key)
                except Exception:  # noqa: BLE001
                    errors.append(f"节点 {node_id} 着法 {mv_key} 解析失败")
                    continue
                nxt_first = first_pending and not (
                    first_set is not None and state.to_move == first_side)
                child_state = apply_move(state, point)
                if child_state is None:
                    errors.append(f"节点 {node_id} 着法 {mv_key} 非法 (重放失败)")
                    continue
                results[mv_key] = check(child_id, child_state,
                                        path_keys | {key}, nxt_first)
            return results

        results = child_outcomes()
        if any(v is None for v in results.values()) or len(results) != len(children):
            if not any("节点 %s" % node_id in e for e in errors):
                pass  # 子错误已记录
            memo[memo_key] = None
            return None
        if is_prover_turn:
            # OR
            if node_bool is True:
                if not any(v is True for v in results.values()):
                    errors.append(f"节点 {node_id} 自报证明成功但无成功子分支")
                    memo[memo_key] = None
                    return None
            elif node_bool is False:
                missing = legal_keys - set(children.keys())
                if missing:
                    errors.append(f"节点 {node_id} 自报被反证但漏分支: {sorted(missing)}")
                    memo[memo_key] = None
                    return None
                if not all(v is False for v in results.values()):
                    errors.append(f"节点 {node_id} 自报被反证但有子分支未被反证")
                    memo[memo_key] = None
                    return None
            else:
                errors.append(f"节点 {node_id} 缺 outcome")
                memo[memo_key] = None
                return None
        else:
            # AND
            if node_bool is True:
                missing = legal_keys - set(children.keys())
                if missing:
                    errors.append(f"节点 {node_id} 自报证明成功但漏应手分支: {sorted(missing)}")
                    memo[memo_key] = None
                    return None
                if not all(v is True for v in results.values()):
                    errors.append(f"节点 {node_id} 自报证明成功但有子分支未证明")
                    memo[memo_key] = None
                    return None
            elif node_bool is False:
                if not any(v is False for v in results.values()):
                    errors.append(f"节点 {node_id} 自报被反证但无被反证子分支")
                    memo[memo_key] = None
                    return None
            else:
                errors.append(f"节点 {node_id} 缺 outcome")
                memo[memo_key] = None
                return None
        memo[memo_key] = node_bool
        return node_bool

    root_state0 = root_state(problem)
    first_pending0 = first_set is not None
    root_outcome = check(root_id, root_state0, frozenset(), first_pending0)
    unreachable = set(nodes.keys()) - visited
    if unreachable and not errors:
        errors.append(f"证书含不可达节点: {sorted(unreachable)[:5]}")
    verdict = None
    if root_outcome is True:
        verdict = "proven"
    elif root_outcome is False:
        verdict = "refuted"
    if verdict is not None and certificate.get("query_verdict") != verdict:
        errors.append("证书 query_verdict 与根结论不一致")
        verdict = None
    ok = not errors and verdict is not None
    return {"ok": ok, "verified": ok, "verdict": verdict,
            "errors": errors, "nodes_checked": checked[0]}
