"""对局管理接口 (列表 / 认输 / 点目 / 写入结果 / 改名 / 删除) 的接口测试。"""

import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from llmboard.server import Handler, Hub, _Httpd


ROOT = Path(__file__).resolve().parent


class GameManagementTests(unittest.TestCase):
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

    def call(self, path="", data=None):
        headers = {"Content-Type": "application/json"} if data is not None else {}
        body = json.dumps(data).encode() if data is not None else None
        with urlopen(Request(self.origin + "/api/ai" + path, body, headers), timeout=10) as response:
            return json.load(response)

    def new_match(self):
        return self.call("/matches", {"b": "human", "w": "harness", "size": 9})

    def test_games_list_carries_studio_actors(self):
        match = self.new_match()
        row = next(item for item in self.call("/games")["games"] if item["id"] == match["id"])
        self.assertEqual(row["actors"], {"b": "human", "w": "harness"})
        self.assertFalse(row["game_over"])

    def test_resign_records_the_winner_and_closes_the_game(self):
        match = self.new_match()
        path = "/games/" + match["id"]
        with self.assertRaises(HTTPError) as missing:
            self.call(path + "/resign", {})
        self.assertEqual(missing.exception.code, 400)
        resigned = self.call(path + "/resign", {"color": "b", "if_version": match["state"]["version"]})
        self.assertEqual(resigned["result"], "W+R")
        self.assertTrue(resigned["game"]["game_over"])
        state = self.call("/matches/" + match["id"])["state"]
        self.assertEqual(state["game_info"]["RE"], "W+R")
        with self.assertRaises(HTTPError) as again:
            self.call(path + "/resign", {"color": "w"})
        self.assertEqual(again.exception.code, 400)

    def test_resign_rejects_a_stale_version(self):
        match = self.new_match()
        path = "/games/" + match["id"]
        self.call("/matches/" + match["id"] + "/play",
                  {"coord": "E5", "version": match["state"]["version"]})
        with self.assertRaises(HTTPError) as stale:
            self.call(path + "/resign", {"color": "b", "if_version": match["state"]["version"]})
        self.assertEqual(stale.exception.code, 400)

    def new_ai_match(self):
        return self.call("/matches", {"b": "harness", "w": "harness", "size": 9})

    def test_terminate_records_a_void_game_without_a_winner(self):
        match = self.new_ai_match()
        path = "/games/" + match["id"]
        ended = self.call(path + "/terminate", {"if_version": match["state"]["version"]})
        self.assertEqual(ended["result"], "Void")
        self.assertTrue(ended["game"]["game_over"])
        state = self.call("/matches/" + match["id"])["state"]
        self.assertEqual(state["game_info"]["RE"], "Void")
        with self.assertRaises(HTTPError) as again:
            self.call(path + "/terminate", {})
        self.assertEqual(again.exception.code, 400)

    def test_terminate_rejects_a_stale_version(self):
        match = self.new_match()
        path = "/games/" + match["id"]
        self.call("/matches/" + match["id"] + "/play",
                  {"coord": "E5", "version": match["state"]["version"]})
        with self.assertRaises(HTTPError) as stale:
            self.call(path + "/terminate", {"if_version": match["state"]["version"]})
        self.assertEqual(stale.exception.code, 400)

    def test_score_verdict_calls_a_void_game_terminated(self):
        match = self.new_ai_match()
        path = "/games/" + match["id"]
        self.call(path + "/terminate", {})
        verdict = self.call(path + "/score", {})["verdict"]
        self.assertEqual(verdict["status"], "finished")
        self.assertIn("中止", verdict["text"])

    def test_score_recounts_from_manual_dead_stones_without_an_engine(self):
        match = self.new_match()
        played = self.call("/matches/" + match["id"] + "/play",
                           {"coord": "E5", "version": match["state"]["version"]})
        path = "/games/" + match["id"]
        suggested = self.call(path + "/score", {})
        self.assertFalse(suggested["engine"]["used"])
        self.assertEqual(suggested["dead"], [])
        self.assertEqual(suggested["black"]["stones"], 1)
        self.assertEqual(suggested["size"], 9)
        self.assertEqual(len(suggested["owner"]), 9)
        marked = self.call(path + "/score", {"dead": ["E5"]})
        self.assertEqual(marked["dead"], ["E5"])
        self.assertEqual(marked["black"]["stones"], 0)
        self.assertEqual(marked["white"]["prisoners"], 1)
        self.assertEqual(marked["board"], played["state"]["board"])
        with self.assertRaises(HTTPError) as empty:
            self.call(path + "/score", {"dead": ["A1"]})
        self.assertEqual(empty.exception.code, 400)

    def test_score_verdict_without_engine_says_unknown(self):
        match = self.new_match()
        verdict = self.call("/games/" + match["id"] + "/score", {})["verdict"]
        self.assertEqual(verdict["status"], "unknown")
        self.assertIn("无法判断", verdict["text"])

    def test_manual_dead_stones_keep_the_engine_ownership(self):
        match = self.new_match()
        path = "/games/" + match["id"]
        self.call("/matches/" + match["id"] + "/play",
                  {"coord": "E5", "version": match["state"]["version"]})
        ownership = [0.9] * 81
        ownership[0] = 0.1                  # A9 归属未定
        carried = self.call(path + "/score", {"dead": [], "ownership": ownership})
        self.assertEqual(carried["verdict"]["status"], "open")
        self.assertIn("A9", carried["verdict"]["contested"])
        self.assertFalse(carried["engine"]["used"])

    def test_score_verdict_reports_finished_game(self):
        match = self.new_match()
        path = "/games/" + match["id"]
        self.call(path + "/resign", {"color": "b", "if_version": match["state"]["version"]})
        verdict = self.call(path + "/score", {})["verdict"]
        self.assertEqual(verdict["status"], "finished")
        self.assertIn("W+R", verdict["text"])

    def test_result_is_validated_then_written(self):
        match = self.new_match()
        path = "/games/" + match["id"]
        with self.assertRaises(HTTPError) as bad:
            self.call(path + "/result", {"result": "黑胜"})
        self.assertEqual(bad.exception.code, 400)
        written = self.call(path + "/result", {"result": "B+3.5"})
        self.assertEqual(written["result"], "B+3.5")
        self.assertTrue(written["game"]["game_over"])
        self.assertEqual(self.call("/matches/" + match["id"])["state"]["game_info"]["RE"], "B+3.5")

    def test_rename_and_remove(self):
        first = self.new_match()
        second = self.new_match()
        renamed = self.call("/games/" + first["id"] + "/rename", {"title": "  周末对局  "})
        self.assertEqual(renamed["game"]["title"], "周末对局")
        with self.assertRaises(HTTPError) as blank:
            self.call("/games/" + first["id"] + "/rename", {"title": "   "})
        self.assertEqual(blank.exception.code, 400)
        self.assertEqual(self.call("/games/" + first["id"] + "/remove", {})["removed"], first["id"])
        ids = [item["id"] for item in self.call("/games")["games"]]
        self.assertNotIn(first["id"], ids)
        self.assertIn(second["id"], ids)


if __name__ == "__main__":
    unittest.main()
