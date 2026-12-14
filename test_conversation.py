"""每局每方 API 会话的测试: 历史累积、推理保留、超限重置、提示词内容。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from llmboard.ai import play_turn
from llmboard.conversation import (CONTEXT_RESET_TOKENS, MOVE_SYSTEM, SUMMARY_PREFIX,
                                   Conversation, ConversationStore, legal_points,
                                   move_prompt, board_from_state, normalize_memory)
from llmboard.game import Game, GameError


def state_of(game, color_turn=None):
    state = dict(game.state_dict(), game={"kind": "llm", "human_color": "b"},
                 version=1, can_play=True)
    return state


class PromptTests(unittest.TestCase):
    def setUp(self):
        self.game = Game(9)
        self.game.play("E5")
        self.game.play("G7")
        self.state = state_of(self.game)

    def test_prompt_carries_board_moves_ko_and_legal_moves(self):
        legal = legal_points(board_from_state(self.state), "b")
        prompt = move_prompt(self.state, "b", legal)
        self.assertIn("You are playing Black in an ongoing 9x9 Go game", prompt)
        self.assertIn("Recent 5 moves (oldest to newest): B E5, W G7", prompt)
        self.assertIn("Currently illegal because of ko:", prompt)
        self.assertIn("Legal moves:", prompt)
        self.assertIn("D4", prompt)
        self.assertIn('"move":"D4"', prompt)
        self.assertIn('"memory"', prompt)
        self.assertIn("no strategic memory yet", prompt)

    def test_board_uses_z_for_empty_and_skips_column_i(self):
        legal = legal_points(board_from_state(self.state), "b")
        prompt = move_prompt(self.state, "b", legal)
        self.assertIn("Coordinates: columns A-J left to right (I is skipped)", prompt)
        self.assertIn("\n9 ", prompt)

    def test_legal_points_skip_occupied_and_respect_ko(self):
        game = Game(9)
        for coord in ("D4", "E4", "E5", "D5"):
            game.play(coord)
        # 白在 E5 提子后会形成劫: 先构造一个真实的劫
        game = Game(9)
        for coord in ("D4", "E5", "E4", "F5", "C5", "E6", "D5"):
            game.play(coord)
        state = state_of(game)
        points = legal_points(board_from_state(state), "b")
        self.assertNotIn("E5", points)      # 被占
        self.assertIn("A1", points)

    def test_legal_points_exclude_suicide(self):
        game = Game(9)
        for coord in ("A2", "B1"):
            game.play(coord)
        state = state_of(game)
        points = legal_points(board_from_state(state), "w")
        self.assertNotIn("A1", points)


class StrategicMemoryTests(unittest.TestCase):
    def test_memory_is_carried_into_the_next_prompt(self):
        game = Game(9)
        game.play("E5")
        state = state_of(game)
        legal = legal_points(board_from_state(state), "b")
        memory = {"opening": "占角", "objective": "连接左下"}
        prompt = move_prompt(state, "b", legal, memory)
        self.assertIn("Your strategic memory from previous turns:", prompt)
        self.assertIn("1. Opening strategy: 占角", prompt)
        self.assertIn("3. Current objective: 连接左下", prompt)
        self.assertNotIn("no strategic memory yet", prompt)

    def test_normalize_keeps_known_fields_and_truncates(self):
        memory = normalize_memory({"opening": "  占角  ", "unknown": "x",
                                   "objective": "长" * 400, "plan": 5})
        self.assertEqual(set(memory), {"opening", "objective"})
        self.assertEqual(memory["opening"], "占角")
        self.assertEqual(len(memory["objective"]), 240)

    def test_plain_string_becomes_the_objective(self):
        self.assertEqual(normalize_memory("守住右边"), {"objective": "守住右边"})

    def test_invalid_memory_is_ignored_and_old_one_survives(self):
        conv = Conversation("b", "m")
        conv.update_memory({"opening": "占角"})
        self.assertEqual(conv.memory, {"opening": "占角"})
        conv.update_memory(None)
        conv.update_memory({"opening": ""})
        self.assertEqual(conv.memory, {"opening": "占角"})

    def test_memory_survives_a_compaction_as_frozen_summary(self):
        conv = Conversation("b", "m")
        conv.update_memory({"objective": "经营中腹"})
        conv.accept("旧盘面", "{}", "", CONTEXT_RESET_TOKENS + 1)
        messages = conv.prepare("新盘面")
        self.assertEqual(conv.resets, 1)
        self.assertEqual(conv.history, [])
        self.assertEqual(conv.memory, {"objective": "经营中腹"})
        # 战略记忆已冻结进固定前缀的第二条 system 消息。
        self.assertEqual(messages[0], {"role": "system", "content": MOVE_SYSTEM})
        self.assertEqual(messages[1]["role"], "system")
        self.assertIn(SUMMARY_PREFIX, messages[1]["content"])
        self.assertIn("经营中腹", messages[1]["content"])
        self.assertEqual(messages[-1], {"role": "user", "content": "新盘面"})

    def test_memory_is_persisted(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ConversationStore(Path(temp))
            conv = Conversation("w", "m")
            conv.update_memory({"threats": "白可能侵入下边"})
            store.save("live-9", {"w": conv})
            self.assertEqual(store.get("live-9", "w", "m").memory,
                             {"threats": "白可能侵入下边"})


class ConversationTests(unittest.TestCase):
    def test_history_keeps_reasoning_and_grows(self):
        conv = Conversation("b", "deepseek:deepseek-flash")
        first = conv.prepare("第一回合")
        # 固定前缀 (system) + 本轮盘面。
        self.assertEqual(first[0], {"role": "system", "content": MOVE_SYSTEM})
        self.assertEqual(first[-1], {"role": "user", "content": "第一回合"})
        conv.accept("第一回合", '{"move":"D4"}', "先占角", 1200)
        second = conv.prepare("第二回合")
        self.assertEqual([item["role"] for item in second],
                         ["system", "user", "assistant", "user"])
        self.assertEqual(second[2]["reasoning_content"], "先占角")
        self.assertEqual(conv.turns(), 1)
        # 前缀逐字稳定: 上一轮发出的整串就是这一轮的前缀 (可吃前缀缓存)。
        self.assertEqual(second[:len(first)], first)

    def test_frozen_summary_stays_until_next_compaction(self):
        conv = Conversation("b", "m", reset_tokens=1000)
        conv.update_memory({"objective": "先守角"})
        conv.accept("盘面一", "{}", "", 1001)
        compacted = conv.prepare("盘面二")
        self.assertIn("先守角", compacted[1]["content"])
        conv.update_memory({"objective": "再经营中腹"})
        conv.accept("盘面二", "{}", "", 10)
        again = conv.prepare("盘面三")
        # 摘要已冻结: 新记忆只在模型自己的回复/动态提示词里, 不改前缀。
        self.assertIn("先守角", again[1]["content"])
        self.assertNotIn("再经营中腹", again[1]["content"])
        self.assertEqual(again[0], compacted[0])

    def test_compaction_when_estimate_exceeds_limit(self):
        conv = Conversation("w", "m")
        conv.accept("旧回合", "{}", "", CONTEXT_RESET_TOKENS + 1)
        messages = conv.prepare("新回合")
        # 逐字尾巴已丢弃, 只剩固定前缀 + 本轮盘面; 总回合数不回退。
        self.assertEqual(messages, [{"role": "system", "content": MOVE_SYSTEM},
                                    {"role": "user", "content": "新回合"}])
        self.assertEqual(conv.resets, 1)
        self.assertEqual(conv.turns(), 1)
        self.assertEqual(conv.history, [])

    def test_custom_reset_threshold_from_settings(self):
        # 设置页把压缩阈值调到 1000: 远低于默认 250k 也照样在 prepare 时压缩。
        conv = Conversation("b", "m", reset_tokens=1000)
        conv.accept("旧回合", "{}", "", 1001)
        messages = conv.prepare("新回合")
        self.assertEqual(messages[-1], {"role": "user", "content": "新回合"})
        self.assertEqual(conv.resets, 1)
        self.assertEqual(conv.turns(), 1)
        self.assertEqual(conv.reset_tokens, 1000)

    def test_reset_keeps_only_the_new_prompt(self):
        conv = Conversation("b", "m")
        for index in range(3):
            conv.accept(f"第{index}回合", "{}", "")
        self.assertGreater(conv.tokens(), 0)
        conv.reset()
        self.assertEqual(conv.history, [])
        self.assertEqual(conv.prepare("新的")[-1]["content"], "新的")

    def test_round_trip_through_the_store(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ConversationStore(Path(temp))
            conv = Conversation("b", "model-a")
            conv.accept("盘面", '{"move":"D4"}', "想法", 900)
            conv.summary_text = "3. Current objective: 先守角"
            store.save("live-1", {"b": conv})
            loaded = store.get("live-1", "b", "model-a")
            self.assertEqual(loaded.turns(), 1)
            self.assertEqual(loaded.history[1]["reasoning_content"], "想法")
            # 冻结摘要与累计回合数落盘重建后不变 (前缀可跨重启逐字复用)。
            self.assertEqual(loaded.summary_text, "3. Current objective: 先守角")
            self.assertEqual(loaded.prepare("下一回合")[1]["content"],
                             SUMMARY_PREFIX + "3. Current objective: 先守角")
            # 换模型 → 历史作废, 重新开一份
            fresh = store.get("live-1", "b", "model-b")
            self.assertEqual(fresh.turns(), 0)
            store.drop("live-1")
            self.assertEqual(store.load("live-1"), {})


class ConversationTurnTests(unittest.TestCase):
    def setUp(self):
        game = Game(9)
        game.play("E5")
        self.state = dict(game.state_dict(), game={"kind": "llm", "human_color": "b"},
                          version=7, can_play=True)
        self.api = Mock()
        self.api.observe.return_value = {"version": 7}
        self.api.play.return_value = {"ok": True}
        self.client = Mock()
        self.client.total_tokens = 0
        self.conv = Conversation("w", "m")

    def answer(self, move, reasoning="想了一下"):
        self.client.ask_turn.return_value = {
            "answer": {"move": move}, "content": json.dumps({"move": move}),
            "reasoning": reasoning, "error": None}

    def test_turn_appends_both_sides_to_the_history(self):
        self.answer("D4")
        play_turn(self.api, self.client, "w", "token", self.state, conversation=self.conv)
        self.assertEqual(len(self.conv.history), 2)
        self.assertIn("Legal moves", self.conv.history[0]["content"])
        self.assertEqual(self.conv.history[1]["reasoning_content"], "想了一下")
        self.api.play.assert_called_once()

    def test_illegal_move_is_retried_with_the_same_board(self):
        self.client.ask_turn.side_effect = [
            {"answer": {"move": "E5"}, "content": '{"move":"E5"}', "reasoning": "", "error": None},
            {"answer": {"move": "D4"}, "content": '{"move":"D4"}', "reasoning": "", "error": None},
        ]
        play_turn(self.api, self.client, "w", "token", self.state, conversation=self.conv)
        self.assertEqual(self.client.ask_turn.call_count, 2)
        # 两次尝试都进了历史: 模型能看到自己刚才选了个被占的点
        self.assertEqual(len(self.conv.history), 4)
        self.assertEqual(self.api.play.call_args.args[0], "D4")
        # 第二次提示词必须带上作废原因, 而不是原样重发 (模型会复读同一手)。
        retry_prompt = self.client.ask_turn.call_args.args[0][-1]["content"]
        self.assertIn("Correction:", retry_prompt)
        self.assertIn("E5", retry_prompt)
        self.assertIn("合法着点", retry_prompt)

    def test_memory_from_the_answer_is_stored(self):
        self.client.ask_turn.return_value = {
            "answer": {"move": "D4", "memory": {"opening": "挂角", "plan": "伺机打入"}},
            "content": "{}", "reasoning": "", "error": None}
        play_turn(self.api, self.client, "w", "token", self.state, conversation=self.conv)
        self.assertEqual(self.conv.memory, {"opening": "挂角", "plan": "伺机打入"})
        # 下一回合的提示词带上这份记忆
        self.client.ask_turn.side_effect = [
            {"answer": {"move": "C3"}, "content": "{}", "reasoning": "", "error": None}]
        play_turn(self.api, self.client, "w", "token", self.state, conversation=self.conv)
        prompt = self.client.ask_turn.call_args.args[0][-1]["content"]
        self.assertIn("Opening strategy: 挂角", prompt)

    def test_two_illegal_moves_raise_without_playing(self):
        self.client.ask_turn.side_effect = [
            {"answer": {"move": "E5"}, "content": "", "reasoning": "", "error": None},
            {"answer": {"move": "E5"}, "content": "", "reasoning": "", "error": None},
        ]
        with self.assertRaises(GameError) as caught:
            play_turn(self.api, self.client, "w", "token", self.state, conversation=self.conv)
        # 最终报错带上每次作废的原因, 界面上能直接分辨是截断还是选错点。
        self.assertIn("模型两次提交均无效", str(caught.exception))
        self.assertEqual(str(caught.exception).count("E5"), 2)
        self.api.play.assert_not_called()

    def test_truncated_answer_is_kept_and_retry_explains_the_limit(self):
        # 输出上限截断: answer 为 None 且正文是半截 JSON; 半截原文与推理
        # 都要留进历史, 第二次提示词说明触了上限并要求简短作答。
        self.client.ask_turn.side_effect = [
            {"answer": None, "content": '{"move":"D4"', "reasoning": "长推理",
             "error": "OpenCode Go 达到输出上限，未完成作答"},
            {"answer": {"move": "D4"}, "content": '{"move":"D4"}', "reasoning": "", "error": None},
        ]
        play_turn(self.api, self.client, "w", "token", self.state, conversation=self.conv)
        self.assertEqual(len(self.conv.history), 4)
        self.assertEqual(self.conv.history[1]["content"], '{"move":"D4"')
        self.assertEqual(self.conv.history[1]["reasoning_content"], "长推理")
        retry_prompt = self.client.ask_turn.call_args.args[0][-1]["content"]
        self.assertIn("达到输出上限", retry_prompt)
        self.assertEqual(self.api.play.call_args.args[0], "D4")

    def test_two_truncations_report_both_limits(self):
        self.client.ask_turn.side_effect = [
            {"answer": None, "content": "", "reasoning": "长推理",
             "error": "OpenCode Go 达到输出上限，未完成作答"},
            {"answer": None, "content": '{"move":"D4"', "reasoning": "长推理",
             "error": "OpenCode Go 达到输出上限，未完成作答"},
        ]
        with self.assertRaises(GameError) as caught:
            play_turn(self.api, self.client, "w", "token", self.state, conversation=self.conv)
        self.assertEqual(str(caught.exception).count("达到输出上限"), 2)
        self.api.play.assert_not_called()


if __name__ == "__main__":
    unittest.main()
