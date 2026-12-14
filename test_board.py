"""LLM 棋盘核心单元测试。

运行: python test_board.py    (或 python -m unittest test_board)
"""

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from llmboard import sgf  # noqa: E402
from llmboard.game import (  # noqa: E402
    BLACK, WHITE, Game, GameError, handicap_points, parse_coord,
    sgf_to_vertex, vertex_to_human, vertex_to_sgf,
)
from llmboard.report import format_matrix, format_state, format_tree  # noqa: E402

_LIZZIE = os.environ.get("LIZZIE_SGF", "").strip()
LIZZIE_SGF = Path(_LIZZIE) if _LIZZIE else None


class TestCoords(unittest.TestCase):
    def test_human_to_vertex(self):
        self.assertEqual(parse_coord("Q16", 19), (15, 3))
        self.assertEqual(parse_coord("D4", 19), (3, 15))
        self.assertEqual(parse_coord("A19", 19), (0, 0))
        self.assertEqual(parse_coord("T1", 19), (18, 18))
        self.assertEqual(parse_coord("q16", 19), (15, 3))

    def test_sgf_coords(self):
        self.assertEqual(parse_coord("pd", 19), (15, 3))
        self.assertEqual(sgf_to_vertex("pd", 19), (15, 3))
        self.assertEqual(vertex_to_sgf((15, 3)), "pd")
        self.assertEqual(vertex_to_human((15, 3), 19), "Q16")

    def test_pass_forms(self):
        for t in (None, "", "pass", "PASS", "-", "虚手"):
            self.assertIsNone(parse_coord(t, 19))

    def test_invalid(self):
        with self.assertRaises(GameError):
            parse_coord("I5", 19)   # 跳过 I
        with self.assertRaises(GameError):
            parse_coord("Q20", 19)  # 越界
        with self.assertRaises(GameError):
            parse_coord("ZZ", 19)


class TestBoardRules(unittest.TestCase):
    def test_capture(self):
        g = Game(19)
        g.play("D16", "w")   # dd
        g.play("C16", "b")
        g.play("E16", "b")
        g.play("D17", "b")
        st = g.state_dict()
        self.assertEqual(st["captures"]["black"], 0)
        g.play("D15", "b")   # 最后一口气 → 提掉白 D16
        st = g.state_dict()
        self.assertEqual(st["captures"]["black"], 1)
        self.assertEqual(st["board"][3][3], 0)  # D16 已空

    def test_suicide_rejected(self):
        g = Game(19)
        g.play("B1", "b")
        g.play("A2", "b")
        with self.assertRaises(GameError):
            g.play("A1", "w")

    def test_ko(self):
        g = Game(5)
        g.root.props["AB"] = ["ba", "ab", "cb"]
        g.root.props["AW"] = ["bb", "ac", "cc", "bd"]
        g.play("bc", "b")  # 提掉白 bb, 形成劫
        st = g.state_dict()
        self.assertEqual(st["captures"]["black"], 1)
        self.assertEqual(st["ko"], vertex_to_human((1, 1), 5))  # B2 (5路)
        with self.assertRaises(GameError):
            g.play((1, 1), "w")  # 立即回提 → 禁着

    def test_pass_flips_turn(self):
        g = Game(19)
        self.assertEqual(g.state_dict()["turn"], "b")
        g.play("pass")
        self.assertEqual(g.state_dict()["turn"], "w")
        st = g.state_dict()
        self.assertEqual(st["last_move"]["coord"], "pass")


class TestSuperko(unittest.TestCase):
    """劫规则三档: 简单劫 / 位置超级劫 / 局面超级劫。

    5 路盘上的标准单劫形状 (0 基坐标):
      白 bb 只剩一气 cb; 黑 cb 提劫后单子一气 bb (ko 点), 白可回提。
    """

    KO_AB = ["ab", "ba", "bc"]
    KO_AW = ["bb", "db", "ca", "cc"]

    def _ko_game(self, rule):
        g = Game(5)
        g.root.props["AB"] = list(self.KO_AB)
        g.root.props["AW"] = list(self.KO_AW)
        g.root.props["KO"] = [rule]
        return g

    def test_ko_rule_derivation(self):
        g = Game(19)
        self.assertEqual(g.ko_rule, "positional")  # 空盘默认中国式
        g.new_game(rules="chinese")
        self.assertEqual(g.ko_rule, "positional")
        self.assertEqual(g.root.get("KO"), "positional")
        g.new_game(rules="japanese")
        self.assertEqual(g.ko_rule, "simple")
        g.new_game(rules="korean")
        self.assertEqual(g.ko_rule, "simple")
        g.new_game(rules="chinese", ko_rule="situational")  # 显式指定优先
        self.assertEqual(g.ko_rule, "situational")

    def test_immediate_recapture_blocked(self):
        for rule in ("simple", "positional", "situational"):
            g = self._ko_game(rule)
            g.play("cb", "b")  # 黑提劫
            st = g.state_dict()
            self.assertEqual(st["ko"], vertex_to_human((1, 1), 5))
            with self.assertRaises(GameError):
                g.play("bb", "w")  # 立即回提 → 一律禁止

    def test_repetition_cycle(self):
        """打劫 → 双方各虚一手 → 回提 = 局面完全重复。"""
        g = self._ko_game("simple")
        g.play("cb", "b")
        g.play("pass")
        g.play("pass")
        g.play("bb", "w")  # 简单劫: 允许 (局面重复被下出)
        st = g.state_dict()
        self.assertEqual(st["move_number"], 4)
        self.assertEqual(st["board"][1][1], 2)
        for rule in ("positional", "situational"):
            g2 = self._ko_game(rule)
            g2.play("cb", "b")
            g2.play("pass")
            g2.play("pass")
            with self.assertRaises(GameError):
                g2.play("bb", "w")  # 超级劫: 拦下同形再现

    def test_normal_ko_fight_allowed(self):
        """打劫后各应一手再回提: 局面不重复 → 三种规则都应允许。"""
        for rule in ("simple", "positional", "situational"):
            g = self._ko_game(rule)
            g.play("cb", "b")  # 黑提劫
            g.play("dd", "w")  # 白在别处落子
            g.play("ee", "b")  # 黑应
            g.play("bb", "w")  # 白回提 → 合法
            st = g.state_dict()
            self.assertEqual(st["board"][1][1], 2)
            self.assertEqual(st["move_number"], 4)


class TestTree(unittest.TestCase):
    def test_branch_and_follow(self):
        g = Game(19)
        g.play("Q16")
        g.play("D4")
        g.undo()
        g.play("C3")   # 在 Q16 后另开分支
        st = g.state_dict()
        self.assertEqual(st["stats"]["branch_points"], 1)
        g.undo()       # 回到 Q16
        r = g.play("D4")  # 跟随既有变化
        self.assertTrue(r["navigated"])
        self.assertEqual(g.state_dict()["stats"]["branch_points"], 1)
        g.undo()
        r = g.play("K10")  # 同一分支点再开一个变化
        self.assertTrue(r["new_variation"])
        self.assertEqual(g.state_dict()["stats"]["branch_points"], 1)  # 仍是同一个分支点
        self.assertEqual(len(g.state_dict()["children"]), 0)  # 新节点无后续

    def test_state_after_branch(self):
        g = Game(19)
        g.play("Q16")
        g.play("D4")
        g.undo()
        st = g.state_dict()
        self.assertEqual(st["move_number"], 1)
        self.assertEqual([c["coord"] for c in st["children"]], ["D4"])
        self.assertEqual(len(st["branches"]), 0)

    def test_delete_node(self):
        g = Game(19)
        g.play("Q16")
        g.play("D4")
        nid = g.state_dict()["current_node_id"]
        g.delete_node(nid)
        st = g.state_dict()
        self.assertEqual(st["move_number"], 1)
        with self.assertRaises(GameError):
            g.delete_node(g.root.id)

    def test_comment(self):
        g = Game(19)
        g.play("Q16")
        g.set_comment("好棋] 有转义\n第二行")
        st = g.state_dict()
        self.assertIn("有转义", st["current_comment"])
        g.set_comment("")
        self.assertEqual(g.state_dict()["current_comment"], "")


class TestSgf(unittest.TestCase):
    def test_roundtrip_with_variation_and_escapes(self):
        g = Game(19)
        g.play("Q16")
        g.set_comment("a]b\\c 结束")
        g.play("D4")
        g.undo()
        g.play("C3")
        text = g.to_sgf()
        g2 = Game.from_sgf(text)
        self.assertEqual(g2.size, 19)
        # 最强校验: 二次序列化必须逐字节一致 (保证结构未被改写)
        self.assertEqual(g2.to_sgf(), text)
        # 转义往返 (值中含 ] 与 \)
        comments = [nd.get("C") for nd in g2.root.walk() if nd.get("C")]
        self.assertEqual(comments[0], "a]b\\c 结束")

    def test_branch_structure_roundtrip(self):
        """回归测试: 变体组必须挂在分支节点上, 不能被错挂到延续链末尾。"""
        g = Game(19)
        g.play("Q16")
        g.play("D4")
        g.play("Q4")         # Q16 -> D4 -> Q4
        g.undo()
        g.undo()             # 回到 Q16
        g.play("C3")         # Q16 -> C3
        g.play("C4")         # Q16 -> C3 -> C4
        text = g.to_sgf()
        g2 = Game.from_sgf(text)
        self.assertEqual(g2.to_sgf(), text)
        self.assertEqual(len(g2.root.children), 1)
        q16 = g2.root.children[0]
        self.assertEqual(q16.get("B"), "pd")
        self.assertEqual(len(q16.children), 2, "D4 与 C3 都应是 Q16 的子节点")
        by_move = {}
        for ch in q16.children:
            by_move[ch.get("B") or ch.get("W")] = ch
        self.assertIn("dp", by_move)   # D4
        self.assertIn("cq", by_move)   # C3
        self.assertEqual(by_move["dp"].children[0].get("B"), "pp")  # Q4
        self.assertEqual(by_move["cq"].children[0].get("B"), "cp")  # C4

    def test_multiline_readable_output(self):
        g = Game(19)
        g.play("Q16")
        g.play("D4")
        text = g.to_sgf()
        self.assertTrue(text.startswith("(;"))
        self.assertIn("\n;B[pd]", text)

    def test_parse_variation_syntax(self):
        text = '(;FF[4]SZ[19];B[pd](;W[dd];B[pq])(;W[dc]))'
        root = sgf.parse_one(text)
        self.assertEqual(len(root.children), 1)
        b = root.children[0]
        self.assertEqual(len(b.children), 2)
        self.assertEqual(b.children[1].get("W"), "dc")

    def test_preserve_unknown_props(self):
        text = '(;FF[4]SZ[19]AP[Lizzie: yzy1.1];B[pp]LZ[KataGo 41.6]C[注释])'
        root = sgf.parse_one(text)
        mv = root.children[0]
        self.assertEqual(mv.get("LZ"), "KataGo 41.6")
        g = Game.from_sgf(text)
        out = g.to_sgf()
        self.assertIn("LZ[KataGo 41.6]", out)

    def test_fox_komi_normalized_on_parse(self):
        """野狐旧导出 KM[375] 是 3.75 子 = 7.5 目, 读入时归一而不是原样传给引擎。"""
        cases = {"375": "7.5", "750": "7.5", "325": "6.5", "650": "6.5",
                 "550": "5.5", "275": "5.5", "350": "7", "700": "7",
                 "0": "0", "7.5": "7.5", "6.5": "6.5"}
        for raw, expected in cases.items():
            text = f"(;GM[1]FF[4]SZ[19]KM[{raw}]RU[Chinese]AP[GNU Go:3.8]AP[foxwq];B[pd])"
            g = Game.from_sgf(text)
            self.assertEqual(g.root.get("KM"), expected, raw)
            self.assertEqual(g.state_dict()["game_info"].get("KM"), expected, raw)
        # 百分制值 >150 不可能是真实贴目, 没有 foxwq AP 时同样归一
        g = Game.from_sgf("(;GM[1]FF[4]SZ[19]KM[375];B[pd])")
        self.assertEqual(g.root.get("KM"), "7.5")
        # GoGoD 中国规则的四分目: 3.75 子就是 7.5 目
        g = Game.from_sgf("(;GM[1]FF[4]SZ[19]KM[3.75]RU[Chinese]US[GoGoD:1.0];B[pd])")
        self.assertEqual(g.root.get("KM"), "7.5")
        # 普通四分目没有依据换算, 保留原样 (引擎边界再吸附)
        g = Game.from_sgf("(;GM[1]FF[4]SZ[19]KM[3.75];B[pd])")
        self.assertEqual(g.root.get("KM"), "3.75")

    def test_new_game_rejects_engine_invalid_komi(self):
        with self.assertRaises(GameError):
            Game(19).new_game(komi=375)
        with self.assertRaises(GameError):
            Game(19).new_game(komi=7.25)  # 非整数/半整数, KataGo 不收
        self.assertEqual(Game(19).new_game(komi=100).root.get("KM"), "100")

    def test_lizzie_real_file(self):
        if LIZZIE_SGF is None or not LIZZIE_SGF.exists():
            self.skipTest("未设置 LIZZIE_SGF 样本，跳过")
        import time
        t0 = time.time()
        text = LIZZIE_SGF.read_bytes().decode("utf-8", errors="replace")
        g = Game.from_sgf(text)
        dt = time.time() - t0
        self.assertLess(dt, 3.0, f"解析 {LIZZIE_SGF.name} 用时 {dt:.2f}s, 过慢")
        st = g.state_dict()
        self.assertEqual(st["size"], 19)
        self.assertEqual(st["move_number"], 0)  # 初始停在根节点
        g.goto_end()                            # 走到主分支末尾
        st2 = g.state_dict()
        self.assertGreater(st2["move_number"], 50)
        self.assertGreater(sum(sum(row) for row in st2["board"]), 0)
        g.goto_root()
        self.assertEqual(g.state_dict()["move_number"], 0)


class TestHandicap(unittest.TestCase):
    def test_handicap_points(self):
        pts = handicap_points(19, 4)
        self.assertEqual({vertex_to_sgf(p) for p in pts}, {"pd", "dp", "dd", "pp"})
        self.assertEqual(len(handicap_points(19, 9)), 9)
        self.assertEqual(len(handicap_points(13, 5)), 5)
        self.assertEqual(len(handicap_points(9, 5)), 5)

    def test_handicap_game(self):
        g = Game(19)
        g.new_game(size=19, komi=7.5, handicap=4, black="甲", white="乙")
        st = g.state_dict()
        self.assertEqual(st["turn"], "w")  # 让子后白先
        self.assertEqual(len(g.root.props["AB"]), 4)
        self.assertEqual(st["game_info"].get("HA"), "4")
        self.assertEqual(st["game_info"].get("KM"), "7.5")


class TestReport(unittest.TestCase):
    def test_matrix_orientation(self):
        g = Game(19)
        g.play("Q16")   # (15,3)
        st = g.state_dict()
        self.assertEqual(st["board"][3][15], 1)
        text = format_matrix(st["board"], 19)
        lines = text.splitlines()
        self.assertIn("A B C", lines[0])
        row16 = [ln for ln in lines if ln.startswith("16")][0]
        self.assertIn("X", row16.split()[1:16 + 1][15])

    def test_state_text(self):
        g = Game(19)
        g.play("Q16")
        g.play("D4")
        st = g.state_dict()
        text = format_state(st, file="x.sgf", version=1, updated="now")
        self.assertIn("轮到: 黑棋", text)
        self.assertIn("手数: 2", text)
        self.assertIn("Q16", text)
        self.assertIn("19  ", text)  # 行号
        self.assertIn("提示", text)

    def test_tree_text(self):
        g = Game(19)
        g.play("Q16")
        g.play("D4")
        g.undo()
        g.play("C3")
        st = g.state_dict()
        text = format_tree(st)
        self.assertIn("分岔", text)
        self.assertIn("Q16", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
