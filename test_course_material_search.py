"""作者选材检索过滤回归 (修复方案 C2): 难度带、子数、路数硬过滤与放宽标记。

用临时工作区拼最小题库目录 (plan.json + 题面文件), 不依赖本机正式题库。
"""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from llmboard.ai_web import Studio
from llmboard.coach_context import CoachContext
from llmboard.server import Hub
from llmboard.coach_store import CoachStore
from llmboard.coach_tools import build_registry

FEW_9 = "(;FF[4]GM[1]SZ[9]AB[dd]AW[cd][ed][de]PL[w])"            # 4 子
MANY_9 = ("(;FF[4]GM[1]SZ[9]AB[aa][ab][ac][ad][ae][af][ag][ah][ai][ba][bb][bc]"
          "AW[ca]PL[w])")                                        # 13 子
FEW_19 = "(;FF[4]GM[1]SZ[19]AB[dd]AW[cd]PL[w])"                  # 2 子但 19 路


class MaterialSearchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        bank = self.root / ".llmboard" / "golaxy-workbook"
        plan = {"ranks": {
            "15k": [[1, "做眼", None], [2, "打吃", None]],
            "3d": [[1, "做眼", None], [3, "征子", None]],
        }}
        (bank / "problems").mkdir(parents=True)
        (bank / "plan.json").write_text(json.dumps(plan, ensure_ascii=False),
                                        encoding="utf-8")

        def put(rank, unit, number, sgf):
            folder = bank / "problems" / rank / f"unit-{unit:03d}"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"question-{number:03d}.json").write_text(
                json.dumps({"sgf": sgf, "question": "黑白?", "answers": ["D5"]},
                           ensure_ascii=False), encoding="utf-8")

        put("15k", 1, 1, FEW_9)       # golaxy-15k-001-001 合格
        put("15k", 1, 2, MANY_9)      # 子数超限
        put("3d", 1, 1, FEW_19)       # 难度与路数超限
        put("15k", 2, 1, FEW_9)       # 另一主题
        put("3d", 3, 1, FEW_19)       # 只有超限题的主题 (放宽用例)
        hub = Hub(self.root, state_file=False)
        self.studio = Studio(hub)
        self.store = CoachStore(self.root)
        self.addCleanup(self.store.close)
        self.registry = build_registry(self.store, CoachContext(self.store),
                                       api=SimpleNamespace(studio=self.studio))

    def _find(self, args, role="author"):
        handler = self.registry.get("find_problems")["handler"]
        return handler(args, {"role": role, "mode": "teaching", "state": "ready",
                              "allow_answer": False, "max_hint_level": 0})

    # ------------------------------------------------------------ bank_sample
    def test_hard_filters_exclude_difficulty_stones_and_size(self):
        picked = self.studio.bank_sample(topic="做眼", count=10, max_stones=10,
                                         max_size=9, allowed_ranks=["15k"])
        self.assertEqual([p["id"] for p in picked], ["golaxy-15k-001-001"])
        self.assertEqual(picked[0]["stone_count"], 4)
        self.assertEqual(picked[0]["size"], 9)
        self.assertEqual(picked[0]["rank"], "15k")

    def test_deterministic_sample_is_reproducible_cleanest_first(self):
        first = [p["id"] for p in self.studio.bank_sample(topic="做眼", count=2,
                                                          deterministic=True)]
        second = [p["id"] for p in self.studio.bank_sample(topic="做眼", count=2,
                                                           deterministic=True)]
        self.assertEqual(first, second)
        self.assertEqual(first[0], "golaxy-3d-001-001")   # 2 子最干净, 排最前

    def test_bank_index_cache_is_persisted(self):
        self.studio.bank_sample(topic="做眼", count=1, max_stones=10, max_size=9,
                                allowed_ranks=["15k"])
        cache_path = self.root / ".llmboard" / "bank-index.json"
        self.assertTrue(cache_path.exists())
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        entry = cache["golaxy-15k-001-001"]
        self.assertEqual(entry["stones"], 4)
        self.assertEqual(entry["size"], 9)

    def test_no_filters_keeps_legacy_random_pool(self):
        picked = self.studio.bank_sample(topic="做眼", count=10)
        self.assertEqual({p["id"] for p in picked},
                         {"golaxy-15k-001-001", "golaxy-15k-001-002", "golaxy-3d-001-001"})

    # ------------------------------------------------------------ find_problems
    def test_author_defaults_to_beginner_band(self):
        # 缺省上限 20 子: 13 子的题也进池, 按确定性排序子少的在前。
        result = self._find({"topic": "做眼", "count": 10})
        self.assertEqual([p["id"] for p in result["problems"]],
                         ["golaxy-15k-001-001", "golaxy-15k-001-002"])
        self.assertEqual(result["filters"]["max_stones"], 20)
        self.assertEqual(result["filters"]["max_size"], 9)
        self.assertIn("15k", result["filters"]["allowed_ranks"])
        self.assertNotIn("relaxed", result)

    def test_author_relaxation_is_marked_not_silent(self):
        result = self._find({"topic": "征子", "count": 10})
        self.assertEqual([p["id"] for p in result["problems"]], ["golaxy-3d-003-001"])
        self.assertIn("relaxed", result)
        self.assertIn("备选", result["hint"])

    def test_explicit_filters_are_respected_without_defaults(self):
        result = self._find({"topic": "做眼", "count": 10, "max_stones": 20,
                             "max_size": 19, "ranks": ["3d"]})
        self.assertEqual([p["id"] for p in result["problems"]], ["golaxy-3d-001-001"])
        self.assertNotIn("relaxed", result)

    def test_coach_role_has_no_author_defaults(self):
        result = self._find({"topic": "做眼", "count": 10}, role="coach")
        self.assertEqual({p["id"] for p in result["problems"]},
                         {"golaxy-15k-001-001", "golaxy-15k-001-002", "golaxy-3d-001-001"})
        self.assertNotIn("filters", result)


if __name__ == "__main__":
    unittest.main()
