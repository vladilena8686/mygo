"""Neither player sees notes; local viewer access and the original SGF retain them."""
import contextlib
from email.message import Message
import http.client
import io
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
import urllib.error
import urllib.request

from llmboard.annotations import player_packet, public_sgf
from llmboard.adjudication import RefereeState
from llmboard.cli import cmd_intel, cmd_json, cmd_state, cmd_tree, _print_state
from llmboard.game import Game
from llmboard.matchrules import RULES_VERSION, JUDGE_RULES_VERSION, ANNOTATION_MAX_LENGTH
from llmboard.observation import observe
from llmboard.server import Hub, Handler, _Httpd


BLACK_NOTE = "BLACK_PRIVATE_NOTE: 本手巩固右边，不向棋手回传。"
WHITE_NOTE = "WHITE_PRIVATE_NOTE: 本手保留左下变化，不向棋手回传。"


class AnnotationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hub = Hub(self.root, state_file=False)
        self.session = self.hub.create_game(kind="llm", black="A", white="B")
        self.gid = self.session.id
        self.session.mutate(lambda g: (g.play("Q16"), g.set_comment(BLACK_NOTE)))
        self.session.mutate(lambda g: (g.play("D4"), g.set_comment(WHITE_NOTE)))
        self.tokens = json.loads(self.session.tokens_path().read_text())
        handler = type("AnnotationHandler", (Handler,), {"hub": self.hub, "web_root": str(Path(__file__).parent / "web")})
        self.httpd = _Httpd(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self):
        self.hub._closing = True
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(3)
        self.tmp.cleanup()

    def request(self, path, body=None, viewer=False, headers=None, raw=False):
        h = {} if body is None else {"Content-Type": "application/json"}
        if viewer:
            h.update({"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors", "Origin": self.url})
        h.update(headers or {})
        req = urllib.request.Request(self.url+path, data=None if body is None else json.dumps(body).encode(), headers=h)
        with self.opener.open(req, timeout=3) as response:
            text = response.read().decode()
            return text if raw else json.loads(text)

    def assert_hidden(self, value):
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        self.assertNotIn(BLACK_NOTE, text)
        self.assertNotIn(WHITE_NOTE, text)

    def test_public_state_observe_wait_views_and_tokens_cannot_reveal_either_side(self):
        before = self.session.file.read_bytes(), self.session.version
        for suffix in ("state", "observe", "state?view=end", "state?view=1", "wait?timeout=0",
                       "state?color=b&token="+self.tokens["black"], "state?annotations=1"):
            self.assert_hidden(self.request(f"/g/{self.gid}/api/{suffix}"))
        st = self.request(f"/g/{self.gid}/api/state")
        self.assertEqual(st["current_comment"], "")
        self.assertTrue(all(not m.get("comment") for m in st["path"]))
        def no_markers(node):
            self.assertFalse(node["hasComment"])
            for child in node["children"]: no_markers(child)
        no_markers(st["tree"])
        self.assertEqual((self.session.file.read_bytes(), self.session.version), before)

    def test_original_sgf_is_preserved_but_public_sgf_has_no_annotations(self):
        self.session.mutate(lambda g: g.root.set("GC", "ROOT_PRIVATE_NOTE"))
        self.session.mutate(lambda g: g.current.set("LB", "aa:LABEL_PRIVATE_NOTE"))
        original = self.session.file.read_bytes()
        text = self.request(f"/g/{self.gid}/api/sgf", raw=True)
        self.assert_hidden(text)
        self.assertNotIn("ROOT_PRIVATE_NOTE", text)
        self.assertNotIn("LABEL_PRIVATE_NOTE", text)
        exported = Game.from_sgf(text)
        exported.goto_end()
        public = exported.state_dict()
        actual = self.session.snapshot()
        self.assertEqual(public["board"], actual["board"])
        self.assertEqual(public["move_number"], actual["move_number"])
        self.assertEqual(self.session.file.read_bytes(), original)
        self.assertIn(BLACK_NOTE, original.decode())
        self.assertIn(WHITE_NOTE, original.decode())

    def test_local_viewer_receives_both_notes_and_full_sgf(self):
        result = self.request("/api/games/annotations", {"id": self.gid, "if_version": self.session.version, "format": "sgf"}, viewer=True)
        self.assertEqual(result["game_id"], self.gid)
        self.assertIn(BLACK_NOTE, result["comments"].values())
        self.assertIn(WHITE_NOTE, result["comments"].values())
        self.assertIn(BLACK_NOTE, result["sgf"])
        self.assertIn(WHITE_NOTE, result["sgf"])
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/games/annotations", {"id": self.gid, "if_version": -1}, viewer=True)
        self.assertEqual(error.exception.code, 409)

    def test_plain_cli_foreign_origin_and_remote_peer_cannot_use_viewer_channel(self):
        for viewer, headers in ((False, {}), (True, {"Origin": "https://elsewhere.example"}),
                                (True, {"Sec-Fetch-Site": "cross-site"})):
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.request("/api/games/annotations", {"id": self.gid}, viewer=viewer, headers=headers)
            self.assertEqual(error.exception.code, 403)
        handler = object.__new__(Handler)
        handler.hub = self.hub
        handler.headers = Message()
        handler.headers["Host"] = "127.0.0.1"
        handler.headers["Sec-Fetch-Site"] = "same-origin"
        handler.headers["Sec-Fetch-Mode"] = "cors"
        handler.client_address = ("172.24.0.2", 12345)
        handler._json = lambda obj, code=200: code
        self.assertEqual(handler._games_post(["annotations"], {"id": self.gid}), 403)

    def test_private_response_flag_never_carries_over_on_keepalive(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=3)
        try:
            connection.request("POST", "/api/games/annotations", json.dumps({"id": self.gid}),
                               {"Content-Type": "application/json", "Origin": self.url,
                                "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors"})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertIn(BLACK_NOTE, response.read().decode())
            connection.request("GET", f"/g/{self.gid}/api/state")
            self.assert_hidden(connection.getresponse().read().decode())
        finally:
            connection.close()

    def test_study_new_state_mutation_and_sgf_cannot_bypass_filter(self):
        result = self.request("/api/study/new", {"game": self.gid})
        self.assert_hidden(result)
        sid = result["sid"]
        self.assert_hidden(self.request(f"/api/study/{sid}/state"))
        self.assert_hidden(self.request(f"/api/study/{sid}/sgf", raw=True))
        self.assert_hidden(self.request(f"/api/study/{sid}/goto", {"root": True}))
        exported = self.request("/api/games/annotations", {"study": sid, "format": "sgf"}, viewer=True)
        self.assertEqual(exported["study_id"], sid)
        self.assertIn(WHITE_NOTE, exported["sgf"])

    def test_normal_annotation_is_optional_and_accepts_more_than_old_40_characters(self):
        note = "本手巩固右边，兼顾中央联络。" * 10
        packet = self.request(f"/g/{self.gid}/api/play", {"coord": "D16", "color": "b", "token": self.tokens["black"], "comment": note})
        self.assertNotIn(note, json.dumps(packet, ensure_ascii=False))
        self.assertEqual(self.session.game.current.get("C"), note)
        before = self.session.file.read_bytes(), self.session.version
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request(f"/g/{self.gid}/api/play", {"coord": "Q4", "color": "w", "token": self.tokens["white"], "comment": "注"*(ANNOTATION_MAX_LENGTH+1)})
        self.assertEqual(error.exception.code, 400)
        self.assertEqual((self.session.file.read_bytes(), self.session.version), before)
        self.request(f"/g/{self.gid}/api/play", {"coord": "Q4", "color": "w", "token": self.tokens["white"]})

    def test_cli_and_observe_do_not_reintroduce_notes_from_a_raw_snapshot(self):
        st = self.session.snapshot()
        api = SimpleNamespace(state=lambda: st)
        args = SimpleNamespace(json=False, quiet=False)
        for command in (cmd_intel, cmd_json, cmd_state, cmd_tree):
            output = io.StringIO()
            with contextlib.redirect_stdout(output): command(args, api)
            self.assert_hidden(output.getvalue())
        self.assertNotIn("recent_comments", observe(st))
        self.assert_hidden(observe(st))
        before = self.session.game.to_sgf()
        player_packet(st)
        self.assertEqual(self.session.game.to_sgf(), before)

    def test_new_prompts_are_neutral_and_explain_both_players_cannot_read_annotations(self):
        invite = self.hub.invitation(self.gid)
        for side in ("black", "white"):
            prompt = invite[side]["prompt"]
            for old in ("垃圾话", "嘴炮", "摸鱼棋圣", "电子手谈怪", "回应对手", "最近棋评"):
                self.assertNotIn(old, prompt)
            self.assertIn("双方棋手的读盘结果都不包含注释", prompt)
            self.assertIn("1000 字", prompt)
            self.assertIn("删去 --comment 参数", prompt)

    def test_annotation_rule_upgrade_preserves_referee_evidence(self):
        self.assertNotEqual(RULES_VERSION, JUDGE_RULES_VERSION)
        ref = RefereeState(self.root, "evidence")
        ref.store(ref.candidate({"status": "ready", "move_number": 151, "position": "p151",
                                "visits": 3011, "black_winrate": .999, "black_score_lead": 40}, "p150", "test"))
        same = RefereeState(self.root, "evidence")
        self.assertEqual(len(same.data["window"]), 1)
        self.assertEqual(same.data["rules_version"], JUDGE_RULES_VERSION)


if __name__ == "__main__":
    unittest.main(verbosity=2)
