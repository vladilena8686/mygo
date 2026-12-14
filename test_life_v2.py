"""死活判别器 v2 专项验收 (方案 §8.3 的 LD-02 ~ LD-12)。

答案来源: 基本常形预期来自规则推导 (直三死/直四活/两眼活/一口气死),
不是旧求解器输出; A/B 标签来自用户 (LD-01, 见 PairABTests)。
"""

import copy
import json
import unittest
from pathlib import Path

from llmboard import life
from llmboard.game import BLACK, Board, WHITE, parse_coord, vertex_to_human
from llmboard.life_problem import make_problem
from llmboard.life_proof import verify_certificate
from llmboard.life_rules import (RulesState, apply_move, board_hash,
                                 relevant_candidate_points)
from llmboard.life_search import search_problem
from test_life import FLOWER, RHOMBUS, STRAIGHT_THREE, filled


def straight_four_board(size=9):
    """方案 §1.2 直四探针: 内部 C5-F5 空, B4:G6 边框黑, 外侧正交白。"""
    board = Board(size)
    interior = {parse_coord(c, size) for c in ["C5", "D5", "E5", "F5"]}
    blacks = set()
    for y in range(size - 6, size - 3):
        for x in range(1, size - 2):
            if (x, y) not in interior:
                blacks.add((x, y))
                board.place(BLACK, x, y)
    whites = set()
    for x, y in blacks:
        for qx, qy in board.neighbors(x, y):
            if board.grid[qy][qx] == 0 and (qx, qy) not in interior:
                whites.add((qx, qy))
    for point in whites:
        board.place(WHITE, *point)
    return board


def two_groups_board():
    """19 路上两块独立黑块: 菱形 (一口气) 在左下, 花形 (两真眼) 在右上以外的
    空区 —— 用 filled() 的摆子口径在 19 路各摆一份, 中间留白隔离。"""
    board = Board(19)

    def place_shape(coords, eyes):
        black_set = {parse_coord(c, 19) for c in coords}
        for point in black_set:
            board.place(BLACK, *point)
        eye_set = {parse_coord(c, 19) for c in eyes}
        whites = set()
        for x, y in black_set:
            for qx, qy in board.neighbors(x, y):
                if (qx, qy) not in black_set and (qx, qy) not in eye_set \
                        and board.grid[qy][qx] == 0:
                    whites.add((qx, qy))
        for point in whites:
            board.place(WHITE, *point)

    # 菱形平移到 J10 附近 (A1->J10 等整体 +9 列 +9 行): 用相对坐标重摆
    def shift(coords, dx, dy):
        out = []
        for c in coords:
            x, y = parse_coord(c, 9)
            out.append(vertex_to_human((x + dx, y + dy), 19)
                       if False else (x + dx, y + dy))
        return out

    # 菱形: 在 19 路上用 (x+8, y+8) 平移 9 路 A1..C3 形状
    rhombus_pts = shift(RHOMBUS, 8, 8)
    for point in rhombus_pts:
        board.place(BLACK, *point)
    eye_pts = {vertex_to_human(p, 19) for p in [(9, 9)]}
    whites = set()
    for x, y in rhombus_pts:
        for qx, qy in board.neighbors(x, y):
            if board.grid[qy][qx] == 0 and (qx, qy) != (9, 9):
                whites.add((qx, qy))
    for point in whites:
        board.place(WHITE, *point)
    # 花形平移: FLOWER 在 9 路的点 + (10, 2) 到 19 路右下区, 眼 D4/F4 对应平移两点
    flower_pts = shift(FLOWER, 10, 0)
    flower_eyes = [(13, 5), (15, 5)]
    for point in flower_pts:
        board.place(BLACK, *point)
    whites = set()
    for x, y in flower_pts:
        for qx, qy in board.neighbors(x, y):
            if board.grid[qy][qx] == 0 and (qx, qy) not in flower_eyes:
                whites.add((qx, qy))
    for point in whites:
        board.place(WHITE, *point)
    return board, rhombus_pts, flower_pts


class BasicShapeTests(unittest.TestCase):
    """LD-02/LD-03/LD-11。"""

    def test_straight_four_is_alive_and_variation_does_not_kill_target(self):
        board = straight_four_board()
        outcome = life.solve(board, "F4", "w")
        self.assertEqual(outcome["query_verdict"], "refuted")
        self.assertEqual(outcome["result"], "alive")
        self.assertEqual(outcome["position_status"], "alive")
        self.assertTrue(outcome["certificate"]["verified"])
        # LD-11: alive 的显示线重放后目标黑子必须都还在 (旧缺陷是整块被提)
        moves = [item["coord"] for item in outcome["variation"]]
        replay = life.replay(board, moves, first_color="w")
        self.assertTrue(replay["ok"], replay)
        target_stones, _ = board.chain(*parse_coord("F4", 9))
        final_grid = replay["final"]["grid"]
        for x, y in target_stones:
            self.assertEqual(final_grid[y][x], "X",
                             f"目标子 {(x, y)} 在 alive 显示线里被提掉")

    def test_straight_four_split_eye_uses_current_chain(self):
        # LD-03: 防守新落 D5 连接后, 当前完整棋块有 Benson 两眼;
        # 旧实现用初始子集数成 0 眼。
        board = straight_four_board()
        board.play(BLACK, *parse_coord("D5", 9))
        report = life.eye_report(board, "F4")
        self.assertTrue(report["pass_alive"])
        self.assertTrue(report["alive_by_eyes"])

    def test_straight_three_dead_and_edge_two_eyes_alive(self):
        board = filled(STRAIGHT_THREE, ["B3", "C3", "D3"])
        self.assertEqual(life.solve(board, "C4", "w")["result"], "dead")
        edge_blacks = ["A4", "C4", "E4", "B5", "D5", "B3", "D3",
                       "A5", "C5", "E5", "A3", "C3", "E3"]
        edge = filled(edge_blacks, ["B4", "D4"])
        outcome = life.solve(edge, "C4", "w")
        self.assertEqual(outcome["result"], "alive")
        self.assertTrue(outcome["certificate"]["verified"])

    def test_corner_perturbation_changes_benson(self):
        # LD-05 的角部微扰单测: 少一块围子 -> 不再 pass-alive
        blacks = ["A4", "C4", "E4", "B5", "D5", "B3", "D3",
                  "A5", "C5", "E5", "A3", "C3", "E3"]
        intact = filled(blacks, ["B4", "D4"])
        self.assertTrue(life.eye_report(intact, "C4")["pass_alive"])
        # 少掉两眼之间的 C4: 两眼与该点 (白子) 连成一个区域, 只剩一个 vital 区域
        broken = filled([c for c in blacks if c != "C4"], ["B4", "D4"])
        self.assertFalse(life.eye_report(broken, "C4")["pass_alive"])


class BensonWindowTests(unittest.TestCase):
    def test_window_matches_full_board(self):
        from llmboard.life_rules import BensonResult, safe_window
        boards = [
            filled(RHOMBUS, ["B2"]),
            filled(FLOWER, ["D4", "F4"]),
            filled(STRAIGHT_THREE, ["B3", "C3", "D3"]),
            straight_four_board(),
        ]
        for board in boards:
            for color in (BLACK, WHITE):
                full = BensonResult(board, color).alive_points
                windowed = BensonResult(
                    board, color, window=safe_window(board, color)).alive_points
                self.assertEqual(full, windowed)


class SymmetryTests(unittest.TestCase):
    def _transformed(self, board, fn):
        size = board.size
        out = Board(size)
        for y in range(size):
            for x in range(size):
                value = board.grid[y][x]
                if value:
                    nx, ny = fn(x, y, size)
                    out.place(value, nx, ny)
        out.ko = board.ko
        return out

    def test_rotation_and_mirror_and_color_swap_preserve_dead(self):
        board = filled(STRAIGHT_THREE, ["B3", "C3", "D3"])
        rotated = self._transformed(board, lambda x, y, s: (s - 1 - y, x))
        # 旋转后目标点 C4 -> (y=5 -> x'=3) C?... 用链上任一原黑点变换后坐标
        tx, ty = parse_coord("C4", 9)
        target = vertex_to_human((9 - 1 - ty, tx), 9)
        self.assertEqual(life.solve(rotated, target, "w")["result"], "dead")
        mirrored = self._transformed(board, lambda x, y, s: (s - 1 - x, y))
        mtarget = vertex_to_human((9 - 1 - tx, ty), 9)
        self.assertEqual(life.solve(mirrored, mtarget, "w")["result"], "dead")
        swapped = self._transformed(
            board, lambda x, y, s: (x, y))
        for y in range(9):
            for x in range(9):
                if swapped.grid[y][x]:
                    swapped.grid[y][x] = WHITE if swapped.grid[y][x] == BLACK else BLACK
        self.assertEqual(life.solve(swapped, "C4", "b")["result"], "dead")


class MultiTargetTests(unittest.TestCase):
    """LD-04: 多块目标/弃子政策不退化。"""

    def test_capture_both_groups_and_sacrifice_policy(self):
        board, rhombus_pts, flower_pts = two_groups_board()
        rhombus_coords = [vertex_to_human(p, 19) for p in rhombus_pts]
        flower_coords = [vertex_to_human(p, 19) for p in flower_pts]
        # 两块都提净: 菱形一口气可提; 花形两眼不可提 -> 整体净提不成立,
        # 但搜索须能完整定值 (refuted 且证书通过), 不能任选一块冒充净提。
        problem = make_problem(
            board, to_move="w", goal_kind="force_clean_capture", prover="w",
            capture_targets=rhombus_coords + flower_coords)
        outcome = search_problem(problem)
        self.assertEqual(outcome["query_verdict"], "refuted")
        self.assertTrue(outcome["certificate"]["verified"])
        # 稳定活: 必须存活=花形, 允许弃子=菱形 -> 花形 Benson 根终点 proven
        problem2 = make_problem(
            board, to_move="w", goal_kind="force_stable_life", prover="b",
            required_survivors=flower_coords,
            allowed_sacrifice=rhombus_coords)
        outcome2 = search_problem(problem2)
        self.assertEqual(outcome2["query_verdict"], "proven")
        self.assertEqual(outcome2["position_status"], "alive")
        # 反过来要求菱形必须存活 (一口气) -> 不能稳定活
        problem3 = make_problem(
            board, to_move="w", goal_kind="force_stable_life", prover="b",
            required_survivors=rhombus_coords,
            allowed_sacrifice=[])
        outcome3 = search_problem(problem3)
        self.assertEqual(outcome3["query_verdict"], "refuted")


class RulesStateTests(unittest.TestCase):
    """LD-06/LD-07 的规则层单测。"""

    def test_captured_point_becomes_candidate_again(self):
        board = straight_four_board()
        state = RulesState(board.clone(), WHITE,
                           tracked_points=[parse_coord("F4", 9)])
        child = apply_move(state, parse_coord("C5", 9))
        self.assertIsNotNone(child)
        grandchild = apply_move(child, parse_coord("D5", 9))
        self.assertIsNotNone(grandchild)
        # D5 落子提掉 C5 白子; C5 空点重新成为白方候选 (回提点不因初始区域丢失)
        candidates = relevant_candidate_points(
            grandchild.board,
            [parse_coord(c, 9) for c in
             ["C5", "D5", "E5", "F5", "B4", "C4", "E4", "F4", "G4"]],
            [parse_coord("F4", 9)])
        self.assertIn(parse_coord("C5", 9), candidates)

    def test_pass_and_simple_ko_and_superko_history(self):
        board = Board(9)
        board.place(BLACK, 4, 4)
        passed = apply_move(RulesState(board.clone(), WHITE), None)
        self.assertIsNotNone(passed)
        self.assertEqual(passed.passes, 1)
        # 简单劫点禁着
        ko_board = Board(9)
        ko_board.place(BLACK, 4, 4)
        ko_board.ko = (3, 4)
        state = RulesState(ko_board.clone(), WHITE)
        self.assertIsNone(apply_move(state, (3, 4)))
        # positional: 历史里已有落子后局面 -> 同一落子被超级劫拒绝;
        # simple 规则下同样的历史不拒绝 (规则差异显式)
        base = Board(9)
        base.place(BLACK, 4, 4)
        probe = apply_move(RulesState(base.clone(), WHITE), (5, 4))
        self.assertIsNotNone(probe)
        future_hash = board_hash(probe.board, None)
        pos_state = RulesState(base.clone(), WHITE, ko_rule="positional",
                               history_hashes=[future_hash])
        self.assertIsNone(apply_move(pos_state, (5, 4)))
        simple_state = RulesState(base.clone(), WHITE, ko_rule="simple",
                                  history_hashes=[future_hash])
        self.assertIsNotNone(apply_move(simple_state, (5, 4)))
        # 历史不同的同棋面状态键不同 (置换表不错误合并)
        self.assertNotEqual(pos_state.key(),
                            RulesState(base.clone(), WHITE,
                                       ko_rule="positional").key())

    def test_search_cycle_path_is_unknown_not_failure(self):
        from llmboard.life_search import _Search
        from llmboard.life_proof import root_state
        board = filled(STRAIGHT_THREE, ["B3", "C3", "D3"])
        problem = make_problem(board, to_move="w",
                               goal_kind="force_clean_capture", prover="w",
                               capture_targets=[vertex_to_human(p, 9) for p in
                                                board.chain(*parse_coord("C4", 9))[0]])
        engine = _Search(problem)
        root = root_state(problem)
        outcome, node_id = engine.dfs(root, frozenset([root.key()]), False, 0)
        self.assertIsNone(outcome)
        self.assertIsNone(node_id)
        self.assertTrue(engine.cycle_seen)


class BudgetAndDegradationTests(unittest.TestCase):
    """LD-07 预算 / LD-08 未支持降级 / LD-09 unknown 不当失败。"""

    def test_budget_exhaustion_is_unknown_without_certificate(self):
        board = filled(STRAIGHT_THREE, ["B3", "C3", "D3"])
        outcome = life.solve(board, "C4", "w", max_nodes=3)
        self.assertEqual(outcome["result"], "unknown")
        self.assertEqual(outcome["query_verdict"], "unknown")
        self.assertIsNone(outcome["certificate"])
        self.assertEqual(outcome["reason_code"], "budget_exhausted")

    def test_unsupported_seki_like_shape_never_claims_stable_proof(self):
        # 双方共两口气的对杀/双活形状首版不支持判定: 小预算只是定性探针,
        # 断言只锁"不授予证明", 不把 unknown 冒充某一方结论。
        board = Board(9)
        for coord in ["B2", "C2", "B3", "C3"]:
            board.place(BLACK, *parse_coord(coord, 9))
        for coord in ["E2", "F2", "E3", "F3"]:
            board.place(WHITE, *parse_coord(coord, 9))
        outcome = life.solve(board, "B2", "w", max_nodes=50)
        self.assertNotEqual(outcome["query_verdict"], "proven")
        self.assertEqual(outcome["result"], "unknown")


class CertificateTamperTests(unittest.TestCase):
    """LD-10: 删分支/改着法/改行棋方/改目标都必须被独立核验拒绝。"""

    def _straight3_outcome(self):
        board = filled(STRAIGHT_THREE, ["B3", "C3", "D3"])
        return life.solve(board, "C4", "w")

    def test_delete_required_reply_rejected(self):
        outcome = self._straight3_outcome()
        cert = copy.deepcopy(outcome["certificate_full"])
        problem = outcome["problem"]
        self.assertTrue(verify_certificate(problem, cert)["ok"])
        # 删掉根 AND 子树的某个必要应手分支
        root = cert["nodes"][cert["root"]]
        first_child = sorted((root.get("children") or {}).values())[0]
        child_node = cert["nodes"][first_child]
        if child_node.get("children"):
            child_node["children"].pop(sorted(child_node["children"])[0])
        self.assertFalse(verify_certificate(problem, cert)["ok"])

    def test_change_move_and_hash_and_side_rejected(self):
        outcome = self._straight3_outcome()
        cert = copy.deepcopy(outcome["certificate_full"])
        problem = outcome["problem"]
        # 改证书里的一个关键着法键
        tampered = copy.deepcopy(cert)
        tampered["nodes"][tampered["root"]]["children"] = {
            "A1": sorted(tampered["nodes"][tampered["root"]]["children"].values())[0]}
        self.assertFalse(verify_certificate(problem, tampered)["ok"])
        # 篡改后不重算 hash
        tampered2 = copy.deepcopy(cert)
        tampered2["query_verdict"] = "refuted"
        self.assertFalse(verify_certificate(problem, tampered2)["ok"])
        # 改题面行棋方 -> problem_hash 不符
        other_problem = copy.deepcopy(problem)
        other_problem["to_move"] = "b"
        self.assertFalse(verify_certificate(other_problem, cert)["ok"])
        # 改目标 -> problem_hash 不符 (借用另一题证书)
        board = filled(RHOMBUS, ["B2"])
        other = life.solve(board, "A2", "w")
        self.assertFalse(
            verify_certificate(problem, other["certificate_full"])["ok"])


class PairABTests(unittest.TestCase):
    """LD-01: 用户 A/B 对照组。正式 SGF 由题主提供 (方案 §2.3);
    在此之前本用例诚实 skip 并记录尝试语义, 不硬编码坐标答案。"""

    def test_pair_ab_distinguished_by_generic_solver(self):
        fixture = Path("tests/fixtures/life/pair-ab.json")
        data = json.loads(fixture.read_text(encoding="utf-8"))
        if not data.get("sgf_a") or not data.get("sgf_b"):
            self.skipTest(
                "LD-01 pending owner full SGF: conditions_status=%s "
                "(attempted semantics recorded in fixture do not match labels)"
                % data.get("conditions_status"))
        from llmboard.life_problem import from_sgf
        white = data["source"]["white_common"]
        pa = from_sgf(data["sgf_a"], to_move=data.get("to_move_a") or "b",
                      goal_kind="force_stable_life", prover="w",
                      required_survivors=white)
        pb = from_sgf(data["sgf_b"], to_move=data.get("to_move_b") or "b",
                      goal_kind="force_clean_capture", prover="b",
                      capture_targets=white,
                      budget={"max_nodes": 5000000, "max_seconds": 60.0,
                              "max_depth": None})
        ra = search_problem(pa)
        rb = search_problem(pb)
        self.assertEqual(ra["query_verdict"], "proven", ra)
        self.assertEqual(rb["query_verdict"], "proven", rb)
        self.assertTrue(ra["certificate"]["verified"])
        self.assertTrue(rb["certificate"]["verified"])


class _StubEngine:
    """确定性假引擎: ownership 全填固定值, 记录收到的摆子与盘大小。"""

    def __init__(self, own_value):
        self.own_value = own_value
        self.calls = []

    def analyze(self, moves=None, **kw):
        size = kw.get("size") or 19
        self.calls.append(kw)
        return {"ok": True, "ownership": [self.own_value] * (size * size),
                "root": {"winrate": 0.5, "score_lead": 0.0},
                "moves": [], "visits": kw.get("visits") or 0,
                "engine": "stub"}


class CombinedSolverTests(unittest.TestCase):
    def test_exact_proof_wins_and_probe_not_needed(self):
        board = filled(STRAIGHT_THREE, ["B3", "C3", "D3"])
        stub = _StubEngine(-0.9)
        result = life.solve_with_cross_check(board, "C4", "w", probe_engine=stub)
        self.assertEqual(result["usable_verdict"], "dead_proven")
        self.assertEqual(result["evidence_level"], "proven")
        self.assertIsNone(result["cross_check"])
        self.assertEqual(stub.calls, [])

    def test_unknown_stays_unproven_with_engine_suggestion(self):
        board = filled(RHOMBUS, ["B2"])
        stub = _StubEngine(-0.9)  # 白 ownership: 黑目标点被白占 -> 引擎提示死
        result = life.solve_with_cross_check(board, "A2", "w", max_nodes=1,
                                             probe_engine=stub)
        self.assertEqual(result["result"], "unknown")
        self.assertEqual(result["usable_verdict"], "engine_suggests_dead_unproven")
        self.assertEqual(result["evidence_level"], "engine_reviewed")
        self.assertTrue(result["cross_check"]["ok"])

    def test_probe_position_crop_window(self):
        from llmboard.game import Board as _Board
        from llmboard.life_probe import crop_window, probe_position
        board = _Board(19)
        for coord in ["O18", "P18", "Q19"]:
            from llmboard.game import WHITE as _W
            board.place(_W, *parse_coord(coord, 19))
        x0, y0, side = crop_window(19, [(13, 1), (15, 0)], margin=3)
        self.assertEqual(side, 9)  # bbox 3x2 + 2*3 = 9
        stub = _StubEngine(-0.8)
        result = probe_position(board, [(13, 1), (15, 0)], engine=stub)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["criterion"], "white_alive_like")
        self.assertEqual(stub.calls[0]["size"], side)


class KatagoProbeTests(unittest.TestCase):
    """小棋盘 KataGo 交叉核验 (engine_reviewed, 非证明): 13 路裁剪下
    A/B 的目标白子 ownership 应分别落在白/黑一侧。引擎不可用则跳过。"""

    def test_small_board_ownership_distinguishes_ab(self):
        from llmboard.life_probe import engine_available, small_board_probe
        if not engine_available():
            self.skipTest("KataGo engine not available")
        whites = ["O18", "P18", "Q19", "Q17", "R17", "S17", "S16"]
        blacks = ["O19", "N18", "N17", "O17", "P17", "Q16", "R16", "S15", "R14"]
        ra = small_board_probe(whites, blacks, size=13, turn="b", visits=800)
        rb = small_board_probe(whites, blacks + ["N19"], size=13, turn="b",
                               visits=800)
        self.assertTrue(ra["ok"], ra)
        self.assertTrue(rb["ok"], rb)
        self.assertLess(ra["target_ownership_mean"], -0.5, ra)
        self.assertGreater(rb["target_ownership_mean"], 0.0, rb)
        self.assertEqual(ra["criterion"], "white_alive_like")
        self.assertEqual(rb["criterion"], "white_dead_like")


if __name__ == "__main__":
    unittest.main()
