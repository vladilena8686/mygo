"""KataGo 批量分析 (analyzeTurns) 的单元测试：不启动真实引擎。"""

import unittest

from llmboard.game import Game
from llmboard.katago import KataGoEngine, build_query, query_from_game


class BuildQueryTests(unittest.TestCase):
    def test_analyze_turns_is_forwarded(self):
        query = build_query("q1", [["B", "E5"]], size=9, visits=100, analyze_turns=[0, 1, 2])
        self.assertEqual(query["analyzeTurns"], [0, 1, 2])
        self.assertNotIn("analyzeTurns", build_query("q2", [["B", "E5"]], size=9))

    def test_komi_is_normalized_for_engine(self):
        # 野狐百分制直接换算; 超范围钳制; 四分目吸附到半整数; 缺省/坏值回退 7.5。
        self.assertEqual(build_query("q", [], komi=375)["komi"], 7.5)
        self.assertEqual(build_query("q", [], komi=325)["komi"], 6.5)
        self.assertEqual(build_query("q", [], komi=999)["komi"], 150.0)
        self.assertEqual(build_query("q", [], komi=-999)["komi"], -150.0)
        self.assertEqual(build_query("q", [], komi=3.75)["komi"], 4.0)
        self.assertEqual(build_query("q", [], komi=7.5)["komi"], 7.5)
        self.assertEqual(build_query("q", [], komi=-100)["komi"], -100.0)
        self.assertEqual(build_query("q", [], komi=None)["komi"], 7.5)

    def test_query_from_game_normalizes_fox_komi(self):
        game = Game.from_sgf("(;GM[1]FF[4]SZ[19]KM[375]RU[Chinese]AP[foxwq];B[pd];W[dp])")
        game.goto_end()
        self.assertEqual(query_from_game(game)["komi"], 7.5)


class NormalizeTurnTests(unittest.TestCase):
    def test_keeps_black_perspective_and_orders_candidates(self):
        turn = KataGoEngine._normalize_turn({
            "turnNumber": 3,
            "rootInfo": {"winrate": 0.42, "scoreLead": -1.5, "visits": 211},
            "moveInfos": [
                {"move": "R5", "winrate": 0.41, "scoreLead": -1.2, "order": 1, "prior": 0.15, "visits": 20},
                {"move": "O17", "winrate": 0.43, "scoreLead": -0.8, "order": 0, "prior": 0.24, "visits": 40},
            ],
        })
        self.assertEqual(turn["turn_number"], 3)
        self.assertEqual(turn["root"], {"winrate": 0.42, "score_lead": -1.5, "visits": 211})
        self.assertEqual([m["move"] for m in turn["moves"]], ["O17", "R5"])
        self.assertEqual(turn["moves"][0]["prior"], 0.24)
        self.assertEqual(turn["moves"][0]["score_lead"], -0.8)

    def test_missing_fields_do_not_raise(self):
        turn = KataGoEngine._normalize_turn({"turnNumber": 0})
        self.assertEqual(turn["root"], {"winrate": None, "score_lead": None, "visits": 0})
        self.assertEqual(turn["moves"], [])


class ChunkingTests(unittest.TestCase):
    def setUp(self):
        self.engine = KataGoEngine(".")
        self.calls = []
        self.engine._analyze_chunk = lambda moves, turns, *rest: (
            self.calls.append(list(turns)) or
            {"ok": True, "turns": {t: {"turn_number": t, "root": {}, "moves": []} for t in turns}})

    def test_turns_are_split_into_chunks_and_merged(self):
        result = self.engine.analyze_turns([], range(0, 25), chunk=10, visits=100)
        self.assertTrue(result["ok"])
        self.assertEqual(self.calls, [list(range(0, 10)), list(range(10, 20)), list(range(20, 25))])
        self.assertEqual(sorted(result["turns"]), list(range(25)))
        self.assertEqual(result["requested_visits"], 100)

    def test_progress_reports_after_every_chunk(self):
        seen = []
        self.engine.analyze_turns([], range(0, 7), chunk=3, progress=lambda done, total: seen.append((done, total)))
        self.assertEqual(seen, [(3, 7), (6, 7), (7, 7)])

    def test_empty_turn_list_is_a_no_op(self):
        self.assertEqual(self.engine.analyze_turns([], []), {"ok": True, "turns": {}, "elapsed": 0.0})
        self.assertEqual(self.calls, [])

    def test_first_chunk_failure_fails_the_batch(self):
        self.engine._analyze_chunk = lambda *args, **kwargs: {"ok": False, "error": "引擎未启动"}
        result = self.engine.analyze_turns([], [0, 1])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "引擎未启动")

    def test_later_chunk_failure_keeps_finished_turns(self):
        def chunk(moves, turns, *rest):
            self.calls.append(list(turns))
            if len(self.calls) > 1:
                return {"ok": False, "error": "超时"}
            return {"ok": True, "turns": {t: {"turn_number": t, "root": {}, "moves": []} for t in turns}}
        self.engine._analyze_chunk = chunk
        result = self.engine.analyze_turns([], range(0, 6), chunk=3)
        self.assertTrue(result["ok"])
        self.assertEqual(sorted(result["turns"]), [0, 1, 2])
        self.assertEqual(result["partial"], "超时")


if __name__ == "__main__":
    unittest.main()
