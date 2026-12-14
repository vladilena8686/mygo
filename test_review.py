"""整盘复盘评级 (llmboard.review) 的单元测试：不启动真实引擎。

评级口径来自用户约定:
- perfect 命中一选 (胜率最高)，不再要求神经网络权重
- great   胜率波动 < 2% 且前三选 且 目差波动 < 1.5
- good    胜率波动 < 3% 且 目差波动 < 3
- 前十选之外用落子后局面的胜率重新与落子前候选排序
"""

import unittest

from llmboard.game import Game
from llmboard.review import (DEFAULT_THRESHOLDS, GRADES, analyze_game,
                             normalize_thresholds, review)


def turn(candidates, root_winrate=0.5, root_lead=0.0, number=0):
    """candidates: [(move, 黑方视角胜率, 黑方视角目差, order, prior)]"""
    return {
        "turn_number": number,
        "root": {"winrate": root_winrate, "score_lead": root_lead, "visits": 200},
        "moves": [{"move": m, "winrate": wr, "score_lead": lead, "visits": 10,
                   "order": order, "prior": prior, "pv": []}
                  for m, wr, lead, order, prior in candidates],
    }


def move(n, color, coord):
    return {"n": n, "color": color, "coord": coord}


class ThresholdTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(normalize_thresholds(), DEFAULT_THRESHOLDS)

    def test_override_casts_types(self):
        limits = normalize_thresholds({"top_k": "5", "great_winrate": "0.05"})
        self.assertEqual(limits["top_k"], 5)
        self.assertIsInstance(limits["top_k"], int)
        self.assertEqual(limits["great_winrate"], 0.05)
        self.assertEqual(limits["great_score"], DEFAULT_THRESHOLDS["great_score"])

    def test_unknown_key_rejected(self):
        with self.assertRaises(ValueError):
            normalize_thresholds({"great_prior": 0.3})

    def test_non_positive_rejected(self):
        with self.assertRaises(ValueError):
            normalize_thresholds({"top_k": 0})
        with self.assertRaises(ValueError):
            normalize_thresholds({"great_rank": 0})


class GradeTests(unittest.TestCase):
    def setUp(self):
        # 黑方视角候选, 故意让 order 0 不是胜率最高的那一手
        self.before = turn([
            ("F6", 0.7987, 1.0, 0, 0.31),
            ("F4", 0.8034, 1.4, 1, 0.22),
            ("C3", 0.7900, 0.5, 2, 0.10),
        ])

    def test_perfect_is_argmax_winrate_not_order_zero(self):
        result = review([move(1, "b", "F4")], {0: self.before})
        row = result["moves"][0]
        self.assertEqual(row["grade"], "perfect")
        self.assertEqual(row["rank"], 1)
        self.assertEqual(row["source"], "candidate")
        self.assertEqual(row["best_move"], "F4")
        self.assertEqual(row["winrate_drop"], 0.0)
        self.assertEqual(row["score_drop"], 0.0)

    def test_perfect_does_not_require_neural_weight(self):
        weak = turn([("D4", 0.61, 0.4, 0, 0.01), ("Q16", 0.60, 0.2, 1, 0.85)])
        row = review([move(1, "b", "D4")], {0: weak})["moves"][0]
        self.assertEqual(row["grade"], "perfect")
        self.assertEqual(row["prior"], 0.01)

    def test_great_needs_small_winrate_drop_top3_and_small_score_drop(self):
        before = turn([
            ("A1", 0.600, 2.0, 0, 0.4),
            ("B2", 0.590, 1.5, 1, 0.3),
            ("C3", 0.585, 1.0, 2, 0.2),
        ])
        row = review([move(1, "b", "C3")], {0: before})["moves"][0]
        self.assertEqual(row["rank"], 3)
        self.assertAlmostEqual(row["winrate_drop"], 0.015)
        self.assertAlmostEqual(row["score_drop"], 1.0)
        self.assertEqual(row["grade"], "great")

    def test_rank_outside_top3_falls_back_to_good(self):
        before = turn([
            ("A1", 0.600, 2.0, 0, 0.4),
            ("B2", 0.590, 1.5, 1, 0.3),
            ("C3", 0.588, 1.2, 2, 0.2),
            ("D4", 0.585, 0.9, 3, 0.1),
        ])
        row = review([move(1, "b", "D4")], {0: before})["moves"][0]
        self.assertEqual(row["rank"], 4)
        self.assertEqual(row["grade"], "good")

    def test_score_drop_blocks_great(self):
        before = turn([("A1", 0.600, 2.0, 0, 0.4), ("B2", 0.590, 0.0, 1, 0.3)])
        row = review([move(1, "b", "B2")], {0: before})["moves"][0]
        self.assertEqual(row["rank"], 2)
        self.assertAlmostEqual(row["score_drop"], 2.0)
        self.assertEqual(row["grade"], "good")

    def test_good_within_winrate_and_score_limits(self):
        before = turn([("A1", 0.600, 2.0, 0, 0.4), ("B2", 0.575, 0.5, 1, 0.3)])
        row = review([move(1, "b", "B2")], {0: before})["moves"][0]
        self.assertAlmostEqual(row["winrate_drop"], 0.025)
        self.assertEqual(row["grade"], "good")

    def test_winrate_drop_at_limit_is_bad(self):
        before = turn([("A1", 0.600, 2.0, 0, 0.4), ("B2", 0.570, 0.5, 1, 0.3)])
        row = review([move(1, "b", "B2")], {0: before})["moves"][0]
        self.assertAlmostEqual(row["winrate_drop"], 0.03)
        self.assertEqual(row["grade"], "bad")

    def test_score_drop_at_limit_is_bad(self):
        before = turn([("A1", 0.600, 3.0, 0, 0.4), ("B2", 0.599, 0.0, 1, 0.3)])
        row = review([move(1, "b", "B2")], {0: before})["moves"][0]
        self.assertAlmostEqual(row["score_drop"], 3.0)
        self.assertEqual(row["grade"], "bad")

    def test_thresholds_are_honoured(self):
        before = turn([("A1", 0.600, 2.0, 0, 0.4), ("B2", 0.560, 1.0, 1, 0.3)])
        self.assertEqual(review([move(1, "b", "B2")], {0: before})["moves"][0]["grade"], "bad")
        relaxed = review([move(1, "b", "B2")], {0: before},
                         {"great_winrate": 0.05, "great_score": 2.5})["moves"][0]
        self.assertEqual(relaxed["grade"], "great")

    def test_every_grade_is_reachable(self):
        seen = set()
        for coord, wr, lead in (("A1", 0.600, 2.0), ("B2", 0.585, 1.0),
                                ("B2", 0.575, 0.5), ("B2", 0.500, -5.0)):
            before = turn([("A1", 0.600, 2.0, 0, 0.4), ("B2", wr, lead, 1, 0.3)])
            seen.add(review([move(1, "b", coord)], {0: before})["moves"][0]["grade"])
        self.assertEqual(seen, set(GRADES))


class PerspectiveTests(unittest.TestCase):
    def test_white_moves_are_converted_from_black_perspective(self):
        before = turn([("X1", 0.35, -1.5, 0, 0.4), ("Y2", 0.30, -2.0, 1, 0.3)],
                      root_winrate=0.4, root_lead=-1.0)
        row = review([move(1, "w", "X1")], {0: before})["moves"][0]
        self.assertAlmostEqual(row["winrate"], 0.65)
        self.assertAlmostEqual(row["best_winrate"], 0.70)
        self.assertAlmostEqual(row["score_lead"], 1.5)
        self.assertAlmostEqual(row["best_score_lead"], 2.0)
        self.assertAlmostEqual(row["winrate_drop"], 0.05)
        self.assertAlmostEqual(row["score_drop"], 0.5)
        self.assertEqual(row["grade"], "bad")

    def test_curve_stays_black_perspective(self):
        turns = {0: turn([], root_winrate=0.48, root_lead=-0.5),
                 1: turn([], root_winrate=0.52, root_lead=0.7)}
        result = review([move(1, "w", "Q16")], turns)
        self.assertEqual(result["curve"], [
            {"turn": 0, "black_winrate": 0.48, "black_score_lead": -0.5},
            {"turn": 1, "black_winrate": 0.52, "black_score_lead": 0.7},
        ])


class TopKFallbackTests(unittest.TestCase):
    def candidates(self, count=10):
        return [("C%d" % i, 0.60 - 0.001 * i, 1.0 - 0.1 * i, i, 0.1)
                for i in range(count)]

    def test_move_outside_candidates_uses_post_move_winrate(self):
        before = turn(self.candidates())
        after = turn([], root_winrate=0.50, root_lead=-1.0, number=1)
        row = review([move(1, "b", "Z9")], {0: before, 1: after})["moves"][0]
        self.assertEqual(row["source"], "post")
        self.assertFalse(row["in_candidates"])
        self.assertEqual(row["rank"], 11)
        self.assertAlmostEqual(row["winrate"], 0.50)
        self.assertAlmostEqual(row["winrate_drop"], 0.10)
        self.assertEqual(row["grade"], "bad")

    def test_post_move_winrate_can_beat_all_candidates(self):
        before = turn(self.candidates())
        after = turn([], root_winrate=0.66, root_lead=3.0, number=1)
        row = review([move(1, "b", "Z9")], {0: before, 1: after})["moves"][0]
        self.assertEqual(row["source"], "post")
        self.assertEqual(row["rank"], 1)
        self.assertEqual(row["grade"], "perfect")
        self.assertEqual(row["best_move"], "Z9")

    def test_candidate_beyond_top_k_is_reranked_with_post_winrate(self):
        before = turn(self.candidates(12))
        after = turn([], root_winrate=0.595, root_lead=0.4, number=1)
        row = review([move(1, "b", "C11")], {0: before, 1: after})["moves"][0]
        self.assertEqual(row["source"], "post")
        self.assertTrue(row["in_candidates"])
        self.assertEqual(row["prior"], 0.1)
        self.assertAlmostEqual(row["winrate"], 0.595)
        self.assertEqual(row["rank"], 7)  # 原本是第 12 选, 用落子后胜率重排后升到第 7
        self.assertEqual(row["grade"], "good")

    def test_pass_is_matched_case_insensitively(self):
        before = turn([("PASS", 0.60, 1.0, 0, 0.5), ("Q16", 0.55, 0.5, 1, 0.2)])
        row = review([move(1, "b", "pass")], {0: before})["moves"][0]
        self.assertEqual(row["source"], "candidate")
        self.assertEqual(row["grade"], "perfect")


class MissingDataTests(unittest.TestCase):
    def test_missing_turn_leaves_move_ungraded(self):
        before = turn([("Q16", 0.55, 0.5, 0, 0.5)])
        result = review([move(1, "b", "Q16"), move(2, "w", "D4")], {0: before})
        self.assertEqual(result["moves"][0]["grade"], "perfect")
        self.assertIsNone(result["moves"][1]["grade"])
        self.assertEqual(result["summary"], {"moves": 2, "analyzed": 1, "missing": [2]})

    def test_turn_without_candidates_is_ungraded(self):
        result = review([move(1, "b", "Q16")], {0: turn([])})
        self.assertIsNone(result["moves"][0]["grade"])
        self.assertEqual(result["moves"][0]["candidates"], 0)
        self.assertEqual(result["summary"]["missing"], [1])

    def test_post_fallback_without_next_turn_is_ungraded(self):
        before = turn([("Q16", 0.55, 0.5, 0, 0.5)])
        result = review([move(1, "b", "Z9")], {0: before})
        self.assertIsNone(result["moves"][0]["grade"])
        self.assertEqual(result["summary"]["missing"], [1])

    def test_candidates_without_winrate_are_skipped(self):
        before = turn([("Q16", 0.55, 0.5, 0, 0.5)])
        before["moves"].append({"move": "D4", "winrate": None, "score_lead": None,
                                "visits": 0, "order": 1, "prior": 0.1, "pv": []})
        row = review([move(1, "b", "D4")], {0: before, 1: turn([], root_winrate=0.4)})["moves"][0]
        self.assertEqual(row["source"], "post")
        self.assertEqual(row["candidates"], 1)


class SideTests(unittest.TestCase):
    def setUp(self):
        candidates = [("A1", 0.600, 2.0, 0, 0.4), ("B2", 0.590, 1.0, 1, 0.3),
                      ("C3", 0.585, 0.8, 2, 0.2), ("D4", 0.400, -2.0, 3, 0.1)]
        turns = {i: turn(candidates, number=i) for i in range(4)}
        path = [move(1, "b", "A1"), move(2, "w", "B2"), move(3, "b", "C3"), move(4, "w", "D4")]
        self.result = review(path, turns)

    def test_side_counts_and_rates(self):
        black = self.result["sides"]["b"]
        self.assertEqual(black["moves"], 2)
        self.assertEqual((black["perfect"], black["great"]), (1, 1))
        self.assertAlmostEqual(black["top1_rate"], 0.5)
        self.assertAlmostEqual(black["top3_rate"], 1.0)
        self.assertAlmostEqual(black["avg_score_drop"], 0.6)
        self.assertAlmostEqual(black["avg_winrate_drop"], 0.0075)

    def test_white_side_uses_its_own_moves(self):
        white = self.result["sides"]["w"]
        self.assertEqual(white["moves"], 2)
        self.assertEqual((white["perfect"], white["bad"]), (1, 1))
        self.assertAlmostEqual(white["top1_rate"], 0.5)
        self.assertAlmostEqual(white["top3_rate"], 1.0)
        self.assertAlmostEqual(white["avg_score_drop"], 1.5)
        self.assertAlmostEqual(white["avg_winrate_drop"], 0.095)

    def test_empty_side_reports_none(self):
        result = review([move(1, "b", "A1")],
                        {0: turn([("A1", 0.6, 1.0, 0, 0.4)])})
        white = result["sides"]["w"]
        self.assertEqual(white["moves"], 0)
        self.assertIsNone(white["top1_rate"])
        self.assertIsNone(white["top3_rate"])
        self.assertIsNone(white["avg_score_drop"])
        self.assertIsNone(white["avg_winrate_drop"])


class FakeEngine:
    model_name = "fake.bin.gz"

    def __init__(self, turns):
        self.turns = turns
        self.calls = []

    def analyze_turns(self, moves, turns, **kwargs):
        self.calls.append({"moves": moves, "turns": list(turns), **kwargs})
        if kwargs.get("progress"):
            kwargs["progress"](len(self.turns), len(self.turns))
        return {"ok": True, "turns": self.turns, "elapsed": 1.25,
                "requested_visits": kwargs.get("visits")}


class AnalyzeGameTests(unittest.TestCase):
    def test_wires_query_through_engine_and_review(self):
        game = Game.from_sgf("(;GM[1]FF[4]SZ[19]KM[7.5];B[pd];W[dp])")
        game.goto_end()
        engine = FakeEngine({
            0: turn([("Q16", 0.52, 0.3, 0, 0.4), ("D4", 0.50, 0.1, 1, 0.3)]),
            1: turn([("D4", 0.48, -0.2, 0, 0.4)], root_winrate=0.48, root_lead=-0.2, number=1),
            2: turn([], root_winrate=0.47, root_lead=-0.4, number=2),
        })
        seen = []
        result = analyze_game(game, engine, visits=120, chunk=2, progress=lambda a, b: seen.append((a, b)))
        self.assertTrue(result["ok"])
        self.assertEqual(result["engine"], "fake.bin.gz")
        self.assertEqual(result["visits"], 120)
        self.assertEqual(result["elapsed"], 1.25)
        self.assertEqual(result["size"], 19)
        self.assertEqual(result["move_number"], 2)
        self.assertEqual(seen, [(3, 3)])
        self.assertEqual(engine.calls[0]["moves"], [["B", "Q16"], ["W", "D4"]])
        self.assertEqual(engine.calls[0]["turns"], [0, 1, 2])
        self.assertEqual(engine.calls[0]["chunk"], 2)
        self.assertEqual(engine.calls[0]["komi"], 7.5)
        self.assertEqual([row["grade"] for row in result["moves"]], ["perfect", "perfect"])

    def test_fox_komi375_reaches_engine_as_7_5(self):
        # 野狐导出 KM[375] 曾让 KataGo 整批拒绝 (Must be ... -150.0 to 150.0)
        game = Game.from_sgf("(;GM[1]FF[4]SZ[19]KM[375]RU[Chinese]AP[foxwq];B[pd];W[dp])")
        game.goto_end()
        engine = FakeEngine({
            0: turn([("Q16", 0.52, 0.3, 0, 0.4)], number=0),
            1: turn([("D4", 0.48, -0.2, 0, 0.4)], root_winrate=0.48, root_lead=-0.2, number=1),
            2: turn([], root_winrate=0.47, root_lead=-0.4, number=2),
        })
        result = analyze_game(game, engine, visits=50)
        self.assertTrue(result["ok"])
        self.assertEqual(engine.calls[0]["komi"], 7.5)

    def test_engine_failure_is_reported(self):
        game = Game.from_sgf("(;GM[1]FF[4]SZ[19];B[pd])")
        game.goto_end()

        class Broken(FakeEngine):
            def analyze_turns(self, moves, turns, **kwargs):
                return {"ok": False, "error": "引擎超时"}

        result = analyze_game(game, Broken({}))
        self.assertEqual(result, {"ok": False, "error": "引擎超时"})


if __name__ == "__main__":
    unittest.main()
