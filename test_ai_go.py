import json
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from llmboard.ai import TURN_MAX_TOKENS, DeepSeek, ModelClient, ModelOutputError, play_turn
from llmboard.ai_cli import _cli_client, add_ai_parser, commentary_facts
from llmboard.game import Game, GameError
from llmboard.go_bench import BENCH_MAX_TOKENS, GoBench


class BenchTests(unittest.TestCase):
    def setUp(self):
        self.bench = GoBench(Path(__file__).parent / "benchmarks" / "go-starter.json")

    def test_public_questions_omit_answers_and_tactical_hints(self):
        questions = self.bench.questions()
        encoded = json.dumps(questions)
        for key in ("answers", "sgf", "groups_in_atari", "ko"):
            self.assertNotIn(f'"{key}"', encoded)
        self.assertEqual(len(questions), 6)

    def test_grading_distinguishes_ko_occupied_wrong_and_missing(self):
        report = self.bench.score({"capture-center": "d3", "capture-edge-chain": "A2",
                                   "capture-two-chains": "D4", "ko-and-capture": "D4"})
        self.assertEqual(report["correct"], 1)
        self.assertEqual([r["status"] for r in report["results"]],
                         ["correct", "illegal", "unanswered", "wrong", "illegal", "unanswered"])
        self.assertIn("白棋", report["results"][1]["reason"])
        self.assertIn("劫", report["results"][4]["reason"])

    def test_bench_distinguishes_format_error_from_board_rejection(self):
        rows = self.bench.score({"capture-center": "take D3", "capture-edge-chain": "A10"})["results"]
        self.assertEqual(rows[0]["status"], "invalid_output")
        self.assertEqual(rows[0]["submitted"], "take D3")
        self.assertEqual(rows[1]["status"], "illegal")
        self.assertIn("越界", rows[1]["reason"])

    def test_bench_preserves_incomplete_reasoning_and_labels_followup_answer(self):
        base = self.bench.problems["capture-center"][0]
        bench = GoBench.from_problems("short", [base])
        client = Mock()
        client.ask_with_reasoning.return_value = (None, "partial thought", "达到输出上限")
        client.ask.return_value = {"move": "D3", "explanation": "完成提子"}
        row = bench.run(client, thought_stream=Mock())["results"][0]
        self.assertEqual(client.ask_with_reasoning.call_args.args[1], BENCH_MAX_TOKENS)
        self.assertEqual(row["status"], "correct")
        self.assertEqual(row["reasoning"], "partial thought")
        self.assertIn("另行补答", row["answer_note"])
        self.assertIn("partial thought", client.ask.call_args.args[0][1]["content"])


    def test_raised_token_cap_keeps_saved_benchmark_identity(self):
        # 调高输出上限不能让既有公共基准失效: 指纹不变、旧文件仍可载入。
        from llmboard.benchmarks import PROTOCOL, BenchmarkLibrary
        self.assertEqual(PROTOCOL["max_output_tokens"], 24_000)
        self.assertEqual(BENCH_MAX_TOKENS, 24_000)
        from tempfile import TemporaryDirectory
        from llmboard.benchmarks import definition
        starter = Path(__file__).parent / "benchmarks" / "go-starter.json"
        packet = definition("Starter", json.loads(starter.read_text(encoding="utf-8-sig"))["problems"])
        saved_id = "bench-f1d1f4560528ac29f3a511508fd3cea04fe41f6ee400e006657cebd1109d4fb2"
        packet["protocol"] = {**packet["protocol"], "max_output_tokens": 10_000}
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / "benchmarks" / "public"
            folder.mkdir(parents=True)
            (folder / (saved_id + ".json")).write_text(json.dumps(packet), encoding="utf-8")
            library = BenchmarkLibrary(Path(tmp))
        self.assertIn(saved_id, library.items)
        self.assertEqual(library.get(saved_id)["fingerprint"], saved_id.removeprefix("bench-"))
        # 旧协议 (10000) 的导出包仍可通过校验导入。
        self.assertEqual(packet["protocol"]["max_output_tokens"], 10_000)
        self.assertEqual(library.validate(packet)["id"], saved_id)

    def test_benchmark_category_defaults_to_topic_and_changes_identity(self):
        from llmboard.benchmarks import definition
        problems = json.loads((Path(__file__).parent / "benchmarks" / "go-starter.json")
                              .read_text(encoding="utf-8-sig"))["problems"][:2]
        base = definition("CatBench", problems)
        for problem in base["problems"]:
            self.assertEqual(problem["category"], problem["topic"])
        changed = json.loads(json.dumps(problems))
        changed[0]["category"] = "自定义分类甲"
        other = definition("CatBench", changed)
        self.assertNotEqual(other["id"], base["id"])
        self.assertEqual(other["problems"][0]["category"], "自定义分类甲")
        self.assertEqual(other["problems"][1]["category"], other["problems"][1]["topic"])
        # 与默认分类完全一致的基准保持旧指纹 (已存题库与历史报告不失效)。
        self.assertEqual(definition("CatBench", problems)["id"], base["id"])

    def test_score_breaks_down_by_category(self):
        report = self.bench.score({"capture-center": "d3", "capture-edge-chain": "A2",
                                   "capture-two-chains": "D4", "ko-and-capture": "D4"})
        expected_names = []
        for problem, _context, _answers in self.bench.problems.values():
            if problem["topic"] not in expected_names:
                expected_names.append(problem["topic"])
        self.assertEqual([cell["name"] for cell in report["categories"]], expected_names)
        self.assertEqual(sum(cell["total"] for cell in report["categories"]), report["total"])
        self.assertEqual(sum(cell["correct"] for cell in report["categories"]), report["correct"])
        for row in report["results"]:
            self.assertEqual(row["category"], row["topic"])


class ProviderThinkingTests(unittest.TestCase):
    def test_reasoning_stream_is_separate_from_final_answer_and_reports_usage(self):
        packets = [
            {"choices": [{"delta": {"reasoning_content": "先检查气"}, "finish_reason": None}]},
            {"choices": [{"delta": {"content": '{"move":"D4"}'}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"total_tokens": 27}},
        ]
        stream = b"".join(b"data: " + json.dumps(packet).encode() + b"\n\n" for packet in packets)
        client = DeepSeek(key="test-key")
        client._opener = Mock()
        client._opener.open.return_value = BytesIO(stream + b"data: [DONE]\n")
        chunks = []
        answer, thought, error = client.ask_with_reasoning([], 180, chunks.append)
        self.assertEqual((answer, thought, error), ({"move": "D4"}, "先检查气", None))
        self.assertEqual(chunks, [thought])
        self.assertEqual(client.usage(), {"api_calls": 1, "reported_total_tokens": 27})


    def test_gateway_reasoning_details_text_is_streamed(self):
        # 经网关的模型用 reasoning_details (reasoning.text / reasoning.summary) 而非 reasoning_content。
        packets = [
            {"choices": [{"delta": {"reasoning_details": [
                {"type": "reasoning.text", "text": "先看气"}]}, "finish_reason": None}]},
            {"choices": [{"delta": {"reasoning_details": [
                {"type": "reasoning.summary",
                 "summary": [{"type": "summary_text", "text": "再看劫"}]}]}, "finish_reason": None}]},
            {"choices": [{"delta": {"content": '{"move":"D4"}'}, "finish_reason": "stop"}]},
        ]
        stream = b"".join(b"data: " + json.dumps(packet).encode() + b"\n\n" for packet in packets)
        client = ModelClient(kind="opencode-go", key="test-key", model="muse-ember-1.1-free",
                             effort="high")
        client._opener = Mock()
        client._opener.open.return_value = BytesIO(stream + b"data: [DONE]\n")
        chunks = []
        # 直测 chat 流解析器 (回退路径): reasoning_details 文本项照常拼进推理。
        result = client._ask_stream([], 180, chunks.append)
        self.assertEqual((result["answer"], result["reasoning"], result["error"]),
                         ({"move": "D4"}, "先看气再看劫", None))
        self.assertEqual(chunks, ["先看气", "再看劫"])

    def test_encrypted_reasoning_is_marked_not_stored(self):
        # 只回 reasoning.encrypted 时: 返回的 reasoning 为空 (不落加密原文), 界面收到明示标记。
        packets = [
            {"choices": [{"delta": {"reasoning_details": [
                {"type": "reasoning.encrypted", "data": "gAAAAAB-opaque"}]},
                "finish_reason": None}]},
            {"choices": [{"delta": {"content": '{"move":"D4"}'}, "finish_reason": "stop"}]},
        ]
        stream = b"".join(b"data: " + json.dumps(packet).encode() + b"\n\n" for packet in packets)
        client = ModelClient(kind="opencode-go", key="test-key", model="muse-ember-1.1-free",
                             effort="high")
        client._opener = Mock()
        client._opener.open.return_value = BytesIO(stream + b"data: [DONE]\n")
        chunks = []
        result = client._ask_stream([], 180, chunks.append)
        self.assertEqual((result["answer"], result["reasoning"], result["error"]),
                         ({"move": "D4"}, "", None))
        self.assertIn("加密推理项", "".join(chunks))
        self.assertNotIn("gAAAAAB", "".join(chunks))

    def test_responses_stream_summary_and_answer(self):
        # opencode-go 模型的 ask_with_reasoning 走 Responses: 摘要增量 + 正文增量 + completed。
        packets = [
            {"type": "response.reasoning_summary_text.delta", "delta": "先看气"},
            {"type": "response.reasoning_summary_text.delta", "delta": "再看劫"},
            {"type": "response.output_text.delta", "delta": '{"move":"D4"}'},
            {"type": "response.completed",
             "response": {"status": "completed", "usage": {"total_tokens": 33}, "output": []}},
        ]
        stream = b"".join(b"data: " + json.dumps(packet).encode() + b"\n\n" for packet in packets)
        client = ModelClient(kind="opencode-go", key="test-key", model="muse-ember-1.1-free",
                             effort="high")
        client._opener = Mock()
        client._opener.open.return_value = BytesIO(stream + b"data: [DONE]\n")
        chunks = []
        answer, thought, error = client.ask_with_reasoning([], 180, chunks.append)
        self.assertEqual((answer, thought, error), ({"move": "D4"}, "先看气再看劫", None))
        self.assertEqual(chunks, ["先看气", "再看劫"])
        self.assertEqual(client.total_tokens, 33)
        self.assertEqual(client._opener.open.call_args.args[0].full_url,
                         client.base_url + "/responses")

    def test_responses_stream_incomplete_keeps_reasoning(self):
        # 输出上限截断 (incomplete): 已收到的摘要保留, 作答记为上限错误。
        packets = [
            {"type": "response.reasoning_text.delta", "delta": "长推理中"},
            {"type": "response.incomplete",
             "response": {"status": "incomplete", "usage": {"total_tokens": 99}, "output": []}},
        ]
        stream = b"".join(b"data: " + json.dumps(packet).encode() + b"\n\n" for packet in packets)
        client = ModelClient(kind="opencode-go", key="test-key", model="deepseek-v4.1-flash",
                             effort="high")
        client._opener = Mock()
        client._opener.open.return_value = BytesIO(stream + b"data: [DONE]\n")
        chunks = []
        answer, thought, error = client.ask_with_reasoning([], 180, chunks.append)
        self.assertIsNone(answer)
        self.assertEqual(thought, "长推理中")
        self.assertIn("输出上限", error)

    def test_responses_summary_done_fallback_and_no_duplicates(self):
        text = "摘要示例"
        summary = {"type": "summary_text", "text": text}
        delta = {"type": "response.reasoning_summary_text.delta", "delta": text}
        done = {"type": "response.reasoning_summary_text.done", "text": text}
        part = {"type": "response.reasoning_summary_part.done", "part": summary}
        item = {"type": "response.output_item.done",
                "item": {"type": "reasoning", "summary": [summary]}}
        for packets in [[done], [part], [item], [done, part], [done, part, item], [delta, done, part, item]]:
            with self.subTest(events=[p["type"] for p in packets]):
                client = ModelClient(kind="opencode-go", key="test-key", model="muse-ember-1.1-free",
                                     effort="high")
                client._opener = Mock()
                events = packets + [{"type": "response.output_text.delta", "delta": '{"move":"D4"}'}]
                client._opener.open.return_value = BytesIO(
                    b"".join(b"data: " + json.dumps(p).encode() + b"\n\n" for p in events)
                    + b"data: [DONE]\n")
                chunks = []
                result = client.ask_turn([], 180, chunks.append)
                self.assertEqual(result["reasoning"], text)
                self.assertEqual(chunks, [text])
                self.assertEqual(result["answer"], {"move": "D4"})

    def test_chat_stream_without_finish_reason_still_parses_answer(self):
        # 有的网关收尾包不带 finish_reason: 正文已完整就该采信, 别判死。
        packets = [
            {"choices": [{"delta": {"content": '{"move":"D4"}'}, "finish_reason": None}]},
            {"choices": [], "usage": {"total_tokens": 12}},
        ]
        stream = b"".join(b"data: " + json.dumps(packet).encode() + b"\n\n" for packet in packets)
        client = ModelClient(kind="opencode-go", key="test-key", model="muse-ember-1.1-free",
                             effort="high")
        client._opener = Mock()
        client._opener.open.return_value = BytesIO(stream + b"data: [DONE]\n")
        result = client._ask_stream([], 180, lambda chunk: None)
        self.assertEqual((result["answer"], result["error"]), ({"move": "D4"}, None))

    def test_responses_stream_without_completed_event_still_parses_answer(self):
        packets = [
            {"type": "response.reasoning_summary_text.delta", "delta": "先看气"},
            {"type": "response.output_text.delta", "delta": '{"move":"D4"}'},
        ]
        stream = b"".join(b"data: " + json.dumps(packet).encode() + b"\n\n" for packet in packets)
        client = ModelClient(kind="opencode-go", key="test-key", model="deepseek-v4.1-flash",
                             effort="high")
        client._opener = Mock()
        client._opener.open.return_value = BytesIO(stream + b"data: [DONE]\n")
        answer, thought, error = client.ask_with_reasoning([], 180, lambda chunk: None)
        self.assertEqual(answer, {"move": "D4"})
        self.assertIsNone(error)


class ModelRetryTests(unittest.TestCase):
    """瞬态故障 (504/429/连接中断) 的五次重试: 在打开请求这一步原样重发。"""

    def _client(self, **kwargs):
        client = ModelClient(kind="opencode-go", key="test-key",
                             model="muse-ember-1.1-free", **kwargs)
        client._opener = Mock()
        return client

    @staticmethod
    def _ok_packet():
        payload = {"choices": [{"message": {"role": "assistant", "content": "好的"},
                                "finish_reason": "stop"}],
                   "usage": {"total_tokens": 3}}
        return BytesIO(json.dumps(payload).encode())

    @staticmethod
    def _http_error(code, headers=None):
        return HTTPError("https://example.test/chat/completions", code,
                         "error", headers or {}, None)

    def test_gateway_504_is_retried_until_success(self):
        client = self._client()
        client._opener.open.side_effect = [
            self._http_error(504), self._http_error(502), self._ok_packet()]
        with patch("llmboard.ai.time.sleep") as sleep:
            result = client.chat([{"role": "user", "content": "hi"}], 50)
        self.assertEqual(result["message"]["content"], "好的")
        self.assertEqual(client._opener.open.call_count, 3)   # 首试 + 2 次重试
        self.assertEqual(client.calls, 3)                     # 每次尝试都计数
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.0, 2.0])

    def test_retry_exhaustion_after_five_retries(self):
        # 五次重试 = 首次失败后最多再试 5 次, 共 6 次尝试, 然后报已重试次数。
        client = self._client()
        client._opener.open.side_effect = self._http_error(504)
        with patch("llmboard.ai.time.sleep") as sleep:
            with self.assertRaises(GameError) as caught:
                client.chat([{"role": "user", "content": "hi"}], 50)
        self.assertIn("HTTP 504", str(caught.exception))
        self.assertIn("已重试 5 次", str(caught.exception))
        self.assertEqual(client._opener.open.call_count, 6)
        self.assertEqual([call.args[0] for call in sleep.call_args_list],
                         [1.0, 2.0, 4.0, 8.0, 16.0])

    def test_non_retryable_http_error_is_not_retried(self):
        # 400 这类确定性错误 (参数/鉴权/上下文超限) 重发只会再错一次, 一次抛出。
        client = self._client()
        client._opener.open.side_effect = self._http_error(400)
        with patch("llmboard.ai.time.sleep") as sleep:
            with self.assertRaises(GameError) as caught:
                client.chat([{"role": "user", "content": "hi"}], 50)
        self.assertEqual(str(caught.exception), "OpenCode Go 接口返回 HTTP 400")
        self.assertEqual(client._opener.open.call_count, 1)
        sleep.assert_not_called()

    def test_connection_error_is_retried(self):
        client = self._client()
        client._opener.open.side_effect = [URLError("connection reset"), self._ok_packet()]
        with patch("llmboard.ai.time.sleep") as sleep:
            result = client.chat([{"role": "user", "content": "hi"}], 50)
        self.assertEqual(result["message"]["content"], "好的")
        self.assertEqual(client._opener.open.call_count, 2)
        self.assertEqual(sleep.call_args.args[0], 1.0)

    def test_retry_after_header_overrides_backoff(self):
        client = self._client()
        client._opener.open.side_effect = [
            self._http_error(429, {"Retry-After": "7"}), self._ok_packet()]
        with patch("llmboard.ai.time.sleep") as sleep:
            client.chat([{"role": "user", "content": "hi"}], 50)
        self.assertEqual(sleep.call_args.args[0], 7.0)

    def test_max_retries_is_configurable(self):
        client = self._client(max_retries=2)
        client._opener.open.side_effect = self._http_error(503)
        with patch("llmboard.ai.time.sleep"):
            with self.assertRaises(GameError) as caught:
                client.chat([{"role": "user", "content": "hi"}], 50)
        self.assertIn("已重试 2 次", str(caught.exception))
        self.assertEqual(client._opener.open.call_count, 3)


class ApiPlayTests(unittest.TestCase):
    def setUp(self):
        game = Game(9)
        game.play("D4")
        game.set_comment("local spectator note")
        self.state = dict(game.state_dict(), game={"kind": "llm"}, version=12, can_play=True)
        self.api = Mock()
        self.api.observe.return_value = {"version": 12}
        self.model = Mock()

    def test_occupied_move_retried_without_sharing_token_or_comment(self):
        self.model.ask.side_effect = [{"move": "D4"}, {"move": "E5"}]
        play_turn(self.api, self.model, "w", "white-token", self.state)
        self.api.play.assert_called_once_with("E5", color="w", token="white-token", if_version=12)
        self.assertEqual(self.model.ask.call_count, 2)
        # 落子预算不再是装不下 JSON 的 96 (不开思考的模型也要够用)。
        self.assertEqual(self.model.ask.call_args.args[1], TURN_MAX_TOKENS)
        for call in self.model.ask.call_args_list:
            prompt = str(call.args[0])
            self.assertNotIn("white-token", prompt)
            self.assertNotIn("local spectator note", prompt)

    def test_custom_turn_max_tokens_from_settings(self):
        self.model.ask.return_value = {"move": "E5"}
        play_turn(self.api, self.model, "w", "white-token", self.state,
                  turn_max_tokens=9999)
        self.api.play.assert_called_once_with("E5", color="w", token="white-token",
                                              if_version=12)
        self.assertEqual(self.model.ask.call_args.args[1], 9999)

    def test_output_error_reason_reaches_the_correction(self):
        # ask() 抛 ModelOutputError (如输出上限截断): 真实原因不能被
        # 后续坐标校验的泛化报错顶掉, 第二问要带上这条纠正。
        self.model.ask.side_effect = [ModelOutputError("达到输出上限，未完成作答"),
                                      {"move": "E5"}]
        play_turn(self.api, self.model, "w", "white-token", self.state)
        self.api.play.assert_called_once_with("E5", color="w", token="white-token",
                                              if_version=12)
        retry_prompt = self.model.ask.call_args_list[1].args[0][1]["content"]
        self.assertIn("达到输出上限", retry_prompt)

    def test_version_change_stops_correction(self):
        self.api.observe.return_value = {"version": 13}
        self.model.ask.return_value = {"move": "D4"}
        with self.assertRaises(GameError):
            play_turn(self.api, self.model, "w", None, self.state)
        self.model.ask.assert_called_once()
        self.api.play.assert_not_called()

    def test_server_version_conflict_is_never_retried(self):
        self.model.ask.return_value = {"move": "E5"}
        self.api.play.side_effect = HTTPError("", 409, "conflict", {}, None)
        with self.assertRaises(HTTPError):
            play_turn(self.api, self.model, "w", None, self.state)
        self.model.ask.assert_called_once()
        self.api.play.assert_called_once()


class CliProviderTests(unittest.TestCase):
    def parse(self, argv):
        import argparse
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="cmd", required=True)
        add_ai_parser(sub)
        return parser.parse_args(argv)

    def test_defaults_stay_deepseek_and_other_kinds_are_selectable(self):
        args = self.parse(["ai", "duel"])
        self.assertEqual((args.kind, args.model, args.effort), ("deepseek", "deepseek-flash", "none"))
        args = self.parse(["ai", "--kind", "opencode-go", "--model", "muse-ember-1.1-free",
                           "--effort", "xhigh", "duel"])
        self.assertEqual((args.kind, args.model, args.effort),
                         ("opencode-go", "muse-ember-1.1-free", "xhigh"))

    def test_cli_client_builds_generic_provider(self):
        args = self.parse(["ai", "--kind", "openai", "--base-url", "https://example.com/v1",
                           "--model", "some-model", "--effort", "high", "play", "--color", "b"])
        with unittest.mock.patch.dict("os.environ", {"LLMBOARD_API_KEY": "test-key"}):
            client = _cli_client(args)
        self.assertEqual((client.kind, client.model, client.effort, client.base_url),
                         ("openai", "some-model", "high", "https://example.com/v1"))


class CommentaryTests(unittest.TestCase):
    def test_last_move_and_candidate_line_come_from_evidence(self):
        evidence = {
            "recent_moves": [{"n": 4, "color": "w", "coord": "D6"}],
            "katago": {"perspective": "b", "visits": 100,
                       "root": {"winrate": .048, "score_lead": -2.3},
                       "candidates": [{"move": "G4", "pv": ["G4", "C5", "C4", "G5", "H4"]}]},
        }
        lines = commentary_facts(evidence)
        self.assertEqual(lines[0], "第 4 手白棋下在 D6。")
        self.assertIn("黑方胜率 4.8%，目差 -2.3", lines[1])
        self.assertIn("G4 → C5 → C4 → G5", lines[2])
        self.assertNotIn("H4", lines[2])


if __name__ == "__main__":
    unittest.main()
