"""我的棋谱 (llmboard.records) 的单元测试与工作台接口测试：不启动真实引擎。"""

import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from llmboard.game import GameError
from llmboard.records import RecordLibrary
from llmboard.server import Handler, Hub, _Httpd
from test_lobby import eventually


ROOT = Path(__file__).resolve().parent
SGF = ("(;GM[1]FF[4]SZ[19]KM[7.5]PB[黑方]PW[白方]RE[B+3.5]DT[2026-10-15]"
       "EV[测试赛];B[pd];W[dp])")


FOX_SGF = ("(;GM[1]FF[4]SZ[19]KM[7.5]PB[铜城棋院]PW[壱雫空]RE[W+R]DT[2026-10-24]"
           "AP[foxwq];B[pd];W[dp];B[pq])")

# 野狐实际导出形态: KM[375] (3.75 子 = 7.5 目) 且 AP 有两项。
FOX_SGF_KOMI375 = ("(;GM[1]FF[4]SZ[19]KM[375]HA[0]RU[Chinese]PB[铜城棋院]PW[壱雫空]"
                   "RE[W+R]DT[2026-10-24]AP[GNU Go:3.8]AP[foxwq];B[pd];W[dp])")


class PlatformAccountTests(unittest.TestCase):
    """平台 ID 汇总与批量认领。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.records = RecordLibrary(Path(self.temp.name))

    def test_accounts_are_grouped_by_the_sgf_application(self):
        self.records.add_upload(FOX_SGF, "野狐对局.sgf")
        data = self.records.platform_accounts()
        self.assertEqual(data["total"], 2)
        group = data["platforms"][0]
        self.assertEqual(group["name"], "野狐")
        self.assertEqual({row["id"] for row in group["accounts"]}, {"铜城棋院", "壱雫空"})
        self.assertTrue(all(row["mine"] is False for row in group["accounts"]))

    def test_claiming_an_account_marks_its_games_and_side(self):
        record = self.records.add_upload(FOX_SGF, "野狐对局.sgf")
        result = self.records.claim_accounts([{"platform": "野狐", "id": "壱雫空"}])
        self.assertEqual(result["claimed"], 1)
        row = self.records.get(record["id"])
        self.assertTrue(row["mine"])
        self.assertEqual(row["my_color"], "w")
        # 认领后汇总里该账号带 mine 标记
        account = next(item for item in self.records.platform_accounts()["platforms"][0]["accounts"]
                       if item["id"] == "壱雫空")
        self.assertTrue(account["mine"])

    def test_view_shows_sgf_platform_and_only_my_side_account_is_mine(self):
        record = self.records.add_upload(FOX_SGF, "野狐对局.sgf")
        # 列表视图的平台与弹窗汇总同口径 (取自 SGF 的 AP 属性)。
        self.assertEqual(self.records.get(record["id"])["platform"], "野狐")
        self.records.claim_accounts([{"platform": "野狐", "id": "壱雫空"}])
        accounts = {row["id"]: row for row in
                    self.records.platform_accounts()["platforms"][0]["accounts"]}
        self.assertTrue(accounts["壱雫空"]["mine"])
        self.assertFalse(accounts["铜城棋院"]["mine"])

    def test_claim_rejects_malformed_items(self):
        with self.assertRaises(GameError):
            self.records.claim_accounts([{"platform": "野狐"}])
        with self.assertRaises(GameError):
            self.records.claim_accounts("野狐")

    def test_labelled_platform_overrides_the_sgf_application(self):
        record = self.records.add_upload(FOX_SGF, "野狐对局.sgf")
        self.records.save_meta(record["id"], {"platform": "弈城"})
        self.assertEqual(self.records.platform_accounts()["platforms"][0]["name"], "弈城")


class FakeEngine:
    enabled = True
    model_name = "fake.bin.gz"

    def analyze_turns(self, moves, turns, **kwargs):
        found = {}
        for number in turns:
            found[int(number)] = {
                "turn_number": int(number),
                "root": {"winrate": 0.5, "score_lead": 0.0, "visits": 100},
                "moves": [{"move": "Q16", "winrate": 0.55, "score_lead": 0.4, "visits": 50,
                           "order": 0, "prior": 0.3, "pv": []}],
            }
        if kwargs.get("progress"):
            kwargs["progress"](len(found), len(found))
        return {"ok": True, "turns": found, "elapsed": 0.1,
                "requested_visits": kwargs.get("visits")}


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.records = RecordLibrary(self.root)

    def upload(self, text=SGF, filename="对局.sgf", title=""):
        return self.records.add_upload(text, filename, title)

    def test_upload_parses_header_and_lists(self):
        record = self.upload()
        self.assertTrue(record["id"].startswith("u-"))
        self.assertEqual(record["source"], "upload")
        self.assertEqual(record["title"], "对局")
        self.assertEqual((record["black"], record["white"]), ("黑方", "白方"))
        self.assertEqual(record["result"], "B+3.5")
        self.assertEqual(record["date"], "2026-10-15")
        self.assertEqual(record["event"], "测试赛")
        self.assertEqual(record["moves"], 2)
        self.assertEqual(record["size"], 19)
        self.assertFalse(record["analyzed"])
        self.assertIsNone(record["sides"])
        # 上传不等于本人下棋: 认领之前不进「我下的」
        self.assertEqual(self.records.list({})["total"], 0)
        self.records.save_meta(record["id"], {"mine": "1"})
        listing = self.records.list({})
        self.assertEqual(listing["total"], 1)
        self.assertEqual(listing["records"][0]["id"], record["id"])
        self.assertTrue((self.root / "records").is_dir())

    def test_fox_upload_komi375_is_normalized(self):
        record = self.upload(text=FOX_SGF_KOMI375)
        self.assertEqual(record["komi"], "7.5")
        self.assertEqual(self.records.game(record["id"]).root.get("KM"), "7.5")
        # 修复前上传的记录在 records.json 里还存着原始 375, 列表读出时同样归一
        self.records.meta[record["id"]]["info"]["komi"] = "375"
        row = self.records.list({"scope": "all"})["records"][0]
        self.assertEqual(row["komi"], "7.5")

    def test_upload_rejects_empty_and_moveless_sgf(self):
        with self.assertRaises(GameError):
            self.records.add_upload("   ", "x.sgf")
        with self.assertRaises(GameError):
            self.records.add_upload("(;GM[1]FF[4]SZ[19])", "x.sgf")
        with self.assertRaises(GameError):
            self.records.add_upload("不是棋谱", "x.sgf")

    def test_labels_are_saved_and_filterable(self):
        first = self.upload(title="第一盘")
        second = self.upload(title="第二盘")
        self.records.save_meta(first["id"], {"platform": "星阵", "platform_id": "GX-123",
                                             "black_id": "test-user", "white_id": "对手A",
                                             "my_color": "b", "note": "布局崩了", "mine": "1"})
        self.records.save_meta(second["id"], {"platform": "野狐", "black_id": "对手B",
                                             "white_id": "test-user", "my_color": "w", "mine": "1"})
        self.assertEqual(self.records.list({})["platforms"], ["星阵", "野狐"])
        self.assertEqual(self.records.list({})["accounts"], ["test-user", "对手A", "对手B"])
        self.assertEqual([r["id"] for r in self.records.list({"platform": "星阵"})["records"]],
                         [first["id"]])
        self.assertEqual([r["id"] for r in self.records.list({"my_color": "w"})["records"]],
                         [second["id"]])
        self.assertEqual([r["id"] for r in self.records.list({"account": "对手A"})["records"]],
                         [first["id"]])
        self.assertEqual([r["id"] for r in self.records.list({"q": "布局"})["records"]],
                         [first["id"]])
        self.assertEqual(self.records.list({"q": "不存在的关键词"})["records"], [])

    def test_label_validation(self):
        record = self.upload()
        with self.assertRaises(GameError):
            self.records.save_meta(record["id"], {"my_color": "x"})
        with self.assertRaises(GameError):
            self.records.save_meta(record["id"], {"platform": "x" * 41})
        with self.assertRaises(GameError):
            self.records.save_meta("u-nope", {"platform": "星阵"})
        self.assertEqual(self.records.save_meta(record["id"], {"platform": " 星阵 "})["platform"], "星阵")

    def test_remove_deletes_file_and_cache(self):
        record = self.upload()
        self.records.analyze(record["id"], FakeEngine(), visits=50)
        self.assertTrue(self.records._review_path(record["id"]).exists())
        self.assertEqual(self.records.remove(record["id"]), {"removed": record["id"]})
        self.assertEqual(self.records.list({})["total"], 0)
        self.assertFalse(self.records._review_path(record["id"]).exists())
        self.assertEqual(list((self.root / "records").glob("*.sgf")), [])

    def test_missing_upload_file_drops_out_of_listing(self):
        record = self.upload()
        next((self.root / "records").glob("*.sgf")).unlink()
        self.assertEqual(self.records.list({})["total"], 0)

    def test_analyze_caches_review_and_fills_stats(self):
        record = self.upload()
        self.records.save_meta(record["id"], {"mine": "1"})
        result = self.records.analyze(record["id"], FakeEngine(), visits=50)
        self.assertTrue(result["ok"])
        self.assertEqual(result["record_id"], record["id"])
        self.assertEqual([row["grade"] for row in result["moves"]], ["perfect", "perfect"])
        self.assertTrue(result["analyzed_at"])
        view = self.records.get(record["id"])
        self.assertTrue(view["analyzed"])
        self.assertFalse(view["stale"])
        self.assertEqual(view["engine"], "fake.bin.gz")
        self.assertEqual(view["visits"], 50)
        self.assertEqual(view["review"]["moves"][0]["coord"], "Q16")
        self.assertEqual(view["sides"]["b"]["perfect"], 1)
        stats = self.records.stats({})
        self.assertEqual((stats["records"], stats["analyzed"], stats["moves"]), (1, 1, 2))
        self.assertEqual(stats["grades"], {"perfect": 2, "great": 0, "good": 0, "bad": 0})
        self.assertEqual(stats["top1_rate"], 1.0)
        self.assertEqual(stats["top3_rate"], 1.0)
        self.assertEqual(stats["avg_score_drop"], 0.0)
        self.assertEqual(stats["worst"], [])

    def test_stats_respect_my_color_and_rank_worst_moves(self):
        record = self.upload()
        self.records.save_meta(record["id"], {"my_color": "w", "mine": "1"})
        self.records.analyze(record["id"], FakeEngine(), visits=50)
        stats = self.records.stats({})
        self.assertEqual(stats["moves"], 1)
        self.assertEqual(stats["grades"]["perfect"], 1)
        self.assertEqual(self.records.stats({"my_color": "b"})["moves"], 0)

    def test_review_is_marked_stale_when_move_count_changes(self):
        record = self.upload()
        self.records.analyze(record["id"], FakeEngine(), visits=50)
        path = self.records._review_path(record["id"])
        cached = json.loads(path.read_text(encoding="utf-8"))
        cached["move_number"] = 99
        path.write_text(json.dumps(cached, ensure_ascii=False), encoding="utf-8")
        view = self.records.get(record["id"])
        self.assertFalse(view["analyzed"])
        self.assertTrue(view["stale"])
        self.assertEqual(self.records.stats({})["analyzed"], 0)

    def test_sgf_text_and_game_round_trip(self):
        record = self.upload()
        self.assertIn("PB[黑方]", self.records.sgf_text(record["id"]))
        game = self.records.game(record["id"])
        self.assertEqual(game.state_dict()["move_number"], 2)


class FakeHub:
    """最小 Hub: 四盘已结束的对局, 覆盖真人局、纯模型局、无证据局。"""

    def games_list(self):
        rows = [
            {"id": "live-abc", "title": "赛事对局", "file": "", "date": "2026-10-01",
             "event": "", "black": "模型A", "white": "模型B", "result": "B+R", "tokens": True},
            {"id": "human-game", "title": "我 vs KataGo", "file": "", "date": "2026-10-02",
             "event": "", "black": "我", "white": "KataGo", "result": "W+2.5", "tokens": False},
            {"id": "named-game", "title": "未央 vs LLM", "file": "", "date": "2026-10-03",
             "event": "", "black": "未央", "white": "LLM", "result": "B+R", "tokens": False},
            {"id": "mystery", "title": "来路不明", "file": "", "date": "2026-10-04",
             "event": "", "black": "棋手甲", "white": "棋手乙", "result": "", "tokens": False},
        ]
        return {"games": [{**row, "move_number": 80, "size": 19, "komi": 7.5,
                           "rules": "Chinese", "created": "2026-10-02 10:00",
                           "game_over": True} for row in rows]}


ACTORS = {"human-game": {"b": "human", "w": "katago"},
          "live-abc": {"b": "deepseek", "w": "qwen"}}


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.names = set()
        self.records = RecordLibrary(self.root, FakeHub(),
                                     actors=ACTORS.get, names=lambda: self.names)

    def ids(self, filters=None):
        return [row["id"] for row in self.records.list(filters or {})["records"]]

    def test_only_evidence_counts_as_mine(self):
        # 只有工作台记录里带 human 一方的那盘算本人的
        self.assertEqual(self.ids(), ["g-human-game"])
        self.assertEqual(len(self.ids({"scope": "all"})), 4)

    def test_no_evidence_is_unknown_not_other(self):
        owners = {row["id"]: row["owner"] for row in self.records.list({"scope": "all"})["records"]}
        self.assertEqual(owners["g-live-abc"], "other")
        self.assertEqual(owners["g-mystery"], "unknown")
        self.assertEqual(owners["g-named-game"], "unknown")

    def test_identity_names_claim_games(self):
        self.names = {"未央"}
        self.assertEqual(sorted(self.ids()), ["g-human-game", "g-named-game"])

    def test_stats_follow_the_same_scope(self):
        self.assertEqual(self.records.stats({})["records"], 1)
        self.assertEqual(self.records.stats({"scope": "all"})["records"], 4)

    def test_owner_override_flips_either_way(self):
        self.records.save_meta("g-live-abc", {"mine": "1"})
        self.assertIn("g-live-abc", self.ids())
        self.records.save_meta("g-human-game", {"mine": "0"})
        self.assertEqual(self.ids(), ["g-live-abc"])
        with self.assertRaises(GameError):
            self.records.save_meta("g-live-abc", {"mine": "x"})

    def test_uploads_are_unknown_until_claimed(self):
        record = self.records.add_upload(SGF, "对局.sgf")
        self.assertEqual(record["owner"], "unknown")
        self.assertNotIn(record["id"], self.ids())
        self.records.save_meta(record["id"], {"mine": "1", "my_color": "b"})
        self.assertIn(record["id"], self.ids())


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(ROOT / "benchmarks", self.root / "benchmarks")
        self.hub = Hub(self.root, state_file=False)
        self.hub.engine = FakeEngine()
        handler = type("TestRecordsHandler", (Handler,), {"hub": self.hub, "web_root": ROOT / "web"})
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

    def test_upload_labels_and_analysis_job(self):
        record = self.call("/records/upload", {"text": SGF, "filename": "对局.sgf"})
        self.assertEqual(record["result"], "B+3.5")
        saved = self.call("/records/meta", {"id": record["id"], "platform": "星阵",
                                            "platform_id": "GX-1", "my_color": "b", "mine": "1"})
        self.assertEqual(saved["platform_id"], "GX-1")
        listing = self.call("/records?platform=" + quote("星阵"))
        self.assertEqual([row["id"] for row in listing["records"]], [record["id"]])
        job = self.call("/records/analyze", {"ids": [record["id"]], "visits": 50})
        self.assertEqual(job["total"], 1)
        eventually(lambda: self.call("/records-jobs/" + job["job"])["status"] == "complete")
        finished = self.call("/records-jobs/" + job["job"])
        self.assertEqual(finished["done"], 1)
        self.assertTrue(finished["results"][record["id"]]["ok"])
        self.assertEqual(finished["error"], "")
        detail = self.call("/records/" + record["id"])
        self.assertTrue(detail["analyzed"])
        self.assertEqual(detail["sides"]["b"]["perfect"], 1)
        stats = self.call("/records-stats")
        self.assertEqual(stats["analyzed"], 1)
        self.assertEqual(stats["top1_rate"], 1.0)

    def test_analyze_rejects_unknown_ids_and_bad_thresholds(self):
        with self.assertRaises(HTTPError) as unknown:
            self.call("/records/analyze", {"ids": ["u-nope"]})
        self.assertEqual(unknown.exception.code, 400)
        with self.assertRaises(HTTPError) as thresholds:
            self.call("/records/analyze", {"ids": ["u-nope"], "thresholds": {"great_prior": 1}})
        self.assertEqual(thresholds.exception.code, 400)

    def test_finished_hub_game_is_listed_automatically(self):
        session = self.hub.create_game(title="练习", size=19, kind="manual")
        session.mutate(lambda game: (game.play("Q16"), game.play("D4")))
        self.assertEqual(self.call("/records")["total"], 0)
        session.mutate(lambda game: game.set_info(RE="B+3.5"))
        self.hub.save_to_history(session.id, close=True)
        # 工作台没有这盘棋的 actors 记录, 归属未知, 所以默认「我的对局」不含它
        self.assertEqual(self.call("/records")["total"], 0)
        listing = self.call("/records?scope=all")
        self.assertEqual(listing["total"], 1)
        row = listing["records"][0]
        self.assertEqual(row["id"], "g-" + session.id)
        self.assertEqual(row["source"], "hub")
        self.assertEqual(row["result"], "B+3.5")
        self.assertEqual(row["moves"], 2)
        job = self.call("/records/analyze", {"ids": ["g-" + session.id]})
        eventually(lambda: self.call("/records-jobs/" + job["job"])["status"] == "complete")
        self.assertTrue(self.call("/records/g-" + session.id)["analyzed"])

    def test_upload_rejects_garbage(self):
        with self.assertRaises(HTTPError) as bad:
            self.call("/records/upload", {"text": "这不是 SGF"})
        self.assertEqual(bad.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
