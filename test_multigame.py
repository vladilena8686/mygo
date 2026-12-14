"""多盘并行 / 研究沙盒回归测试 (全部写入临时目录, 不碰真实棋谱)。

覆盖:
- 一个 Hub 托管多盘: 版本/手数/轮询/凭证互相独立
- 注册表 roundtrip、默认盘切换、移除不删文件
- 研究沙盒: 落子/回退不写盘、不动对局版本
- HTTP 路由: /g/<id>/api/..., /api/games, /api/study/...
"""

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from llmboard import server
from llmboard.game import Game, GameError
from llmboard.util import tokens_path

WEB = Path(__file__).resolve().parent / "web"


class TestMultiGameHub(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        games = self.root / "games"
        games.mkdir()
        self.main_file = games / "game.sgf"
        g = Game(19)
        g.play("Q16")
        g.play("D4")
        self.main_file.write_text(g.to_sgf(), encoding="utf-8")
        self.hub = server.Hub(self.root, state_file=False)
        self.main = self.hub.session()

    def tearDown(self):
        self.tmp.cleanup()

    # ------------------------------------------------ 多盘隔离
    def test_create_isolated_games(self):
        b = self.hub.create_game(title="A vs B", black="A", white="B", komi=7.5)
        self.assertEqual(list(self.hub.games), ["main", b.id])
        b.mutate(lambda g: g.play("Q16"))
        self.assertEqual(b.snapshot()["move_number"], 1)
        self.assertEqual(self.main.snapshot()["move_number"], 2)
        self.assertEqual(self.main.version, 0)          # 另一盘落子不产生新版本
        self.assertNotEqual(b.file, self.main.file)
        self.assertTrue(b.file.exists())
        self.assertEqual(b.summary()["black"], "A")

    def test_registry_roundtrip_and_default_switch(self):
        b = self.hub.create_game(title="第二盘")
        self.hub.rename(b.id, "改名了")
        hub2 = server.Hub(self.root, state_file=False)
        self.assertIn(b.id, hub2.games)
        self.assertEqual(hub2.session(b.id).title, "改名了")
        self.assertEqual(hub2.default_id, "main")
        self.assertEqual(hub2.session().id, "main")

        removed = hub2.remove("main")
        self.assertEqual(removed.id, "main")
        self.assertEqual(hub2.default_id, b.id)
        self.assertTrue(self.main_file.exists())        # 只移除登记, 不删文件
        with self.assertRaises(GameError):
            hub2.remove(hub2.default_id)                # 至少保留一盘

    def test_tokens_are_per_game(self):
        b = self.hub.create_game(title="tokens")
        tokens_path(self.root).write_text(
            json.dumps({"black": "mb", "white": "mw"}), encoding="utf-8")
        tokens_path(self.root, b.id).write_text(
            json.dumps({"black": "bb", "white": "bw"}), encoding="utf-8")
        self.assertIsNone(self.main.check_play_token({"color": "b", "token": "mb"}))
        self.assertIn("凭证不符", self.main.check_play_token({"color": "b", "token": "bb"}))
        self.assertIsNone(b.check_play_token({"color": "b", "token": "bb"}))
        b.mutate(lambda g: g.play("Q16"))
        self.assertIsNone(b.check_play_token({"color": "w", "token": "bw"}))
        self.assertIn("尚未轮到", b.check_play_token({"color": "b", "token": "bb"}))

    def test_wait_is_per_game(self):
        b = self.hub.create_game(title="waits")
        b.mutate(lambda g: g.play("Q16"))               # 轮到白
        main_version = self.main.version
        reason, st = b.wait(None, turn="w", timeout=0.2)
        self.assertEqual(reason, "turn")
        self.assertEqual(st["move_number"], 1)

        v = b.version
        t = threading.Thread(target=lambda: (time.sleep(0.15), b.mutate(lambda g: g.play("D4"))))
        t.start()
        reason, st = b.wait(v, None, 2.0)
        t.join(2)
        self.assertEqual(reason, "changed")
        self.assertEqual(st["move_number"], 2)
        self.assertEqual(self.main.version, main_version)   # 主盘不受影响

    # ------------------------------------------------ 研究沙盒
    def test_study_sandbox_does_not_touch_game(self):
        before_file = self.main_file.read_bytes()
        before = self.main.snapshot()
        stu = self.hub.new_study()
        self.assertEqual(stu.state()["move_number"], 2)
        stu.mutate(lambda g: g.play("C3"))
        stu.mutate(lambda g: g.play("Q4"))
        self.assertEqual(stu.state()["move_number"], 4)

        after = self.main.snapshot()
        self.assertEqual(after["move_number"], before["move_number"])
        self.assertEqual(after["version"], before["version"])
        self.assertEqual(self.main_file.read_bytes(), before_file)

        # 新沙盒始终从对局现状复制, 看不到上一沙盒的试下
        stu2 = self.hub.new_study()
        self.assertEqual(stu2.state()["move_number"], 2)

        self.hub.close_study(stu.id)
        with self.assertRaises(server.NotFound):
            self.hub.study(stu.id)

    def test_study_from_historical_node_and_import(self):
        path = self.main.snapshot()["path"]
        stu = self.hub.new_study(node=path[0]["id"])
        self.assertEqual(stu.state()["move_number"], 1)
        imported = self.hub.new_study(sgf_text=Game(9).to_sgf(), title="本地导入")
        self.assertEqual(imported.state()["size"], 9)
        self.assertEqual(imported.state()["source"]["title"], "本地导入")

    def test_destructive_reset_leaves_backup(self):
        b = self.hub.create_game(title="备份盘")
        b.mutate(lambda g: g.play("Q16"))
        b.mutate(lambda g: g.play("D4"))
        path = b.backup("before-new")
        self.assertTrue(path and Path(path).exists())
        text = Path(path).read_text(encoding="utf-8")
        self.assertIn(";B[pd]", text)
        self.assertIn(";W[dp]", text)
        # 距空盘 (0 手) 不产生备份
        empty = self.hub.create_game(title="空盘")
        self.assertIsNone(empty.backup("x"))


class TestHubHTTP(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "games").mkdir()
        self.main_file = self.root / "games" / "game.sgf"
        g = Game(19)
        g.play("Q16")
        g.play("D4")
        self.main_file.write_text(g.to_sgf(), encoding="utf-8")
        self.hub = server.Hub(self.root, state_file=False)
        handler = type("HubHandler", (server.Handler,),
                       {"hub": self.hub, "web_root": str(WEB)})
        self.httpd = server._Httpd(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def _request(self, path, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.url + path, data=data,
            headers={"Content-Type": "application/json"} if data else {})
        with self.opener.open(req, timeout=5) as r:
            return r.read().decode("utf-8")

    def get(self, path):
        return json.loads(self._request(path))

    def post(self, path, body):
        return json.loads(self._request(path, body))

    def test_games_and_per_game_routes(self):
        games = self.get("/api/games")
        self.assertEqual(games["default"], "main")
        self.assertEqual(len(games["games"]), 1)

        created = self.post("/api/games", {"title": "HTTP 盘", "black": "A", "white": "B", "kind": "manual"})
        gid = created["game"]["id"]
        self.assertIn(gid, [g["id"] for g in created["games"]])

        st = self.get(f"/g/{gid}/api/state")
        self.assertEqual(st["move_number"], 0)
        self.assertEqual(st["game"]["id"], gid)

        played = self.post(f"/g/{gid}/api/play", {"coord": "Q16"})
        self.assertEqual(played["state"]["move_number"], 1)
        self.assertEqual(self.get("/api/state")["move_number"], 2)   # 主盘不变

        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get("/g/no-such-game/api/state")
        self.assertEqual(caught.exception.code, 404)

        info = self.get("/api/health")
        self.assertEqual(info["default"], "main")
        self.assertEqual(info["games"], 2)

    def test_study_http_is_sandboxed(self):
        before = self.get("/api/state")
        before_file = self.main_file.read_bytes()
        res = self.post("/api/study/new", {})
        sid = res["sid"]
        self.assertEqual(res["state"]["move_number"], before["move_number"])

        played = self.post(f"/api/study/{sid}/play", {"coord": "C3"})
        self.assertEqual(played["state"]["move_number"], before["move_number"] + 1)
        still = self.get("/api/state")
        self.assertEqual(still["move_number"], before["move_number"])
        self.assertEqual(still["version"], before["version"])
        self.assertEqual(self.main_file.read_bytes(), before_file)

        self.post(f"/api/study/{sid}/close", {})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get(f"/api/study/{sid}/state")
        self.assertEqual(caught.exception.code, 404)

    def test_legacy_pages_are_disabled(self):
        # 根路径跳到工作台; 大厅/棋盘/研究/赛事页一律 410。
        self.assertIn("AI 围棋工作台", self._request("/"))
        for path in ("/lobby", "/g/main/", "/study.html", "/tournament"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self._request(path)
            self.assertEqual(caught.exception.code, 410)

    def test_new_game_http_backs_up_previous(self):
        self.post("/api/play", {"coord": "C3"})     # 主盘已有 2 手 (Q16/D4), 轮黑
        self.post("/api/play", {"coord": "D16"})
        self.post("/api/new", {"komi": 7.5})
        backups = list((self.root / "games" / "_backup").glob("game_*.sgf"))
        self.assertTrue(backups, "重置前应留下棋谱快照")
        text = backups[-1].read_text(encoding="utf-8")
        self.assertIn(";B[pd]", text)   # 原始第一手 Q16 应留在备份里
        self.assertIn(";B[cq]", text)   # 重置前刚落的一手
        self.assertEqual(self.get("/api/state")["move_number"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
