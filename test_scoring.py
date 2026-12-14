"""终局点目模块 (llmboard.scoring) 的纯计算测试。"""

import unittest

from llmboard.game import BLACK, EMPTY, WHITE
from llmboard.scoring import count, dead_from_ownership, is_territory_rules, normalize_dead, ownership_uncertain


def board(size, stones=()):
    grid = [[EMPTY] * size for _ in range(size)]
    for x, y, color in stones:
        grid[y][x] = color
    return grid


def wall(size, x, color):
    return [(x, y, color) for y in range(size)]


class CountingTests(unittest.TestCase):
    def setUp(self):
        # 5 路: 黑占第 2 列, 白占第 4 列; 两侧各 5 点属地, 中间 5 点为单官。
        self.grid = board(5, wall(5, 1, BLACK) + wall(5, 3, WHITE))

    def test_area_scoring_counts_stones_and_territory(self):
        result = count(self.grid, komi=0)
        self.assertEqual(result["rules"], "area")
        self.assertEqual((result["black"]["stones"], result["black"]["territory"], result["black"]["total"]), (5, 5, 10))
        self.assertEqual((result["white"]["stones"], result["white"]["territory"], result["white"]["total"]), (5, 5, 10))
        self.assertEqual(result["dame"], 5)
        self.assertEqual(result["result"], "0")
        self.assertEqual(result["score"], 0)
        self.assertEqual([result["owner"][y][0] for y in range(5)], [BLACK] * 5)
        self.assertEqual([result["owner"][y][4] for y in range(5)], [WHITE] * 5)
        self.assertEqual([result["owner"][y][2] for y in range(5)], [EMPTY] * 5)

    def test_komi_decides_an_otherwise_even_position(self):
        result = count(self.grid, komi=6.5)
        self.assertEqual(result["result"], "W+6.5")
        self.assertAlmostEqual(result["score"], -6.5)

    def test_dead_stone_returns_its_point_to_the_surrounding_territory(self):
        grid = board(5, wall(5, 1, BLACK) + wall(5, 3, WHITE) + [(0, 0, WHITE)])
        self.assertEqual(count(grid, komi=0)["dame"], 9)
        result = count(grid, komi=0, dead=["A5"])
        self.assertEqual(result["dead"], ["A5"])
        self.assertEqual(result["black"]["territory"], 5)
        self.assertEqual(result["white"]["prisoners"], 0)
        self.assertEqual(result["black"]["prisoners"], 1)
        self.assertEqual(result["result"], "0")

    def test_territory_rules_add_prisoners_instead_of_stones(self):
        grid = board(5, wall(5, 1, BLACK) + wall(5, 3, WHITE) + [(0, 0, WHITE)])
        result = count(grid, komi=0, rules="japanese", dead=["A5"], captures={"black": 2, "white": 0})
        self.assertEqual(result["rules"], "territory")
        self.assertEqual(result["black"]["total"], 8)
        self.assertEqual(result["white"]["total"], 5)
        self.assertEqual(result["result"], "B+3")

    def test_dead_accepts_sgf_coordinates(self):
        grid = board(5, wall(5, 1, BLACK) + [(0, 0, WHITE)])
        self.assertEqual(count(grid, komi=0, dead=["aa"])["dead"], ["A5"])

    def test_dead_must_point_at_a_stone(self):
        with self.assertRaises(ValueError):
            count(self.grid, komi=0, dead=["A5"])
        with self.assertRaises(ValueError):
            count(self.grid, komi=0, dead=["Z9"])

    def test_rules_detection(self):
        self.assertTrue(is_territory_rules("Japanese"))
        self.assertTrue(is_territory_rules("韩国"))
        self.assertFalse(is_territory_rules("chinese"))
        self.assertFalse(is_territory_rules(""))

    def test_normalize_dead_sorts_points(self):
        grid = board(5, [(0, 0, BLACK), (4, 4, WHITE)])
        self.assertEqual(normalize_dead(grid, ["E1", "A5"]), [(0, 0), (4, 4)])


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.grid = board(5, [(0, 0, BLACK), (4, 4, WHITE)])

    def ownership(self, **points):
        values = [0.0] * 25
        for name, value in points.items():
            x, y = (int(part) for part in name.split("_"))
            values[y * 5 + x] = value
        return values

    def test_stones_owned_by_the_opponent_are_dead(self):
        dead = dead_from_ownership(self.grid, self.ownership(**{"0_0": -0.9, "4_4": 0.9}))
        self.assertEqual(dead, ["A5", "E1"])

    def test_uncertain_points_stay_alive(self):
        dead = dead_from_ownership(self.grid, self.ownership(**{"0_0": -0.2, "4_4": 0.2}))
        self.assertEqual(dead, [])

    def test_own_side_ownership_keeps_stones_alive(self):
        dead = dead_from_ownership(self.grid, self.ownership(**{"0_0": 0.9, "4_4": -0.9}))
        self.assertEqual(dead, [])

    def test_mismatched_ownership_is_ignored(self):
        self.assertEqual(dead_from_ownership(self.grid, [0.0] * 9), [])

    def test_uncertain_points_split_into_empty_and_stones(self):
        values = [0.95] * 25
        values[4 * 5 + 4] = 0.1   # 白子在黑方地里: 死活未定
        values[2 * 5 + 2] = 0.5   # 空点归属未定
        values[1 * 5 + 1] = -0.3  # 空点归属未定
        empty_points, stone_points = ownership_uncertain(self.grid, values)
        self.assertEqual(stone_points, [(4, 4)])
        self.assertEqual(sorted(empty_points), [(1, 1), (2, 2)])

    def test_uncertain_ignores_confident_ownership(self):
        values = [0.95] * 25
        self.assertEqual(ownership_uncertain(self.grid, values), ([], []))

    def test_uncertain_requires_matching_board_size(self):
        self.assertEqual(ownership_uncertain(self.grid, [0.0] * 9), ([], []))


if __name__ == "__main__":
    unittest.main()
