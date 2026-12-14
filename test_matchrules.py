"""Tournament thresholds, durable consecutive plies, player packets and safe liberties."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from types import SimpleNamespace

from llmboard.adjudication import RefereeState, normalized_evaluation
from llmboard.cli import cmd_wait
from llmboard.game import Game, GameError, LETTERS
from llmboard.katago import KataGoEngine, build_query
from llmboard.observation import liberties, observe
from llmboard.server import Handler, Hub, _Httpd
from test_lobby import FakeEngine, eventually


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ref = RefereeState(self.root, "test")

    def tearDown(self):
        self.tmp.cleanup()

    def accept(self, n, wr=.999, lead=40, visits=3000, parent=None, engine="test"):
        result = {"status": "ready", "position": f"p{n}", "move_number": n,
                  "black_winrate": wr, "black_score_lead": lead, "visits": visits}
        data = self.ref.candidate(result, parent or f"p{n-1}", engine)
        self.ref.store(data)
        return data

    def test_earliest_verdict_is_180_not_179(self):
        for n in range(151, 180):
            self.assertIsNone(self.accept(n)["decision"])
        result = self.accept(180)
        self.assertEqual(len(result["window"]), 30)
        self.assertEqual(result["decision"]["result"], "B+")
        self.assertEqual(result["decision"]["from_move"], 151)

    def test_strict_thresholds_and_same_winner(self):
        for kwargs in ({"wr": .995}, {"lead": 30}, {"visits": 2000},
                       {"wr": .001, "lead": 40}, {"wr": .999, "lead": -40}):
            with self.subTest(kwargs=kwargs):
                self.ref.data = self.ref.empty()
                self.accept(151)
                self.assertEqual(self.accept(152, **kwargs)["window"], [])

    def test_white_is_symmetric_and_winner_switch_starts_at_one(self):
        self.accept(151)
        self.assertEqual(len(self.accept(152, wr=.001, lead=-40)["window"]), 1)
        for n in range(153, 182):
            result = self.accept(n, wr=.001, lead=-40)
        self.assertEqual(result["decision"]["result"], "W+")
        self.assertEqual(result["decision"]["from_move"], 152)

    def test_skipped_ply_branch_and_engine_change_break_streak(self):
        self.accept(151)
        self.assertEqual(len(self.accept(153)["window"]), 1)
        self.assertEqual(len(self.accept(154, parent="different-branch")["window"]), 1)
        self.assertEqual(len(self.accept(155, engine="new-model")["window"]), 1)

    def test_repeat_query_does_not_count_a_second_time(self):
        first = self.accept(151)
        second = self.accept(151)
        self.assertEqual(first, second)
        self.assertEqual(len(second["events"]), 1)

    def test_pre150_positions_do_not_count(self):
        self.assertEqual(self.accept(150)["window"], [])
        self.assertEqual(len(self.accept(151)["window"]), 1)

    def test_restart_recovers_and_corrupt_record_resets(self):
        self.accept(151)
        self.accept(152)
        reload = RefereeState(self.root, "test")
        self.assertEqual(len(reload.data["window"]), 2)
        reload.path.write_text("broken", encoding="utf-8")
        self.assertEqual(RefereeState(self.root, "test").data["window"], [])

    def test_actual_root_visits_and_explicit_black_perspective(self):
        query = build_query("x", [], visits=3000, turn="w")
        self.assertEqual(query["overrideSettings"], {"reportAnalysisWinratesAs": "BLACK"})
        engine = KataGoEngine(self.root, {"enabled": False, "model": "test"})
        res = engine._normalize({"rootInfo": {"winrate": .999, "scoreLead": 40, "visits": 1700},
                                 "moveInfos": []}, "w", 3000, 1)
        self.assertEqual(res["visits"], 1700)
        self.assertEqual(res["requested_visits"], 3000)
        self.assertAlmostEqual(res["root"]["winrate"], .001)
        self.assertEqual(res["root"]["score_lead"], -40)

    def test_invalid_engine_values_never_produce_a_valid_result(self):
        for wr, lead in ((float("nan"), 40), (.999, float("inf")), (1.1, 40)):
            with self.assertRaises(GameError):
                normalized_evaluation({"ok": True, "turn": "b", "visits": 3000,
                                       "root": {"winrate": wr, "score_lead": lead}}, Game())

    def test_both_handouts_use_the_shared_policy_and_official_tools(self):
        from llmboard.matchrules import policy_text
        hub = Hub(self.root, state_file=False)
        session = hub.create_game(kind="llm")
        invite = hub.invitation(session.id)
        for side in ("black", "white"):
            prompt = invite[side]["prompt"]
            self.assertIn(policy_text(), prompt)
            self.assertIn(" observe\n", prompt)
            self.assertIn(" liberties Q16\n", prompt)
            self.assertIn("--if-version <版本> --comment", prompt)
            self.assertIn(" resign --color ", prompt)
            self.assertNotIn(" matrix --plain\n", prompt)


class ObservationTests(unittest.TestCase):
    def test_compact_packet_has_coordinates_one_version_and_no_referee_estimates(self):
        g = Game(9)
        g.play("D4")
        st = dict(g.state_dict(), version=7, game={"id": "one"}, file="secret-path",
                  evaluation={"black_winrate": .999}, katago={"model": "engine"})
        packet = observe(st)
        self.assertEqual(packet["game_id"], "one")
        self.assertEqual(packet["version"], 7)
        self.assertEqual(packet["board"]["rows"][0]["row"], 9)
        self.assertEqual(packet["board"]["rows"][5]["cells"][3], "X")
        self.assertNotIn("I", packet["board"]["columns"])
        for key in ("tree", "path", "file", "evaluation", "katago"):
            self.assertNotIn(key, packet)

    def test_unique_liberties_and_chain_dedup(self):
        g = Game.from_sgf("(;SZ[9]AB[aa][ba]AW[ab])")
        st = g.state_dict()
        result = liberties(st, ["A9", "B9"])
        self.assertEqual(len(result["groups"]), 1)
        group = result["groups"][0]
        self.assertEqual(group["stone_count"], 2)
        self.assertEqual(set(group["liberties"]), {"C9", "B8"})
        self.assertEqual(group["liberty_count"], 2)

    def test_empty_and_invalid_points_never_simulate_moves(self):
        g = Game(13)
        for coord in ("D4", "I9", "Q16", "pass", "pd", "A0"):
            with self.subTest(coord=coord), self.assertRaises(GameError):
                liberties(g.state_dict(), [coord])
        self.assertEqual(liberties(g.state_dict())["groups"], [])

    def test_one_liberty_is_atari_and_reads_do_not_mutate(self):
        g = Game.from_sgf("(;SZ[9]AB[aa]AW[ba])")
        original = g.to_sgf()
        self.assertTrue(liberties(g.state_dict(), ["A9"])["groups"][0]["in_atari"])
        observe(g.state_dict())
        self.assertEqual(g.to_sgf(), original)

    def test_wait_cannot_shortcut_a_referee_pause_or_finished_match(self):
        args = SimpleNamespace(turn="b", since=None, timeout=0, quiet=True)
        api = SimpleNamespace(state=lambda: {"turn": "b", "can_play": False},
                              wait=lambda *a: {"wait_reason": "timeout"})
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cmd_wait(args, api), 3)
            api.state = lambda: {"turn": "b", "game_over": True}
            api.wait = lambda *a: self.fail("finished games must not wait")
            self.assertEqual(cmd_wait(args, api), 0)


class RefereeEngine(FakeEngine):
    def __init__(self):
        super().__init__()
        self.actual = 3011
        self.winrate = .999
        self.lead = 40

    def analyze(self, **query):
        self.calls.append(query)
        self.started.set()
        self.release.wait(5)
        black = query["turn"] == "b"
        return {"ok": True, "turn": query["turn"], "visits": self.actual,
                "root": {"winrate": self.winrate if black else 1-self.winrate,
                         "score_lead": self.lead if black else -self.lead}}


class RefereeHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.engine = RefereeEngine()
        self.hub = Hub(self.root, state_file=False, engine=self.engine)
        self.session = self.hub.create_game(kind="llm", black="A", white="B")
        self.coords = iter([f"{c}{r}" for r in range(19, 0, -1) for c in LETTERS])
        def seed(game):
            while game.state_dict()["move_number"] < 150:
                try: game.play(next(self.coords))
                except GameError: pass
        self.session.mutate(seed)
        handler = type("RefereeHandler", (Handler,), {"hub": self.hub, "web_root": str(Path(__file__).parent / "web")})
        self.httpd = _Httpd(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.tokens = json.loads(self.session.tokens_path().read_text())

    def tearDown(self):
        self.hub._closing = True
        self.engine.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(3)
        eventually(lambda: not self.hub._referee_running and not self.hub._evaluation_running, timeout=6)
        self.tmp.cleanup()

    def request(self, path, body=None):
        req = urllib.request.Request(self.url + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={} if body is None else {"Content-Type": "application/json"})
        with self.opener.open(req, timeout=3) as response:
            return json.load(response)

    def step(self):
        def play(game):
            while True:
                try: return game.play(next(self.coords))
                except GameError: pass
        self.session.mutate(play)

    def settle(self):
        eventually(lambda: self.session.referee.data.get("move_number") == self.session.game.state_dict()["move_number"]
                   and self.session.referee.pending is None, timeout=6)

    def test_server_judges_exactly_at_180_without_any_spectator_poll(self):
        before = self.hub.session().file.read_bytes()
        for n in range(151, 181):
            self.step()
            self.settle()
            self.assertEqual(self.session.closed, n == 180)
        self.assertEqual(self.session.game.root.get("RE"), "B+")
        self.assertIn("151–180", self.session.game.root.get("GC"))
        self.assertEqual(len(self.engine.calls), 30)
        self.assertTrue(all(q["visits"] == 3000 for q in self.engine.calls))
        self.assertEqual(len(self.session.referee.data["window"]), 30)
        self.assertEqual(self.hub.session().file.read_bytes(), before)
        with self.assertRaises(urllib.error.HTTPError):
            self.request(f"/g/{self.session.id}/api/play", {"coord": "T1", "token": self.tokens["black"]})
        with self.assertRaises(urllib.error.HTTPError):
            self.request(f"/g/{self.session.id}/api/comment", {"text": "too late"})

    def test_pending_referee_blocks_moves_and_wait_then_releases(self):
        self.engine.release.clear()
        self.step()
        self.assertTrue(self.engine.started.wait(2))
        state = self.request(f"/g/{self.session.id}/api/observe")
        self.assertFalse(state["can_play"])
        self.assertTrue(state["referee"]["blocking"])
        original = self.session.file.read_bytes()
        color = self.session.game.state_dict()["turn"]
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request(f"/g/{self.session.id}/api/play", {"coord": "T1", "color": color,
                         "token": self.tokens["black" if color == "b" else "white"]})
        self.assertEqual(error.exception.code, 409)
        reason, _ = self.session.wait(None, turn=color, timeout=.03)
        self.assertEqual(reason, "timeout")
        self.assertEqual(self.session.file.read_bytes(), original)
        self.engine.release.set()
        self.settle()
        self.assertTrue(self.session.snapshot()["can_play"])

    def test_two_final_passes_still_count_as_two_plies_for_the_referee(self):
        for _ in range(28):
            self.step(); self.settle()
        for _ in range(2):
            self.session.mutate(lambda game: game.play("pass"))
            self.settle()
        self.assertEqual(self.session.game.state_dict()["move_number"], 180)
        self.assertEqual(self.session.game.root.get("RE"), "B+")
        self.assertEqual(len(self.session.referee.data["window"]), 30)

    def test_low_actual_visits_pause_and_reset_then_retry_same_position_once(self):
        self.step(); self.settle()
        self.engine.actual = 2000
        with patch("llmboard.adjudication.threading.Timer") as retry:
            self.step(); self.settle()
            eventually(lambda: retry.call_count == 1)
            self.assertEqual(retry.call_args.args[0], 30)
            retry.return_value.start.assert_called_once()
        self.assertEqual(self.session.referee.data["status"], "error")
        self.assertEqual(self.session.referee.data["window"], [])
        self.assertFalse(self.session.snapshot()["can_play"])
        self.engine.actual = 3011
        self.session.referee.attempted = -float("inf")
        self.hub.request_judgment(self.session)
        self.settle()
        self.assertEqual(len(self.session.referee.data["window"]), 1)
        for _ in range(4): self.hub.request_judgment(self.session)
        self.assertEqual(len(self.session.referee.data["window"]), 1)

    def test_restart_preserves_checked_position_without_recounting(self):
        self.step(); self.settle()
        self.step(); self.settle()
        before = len(self.engine.calls)
        reload = Hub(self.root, state_file=False, engine=self.engine)
        same = reload.session(self.session.id)
        self.assertEqual(len(same.referee.data["window"]), 2)
        self.assertTrue(same.snapshot()["can_play"])
        self.assertEqual(len(self.engine.calls), before)

    def test_stale_response_after_admin_reset_never_counts(self):
        self.engine.release.clear()
        self.step()
        self.assertTrue(self.engine.started.wait(2))
        self.session.mutate(lambda game: game.new_game())
        self.engine.release.set()
        eventually(lambda: not self.hub._referee_running)
        self.assertEqual(self.session.referee.data["window"], [])
        self.assertIsNone(self.session.game.root.get("RE"))

    def test_resign_checks_identity_even_out_of_turn_and_preserves_moves(self):
        count = self.session.game.state_dict()["move_number"]
        gid = self.session.id
        with self.assertRaises(urllib.error.HTTPError) as wrong:
            self.request(f"/g/{gid}/api/resign", {"color": "w", "token": self.tokens["black"]})
        self.assertEqual(wrong.exception.code, 403)
        res = self.request(f"/g/{gid}/api/resign", {"color": "w", "token": self.tokens["white"]})
        self.assertEqual(res["result"], "B+R")
        self.assertEqual(res["state"]["move_number"], count)

    def test_observe_and_liberties_route_are_isolated_and_read_only(self):
        gid = self.session.id
        before = self.session.file.read_bytes(), self.session.version
        packet = self.request(f"/g/{gid}/api/observe")
        groups = self.request(f"/g/{gid}/api/liberties")
        self.assertEqual(packet["game_id"], gid)
        self.assertEqual(groups["game_id"], gid)
        self.assertEqual(packet["version"], groups["version"])
        self.assertNotIn("black_winrate", json.dumps(packet))
        self.assertEqual((self.session.file.read_bytes(), self.session.version), before)

    def test_version_guard_rejects_stale_move_and_comment_is_atomic(self):
        gid, version = self.session.id, self.session.version
        body = {"coord": "T1", "color": "b", "token": self.tokens["black"], "if_version": version-1}
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request(f"/g/{gid}/api/play", body)
        self.assertEqual(error.exception.code, 409)
        body.update(if_version=version, comment="同手棋评")
        self.request(f"/g/{gid}/api/play", body)
        self.assertEqual(self.session.game.current.get("C"), "同手棋评")
        self.settle()


if __name__ == "__main__":
    unittest.main(verbosity=2)
