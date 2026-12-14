"""Automatic live credentials, game/color binding and operator-only prompt handout."""
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
import json
from pathlib import Path
import re
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.request
import urllib.error

from llmboard.server import Hub, Handler, _Httpd
from llmboard.invitations import board_command


class InvitationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hub = Hub(self.root, state_file=False)

    def tearDown(self):
        self.tmp.cleanup()

    def test_created_live_has_unique_id_and_credentials_before_join(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            games = list(pool.map(lambda _: self.hub.create_game(title="同名直播", kind="llm"), range(6)))
        self.assertEqual(len({s.id for s in games}), 6)
        secrets = []
        for session in games:
            self.assertRegex(session.id, r"^live-[0-9a-f]{12}$")
            data = json.loads(session.tokens_path().read_text())
            self.assertEqual(data["game"], session.id)
            self.assertRegex(data["black"], r"^[0-9a-f]{32}$")
            self.assertRegex(data["white"], r"^[0-9a-f]{32}$")
            self.assertIsNotNone(session.check_play_token({"coord": "Q16"}))
            self.assertTrue(session.summary()["tokens"])
            secrets.extend([data["black"], data["white"]])
        self.assertEqual(len(set(secrets)), 12)

    def test_prompts_are_separate_explicit_and_do_not_rotate_on_reload(self):
        session = self.hub.create_game(kind="llm", black="Mimo", white="Deepseek")
        before = session.tokens_path().read_bytes()
        invitation = self.hub.invitation(session.id)
        black, white = invitation["black"], invitation["white"]
        for own, other, color in ((black, white, "b"), (white, black, "w")):
            self.assertIn(own["token"], own["prompt"])
            self.assertNotIn(other["token"], own["prompt"])
            self.assertIn(f"--color {color} --token {own['token']}", own["prompt"])
            self.assertIn(f"--turn {color}", own["prompt"])
            commands = [line.strip() for line in own["prompt"].splitlines() if line.strip().startswith(("python ", "python3 "))]
            self.assertGreaterEqual(len(commands), 7)
            self.assertTrue(all(f"--game {session.id} " in line for line in commands))
            self.assertNotIn("<对局ID>", own["prompt"])
            self.assertNotIn("<黑方凭证>", own["prompt"])
        swapped = self.hub.invitation(session.id, black_environment="windows", white_environment="wsl")
        self.assertTrue(swapped["black"]["command"].startswith("python "))
        self.assertTrue(swapped["white"]["command"].startswith("python3 "))
        self.assertEqual(session.tokens_path().read_bytes(), before)
        restarted = Hub(self.root, state_file=False)
        again = restarted.invitation(session.id)
        self.assertEqual(again["black"]["token"], black["token"])
        self.assertEqual(again["white"]["token"], white["token"])

    def test_missing_or_malformed_live_tokens_fail_closed(self):
        session = self.hub.create_game(kind="llm")
        session.tokens_path().unlink()
        self.assertIn("凭证", session.check_play_token({"coord": "Q16"}))
        session.tokens_path().write_text("invalid json")
        self.assertIn("凭证", session.check_play_token({"coord": "Q16"}))
        session.tokens_path().write_text(json.dumps({"black": "only-one-side"}))
        self.assertIn("凭证", session.check_play_token({"coord": "Q16"}))

    def test_every_player_gets_the_same_cli_handoff(self):
        for name in ("GPT-6.1 Sol", "gPt-6.1-sol", "我的GPT选手", "DeepSeek V4.1 Flash"):
            session = self.hub.create_game(kind="llm", black=name, white="DeepSeek V4.1 Flash")
            before = session.tokens_path().read_bytes()
            invite = self.hub.invitation(session.id, black_environment="windows", white_environment="wsl")
            black, white = invite["black"], invite["white"]
            self.assertEqual(black["transport"], "cli")
            self.assertIn("board.py", black["command"])
            self.assertIn("wait --turn b", black["prompt"])
            self.assertNotIn("codex_player.py", black["prompt"])
            self.assertNotIn(white["token"], black["prompt"])
            self.assertIn(black["token"], black["prompt"])
            self.assertEqual(white["transport"], "cli")
            self.assertIn("wait --turn w", white["prompt"])
            self.assertEqual(session.tokens_path().read_bytes(), before)

    def test_wsl_handoff_points_at_the_mnt_path(self):
        session = self.hub.create_game(kind="llm", black="Mimo", white="GPT-6.1 Sol")
        white = self.hub.invitation(session.id, white_environment="wsl")["white"]
        self.assertEqual(white["transport"], "cli")
        self.assertIn("python3 ", white["command"])
        self.assertIn("/mnt/", white["command"])
        self.assertNotIn("codex_player.py", white["prompt"])

    def test_create_aborts_if_credentials_cannot_be_saved(self):
        before = {p for p in self.root.rglob('*') if p.is_file()}
        with patch("llmboard.invitations.write_text_atomic", side_effect=OSError("test: disk unavailable")):
            with self.assertRaises(OSError):
                self.hub.create_game(kind="llm")
        self.assertEqual(len(self.hub.games), 1)
        self.assertEqual(before, {p for p in self.root.rglob('*') if p.is_file()})

    def test_manual_games_stay_without_credentials_but_reject_stray_tokens(self):
        session = self.hub.create_game(kind="manual")
        self.assertFalse(session.tokens_path().exists())
        self.assertIsNone(session.check_play_token({"coord": "Q16"}))
        self.assertIn("--game", session.check_play_token({"coord": "Q16", "token": "wrong-game"}))

    def test_shell_specific_paths_and_quoting(self):
        root = r"E:\项目\围棋社\LLM棋盘"
        wsl = board_command(root, "live-123", "wsl")
        self.assertIn("/mnt/e/项目/围棋社/LLM棋盘/board.py", wsl)
        self.assertTrue(wsl.startswith("python3 "))
        windows = board_command("/mnt/e/项目/围棋社/LLM棋盘", "live-123", "windows")
        self.assertIn(r"E:\项目\围棋社\LLM棋盘\board.py", windows)
        self.assertTrue(windows.startswith("python "))


class InvitationHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hub = Hub(self.root, state_file=False)
        handler = type("InvitationHandler", (Handler,), {"hub": self.hub, "web_root": str(Path(__file__).parent / "web")})
        self.httpd = _Httpd(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(3)
        self.tmp.cleanup()

    def request(self, path, body=None, headers=None):
        h = {} if body is None else {"Content-Type": "application/json"}
        h.update(headers or {})
        req = urllib.request.Request(self.url + path, data=None if body is None else json.dumps(body).encode(), headers=h)
        with self.opener.open(req, timeout=3) as response:
            return json.load(response), response.headers

    def new_game(self):
        return self.request("/api/games", {"kind": "llm", "title": "凭证对局"})[0]["game"]["id"]

    def invite(self, gid):
        return self.request("/api/games/invite", {"id": gid})[0]

    def test_game_and_color_are_both_bound_and_default_board_is_protected(self):
        a, b = self.new_game(), self.new_game()
        ta, tb = self.invite(a), self.invite(b)
        wrong_requests = [
            (f"/g/{a}/api/play", {"coord": "Q16", "color": "b"}),
            (f"/g/{a}/api/play", {"coord": "Q16", "color": "b", "token": tb["black"]["token"]}),
            (f"/g/{a}/api/play", {"coord": "Q16", "color": "b", "token": ta["white"]["token"]}),
            (f"/g/{a}/api/play", {"coord": "D4", "color": "w", "token": ta["white"]["token"]}),
            ("/api/play", {"coord": "Q16", "color": "b", "token": ta["black"]["token"]}),
        ]
        original = {s.id: (s.version, s.file.read_bytes()) for s in self.hub.games.values()}
        for path, body in wrong_requests:
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.request(path, body)
            self.assertEqual(caught.exception.code, 403)
        self.assertEqual(original, {s.id: (s.version, s.file.read_bytes()) for s in self.hub.games.values()})
        self.request(f"/g/{a}/api/play", {"coord": "Q16", "color": "b", "token": ta["black"]["token"]})
        self.request(f"/g/{a}/api/play", {"coord": "D4", "color": "w", "token": ta["white"]["token"]})
        self.request(f"/g/{b}/api/play", {"coord": "Q16", "color": "b", "token": tb["black"]["token"]})
        self.assertEqual(self.hub.session(a).snapshot()["move_number"], 2)
        self.assertEqual(self.hub.session(b).snapshot()["move_number"], 1)
        self.assertEqual(self.hub.session().snapshot()["move_number"], 0)

    def test_public_responses_and_sgf_do_not_disclose_tokens(self):
        gid = self.new_game()
        invitation, headers = self.request("/api/games/invite", {"id": gid})
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        secret = [invitation[s]["token"] for s in ("black", "white")]
        for path in ("/api/health", "/api/games", "/api/lobby", f"/g/{gid}/api/state"):
            data, _ = self.request(path)
            for token in secret:
                self.assertNotIn(token, json.dumps(data))
        sgf = self.hub.session(gid).file.read_text()
        for token in secret:
            self.assertNotIn(token, sgf)
        with self.assertRaises(urllib.error.HTTPError):
            self.request("/api/games/invite")

    def test_foreign_origin_and_host_cannot_read_operator_credentials(self):
        gid = self.new_game()
        for headers in ({"Origin": "https://unrelated.example"}, {"Host": "unrelated.example"}, {"Sec-Fetch-Site": "cross-site"}):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.request("/api/games/invite", {"id": gid}, headers)
            self.assertEqual(caught.exception.code, 403)
        # WSL/LAN players still use /g/<id>/api/play, but cannot collect both tokens.
        handler = object.__new__(Handler)
        handler.client_address = ("172.24.29.205", 12345)
        handler.headers = Message()
        handler.headers["Host"] = "127.0.0.1:8765"
        self.assertFalse(handler._local_operator())


if __name__ == "__main__":
    unittest.main(verbosity=2)
