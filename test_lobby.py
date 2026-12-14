"""Lobby lifecycle, spectator isolation, stale evaluation and human-vs-AI tests."""
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error

from llmboard.server import Hub, Handler, _Httpd
from llmboard.game import Game, GameError
from llmboard.katago import build_query


class FakeEngine:
    enabled = True

    def __init__(self):
        self.calls = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()

    def describe(self):
        return {"enabled": True, "model": "test-only"}

    def analyze(self, **query):
        self.calls.append(query)
        self.started.set()
        self.release.wait(4)
        n = len(query["moves"])
        move = ["Q16", "D4", "D16", "Q4", "K10"][n % 5]
        return {"ok": True, "turn": query["turn"], "visits": 150,
                "root": {"winrate": .7, "score_lead": 4.5},
                "moves": [{"move": move, "winrate": .7, "score_lead": 4.5}]}


def eventually(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.01)
    raise AssertionError("background task did not settle")


class LobbyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.engine = FakeEngine()
        self.hub = Hub(self.root, state_file=False, engine=self.engine)

    def tearDown(self):
        self.engine.release.set()
        eventually(lambda: not self.hub._evaluation_running)
        eventually(lambda: not any(s.ai_thinking for s in self.hub.games.values()))
        self.tmp.cleanup()

    def test_saved_imported_llm_and_manual_lifecycle(self):
        manual = self.hub.create_game(kind="manual", title="打谱")
        self.assertFalse(manual.summary()["in_history"])
        self.assertFalse(manual.summary()["live"])
        self.hub.save_to_history(manual.id)
        self.assertTrue(manual.summary()["in_history"])
        llm = self.hub.create_game(kind="llm", title="LLM")
        self.assertTrue(llm.summary()["live"])
        llm.mutate(lambda game: game.play("Q16"))
        self.assertTrue(llm.summary()["in_history"])
        version, content = llm.version, llm.file.read_bytes()
        self.hub.save_to_history(llm.id, close=True)
        self.assertFalse(llm.summary()["live"])
        self.assertTrue(llm.snapshot()["game_over"])
        self.assertEqual(llm.version, version + 1)
        self.assertEqual(llm.file.read_bytes(), content)
        imported = self.hub.open_text("(;SZ[19]PB[A]PW[B]RE[W+R];B[pd])", title="导入")
        self.assertTrue(imported.summary()["in_history"])
        self.assertFalse(imported.summary()["live"])
        reload = Hub(self.root, state_file=False)
        self.assertEqual(reload.session(llm.id).kind, "llm")
        self.assertTrue(reload.session(llm.id).closed)
        self.assertTrue(reload.session(manual.id).in_history)

    def test_spectators_and_list_never_move_shared_cursor(self):
        game = self.hub.create_game(kind="llm")
        game.mutate(lambda g: g.play("Q16"))
        game.mutate(lambda g: g.play("D4"))
        node = game.game.current.id
        version, content = game.version, game.file.read_bytes()
        self.assertEqual(game.view(0)["move_number"], 0)
        self.assertEqual(game.view("end")["move_number"], 2)
        self.assertEqual(game.game.current.id, node)
        self.assertEqual(game.version, version)
        self.assertEqual(game.file.read_bytes(), content)
        game.game.goto_root()
        self.assertEqual(game.summary()["move_number"], 2)
        self.assertEqual(game.game.current.id, 0)

    def test_two_passes_end_live_without_fabricating_result(self):
        session = self.hub.create_game(kind="llm")
        session.mutate(lambda g: g.play("pass"))
        session.mutate(lambda g: g.play("pass"))
        summary = session.summary()
        self.assertFalse(summary["live"])
        self.assertTrue(summary["in_history"])
        self.assertEqual(summary["result"], "")

    def test_import_local_history_preserves_bytes_and_skips_backup(self):
        game = self.root / "games/历史.sgf"
        content = "(;SZ[9]PB[A]PW[B];B[aa])\n"
        game.write_text(content, encoding="utf-8")
        (self.root / "games/_backup.sgf").write_text(content, encoding="utf-8")
        self.hub.discover_history()
        found = next(s for s in self.hub.games.values() if s.file == game.resolve())
        self.assertTrue(found.summary()["in_history"])
        self.assertEqual(game.read_text(encoding="utf-8"), content)
        self.assertFalse(any(s.file.name == "_backup.sgf" for s in self.hub.games.values()))

    def test_removed_history_does_not_reappear_on_restart(self):
        session = self.hub.create_game(kind="manual", title="移出列表")
        self.hub.remove(session.id)
        reload = Hub(self.root, state_file=False)
        self.assertFalse(any(s.file == session.file for s in reload.games.values()))
        reopened = reload.open_path(session.file)
        self.assertTrue(reopened.summary()["in_history"])

    def test_shutdown_discards_inflight_ai_reply(self):
        session = self.hub.create_game(kind="katago", human_color="w")
        self.engine.release.clear()
        self.hub.request_ai_turn(session)
        self.assertTrue(self.engine.started.wait(2))
        original = session.file.read_bytes()
        self.hub._closing = True
        self.engine.release.set()
        eventually(lambda: not session.ai_thinking)
        self.assertEqual(session.file.read_bytes(), original)

    def test_evaluation_white_perspective_and_per_game_cache(self):
        a = self.hub.create_game(kind="llm", title="A")
        b = self.hub.create_game(kind="llm", title="B")
        b.mutate(lambda g: g.play("Q16"))
        versions = (a.version, b.version)
        self.hub.request_evaluation(a)
        self.hub.request_evaluation(b)
        eventually(lambda: a.evaluation.get("status") == "ready" and b.evaluation.get("status") == "ready")
        self.assertAlmostEqual(a.summary()["evaluation"]["black_winrate"], .7)
        self.assertAlmostEqual(b.summary()["evaluation"]["black_winrate"], .3)
        self.assertEqual(b.summary()["evaluation"]["black_score_lead"], -4.5)
        self.assertEqual((a.version, b.version), versions)
        count = len(self.engine.calls)
        self.hub.request_evaluation(a)
        self.hub.request_evaluation(b)
        self.assertEqual(len(self.engine.calls), count)

    def test_delayed_evaluation_never_labels_new_position(self):
        self.engine.release.clear()
        session = self.hub.create_game(kind="llm")
        self.hub.request_evaluation(session)
        self.assertTrue(self.engine.started.wait(2))
        session.mutate(lambda g: g.play("Q16"))
        self.assertNotIn("black_winrate", session.summary()["evaluation"])
        self.engine.release.set()
        eventually(lambda: not self.hub._evaluation_running)
        self.assertNotIn("black_winrate", session.summary()["evaluation"])
        self.hub.request_evaluation(session)
        eventually(lambda: session.evaluation.get("status") == "ready")
        self.assertEqual(session.evaluation["move_number"], 1)

    def test_no_engine_no_fake_probability_and_no_ai_game_created(self):
        self.hub.engine = None
        session = self.hub.create_game(kind="llm")
        self.hub.request_evaluation(session)
        self.assertEqual(session.summary()["evaluation"]["status"], "disabled")
        self.assertNotIn("black_winrate", session.summary()["evaluation"])
        count = len(self.hub.games)
        with self.assertRaises(GameError):
            self.hub.create_game(kind="katago")
        self.assertEqual(len(self.hub.games), count)

    def test_handicap_query_has_explicit_first_player(self):
        query = build_query("handicap", [], initial_stones=[["B", "Q16"]], turn="w")
        self.assertEqual(query["initialPlayer"], "W")

    def test_katago_reply_is_once_and_isolated(self):
        session = self.hub.create_game(kind="katago", human_color="b")
        main = self.hub.session()
        original = main.file.read_bytes()
        session.mutate(lambda g: g.play("Q16"))
        self.engine.release.clear()
        self.assertTrue(self.hub.request_ai_turn(session))
        self.assertTrue(self.engine.started.wait(2))
        self.assertFalse(self.hub.request_ai_turn(session))
        self.engine.release.set()
        eventually(lambda: not session.ai_thinking)
        self.assertEqual(session.snapshot()["move_number"], 2)
        self.assertEqual(session.snapshot()["turn"], "b")
        self.assertEqual(main.file.read_bytes(), original)
        self.assertEqual(len(self.engine.calls), 1)


class LobbyHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.engine = FakeEngine()
        self.hub = Hub(self.root, state_file=False, engine=self.engine)
        handler = type("LobbyHandler", (Handler,), {"hub": self.hub, "web_root": str(Path(__file__).parent / "web")})
        self.httpd = _Httpd(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self):
        self.engine.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(3)
        eventually(lambda: not self.hub._evaluation_running and not any(s.ai_thinking for s in self.hub.games.values()))
        self.tmp.cleanup()

    def request(self, path, body=None):
        req = urllib.request.Request(self.url + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={} if body is None else {"Content-Type": "application/json"})
        with self.opener.open(req, timeout=3) as response:
            return json.load(response)

    def test_create_save_archive_and_lobby_routes(self):
        created = self.request("/api/games", {"kind": "llm", "title": "并行直播"})
        gid = created["game"]["id"]
        self.assertTrue(created["game"]["live"])
        credentials = self.request("/api/games/invite", {"id": gid})
        self.request(f"/g/{gid}/api/play", {"coord": "Q16", "token": credentials["black"]["token"], "color": "b"})
        before = self.hub.session(gid).file.read_bytes()
        view = self.request(f"/g/{gid}/api/state?view=0")
        self.assertEqual(view["move_number"], 0)
        self.assertEqual(self.request(f"/g/{gid}/api/state")["move_number"], 1)
        lobby = self.request("/api/lobby")
        self.assertIn(gid, [g["id"] for g in lobby["games"] if g["live"]])
        saved = self.request("/api/games/archive", {"id": gid})
        self.assertTrue(saved["game"]["in_history"])
        self.assertEqual(self.hub.session(gid).file.read_bytes(), before)
        self.request("/api/games/archive", {"id": gid, "close": True})
        with self.assertRaises(urllib.error.HTTPError):
            self.request(f"/g/{gid}/api/play", {"coord": "D4"})

    def test_human_white_katago_opens_and_double_click_does_not_play_its_turn(self):
        self.engine.release.clear()
        created = self.request("/api/games", {"kind": "katago", "human_color": "w"})
        gid = created["game"]["id"]
        self.assertTrue(self.engine.started.wait(2))
        with self.assertRaises(urllib.error.HTTPError):
            self.request(f"/g/{gid}/api/play", {"coord": "D4"})
        self.engine.release.set()
        eventually(lambda: not self.hub.session(gid).ai_thinking)
        self.assertEqual(self.request(f"/g/{gid}/api/state")["move_number"], 1)
        self.assertEqual(self.hub.session(gid).summary()["white"], "我")


if __name__ == "__main__":
    unittest.main(verbosity=2)
