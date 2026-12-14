"""面向 LLM / agent 的命令行接口。

在线模式: 自动发现本地服务 (读 .llmboard/server.json, 否则默认 127.0.0.1:8765)
离线模式: 仅显式 --offline 时直接读写 SGF；连接失败不再自动转为文件写入。

典型 LLM 对弈循环 (LLM 执白):
    python board.py wait --turn w --timeout 900    # 等黑棋落子 (超时退出码 3)
    python board.py observe                        # 统一读盘: 盘面 / 轮次 / 版本，不含注释
    python board.py shot                           # 棋盘截图 → shots/latest.png (看图下棋)
    python board.py matrix --plain                 # 读 19x19 矩阵 (文本派)
    python board.py move R10                       # 落子 (必须与决策分开执行!)
    python board.py move R10 --comment "巩固右边"   # 可选的观众注释，双方棋手不可见
"""

import argparse
import json
import os
import re
import socket
import struct
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlencode

from . import report
from .coach_store import CoachError, CoachStore
from .game import Game, GameError, vertex_to_human
from .katago import KataGoEngine, query_from_game
from .util import local_path, now_str, read_text, tokens_path, write_text_atomic
from .invitations import issue_tokens
from .observation import liberties, observe
from .annotations import player_packet

ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIR = ".llmboard"
DEFAULT_PORT = 8765


# ============================================================ HTTP 客户端

def _http_json(url, params=None, data=None, timeout=30.0):
    if params:
        url = url + "?" + urlencode(params)
    body = None
    headers = {}
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _http_text(url, timeout=15.0):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as r:
        return r.read().decode("utf-8")


def _health(url, timeout=2.5):
    # 注意: 超时太短 (如 0.8s) 会在服务偶发繁忙时误判不可达,
    # 导致命令静默回退离线模式 (直接读写 SGF), 破坏"服务为唯一写者"的假设。
    try:
        return _http_json(url.rstrip("/") + "/api/health", timeout=timeout)
    except Exception:
        return None


class OnlineApi:
    mode = "online"

    def __init__(self, url, game=None):
        self.url = url.rstrip("/")
        self.game = game or None
        # 默认对局走根路径 (向后兼容); 指定对局走 /g/<id>/
        self.base = self.url + ("/g/" + quote(str(self.game), safe="") if self.game else "")

    def for_game(self, game):
        return OnlineApi(self.url, game)

    def state(self, since=None):
        params = {"since": since} if since is not None else None
        return _http_json(self.base + "/api/state", params)

    def play(self, coord, color=None, token=None, if_version=None, comment=None):
        return _http_json(self.base + "/api/play",
                          data={"coord": coord, "color": color, "token": token,
                                "if_version": if_version, "comment": comment})

    def observe(self):
        return _http_json(self.base + "/api/observe")

    def liberties(self, coords=()):
        return _http_json(self.base + "/api/liberties", {"coords": " ".join(coords)})

    def resign(self, color, token, if_version=None):
        return _http_json(self.base + "/api/resign", data={"color": color, "token": token, "if_version": if_version})

    def undo(self):
        return _http_json(self.base + "/api/undo", data={})

    def goto(self, target):
        if target in ("root", "end", "next"):
            key = {"root": "root", "end": "end", "next": "first_child"}[target]
            return _http_json(self.base + "/api/goto", data={key: True})
        return _http_json(self.base + "/api/goto", data={"id": int(target)})

    def comment(self, text):
        return _http_json(self.base + "/api/comment", data={"text": text})

    def new(self, **kw):
        return _http_json(self.base + "/api/new", data=kw)

    def load_text(self, text):
        return _http_json(self.base + "/api/load", data={"text": text})

    def save(self):
        return _http_json(self.base + "/api/save", data={})

    def sgf(self):
        return _http_text(self.base + "/api/sgf")

    def analyze(self, visits=None, timeout=None):
        params = {}
        if visits:
            params["visits"] = int(visits)
        if timeout:
            params["timeout"] = float(timeout)
        wait = (float(timeout) if timeout else 300.0) + 30.0
        return _http_json(self.base + "/api/analyze", params, timeout=wait)

    def wait(self, since, turn, timeout):
        params = {"timeout": float(timeout)}
        if since is not None:
            params["since"] = since
        if turn:
            params["turn"] = turn
        return _http_json(self.base + "/api/wait", params, timeout=float(timeout) + 30.0)

    # -- 多盘管理 (始终打到 Hub 根路径, 不带 /g/<id> 前缀) --
    def games_list(self):
        return _http_json(self.url + "/api/games")

    def games_create(self, **kw):
        return _http_json(self.url + "/api/games", data=kw)

    def games_open(self, **kw):
        return _http_json(self.url + "/api/games/open", data=kw)

    def games_rename(self, **kw):
        return _http_json(self.url + "/api/games/rename", data=kw)

    def games_remove(self, gid):
        return _http_json(self.url + "/api/games/remove", data={"id": gid})


class OfflineApi:
    mode = "offline"
    game = None

    def __init__(self, file, root):
        self.file = Path(file)
        self.root = Path(root)
        self.game = None
        self._engine = None

    def _cursor_path(self):
        return self.root / RUNTIME_DIR / "offline_cursor.json"

    def _load_cursor(self):
        """读上一条离线命令留下的光标 (按走法序列恢复当前位置)。"""
        try:
            data = json.loads(read_text(self._cursor_path()))
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(data, dict) or data.get("file") != str(self.file):
            return None
        path = data.get("path")
        return [tuple(x) for x in path] if isinstance(path, list) else None

    def _save_cursor(self):
        try:
            moves = [[m["color"], m["coord"]] for m in self.game.state_dict()["path"]]
            write_text_atomic(self._cursor_path(),
                              json.dumps({"file": str(self.file), "path": moves},
                                         ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass

    def _load(self):
        if self.game is None:
            if self.file.exists():
                try:
                    self.game = Game.from_sgf(read_text(self.file))
                except Exception as e:  # noqa: BLE001
                    print(f"[警告] 无法解析 {self.file}: {e}; 使用空盘", file=sys.stderr)
                    self.game = Game()
            else:
                self.game = Game()
            cursor = self._load_cursor()
            if cursor is None:
                self.game.goto_end()  # 无光标: 现状 = 主分支末手
            else:
                cur = self.game.root  # 有光标: 恢复上次位置 (undo/分支工作流的关键)
                for color, coord in cursor:
                    nxt = None
                    for ch in cur.children:
                        mv = self.game._move_of(ch)
                        if not mv:
                            continue
                        mc, mxy = mv
                        if mc == color and vertex_to_human(mxy, self.game.size) == coord:
                            nxt = ch
                            break
                    if nxt is None:
                        break
                    cur = nxt
                self.game.current = cur
        return self.game

    def _save(self):
        write_text_atomic(self.file, self.game.to_sgf())
        st = self.game.state_dict()
        write_text_atomic(self.file.with_name(self.file.stem + ".state.txt"),
                          report.format_state(st, file=str(self.file), updated=now_str()) + "\n")

    def _state(self):
        st = self._load().state_dict()
        st.update({"ok": True, "version": None, "file": str(self.file), "updated": now_str()})
        return st

    def state(self, since=None):
        return self._state()

    def play(self, coord, color=None, token=None):
        # 离线模式 = 本机直改 SGF 的单人写入口, 凭证锁只护在线 API, 此处忽略 token
        res = self._load().play(coord, color)
        self._save()
        self._save_cursor()
        return {"ok": True, "play": res, "state": self._state()}

    def undo(self):
        self._load().undo()
        self._save()
        self._save_cursor()
        return {"ok": True, "state": self._state()}

    def goto(self, target):
        g = self._load()
        if target == "root":
            g.goto_root()
        elif target == "end":
            g.goto_end()
        elif target == "next":
            g.goto_first_child()
        else:
            g.goto(int(target))
        self._save_cursor()
        return {"ok": True, "state": self._state()}

    def comment(self, text):
        self._load().set_comment(text)
        self._save()
        return {"ok": True, "state": self._state()}

    def new(self, **kw):
        self._load().new_game(
            size=int(kw.get("size", 19)), komi=float(kw.get("komi", 6.5)),
            handicap=int(kw.get("handicap", 0)),
            black=kw.get("black") or "", white=kw.get("white") or "",
            rules=kw.get("rules") or "", ko_rule=kw.get("ko_rule") or None)
        self._save()
        self._save_cursor()
        return {"ok": True, "state": self._state()}

    def load_text(self, text):
        g = self._load()
        g.load_sgf(text)
        g.goto_end()
        self._save()
        self._save_cursor()
        return {"ok": True, "state": self._state()}

    def save(self):
        self._load()
        self._save()
        return {"ok": True, "file": str(self.file), "state": self._state()}

    def sgf(self):
        return self._load().to_sgf()

    def analyze(self, visits=None, timeout=None):
        if self._engine is None:
            self._engine = KataGoEngine(self.root)
        if not self._engine.enabled:
            return {"ok": False, "error": "KataGo 未启用 (见 llmboard.json / README)"}
        kw = query_from_game(self._load(), visits=visits, timeout=timeout)
        res = self._engine.analyze(**kw)
        self._engine.close()
        return res

    def wait(self, since, turn, timeout):
        timeout = float(timeout)
        st = self._state()
        if turn and st["turn"] == turn:
            return dict(st, wait_reason="turn")
        base = self._mtime()
        t0 = time.time()
        while time.time() - t0 < timeout:
            time.sleep(1.2)
            mt = self._mtime()
            if mt is not None and mt != base:
                base = mt
                self.game = None
                g = self._load()   # 文件被外部改写: 光标推进到主分支末手
                g.goto_end()
                self._save_cursor()
                st = self._state()
                if not turn:
                    return dict(st, wait_reason="changed")
                if st["turn"] == turn:
                    return dict(st, wait_reason="turn")
        return dict(self._state(), wait_reason="timeout")

    def _mtime(self):
        try:
            return self.file.stat().st_mtime_ns
        except OSError:
            return None


# ============================================================ 上下文解析

def _wsl_host():
    """WSL NAT default gateway is the Windows host, not WSL's loopback."""
    try:
        if "microsoft" not in Path("/proc/sys/kernel/osrelease").read_text().lower():
            return None
        for line in Path("/proc/net/route").read_text().splitlines()[1:]:
            fields = line.split()
            if fields[1] == "00000000" and int(fields[3], 16) & 2:
                return socket.inet_ntoa(struct.pack("<I", int(fields[2], 16)))
    except (OSError, ValueError, IndexError):
        pass
    return None

class _Context:
    def __init__(self, args):
        game = getattr(args, "game", None) or os.environ.get("LLMBOARD_GAME") or ""
        game = str(game).strip() or None
        if game and args.offline:
            print("[错误] --game / LLMBOARD_GAME 只用于在线多盘模式；"
                  "离线编辑请直接用 --file 指定棋谱。", file=sys.stderr)
            raise SystemExit(1)
        if game and args.file:
            print("[错误] 同时指定 --game 与 --file 有歧义: 请只用其一。", file=sys.stderr)
            raise SystemExit(1)
        if game and not re.fullmatch(r"[A-Za-z0-9_.-]{1,48}", game):
            print(f"[错误] 对局 id 不合法: {game!r}", file=sys.stderr)
            raise SystemExit(1)

        url = None
        server_file = None
        if not args.offline:
            explicit = args.server or os.environ.get("LLMBOARD_SERVER")
            candidates = [explicit.rstrip("/")] if explicit else [f"http://127.0.0.1:{args.port}"]
            host = _wsl_host() if not explicit else None
            if host:
                candidates.append(f"http://{host}:{args.port}")
            for candidate in candidates:
                h = _health(candidate)
                if h and h.get("ok") and h.get("file"):
                    url, server_file = candidate, h["file"]
                    break
            if url is None:
                print(f"[错误] 无法连接在线服务: {', '.join(candidates)}。请启动 python serve.py；"
                      "独立离线编辑须显式加 --offline。未写入棋谱。", file=sys.stderr)
                raise SystemExit(1)

        # 文件解析
        if args.file:
            file = local_path(args.file).resolve()
        elif server_file:
            file = local_path(server_file)
        else:
            file = ROOT / "games" / "game.sgf"

        # A mismatch is an error, never an implicit second writer.
        if url and args.file and server_file \
                and file.resolve() != local_path(server_file).resolve():
            print("[错误] --file 与在线服务的棋谱不同；独立编辑请显式使用 --offline。", file=sys.stderr)
            raise SystemExit(1)

        self.url = url
        self.online = url is not None
        self.file = file
        self.game = game
        self.api = OnlineApi(url, game) if self.online else OfflineApi(file, ROOT)
        if not self.online:
            print(f"[模式] 离线 (直接读写 {file}; 启动 GUI 服务: python serve.py)", file=sys.stderr)
        elif game:
            print(f"[对局] {game}", file=sys.stderr)


# ============================================================ 输出辅助

def _summary(st):
    last = st.get("last_move")
    last_txt = f"{report.CN.get(last['color'], '?')} {last['coord']}" if last else "-"
    caps = st.get("captures") or {}
    return (f"[状态] 第 {st.get('move_number')} 手 | 轮到 {report.CN.get(st.get('turn'), '?')}棋 | "
            f"最后: {last_txt} | 提子 黑{caps.get('black', 0)}/白{caps.get('white', 0)} | "
            f"劫: {st.get('ko') or '无'}")


def _print_state(st, args, header=None):
    st = player_packet(st)
    if header:
        print(header)
    if getattr(args, "quiet", False):
        print(_summary(st))
        return
    print(report.format_state(st, file=st.get("file"), version=st.get("version")))


# ============================================================ 各命令

def cmd_state(args, api):
    st = player_packet(api.state())
    if getattr(args, "json", False):
        print(json.dumps(st, ensure_ascii=False, indent=2))
    else:
        print(report.format_state(st, file=st.get("file"), version=st.get("version")))
    return 0


def cmd_matrix(args, api):
    st = api.state()
    print(report.format_matrix(st["board"], st["size"],
                               fmt="num" if args.num else "xo",
                               labels=not args.plain, spaced=not args.compact))
    return 0


def cmd_move(args, api):
    extra = {}
    if getattr(args, "if_version", None) is not None:
        extra["if_version"] = args.if_version
    if getattr(args, "comment", None) is not None:
        extra["comment"] = args.comment
    if extra and api.mode != "online":
        raise GameError("版本校验和落子注释请使用在线服务")
    res = api.play(getattr(args, "coord", None), getattr(args, "color", None),
                   getattr(args, "token", None), **extra)
    st = player_packet(res["state"])
    print(report.format_move_result(res["play"], st))
    if getattr(args, "full", False):
        print(report.format_state(st, file=st.get("file"), version=st.get("version")))
    elif not args.quiet:
        print(report.format_matrix(st["board"], st["size"]))
    return 0


def cmd_tokens(args, api):
    """对局凭证锁管理 (本机文件操作; 远程对局请在服务所在机器上执行)。"""
    game = getattr(args, "game", None) or os.environ.get("LLMBOARD_GAME") or ""
    game = str(game).strip() or None
    if game and not re.fullmatch(r"[A-Za-z0-9_.-]{1,48}", game):
        print(f"[错误] 对局 id 不合法: {game!r}", file=sys.stderr)
        return 1
    p = tokens_path(ROOT, game)
    label = f"对局 {game}" if game else "默认对局"
    where = f" --game {game}" if game else ""
    if args.disable:
        if p.exists():
            p.unlink()
            print(f"[LLM棋盘] {label} 凭证文件已删除 ({p.name})；LLM 直播仍会拒绝无凭证落子")
        else:
            print(f"[LLM棋盘] {label} 没有凭证文件；LLM 直播须先生成有效凭证")
        return 0
    if args.generate:
        data = issue_tokens(p, game or "main")
        print(f"[LLM棋盘] {label} 凭证锁已启用 ({p.name}): 落子必须携带对应颜色凭证")
        print(f"  黑方凭证: {data['black']}   → 填入黑方开局提示词的凭证栏")
        print(f"  白方凭证: {data['white']}   → 填入白方开局提示词的凭证栏")
        if game:
            print(f"  该盘所有命令需加: --game {game}  (或 export LLMBOARD_GAME={game})")
            print(f"  查看/轮换: python board.py tokens{where} --show / --generate")
        print("  提示: 凭证文件每次落子时读取，无需重启；重新生成会使旧凭证失效")
        return 0
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and data.get("black") and data.get("white"):
            print(f"[LLM棋盘] {label} 凭证锁: 已启用 (落子必须携带 --token, 且仅在自己回合)")
            print(f"  生成时间: {data.get('generated', '?')}")
            if args.show:
                print(f"  黑方凭证: {data['black']}")
                print(f"  白方凭证: {data['white']}")
            else:
                print("  (查看凭证值: --show; 棋手不得读取对方凭证)")
            return 0
    print(f"[LLM棋盘] {label} 没有有效凭证文件 (LLM 直播仍须凭证；普通打谱盘可不启用)")
    print(f"  启用: python board.py tokens{where} --generate   (生成并启用)")
    return 0


def cmd_pass(args, api):
    args.coord = None
    return cmd_move(args, api)


def _fmt_game_row(g, default):
    mark = "*" if g.get("id") == default else " "
    state = "已结束" if g.get("game_over") else \
        f"第{g.get('move_number', 0)}手 轮{report.CN.get(g.get('turn'), '?')}"
    last = g.get("last_move")
    last_txt = f"{report.CN.get(last['color'], '?')} {last['coord']}" if last else "-"
    lock = "凭证锁" if g.get("tokens") else "无锁"
    players = f"{g.get('black') or '?'} vs {g.get('white') or '?'}"
    return (f" {mark} {g.get('id', ''):<10} {g.get('title', ''):<26.26} {state:<12} "
            f"最后 {last_txt:<6} {lock:<4} {players:<24} {g.get('file', '')}")


def cmd_games(args, api):
    """多盘管理: 列表 / 新建 / 打开 / 改名 / 移除 (需要在线服务)。"""
    if api.mode != "online":
        print("[错误] 多盘管理只支持在线模式 (先启动 python serve.py)", file=sys.stderr)
        return 1
    action = getattr(args, "action", None) or "list"
    if action == "list":
        res = api.games_list()
        games, default = res.get("games") or [], res.get("default")
        print(f"=== 对局列表 (共 {len(games)} 盘, 默认: {default}) ===")
        print(f"   {'ID':<10} {'标题':<26} {'进度':<12} {'最后':<10} {'锁':<4} {'对局者':<24} 文件")
        for g in games:
            print(_fmt_game_row(g, default))
        print()
        print("新建: python board.py games create --title \"A vs B\" --black A --white B")
        print("指定某盘: 任意命令加 --game <id> (或 export LLMBOARD_GAME=<id>)")
        print(f"该盘 GUI: {api.url}/g/<id>/")
        return 0
    if action == "create":
        res = api.games_create(
            title=args.title or "", black=args.black or "", white=args.white or "",
            komi=args.komi, size=args.size, handicap=args.handicap,
            rules=args.rules or "", ko_rule=args.ko_rule or None)
        g = res["game"]
        print(f"[新对局] id={g['id']}  标题={g['title']}")
        print(f"  文件: {g['file']}")
        print(f"  GUI : {api.url}/g/{g['id']}/")
        print(f"  所有命令加: --game {g['id']}  (或 export LLMBOARD_GAME={g['id']})")
        if g.get("tokens"):
            print(f"  黑白凭证已自动生成。裁判查看: python board.py tokens --game {g['id']} --show")
            print("  打开该盘 GUI 的「棋手接入」可分别复制完整提示词；不要重复生成凭证。")
        else:
            print(f"  凭证锁: python board.py tokens --game {g['id']} --generate")
        return 0
    if action == "open":
        res = api.games_open(path=args.path, title=args.title or None)
        g = res["game"]
        print(f"[已登记] id={g['id']}  标题={g['title']}")
        print(f"  文件: {g['file']}")
        print(f"  GUI : {api.url}/g/{g['id']}/")
        return 0
    if action == "rename":
        res = api.games_rename(id=args.gid, title=args.title)
        print(f"[已改名] {res['game']['id']} → {res['game']['title']}")
        return 0
    if action == "remove":
        res = api.games_remove(args.gid)
        print(f"[已移出列表] {res.get('removed')} (棋谱文件保留在磁盘; 当前默认盘: {res.get('default')})")
        return 0
    print(f"[错误] 未知操作: {action}", file=sys.stderr)
    return 1


def cmd_undo(args, api):
    res = api.undo()
    st = res["state"]
    print(f"[回退] 现在位于第 {st['move_number']} 手, 轮到 {report.CN.get(st['turn'], '?')}棋")
    if not args.quiet:
        print(report.format_matrix(st["board"], st["size"]))
    return 0


def cmd_goto(args, api):
    res = api.goto(args.id)
    st = res["state"]
    print(f"[跳转] 现在位于第 {st['move_number']} 手, 轮到 {report.CN.get(st['turn'], '?')}棋 (节点 #{st['current_node_id']})")
    if not args.quiet:
        print(report.format_matrix(st["board"], st["size"]))
    return 0


def cmd_comment(args, api):
    text = " ".join(args.text)
    res = api.comment(text)
    st = res["state"]
    print(f"[注释] 已写入当前节点 (#{st['current_node_id']}, 第 {st['move_number']} 手), {len(text)} 字")
    return 0


def cmd_wait(args, api):
    st0 = api.state()
    if st0.get("game_over"):
        print("[终局] 本盘已结束，请停止落子")
        print(_summary(st0))
        return 0
    if args.turn and st0["turn"] == args.turn and st0.get("can_play", True):
        print(f"[立即] 已轮到 {report.CN.get(args.turn)}棋, 无需等待")
        print(_summary(st0))
        return 0
    since = st0.get("version") if args.since is None else args.since
    st = api.wait(since, args.turn, args.timeout)
    reason = st.get("wait_reason")
    if reason == "timeout":
        print(f"[超时] {args.timeout:.0f}s 内局面未发生变化", file=sys.stderr)
        print(_summary(st))
        return 3
    last = st.get("last_move")
    tip = f"最后一步: {report.CN.get(last['color'], '?')} {last['coord']}" if last else "局面已变化"
    _print_state(st, args, header=f"[新动态/{reason}] {tip}")
    return 0


def cmd_new(args, api):
    res = api.new(size=args.size, komi=args.komi, handicap=args.handicap,
                  black=args.black, white=args.white, rules=args.rules,
                  ko_rule=args.ko_rule)
    st = res["state"]
    ko_txt = report.KO_CN.get(st.get("ko_rule"), st.get("ko_rule") or "?")
    _print_state(st, args, header=f"[新对局] {args.size} 路 · 贴目 {args.komi} · 让子 {args.handicap} · 劫规则 {ko_txt}")
    return 0


def cmd_load(args, api):
    path = Path(args.path).resolve()
    if not path.exists():
        print(f"[错误] 文件不存在: {path}", file=sys.stderr)
        return 1
    res = api.load_text(read_text(path))
    st = res["state"]
    _print_state(st, args, header=f"[装载] {path} → 共 {st['move_number']} 手")
    return 0


def cmd_save(args, api):
    if args.path:
        out = Path(args.path).resolve()
        write_text_atomic(out, api.sgf())
        print(f"[另存] 已写入 {out}")
        return 0
    res = api.save()
    print(f"[保存] {res['file']}")
    return 0


def cmd_analyze(args, api):
    res = api.analyze(visits=args.visits, timeout=args.timeout)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(report.format_analyze(res, top=args.top))
    return 0 if res.get("ok") else 1


def cmd_tree(args, api):
    st = player_packet(api.state())
    print(report.format_tree(st))
    return 0


def cmd_intel(args, api):
    """纯盘面简报；不向棋手返回任何一方的注释。"""
    st = api.state()
    last = st.get("last_move")
    caps = st.get("captures") or {}
    info = st.get("game_info") or {}
    print(f"=== 战况 · 第 {st.get('move_number')} 手 | 轮到 {report.CN.get(st.get('turn'), '?')}棋 ===")
    if last:
        print(f"上一手: {report.CN.get(last['color'], '?')}棋 {last['coord']}")
    else:
        print("上一手: 空盘, 你执先")
    print(f"对局者: {report.CN.get('b')} {info.get('PB') or '?'}  vs  "
          f"{report.CN.get('w')} {info.get('PW') or '?'}")
    print(f"提子: 黑 {caps.get('black', 0)} / 白 {caps.get('white', 0)} | "
          f"劫: {st.get('ko') or '无'}")
    print()
    print("[注释] 仅供观众/裁判查看，双方棋手的读盘不包含注释。")
    print()
    if st.get("game_over"):
        print("[终局] " + (info.get("RE") or "已停棋，等待裁判确认结果") + "；不得继续写入")
    elif not st.get("can_play", True):
        print("[暂停] 裁判正在评估上一手或等待恢复，请重新 wait")
    else:
        print("[读盘] 推荐 observe 获取同一版本的带坐标盘面；按需用 liberties 数现有棋块的气")
    return 0


def cmd_observe(args, api):
    packet = api.observe() if api.mode == "online" else observe(api.state())
    print(json.dumps(packet, ensure_ascii=False, separators=(",", ":")))
    return 0


def cmd_liberties(args, api):
    packet = api.liberties(args.coords) if api.mode == "online" else liberties(api.state(), args.coords)
    print(json.dumps(packet, ensure_ascii=False, separators=(",", ":")))
    return 0


def cmd_resign(args, api):
    if api.mode != "online":
        raise GameError("正式认负请接入在线服务")
    result = api.resign(args.color, args.token, getattr(args, "if_version", None))
    print("[终局] 已认负，结果 " + result["result"])
    return 0


def cmd_shot(args, api):
    """棋盘截图 → shots/latest.png (无 Pillow 时自动降级 SVG)。"""
    from . import shot as shot_mod
    st = api.state()
    out = args.out
    if not out and getattr(api, "game", None):
        # 多盘并行时每盘独立文件名, 避免截图互相覆盖
        out = str(ROOT / "shots" / f"{api.game}-latest.png")
    path = shot_mod.render(st, ROOT, out=out, keep=args.keep,
                           force_svg=args.svg)
    n = st.get("move_number", 0)
    print(f"[截图] 第 {n} 手 → {path}")
    print("[提示] 多模态模型可直接读取该图片文件查看局面; 文本派用 matrix --plain")
    return 0


def cmd_json(args, api):
    print(json.dumps(player_packet(api.state()), ensure_ascii=False, indent=2))
    return 0


def cmd_status(args, api):
    where = api.url if api.mode == "online" else api.file
    print(f"模式    : {'在线' if api.mode == 'online' else '离线'} ({where})")
    st = api.state()
    game_ref = st.get("game") or {}
    if getattr(api, "game", None):
        title = game_ref.get("title") or ""
        print(f"对局    : {api.game}" + (f" ({title})" if title else ""))
    elif game_ref.get("id"):
        print(f"对局    : {game_ref.get('id')} (默认盘)" + (f" · {game_ref['title']}" if game_ref.get("title") else ""))
    print(f"棋谱文件: {st.get('file')}")
    print(_summary(st))
    kat = st.get("katago") or {}
    if not kat:
        kat = KataGoEngine(ROOT).describe()
    print(f"KataGo  : enabled={kat.get('enabled')} model={kat.get('model')} "
          f"running={kat.get('running', False)}")
    return 0


# ============================================================ 教练外部任务 (coach)

def _coach_url(args):
    explicit = getattr(args, "server", None) or os.environ.get("LLMBOARD_SERVER")
    candidates = [explicit.rstrip("/")] if explicit else \
        [f"http://127.0.0.1:{getattr(args, 'port', None) or DEFAULT_PORT}"]
    if not explicit:
        host = _wsl_host()
        if host:
            candidates.append(f"http://{host}:{getattr(args, 'port', None) or DEFAULT_PORT}")
    for candidate in candidates:
        health = _health(candidate)
        if health and health.get("ok"):
            return candidate
    return None


def _coach_print(payload, as_json, lines=None):
    if as_json or lines is None:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("\n".join(lines))


def _load_json_file(path):
    try:
        return json.loads(read_text(Path(path)))
    except FileNotFoundError:
        raise GameError(f"文件不存在: {path}") from None
    except (ValueError, OSError) as exc:
        raise GameError(f"JSON 读取失败: {path} ({exc})") from exc


def _bundle_from_dict(data):
    """draft.json -> CourseBundle; 接受 {bundle:{...}} 或平铺的课程包字典。"""
    from .course_store import CourseBundle
    data = data if isinstance(data, dict) else {}
    body = data.get("bundle") or data.get("draft") or data
    manifest = dict(body.get("manifest") or {})
    course_id = str(body.get("course_id") or manifest.get("course_id") or "").strip()
    if not course_id:
        raise GameError("草稿缺少 course_id")
    version = int(body.get("version") or manifest.get("version") or 1)
    return CourseBundle(course_id, version, manifest=manifest,
                        deck=body.get("deck") or {}, teacher=body.get("teacher") or {},
                        materials=body.get("materials") or {})


def _task_line(task):
    return (f"{task.get('task_id')} [{task.get('status')}] {task.get('kind')} "
            f"lease={task.get('lease_owner') or '-'} rev={task.get('revision')} "
            f"{task.get('title') or ''}").strip()


def cmd_coach(args, root=None):
    """教练外部 Harness 子命令 (§14): 在线走 HTTP, --offline 直连 CoachStore。

    verify 始终在本机用同一个 course_store.verify_bundle 校验 (不依赖服务)。
    """
    root = Path(root) if root is not None else ROOT
    action = getattr(args, "coach_action", None) or "tasks"
    as_json = bool(getattr(args, "json", False))
    try:
        return _coach_run(args, action, root, as_json)
    except CoachError as exc:
        print(f"[错误] {exc.code}: {exc.message}", file=sys.stderr)
        return 1
    except GameError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = json.loads(exc.read().decode("utf-8", errors="replace")).get("error", "")
        except Exception:  # noqa: BLE001
            pass
        print(f"[错误] HTTP {exc.code}: {detail or exc.reason}", file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(f"[错误] 无法连接服务: {exc.reason}", file=sys.stderr)
        return 1


def _coach_run(args, action, root, as_json):
    if action == "verify":
        from .course_store import verify_bundle
        bundle = _bundle_from_dict(_load_json_file(args.draft_file))
        report = verify_bundle(bundle)
        if as_json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"[验证] {report['course_id']} v{report['version']} -> {report['status']}")
            for issue in report["issues"]:
                where = f" ({issue['slide_id']})" if issue.get("slide_id") else ""
                print(f"  - [{issue.get('severity')}] {issue.get('evidence_ref')}{where}")
        return 0 if report["status"] == "ready" else 1

    url = None
    store = None
    if getattr(args, "offline", False):
        store = CoachStore(root)
    else:
        url = _coach_url(args)
        if url is None:
            print("[错误] 无法连接在线服务。请启动 python serve.py，或显式加 --offline "
                  "直连本地 CoachStore。", file=sys.stderr)
            return 1
    try:
        return _coach_action(args, action, url, store, root, as_json)
    finally:
        if store is not None:
            store.close()


def _coach_action(args, action, url, store, root, as_json):
    from .evidence import EvidenceLedger

    def api_get(path, params=None):
        return _http_json(url + "/api/ai" + path, params)

    def api_post(path, body):
        return _http_json(url + "/api/ai" + path, data=body)

    if action == "tasks":
        params = {k: v for k, v in (("status", getattr(args, "status", None)),
                                    ("kind", getattr(args, "kind", None))) if v}
        if url:
            payload = api_get("/harness/tasks", params or None)
            tasks = payload.get("tasks") or []
        else:
            tasks = store.tasks(status=getattr(args, "status", None),
                                kind=getattr(args, "kind", None))
            payload = {"tasks": tasks}
        _coach_print(payload, as_json, [_task_line(t) for t in tasks] or ["(没有任务)"])
        return 0

    if action == "task":
        task_id = args.task_id
        if url:
            payload = api_get("/harness/tasks/" + quote(task_id, safe=""))
        else:
            task = store.task(task_id)
            if task is None:
                raise CoachError("resource_missing", f"任务不存在: {task_id}")
            payload = {"task": task, "operations": store.task_ops(task_id)}
        task = payload.get("task") or {}
        lines = [_task_line(task),
                 f"  lease_expires={task.get('lease_expires')} created={task.get('created_at')}"]
        _coach_print(payload, as_json, lines)
        return 0

    if action == "create-task":
        payload = {}
        if getattr(args, "payload", None):
            try:
                payload = json.loads(args.payload)
            except ValueError as exc:
                raise GameError(f"--payload 不是合法 JSON: {exc}") from exc
        body = {"kind": args.kind or "course_revision", "title": args.title or "",
                "payload": payload if isinstance(payload, dict) else {"value": payload}}
        if url:
            result = api_post("/harness/tasks", body)
        else:
            result = {"task": store.create_task(kind=body["kind"], title=body["title"],
                                                payload=body["payload"])}
        _coach_print(result, as_json, [_task_line(result.get("task") or {})])
        return 0

    if action in ("claim", "renew"):
        body = {"owner": args.owner, "ttl": args.ttl}
        if url:
            result = api_post(f"/harness/tasks/{quote(args.task_id, safe='')}/{action}", body)
        elif action == "claim":
            result = {"task": store.claim_task(args.task_id, args.owner, ttl=args.ttl)}
        else:
            result = {"task": store.renew_task(args.task_id, args.owner, ttl=args.ttl)}
        _coach_print(result, as_json, [_task_line(result.get("task") or {})])
        return 0

    if action == "submit":
        result_payload = _load_json_file(args.draft_file)
        operation_id = args.operation_id or f"cli-{int(time.time() * 1000)}"
        expected = args.expected_revision
        if expected is None:
            current = api_get("/harness/tasks/" + quote(args.task_id, safe="")).get("task") \
                if url else store.task(args.task_id)
            if current is None:
                raise CoachError("resource_missing", f"任务不存在: {args.task_id}")
            expected = int(current.get("revision") or 1)
        body = {"owner": args.owner, "operation_id": operation_id,
                "expected_revision": expected, "result": result_payload}
        if url:
            result = api_post(f"/harness/tasks/{quote(args.task_id, safe='')}/submit", body)
        else:
            submitted = store.submit_task(args.task_id, args.owner, operation_id,
                                          expected_revision=expected,
                                          result=result_payload)
            result = {"task": submitted["task"], "operation": submitted["operation"],
                      "idempotent": submitted["idempotent"]}
        task = result.get("task") or {}
        _coach_print(result, as_json,
                     [f"[提交] {task.get('task_id')} -> {task.get('status')} "
                      f"rev={task.get('revision')} operation={operation_id}"])
        return 0

    if action == "submit-course":
        data = _load_json_file(args.draft_file)
        body = {"bundle": (data.get("bundle") or data.get("draft") or data),
                "owner": args.owner or "", "operation_id": args.operation_id or "",
                "task_id": args.task_id or "",
                "expected_revision": args.expected_revision}
        if url:
            result = api_post("/harness/courses", body)
        else:
            result = _offline_submit_course(store, root, body)
        _coach_print(result, as_json,
                     [f"[提交课程] {result.get('course_id')} v{result.get('version')} "
                      f"验证={result.get('verification_status')} 落盘={result.get('bundle_status')}"])
        return 0

    if action == "delete-course":
        body = {"version": args.version} if getattr(args, "version", None) is not None else {}
        if url:
            result = api_post(f"/courses/{quote(args.course_id, safe='')}/delete", body)
        else:
            from .course_store import CourseLibrary
            written = CourseLibrary(root, store=store).delete_course(
                args.course_id, version=getattr(args, "version", None))
            result = {"deleted": True, "course_id": written["course_id"],
                      "version": written["version"], "versions": written["versions"],
                      "deleted_versions": written["deleted_versions"],
                      "enrollments_deleted": (written.get("db") or {}).get("enrollments", 0)}
        _coach_print(result, as_json,
                     [f"[删除课程] {result.get('course_id')} 共 {result.get('deleted_versions')} 版"
                      f" (学习记录 {result.get('enrollments_deleted')} 条一并清除)"])
        return 0

    if action == "evidence":
        material = args.material
        if args.level:
            body = {"material_id": material, "level": args.level,
                    "kind": args.kind or None, "ref": args.ref or material}
            if url:
                result = api_post("/evidence", body)
            else:
                ledger = EvidenceLedger(store)
                ledger.record(material, args.level, kind=args.kind or None,
                              ref=args.ref or material)
                result = {"material_id": material, "level": ledger.level_of(material),
                          "entries": ledger.entries(material)}
        elif url:
            result = api_get("/evidence", {"material_id": material})
        else:
            ledger = EvidenceLedger(store)
            result = {"material_id": material, "level": ledger.level_of(material),
                      "entries": ledger.entries(material)}
        lines = [f"[证据] {material} -> {result.get('level')} ({len(result.get('entries') or [])} 条)"]
        _coach_print(result, as_json, lines)
        return 0

    if action == "review":
        if url:
            result = api_get("/review/queue",
                             {"status": getattr(args, "status", None) or "pending",
                              "kind": getattr(args, "kind", None)})
            items = result.get("items") or []
        else:
            items = EvidenceLedger(store).queue(status=getattr(args, "status", None) or "pending",
                                                kind=getattr(args, "kind", None))
            result = {"items": items}
        lines = [f"{i.get('item_id')} [{i.get('status')}] {i.get('level')} "
                 f"ref={i.get('ref')} {i.get('title') or ''}".strip() for i in items] \
            or ["(复核队列是空的)"]
        _coach_print(result, as_json, lines)
        return 0

    if action == "decide":
        body = {"decision": args.decision, "decided_by": args.by or "", "note": args.note or ""}
        if url:
            result = api_post(f"/review/items/{quote(args.item_id, safe='')}/decide", body)
        else:
            item = EvidenceLedger(store).decide(args.item_id, args.decision,
                                                 decided_by=args.by or "", note=args.note or "")
            result = {"item": item, "material_id": item.get("ref") or "",
                      "level": EvidenceLedger(store).level_of(str(item.get("ref") or ""))}
        item = result.get("item") or {}
        _coach_print(result, as_json,
                     [f"[复核] {item.get('item_id')} -> {item.get('status')} "
                      f"素材等级={result.get('level')}"])
        return 0

    print(f"[错误] 未知 coach 操作: {action}", file=sys.stderr)
    return 1


def _offline_submit_course(store, root, body):
    """离线版的 harness/courses: 与在线同一顺序 —— 验证 → 登记任务 → needs_review 落盘。"""
    from .course_store import CourseLibrary, verify_bundle
    bundle = _bundle_from_dict(body.get("bundle") or {})
    generation = dict(bundle.manifest.get("generation") or {})
    generation.setdefault("source", "harness")
    if body.get("task_id"):
        generation.setdefault("task_id", body["task_id"])
    bundle.manifest["generation"] = generation
    report = verify_bundle(bundle)
    task_id = str(body.get("task_id") or "")
    submitted = None
    if task_id:
        payload = {"course_id": bundle.course_id, "version": bundle.version,
                   "verification_status": report["status"], "source": "harness",
                   "verification": report}
        submitted = store.submit_task(task_id, str(body.get("owner") or ""),
                                      str(body.get("operation_id") or ""),
                                      expected_revision=body.get("expected_revision"),
                                      result=payload)
        if submitted.get("idempotent"):
            previous = (submitted.get("operation") or {}).get("result") or {}
            return {"course_id": bundle.course_id, "version": bundle.version,
                    "verification": previous.get("verification") or report,
                    "verification_status": previous.get("verification_status") or report["status"],
                    "bundle_status": "exists", "task": submitted["task"], "idempotent": True}
    library = CourseLibrary(root, store=store)
    bundle_status = "needs_review"
    verification = report
    try:
        written = library.write_bundle(bundle, status="needs_review")
        bundle_status = written["status"]
        verification = written.get("verification") or report
    except CoachError as exc:
        if exc.code != "revision_conflict":
            raise
        existing = library.bundle(bundle.course_id, bundle.version)
        bundle_status = "exists"
        verification = existing.verification or report
    return {"course_id": bundle.course_id, "version": bundle.version,
            "verification": verification,
            "verification_status": verification.get("status") or report["status"],
            "bundle_status": bundle_status,
            "task": (submitted or {}).get("task"), "idempotent": False}


# ============================================================ 入口

def build_parser():
    p = argparse.ArgumentParser(
        prog="board.py",
        description="LLM 棋盘命令行: 获取/修改围棋盘面 (在线走服务, 离线直改 SGF)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例:\n"
               "  python board.py state            查看现状 (含 19x19 矩阵)\n"
               "  python board.py matrix --plain   只输出纯矩阵\n"
               "  python board.py move Q16         落子 (自动判轮次)\n"
               "  python board.py move pass        停一手\n"
               "  python board.py wait --turn w    等白棋 (对手落子后返回)\n"
               "  python board.py intel            盘面简报（不含注释）\n"
               "  python board.py shot             棋盘截图 (看图下棋)\n"
               "  python board.py analyze          用 KataGo 评估当前局面\n"
               "  python board.py games            多盘: 列表 / 新建 / 打开 / 改名 / 移除\n"
               "  python board.py --game g2 state  指定多盘中的某一盘 (或用 LLMBOARD_GAME)\n"
               "  python board.py coach tasks --offline  外部 Harness 任务 (或先启动 serve.py 走在线)\n",
    )
    p.add_argument("--server", help="服务地址 (或 LLMBOARD_SERVER；默认 8765，WSL 自动尝试宿主网关)")
    p.add_argument("--file", help="SGF 文件路径 (离线模式或指定棋谱)")
    p.add_argument("--game", metavar="ID",
                   help="多盘模式下指定对局 id (或 LLMBOARD_GAME)；默认盘可省略；也可写在子命令后")
    p.add_argument("--port", type=int, choices=[DEFAULT_PORT], default=DEFAULT_PORT, help=f"固定服务端口 ({DEFAULT_PORT})")
    p.add_argument("--offline", action="store_true", help="强制离线: 直接读写 SGF 文件")
    p.add_argument("-q", "--quiet", action="store_true", help="精简输出")

    sub = p.add_subparsers(dest="cmd")

    sp = sub.add_parser("state", help="查看现状 (手数/轮次/提子/分支/矩阵)")
    sp.add_argument("--json", action="store_true", help="输出完整 JSON")

    sp = sub.add_parser("matrix", help="输出棋盘矩阵")
    sp.add_argument("--plain", action="store_true", help="不带行列标签")
    sp.add_argument("--compact", action="store_true", help="无空格紧凑格式")
    sp.add_argument("--num", action="store_true", help="用 0/1/2 代替 . / X / O")

    sp = sub.add_parser("move", help="落子")
    sp.add_argument("--if-version", type=int, help="须与 observe 的 version 一致，否则不落子")
    sp.add_argument("--comment", help="与本手一起写入的观众注释（可选，双方棋手不可见，最多 1000 字）")
    sp.add_argument("coord", help="坐标 (Q16 / D4 / pd / pass)")
    sp.add_argument("--color", choices=["b", "w", "black", "white", "黑", "白"], help="强制颜色")
    sp.add_argument("--token", default=os.environ.get("LLMBOARD_TOKEN"),
                    help="对局凭证 (凭证锁启用时必填且须为本方颜色, 见 board.py tokens)")
    sp.add_argument("--full", action="store_true", help="落子后输出完整现状")

    sp = sub.add_parser("pass", help="停一手 (等价 move pass)")
    sp.add_argument("--if-version", type=int)
    sp.add_argument("--comment")
    sp.add_argument("--color", choices=["b", "w", "black", "white", "黑", "白"])
    sp.add_argument("--token", default=os.environ.get("LLMBOARD_TOKEN"))
    sp.add_argument("--full", action="store_true")

    sp = sub.add_parser("tokens", help="对局凭证锁: 生成/查看/关闭 (裁判用)")
    sp.add_argument("--generate", action="store_true", help="生成/轮换黑白凭证并启用凭证锁")
    sp.add_argument("--disable", action="store_true", help="删除 tokens.json, 关闭凭证锁")
    sp.add_argument("--show", action="store_true", help="显示凭证值 (裁判用)")

    sub.add_parser("undo", help="回退一手 (沿当前路线)")

    sp = sub.add_parser("goto", help="跳转节点 (节点号 / root / end / next)")
    sp.add_argument("id", help="节点号或 root/end/next")

    sp = sub.add_parser("comment", help="给当前节点写注释")
    sp.add_argument("text", nargs="+", help="注释内容")

    sp = sub.add_parser("wait", help="等待对手落子 (长轮询)")
    sp.add_argument("--turn", choices=["b", "w"], help="等到轮到该颜色")
    sp.add_argument("--timeout", type=float, default=600, help="超时秒数 (默认 600)")
    sp.add_argument("--since", type=int, help="自该版本号之后等待 (高级)")

    sp = sub.add_parser("new", help="新建对局")
    sp.add_argument("--size", type=int, default=19)
    sp.add_argument("--komi", type=float, default=6.5)
    sp.add_argument("--handicap", type=int, default=0, help="让子数 (2-9)")
    sp.add_argument("--black", default="", help="黑方名称")
    sp.add_argument("--white", default="", help="白方名称")
    sp.add_argument("--rules", default="", help="规则 (chinese/japanese...)")
    sp.add_argument("--ko-rule", choices=["simple", "positional", "situational"],
                    help="劫规则: simple 简单劫(仅禁立即回提) / positional 位置超级劫(默认, 禁全局同形) / situational 局面超级劫")

    sp = sub.add_parser("load", help="从 SGF 文件装载棋谱")
    sp.add_argument("path")

    sp = sub.add_parser("save", help="保存 (可选另存为)")
    sp.add_argument("path", nargs="?", help="另存到的路径")

    sp = sub.add_parser("analyze", help="KataGo 评估当前局面")
    sp.add_argument("--visits", type=int, help="访问数 (默认取配置)")
    sp.add_argument("--timeout", type=float, help="超时秒数")
    sp.add_argument("--top", type=int, default=8, help="显示前 N 个候选点")
    sp.add_argument("--json", action="store_true", help="输出原始 JSON")

    sub.add_parser("tree", help="棋谱树大纲 (含分支)")
    sub.add_parser("json", help="输出完整现状 JSON")
    sub.add_parser("observe", help="统一 LLM 读盘包：带坐标盘面、版本、轮次、终局；不含注释")
    sp = sub.add_parser("liberties", help="只读数现有棋块的气；省略坐标列出全部棋块")
    sp.add_argument("coords", nargs="*", help="棋子所在坐标，例如 Q16 D4；不接受空点")
    sp = sub.add_parser("resign", help="携带本方凭证正式认负（无须等待本方回合）")
    sp.add_argument("--if-version", type=int, help="须与最新 observe 一致；裁判撤回后必须提供")
    sp.add_argument("--color", required=True, choices=["b", "w"])
    sp.add_argument("--token", default=os.environ.get("LLMBOARD_TOKEN"))
    sub.add_parser("status", help="显示连接模式与服务状态")

    sp = sub.add_parser("intel", help="盘面简报：上一手/提子/劫/终局，不含任何一方的注释")
    sp.add_argument("--json", action="store_true", help="输出原始 JSON")

    sp = sub.add_parser("shot", help="棋盘截图 → shots/latest.png (多模态看图下棋)")
    sp.add_argument("--out", help="输出路径 (默认 shots/latest.png; 指定 --game 时为 shots/<id>-latest.png)")
    sp.add_argument("--keep", action="store_true", help="同时按手数存档一份")
    sp.add_argument("--svg", action="store_true", help="强制 SVG (无 Pillow 环境自动降级)")

    sp = sub.add_parser("games", help="多盘管理: 列表 / 新建 / 打开 / 改名 / 移除")
    gsp = sp.add_subparsers(dest="action")
    gsp.add_parser("list", help="列出全部对局 (不写子命令时默认执行)")
    gp = gsp.add_parser("create", help="新建一盘独立棋谱 (不影响其他对局)")
    gp.add_argument("--title", default="", help="对局标题 (例: 未央 vs Mimo · 第三局)")
    gp.add_argument("--black", default="", help="黑方名称")
    gp.add_argument("--white", default="", help="白方名称")
    gp.add_argument("--komi", type=float, default=7.5)
    gp.add_argument("--size", type=int, default=19)
    gp.add_argument("--handicap", type=int, default=0)
    gp.add_argument("--rules", default="", help="规则 (chinese/japanese/korean...)")
    gp.add_argument("--ko-rule", choices=["simple", "positional", "situational"])
    gp = gsp.add_parser("open", help="登记/打开一个已有 SGF 文件 (直接引用, 不复制)")
    gp.add_argument("path")
    gp.add_argument("--title", default="")
    gp = gsp.add_parser("rename", help="重命名对局标题")
    gp.add_argument("gid", metavar="id")
    gp.add_argument("title")
    gp = gsp.add_parser("remove", help="从列表移除 (不删除棋谱文件)")
    gp.add_argument("gid", metavar="id")

    sp = sub.add_parser("coach", help="教练外部任务与证据: 任务领取/提交、课程草稿共用验证、复核与证据台账")
    csp = sp.add_subparsers(dest="coach_action")
    cp = csp.add_parser("tasks", help="列出外部任务")
    cp.add_argument("--status"); cp.add_argument("--kind")
    cp.add_argument("--json", action="store_true", help="输出 JSON")
    cp = csp.add_parser("task", help="查看一个外部任务 (含 lease 与 revision)")
    cp.add_argument("task_id"); cp.add_argument("--json", action="store_true")
    cp = csp.add_parser("create-task", help="登记一个外部任务")
    cp.add_argument("--kind", default="course_revision"); cp.add_argument("--title", default="")
    cp.add_argument("--payload", help="任务载荷 JSON 字符串"); cp.add_argument("--json", action="store_true")
    cp = csp.add_parser("claim", help="领取任务 lease")
    cp.add_argument("task_id"); cp.add_argument("--owner", required=True)
    cp.add_argument("--ttl", type=int, default=900); cp.add_argument("--json", action="store_true")
    cp = csp.add_parser("renew", help="续租")
    cp.add_argument("task_id"); cp.add_argument("--owner", required=True)
    cp.add_argument("--ttl", type=int, default=900); cp.add_argument("--json", action="store_true")
    cp = csp.add_parser("submit", help="提交任务产物 (draft.json 内容即 result)")
    cp.add_argument("task_id"); cp.add_argument("--owner", required=True)
    cp.add_argument("--operation-id", help="幂等键, 缺省自动生成")
    cp.add_argument("--expected-revision", type=int, help="乐观并发版本, 缺省取当前版本")
    cp.add_argument("--file", dest="draft_file", required=True, help="产物 JSON 文件")
    cp.add_argument("--json", action="store_true")
    cp = csp.add_parser("submit-course", help="提交候选课程草稿 (与内置课程共用同一验证器)")
    cp.add_argument("--file", dest="draft_file", required=True, help="课程包草稿 JSON 文件")
    cp.add_argument("--owner", default=""); cp.add_argument("--operation-id", default="")
    cp.add_argument("--task-id", default=""); cp.add_argument("--expected-revision", type=int)
    cp.add_argument("--json", action="store_true")
    cp = csp.add_parser("delete-course", help="删除课件: 不给 --version 删整课 (全部版本)")
    cp.add_argument("course_id"); cp.add_argument("--version", type=int)
    cp.add_argument("--json", action="store_true")
    cp = csp.add_parser("verify", help="本机用同一 verify_bundle 校验课程草稿")
    cp.add_argument("--file", dest="draft_file", required=True, help="课程包草稿 JSON 文件")
    cp.add_argument("--json", action="store_true")
    cp = csp.add_parser("evidence", help="查/记素材证据")
    cp.add_argument("--material", required=True, help="素材 id (或 课程:素材 台账引用)")
    cp.add_argument("--level", help="canonical/proven/engine_reviewed/draft; 给出才登记")
    cp.add_argument("--ref", default=""); cp.add_argument("--kind", default="")
    cp.add_argument("--json", action="store_true")
    cp = csp.add_parser("review", help="查看复核队列")
    cp.add_argument("--status", default="pending"); cp.add_argument("--kind")
    cp.add_argument("--json", action="store_true")
    cp = csp.add_parser("decide", help="复核裁决 approve/reject")
    cp.add_argument("item_id"); cp.add_argument("--decision", required=True, choices=["approve", "reject"])
    cp.add_argument("--by", default=""); cp.add_argument("--note", default="")
    cp.add_argument("--json", action="store_true")

    from .ai_cli import add_ai_parser
    add_ai_parser(sub)

    # 允许 --game 写在子命令之后 (例: board.py wait --game g2 --turn w)
    # 必须用 SUPPRESS 作默认值, 否则子解析器会用 None 覆盖全局 --game。
    for _sp in sub.choices.values():
        _sp.add_argument("--game", default=argparse.SUPPRESS, metavar="ID",
                         help="指定多盘中的某一盘 (等价于全局 --game)")
    return p


_HANDLERS = {
    "observe": cmd_observe,
    "liberties": cmd_liberties,
    "resign": cmd_resign,
    "state": cmd_state,
    "matrix": cmd_matrix,
    "move": cmd_move,
    "pass": cmd_pass,
    "tokens": cmd_tokens,
    "games": cmd_games,
    "undo": cmd_undo,
    "goto": cmd_goto,
    "comment": cmd_comment,
    "wait": cmd_wait,
    "new": cmd_new,
    "load": cmd_load,
    "save": cmd_save,
    "analyze": cmd_analyze,
    "tree": cmd_tree,
    "json": cmd_json,
    "status": cmd_status,
    "intel": cmd_intel,
    "shot": cmd_shot,
}


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass
    args = build_parser().parse_args(argv)
    if args.cmd is None:
        args.cmd = "state"
    if args.cmd == "tokens":
        return cmd_tokens(args, None)
    if args.cmd == "coach":
        return cmd_coach(args)
    try:
        if args.cmd == "ai":
            from .ai_cli import run_ai
            return run_ai(args)
        return _HANDLERS[args.cmd](args, _Context(args).api)
    except GameError as e:
        print(f"[错误] {e}", file=sys.stderr)
        return 1
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8", errors="replace")).get("error", "")
        except Exception:  # noqa: BLE001
            detail = ""
        print(f"[错误] HTTP {e.code}: {detail or e.reason}", file=sys.stderr)
        return 1
    except urllib.error.URLError as e:
        print(f"[错误] 无法连接服务: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("[中断]", file=sys.stderr)
        return 130
