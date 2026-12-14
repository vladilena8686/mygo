"""Real isolated HTTP, persistence and in-flight engine tests; no production games."""
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from llmboard.adjudication import current_copy
from llmboard.cli import OnlineApi
from llmboard.game import Game, LETTERS, GameError
from llmboard.interventions import rollback, position_epoch
from llmboard.server import Hub, Handler, _Httpd
from test_lobby import FakeEngine, eventually
from test_matchrules import RefereeEngine


class RollbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.hub=Hub(self.root,state_file=False)
        self.session=self.hub.create_game(kind="llm",black="MiMo",white="DeepSeek")
        self.session.mutate(lambda g:(g.play("Q16"),g.play("D4"),g.play("C3"),g.play("Q4")))
        self.tokens=json.loads(self.session.tokens_path().read_text())
        handler=type("RollbackHandler",(Handler,),{"hub":self.hub,"web_root":str(Path(__file__).parent/"web"),"log_message":lambda *a:None})
        self.httpd=_Httpd(("127.0.0.1",0),handler)
        self.thread=threading.Thread(target=self.httpd.serve_forever,daemon=True);self.thread.start()
        self.url=f"http://127.0.0.1:{self.httpd.server_port}"
        self.api=OnlineApi(self.url,self.session.id)
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self):
        self.hub._closing=True;self.httpd.shutdown();self.httpd.server_close();self.thread.join(2);self.tmp.cleanup()

    def request(self,body,*,viewer=True,headers=None,path="/api/games/rollback"):
        h={"Content-Type":"application/json"}
        if viewer:h.update({"Sec-Fetch-Site":"same-origin","Sec-Fetch-Mode":"cors","Origin":self.url})
        h.update(headers or {})
        req=urllib.request.Request(self.url+path,data=json.dumps(body).encode(),headers=h)
        with self.opener.open(req,timeout=3) as response:return json.load(response)

    def undo(self,moves=1,**extra):
        return self.request({"id":self.session.id,"moves":moves,"if_version":self.session.version,**extra})

    def test_any_llm_names_rollback_real_file_backup_audit_and_restart(self):
        original=self.session.file.read_text(encoding="utf-8");creds=self.session.tokens_path().read_bytes()
        v=self.session.version
        result=self.undo(2,reason="PRIVATE_REFEREE_REASON")
        self.assertEqual(result["state"]["move_number"],2)
        self.assertEqual(result["state"]["turn"],"b")
        self.assertEqual(result["state"]["version"],v+1)
        self.assertEqual(Path(result["backup"]).read_text(encoding="utf-8"),original)
        event=json.loads(Path(result["audit"]).read_text(encoding="utf-8"))
        self.assertEqual(event["status"],"committed");self.assertEqual(event["reason"],"PRIVATE_REFEREE_REASON")
        self.assertEqual([m["coord"] for m in event["withdrawn"]],["C3","Q4"])
        self.assertEqual(self.session.game.root.get("XRI"),event["id"])
        self.assertEqual(self.session.tokens_path().read_bytes(),creds)
        packet=self.api.observe()
        self.assertEqual(packet["position_epoch"],1)
        self.assertNotIn("PRIVATE_REFEREE_REASON",json.dumps(packet))
        self.assertNotIn("PRIVATE_REFEREE_REASON",self.api.sgf())
        # A newly loaded Hub must not restore the withdrawn tail.
        restored=Hub(self.root,state_file=False).session(self.session.id)
        self.assertEqual(restored.game.state_dict()["move_number"],2)
        self.assertEqual(position_epoch(restored.game),1)
        self.api.play("D16","b",self.tokens["black"],packet["version"])
        self.assertEqual(current_copy(self.session).state_dict()["last_move"]["coord"],"D16")

    def test_manual_and_katago_games_also_have_referee_rollback(self):
        for kind in ("manual","katago"):
            # Configure as manual first to avoid starting a real AI worker.
            session=self.hub.create_game(kind="manual")
            session.kind=kind
            session.mutate(lambda g:(g.play("Q16"),g.play("D4")))
            result=self.request({"id":session.id,"moves":1,"if_version":session.version})
            self.assertEqual(result["state"]["move_number"],1)
            self.assertEqual(position_epoch(session.game),1)

    def test_player_token_and_cross_origin_cannot_undo(self):
        body={"id":self.session.id,"moves":1,"if_version":self.session.version}
        for opts in ({"viewer":False},{"headers":{"Origin":"http://evil.invalid"}},
                     {"headers":{"Sec-Fetch-Site":"cross-site"}}):
            with self.assertRaises(urllib.error.HTTPError) as exc:self.request(body,**opts)
            self.assertEqual(exc.exception.code,403)
        with self.assertRaises(urllib.error.HTTPError) as exc:self.undo(token=self.tokens["black"])
        self.assertEqual(exc.exception.code,403)
        self.assertEqual(self.api.observe()["move_number"],4)

    def test_missing_id_version_or_invalid_count_no_mutation(self):
        original=self.session.file.read_bytes()
        for body in ({"moves":1,"if_version":self.session.version},
                     {"id":self.session.id,"moves":1},
                     {"id":self.session.id,"moves":1,"if_version":-1},
                     *({"id":self.session.id,"moves":m,"if_version":self.session.version} for m in (0,5,1.5,True))):
            with self.assertRaises(urllib.error.HTTPError):self.request(body)
        self.assertEqual(self.session.file.read_bytes(),original)

    def test_old_and_missing_version_moves_resign_rejected_for_every_llm(self):
        stale=self.session.version;self.undo(2)
        for version in (stale,None):
            with self.assertRaises(urllib.error.HTTPError) as exc:self.api.play("C3","b",self.tokens["black"],version)
            self.assertEqual(exc.exception.code,409)
            with self.assertRaises(urllib.error.HTTPError) as exc:self.api.resign("b",self.tokens["black"],version)
            self.assertEqual(exc.exception.code,409)
        obs=self.api.observe()
        self.api.play("D16","b",self.tokens["black"],obs["version"])
        self.assertEqual(self.api.observe()["move_number"],3)

    def test_legacy_undo_goto_delete_cannot_bypass_referee(self):
        for action in ("undo","goto","delete"):
            with self.assertRaises(urllib.error.HTTPError) as exc:self.request({"id":1},path=f"/g/{self.session.id}/api/{action}")
            self.assertEqual(exc.exception.code,403)
        self.assertEqual(self.api.observe()["move_number"],4)

    def test_rollback_resets_streak_and_wakes_waiters(self):
        ref=self.session.referee;ref.store(dict(ref.empty(),window=[{"leader":"b"}],leader="b"))
        result=[]
        waiter=threading.Thread(target=lambda:result.append(self.session.wait(self.session.version,None,2)))
        waiter.start();time.sleep(.05);self.undo();waiter.join(2)
        self.assertEqual(result[0][1]["move_number"],3)
        self.assertEqual(ref.data["window"],[])
        self.assertEqual(ref.data["events"][-1]["type"],"rollback")

    def test_backup_or_audit_failure_never_changes_game(self):
        original=self.session.file.read_bytes();version=self.session.version
        from llmboard import interventions
        real=interventions.write_text_atomic
        for suffix in (".sgf",".json"):
            def fail(path,text):
                if Path(path).suffix==suffix:raise OSError("disk unavailable")
                return real(path,text)
            with patch.object(interventions,"write_text_atomic",side_effect=fail):
                with self.assertRaises(urllib.error.HTTPError):self.undo()
            self.assertEqual(self.session.file.read_bytes(),original)
            self.assertEqual(self.session.version,version)

    def test_canonical_persist_failure_preserves_memory_and_disk(self):
        original=self.session.file.read_bytes();game=self.session.game
        with patch.object(self.session,"_persist",side_effect=OSError("no space")):
            with self.assertRaises(urllib.error.HTTPError):self.undo()
        self.assertIs(self.session.game,game)
        self.assertEqual(self.session.file.read_bytes(),original)

    def test_finished_and_other_games_unchanged(self):
        other=self.hub.create_game(kind="llm",black="Qwen",white="GLM")
        before=other.file.read_bytes(),other.version
        self.undo(4)
        self.assertEqual(self.api.observe()["move_number"],0)
        self.assertEqual((other.file.read_bytes(),other.version),before)
        self.session.closed=True
        with self.assertRaises(urllib.error.HTTPError):self.undo()


class EngineEpochTests(unittest.TestCase):
    def test_old_katago_answer_cannot_commit_after_rollback_even_if_position_replayed(self):
        with tempfile.TemporaryDirectory() as d:
            engine=FakeEngine();engine.release.clear()
            hub=Hub(Path(d),state_file=False,engine=engine)
            session=hub.create_game(kind="katago",human_color="b")
            try:
                session.mutate(lambda g:g.play("Q16"));hub.request_ai_turn(session)
                self.assertTrue(engine.started.wait(2))
                rollback(session,1,session.version)
                session.mutate(lambda g:g.play("Q16"))
                engine.release.set()
                eventually(lambda:len(engine.calls)==2 and not session.ai_thinking)
                self.assertEqual(session.game.state_dict()["move_number"],2)
                self.assertEqual(position_epoch(session.game),1)
            finally:
                hub._closing=True;engine.release.set();eventually(lambda:not session.ai_thinking)

    def test_old_referee_answer_is_rejected_after_rollback_and_replay(self):
        with tempfile.TemporaryDirectory() as d:
            engine=RefereeEngine();engine.release.clear()
            hub=Hub(Path(d),state_file=False,engine=engine)
            session=hub.create_game(kind="llm")
            coords=iter(f"{c}{r}" for r in range(19,0,-1) for c in LETTERS)
            def seed(game):
                while game.state_dict()["move_number"]<150:
                    try:game.play(next(coords))
                    except GameError:pass
            try:
                session.mutate(seed)
                session.mutate(lambda g:g.play("pass"))
                self.assertTrue(engine.started.wait(2))
                rollback(session,1,session.version)
                session.mutate(lambda g:g.play("pass"))
                engine.release.set()
                eventually(lambda:not hub._referee_running,timeout=5)
                self.assertEqual(len(engine.calls),2)
                self.assertEqual(len(session.referee.data["window"]),1)
                self.assertEqual(session.referee.data["events"][0]["type"],"rollback")
                self.assertEqual(len(session.referee.data["events"]),2)
            finally:
                hub._closing=True;engine.release.set();eventually(lambda:not hub._referee_running,timeout=5)


if __name__=="__main__":unittest.main()
