"""教练 agent (llmboard.coach_agent) 与工具调用客户端的测试：不联网。"""

import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from llmboard.ai import ModelClient, ModelOutputError
from llmboard.ai_web import Studio, QuizLog
from llmboard.coach_agent import CoachAgent, NOTE_DIR, SYSTEM_PROMPT, TOOLS
from llmboard.coach_session import (CLEARED, CoachSessionStore, compact, estimate_tokens,
                                    needs_compaction, prefix_tokens, prune_tool_outputs,
                                    sanitize, tokens_of)
from llmboard.game import GameError
from llmboard.records import RecordLibrary
from llmboard.server import Handler, Hub, _Httpd
from test_lobby import eventually
from test_records import SGF, FakeEngine


class FakeQuiz:
    """最小答题记录源, 与 QuizLog 的读接口一致。"""

    def __init__(self, rows):
        self.rows = list(rows)

    def attempts(self, filters=None, limit=30):
        filters = filters or {}
        rows = [row for row in self.rows
                if all(not filters.get(key) or row.get(key) == filters[key]
                       for key in ("topic", "rank", "status"))]
        return rows[-limit:]

    def stats(self, filters=None):
        filters = filters or {}
        rows = [row for row in self.rows
                if all(not filters.get(key) or row.get(key) == filters[key]
                       for key in ("topic", "rank", "status"))]
        correct = sum(row.get("status") == "correct" for row in rows)
        return {"total": len(rows), "correct": correct,
                "accuracy": (correct / len(rows)) if rows else None,
                "topics": [], "units": []}


QUIZ_ROWS = [
    {"id": "q1", "topic": "布局", "rank": "18k", "status": "correct", "move": "D4"},
    {"id": "q2", "topic": "布局", "rank": "18k", "status": "wrong", "move": "C3"},
    {"id": "q3", "topic": "死活", "rank": "18k", "status": "illegal", "move": "Z9"},
]


class ScriptedClient:
    """按脚本依次返回 assistant 消息, 并记录每次请求。"""

    def __init__(self, turns):
        self.turns = list(turns)
        self.requests = []

    def chat(self, messages, max_tokens, tools=None, tool_choice="auto", plain=False):
        self.requests.append({"messages": [dict(m) for m in messages], "tools": tools, "plain": plain})
        if not self.turns:
            raise AssertionError("脚本已用尽, agent 仍在请求模型")
        return {"message": self.turns.pop(0), "finish_reason": "stop"}

    def usage(self):
        return {"api_calls": len(self.requests), "reported_total_tokens": 0}


def call(name, args, call_id="c1"):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.records = RecordLibrary(self.root)
        self.record = self.records.add_upload(SGF, "对局.sgf")
        self.records.save_meta(self.record["id"], {"platform": "星阵", "my_color": "b", "mine": "1"})
        self.records.analyze(self.record["id"], FakeEngine(), visits=50)

    def agent(self, turns, max_steps=6, quiz=None):
        client = ScriptedClient(turns)
        return CoachAgent(self.records, self.root, client, quiz=quiz, max_steps=max_steps), client

    def test_tools_are_declared_with_schemas(self):
        names = [tool["function"]["name"] for tool in TOOLS]
        self.assertEqual(names, ["list_records", "get_review", "get_stats",
                                 "get_attempts", "get_training_stats", "write_note",
                                 "query_knowledge_graph"])
        for tool in TOOLS:
            self.assertEqual(tool["type"], "function")
            self.assertIsInstance(tool["function"]["parameters"], dict)

    def test_reads_records_then_answers(self):
        agent, client = self.agent([
            {"role": "assistant", "content": "", "tool_calls": [call("list_records", {})]},
            {"role": "assistant", "content": "你的布局阶段一选率偏低。"},
        ])
        result = agent.run("我最近下得怎么样？")
        self.assertEqual(result["answer"], "你的布局阶段一选率偏低。")
        self.assertEqual([step["tool"] for step in result["steps"]], ["list_records"])
        self.assertTrue(result["steps"][0]["ok"])
        self.assertEqual(result["notes"], [])
        self.assertEqual(client.requests[0]["tools"], TOOLS)
        self.assertEqual(client.requests[0]["messages"][0]["role"], "system")
        tool_message = client.requests[1]["messages"][-1]
        self.assertEqual(tool_message["role"], "tool")
        self.assertEqual(tool_message["tool_call_id"], "c1")
        payload = json.loads(tool_message["content"])
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["records"][0]["platform"], "星阵")
        self.assertEqual(payload["records"][0]["sides"]["b"]["top1_rate"], 1.0)
        self.assertEqual(payload["records"][0]["sides"]["w"]["moves"], 1)

    def test_get_review_returns_sides_curve_and_worst_moves(self):
        agent, client = self.agent([
            {"role": "assistant", "content": "",
             "tool_calls": [call("get_review", {"id": self.record["id"], "worst": 5})]},
            {"role": "assistant", "content": "第 1 手就是 perfect。"},
        ])
        agent.run("这盘哪里下得不好？")
        payload = json.loads(client.requests[1]["messages"][-1]["content"])
        self.assertTrue(payload["analyzed"])
        self.assertEqual(payload["engine"], "fake.bin.gz")
        self.assertEqual(payload["sides"]["b"]["perfect"], 1)
        self.assertEqual(len(payload["curve"]), 3)
        self.assertEqual(payload["worst"], [])
        self.assertNotIn("moves", payload)

    def test_get_review_can_slice_moves(self):
        agent, client = self.agent([
            {"role": "assistant", "content": "",
             "tool_calls": [call("get_review", {"id": self.record["id"], "from_move": 2, "to_move": 2})]},
            {"role": "assistant", "content": "第 2 手是 perfect。"},
        ])
        agent.run("第 2 手怎么样？")
        payload = json.loads(client.requests[1]["messages"][-1]["content"])
        self.assertEqual([row["n"] for row in payload["moves"]], [2])

    def test_get_review_reports_unanalyzed_record(self):
        fresh = self.records.add_upload(SGF, "新棋谱.sgf")
        agent, client = self.agent([
            {"role": "assistant", "content": "", "tool_calls": [call("get_review", {"id": fresh["id"]})]},
            {"role": "assistant", "content": "这盘还没复盘。"},
        ])
        agent.run("这盘怎么样？")
        payload = json.loads(client.requests[1]["messages"][-1]["content"])
        self.assertFalse(payload["analyzed"])
        self.assertIn("复盘", payload["error"])
        self.assertTrue(agent.run is not None)

    def test_get_stats_aggregates(self):
        agent, client = self.agent([
            {"role": "assistant", "content": "", "tool_calls": [call("get_stats", {})]},
            {"role": "assistant", "content": "整体一选率 100%。"},
        ])
        agent.run("总体数据如何？")
        payload = json.loads(client.requests[1]["messages"][-1]["content"])
        self.assertEqual(payload["analyzed"], 1)
        self.assertEqual(payload["top1_rate"], 1.0)
        self.assertEqual(payload["moves"], 1)

    def test_scope_filters_are_applied(self):
        agent, client = self.agent([
            {"role": "assistant", "content": "", "tool_calls": [call("list_records", {})]},
            {"role": "assistant", "content": "没有符合条件的棋谱。"},
        ])
        agent.run("野狐上的棋怎么样？", scope={"platform": "野狐"})
        payload = json.loads(client.requests[1]["messages"][-1]["content"])
        self.assertEqual(payload["count"], 0)

    def test_write_note_saves_markdown_inside_note_dir(self):
        agent, client = self.agent([
            {"role": "assistant", "content": "",
             "tool_calls": [call("write_note", {"filename": "复盘总结",
                                                "content": "# 复盘\n\n第 1 手 perfect。"})]},
            {"role": "assistant", "content": "已写入笔记。"},
        ])
        result = agent.run("帮我把结论记下来")
        self.assertEqual(result["notes"], ["player_runs/coach/复盘总结.md"])
        path = self.root.joinpath(*NOTE_DIR, "复盘总结.md")
        self.assertTrue(path.is_file())
        self.assertIn("第 1 手 perfect。", path.read_text(encoding="utf-8"))
        self.assertTrue(result["steps"][0]["ok"])

    def test_write_note_refuses_path_traversal_and_empty_content(self):
        agent, client = self.agent([
            {"role": "assistant", "content": "", "tool_calls": [
                call("write_note", {"filename": "../../evil", "content": "x"}, "c1"),
                call("write_note", {"filename": "空", "content": "   "}, "c2"),
                call("write_note", {"filename": "ok", "content": "正文"}, "c3"),
            ]},
            {"role": "assistant", "content": "目录名被清理了, 空内容被拒绝。"},
        ])
        result = agent.run("写笔记")
        self.assertEqual(result["notes"], ["player_runs/coach/evil.md", "player_runs/coach/ok.md"])
        self.assertEqual([step["ok"] for step in result["steps"]], [True, False, True])
        self.assertFalse((self.root / "evil.md").exists())
        self.assertFalse((self.root.parent / "evil.md").exists())
        self.assertTrue(self.root.joinpath(*NOTE_DIR, "evil.md").is_file())

    def test_unknown_tool_and_bad_arguments_are_reported_to_the_model(self):
        agent, client = self.agent([
            {"role": "assistant", "content": "", "tool_calls": [
                call("delete_everything", {}, "c1"),
                {"id": "c2", "type": "function", "function": {"name": "get_stats", "arguments": "{"}},
            ]},
            {"role": "assistant", "content": "我只能读棋谱和写笔记。"},
        ])
        result = agent.run("把棋谱删了")
        self.assertEqual([step["ok"] for step in result["steps"]], [False, False])
        self.assertIn("未知工具", client.requests[1]["messages"][-2]["content"])
        self.assertIn("JSON", client.requests[1]["messages"][-1]["content"])

    def test_step_budget_is_enforced(self):
        turn = {"role": "assistant", "content": "",
                "tool_calls": [call("get_stats", {})]}
        agent, _ = self.agent([turn, turn, turn], max_steps=2)
        with self.assertRaises(GameError):
            agent.run("一直查下去")

    def test_empty_answer_is_rejected(self):
        agent, _ = self.agent([{"role": "assistant", "content": "   "}])
        with self.assertRaises(ModelOutputError):
            agent.run("你好")

    def test_quiz_tools_read_attempts_and_stats(self):
        agent, client = self.agent([
            {"role": "assistant", "content": "",
             "tool_calls": [call("get_attempts", {"status": "wrong"}, "c1"),
                            call("get_training_stats", {}, "c2")]},
            {"role": "assistant", "content": "布局错了一道。"},
        ], quiz=FakeQuiz(QUIZ_ROWS))
        result = agent.run("习题错在哪？")
        self.assertEqual([step["tool"] for step in result["steps"]],
                         ["get_attempts", "get_training_stats"])
        attempts = json.loads(client.requests[1]["messages"][-2]["content"])
        self.assertEqual(attempts["count"], 1)
        self.assertEqual(attempts["attempts"][0]["id"], "q2")
        stats = json.loads(client.requests[1]["messages"][-1]["content"])
        self.assertEqual(stats["total"], 3)
        self.assertEqual(stats["correct"], 1)

    def test_quiz_tools_report_missing_source(self):
        agent, client = self.agent([
            {"role": "assistant", "content": "",
             "tool_calls": [call("get_training_stats", {})]},
            {"role": "assistant", "content": "没有习题记录。"},
        ])
        result = agent.run("习题怎么样？")
        payload = json.loads(client.requests[1]["messages"][-1]["content"])
        self.assertIn("习题", payload["error"])
        self.assertFalse(result["steps"][0]["ok"])

    def test_system_prompt_is_stable_and_scope_goes_to_user_tail(self):
        agent, client = self.agent([{"role": "assistant", "content": "好的。"}])
        agent.run("我执黑的棋怎么样？", scope={"platform": "星阵", "my_color": "b"})
        sent = client.requests[0]["messages"]
        self.assertEqual(sent[0], {"role": "system", "content": SYSTEM_PROMPT})
        self.assertEqual(sent[-1]["role"], "user")
        self.assertIn("本轮筛选", sent[-1]["content"])
        self.assertIn("平台=星阵", sent[-1]["content"])
        self.assertIn("我执=黑", sent[-1]["content"])
        self.assertNotIn("星阵", SYSTEM_PROMPT)

    def test_history_and_summary_are_prefixed(self):
        history = [{"role": "user", "content": "上一轮问题"},
                   {"role": "assistant", "content": "上一轮结论"}]
        agent, client = self.agent([{"role": "assistant", "content": "这一轮结论"}])
        result = agent.run("继续", history=history, summary="- 问：更早的问题")
        sent = client.requests[0]["messages"]
        self.assertEqual([message["role"] for message in sent],
                         ["system", "system", "user", "assistant", "user"])
        self.assertIn("更早的问题", sent[1]["content"])
        self.assertEqual(sent[2:4], history)
        self.assertEqual(result["messages"][0]["content"], "继续")
        self.assertEqual(result["messages"][-1]["content"], "这一轮结论")

    def test_returned_turn_messages_carry_steps(self):
        agent, _ = self.agent([
            {"role": "assistant", "content": "", "tool_calls": [call("get_stats", {})]},
            {"role": "assistant", "content": "结论"},
        ])
        result = agent.run("看看数据")
        self.assertEqual([message["role"] for message in result["messages"]],
                         ["user", "assistant", "tool", "assistant"])
        self.assertEqual(result["messages"][1]["steps"],
                         [{"tool": "get_stats", "args": {}, "ok": True}])


class ContextWindowTests(unittest.TestCase):
    @staticmethod
    def history(turns, size=600):
        messages = []
        for index in range(turns):
            messages.append({"role": "user", "content": "问题%d " % index + "x" * 40})
            messages.append({"role": "assistant", "content": "", "steps": [
                {"tool": "get_stats", "args": {}, "ok": True}],
                "tool_calls": [{"id": "c%d" % index, "type": "function",
                                "function": {"name": "get_stats", "arguments": "{}"}}]})
            messages.append({"role": "tool", "tool_call_id": "c%d" % index, "content": "y" * size})
            messages.append({"role": "assistant", "content": "结论%d " % index + "z" * 100})
        return messages

    def test_sanitize_drops_orphan_tool_results(self):
        messages = [
            {"role": "user", "content": "问"},
            {"role": "tool", "tool_call_id": "ghost", "content": "{}"},
            {"role": "assistant", "content": "答", "steps": [{"tool": "get_stats", "args": {}, "ok": True}]},
        ]
        self.assertEqual(sanitize(messages), [
            {"role": "user", "content": "问"}, {"role": "assistant", "content": "答"}])

    def test_sanitize_drops_unanswered_tool_call(self):
        messages = [
            {"role": "user", "content": "问"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "get_stats", "arguments": "{}"}}]},
        ]
        self.assertEqual(sanitize(messages), [{"role": "user", "content": "问"}])

    def test_sanitize_keeps_reasoning_content(self):
        # DeepSeek 思考模式带 tools 时推理原文必须随历史回传。
        messages = [
            {"role": "user", "content": "问"},
            {"role": "assistant", "content": "", "reasoning_content": "先查数据。",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "get_stats", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "{}"},
            {"role": "assistant", "content": "答", "reasoning_content": "数据够了。"},
        ]
        clean = sanitize(messages)
        self.assertEqual(clean[1]["reasoning_content"], "先查数据。")
        self.assertEqual(clean[3]["reasoning_content"], "数据够了。")

    def test_prune_clears_old_tool_outputs_and_keeps_recent_turns(self):
        messages = self.history(6)
        pruned, saved = prune_tool_outputs(messages, protect=100, minimum=10)
        self.assertGreater(saved, 0)
        tool_rows = [row for row in pruned if row.get("role") == "tool"]
        self.assertEqual([row["content"] for row in tool_rows[-2:]], ["y" * 600, "y" * 600])
        self.assertTrue(all(row["content"] == CLEARED for row in tool_rows[:-2]))
        self.assertEqual([row["tool_call_id"] for row in tool_rows],
                         ["c%d" % index for index in range(6)])

    def test_prune_skips_when_savings_are_small(self):
        messages = self.history(6)
        pruned, saved = prune_tool_outputs(messages, protect=100, minimum=10 ** 9)
        self.assertEqual(saved, 0)
        self.assertIs(pruned, messages)

    def test_prune_is_idempotent(self):
        messages = self.history(6)
        pruned, _ = prune_tool_outputs(messages, protect=100, minimum=10)
        again, saved = prune_tool_outputs(pruned, protect=100, minimum=10)
        self.assertEqual(saved, 0)
        self.assertEqual(again, pruned)

    def test_needs_compaction_uses_token_budget(self):
        messages = self.history(3)
        used = tokens_of(messages)
        self.assertTrue(needs_compaction(messages, "", trigger=used))
        self.assertFalse(needs_compaction(messages, "", trigger=used + 1))

    def test_compact_asks_model_and_keeps_tail(self):
        messages = self.history(8)
        client = ScriptedClient([{"role": "assistant", "content": "## 目标\n- 提升布局"}])
        packed = compact(messages, "", client, keep=400)
        self.assertEqual(packed["mode"], "model")
        self.assertEqual(packed["summary"], "## 目标\n- 提升布局")
        self.assertGreater(packed["dropped"], 0)
        self.assertEqual(packed["messages"][-1], messages[-1])
        self.assertEqual(packed["messages"][0]["role"], "user")
        self.assertTrue(client.requests[0]["plain"])
        self.assertIsNone(client.requests[0]["tools"])
        self.assertEqual(client.requests[0]["messages"][-1]["role"], "user")
        self.assertIn("检查点摘要", client.requests[0]["messages"][-1]["content"])

    def test_compact_updates_existing_checkpoint(self):
        messages = self.history(8)
        client = ScriptedClient([{"role": "assistant", "content": "## 目标\n- 新的目标"}])
        packed = compact(messages, "## 目标\n- 旧目标", client, keep=400)
        first = client.requests[0]["messages"][0]
        self.assertEqual(first["role"], "system")
        self.assertIn("旧目标", first["content"])
        self.assertIn("合并", client.requests[0]["messages"][-1]["content"])
        self.assertEqual(packed["summary"], "## 目标\n- 新的目标")

    def test_compact_dropped_counts_messages_and_keeps_suffix(self):
        messages = self.history(8)
        client = ScriptedClient([{"role": "assistant", "content": "摘要"}])
        packed = compact(messages, "", client, keep=400)
        self.assertGreater(packed["dropped"], 0)
        self.assertEqual(len(packed["messages"]), len(messages) - packed["dropped"])
        self.assertEqual(messages[packed["dropped"]:], packed["messages"])

    def test_compact_reuses_agent_prefix_for_cache(self):
        messages = self.history(8)
        prefix = [{"role": "system", "content": "教练指令"},
                  {"role": "system", "content": "此前对话摘要（已压缩）：\n## 目标\n- 旧"}]
        client = ScriptedClient([{"role": "assistant", "content": "## 目标\n- 新"}])
        compact(messages, "## 目标\n- 旧", client, keep=400, prefix=prefix)
        sent = client.requests[0]["messages"]
        self.assertEqual(sent[:2], prefix)
        self.assertEqual(sent[2], messages[0])

    def test_compact_falls_back_when_model_fails(self):
        class Broken:
            def chat(self, *args, **kwargs):
                raise GameError("接口不可用")

        messages = self.history(8)
        packed = compact(messages, "", Broken(), keep=400)
        self.assertEqual(packed["mode"], "fallback")
        self.assertIn("问：问题0", packed["summary"])
        self.assertGreater(packed["dropped"], 0)

    def test_compact_keeps_single_turn_untouched(self):
        messages = self.history(1)
        packed = compact(messages, "", ScriptedClient([]), keep=1)
        self.assertEqual(packed["dropped"], 0)
        self.assertEqual(packed["messages"], messages)

    def test_prefix_tokens_excludes_last_user_turn(self):
        messages = [{"role": "user", "content": "a" * 10},
                    {"role": "assistant", "content": "b" * 20},
                    {"role": "user", "content": "c" * 30}]
        self.assertEqual(prefix_tokens(messages), estimate_tokens("a" * 10) + estimate_tokens("b" * 20))


class SessionStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = CoachSessionStore(self.root)

    def test_create_list_get_rename_delete(self):
        session = self.store.create({"platform": "星阵"})
        self.assertTrue(session["id"].startswith("c-"))
        self.assertEqual(self.store.list()["sessions"][0]["id"], session["id"])
        self.assertEqual(self.store.get(session["id"])["scope"], {"platform": "星阵"})
        renamed = self.store.rename(session["id"], "布局复盘")
        self.assertEqual(renamed["title"], "布局复盘")
        self.assertEqual(self.store.delete(session["id"])["removed"], session["id"])
        self.assertEqual(self.store.list()["sessions"], [])
        with self.assertRaises(GameError):
            self.store.get(session["id"])

    def test_append_extends_and_titles_from_first_question(self):
        session = self.store.create()
        turn = [{"role": "user", "content": "我最近布局阶段丢目最多，帮我总结并写一份训练计划"}]
        saved = self.store.append(session["id"], turn, summary="")
        self.assertEqual(saved["messages"], turn)
        self.assertTrue(saved["title"].startswith("我最近布局阶段丢目最多"))
        again = self.store.append(session["id"], [{"role": "assistant", "content": "好"}])
        self.assertEqual(len(again["messages"]), 2)

    def test_append_with_history_replaces_compacted_turns(self):
        session = self.store.create()
        self.store.append(session["id"], [{"role": "user", "content": "一"},
                                          {"role": "assistant", "content": "1"}])
        kept = [{"role": "user", "content": "二"}]
        saved = self.store.append(session["id"], [{"role": "assistant", "content": "2"}],
                                  history=kept, summary="- 问：一", compactions=1)
        self.assertEqual([row["content"] for row in saved["messages"]], ["二", "2"])
        self.assertEqual(saved["summary"], "- 问：一")
        self.assertEqual(saved["compactions"], 1)

    def test_append_tracks_compaction_boundary(self):
        session = self.store.create()
        history = [{"role": "user", "content": "一"}, {"role": "assistant", "content": "1"}]
        self.store.append(session["id"], history, summary="## 目标\n- 一")
        saved = self.store.append(session["id"], [{"role": "user", "content": "二"}],
                                  history=history, compacted=2)
        self.assertEqual(saved["compacted"], 2)
        self.assertEqual([row["content"] for row in saved["messages"]], ["一", "1", "二"])
        clamped = self.store.append(session["id"], [{"role": "assistant", "content": "2"}],
                                    compacted=99)
        self.assertEqual(clamped["compacted"], len(clamped["messages"]))

    def test_rename_rejects_empty_title(self):
        session = self.store.create()
        with self.assertRaises(GameError):
            self.store.rename(session["id"], "  ")


class ChatPayloadTests(unittest.TestCase):
    def test_tools_drop_json_object_response_format(self):
        client = ModelClient("deepseek", key="sk-test", model="deepseek-flash", effort="none")
        payload = client._payload([{"role": "user", "content": "hi"}], 100)
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        client._payload = lambda messages, max_tokens, stream=False: payload
        captured = {}

        def fake_request(path, body):
            captured.update(body)
            raise AssertionError("不应真的发请求")

        client._request = fake_request
        with self.assertRaises(AssertionError):
            client.chat([{"role": "user", "content": "hi"}], 100, tools=TOOLS)
        self.assertNotIn("response_format", captured)
        self.assertEqual(captured["tools"], TOOLS)
        self.assertEqual(captured["tool_choice"], "auto")

    def test_chat_returns_assistant_message(self):
        client = ModelClient("openai", key="sk-test", model="gpt-x", base_url="https://example.test")

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return json.dumps({"choices": [{"message": {"role": "assistant", "content": "ok"},
                                               "finish_reason": "stop"}],
                                   "usage": {"total_tokens": 7}}).encode()

        client._request = lambda path, body: Response()
        client._opener = None
        result = client.chat([{"role": "user", "content": "hi"}], 50)
        self.assertEqual(result["message"]["content"], "ok")
        self.assertEqual(result["finish_reason"], "stop")
        self.assertEqual(client.total_tokens, 7)

    def test_chat_rejects_broken_packet(self):
        client = ModelClient("openai", key="sk-test", model="gpt-x", base_url="https://example.test")

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b'{"choices": []}'

        client._request = lambda path, body: Response()
        client._opener = None
        with self.assertRaises(ModelOutputError):
            client.chat([{"role": "user", "content": "hi"}], 50)


class AgentApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(Path(__file__).resolve().parent / "benchmarks", self.root / "benchmarks")
        self.hub = Hub(self.root, state_file=False)
        self.hub.engine = FakeEngine()
        handler = type("TestCoachHandler", (Handler,), {"hub": self.hub, "web_root": Path(__file__).resolve().parent / "web"})
        self.server = _Httpd(("127.0.0.1", 0), handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join()

    def call(self, path="", data=None):
        headers = {"Content-Type": "application/json"} if data is not None else {}
        body = json.dumps(data).encode() if data is not None else None
        with urlopen(Request(self.origin + "/api/ai" + path, body, headers), timeout=20) as response:
            return json.load(response)

    def ask(self, body, turns, keep=False):
        client = ScriptedClient(turns)
        with patch.object(Studio, "_client", return_value=client), \
                patch.object(Studio, "_config", return_value={"model": "deepseek:deepseek-flash",
                                                              "effort": "low"}):
            result = self.call("/coach/agent", body)
        return (result, client) if keep else result

    def test_agent_reads_review_and_writes_note(self):
        record = self.call("/records/upload", {"text": SGF, "filename": "对局.sgf"})
        self.call("/records/meta", {"id": record["id"], "mine": "1", "my_color": "b"})
        job = self.call("/records/analyze", {"ids": [record["id"]], "visits": 50})
        eventually(lambda: self.call("/records-jobs/" + job["job"])["status"] == "complete")
        result = self.ask({"question": "帮我总结这盘并记下来"}, [
            {"role": "assistant", "content": "",
             "tool_calls": [call("get_review", {"id": record["id"]})]},
            {"role": "assistant", "content": "",
             "tool_calls": [call("write_note", {"filename": "总结", "content": "# 总结\n\n两盘都是 perfect。"})]},
            {"role": "assistant", "content": "已写入 player_runs/coach/总结.md。"},
        ])
        self.assertEqual(result["answer"], "已写入 player_runs/coach/总结.md。")
        self.assertEqual([step["tool"] for step in result["steps"]], ["get_review", "write_note"])
        self.assertEqual(result["notes"], ["player_runs/coach/总结.md"])
        self.assertEqual(result["model_config"]["model"], "deepseek:deepseek-flash")
        self.assertTrue(self.root.joinpath(*NOTE_DIR, "总结.md").is_file())

    def test_agent_requires_question_and_records(self):
        with self.assertRaises(HTTPError) as short:
            self.call("/coach/agent", {"question": "好"})
        self.assertEqual(short.exception.code, 400)
        with self.assertRaises(HTTPError) as empty:
            self.call("/coach/agent", {"question": "我下得怎么样？"})
        self.assertEqual(empty.exception.code, 400)

    def test_sessions_keep_history_between_questions(self):
        record = self.call("/records/upload", {"text": SGF, "filename": "对局.sgf"})
        self.call("/records/meta", {"id": record["id"], "mine": "1"})
        first, _ = self.ask({"question": "我最近怎么样"}, [
            {"role": "assistant", "content": "整体一般。"}], keep=True)
        sid = first["session"]["id"]
        self.assertEqual(len(first["session"]["messages"]), 2)
        self.assertEqual(first["context"]["turns"], 1)
        second, client = self.ask({"question": "那布局呢", "session": sid}, [
            {"role": "assistant", "content": "布局偏弱。"}], keep=True)
        self.assertEqual(second["session"]["id"], sid)
        self.assertEqual(len(second["session"]["messages"]), 4)
        sent = client.requests[0]["messages"]
        self.assertEqual([message["role"] for message in sent],
                         ["system", "user", "assistant", "user"])
        self.assertEqual(sent[1]["content"], "我最近怎么样")
        self.assertEqual(sent[3]["content"], "那布局呢")
        self.assertEqual(sent[0]["content"], SYSTEM_PROMPT)
        self.assertEqual(sent[1:3], first["session"]["messages"])
        listed = self.call("/coach/sessions")["sessions"]
        self.assertEqual(listed[0]["turns"], 2)
        self.assertEqual(listed[0]["title"], "我最近怎么样")

    def test_new_and_delete_session(self):
        created = self.call("/coach/sessions/new", {})
        sid = created["session"]["id"]
        self.assertEqual(self.call("/coach/session?id=" + sid)["session"]["id"], sid)
        self.call("/coach/sessions/rename", {"id": sid, "title": "布局专题"})
        self.assertEqual(self.call("/coach/session?id=" + sid)["session"]["title"], "布局专题")
        self.call("/coach/sessions/delete", {"id": sid})
        with self.assertRaises(HTTPError):
            self.call("/coach/session?id=" + sid)


if __name__ == "__main__":
    unittest.main()
