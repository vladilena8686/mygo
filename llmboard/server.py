"""本地 HTTP 服务: Web GUI 静态页 + JSON API + KataGo 分析接口。

多盘并行 (一个服务同时托管多盘棋):
- 每个对局 = 一个 GameSession: 独立 SGF 文件 / 版本号 / 长轮询条件变量 /
  现状快照 / 落子凭证, 互不阻塞 (LLM 对战时两盘可同时等各自的长轮询)
- 路由约定:
    /api/...             → 默认对局 (向后兼容: 老客户端一字不改也能用)
    /g/<id>/api/...      → 指定对局; /g/<id>/ 直接打开该盘的 GUI
    /api/games           → 对局列表 / 新建 / 打开 / 改名 / 移除 (裁判用)
    /api/study/...       → 研究沙盒: 独立内存棋局, 不写盘、不动对局版本
                           (研究窗的落子/回退绝不影响进行中的对局)
- 注册表: .llmboard/games.json (默认对局 id + 全部盘列表; 删除后重新播种默认盘)
- 凭证锁按盘独立: 默认盘沿用 .llmboard/tokens.json, 其余为 tokens-<id>.json
"""

import html
import json
import hmac
import ipaddress
import os
import re
import secrets
import threading
import time
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import report
from .catalog import CatalogMixin, GAME_KINDS, finished, infer_kind, position_key, tail_game
from .game import BLACK, Game, GameError
from .katago import query_from_game
from .invitations import issue_tokens, player_prompt
from .interventions import rollback, position_epoch
from .nigiri import describe_nigiri, draw_nigiri
from .adjudication import AdjudicationMixin
from .matchrules import AUTO_JUDGE, RULES_VERSION, ANNOTATION_MAX_LENGTH
from .observation import liberties, observe
from .annotations import player_packet, public_sgf, viewer_annotations
from .coach_store import CoachError

# 工作台静态资源
WEB_ASSETS = ("ai.js", "ai.css", "coach.js", "course.js", "rana-5star.png")

# 教练错误码 → HTTP 状态
COACH_ERROR_STATUS = {
    "resource_missing": 404,
    "context_stale": 409,
    "revision_conflict": 409,
    "validation_failed": 422,
    "budget_exhausted": 429,
    "run_interrupted": 409,
    "invalid_request": 400,
}
from .util import local_path, now_str, read_text, safe_stem, tokens_path, write_text_atomic

__all__ = ["Hub", "GameSession", "StudySession", "NotFound", "run_server", "load_tokens"]

RUNTIME_DIR = ".llmboard"
TOKENS_FILE = "tokens.json"
REGISTRY_FILE = "games.json"
STUDY_TTL = 6 * 3600     # 研究沙盒空闲回收 (秒)
STUDY_MAX = 16           # 同时存在的沙盒上限 (超出淘汰最久未用的)

# 颜色别名 → 内部键名 (与 cli.py --color 的 choices 保持一致)
_COLOR_ALIAS = {
    "b": "black", "w": "white",
    "black": "black", "white": "white",
    "黑": "black", "白": "white",
}


class NotFound(Exception):
    """请求的对局/研究沙盒不存在 (→ HTTP 404)。"""

    def __init__(self, msg):
        super().__init__(msg)
        self.msg = msg


# ============================================================ 凭证

def _read_tokens(path):
    """读凭证文件。返回 {"black":..., "white":...} 或 None (未启用/损坏)。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    tk = {"black": str(data.get("black", "")), "white": str(data.get("white", ""))}
    return tk if tk["black"] and tk["white"] else None


def load_tokens(project_root):
    """兼容旧接口: 读默认对局的 .llmboard/tokens.json。"""
    return _read_tokens(Path(project_root) / RUNTIME_DIR / TOKENS_FILE)


# ============================================================ 单盘会话

class GameSession:
    """一盘棋的完整会话: SGF 文件 + 版本 + 长轮询 + 凭证 + 现状快照。

    凭证锁启用后, /api/play 必须携带与所落颜色匹配的 token, 且轮到该颜色
    才放行 —— 这是"越权代下"漏洞 (2026-10-16 实战) 的技术根治手段。
    每个会话有独立的锁与条件变量, 多盘可以并行等待/落子。
    """

    def __init__(self, sid, file, project_root, state_file=True, engine=None,
                 title="", is_default=False, created=None, initial_sgf=None,
                 kind="manual", in_history=True, closed=False, human_color="b", ai_visits=150,
                 nigiri=None):
        self.id = sid
        self.root = Path(project_root).resolve()
        self.file = Path(file).resolve()
        self.title = title or self.file.stem
        self.is_default = is_default
        self.created = created or now_str()
        self.kind = kind if kind in GAME_KINDS else "manual"
        self.in_history = bool(in_history)
        self.closed = bool(closed)
        self.human_color = human_color if human_color in ("b", "w") else "b"
        self.ai_visits = max(20, min(3000, int(ai_visits)))
        self.nigiri = dict(nigiri) if isinstance(nigiri, dict) else None
        self.hub = None
        self.referee = None
        self.ai_thinking = False
        self.ai_error = None
        self.evaluation = {}
        self._evaluation_attempt = 0
        self.state_file_enabled = state_file
        self.engine = engine
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.version = 0
        self.updated = now_str()
        self.state_path = self.file.with_name(self.file.stem + ".state.txt")
        if initial_sgf is not None:
            try:
                self.game = Game.from_sgf(initial_sgf)
            except Exception:
                self.game = Game()
            self._persist()
        else:
            self.game = Game()
            self._load()
        self._mtime = self._file_mtime()

    # ------------------------------------------------ 基础
    def game_ref(self):
        return {"id": self.id, "title": self.title, "default": self.is_default,
                "file": str(self.file), "kind": self.kind, "in_history": self.in_history,
                "closed": self.closed, "human_color": self.human_color, "nigiri": self.nigiri,
                "ai_thinking": self.ai_thinking, "ai_error": self.ai_error,
                "rules_version": RULES_VERSION if self.kind == "llm" else None,
                "referee": self.referee_status(), "position_epoch": position_epoch(self.game)}

    def referee_status(self):
        if self.kind != "llm" or self.closed or finished(self.game):
            decision = self.referee.data.get("decision") if self.referee else None
            if decision and self.game.root.get("RE") != decision["result"]:
                decision = None
            return {"status": "finished" if self.closed or finished(self.game) else "inactive",
                    "blocking": False, "decision": decision}
        if self.game.state_dict()["move_number"] <= AUTO_JUDGE["after_move"]:
            return {"status": "not_started", "blocking": False}
        ref = self.referee
        key = position_key(self.game)
        ready = ref and ref.data.get("position") == key and ref.data.get("status") == "ready"
        status = "ready" if ready else ("pending" if ref and ref.pending == key else
                  "error" if ref and ref.data.get("position") == key and ref.data.get("status") == "error" else "pending")
        return {"status": status, "blocking": not bool(ready)}

    def referee_summary(self):
        ref = self.referee
        data = ref.data if ref else {}
        return dict(self.referee_status(), rules_version=RULES_VERSION, policy=dict(AUTO_JUDGE),
                    streak=len(data.get("window", [])), leader=data.get("leader"),
                    checked_move=data.get("move_number"), decision=data.get("decision"),
                    error=data.get("error"))

    def tokens_path(self):
        """本盘的凭证文件 (默认盘 = tokens.json, 其余 = tokens-<id>.json)。"""
        return tokens_path(self.root, None if self.id == "main" else self.id)

    def _file_mtime(self):
        try:
            return self.file.stat().st_mtime_ns
        except OSError:
            return None

    def _load(self):
        if self.file.exists():
            try:
                self.game = Game.from_sgf(read_text(self.file))
                self.game.goto_end()  # 现状 = 主分支末手 (与离线模式一致)
                return
            except Exception as exc:
                raise GameError(f"棋谱无法解析，已保留原文件: {self.file}: {exc}") from exc
        self.game = Game()
        self._persist()

    def _persist(self):
        write_text_atomic(self.file, self.game.to_sgf())
        self._mtime = self._file_mtime()
        self.updated = now_str()
        if self.state_file_enabled:
            try:
                st = self.game.state_dict()
                write_text_atomic(
                    self.state_path,
                    report.format_state(st, file=str(self.file),
                                        version=self.version, updated=self.updated) + "\n",
                )
            except Exception:
                pass

    def check_external(self):
        """检测外部对 SGF 的修改并重载 (尽量保持当前节点)。

        两点关键修正:
        - mtime 变化可能是假信号 (时间戳刷新延迟 / 杀软索引触碰文件等),
          先与内存内容比对, 内容确实不同才重载;
        - 定位必须跳过根节点等无着法的节点。旧实现把含 None 的 move 序列
          逐项匹配, 第一步 (根节点) 就中断, 导致重载后当前位置直接退回
          根节点 —— 表现为"落子后返回的状态缺手 / 整盘错乱"。
        """
        mt = self._file_mtime()
        if mt is None or mt == self._mtime:
            return False
        try:
            text = read_text(self.file)
        except OSError:
            return False
        if text == self.game.to_sgf():
            self._mtime = mt  # 内容未变: 吸收时间戳假信号, 不触发重载
            return False
        try:
            new = Game.from_sgf(text)
        except Exception:
            return False
        cur = new.root  # 沿"当前路径的落子序列"在新树中逐手定位
        for mv in (self.game._move_of(nd) for nd in self.game.path()):
            if mv is None:
                continue
            nxt = None
            for ch in cur.children:
                if new._move_of(ch) == mv:
                    nxt = ch
                    break
            if nxt is None:
                break
            cur = nxt
        new.current = cur
        self.game = new
        self._mtime = mt
        return True

    def _bump(self):
        self.version += 1
        self.cond.notify_all()

    def backup(self, reason="", keep=20):
        """破坏性操作 (重置 / 装载 / 删分支) 前把当前棋谱快照到 games/_backup/。

        2026-10-19 事故: 旧版 GUI 的「新建」直接重置了主棋谱, 150 手对局被清空。
        从这一版起, 任何会覆盖/删除既有棋谱的操作都会先留一份可回滚的快照;
        空白盘 (0 手) 不备份, 每盘最多保留最近 keep 份。
        """
        try:
            with self.lock:
                if self.game.state_dict()["move_number"] <= 0:
                    return None
                d = self.root / "games" / "_backup"
                d.mkdir(parents=True, exist_ok=True)
                ts = time.strftime("%Y%m%d_%H%M%S")
                suffix = ("_" + reason) if reason else ""
                path = d / f"{self.file.stem}_{ts}{suffix}.sgf"
                write_text_atomic(path, self.game.to_sgf())
                olds = sorted(d.glob(f"{self.file.stem}_*.sgf"))
                for old in olds[:-keep]:
                    try:
                        old.unlink()
                    except OSError:
                        pass
                return str(path)
        except OSError:
            return None

    # ------------------------------------------------ 接口
    def snapshot(self, since=None):
        with self.lock:
            if self.check_external():
                self._bump()
            if self.hub:
                self.hub.request_judgment(self)
            if since is not None and since == self.version:
                return {"unchanged": True, "version": self.version, "game": self.game_ref()}
            st = self.game.state_dict()
            st["game_over"] = self.closed or finished(self.game)
            st["can_play"] = not st["game_over"] and not self.referee_status()["blocking"]
            st.update({
                "ok": True,
                "version": self.version,
                "file": str(self.file),
                "updated": now_str(),
                "game": self.game_ref(),
                "katago": self.engine.describe() if self.engine else {"enabled": False},
            })
            return st

    def summary(self):
        """对局列表用的轻量摘要 (含轮次/手数/双方/凭证状态)。"""
        with self.lock:
            if self.check_external():
                self._bump()
            game = tail_game(self)
            st = game.state_dict()
            info = st.get("game_info") or {}
            ended = self.closed or finished(game)
            evaluation = dict(self.evaluation)
            if evaluation.get("position") != position_key(game):
                evaluation = {"status": "pending"}
            return {
                "id": self.id,
                "title": self.title,
                "file": str(self.file),
                "default": self.is_default,
                "version": self.version,
                "updated": self.updated,
                "move_number": st["move_number"],
                "turn": st["turn"],
                "last_move": st["last_move"],
                "captures": st["captures"],
                "game_over": ended,
                "kind": self.kind,
                "in_history": self.in_history or st["move_number"] > 0 or ended,
                "live": self.kind == "llm" and not ended,
                "status": "finished" if ended else "active",
                "created": self.created,
                "date": info.get("DT") or self.created[:10],
                "event": info.get("EV") or "",
                "size": st["size"],
                "evaluation": evaluation,
                "ai_thinking": self.ai_thinking,
                "ai_error": self.ai_error,
                "human_color": self.human_color,
                "nigiri": self.nigiri,
                "adjudication": self.referee_summary() if self.kind == "llm" else None,
                "black": info.get("PB") or "",
                "white": info.get("PW") or "",
                "komi": info.get("KM") or "",
                "rules": info.get("RU") or "",
                "result": info.get("RE") or "",
                "tokens": self.tokens_path().exists(),
            }

    def view(self, node="end"):
        """A spectator's cursor lives in a copy, never in the LLM's session."""
        with self.lock:
            if self.check_external():
                self._bump()
            game = tail_game(self)
            key = position_key(game)
            ended = self.closed or finished(game)
            latest = game.state_dict()["move_number"]
            if node != "end":
                game.goto(int(node))
            st = game.state_dict()
            st["game_over"] = ended
            st.update({"ok": True, "version": self.version, "file": str(self.file),
                       "game": self.game_ref(), "updated": self.updated,
                       "latest_move_number": latest, "spectator": True,
                       "position": key,
                       "katago": self.engine.describe() if self.engine else {"enabled": False}})
            return st

    def mutate(self, fn):
        with self.cond:
            self.check_external()
            res = fn(self.game)
            self._persist()
            self.version += 1
            self.cond.notify_all()
        if self.hub:
            self.hub.request_judgment(self)
        return res

    def check_play_token(self, body, require_turn=True):
        """凭证锁模式下的落子校验。返回 None = 放行, 字符串 = 拒绝原因 (403)。

        规则: 存在本盘凭证文件时, 落子必须携带与"所落颜色"匹配的 token,
        且必须轮到该颜色。显式 color 缺省时按当前轮次。LLM 直播缺失/损坏凭证时拒绝。
        普通打谱盘无凭证且请求也未带 token 时按传统模式放行。
        """
        tokens = _read_tokens(self.tokens_path())
        if tokens is None:
            if self.kind == "llm":
                return "本盘 LLM 凭证缺失或损坏，请裁判检查本盘凭证；禁止无凭证落子"
            if body.get("token"):
                return "本盘没有对应凭证，可能遗漏或填错 --game 对局ID；未执行落子"
            return None
        token = str(body.get("token") or "")
        color = body.get("color")
        if color is None:
            want = "black" if self.game.replay()[1]["turn"] == BLACK else "white"
        else:
            key = str(color).strip().lower()
            if key not in _COLOR_ALIAS:
                return f"无法识别的颜色: {color!r} (用 b/w)"
            want = _COLOR_ALIAS[key]
        if not hmac.compare_digest(token.encode("utf-8"), tokens[want].encode("utf-8")):
            side = "黑" if want == "black" else "白"
            return f"落子凭证不符: 请携带{side}方对局凭证 (--token <凭证>), 且仅在自己回合落子"
        cur = "black" if self.game.replay()[1]["turn"] == BLACK else "white"
        if require_turn and cur != want:
            return (f"尚未轮到{'黑' if want == 'black' else '白'}棋 "
                    f"(当前轮到{'黑' if cur == 'black' else '白'}棋): 禁止越权代下")
        return None

    def sgf_text(self):
        with self.lock:
            self.check_external()
            return self.game.to_sgf()

    def wait(self, since, turn=None, timeout=60.0):
        """长轮询: 等版本变化或轮到指定颜色。返回 (reason, state)。"""
        timeout = max(0.0, min(float(timeout), 3600.0))
        with self.cond:
            self.check_external()
            deadline = time.time() + timeout
            while True:
                if self.closed or finished(self.game):
                    return "finished", self.snapshot()
                if self.hub:
                    self.hub.request_judgment(self)
                blocked = self.referee_status()["blocking"]
                if not blocked and since is not None and self.version != since:
                    return "changed", self.snapshot()
                if turn:
                    cur_turn = "b" if self.game.replay()[1]["turn"] == BLACK else "w"
                    if not blocked and cur_turn == turn:
                        return "turn", self.snapshot()
                remain = deadline - time.time()
                if remain <= 0:
                    return "timeout", self.snapshot()
                self.cond.wait(min(remain, 5.0))
                if self.check_external():
                    self._bump()

    def analyze(self, visits=None, timeout=None, view=None, ownership=False):
        if self.engine is None or not self.engine.enabled:
            return {"ok": False, "error": "KataGo 未启用 (见 llmboard.json / README)"}
        with self.lock:
            game = self.game
            if view is not None:
                game = tail_game(self)
                if view != "end":
                    game.goto(int(view))
            kw = query_from_game(game, visits=visits, timeout=timeout)
            ver = self.version
        res = self.engine.analyze(ownership=ownership, **kw)   # 引擎调用在锁外, 不阻塞棋盘操作
        res["state_version"] = ver
        return res


# ============================================================ 研究沙盒

class StudySession:
    """研究沙盒: 从某盘某节点复制出来的独立内存棋局。

    约束 (需求: 输入不干扰棋局的进行):
    - 所有落子/回退/注释只改这份内存副本, 不写盘、不发通知、不碰对局版本;
    - 分析走共享引擎 (引擎自身串行), 与分析对局互不阻塞;
    - 空闲超时自动回收 (STUDY_TTL), 数量超限淘汰最久未用的。
    """

    def __init__(self, sid, sgf_text, node=None, source=None, engine=None):
        self.id = sid
        self.engine = engine
        self.lock = threading.RLock()
        self.rev = 0
        self.created = time.time()
        self.touched = self.created
        self.source = dict(source or {})
        self.game = Game.from_sgf(sgf_text)
        if node is not None:
            try:
                self.game.goto(int(node))
            except (GameError, ValueError):
                self.game.goto_end()
        else:
            self.game.goto_end()

    def touch(self):
        self.touched = time.time()

    def state(self):
        with self.lock:
            st = self.game.state_dict()
            st.update({
                "ok": True,
                "study": self.id,
                "study_rev": self.rev,
                "source": self.source,
                "file": None,
                "version": None,
                "updated": now_str(),
            })
            return st

    def sgf(self):
        with self.lock:
            return self.game.to_sgf()

    def mutate(self, fn):
        with self.lock:
            res = fn(self.game)
            self.rev += 1
            self.touched = time.time()
            return res

    def analyze(self, visits=None, timeout=None):
        if self.engine is None or not self.engine.enabled:
            return {"ok": False, "error": "KataGo 未启用 (见 llmboard.json / README)"}
        with self.lock:
            kw = query_from_game(self.game, visits=visits, timeout=timeout)
            rev = self.rev
        res = self.engine.analyze(**kw)
        res["study_rev"] = rev
        return res


# ============================================================ 多盘 Hub

class Hub(AdjudicationMixin, CatalogMixin):
    """一个服务托管的多盘集合: 注册表 + 全部对局会话 + 研究沙盒。"""

    def __init__(self, project_root, engine=None, state_file=True, default_file=None):
        self.root = Path(project_root).resolve()
        self.engine = engine
        self.state_file = state_file
        self.started = now_str()
        self.lock = threading.RLock()
        self.games = {}      # id -> GameSession (保持注册顺序)
        self.default_id = None
        self._studies = {}   # sid -> StudySession
        self._study_seq = 0
        self._last_sweep = 0.0
        self._explicit_default = Path(default_file).resolve() if default_file else None
        self._studio = None
        self._catalog_init()
        self._referee_init()
        (self.root / RUNTIME_DIR).mkdir(parents=True, exist_ok=True)
        self._load_registry()
        self.discover_history()
        for session in self.games.values():
            self._configure_referee(session)
            self.request_judgment(session)

    # ------------------------------------------------ 注册表
    def studio(self):
        with self.lock:
            if self._studio is None:
                from .ai_web import Studio
                self._studio = Studio(self)
            return self._studio

    def _registry_path(self):
        return self.root / RUNTIME_DIR / REGISTRY_FILE

    def _rel(self, path):
        try:
            return Path(path).resolve().relative_to(self.root).as_posix()
        except ValueError:
            return str(Path(path).resolve())

    def _load_registry(self):
        data = None
        try:
            data = json.loads(read_text(self._registry_path()))
        except Exception:  # noqa: BLE001
            data = None
        entries = []
        default_id = None
        if isinstance(data, dict):
            self._hidden_history = set(str(p) for p in data.get("hidden_history", []))
            default_id = str(data.get("default") or "")
            for g in data.get("games") or []:
                if isinstance(g, dict) and g.get("id") and g.get("file"):
                    entries.append(g)
        if not entries:
            seed = self._explicit_default or (self.root / "games" / "game.sgf")
            entries = [{"id": "main", "file": str(seed), "title": "主对局"}]
            default_id = "main"
        for g in entries:
            sid = str(g["id"])
            p = local_path(str(g["file"]))
            if not p.is_absolute():
                p = self.root / p
            p = local_path(p)
            title = str(g.get("title") or p.stem)
            created = g.get("created") or now_str()
            if sid in self.games:
                continue
            self.games[sid] = GameSession(
                sid, p, self.root, state_file=self.state_file, engine=self.engine,
                title=title, is_default=(sid == default_id), created=created,
                kind=g.get("kind") or "manual",
                in_history=g.get("in_history", True), closed=g.get("closed", False),
                human_color=g.get("human_color", "b"), ai_visits=g.get("ai_visits", 150),
                nigiri=g.get("nigiri"))
            session = self.games[sid]
            if not g.get("kind"):
                session.kind = infer_kind(session)
            if "in_history" not in g:
                session.in_history = tail_game(session).state_dict()["move_number"] > 0
        if default_id not in self.games:
            default_id = next(iter(self.games))
        self.default_id = default_id
        self._save_registry()
        if self._explicit_default:
            # serve.py --file 指定了棋谱: 登记并设为默认盘 (与旧版"服务的唯一棋谱"语义一致)
            self.ensure(self._explicit_default, make_default=True)

    def _save_registry(self):
        try:
            data = {
                "version": 2,
                "default": self.default_id,
                "hidden_history": sorted(self._hidden_history),
                "games": [
                    {"id": s.id, "file": self._rel(s.file), "title": s.title,
                     "created": s.created, "kind": s.kind, "in_history": s.in_history,
                     "closed": s.closed, "human_color": s.human_color, "ai_visits": s.ai_visits,
                     "nigiri": s.nigiri}
                    for s in self.games.values()
                ],
            }
            write_text_atomic(self._registry_path(),
                              json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        except OSError:
            pass

    # ------------------------------------------------ 对局
    def session(self, gid=None):
        with self.lock:
            if not gid:
                s = self.games.get(self.default_id)
                if s is None:
                    raise NotFound("服务内没有可用对局")
                return s
            s = self.games.get(str(gid))
            if s is None:
                raise NotFound(f"对局不存在: {gid}")
            return s

    def _new_id(self, hint):
        # 只保留 ASCII 字母/数字段, 用 - 连接 (中文标题会塌缩为其它片段或 g)
        parts = re.findall(r"[a-z0-9]+", str(hint or "").lower())
        base = re.sub(r"-{2,}", "-", "-".join(parts))[:40].strip("-") or "g"
        with self.lock:
            if base not in self.games:
                return base
            n = 2
            while f"{base}-{n}" in self.games:
                n += 1
            return f"{base}-{n}"

    def _new_game_filename(self, title):
        stem = safe_stem(title, fallback="game")
        games = self.root / "games"
        games.mkdir(parents=True, exist_ok=True)
        cand = games / f"{stem}.sgf"
        n = 2
        while cand.exists():
            cand = games / f"{stem}-{n}.sgf"
            n += 1
        return cand

    def _set_default(self, s):
        for x in self.games.values():
            x.is_default = (x is s)
        self.default_id = s.id

    def ensure(self, file, title=None, make_default=False):
        """登记一个棋谱文件 (不存在则新建空盘); 已登记则直接返回。"""
        file = Path(file)
        if not file.is_absolute():
            file = self.root / file
        file = local_path(file).resolve()
        with self.lock:
            found = next((s for s in self.games.values() if s.file == file), None)
            if found is None:
                sid = self._new_id(title or file.stem)
                found = GameSession(sid, file, self.root, state_file=self.state_file,
                                    engine=self.engine, title=(title or file.stem))
                self.games[sid] = found
            if make_default:
                self._set_default(found)
            self._hidden_history.discard(self._rel(found.file))
            self._save_registry()
            return self._configure_referee(found)

    def create_game(self, title="", size=19, komi=6.5, handicap=0,
                    black="", white="", rules="", ko_rule=None, kind="llm",
                    human_color="b", ai_visits=150, color_assignment="fixed",
                    nigiri_guess="odd", player_a="", player_b=""):
        if kind not in GAME_KINDS:
            raise GameError("对局类型须为 manual / katago / llm")
        if kind == "katago" and (not self.engine or not self.engine.enabled):
            raise GameError("KataGo 未启用，请先配置引擎后再创建人机对局")
        if human_color not in ("b", "w"):
            raise GameError("执子颜色须为 b 或 w")
        if color_assignment not in ("fixed", "nigiri"):
            raise GameError("执子分配须为 fixed（指定）或 nigiri（猜先）")
        if color_assignment == "nigiri" and int(handicap) != 0:
            raise GameError("让子局由受让方执黑，请使用指定执子，不进行猜先")
        with self.lock:
            nigiri = None
            if color_assignment == "nigiri":
                a = str(player_a or "").strip() or ("我" if kind == "katago" else "棋手 A")
                b = str(player_b or "").strip() or ("KataGo" if kind == "katago" else "棋手 B")
                nigiri = draw_nigiri(a, b, nigiri_guess)
                a_black = nigiri["player_a_color"] == "b"
                black, white = (a, b) if a_black else (b, a)
                if kind == "katago":
                    human_color = nigiri["player_a_color"]
            title = str(title or "").strip()
            path = self._new_game_filename(title or "新对局")
            if kind == "llm":
                # Never reuse a removed game's identity or its credentials.
                while True:
                    sid = "live-" + secrets.token_hex(6)
                    if sid not in self.games and not tokens_path(self.root, sid).exists():
                        break
            else:
                sid = self._new_id(title or path.stem)
            g = Game(int(size))
            if kind == "katago":
                black = black or ("我" if human_color == "b" else "KataGo")
                white = white or ("KataGo" if human_color == "b" else "我")
            g.new_game(size=int(size), komi=float(komi), handicap=int(handicap),
                       black=black or "", white=white or "", rules=rules or "",
                       ko_rule=ko_rule)
            if nigiri:
                g.root.props["GC"] = [describe_nigiri(nigiri)]
            credential_path = tokens_path(self.root, sid) if kind == "llm" else None
            if credential_path:
                # Do this before publishing a session, so a new live game is never unlocked.
                issue_tokens(credential_path, sid)
            try:
                s = GameSession(sid, path, self.root, state_file=self.state_file,
                                engine=self.engine, title=(title or path.stem),
                                initial_sgf=g.to_sgf(), kind=kind, in_history=False,
                                human_color=human_color, ai_visits=ai_visits, nigiri=nigiri)
                s._persist()
            except BaseException:
                # These are new, unregistered files owned by this create operation only.
                for owned in (path, path.with_suffix(".state.txt"), credential_path):
                    if owned and owned.resolve().is_relative_to(self.root):
                        owned.unlink(missing_ok=True)
                raise
            self.games[sid] = s
            self._save_registry()
            return self._configure_referee(s)

    def invitation(self, gid, black_environment="wsl", white_environment="windows"):
        session = self.session(gid)
        with session.lock:
            if session.kind != "llm":
                raise GameError("只有 LLM 对局提供棋手接入提示词")
            credentials = _read_tokens(session.tokens_path())
            if not credentials:
                raise GameError(f"本盘凭证缺失或损坏，请裁判执行 python board.py tokens --game {session.id} --generate 后重试")
            return {"ok": True, "game": session.game_ref(),
                    "black": player_prompt(session, self.root, "b", credentials["black"], black_environment),
                    "white": player_prompt(session, self.root, "w", credentials["white"], white_environment)}

    def open_path(self, path, title=None):
        target = Path(local_path(path))
        if not target.is_absolute():
            target = self.root / target
        session = self.ensure(target, title=title or None)
        self.save_to_history(session.id)
        return session

    def open_text(self, text, title=None):
        Game.from_sgf(text)  # 先校验, 失败抛 GameError (不落盘)
        with self.lock:
            title = str(title or "").strip()
            path = self._new_game_filename(title or "导入棋谱")
            write_text_atomic(path, text if text.endswith("\n") else text + "\n")
            sid = self._new_id(title or path.stem)
            s = GameSession(sid, path, self.root, state_file=self.state_file,
                            engine=self.engine, title=(title or path.stem))
            self.games[sid] = s
            self._save_registry()
            return s

    def rename(self, gid, title):
        with self.lock:
            s = self.session(gid)
            t = str(title or "").strip()
            if not t:
                raise GameError("新标题不能为空")
            s.title = t[:80]
            s.updated = now_str()
            self._save_registry()
            return s

    def remove(self, gid):
        with self.lock:
            s = self.session(gid)
            if len(self.games) <= 1:
                raise GameError("至少要保留一盘对局")
            del self.games[s.id]
            self._hidden_history.add(self._rel(s.file))
            if s.is_default:
                new_default = next(iter(self.games.values()))
                new_default.is_default = True
                self.default_id = new_default.id
            s.is_default = False
            self._save_registry()
            return s

    def games_list(self):
        with self.lock:
            return {
                "ok": True,
                "default": self.default_id,
                "games": [s.summary() for s in self.games.values()],
            }

    def health(self):
        with self.lock:
            d = self.session()
            return {
                "ok": True,
                "release": "2026.12.12",
                "pid": os.getpid(),
                "started": self.started,
                "file": str(d.file),
                "default": d.id,
                "games": len(self.games),
                "capabilities": {"referee_rollback": True},
                "version": d.version,
                "katago": self.engine.describe() if self.engine else {"enabled": False},
            }

    # ------------------------------------------------ 研究沙盒
    def _sweep_studies(self):
        now = time.time()
        if now - self._last_sweep < 60:
            return
        self._last_sweep = now
        for sid in [k for k, s in self._studies.items() if now - s.touched > STUDY_TTL]:
            self._studies.pop(sid, None)
        while len(self._studies) > STUDY_MAX:
            oldest = min(self._studies.values(), key=lambda s: s.touched)
            self._studies.pop(oldest.id, None)

    def new_study(self, game_id=None, node=None, sgf_text=None, title=None):
        with self.lock:
            self._sweep_studies()
            if sgf_text is not None and str(sgf_text).strip():
                text = str(sgf_text)
                if len(text) > 4 * 1024 * 1024:
                    raise GameError("SGF 过大 (上限 4MB)")
                source = {"title": title or "导入的棋谱"}
            else:
                s = self.session(game_id)
                text = s.sgf_text()
                source = {"game": s.id, "title": s.title, "file": str(s.file)}
            self._study_seq += 1
            sid = "s%d" % self._study_seq
            stu = StudySession(sid, text, node=node, source=source, engine=self.engine)
            self._studies[sid] = stu
            return stu

    def study(self, sid):
        with self.lock:
            stu = self._studies.get(str(sid))
            if stu is None:
                raise NotFound(f"研究窗不存在或已过期: {sid}")
            stu.touch()
            return stu

    def close_study(self, sid):
        with self.lock:
            self._studies.pop(str(sid), None)

    def studies_list(self):
        with self.lock:
            return {
                "ok": True,
                "studies": [
                    {"id": s.id, "source": s.source, "rev": s.rev,
                     "move_number": s.state()["move_number"],
                     "created": s.created}
                    for s in list(self._studies.values())
                ],
            }


# ============================================================ HTTP

class Handler(BaseHTTPRequestHandler):
    hub = None
    web_root = None
    server_version = "LLMBoard/1.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静默 (GUI 每 1.2s 轮询一次)
        pass

    # ------------------------------------------------ 基础
    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if not getattr(self, "_private_response", False):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _json(self, obj, code=200):
        if not getattr(self, "_annotation_response", False):
            obj = player_packet(obj)
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _text(self, text, ctype="text/plain; charset=utf-8", code=200):
        self._send(code, text.encode("utf-8"), ctype)

    def _page(self, name):
        try:
            html = (Path(self.web_root) / name).read_text(encoding="utf-8")
        except OSError:
            return self._json({"ok": False, "error": f"缺少页面: {name}"}, 500)
        return self._text(html, "text/html; charset=utf-8")

    def _friendly_page(self, code, heading, text):
        """浏览器里打开的旧/未知页面不再只剩一行裸 JSON: 给标题、说明和回工作台的链接。"""
        body = (
            "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>{html.escape(heading)} · 弈间</title></head>"
            "<body style=\"font-family:system-ui,'Microsoft YaHei',sans-serif;"
            "margin:48px auto;max-width:560px;padding:0 20px;color:#1d2723\">"
            f"<h1 style=\"font-size:22px\">{html.escape(heading)}</h1>"
            f"<p style=\"line-height:1.7;color:#445\">{html.escape(text)}</p>"
            "<p><a href=\"/ai\" style=\"display:inline-block;padding:9px 18px;"
            "border-radius:8px;background:#1d4d2e;color:#fff;text-decoration:none\">"
            "进入 AI 工作台</a></p></body></html>")
        return self._text(body, "text/html; charset=utf-8", code)

    def _redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        try:
            obj = json.loads(raw.decode("utf-8"))
            return obj if isinstance(obj, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}

    def _q(self):
        q = parse_qs(urlparse(self.path).query)
        return {k: v[0] for k, v in q.items()}

    def _local_operator(self):
        """Credentials are handed out only through the local operator page, never CORS."""
        self._private_response = True
        peer = ipaddress.ip_address(self.client_address[0])
        host = urlparse("//" + self.headers.get("Host", "")).hostname
        if not peer.is_loopback or host not in ("127.0.0.1", "localhost", "::1"):
            return False
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            return False
        origin = self.headers.get("Origin")
        if origin:
            parsed = urlparse(origin)
            if parsed.scheme != "http" or parsed.netloc.lower() != self.headers.get("Host", "").lower():
                return False
        return True

    @staticmethod
    def _human_error(text):
        """是否为写给用户看的话 (含中文且不带 Python 异常腔); 不是则不直传原文。"""
        if not text or len(text) > 220:
            return False
        if re.search(r"[一-鿿]", text) is None:
            return False
        return re.search(r"invalid literal|Traceback|KeyError|ValueError|TypeError|"
                         r"AttributeError|not subscriptable|object of type|"
                         r"line \d+|File \"", text) is None

    def _fail(self, e):
        if isinstance(e, NotFound):
            return self._json({"ok": False, "error": e.msg}, 404)
        if isinstance(e, GameError):
            return self._json({"ok": False, "error": str(e)}, 400)
        if isinstance(e, ValueError):
            # 参数解析一类 ValueError 常带 Python 原文 (如 invalid literal for int()):
            # 是人话就保留, 否则给一句可执行的提示。
            message = str(e) if self._human_error(str(e)) else "请求参数无效，请检查输入后重试"
            return self._json({"ok": False, "error": message}, 400)
        return self._json({"ok": False, "error": "服务器处理失败，请稍后重试；若反复出现请重启本地服务"}, 500)

    def _parse(self):
        """解析路径 → (kind, gid, seg)。

        /g/<id>/... 取出 gid; 其余归默认对局。URL 里的 /api 前缀统一剥掉。
        """
        path = urlparse(self.path).path
        seg = [unquote(s) for s in path.split("/") if s]
        gid = None
        if seg[:1] == ["g"] and len(seg) >= 2:
            gid = seg[1]
            seg = seg[2:]
            if not seg:
                return "page", gid, ["index.html"]
        if seg[:1] == ["api"]:
            return "api", gid, seg[1:]
        if not seg or seg == ["index.html"]:
            return "redirect", gid, ["/ai"]
        if seg == ["lobby"]:
            return "page", gid, ["lobby.html"]
        if seg == ["study.html"] or seg == ["study"]:
            return "page", gid, ["study.html"]
        if seg in (["tournament"], ["tournament.html"]):
            return "page", gid, ["tournament.html"]
        if seg in (["ai"], ["ai.html"]):
            return "page", gid, ["ai.html"]
        if seg == ["favicon.ico"]:
            return "asset", gid, seg
        if seg and seg[0] in WEB_ASSETS:
            return "asset", gid, seg
        return "unknown", gid, seg

    # ------------------------------------------------ GET
    def do_GET(self):
        self._private_response = False
        self._annotation_response = False
        kind, gid, seg = self._parse()
        try:
            if kind == "page":
                # 旧大厅/棋盘/赛事/研究页全部停用, 只保留工作台: 状态码不变,
                # 但正文改成带回工作台链接的友好页 (浏览器里不再只剩裸 JSON)。
                if seg[0] != "ai.html":
                    return self._friendly_page(
                        410, "这个旧页面已停用",
                        "工作台已合并到 AI 工作台：对弈、棋谱、习题、教练和课程都在新页面里。")
                return self._page(seg[0])
            if kind == "redirect":
                return self._redirect(seg[0])
            if kind == "asset":
                if seg[0] in WEB_ASSETS:
                    if seg[0].endswith(".png"):
                        image = Path(self.web_root) / seg[0]
                        if not image.is_file():
                            return self._send(404, b"", "image/png")
                        return self._send(200, image.read_bytes(), "image/png")
                    source = (Path(self.web_root) / seg[0]).read_text(encoding="utf-8")
                    if seg[0] == "ai.css" and (Path(self.web_root) / "rana-5star.png").is_file():
                        source += '\n:root { --board-backdrop: url("/rana-5star.png"); }'
                    mime = "text/css" if seg[0].endswith(".css") else "text/javascript"
                    return self._text(source, mime + "; charset=utf-8")
                return self._send(204, b"", "image/x-icon")
            if kind != "api":
                path = urlparse(self.path).path
                return self._friendly_page(
                    404, "找不到这个页面",
                    f"地址「{path}」无法识别。可能是链接写错了，或这个页面已下线。")
            if (kind == "api" and gid is None and seg[:1] == ["ai"] and len(seg) == 5
                    and seg[1:3] == ["coach", "runs"] and seg[4] == "events"
                    and "text/event-stream" in (self.headers.get("Accept") or "")):
                try:
                    since = int(self._q().get("since") or 0)
                except ValueError:
                    return self._json({"ok": False, "error": "since 必须是整数游标",
                                         "code": "invalid_request", "detail": {}}, 400)
                return self._coach_sse(seg[3], since)
            return self._api_get(gid, seg, self._q())
        except Exception as e:  # noqa: BLE001
            return self._fail(e)

    def _api_get(self, gid, seg, q):
        hub = self.hub
        if gid is None and seg[:1] == ["ai"]:
            return self._studio_api(seg[1:], q)
        if seg == ["lobby"]:
            return self._json(hub.lobby())
        if seg == ["games"]:
            return self._json(hub.games_list())
        if seg[:1] == ["health"]:
            return self._json(hub.health())
        if seg[:1] == ["studies"]:
            return self._json(hub.studies_list())
        if seg[:1] == ["study"]:
            return self._study_get(seg[1:], q)
        if seg and seg[0] in ("state", "matrix", "sgf", "wait", "analyze", "evaluation", "observe", "liberties"):
            return self._game_get(gid, seg, q)
        return self._json({"ok": False, "error": f"未知路径: {'/'.join(seg)}"}, 404)

    def _game_get(self, gid, seg, q):
        svc = self.hub.session(gid)
        if seg[0] in ("observe", "liberties"):
            st = svc.snapshot()
            packet = observe(st) if seg[0] == "observe" else liberties(st, q.get("coords", "").split())
            return self._json(packet)
        if seg[0] == "state":
            self.hub.request_ai_turn(svc)
            if "view" in q:
                return self._json(svc.view(q["view"]))
            since = int(q["since"]) if q.get("since", "").isdigit() else None
            return self._json(svc.snapshot(since=since))
        if seg[0] == "evaluation":
            self.hub.request_evaluation(svc)
            return self._json({"ok": True, "evaluation": svc.summary()["evaluation"],
                               "adjudication": svc.referee_summary()})
        if seg[0] == "matrix":
            st = svc.snapshot()
            fmt = q.get("fmt", "xo")
            if fmt not in ("xo", "num", "abc"):
                fmt = "xo"
            labels = q.get("labels", "1") not in ("0", "false", "no")
            spaced = q.get("spaced", "1") not in ("0", "false", "no")
            return self._text(report.format_matrix(st["board"], st["size"], fmt, labels, spaced))
        if seg[0] == "sgf":
            return self._text(public_sgf(svc.sgf_text()))
        if seg[0] == "wait":
            since = int(q["since"]) if q.get("since", "").isdigit() else None
            turn = q.get("turn") or None
            if turn not in ("b", "w"):
                turn = None
            try:
                timeout = float(q.get("timeout") or 60)
            except ValueError:
                timeout = 60.0
            reason, st = svc.wait(since, turn=turn, timeout=timeout)
            st["wait_reason"] = reason
            return self._json(st)
        if seg[0] == "analyze":
            visits = int(q["visits"]) if q.get("visits", "").isdigit() else None
            timeout = None
            if q.get("timeout", "").replace(".", "", 1).isdigit():
                timeout = float(q["timeout"])
            return self._json(svc.analyze(visits=visits, timeout=timeout, view=q.get("view"),
                                          ownership=q.get("ownership") in ("1", "true", "yes")))
        return self._json({"ok": False, "error": f"未知路径: {'/'.join(seg)}"}, 404)

    def _study_get(self, rest, q):
        hub = self.hub
        if not rest:
            return self._json(hub.studies_list())
        sid = rest[0]
        sub = rest[1] if len(rest) > 1 else "state"
        stu = hub.study(sid)
        if sub == "state":
            return self._json(stu.state())
        if sub == "matrix":
            st = stu.state()
            fmt = q.get("fmt", "xo")
            if fmt not in ("xo", "num", "abc"):
                fmt = "xo"
            return self._text(report.format_matrix(st["board"], st["size"], fmt, True, True))
        if sub == "sgf":
            return self._text(public_sgf(stu.sgf()))
        if sub == "analyze":
            visits = int(q["visits"]) if q.get("visits", "").isdigit() else None
            timeout = None
            if q.get("timeout", "").replace(".", "", 1).isdigit():
                timeout = float(q["timeout"])
            return self._json(stu.analyze(visits=visits, timeout=timeout))
        return self._json({"ok": False, "error": f"未知路径: study/{'/'.join(rest)}"}, 404)

    # ------------------------------------------------ POST
    def do_POST(self):
        self._private_response = False
        self._annotation_response = False
        kind, gid, seg = self._parse()
        if kind == "api" and gid is None and seg[:1] == ["ai"]:
            return self._studio_api(seg[1:], None)
        body = self._body()
        try:
            if kind == "page" or kind == "asset":
                return self._json({"ok": False, "error": "静态页不支持 POST"}, 404)
            if kind != "api":
                return self._json({"ok": False, "error": f"未知路径: {urlparse(self.path).path}"}, 404)
            return self._api_post(gid, seg, body)
        except Exception as e:  # noqa: BLE001
            return self._fail(e)

    def _coach_sse(self, run_id, since=0):
        """§13: 运行事件流。用 seq 当游标, 断线后可以带着 since 重连。"""
        if not self._local_operator():
            return self._json({"ok": False, "error": "请从本机 localhost 打开 AI 工作台"}, 403)
        try:
            studio = self.hub.studio()
            store = studio.coach_api.store
        except Exception:                          # noqa: BLE001
            return self._json({"ok": False, "error": "教练工作区尚未就绪"}, 503)
        if store.run(run_id) is None:
            return self._json({"ok": False, "error": f"运行不存在: {run_id}"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        cursor = int(since or 0)
        deadline = time.monotonic() + 300
        try:
            while time.monotonic() < deadline:
                for event in store.events(run_id, since=cursor, limit=200):
                    cursor = event["seq"]
                    self.wfile.write(
                        f"id: {cursor}\nevent: {event['type']}\n"
                        f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.flush()
                run = store.run(run_id)
                status = (run or {}).get("status")
                if status in ("succeeded", "failed", "partial", "cancelled", "awaiting_review"):
                    self.wfile.write(
                        f"event: done\ndata: {json.dumps({'status': status, 'run_id': run_id}, ensure_ascii=False)}\n\n"
                        .encode("utf-8"))
                    self.wfile.flush()
                    break
                time.sleep(0.35)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _studio_api(self, segments, query):
        if not self._local_operator():
            # On Windows closing a socket with an unread POST can reset it before
            # the client receives the rejection. Drain only small, bounded bodies.
            if query is None:
                try:
                    remaining = int(self.headers.get("Content-Length", 0))
                    if 0 < remaining <= 96_000:
                        self.connection.settimeout(2)
                        self.rfile.read(remaining)
                except (OSError, ValueError):
                    pass
            return self._json({"error": "请从本机 localhost 打开 AI 工作台"}, 403)
        port = self.server.server_address[1]
        host = "[::1]" if ":" in self.server.server_address[0] else "127.0.0.1"
        origin = f"http://{host}:{port}"
        try:
            studio = self.hub.studio()
            if query is not None:
                return self._json(studio.get(segments, query, origin))
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 4_000_000 or self.headers.get_content_type() != "application/json":
                return self._json({"error": "请发送 JSON 请求（最多 4 MB）"}, 400)
            result = studio.post(segments, self._body(), origin)
            code = 200
            if isinstance(result, dict):
                code = int(result.pop("__status", 200) or 200)
            return self._json(result, code)
        except CoachError as exc:
            # 教练接口的错误带机器可读 code, 前端按 code 分支处理。
            return self._json({"ok": False, "error": exc.message, "code": exc.code,
                               "detail": exc.detail}, COACH_ERROR_STATUS.get(exc.code, 400))
        except NotFound as exc:
            return self._json({"ok": False, "error": exc.msg,
                               "code": "resource_missing", "detail": {}}, 404)
        except GameError as exc:
            # 工作台所有错误统一带 code/detail (未知 coach 路由不再缺字段);
            # error 保持原有字段名, 既有客户端不受影响。
            code = "route_not_found" if str(exc) == "未知的工作台请求" else "invalid_request"
            message = "这个地址无法识别，请刷新页面后重试" if code == "route_not_found" \
                else (str(exc) if self._human_error(str(exc)) else "请求参数无效，请检查后重试")
            return self._json({"ok": False, "error": message, "code": code,
                               "detail": {}}, 404 if code == "route_not_found" else 400)
        except ValueError:
            return self._json({"ok": False, "error": "请求参数无效，请检查后重试",
                               "code": "invalid_request", "detail": {}}, 400)
        except Exception:
            return self._json({"error": "工作台无法处理请求，请检查本地服务和数据文件"}, 500)

    def _api_post(self, gid, seg, body):
        hub = self.hub
        if seg[:1] == ["games"]:
            return self._games_post(seg[1:], body)
        if seg[:2] == ["study", "new"]:
            stu = hub.new_study(game_id=body.get("game"), node=body.get("node"),
                                sgf_text=body.get("sgf"), title=body.get("title"))
            return self._json({"ok": True, "sid": stu.id, "state": stu.state()})
        if seg[:1] == ["study"]:
            return self._study_post(seg[1:], body)
        if seg[:1] == ["shutdown"]:
            hub._closing = True
            self._json({"ok": True, "bye": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if seg and seg[0] in ("play", "resign", "undo", "goto", "comment", "new", "load",
                              "info", "delete", "save", "ai"):
            return self._game_post(gid, seg[0], body)
        return self._json({"ok": False, "error": f"未知路径: {'/'.join(seg)}"}, 404)

    def _games_post(self, rest, body):
        hub = self.hub
        action = rest[0] if rest else "create"
        if action == "rollback":
            if (not self._local_operator() or self.headers.get("Sec-Fetch-Site") != "same-origin"
                    or self.headers.get("Sec-Fetch-Mode") != "cors" or body.get("token")):
                return self._json({"ok": False, "error": "比赛撤回仅限本机裁判浏览器；棋手 token 不授予撤回权"}, 403)
            if not isinstance(body.get("id"), str) or not body["id"]:
                raise GameError("裁判撤回必须明确对局 ID")
            session = hub.session(body.get("id"))
            result = rollback(session, body.get("moves"), body.get("if_version"), body.get("reason", ""))
            if not result["ok"]:
                return self._json(result, 409)
            hub.request_judgment(session)
            hub.request_ai_turn(session)
            result["state"] = session.snapshot()
            return self._json(result)
        if action == "annotations":
            if (not self._local_operator() or self.headers.get("Sec-Fetch-Site") != "same-origin"
                    or self.headers.get("Sec-Fetch-Mode") != "cors"):
                return self._json({"ok": False, "error": "完整注释仅限本机裁判/观众浏览器查看；棋手接口不返回注释"}, 403)
            session = hub.study(body["study"]) if body.get("study") else hub.session(body.get("id"))
            with session.lock:
                version = session.rev if body.get("study") else session.version
                if body.get("if_version") is not None and int(body["if_version"]) != version:
                    return self._json({"ok": False, "error": "注释版本已变化，请刷新"}, 409)
                packet = viewer_annotations(session.game, version, include_sgf=body.get("format") == "sgf")
                packet["study_id" if body.get("study") else "game_id"] = session.id
            self._annotation_response = True
            return self._json(packet)
        if action == "invite":
            if not self._local_operator():
                return self._json({"ok": False, "error": "棋手凭证和提示词仅限裁判在本机 http://127.0.0.1:8765 打开"}, 403)
            return self._json(hub.invitation(body.get("id"),
                                            black_environment=body.get("black_environment", "wsl"),
                                            white_environment=body.get("white_environment", "windows")))
        if action == "create":
            s = hub.create_game(
                title=body.get("title") or "",
                size=int(body.get("size", 19)),
                komi=float(body.get("komi", 6.5)),
                handicap=int(body.get("handicap", 0)),
                black=body.get("black") or "",
                white=body.get("white") or "",
                rules=body.get("rules") or "",
                ko_rule=body.get("ko_rule") or None,
                kind=body.get("kind") or "llm", human_color=body.get("human_color", "b"),
                ai_visits=int(body.get("ai_visits", 150)),
                color_assignment=body.get("color_assignment", "fixed"),
                nigiri_guess=body.get("nigiri_guess", "odd"),
                player_a=body.get("player_a") or "", player_b=body.get("player_b") or "")
            hub.request_ai_turn(s)
            return self._json({"ok": True, "game": s.summary(),
                               "default": hub.default_id, "games": hub.games_list()["games"]})
        if action == "open":
            if body.get("path"):
                s = hub.open_path(body["path"], title=body.get("title") or None)
            else:
                text = body.get("text") or ""
                if not str(text).strip():
                    raise GameError("open 需要 path 或 text")
                s = hub.open_text(str(text), title=body.get("title") or None)
            return self._json({"ok": True, "game": s.summary(),
                               "default": hub.default_id, "games": hub.games_list()["games"]})
        if action == "rename":
            s = hub.rename(body.get("id"), body.get("title"))
            return self._json({"ok": True, "game": s.summary(),
                               "default": hub.default_id, "games": hub.games_list()["games"]})
        if action == "archive":
            s = hub.save_to_history(body.get("id"), close=bool(body.get("close")))
            return self._json({"ok": True, "game": s.summary()})
        if action == "remove":
            s = hub.remove(body.get("id"))
            return self._json({"ok": True, "removed": s.id,
                               "default": hub.default_id, "games": hub.games_list()["games"]})
        return self._json({"ok": False, "error": f"未知操作: games/{'/'.join(rest)}"}, 404)

    def _study_post(self, rest, body):
        hub = self.hub
        if not rest:
            return self._json({"ok": False, "error": "缺少研究窗 id"}, 404)
        sid = rest[0]
        sub = rest[1] if len(rest) > 1 else ""
        if sub == "close":
            hub.close_study(sid)
            return self._json({"ok": True, "closed": sid})
        stu = hub.study(sid)
        if sub == "play":
            res = stu.mutate(lambda g: g.play(body.get("coord", body.get("move")),
                                              body.get("color")))
            return self._json({"ok": True, "play": res, "state": stu.state()})
        if sub == "undo":
            stu.mutate(lambda g: g.undo())
            return self._json({"ok": True, "state": stu.state()})
        if sub == "goto":
            if body.get("root"):
                stu.mutate(lambda g: g.goto_root())
            elif body.get("end"):
                stu.mutate(lambda g: g.goto_end())
            elif body.get("first_child"):
                stu.mutate(lambda g: g.goto_first_child())
            else:
                nid = int(body.get("id", -1))
                stu.mutate(lambda g: g.goto(nid))
            return self._json({"ok": True, "state": stu.state()})
        if sub == "comment":
            stu.mutate(lambda g: g.set_comment(body.get("text", "")))
            return self._json({"ok": True, "state": stu.state()})
        return self._json({"ok": False, "error": f"未知操作: study/{'/'.join(rest)}"}, 404)

    def _game_post(self, gid, action, body):
        svc = self.hub.session(gid)
        if action == "play":
            with svc.cond:
                svc.check_external()
                if svc.closed or finished(svc.game):
                    raise GameError("本盘已结束，请在研究窗中复盘或新建对局")
                if svc.kind == "katago":
                    if svc.ai_thinking or svc.game.state_dict()["turn"] != svc.human_color:
                        raise GameError("KataGo 正在思考，请等待它落子")
                    if body.get("color") and _COLOR_ALIAS.get(str(body["color"]).lower()) != ("black" if svc.human_color == "b" else "white"):
                        raise GameError("请使用你在人机对局中选择的颜色")
                deny = svc.check_play_token(body)
                if deny:
                    return self._json({"ok": False, "error": deny}, 403)
                self.hub.request_judgment(svc)
                if svc.referee_status()["blocking"]:
                    return self._json({"ok": False, "error": "裁判正在评估上一手或等待引擎恢复，请重新 wait；未落子"}, 409)
                if svc.kind == "llm" and position_epoch(svc.game) and type(body.get("if_version")) is not int:
                    return self._json({"ok": False, "error": "本盘经裁判撤回，必须重新 observe 并携带新版本 if_version；未落子"}, 409)
                if body.get("if_version") is not None and int(body["if_version"]) != svc.version:
                    return self._json({"ok": False, "error": "局面版本已变化，请重新 observe 后决策；未落子"}, 409)
                coord = body.get("coord", body.get("move"))
                text = body.get("comment")
                if text is not None and (not isinstance(text, str) or (svc.kind == "llm" and len(text) > ANNOTATION_MAX_LENGTH)):
                    raise GameError(f"落子注释须为不超过 {ANNOTATION_MAX_LENGTH} 字的文本")
                def _play(game):
                    result = game.play(coord, body.get("color"))
                    if text is not None:
                        game.set_comment(text)
                    return result
                res = svc.mutate(_play)
            self.hub.request_ai_turn(svc)
            return self._json({"ok": True, "play": res, "state": svc.snapshot()})
        if action == "resign":
            with svc.cond:
                if svc.check_external():
                    svc._bump()
                if svc.closed or finished(svc.game):
                    raise GameError("本盘已结束")
                if svc.kind == "llm" and position_epoch(svc.game) and type(body.get("if_version")) is not int:
                    return self._json({"ok": False, "error": "本盘经裁判撤回，认负须携带新版本 if_version；未执行"}, 409)
                if body.get("if_version") is not None and int(body["if_version"]) != svc.version:
                    return self._json({"ok": False, "error": "盘面版本已变化；未执行认负"}, 409)
                color = str(body.get("color") or "").lower()
                if color not in ("b", "w"):
                    raise GameError("认负必须明确本方棋色 b / w")
                deny = svc.check_play_token(body, require_turn=False)
                if deny:
                    return self._json({"ok": False, "error": deny}, 403)
                result = "W+R" if color == "b" else "B+R"
                svc.mutate(lambda g: g.set_info(RE=result))
            self.hub.save_to_history(svc.id, close=True)
            return self._json({"ok": True, "result": result, "state": svc.snapshot()})
        if action == "ai":
            self.hub.request_ai_turn(svc)
            return self._json({"ok": True, "state": svc.snapshot()})
        if svc.kind == "llm" and action in ("undo", "goto", "delete"):
            return self._json({"ok": False, "error": "LLM 比赛请使用本机裁判撤回入口；回看使用只读 view，棋手不可改动手顺"}, 403)
        if svc.kind == "katago" and svc.ai_thinking and action in ("undo", "goto", "new", "load", "info", "delete"):
            raise GameError("KataGo 正在思考，请等本手结束后再操作")
        if action == "undo":
            svc.mutate(lambda g: g.undo())
            return self._json({"ok": True, "state": svc.snapshot()})
        if action == "goto":
            if body.get("root"):
                svc.mutate(lambda g: g.goto_root())
            elif body.get("end"):
                svc.mutate(lambda g: g.goto_end())
            elif body.get("first_child"):
                svc.mutate(lambda g: g.goto_first_child())
            else:
                nid = int(body.get("id", -1))
                svc.mutate(lambda g: g.goto(nid))
            return self._json({"ok": True, "state": svc.snapshot()})
        if action == "comment":
            if svc.kind == "llm" and (svc.closed or finished(svc.game)):
                raise GameError("本盘已结束，不再接受棋手写入")
            text = body.get("text", "")
            svc.mutate(lambda g: g.set_comment(text))
            return self._json({"ok": True, "state": svc.snapshot()})
        if action == "new":
            svc.backup("before-new")
            def _new(g):
                g.new_game(size=int(body.get("size", 19)),
                           komi=float(body.get("komi", 6.5)),
                           handicap=int(body.get("handicap", 0)),
                           black=body.get("black") or "",
                           white=body.get("white") or "",
                           rules=body.get("rules") or "",
                           ko_rule=body.get("ko_rule") or None)
            svc.mutate(_new)
            return self._json({"ok": True, "state": svc.snapshot()})
        if action == "load":
            svc.backup("before-load")
            if body.get("path"):
                text = read_text(local_path(body["path"]))
            else:
                text = body.get("text", "")
            svc.mutate(lambda g: g.load_sgf(text))
            return self._json({"ok": True, "state": svc.snapshot()})
        if action == "info":
            keys = {k: v for k, v in body.items() if k.isalpha()}
            svc.mutate(lambda g: g.set_info(**keys))
            return self._json({"ok": True, "state": svc.snapshot()})
        if action == "delete":
            svc.backup("before-delete")
            nid = int(body.get("id", -1))
            svc.mutate(lambda g: g.delete_node(nid))
            return self._json({"ok": True, "state": svc.snapshot()})
        if action == "save":
            svc.mutate(lambda g: None)
            self.hub.save_to_history(svc.id)
            return self._json({"ok": True, "file": str(svc.file), "state": svc.snapshot()})
        return self._json({"ok": False, "error": f"未知操作: {action}"}, 404)

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain")


def _lan_ip():
    """取局域网 IP (连外网 socket 不会真的发包, 仅用于选路由)。失败返回 None。"""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return None


class _Httpd(ThreadingHTTPServer):
    """本地服务端。

    Windows 上必须禁用 SO_REUSEADDR: 其语义允许第二个进程"抢占"同一端口,
    会导致两个实例静默双绑同一端口 (而不是报占用走 +1 自增), 极其危险;
    POSIX 下 SO_REUSEADDR 只影响 TIME_WAIT 复用, 保持开启。
    """

    allow_reuse_address = (os.name != "nt")
    daemon_threads = True

    def server_close(self):
        super().server_close()
        # 服务关停时释放教练工作区连接 (含任务轮询线程): 否则长连接线程占着
        # SQLite 文件, Windows 上临时目录删不掉、进程重启也可能撞文件占用。
        hub = getattr(getattr(self, "RequestHandlerClass", None), "hub", None)
        studio = getattr(hub, "_studio", None) if hub is not None else None
        coach_api = vars(studio).get("_coach_api") if studio is not None else None
        if coach_api is not None:
            try:
                coach_api.close()
            except Exception:                    # noqa: BLE001 - 关停路径不抛
                pass

    def server_bind(self):
        if os.name == "nt":
            import socket
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


@contextmanager
def board_httpd(file, project_root, host="127.0.0.1", port=8765,
                state_file=True, engine=None, web_root=None):
    """Own one workspace listener and its engine for either application entry point."""
    class WorkspaceHandler(Handler):
        pass

    try:
        httpd = _Httpd((host, port), WorkspaceHandler)
    except OSError as exc:
        if engine:
            engine.close()
        raise SystemExit(f"端口 {port} 无法监听: {exc}；不会改用其他端口") from exc
    hub = None
    rt_path = Path(project_root) / RUNTIME_DIR / "server.json"
    registered = False
    try:
        hub = Hub(project_root, engine=engine, state_file=state_file, default_file=file)
        WorkspaceHandler.hub = hub
        WorkspaceHandler.web_root = Path(web_root) if web_root else Path(project_root) / "web"
        used = httpd.server_port
        url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{used}"
        default = hub.session()
        write_text_atomic(rt_path, json.dumps({
            "pid": os.getpid(), "port": used, "url": url,
            "file": str(default.file), "default": default.id,
            "games": len(hub.games), "started": hub.started,
        }, ensure_ascii=False, indent=2) + "\n")
        registered = True
        yield httpd, hub, url
    finally:
        if hub:
            hub._closing = True
        httpd.server_close()
        if registered:
            try:
                cur = json.loads(rt_path.read_text(encoding="utf-8"))
                if cur.get("pid") == os.getpid() and cur.get("port") == httpd.server_port:
                    rt_path.unlink()
            except (OSError, ValueError, AttributeError):
                pass
        if engine:
            engine.close()


def run_server(file, project_root, host="127.0.0.1", port=8765, open_browser=False,
               state_file=True, engine=None):
    # Bind the requested port before touching the workspace files.
    with board_httpd(file, project_root, host, port, state_file, engine) as (httpd, hub, url):
        default = hub.session()
        print(f"[LLM棋盘] 服务已启动: {url}")
        if host in ("0.0.0.0", "::"):
            lan = _lan_ip()
            if lan:
                print(f"[LLM棋盘] 局域网访问: http://{lan}:{httpd.server_port}  (远端 CLI 用 --server 指定该地址)")
        print(f"[LLM棋盘] 对局 {len(hub.games)} 盘 (默认 {default.id}: {default.title})")
        for s in hub.games.values():
            print(f"[LLM棋盘]   - /g/{s.id}/  {s.title}  {s.file}")
        if hub.engine:
            print(f"[LLM棋盘] KataGo: {hub.engine.describe()}")
        print("[LLM棋盘] Ctrl+C 停止 (后台模式用 python serve.py --stop)")
        if open_browser:
            threading.Timer(0.8, webbrowser.open, args=(url,)).start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
    print("[LLM棋盘] 已停止")
