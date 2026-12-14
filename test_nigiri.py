"""Nigiri is drawn once; resolved names, turns and credentials remain consistent."""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from llmboard.game import GameError
from llmboard.nigiri import draw_nigiri
from llmboard.server import Handler, Hub, _Httpd
from test_lobby import FakeEngine, eventually


class NigiriTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hub = Hub(self.root, state_file=False)

    def tearDown(self):
        self.tmp.cleanup()

    def create(self, draw=6, **kwargs):
        args = {"kind": "llm", "color_assignment": "nigiri", "nigiri_guess": "odd",
                "player_a": "Mimo", "player_b": "Deepseek"}
        args.update(kwargs)
        with patch("llmboard.nigiri.secrets.randbelow", return_value=draw) as random:
            session = self.hub.create_game(**args)
        random.assert_called_once_with(20)
        return session

    def test_each_parity_has_ten_equally_likely_outcomes(self):
        results = []
        for draw in range(20):
            with patch("llmboard.nigiri.secrets.randbelow", return_value=draw):
                results.append(draw_nigiri("A", "B", "odd"))
        self.assertEqual([r["stones"] for r in results], list(range(1, 21)))
        self.assertEqual(sum(r["player_a_color"] == "b" for r in results), 10)

    def test_both_guesses_assign_correct_names_and_sgf(self):
        for guess in ("odd", "even"):
            for draw in (6, 7):
                with self.subTest(guess=guess, draw=draw):
                    session = self.create(draw, nigiri_guess=guess)
                    a_black = (guess == "odd") == (draw == 6)
                    summary = session.summary()
                    self.assertEqual(summary["black"], "Mimo" if a_black else "Deepseek")
                    self.assertEqual(summary["white"], "Deepseek" if a_black else "Mimo")
                    self.assertEqual(summary["turn"], "b")
                    self.assertEqual(summary["move_number"], 0)
                    self.assertEqual(session.nigiri["stones"], draw + 1)
                    self.assertIn("猜先", session.game.root.get("GC"))
                    self.assertEqual(session.snapshot()["game"]["nigiri"], session.nigiri)
                    self.assertEqual(session.view("end")["game"]["nigiri"], session.nigiri)

    def test_swapped_players_receive_only_their_resolved_color_token(self):
        session = self.create(7)  # A guessed odd; eight stones -> B plays black.
        invite = self.hub.invitation(session.id, black_environment="windows", white_environment="wsl")
        self.assertEqual(invite["black"]["name"], "Deepseek")
        self.assertEqual(invite["white"]["name"], "Mimo")
        for side, color in (("black", "b"), ("white", "w")):
            player = invite[side]
            other = invite["white" if side == "black" else "black"]
            self.assertIn(f"你的棋手名称：{player['name']}", player["prompt"])
            self.assertIn(f"--color {color} --token {player['token']}", player["prompt"])
            self.assertIn("抓得 8 子", player["prompt"])
            self.assertNotIn(other["token"], player["prompt"])
            self.assertIsNone(session.check_play_token({"color": color, "token": player["token"]}))
            self.assertIsNotNone(session.check_play_token({"color": color, "token": other["token"]}))
            if color == "b":
                session.mutate(lambda g: g.play("Q16"))

    def test_refresh_invite_history_and_restart_never_redraw_or_rotate(self):
        session = self.create(7)
        original = session.file.read_bytes(), session.tokens_path().read_bytes(), session.nigiri.copy()
        with patch("llmboard.nigiri.secrets.randbelow", side_effect=AssertionError("must not re-draw")):
            session.summary()
            session.view("end")
            self.hub.invitation(session.id)
            self.hub.save_to_history(session.id)
            restarted = Hub(self.root, state_file=False)
            same = restarted.session(session.id)
            restarted.invitation(session.id, black_environment="wsl", white_environment="windows")
        self.assertEqual((same.file.read_bytes(), same.tokens_path().read_bytes(), same.nigiri), original)
        self.assertEqual(same.summary()["white"], "Mimo")

    def test_fixed_assignment_and_existing_games_are_untouched(self):
        main = self.hub.session()
        before = main.file.read_bytes(), main.version, main.summary()
        with patch("llmboard.nigiri.secrets.randbelow", side_effect=AssertionError("fixed must not draw")):
            fixed = self.hub.create_game(kind="llm", black="既定黑方", white="既定白方")
        self.assertIsNone(fixed.nigiri)
        self.assertEqual(fixed.summary()["black"], "既定黑方")
        self.create()
        self.assertEqual((main.file.read_bytes(), main.version, main.summary()), before)

    def test_invalid_assignment_guess_and_handicap_create_no_files(self):
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        for args in ({"color_assignment": "invalid"}, {"nigiri_guess": "invalid"}, {"handicap": 2}):
            with self.subTest(args=args), self.assertRaises(GameError):
                self.hub.create_game(kind="llm", **({"color_assignment": "nigiri"} | args))
        self.assertEqual(len(self.hub.games), 1)
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}, before)

    def test_human_color_tracks_the_guess_and_ai_only_opens_as_black(self):
        engine = FakeEngine()
        self.hub.engine = engine
        for draw, human in ((6, "b"), (7, "w")):
            session = self.create(draw, kind="katago", player_a="我", player_b="KataGo")
            self.assertEqual(session.human_color, human)
            self.assertFalse(session.tokens_path().exists())
            self.assertEqual(self.hub.request_ai_turn(session), human == "w")
            eventually(lambda: not session.ai_thinking)
            self.assertEqual(session.summary()["move_number"], 1 if human == "w" else 0)
            self.assertEqual(session.summary()["turn"], human)
            self.assertEqual(session.summary()["black" if human == "w" else "white"], "KataGo")

    def test_two_games_keep_separate_results_and_credentials(self):
        a, b = self.create(6), self.create(7, nigiri_guess="even")
        original = a.file.read_bytes(), a.tokens_path().read_bytes(), a.nigiri.copy()
        self.assertNotEqual(a.id, b.id)
        self.assertNotEqual(a.tokens_path().read_bytes(), b.tokens_path().read_bytes())
        b.mutate(lambda g: g.play("Q16"))
        self.assertEqual((a.file.read_bytes(), a.tokens_path().read_bytes(), a.nigiri), original)


class NigiriHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hub = Hub(self.tmp.name, state_file=False, engine=FakeEngine())
        handler = type("NigiriHandler", (Handler,), {"hub": self.hub, "web_root": str(Path(__file__).parent / "web")})
        self.httpd = _Httpd(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(3)
        eventually(lambda: not any(s.ai_thinking for s in self.hub.games.values()))
        self.tmp.cleanup()

    def request(self, path, body=None):
        req = urllib.request.Request(self.url + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={} if body is None else {"Content-Type": "application/json"})
        with self.opener.open(req, timeout=3) as response:
            return json.load(response)

    def test_creation_response_state_and_invite_agree_on_final_black(self):
        with patch("llmboard.nigiri.secrets.randbelow", return_value=7):
            created = self.request("/api/games", {"kind": "llm", "color_assignment": "nigiri",
                                   "nigiri_guess": "odd", "player_a": "Mimo", "player_b": "Deepseek"})["game"]
        self.assertEqual(created["black"], "Deepseek")
        gid, result = created["id"], created["nigiri"]
        state = self.request(f"/g/{gid}/api/state?view=end")
        self.assertEqual(state["game"]["nigiri"], result)
        invite = self.request("/api/games/invite", {"id": gid})
        self.assertEqual(invite["black"]["name"], "Deepseek")
        self.assertEqual(invite["game"]["nigiri"], result)

    def test_katago_creation_opens_for_human_who_lost_guess(self):
        with patch("llmboard.nigiri.secrets.randbelow", return_value=7):
            created = self.request("/api/games", {"kind": "katago", "color_assignment": "nigiri",
                                   "nigiri_guess": "odd", "player_a": "我", "player_b": "KataGo"})["game"]
        session = self.hub.session(created["id"])
        eventually(lambda: not session.ai_thinking)
        self.assertEqual(session.summary()["black"], "KataGo")
        self.assertEqual(session.summary()["human_color"], "w")
        self.assertEqual(session.summary()["move_number"], 1)

    def test_handicap_nigiri_request_is_rejected_without_new_session(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/games", {"kind": "llm", "color_assignment": "nigiri", "handicap": 2})
        self.assertEqual(error.exception.code, 400)
        self.assertEqual(len(self.hub.games), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
