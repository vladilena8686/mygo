"""Lobby metadata, spectator evaluation and KataGo opponents.

Evaluation always uses a detached copy at the end of the main line. Its cache
key includes the whole position, so a delayed answer can never label a new move.
"""
import hashlib
import json
import math
import threading
import time

from .game import Game, GameError
from .katago import query_from_game
from .util import now_str, read_text
from .matchrules import AUTO_JUDGE

GAME_KINDS = ("manual", "katago", "llm")


def infer_kind(session):
    info = session.game.root
    text = " ".join([session.title, info.get("PB") or "", info.get("PW") or ""]).lower()
    if any(name in text for name in ("llm", "mimo", "deepseek", "gpt", "claude", "gemini", "qwen")):
        return "llm"
    return "manual"


def tail_game(session):
    game = Game.from_sgf(session.game.to_sgf())
    game.goto_end()
    return game


def finished(game):
    if game.root.get("RE"):
        return True
    moves = [game._move_of(n) for n in game.path() if game._move_of(n)]
    return len(moves) >= 2 and moves[-1][1] is None and moves[-2][1] is None


def position_epoch(game):
    try:
        return max(0, int(game.root.get("XRV") or 0))
    except (TypeError, ValueError):
        return 0


def position_key(game):
    data = json.dumps(query_from_game(game), sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(data.encode()).hexdigest()


class CatalogMixin:
    def _catalog_init(self):
        self._evaluation_pending = {}
        self._evaluation_running = False
        self._hidden_history = set()
        self._closing = False

    def discover_history(self):
        """Register existing local SGFs without rewriting their bytes or deleting files."""
        with self.lock:
            known = {s.file for s in self.games.values()}
            for path in sorted((self.root / "games").glob("*.sgf")):
                if path.name.startswith("_") or path.resolve() in known or self._rel(path) in self._hidden_history:
                    continue
                try:
                    Game.from_sgf(read_text(path))
                    session = self.ensure(path)
                except (OSError, ValueError, GameError):
                    continue
                session.kind = infer_kind(session)
                session.in_history = True
                session.closed = True  # A discovered file is a record, not a newly resumed broadcast.
                known.add(session.file)
            self._save_registry()

    def save_to_history(self, gid, close=False):
        with self.lock:
            session = self.session(gid)
            with session.cond:
                session.in_history = True
                if close and not session.closed:
                    session.closed = True
                    session._bump()
            self._save_registry()
            return session

    def lobby(self):
        listing = self.games_list()
        for summary in listing["games"]:
            if summary["live"]:
                self.request_evaluation(self.session(summary["id"]))
        # Include pending / disabled states from the requests just made.
        listing = self.games_list()
        listing["katago"] = self.engine.describe() if self.engine else {"enabled": False}
        return listing

    def request_evaluation(self, session):
        if self._closing:
            return
        if (session.kind == "llm" and not session.closed and not session.game.root.get("RE")
                and session.game.state_dict()["move_number"] > AUTO_JUDGE["after_move"]):
            return self.request_judgment(session)
        with session.lock:
            game = tail_game(session)
            key = position_key(game)
            if session.evaluation.get("position") == key and session.evaluation.get("status") in ("ready", "pending"):
                return
            if not self.engine or not self.engine.enabled:
                session.evaluation = {"status": "disabled", "position": key}
                return
            if (session.evaluation.get("status") == "error"
                    and session.evaluation.get("position") == key
                    and time.monotonic() - session._evaluation_attempt < 30):
                return
            session.evaluation = {"status": "pending", "position": key}
        with self.lock:
            self._evaluation_pending[session.id] = session
            if self._evaluation_running:
                return
            self._evaluation_running = True
            threading.Thread(target=self._evaluation_loop, daemon=True).start()

    def _evaluation_loop(self):
        while True:
            with self.lock:
                if not self._evaluation_pending or self._closing:
                    self._evaluation_pending.clear()
                    self._evaluation_running = False
                    return
                gid = next(iter(self._evaluation_pending))
                session = self._evaluation_pending.pop(gid)
                if self.games.get(gid) is not session:
                    continue
            with session.lock:
                game = tail_game(session)
                key = position_key(game)
                session._evaluation_attempt = time.monotonic()
                moves = game.state_dict()["move_number"]
            try:
                response = self.engine.analyze(**query_from_game(game, visits=AUTO_JUDGE["requested_visits"], timeout=240))
                if not response.get("ok"):
                    raise GameError(response.get("error") or "KataGo 评估失败")
                winrate = float(response["root"]["winrate"])
                score = float(response["root"]["score_lead"])
                if not math.isfinite(winrate) or not math.isfinite(score) or not 0 <= winrate <= 1:
                    raise GameError("KataGo 返回了无效评估")
                turn = response.get("turn") or game.state_dict()["turn"]
                result = {"status": "ready", "position": key,
                          "black_winrate": winrate if turn == "b" else 1 - winrate,
                          "black_score_lead": score if turn == "b" else -score,
                          "move_number": moves, "updated": now_str(),
                          "visits": response.get("visits", 0)}
            except Exception as exc:
                result = {"status": "error", "position": key, "error": str(exc)}
            with session.lock:
                if position_key(tail_game(session)) == key:
                    session.evaluation = result
                else:
                    # Discard stale results; next lobby poll schedules the latest position.
                    session.evaluation = {"status": "pending"}

    def request_ai_turn(self, session):
        with session.lock:
            if self._closing or session.kind != "katago" or session.ai_thinking or session.closed:
                return False
            game = session.game
            if finished(game) or game.state_dict()["turn"] == session.human_color:
                return False
            if not self.engine or not self.engine.enabled:
                session.ai_error = "KataGo 未启用，无法开始人机对局"
                return False
            session.ai_thinking = True
            session.ai_error = None
        threading.Thread(target=self._ai_turn, args=(session,), daemon=True).start()
        return True

    def _ai_turn(self, session):
        epoch = None
        try:
            with session.lock:
                game = Game.from_sgf(session.game.to_sgf())
                game.goto(session.game.current.id)
                key = position_key(game)
                epoch = position_epoch(game)
            response = self.engine.analyze(**query_from_game(game, visits=session.ai_visits))
            if not response.get("ok") or not response.get("moves"):
                raise GameError(response.get("error") or "KataGo 没有返回可下的着法")
            coord = response["moves"][0]["move"]
            with session.cond:
                session.check_external()
                if (self._closing or session.closed or position_key(session.game) != key
                        or position_epoch(session.game) != epoch):
                    return
                if session.game.state_dict()["turn"] == session.human_color or finished(session.game):
                    return
                session.mutate(lambda game: game.play(coord))
        except Exception as exc:
            with session.lock:
                session.ai_error = str(exc)
        finally:
            with session.lock:
                session.ai_thinking = False
                superseded = epoch is not None and position_epoch(session.game) != epoch
                if superseded:
                    session.ai_error = None
            if superseded:
                self.request_ai_turn(session)
