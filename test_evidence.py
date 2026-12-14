"""证据等级与复核队列 (evidence) 的测试 (§10.3)。"""

import tempfile
import unittest

from llmboard.coach_store import CoachError, CoachStore
from llmboard.course_author import material_from_intent
from llmboard.evidence import (EvidenceLedger, attach_evidence, canonical_check,
                               material_level, needs_review, normalize_level,
                               proof_check, publishable)

RHOMBUS_INTENT = {"size": 9, "color": "b", "turn": "w",
                  "group": ["A1", "B1", "C1", "A2", "C2", "A3", "B3", "C3"],
                  "liberties": ["B2"]}
FLOWER_INTENT = {"size": 9, "color": "b", "turn": "w",
                 "group": ["C4", "E4", "G4", "D5", "F5", "D3", "F3",
                           "C5", "E5", "G5", "C3", "E3", "G3"],
                 "liberties": ["D4", "F4"]}
STRAIGHT_INTENT = {"size": 9, "color": "b", "turn": "w",
                   "group": ["A3", "E3", "B4", "D4", "B2", "D2",
                             "A4", "C4", "E4", "A2", "C2", "E2"],
                   "liberties": ["B3", "C3", "D3"]}


def material(intent):
    return {"material_id": "board-test", "sgf": material_from_intent(intent),
            "turn": intent.get("turn") or "w"}


class LevelTests(unittest.TestCase):
    def test_normalize_downgrades_unknown_to_draft(self):
        self.assertEqual(normalize_level("proven"), "proven")
        self.assertEqual(normalize_level("Canonical"), "canonical")
        self.assertEqual(normalize_level("出版"), "draft")
        self.assertEqual(normalize_level(None), "draft")

    def test_publishable_and_review_flags(self):
        self.assertTrue(publishable("canonical"))
        self.assertTrue(publishable("proven"))
        self.assertFalse(publishable("engine_reviewed"))
        self.assertTrue(needs_review("engine_reviewed"))
        self.assertTrue(needs_review("draft"))
        self.assertFalse(needs_review("proven"))

    def test_material_level_and_attach(self):
        body = {"material_id": "m1"}
        self.assertEqual(material_level(body), "draft")
        attach_evidence(body, "bogus")
        self.assertEqual(material_level(body), "draft")
        # v2: 自报 proven 必须有证书哈希绑定才算数 (§7)
        attach_evidence(body, "proven", result="dead")
        self.assertEqual(material_level(body), "draft")
        attach_evidence(body, "proven", result="dead",
                        certificate_hash="sha256:deadbeef")
        self.assertEqual(material_level(body), "proven")
        self.assertEqual(body["evidence"]["result"], "dead")


class CanonicalCheckTests(unittest.TestCase):
    def test_claims_matching_the_board_are_canonical(self):
        body = material(RHOMBUS_INTENT)
        result = canonical_check(body, {
            "target": "A2", "liberty_count": 1, "stone_count": 8,
            "eyes": [{"coord": "B2", "kind": "true"}],
            "answer_moves": ["B2"], "expect_captures": 8},
            source="bank:golaxy-test-rhombus")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["level"], "canonical")

    def test_empty_claims_or_source_cannot_be_canonical(self):
        # LD-12: 空声明/空来源/任意文本来源不能取得 canonical
        body = material(RHOMBUS_INTENT)
        no_claims = canonical_check(body, {}, source="bank:golaxy-test-rhombus")
        self.assertEqual(no_claims["level"], "draft")
        no_source = canonical_check(body, {"target": "A2", "liberty_count": 1})
        self.assertEqual(no_source["level"], "draft")
        free_text = canonical_check(body, {"target": "A2", "liberty_count": 1},
                                    source="某本书")
        self.assertEqual(free_text["level"], "draft")

    def test_wrong_liberty_count_downgrades_to_draft(self):
        result = canonical_check(material(RHOMBUS_INTENT), {
            "target": "A2", "liberty_count": 3})
        self.assertFalse(result["ok"])
        self.assertEqual(result["level"], "draft")
        self.assertTrue(any("口气" in p for p in result["problems"]))

    def test_wrong_eye_kind_downgrades_to_draft(self):
        result = canonical_check(material(RHOMBUS_INTENT), {
            "target": "A2", "eyes": [{"coord": "B2", "kind": "false"}]})
        self.assertFalse(result["ok"])
        self.assertTrue(any("真眼" in p for p in result["problems"]))

    def test_illegal_answer_moves_downgrade(self):
        result = canonical_check(material(RHOMBUS_INTENT), {
            "target": "A2", "answer_moves": ["A1"]})
        self.assertFalse(result["ok"])
        self.assertTrue(any("重放失败" in p for p in result["problems"]))

    def test_target_on_empty_point(self):
        result = canonical_check(material(RHOMBUS_INTENT), {"target": "B2"})
        self.assertFalse(result["ok"])
        self.assertIn("没有棋子", result["error"])


class ProofCheckTests(unittest.TestCase):
    def test_dead_claim_proven(self):
        result = proof_check(material(RHOMBUS_INTENT), "A2", "w",
                             claims={"result": "dead"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["level"], "proven")
        self.assertEqual(result["search"]["variation"],
                         [{"side": "w", "coord": "B2"}])
        # 规则取自素材 SGF (Chinese -> positional 超级劫), 不再硬编码
        self.assertEqual(result["search"]["conditions"]["ko_rule"], "positional")
        self.assertTrue(result["certificate_verified"])
        self.assertTrue(result["certificate_hash"])

    def test_alive_claim_proven_for_two_eyes(self):
        result = proof_check(material(FLOWER_INTENT), "E4", "w",
                             claims={"result": "alive"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["level"], "proven")

    def test_straight_three_dead_claim_proven(self):
        result = proof_check(material(STRAIGHT_INTENT), "C4", "w",
                             claims={"result": "dead"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["level"], "proven")

    def test_mismatched_claim_is_not_proven(self):
        result = proof_check(material(RHOMBUS_INTENT), "A2", "w",
                             claims={"result": "alive"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["level"], "draft")
        # alive 声明构造稳定活命题: 被反证 (refuted), 不是搜索字符串对不上
        self.assertEqual(result["query_verdict"], "refuted")
        self.assertEqual(result["search"]["query_verdict"], "refuted")

    def test_unknown_search_is_not_proof(self):
        result = proof_check(material(STRAIGHT_INTENT), "C4", "w",
                             claims={"result": "dead"}, max_nodes=5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["search"]["result"], "unknown")


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = CoachStore(self.temp.name)
        self.addCleanup(self.store.close)
        self.ledger = EvidenceLedger(self.store)

    def test_record_and_level_of_takes_the_best(self):
        self.ledger.record("m1", "draft")
        self.assertEqual(self.ledger.level_of("m1"), "draft")
        # 无证书绑定的旧 proven 台账行只算 legacy_unverified (draft)
        self.ledger.record("m1", "proven", verification={"result": "dead"})
        self.assertEqual(self.ledger.level_of("m1"), "draft")
        self.ledger.record("m1", "proven",
                           verification={"result": "dead",
                                         "certificate_hash": "sha256:cafe"})
        self.assertEqual(self.ledger.level_of("m1"), "proven")
        entries = self.ledger.entries("m1")
        self.assertEqual(len(entries), 2)

    def test_attach_writes_level_back_to_material(self):
        body = {"material_id": "m2"}
        self.ledger.attach("m2", body, "engine_reviewed")
        self.assertEqual(material_level(body), "engine_reviewed")
        self.assertEqual(self.ledger.level_of("m2"), "engine_reviewed")

    def test_review_approve_upgrades_to_canonical(self):
        self.ledger.record("m3", "engine_reviewed")
        self.ledger.enqueue("m3", title="引擎复核待确认")
        queue = self.ledger.queue()
        self.assertEqual(len(queue), 1)
        item = queue[0]
        self.assertEqual(item["level"], "engine_reviewed")
        decided = self.ledger.decide(item["item_id"], "approve", decided_by="tester")
        self.assertEqual(decided["status"], "approved")
        self.assertEqual(self.ledger.level_of("m3"), "canonical")
        self.assertTrue(publishable(self.ledger.level_of("m3")))

    def test_review_reject_keeps_level(self):
        self.ledger.enqueue("m4", title="草稿待看")
        item = self.ledger.queue()[0]
        self.ledger.decide(item["item_id"], "reject", decided_by="tester")
        self.assertEqual(self.ledger.level_of("m4"), "draft")

    def test_decide_missing_item_raises(self):
        with self.assertRaises(CoachError) as bad:
            self.ledger.decide("rv-nope", "approve")
        self.assertEqual(bad.exception.code, "resource_missing")


if __name__ == "__main__":
    unittest.main()
