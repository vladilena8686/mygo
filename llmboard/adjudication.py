"""Durable, per-ply referee. Player moves wait until their predecessor is checked."""
import json
import math
import threading
import time
from pathlib import Path

from .catalog import finished, position_key
from .game import Game, GameError
from .katago import query_from_game
from .matchrules import AUTO_JUDGE, JUDGE_RULES_VERSION as RULES_VERSION
from .util import now_str, read_text, write_text_atomic
from .interventions import position_epoch


def current_copy(session):
    game = Game.from_sgf(session.game.to_sgf())
    game.goto(session.game.current.id)
    return game


def normalized_evaluation(response, game):
    if not response.get("ok"):
        raise GameError(response.get("error") or "KataGo 评估失败")
    wr, lead = float(response["root"]["winrate"]), float(response["root"]["score_lead"])
    visits = int(response.get("visits") or 0)
    turn = game.state_dict()["turn"]
    if response.get("turn") != turn:
        raise GameError("KataGo 评估棋色不符")
    if not math.isfinite(wr) or not math.isfinite(lead) or not 0 <= wr <= 1:
        raise GameError("KataGo 返回了无效评估")
    return {"status": "ready", "position": position_key(game),
            "move_number": game.state_dict()["move_number"], "updated": now_str(),
            "black_winrate": wr if turn == "b" else 1-wr,
            "black_score_lead": lead if turn == "b" else -lead, "visits": visits}


class RefereeState:
    def __init__(self, root, gid):
        self.path = root / ".llmboard" / f"referee-{gid}.json"
        self.pending = None
        self.attempted = -float("inf")
        self.data = self.empty()
        try:
            saved = json.loads(read_text(self.path))
            if (saved.get("rules_version") == RULES_VERSION and saved.get("policy") == AUTO_JUDGE
                    and isinstance(saved.get("window"), list) and isinstance(saved.get("events"), list)
                    and len(saved["window"]) <= AUTO_JUDGE["consecutive"]
                    and all(isinstance(row, dict) and isinstance(row.get("move_number"), int)
                            and isinstance(row.get("position"), str) and row.get("leader") in ("b", "w")
                            for row in saved["window"])
                    and all(isinstance(row, dict) for row in saved["events"])):
                self.data = saved
        except (OSError, ValueError, AttributeError):
            pass  # Missing/corrupt records restart the streak, never invent a verdict.

    @staticmethod
    def empty():
        return {"rules_version": RULES_VERSION, "policy": dict(AUTO_JUDGE),
                "position": None, "move_number": None, "status": "not_started",
                "leader": None, "window": [], "events": [], "decision": None}

    def store(self, data):
        write_text_atomic(self.path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        self.data = data

    def candidate(self, result, parent, engine):
        data = dict(self.data)
        n = result["move_number"]
        if (data.get("position") == result["position"] and data.get("status") == "ready"
                and data.get("engine") == engine):
            return data
        for field in ("black_winrate", "black_score_lead", "visits", "error"):
            data.pop(field, None)
        leader = None
        if (result["status"] == "ready" and n > AUTO_JUDGE["after_move"]
                and result.get("visits", 0) > AUTO_JUDGE["visits_gt"]):
            wr, lead = result["black_winrate"], result["black_score_lead"]
            if wr > AUTO_JUDGE["winrate_gt"] and lead > AUTO_JUDGE["score_lead_gt"]:
                leader = "b"
            elif 1-wr > AUTO_JUDGE["winrate_gt"] and -lead > AUTO_JUDGE["score_lead_gt"]:
                leader = "w"
        continues = (data.get("position") == parent and data.get("move_number") == n-1
                     and data.get("leader") == leader and data.get("engine") == engine
                     and data.get("status") == "ready" and leader is not None)
        window = list(data["window"]) if continues else []
        if leader:
            window.append(dict(result, leader=leader))
        data.update(result, leader=leader, window=window[-AUTO_JUDGE["consecutive"]:], engine=engine,
                    decision=None)
        if len(window) >= AUTO_JUDGE["consecutive"]:
            data["decision"] = {"winner": leader, "result": leader.upper()+"+",
                                "at_move": n, "from_move": window[0]["move_number"],
                                "reason": "KataGo 连续优势自动判定", "decided_at": now_str()}
        data["events"] = data["events"] + [dict(result, leader=leader, streak=len(data["window"]), engine=engine)]
        return data


class AdjudicationMixin:
    def _referee_engine_id(self):
        if self.engine is None:
            return "disabled"
        cfg = getattr(self.engine, "cfg", {})
        files = {}
        for field in ("model", "config"):
            if cfg.get("cwd") and cfg.get(field):
                try:
                    files[field] = (Path(cfg["cwd"]) / cfg[field]).stat().st_mtime_ns
                except OSError:
                    files[field] = None
        return json.dumps({"model": getattr(self.engine, "model_name", None) or self.engine.describe().get("model"),
                           "config": cfg, "files": files}, sort_keys=True)

    def _referee_init(self):
        self._referee_lock = threading.Lock()
        self._referee_queue = {}
        self._referee_running = False

    def _configure_referee(self, session):
        session.hub = self
        if session.kind == "llm" and session.referee is None:
            session.referee = RefereeState(self.root, session.id)
        return session

    def request_judgment(self, session):
        if self._closing or self.games.get(session.id) is not session or session.kind != "llm":
            return
        self._configure_referee(session)
        with session.cond:
            game = current_copy(session)
            ref = session.referee
            n, key = game.state_dict()["move_number"], position_key(game)
            if session.closed or game.root.get("RE"):
                return
            if n <= AUTO_JUDGE["after_move"]:
                if ref.data.get("position"):
                    ref.store(ref.empty())
                return
            if ref.data.get("engine") and ref.data["engine"] != self._referee_engine_id():
                ref.store(dict(ref.empty(), events=ref.data["events"]))
            if ref.pending == key or (ref.data.get("position") == key and ref.data.get("status") == "ready"):
                return
            if ref.data.get("position") == key and ref.data.get("status") == "error" and time.monotonic()-ref.attempted < 30:
                return
            ref.pending = key
        with self._referee_lock:
            self._referee_queue[session.id] = session
            if not self._referee_running:
                self._referee_running = True
                threading.Thread(target=self._referee_loop, daemon=True).start()

    def _referee_loop(self):
        while True:
            with self._referee_lock:
                if self._closing or not self._referee_queue:
                    self._referee_queue.clear()
                    self._referee_running = False
                    return
                session = self._referee_queue.pop(next(iter(self._referee_queue)))
            if self.games.get(session.id) is not session:
                continue
            ref = session.referee
            with session.cond:
                game = current_copy(session)
                key, n = position_key(game), game.state_dict()["move_number"]
                if session.closed or game.root.get("RE") or n <= AUTO_JUDGE["after_move"]:
                    ref.pending = None
                    continue
                if ref.data.get("position") == key and ref.data.get("status") == "ready":
                    ref.pending = None
                    continue
                ref.pending = key
                ref.attempted = time.monotonic()
                epoch = position_epoch(game)
            engine = self._referee_engine_id()
            result = {"position": key, "move_number": n, "updated": now_str()}
            try:
                if not self.engine or not self.engine.enabled:
                    raise GameError("KataGo 未启用，比赛暂停，等待裁判恢复引擎")
                response = self.engine.analyze(**query_from_game(game, visits=AUTO_JUDGE["requested_visits"], timeout=240))
                result = normalized_evaluation(response, game)
                if result["visits"] <= AUTO_JUDGE["visits_gt"]:
                    raise GameError(f"实际访问 {result['visits']}，未超过 2000，比赛暂停并重试")
            except Exception as exc:
                result = dict(result, status="error", error=str(exc))
            decided = False
            with session.cond:
                if (self._closing or self.games.get(session.id) is not session
                        or session.closed or session.game.root.get("RE")
                        or position_key(current_copy(session)) != key
                        or position_epoch(session.game) != epoch):
                    ref.pending = None
                    continue
                previous = Game.from_sgf(game.to_sgf())
                path = [node for node in game.path() if game._move_of(node)]
                previous.goto(path[-2].id if len(path) > 1 else previous.root.id)
                data = ref.candidate(result, position_key(previous), str(engine))
                try:
                    if data["decision"]:
                        decision = data["decision"]
                        game.root.props["RE"] = [decision["result"]]
                        reason = (f"自动裁判 v{RULES_VERSION}：第 {decision['from_move']}–{n} 手，"
                                  f"同一方连续 30 手胜率 >99.5%、领先 >30 目，实际 visits >2000；"
                                  f"判{'黑' if decision['winner']=='b' else '白'}胜。"
                                  "这是提前判胜，预估目差不作为实盘数子结果。")
                        game.root.props["GC"] = [(game.root.get("GC") or "") + "\n" + reason]
                        old = session.game
                        session.game = game
                        try:
                            session._persist()
                        except Exception:
                            session.game = old
                            raise
                        session.closed = session.in_history = True
                        decided = True
                    ref.store(data)
                except Exception as exc:
                    # A disk error must not silently allow the next move or invent a streak.
                    ref.data = dict(ref.empty(), position=key, move_number=n, status="error", error=str(exc))
                finally:
                    ref.pending = None
                session.evaluation = result
                session._bump()
            if decided:
                with self.lock:
                    self._save_registry()
            elif result["status"] == "error" and not self._closing:
                retry = threading.Timer(30, self.request_judgment, args=(session,))
                retry.daemon = True
                retry.start()
