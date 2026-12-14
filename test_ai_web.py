"""Workstation smoke tests through its local HTTP API."""

import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from types import SimpleNamespace

from llmboard.ai_web import REASONING_MAX_CHARS, Studio
from llmboard.game import Game, GameError
from llmboard.go_bench import BENCH_MAX_TOKENS
from llmboard.server import Handler, Hub, _Httpd
from test_lobby import eventually
from test_records import SGF


ROOT = Path(__file__).resolve().parent



class ReasoningSinkTests(unittest.TestCase):
    """自动落子推理展示保留: 旧 4000 字符太短, 长推理只剩尾巴且被误认为上限。"""

    def test_sink_keeps_long_reasoning_and_trims_to_cap_tail(self):
        studio = object.__new__(Studio)
        studio.lock = threading.RLock()
        studio.data = {}
        active = {}
        sink = studio._reasoning_sink(active)
        sink("前" * 5000)
        sink("后" * 5000)
        self.assertEqual(len(active["reasoning"]), 10_000)
        self.assertGreater(len(active["reasoning"]), 4000)
        sink("尾" * REASONING_MAX_CHARS)
        self.assertEqual(len(active["reasoning"]), REASONING_MAX_CHARS)
        self.assertTrue(active["reasoning"].endswith("尾" * 100))

    def test_sink_cap_comes_from_context_settings(self):
        studio = object.__new__(Studio)
        studio.lock = threading.RLock()
        studio.data = {"context_settings": {"match_reasoning_max_chars": 6000}}
        active = {}
        sink = studio._reasoning_sink(active)
        sink("字" * 10_000)
        self.assertEqual(len(active["reasoning"]), 6000)

    def test_retry_is_a_new_round(self):
        from llmboard.conversation import Conversation
        studio = object.__new__(Studio)
        studio.lock = threading.RLock()
        studio.data = {}
        conv = Conversation("b", "test")
        active = {}
        sink = studio._reasoning_sink(active, conv)
        sink("第一次")
        conv.accept("题面", "{}", "第一次")
        sink("纠正")
        self.assertEqual((active["round"], active["reasoning"]), (2, "纠正"))


class ContextSettingsTests(unittest.TestCase):
    """设置页上下文设置: 对弈项与模块常量一致, 教练窗口默认封顶 600k。"""

    def _bare_studio(self, data):
        studio = object.__new__(Studio)
        studio.data = data
        return studio

    def test_defaults_match_the_original_constants(self):
        settings = self._bare_studio({})._context_settings()
        self.assertEqual(settings, {
            "match_context_reset_tokens": 250_000,
            "match_thinking_min_tokens": 32_768,
            "match_turn_max_tokens": 2_048,
            "match_reasoning_max_chars": 100_000,
            "coach_context_window_tokens": 600_000,
            "coach_context_keep_tokens": 64_000,
            "coach_summary_max_tokens": 8_000,
        })

    def test_corrupt_stored_values_fall_back_per_field(self):
        studio = self._bare_studio({"context_settings": {
            "match_context_reset_tokens": "很多",
            "match_thinking_min_tokens": True,
            "match_turn_max_tokens": 10,
            "coach_context_window_tokens": 16000,
            "coach_context_keep_tokens": 16000,
            "unknown_key": 1,
        }})
        settings = studio._context_settings()
        self.assertEqual(settings["match_context_reset_tokens"], 250_000)
        self.assertEqual(settings["match_thinking_min_tokens"], 32_768)
        self.assertEqual(settings["match_turn_max_tokens"], 2_048)
        self.assertNotIn("unknown_key", settings)
        # keep >= window 时保留量回落默认, 不吞掉整个窗口。
        self.assertEqual(settings["coach_context_keep_tokens"], 8_000)

    def test_client_thinking_budget_uses_settings_override(self):
        from llmboard.ai import ModelClient
        client = ModelClient("deepseek", key="test-key", model="m", effort="high",
                             thinking_min_tokens=5000)
        self.assertEqual(client._budget(100), 5000)
        self.assertEqual(client._budget(99999), 99999)
        defaulted = ModelClient("deepseek", key="test-key", model="m", effort="high")
        self.assertEqual(defaulted._budget(100), 32_768)

    def test_validate_rejects_unknown_out_of_range_and_cross_field(self):
        studio = self._bare_studio({})
        merged = studio._validate_context_settings(
            {"match_context_reset_tokens": 64000})
        self.assertEqual(merged["match_context_reset_tokens"], 64000)
        self.assertEqual(merged["match_thinking_min_tokens"], 32_768)
        for bad in ({"nope": 1},
                    {"match_turn_max_tokens": 10},
                    {"match_turn_max_tokens": "2048"},
                    {"coach_context_window_tokens": 16000,
                     "coach_context_keep_tokens": 16000}):
            with self.assertRaises(GameError):
                studio._validate_context_settings(bad)


class EndgameVerdictTests(unittest.TestCase):
    """终局判断: 只给结论, 不替棋手结束对局。"""

    @staticmethod
    def state(board=None, game_over=False, result=""):
        grid = board or [[0] * 5 for _ in range(5)]
        return {"board": grid, "size": len(grid), "game_over": game_over,
                "game_info": {"RE": result} if result else {}}

    def verdict(self, state, ownership, counted=None):
        return Studio._endgame_verdict(state, ownership, counted or {"dame": 0}, [])

    def test_finished_game_is_reported_as_finished(self):
        verdict = self.verdict(self.state(game_over=True, result="B+3.5"), [0.0] * 25)
        self.assertEqual(verdict["status"], "finished")
        self.assertIn("B+3.5", verdict["text"])

    def test_missing_ownership_is_unknown(self):
        verdict = self.verdict(self.state(), None)
        self.assertEqual(verdict["status"], "unknown")

    def test_contested_points_block_the_verdict(self):
        ownership = [0.95] * 25
        ownership[2 * 5 + 2] = 0.1
        verdict = self.verdict(self.state(), ownership)
        self.assertEqual(verdict["status"], "open")
        self.assertEqual(verdict["contested"], ["C3"])

    def test_remaining_dame_means_nearly_settled(self):
        verdict = self.verdict(self.state(), [0.95] * 25, {"dame": 4})
        self.assertEqual(verdict["status"], "nearly")
        self.assertIn("4", verdict["text"])

    def test_clean_board_is_settled(self):
        verdict = self.verdict(self.state(), [0.95] * 25, {"dame": 0})
        self.assertEqual(verdict["status"], "settled")

    def test_unsettled_stones_are_reported(self):
        board = [[0] * 5 for _ in range(5)]
        board[1][1] = 2
        ownership = [0.95] * 25
        ownership[1 * 5 + 1] = 0.2
        verdict = self.verdict(self.state(board=board), ownership)
        self.assertEqual(verdict["status"], "open")
        self.assertEqual(verdict["stones"], 1)
        self.assertIn("死活未定", verdict["text"])


class _TrialEngine:
    def __init__(self):
        self.calls = []

    def analyze(self, moves=None, **kwargs):
        self.calls.append({"moves": moves, **kwargs})
        result = {"ok": True, "visits": kwargs.get("visits"),
                  "root": {"winrate": 0.6, "score_lead": 2.5, "visits": kwargs.get("visits")},
                  "moves": [{"move": "Q16", "winrate": 0.55, "score_lead": 1.5,
                             "prior": 0.5, "order": 0, "pv": ["Q16", "D4"]}]}
        if kwargs.get("ownership"):
            result["ownership"] = [0.9] * 361
        return result


class RecordTrialTests(unittest.TestCase):
    """棋谱页试下/形势判断: 逐手验证落子, 临时局面不写回棋谱。"""

    SGF = "(;GM[1]FF[4]SZ[19]KM[7.5];B[pd];W[dp])"

    def studio(self, engine):
        studio = object.__new__(Studio)
        studio.records = SimpleNamespace(game=lambda rid: Game.from_sgf(self.SGF))
        studio.hub = SimpleNamespace(engine=engine)
        studio._engine_ready = lambda: True
        return studio

    def test_trial_moves_apply_and_return_candidates(self):
        engine = _TrialEngine()
        result = self.studio(engine)._record_trial(
            {"id": "r1", "node": 1, "moves": ["E5", "F4"]})
        self.assertEqual(result["moves"], ["E5", "F4"])
        board = result["state"]["board"]
        self.assertEqual(board[14][4], 2)   # E5 白试着
        self.assertEqual(board[15][5], 1)   # F4 黑试着
        self.assertEqual(result["turn"], "w")
        self.assertEqual(result["candidates"][0]["move"], "Q16")
        self.assertEqual(result["candidates"][0]["pv"], ["Q16", "D4"])
        self.assertNotIn("ownership", result)
        self.assertNotIn("ownership", engine.calls[0])

    def test_trial_ownership_is_returned_on_request(self):
        engine = _TrialEngine()
        result = self.studio(engine)._record_trial(
            {"id": "r1", "node": 1, "moves": [], "ownership": True})
        self.assertTrue(engine.calls[0]["ownership"])
        self.assertEqual(len(result["ownership"]), 361)
        self.assertEqual(result["root"]["score_lead"], 2.5)

    def test_illegal_trial_move_is_rejected(self):
        studio = self.studio(_TrialEngine())
        with self.assertRaises(GameError) as caught:
            studio._record_trial({"id": "r1", "node": 1, "moves": ["PD"]})
        self.assertIn("pd", str(caught.exception))


class _CommentClient:
    def __init__(self, answer=None):
        self.answer = {"commentary": "观察上一手之后的变化。"} if answer is None else answer
        self.prompts = []

    def ask(self, prompt, max_tokens):
        self.prompts.append((prompt, max_tokens))
        return dict(self.answer)

    def usage(self):
        return {}


class _CommentEngine(_TrialEngine):
    def analyze(self, moves=None, **kwargs):
        result = super().analyze(moves, **kwargs)
        result["turn"] = kwargs.get("turn") or "b"
        return result


class RecordCommentTests(unittest.TestCase):
    """棋谱详情页局面解说: 与独立解说页同一套上下文, 棋局改从棋谱节点取。"""

    SGF = "(;GM[1]FF[4]SZ[19]KM[7.5];B[pd];W[dp])"

    def studio(self, engine=None, ready=True, client=None):
        studio = object.__new__(Studio)
        studio.records = SimpleNamespace(game=lambda rid: Game.from_sgf(self.SGF))
        studio.hub = SimpleNamespace(engine=engine)
        studio._engine_ready = lambda: ready
        studio.client = client or _CommentClient()
        studio._client = lambda: studio.client
        studio._config = lambda value=None: {"model": "fake:model", "effort": "none"}
        return studio

    def test_comment_with_engine_uses_live_analysis(self):
        engine = _CommentEngine()
        studio = self.studio(engine)
        result = studio._record_comment({"id": "r1", "node": 1, "engine": True})
        self.assertEqual(result["commentary"], "观察上一手之后的变化。")
        self.assertEqual(result["state"]["move_number"], 1)
        self.assertEqual(engine.calls[0]["visits"], 100)
        self.assertEqual(result["evidence"]["katago"]["candidates"][0]["move"], "Q16")
        self.assertTrue(any("首选 Q16" in fact for fact in result["facts"]))
        prompt = json.loads(studio.client.prompts[0][0][1]["content"])
        self.assertEqual(prompt["katago"]["candidates"][0]["move"], "Q16")

    def test_comment_without_engine_skips_analysis(self):
        engine = _CommentEngine()
        studio = self.studio(engine)
        result = studio._record_comment({"id": "r1", "node": "end", "engine": False})
        self.assertEqual(result["state"]["move_number"], 2)
        self.assertEqual(engine.calls, [])
        self.assertNotIn("katago", result["evidence"])
        self.assertFalse(any("KataGo" in fact for fact in result["facts"]))

    def test_engine_requested_but_unavailable_is_explained(self):
        studio = self.studio(engine=None, ready=False)
        with self.assertRaises(GameError) as caught:
            studio._record_comment({"id": "r1", "node": 1, "engine": True})
        self.assertIn("取消勾选", str(caught.exception))
        self.assertEqual(studio.client.prompts, [])

    def test_session_comment_checks_version_during_engine_analysis(self):
        # 对局页适配器: 引擎分析期间局面被更新 (version 变化) 就拒绝生成旧解说。
        game = Game.from_sgf(self.SGF)
        game.goto(1)
        state = game.state_dict()
        state.update({"version": 7, "can_play": True})
        evaluation = {"ok": True, "state_version": 7, "turn": "w", "visits": 100,
                      "root": {"winrate": 0.4, "score_lead": -1.0},
                      "moves": [{"move": "D4", "pv": ["D4"], "winrate": 0.45,
                                 "score_lead": -0.5, "prior": 0.2, "order": 0, "visits": 10}]}
        session = SimpleNamespace(view=lambda node: state,
                                  analyze=lambda visits=100, view="end": evaluation)
        studio = self.studio()
        studio.hub = SimpleNamespace(session=lambda gid: session, engine=None)
        result = studio._comment({"id": "live-1", "node": 1, "engine": True})
        self.assertEqual(result["state"]["move_number"], 1)
        self.assertTrue(any("首选 D4" in fact for fact in result["facts"]))
        evaluation["state_version"] = 8
        with self.assertRaises(GameError) as caught:
            studio._comment({"id": "live-1", "node": 1, "engine": True})
        self.assertIn("局面已更新", str(caught.exception))

    def test_bad_node_and_bad_model_answer_are_rejected(self):
        studio = self.studio()
        with self.assertRaises(GameError):
            studio._record_comment({"id": "r1", "node": 999, "engine": False})
        with self.assertRaises(GameError):
            studio._record_comment({"id": "r1", "node": "nope", "engine": False})
        empty = self.studio(client=_CommentClient(answer={}))
        with self.assertRaises(GameError):
            empty._record_comment({"id": "r1", "node": 1, "engine": False})


class ActorMigrationTests(unittest.TestCase):
    def test_legacy_deepseek_actor_becomes_model(self):
        # 旧对局存储里 API 模型棋手的代号是 deepseek; 迁移后统一为 model (非 DeepSeek 专属)。
        data = {"matches": {"g1": {"actors": {"b": "deepseek", "w": "human"}},
                            "g2": {"actors": {"b": "model", "w": "katago"}}}}
        self.assertTrue(Studio._migrate_actors(data))
        self.assertEqual(data["matches"]["g1"]["actors"], {"b": "model", "w": "human"})
        self.assertFalse(Studio._migrate_actors(data))   # 幂等: 再跑无改动


class StudioTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(ROOT / "benchmarks", self.root / "benchmarks")
        hub = Hub(self.root, state_file=False)
        handler = type("TestStudioHandler", (Handler,), {"hub": hub, "web_root": ROOT / "web"})
        self.server = _Httpd(("127.0.0.1", 0), handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join()

    def call(self, path="", data=None, origin=None):
        headers = {"Content-Type": "application/json"} if data is not None else {}
        if origin:
            headers["Origin"] = origin
        body = json.dumps(data).encode() if data is not None else None
        with urlopen(Request(self.origin + "/api/ai" + path, body, headers), timeout=10) as response:
            self.assertIsNone(response.headers.get("Access-Control-Allow-Origin"))
            return json.load(response)

    def test_practice_answers_and_harness_report_feed_separate_records(self):
        with self.assertRaises(HTTPError) as denied:
            self.call("/providers", {"name": "DeepSeek", "kind": "deepseek"}, origin="http://example.com")
        self.assertEqual(denied.exception.code, 403)
        question = self.call("/question?id=capture-center")
        self.assertNotIn("answers", question)
        self.assertNotIn("solution_sgf", question)
        answer = self.call("/answer", {"id": question["id"], "move": "D3"})
        self.assertEqual(answer["result"]["status"], "correct")
        self.assertEqual(answer["solution"]["branches"][0]["mark"], "correct")
        played = self.call("/solution", {"id": question["id"], "node": answer["solution"]["branches"][0]["id"]})
        self.assertEqual(played["state"]["last_move"]["coord"], "D3")
        questions = self.call("/bench", {"mode": "export", "count": 1})["questions"]
        self.assertNotIn("answers", questions[0])
        report = self.call("/grade", {"ids": [questions[0]["id"]], "answers": {}})
        self.assertEqual(report["results"][0]["status"], "unanswered")
        self.assertEqual(self.call("/reports/" + report["id"]), report)
        self.assertEqual(self.call()["training"]["total"], 1)

    def test_units_group_question_sets_and_track_practice_progress(self):
        data = self.call("/units?rank=starter")
        self.assertEqual(data["rank"], "starter")
        self.assertTrue(data["units"])
        unit = next(item for item in data["units"] if "capture-center" in item["ids"])
        self.assertEqual(unit["rank"], "starter")
        self.assertEqual(unit["total"], len(unit["ids"]))
        self.call("/answer", {"id": "capture-center", "move": "D3"})
        row = next(item for item in self.call()["training"]["units"]
                   if item["rank"] == "starter" and item["topic"] == unit["topic"])
        self.assertEqual((row["solved"], row["total"], row["correct"]), (1, 1, 1))

    def test_unit_set_lists_every_exercise_with_board_and_status(self):
        unit = next(item for item in self.call("/units?rank=starter")["units"]
                    if "capture-center" in item["ids"])
        data = self.call("/unit-set?rank=starter&unit=" + str(unit["unit"]))
        self.assertEqual((data["rank"], data["unit"], data["topic"]), ("starter", unit["unit"], unit["topic"]))
        self.assertEqual(data["total"], unit["total"])
        self.assertEqual([item["no"] for item in data["exercises"]], list(range(1, unit["total"] + 1)))
        first = next(item for item in data["exercises"] if item["id"] == "capture-center")
        self.assertEqual(first["status"], "")
        self.assertEqual(len(first["board"]), first["size"])
        question = self.call("/question?id=" + first["id"])
        self.assertEqual(question["state"]["board"], first["board"])
        self.assertTrue(first["question"])
        self.assertEqual(first["question"], question["question"])
        self.call("/answer", {"id": first["id"], "move": "D3"})
        again = next(item for item in self.call("/unit-set?rank=starter&unit=" + str(unit["unit"]))["exercises"]
                     if item["id"] == "capture-center")
        self.assertEqual(again["status"], "correct")
        with self.assertRaises(HTTPError):
            self.call("/unit-set?rank=starter&unit=99")

    def test_solution_navigation_stops_at_the_problem_position_after_setup_moves(self):
        question = self.call("/question?id=ko-and-capture")
        self.assertGreater(question["state"]["move_number"], 0)
        answer = self.call("/answer", {"id": question["id"], "move": "G6"})
        start = answer["solution"]
        self.assertIsNone(start["parent"])
        self.assertEqual(start["state"]["board"], question["state"]["board"])
        played = self.call("/solution", {"id": question["id"], "node": start["branches"][0]["id"]})
        self.assertEqual(played["parent"], start["state"]["current_node_id"])

    def test_black_and_white_keep_separate_model_configs(self):
        with patch("llmboard.ai_web.Studio._client") as client:
            client.return_value = object()
            self.call("/providers", {"id": "deepseek", "name": "DeepSeek", "kind": "deepseek",
                                     "key": "example-key"})
            match = self.call("/matches", {"b": "model", "w": "model", "size": 9,
                                           "models": {"b": {"model": "deepseek:deepseek-flash",
                                                            "effort": "low"},
                                                      "w": {"model": "deepseek:deepseek-v4-pro",
                                                            "effort": "high"}}})
        self.assertEqual(match["models"]["b"], {"model": "deepseek:deepseek-flash", "effort": "low"})
        self.assertEqual(match["models"]["w"], {"model": "deepseek:deepseek-v4-pro", "effort": "high"})
        info = match["state"]["game_info"]
        self.assertNotEqual(info["PB"], info["PW"])

    def test_same_model_can_use_different_effort_per_side(self):
        with patch("llmboard.ai_web.Studio._client") as client:
            client.return_value = object()
            self.call("/providers", {"id": "deepseek", "name": "DeepSeek", "kind": "deepseek",
                                     "key": "example-key"})
            match = self.call("/matches", {"b": "model", "w": "model", "size": 9,
                                           "models": {"b": {"model": "deepseek:deepseek-flash",
                                                            "effort": "high"},
                                                      "w": {"model": "deepseek:deepseek-flash",
                                                            "effort": "none"}}})
        self.assertEqual(match["models"]["b"]["effort"], "high")
        self.assertEqual(match["models"]["w"]["effort"], "none")
        self.assertEqual(match["state"]["game_info"]["PB"], match["state"]["game_info"]["PW"])

    def test_human_and_python_harness_share_a_versioned_match(self):
        match = self.call("/matches", {"b": "human", "w": "harness", "size": 9})
        path = "/matches/" + match["id"]
        version = match["state"]["version"]
        moved = self.call(path + "/play", {"coord": "E5", "version": version})
        self.assertEqual(moved["state"]["last_move"]["coord"], "E5")
        with self.assertRaises(HTTPError):
            self.call(path + "/play", {"coord": "D4", "version": version})
        commands = self.call("/harness/" + match["id"])
        self.assertEqual(list(commands), ["w"])
        command = commands["w"]["move"].replace("VERSION", str(moved["state"]["version"]))
        result = subprocess.run([sys.executable, *shlex.split(command)[1:]], cwd=ROOT,
                                capture_output=True, timeout=10)
        self.assertTrue(result.returncode == 0, "generated Harness command failed")
        self.assertEqual(self.call(path)["state"]["last_move"]["coord"], "D4")
        position = self.call("/position/" + match["id"] + "?node=" + str(moved["state"]["current_node_id"]))
        self.assertEqual(position["move_number"], 1)

    def test_record_position_walks_the_sgf_for_the_review_board(self):
        record = self.call("/records/upload", {"text": SGF, "filename": "对局.sgf"})
        end = self.call("/record-position/" + record["id"])
        self.assertEqual(end["move_number"], 2)
        self.assertEqual(len(end["path"]), 2)
        first = self.call("/record-position/" + record["id"] + "?node=" + str(end["path"][0]["id"]))
        self.assertEqual(first["move_number"], 1)
        root = self.call("/record-position/" + record["id"] + "?node=" + str(end["root_node_id"]))
        self.assertEqual(root["move_number"], 0)
        with self.assertRaises(HTTPError) as missing:
            self.call("/record-position/" + record["id"] + "?node=nope")
        self.assertEqual(missing.exception.code, 400)

    def test_record_comment_endpoint_uses_the_record_position(self):
        self.call("/providers", {"id": "deepseek", "name": "DeepSeek", "kind": "deepseek",
                                 "key": "example-key"})
        record = self.call("/records/upload", {"text": SGF, "filename": "对局.sgf"})
        end = self.call("/record-position/" + record["id"])
        client = _CommentClient({"commentary": "终局观察。"})
        with patch("llmboard.ai_web.Studio._client", return_value=client):
            result = self.call("/records/comment", {"id": record["id"],
                                                     "node": end["current_node_id"],
                                                     "engine": False})
        self.assertEqual(result["commentary"], "终局观察。")
        self.assertEqual(result["state"]["move_number"], 2)
        self.assertEqual(client.prompts[0][1], 320)
        with self.assertRaises(HTTPError) as missing:
            self.call("/records/comment", {"id": "u-nope", "engine": False})
        self.assertEqual(missing.exception.code, 400)

    def test_model_studio_jobs_score_and_play_through_normal_rules(self):
        received = threading.Event()
        release = threading.Event()
        class Client:
            def __init__(self):
                self.turn = 0

            def ask(self, prompt, max_tokens):
                data = json.loads(prompt[1]["content"])
                if "question" in data:
                    return {"move": "pass"}
                return {"move": "D4" if data["move_number"] == 0 else "E4"}

            def ask_turn(self, prompt, max_tokens, on_reasoning=None):
                # 会话历史模式下 prompt 是纯文本, 按调用次序给两手不同的棋。
                self.turn += 1
                move = "D4" if self.turn == 1 else "E4"
                if on_reasoning is not None:
                    on_reasoning("正在挑点")
                return {"answer": {"move": move}, "content": json.dumps({"move": move}),
                        "reasoning": "正在挑点", "error": None}

            def ask_with_reasoning(self, prompt, max_tokens, on_reasoning):
                data = json.loads(prompt[1]["content"])
                if "question" not in data:
                    # 对局落子也走流式推理, 但不需要像测评那样停在半路
                    on_reasoning("正在挑点")
                    return {"move": "D4" if data["move_number"] == 0 else "E4"}, "正在挑点", None
                on_reasoning("正在检查眼位")
                received.set()
                if not release.wait(3):
                    raise AssertionError("test did not collect live reasoning")
                return {"move": "pass", "explanation": "示例作答"}, "正在检查眼位", None

            def usage(self):
                return {"api_calls": 1, "reported_total_tokens": 10}

        with patch("llmboard.ai_web.Studio._client", return_value=Client()):
            self.call("/providers", {"id": "deepseek", "name": "DeepSeek", "kind": "deepseek",
                                     "key": "example-key"})
            match = self.call("/matches", {"b": "model", "w": "model"})
            path = "/matches/" + match["id"]
            self.call(path + "/automation", {"action": "run", "limit": 2})
            eventually(lambda: self.call(path)["activity"]["status"] == "complete", timeout=6)
            final = self.call(path)
            self.assertEqual(final["state"]["move_number"], 2)
            self.assertIn("正在挑点", final["activity"]["reasoning"])
            job = self.call("/bench", {"count": 1})["job"]
            try:
                self.assertTrue(received.wait(3))
                self.assertEqual(self.call("/jobs/" + job)["current"]["reasoning"], "正在检查眼位")
            finally:
                release.set()
            eventually(lambda: self.call("/jobs/" + job)["status"] == "complete")
            report = self.call("/reports/" + job)
            self.assertEqual(report["total"], 1)
            row = report["results"][0]
            self.assertEqual(row["reasoning"], "正在检查眼位")
            self.assertEqual(row["explanation"], "示例作答")
            self.assertEqual(row["position"]["size"], 9)

    def test_legacy_report_recovers_board_and_reason_without_inventing_thoughts(self):
        studio = self.server.RequestHandlerClass.hub.studio()
        studio.data["reports"].append({
            "id": "previous", "model": "deepseek-flash",
            "results": [{"id": "capture-center", "status": "illegal", "move": "D4",
                         "answers": ["D3"], "question": "A saved prompt", "topic": "capture"}],
        })
        row = self.call("/reports/previous")["results"][0]
        self.assertEqual(row["question"], "A saved prompt")
        self.assertEqual(row["position"]["size"], 9)
        self.assertIn("D4 已有白棋", row["reason"])
        self.assertNotIn("reasoning", row)

    def test_public_benchmark_is_portable_fixed_and_hash_verified(self):
        saved = self.call("/benchmarks", {"name": "Capture comparison", "ids": ["capture-center"]})
        packet = self.call("/benchmarks/" + saved["id"])
        self.assertEqual(packet["problems"][0]["id"], "capture-center")
        self.assertEqual(self.call("/benchmarks", {"definition": packet})["id"], saved["id"])
        exported = self.call("/bench", {"benchmark": saved["id"], "mode": "export"})
        self.assertEqual(exported["benchmark"]["fingerprint"], saved["fingerprint"])
        self.assertNotIn("answers", exported["questions"][0])
        self.assertEqual(exported["protocol"]["attempts_per_question"], 1)
        report = self.call("/grade", {"benchmark": saved["id"], "model": "ExternalModel", "effort": "high",
                                      "answers": {"capture-center": "D3"}})
        self.assertEqual(report["correct"], 1)
        self.assertEqual(report["benchmark"]["id"], saved["id"])
        self.assertEqual(report["model_config"]["transport"], "harness")
        self.assertEqual(self.call("/comparisons/" + saved["id"])["results"][0]["id"], report["id"])
        packet["problems"][0]["question"] = "changed prompt"
        with self.assertRaises(HTTPError):
            self.call("/benchmarks", {"definition": packet})
        packet.pop("fingerprint")
        changed = self.call("/benchmarks", {"definition": packet})
        self.assertNotEqual(changed["id"], saved["id"])
        self.assertEqual(self.call("/benchmarks/" + saved["id"])["problems"][0]["question"],
                         exported["questions"][0]["question"])

    def test_grade_import_normalizes_effort_case(self):
        # 外部答卷手写 effort="Max" (界面标签大小写) 也应能导入, 并存为规范值 "max",
        # 否则同一强度会在排行榜按大小写分成两组。
        saved = self.call("/benchmarks", {"name": "Case effort", "ids": ["capture-center"]})
        report = self.call("/grade", {"benchmark": saved["id"], "model": "GLM5.4", "effort": "Max",
                                      "answers": {"capture-center": "D3"}})
        self.assertEqual(report["correct"], 1)
        self.assertEqual(report["model_config"]["effort"], "max")
        report = self.call("/grade", {"benchmark": saved["id"], "model": "ExternalModel",
                                      "effort": " HIGH ", "answers": {"capture-center": "D3"}})
        self.assertEqual(report["model_config"]["effort"], "high")
        with self.assertRaises(HTTPError):
            self.call("/grade", {"benchmark": saved["id"], "model": "ExternalModel", "effort": "turbo",
                                 "answers": {"capture-center": "D3"}})

    def test_benchmark_categories_flow_to_report_and_comparisons(self):
        saved = self.call("/benchmarks", {"name": "Categorized", "ids": ["capture-center"],
                                          "categories": {"capture-center": "入门吃子"}})
        packet = self.call("/benchmarks/" + saved["id"])
        self.assertEqual(packet["problems"][0]["category"], "入门吃子")
        self.assertTrue(packet["problems"][0]["in_catalog"])
        self.assertEqual(len(packet["problems"][0]["board"]), packet["problems"][0]["size"])
        report = self.call("/grade", {"benchmark": saved["id"], "model": "ExternalModel",
                                      "effort": "high", "answers": {"capture-center": "D3"}})
        self.assertEqual(report["categories"], [{"name": "入门吃子", "correct": 1, "total": 1}])
        self.assertEqual(report["results"][0]["category"], "入门吃子")
        comparisons = self.call("/comparisons/" + saved["id"])
        self.assertEqual(comparisons["category_names"], ["入门吃子"])
        self.assertEqual(comparisons["results"][0]["categories"],
                         [{"name": "入门吃子", "correct": 1, "total": 1}])

    def test_report_can_be_deleted(self):
        saved = self.call("/benchmarks", {"name": "Deletable", "ids": ["capture-center"]})
        report = self.call("/grade", {"benchmark": saved["id"], "model": "ExternalModel",
                                      "effort": "high", "answers": {"capture-center": "D3"}})
        self.assertEqual(self.call("/comparisons/" + saved["id"])["results"][0]["id"], report["id"])
        overview = self.call("/reports/delete", {"id": report["id"]})
        self.assertNotIn(report["id"], [row["id"] for row in overview["reports"]])
        self.assertEqual(self.call("/comparisons/" + saved["id"])["results"], [])
        with self.assertRaises(HTTPError):
            self.call("/reports/" + report["id"])
        with self.assertRaises(HTTPError):
            self.call("/reports/delete", {"id": report["id"]})

    def test_selected_model_and_effort_reach_official_adapter_and_are_persisted(self):
        self.call("/providers", {"id": "deepseek", "name": "DeepSeek", "kind": "deepseek",
                                 "key": "example-key"})
        self.call("/model", {"model": "deepseek:deepseek-v4-pro", "effort": "max"})
        studio = self.server.RequestHandlerClass.hub.studio()
        client = studio._client()
        self.assertEqual((client.kind, client.model, client.effort), ("deepseek", "deepseek-v4-pro", "max"))
        with self.assertRaises(HTTPError):
            self.call("/model", {"model": "deepseek:deepseek-v4-pro", "effort": "unsupported"})
        restored = type(studio)(self.server.RequestHandlerClass.hub)
        self.assertEqual(restored._config(), {"model": "deepseek:deepseek-v4-pro", "effort": "max"})

    def test_missing_effort_defaults_to_highest_supported_and_reselect_repairs(self):
        self.call("/providers", {"id": "deepseek", "name": "DeepSeek", "kind": "deepseek",
                                 "key": "example-key"})
        studio = self.server.RequestHandlerClass.hub.studio()
        # 未选强度: 取该模型支持的最高强度; 显式选定值仍被尊重。
        self.assertEqual(studio._config({"model": "deepseek:deepseek-flash"}),
                         {"model": "deepseek:deepseek-flash", "effort": "max"})
        self.assertEqual(studio._config({"model": "deepseek:deepseek-flash", "effort": "low"}),
                         {"model": "deepseek:deepseek-flash", "effort": "low"})
        # 已存配置的强度失效时 _reselect 修成最高强度 (不再是列表首位 none)。
        studio.data["model_config"] = {"model": "deepseek:deepseek-flash", "effort": "bogus"}
        studio._reselect()
        self.assertEqual(studio.data["model_config"]["effort"], "max")
        # 只支持 none 的模型: 最高强度就是 none。
        overview = self.call("/providers", {"name": "Gateway", "kind": "openai",
                                            "base_url": "https://example.com/v1", "key": "secret-key",
                                            "add_models": ["gpt-4o"], "models": ["gpt-4o"]})
        pid = overview["providers"][-1]["id"]
        self.assertEqual(studio._config({"model": pid + ":gpt-4o"})["effort"], "none")

    def test_fresh_studio_defaults_to_highest_effort(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub(Path(tmp), state_file=False)
            studio = Studio(hub)
            self.assertEqual(studio.data["model_config"],
                             {"model": "deepseek:deepseek-flash", "effort": "max"})

    def test_context_settings_save_via_preferences_and_reject_bad_values(self):
        overview = self.call("")
        self.assertEqual(overview["context_settings"]["match_context_reset_tokens"],
                         250_000)
        saved = self.call("/preferences", {"context_settings": {
            "match_context_reset_tokens": 64000,
            "match_reasoning_max_chars": 50000,
            "coach_context_keep_tokens": 4000}})
        self.assertEqual(saved["context_settings"]["match_context_reset_tokens"], 64000)
        self.assertEqual(saved["context_settings"]["match_reasoning_max_chars"], 50000)
        self.assertEqual(saved["context_settings"]["coach_context_keep_tokens"], 4000)
        self.assertEqual(saved["context_settings"]["match_thinking_min_tokens"], 32_768)
        for bad in ({"match_turn_max_tokens": 10},
                    {"unknown_setting": 1},
                    {"coach_context_window_tokens": 16000,
                     "coach_context_keep_tokens": 16000}):
            with self.assertRaises(HTTPError) as denied:
                self.call("/preferences", {"context_settings": bad})
            self.assertEqual(denied.exception.code, 400)
        # 被拒的保存不落盘: 仍是上一份成功的值。
        overview = self.call("")
        self.assertEqual(overview["context_settings"]["match_context_reset_tokens"], 64000)

    def test_providers_control_which_models_are_offered(self):
        overview = self.call("/providers", {"name": "Gateway", "kind": "openai",
                                            "base_url": "https://example.com/v1", "key": "secret-key",
                                            "add_models": ["gpt-4o", "gpt-4o-mini"],
                                            "models": ["gpt-4o"]})
        provider = overview["providers"][-1]
        self.assertEqual((provider["kind"], provider["configured"], provider["key_hint"]),
                         ("openai", True, "…-key"))
        self.assertNotIn("key", provider)
        self.assertEqual([row["id"] for row in overview["models"]], [provider["id"] + ":gpt-4o"])
        with self.assertRaises(HTTPError):
            self.call("/model", {"model": provider["id"] + ":gpt-4o-mini", "effort": "none"})
        widened = self.call("/providers", {"id": provider["id"], "name": "Gateway", "kind": "openai",
                                           "base_url": "https://example.com/v1",
                                           "models": ["gpt-4o", "gpt-4o-mini"]})
        self.assertEqual([row["id"] for row in widened["models"]],
                         [provider["id"] + ":gpt-4o", provider["id"] + ":gpt-4o-mini"])
        self.assertEqual(widened["model_config"]["model"], provider["id"] + ":gpt-4o")
        self.assertEqual(self.call("/model", {"model": provider["id"] + ":gpt-4o-mini", "effort": "none"})
                         ["model_config"], {"model": provider["id"] + ":gpt-4o-mini", "effort": "none"})
        with self.assertRaises(HTTPError):
            self.call("/providers", {"name": "Broken", "kind": "openai"})
        with self.assertRaises(HTTPError):
            self.call("/providers", {"id": "missing", "name": "Ghost", "kind": "deepseek"})
        removed = self.call("/providers/delete", {"id": provider["id"]})
        self.assertEqual([row["id"] for row in removed["providers"]], ["deepseek", "opencode-go"])
        self.assertEqual(removed["models"], [])
        self.assertFalse(removed["provider_ready"])

    def test_provider_name_survives_catalog_rows(self):
        # 回归: 保存带 catalog 的提供商时, 提供商名不能被目录里某条模型名覆盖
        # (曾导致 OpenCode Go 提供商显示成最后一个模型的名字)。
        overview = self.call("/providers", {
            "name": "OpenCode Go", "kind": "opencode-go",
            "base_url": "https://example.com/v1", "key": "secret-key",
            "catalog": [{"id": "model-a", "name": "Model A"},
                        {"id": "muse-ember-1.1-free", "name": "Muse Ember 1.1 Free"}],
            "models": ["model-a", "muse-ember-1.1-free"]})
        provider = overview["providers"][-1]
        self.assertEqual(provider["name"], "OpenCode Go")
        self.assertEqual(provider["kind_label"], "OpenCode Go")
        self.assertEqual([row["name"] for row in provider["catalog"]],
                         ["Model A", "Muse Ember 1.1 Free"])

    def test_refresh_models_previews_without_saving(self):
        overview = self.call("/providers", {"name": "Gateway", "kind": "openai",
                                             "base_url": "https://example.com/v1", "key": "secret-key",
                                             "add_models": ["gpt-4o"], "models": ["gpt-4o"]})
        provider = overview["providers"][-1]

        class FakeClient:
            def __init__(self, *args, **kwargs):
                self.kwargs = kwargs

            def list_models(self):
                return [{"id": "gpt-5", "name": "GPT-5", "efforts": ["none"]}]

        with patch("llmboard.ai_web.ModelClient", FakeClient):
            preview = self.call("/providers/models",
                                {"id": provider["id"], "name": "改名不应落盘", "kind": "openai",
                                 "base_url": "https://example.com/v1", "key": "brand-new-key"})
        self.assertTrue(preview["preview"])
        self.assertEqual([row["id"] for row in preview["catalog"]], ["gpt-5"])
        saved = next(row for row in self.call()["providers"] if row["id"] == provider["id"])
        self.assertEqual(saved["name"], "Gateway")
        self.assertEqual(saved["key_hint"], "…-key")
        self.assertNotIn("gpt-5", [row["id"] for row in saved["catalog"]])

        class FailingClient:
            def __init__(self, *args, **kwargs):
                pass

            def list_models(self):
                raise GameError("接口不可达")

        with patch("llmboard.ai_web.ModelClient", FailingClient):
            with self.assertRaises(HTTPError):
                self.call("/providers/models",
                          {"id": provider["id"], "name": "改名不应落盘", "kind": "openai",
                           "base_url": "https://example.com/v1", "key": "bad-key"})
        saved = next(row for row in self.call()["providers"] if row["id"] == provider["id"])
        self.assertEqual(saved["name"], "Gateway")
        self.assertEqual(saved["key_hint"], "…-key")

    def test_clear_key_without_deleting_provider(self):
        overview = self.call("/providers", {"name": "Gateway", "kind": "openai",
                                             "base_url": "https://example.com/v1", "key": "secret-key",
                                             "add_models": ["gpt-4o"], "models": ["gpt-4o"]})
        provider = overview["providers"][-1]
        cleared = self.call("/providers", {"id": provider["id"], "name": "Gateway", "kind": "openai",
                                           "base_url": "https://example.com/v1", "clear_key": True})
        saved = next(row for row in cleared["providers"] if row["id"] == provider["id"])
        self.assertFalse(saved["has_key"])
        self.assertFalse(saved["configured"])
        self.assertEqual(saved["models"], ["gpt-4o"])
        # 同时填新 key 时新 key 优先, 不被 clear_key 抹掉。
        replaced = self.call("/providers", {"id": provider["id"], "name": "Gateway", "kind": "openai",
                                            "base_url": "https://example.com/v1",
                                            "key": "new-secret", "clear_key": True})
        saved = next(row for row in replaced["providers"] if row["id"] == provider["id"])
        self.assertTrue(saved["has_key"])
        self.assertEqual(saved["key_hint"], "…cret")

    def test_standard_bench_keeps_single_attempt_on_truncation_and_records_model(self):
        client = unittest.mock.Mock()
        client.ask_with_reasoning.return_value = (None, "partial", "达到输出上限")
        client.usage.return_value = {"api_calls": 1, "reported_total_tokens": 10_000}
        self.call("/providers", {"id": "deepseek", "name": "DeepSeek", "kind": "deepseek",
                                 "key": "example-key"})
        saved = self.call("/benchmarks", {"name": "One question", "ids": ["capture-center"]})
        with patch("llmboard.ai_web.Studio._client", return_value=client):
            jid = self.call("/bench", {"benchmark": saved["id"],
                                      "model_config": {"model": "deepseek:deepseek-v4-pro",
                                                       "effort": "high"}})["job"]
            eventually(lambda: self.call("/jobs/" + jid)["status"] == "complete")
        report = self.call("/reports/" + jid)
        self.assertEqual(report["results"][0]["status"], "invalid_output")
        client.ask.assert_not_called()
        self.assertEqual(client.ask_with_reasoning.call_args.args[1], BENCH_MAX_TOKENS)
        self.assertEqual(report["model_config"], {"model": "deepseek:deepseek-v4-pro", "effort": "high"})
        self.assertEqual(report["benchmark"]["fingerprint"], saved["fingerprint"])

    def test_bench_runs_multiple_models_in_parallel(self):
        self.call("/providers", {"id": "deepseek", "name": "DeepSeek", "kind": "deepseek",
                                 "key": "example-key"})
        saved = self.call("/benchmarks", {"name": "Parallel", "ids": ["capture-center"]})
        barrier = threading.Barrier(2)

        def answer(*args, **kwargs):
            # 两模型必须同时在跑才能过 barrier: 服务端若退回串行, 这里超时报错。
            barrier.wait(timeout=10)
            return ({"move": "D3", "explanation": "x"}, "reasoning", "")

        clients = []
        for _ in range(2):
            client = unittest.mock.Mock()
            client.ask_with_reasoning.side_effect = answer
            client.usage.return_value = {"api_calls": 1}
            clients.append(client)
        configs = [{"model": "deepseek:deepseek-v4-pro", "effort": "high"},
                   {"model": "deepseek:deepseek-v4-pro", "effort": "low"}]
        with patch("llmboard.ai_web.Studio._client", side_effect=clients):
            started = self.call("/bench", {"benchmark": saved["id"], "model_configs": configs})
            self.assertEqual(len(started["jobs"]), 2)
            self.assertEqual(started["model_configs"], configs)
            for jid in started["jobs"]:
                eventually(lambda jid=jid: self.call("/jobs/" + jid)["status"] == "complete")
        efforts = sorted(self.call("/reports/" + jid)["model_config"]["effort"]
                         for jid in started["jobs"])
        self.assertEqual(efforts, ["high", "low"])
        # 重复配置只跑一次; 空列表与超过并行上限直接拒绝 (不产生任务)。
        clients[0].ask_with_reasoning.side_effect = \
            lambda *args, **kwargs: ({"move": "D3", "explanation": "x"}, "r", "")
        with patch("llmboard.ai_web.Studio._client", side_effect=[clients[0]]):
            deduped = self.call("/bench", {"benchmark": saved["id"],
                                           "model_configs": [configs[0], configs[0]]})
        self.assertEqual(len(deduped["jobs"]), 1)
        eventually(lambda: self.call("/jobs/" + deduped["jobs"][0])["status"] == "complete")
        with self.assertRaises(HTTPError):
            self.call("/bench", {"benchmark": saved["id"], "model_configs": []})
        with self.assertRaises(HTTPError):
            self.call("/bench", {"benchmark": saved["id"], "model_configs": configs * 5})


if __name__ == "__main__":
    unittest.main()
