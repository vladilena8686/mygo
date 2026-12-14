"""基础死活确定性判定 (life) 的测试: 眼形、有限搜索与重放。"""

import unittest

from llmboard import life
from llmboard.course_author import material_from_intent
from llmboard.game import BLACK, WHITE, Board, parse_coord

# 与 skills/life-and-death-course-authoring/cases.json 一致的四个形状。


def filled(blacks, eyes, size=9):
    """黑棋块 + 白子填满正交邻居 (眼位除外), 与 material_from_intent 同构。"""
    board = Board(size)
    black_set = set()
    for coord in blacks:
        vertex = parse_coord(coord, size)
        board.place(BLACK, *vertex)
        black_set.add(vertex)
    eye_set = {parse_coord(coord, size) for coord in eyes}
    whites = set()
    for x, y in black_set:
        for nx, ny in board.neighbors(x, y):
            if (nx, ny) not in black_set and (nx, ny) not in eye_set:
                whites.add((nx, ny))
    for vertex in whites:
        board.place(WHITE, *vertex)
    return board


RHOMBUS = ["A1", "B1", "C1", "A2", "C2", "A3", "B3", "C3"]
FLOWER = ["C4", "E4", "G4", "D5", "F5", "D3", "F3", "C5", "E5", "G5", "C3", "E3", "G3"]
STRAIGHT_THREE = ["A3", "E3", "B4", "D4", "B2", "D2", "A4", "C4", "E4", "A2", "C2", "E2"]
FALSE_EYE = ["C5", "E5", "D6", "D4", "C6", "E6", "C4"]


class EyeShapeTests(unittest.TestCase):
    def test_rhombus_has_one_true_eye(self):
        report = life.eye_report(filled(RHOMBUS, ["B2"]), "A2")
        self.assertEqual([item["coords"] for item in report["eyes"]], [["B2"]])
        self.assertEqual(report["eyes"][0]["kind"], "true")
        self.assertEqual(report["true_eyes"], 1)
        self.assertEqual(report["liberty_count"], 1)
        self.assertFalse(report["alive_by_eyes"])

    def test_open_board_outside_is_not_an_eye_space(self):
        # 裸盘上外侧大片空地不能被误报成眼位空间。
        board = Board(9)
        for coord in RHOMBUS:
            board.place(BLACK, *parse_coord(coord, 9))
        report = life.eye_report(board, "A2")
        self.assertEqual([item["coords"] for item in report["eyes"]], [["B2"]])

    def test_flower_has_two_independent_true_eyes(self):
        report = life.eye_report(filled(FLOWER, ["D4", "F4"]), "E4")
        self.assertEqual(report["true_eyes"], 2)
        self.assertEqual(report["false_eyes"], 0)
        self.assertTrue(report["alive_by_eyes"])

    def test_edge_group_is_not_declared_alive_by_eyes(self):
        # v2: Benson 对贴边棋块同样成立 (旧启发式排除贴边只是保守描述);
        # alive_by_eyes 现为严格判定, 旧启发式保留在 legacy_alive_by_eyes。
        blacks = ["A4", "C4", "E4", "B5", "D5", "B3", "D3",
                  "A5", "C5", "E5", "A3", "C3", "E3"]
        report = life.eye_report(filled(blacks, ["B4", "D4"]), "C4")
        self.assertEqual(report["true_eyes"], 2)
        self.assertTrue(report["alive_by_eyes"])
        self.assertTrue(report["pass_alive"])
        self.assertTrue(report["certified"])
        self.assertFalse(report["legacy_alive_by_eyes"])

    def test_straight_three_is_one_eye_space(self):
        report = life.eye_report(filled(STRAIGHT_THREE, ["B3", "C3", "D3"]), "C4")
        self.assertEqual(len(report["eyes"]), 1)
        self.assertEqual(report["eyes"][0]["size"], 3)
        self.assertEqual(report["true_eyes"], 1)

    def test_false_eye_by_white_diagonal(self):
        # 眼点 D5 的斜角 E4 被白围子填上 -> 假眼。
        report = life.eye_report(filled(FALSE_EYE, ["D5"]), "D6")
        self.assertEqual([item["coords"] for item in report["eyes"]], [["D5"]])
        self.assertEqual(report["eyes"][0]["kind"], "false")
        self.assertEqual(report["true_eyes"], 0)
        self.assertEqual(report["false_eyes"], 1)

    def test_eye_report_on_empty_point_is_none(self):
        self.assertIsNone(life.eye_report(filled(RHOMBUS, ["B2"]), "B2"))


class SolveTests(unittest.TestCase):
    def test_rhombus_is_dead_in_one_move(self):
        outcome = life.solve(filled(RHOMBUS, ["B2"]), "A2", "w")
        self.assertEqual(outcome["result"], "dead")
        self.assertEqual(outcome["variation"], [{"side": "w", "coord": "B2"}])
        self.assertEqual(outcome["line"], outcome["variation"])

    def test_flower_is_alive(self):
        outcome = life.solve(filled(FLOWER, ["D4", "F4"]), "E4", "w")
        self.assertEqual(outcome["result"], "alive")

    def test_straight_three_is_dead_with_defender_moves_in_variation(self):
        outcome = life.solve(filled(STRAIGHT_THREE, ["B3", "C3", "D3"]), "C4", "w")
        self.assertEqual(outcome["result"], "dead")
        self.assertTrue(any(item["side"] == "b" for item in outcome["variation"]))
        self.assertTrue(all(item["side"] == "w" for item in outcome["line"]))
        # v2: 规则显式声明 (缺省 simple 与缺失历史降级同记录), 防守可 pass
        self.assertEqual(outcome["conditions"]["rules"], "simple-ko")
        self.assertEqual(outcome["conditions"]["ko_rule"], "simple")
        self.assertTrue(outcome["conditions"]["defender_may_pass"])
        self.assertEqual(outcome["query_verdict"], "proven")
        self.assertTrue(outcome["certificate"]["verified"])

    def test_first_moves_restrict_the_attackers_opening(self):
        board = filled(STRAIGHT_THREE, ["B3", "C3", "D3"])
        outcome = life.solve(board, "C4", "w", first_moves=["C3"])
        self.assertEqual(outcome["result"], "dead")
        self.assertEqual(outcome["variation"][0], {"side": "w", "coord": "C3"})
        self.assertEqual(outcome["conditions"]["first_moves"], ["C3"])

    def test_false_eye_is_dead(self):
        outcome = life.solve(filled(FALSE_EYE, ["D5"]), "D6", "w")
        self.assertEqual(outcome["result"], "dead")
        self.assertEqual(outcome["variation"][0], {"side": "w", "coord": "D5"})

    def test_tiny_budget_is_unknown_not_a_proof(self):
        outcome = life.solve(filled(STRAIGHT_THREE, ["B3", "C3", "D3"]), "C4", "w",
                             max_nodes=5)
        self.assertEqual(outcome["result"], "unknown")

    def test_target_must_be_on_a_stone(self):
        outcome = life.solve(filled(RHOMBUS, ["B2"]), "B2", "w")
        self.assertEqual(outcome["result"], "unknown")
        self.assertIn("没有棋子", outcome["error"])

    def test_attacker_cannot_be_the_defenders_colour(self):
        outcome = life.solve(filled(RHOMBUS, ["B2"]), "A2", "b")
        self.assertEqual(outcome["result"], "unknown")
        self.assertIn("不能攻自己的棋", outcome["error"])


class ReplayTests(unittest.TestCase):
    def test_replay_rhombus_capture(self):
        result = life.replay(filled(RHOMBUS, ["B2"]), ["B2"], first_color="w")
        self.assertTrue(result["ok"])
        self.assertEqual(result["captured"], 8)

    def test_replay_search_variation(self):
        board = filled(STRAIGHT_THREE, ["B3", "C3", "D3"])
        outcome = life.solve(board, "C4", "w", first_moves=["C3"])
        moves = [item["coord"] for item in outcome["variation"]]
        result = life.replay(board, moves, first_color="w")
        self.assertTrue(result["ok"], result)
        self.assertGreaterEqual(result["captured"], 1)

    def test_replay_illegal_move_fails(self):
        result = life.replay(filled(RHOMBUS, ["B2"]), ["A1"], first_color="w")
        self.assertFalse(result["ok"])


class IntentShapeTests(unittest.TestCase):
    """技能用例里的 intent 摆法必须给出与声明一致的眼形与结论。"""

    CASES = [
        ({"color": "b", "group": RHOMBUS, "liberties": ["B2"], "turn": "w"},
         "A2", "w", "dead", [("B2", "true")]),
        ({"color": "b", "group": FLOWER, "liberties": ["D4", "F4"], "turn": "w"},
         "E4", "w", "alive", [("D4", "true"), ("F4", "true")]),
        ({"color": "b", "group": STRAIGHT_THREE, "liberties": ["B3", "C3", "D3"], "turn": "w"},
         "C4", "w", "dead", [("B3", "true")]),
        ({"color": "b", "group": FALSE_EYE, "liberties": ["D5"], "turn": "w"},
         "D6", "w", "dead", [("D5", "false")]),
    ]

    def test_intent_shapes(self):
        for intent, target, attacker, result, eyes in self.CASES:
            with self.subTest(target=target):
                intent = {"size": 9, **intent}
                board = life.board_from_sgf(material_from_intent(intent))
                self.assertIsNotNone(board)
                report = life.eye_report(board, target)
                got = [(item["coords"][0], item["kind"]) for item in report["eyes"]
                       if item["size"] == 1 or target == "C4"]
                for coord, kind in eyes:
                    self.assertIn((coord, kind), got)
                self.assertEqual(life.solve(board, target, attacker)["result"], result)


if __name__ == "__main__":
    unittest.main()
