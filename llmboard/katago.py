"""KataGo 分析引擎集成。

对接 KataGo v1.4.2 `analysis` 子命令 (引擎与权重随项目分发, 见 llmboard.json),
以 stdin/stdout JSON 行协议通信; 懒启动常驻进程, 空闲自动退出, 超时保护。

固定 reportAnalysisWinratesAs=BLACK，绕过 v1.4.2 的 SIDETOMOVE 根节点视角问题；
归一化后 root 与 moves 均为行棋方视角。root 使用整体局面统计，visits 为实际根节点访问数，
requested_visits 单独记录请求上限，不能冒充实际访问数。

== 工程约定 ==
- llmboard.json 的 cwd/exe/model/config 允许用相对项目根的路径 (便携分发默认如此),
  load_config 会把相对 cwd 锚定到 project_root, 不依赖进程当前工作目录。
- OpenCL 调优缓存位于 <盘符>:/KataGoData, 首次启动会 tuning (数分钟)。
- 传给引擎的 -model / -config / -override-config 尽量用相对 cwd 的路径,
  规避 Windows 引擎侧窄字符 argv 遇到中文路径的编码问题。
- 引擎自身日志: logFile 由 override 控制 (置空会启动失败, 须给文件名);
  stderr 由本模块重定向到 <项目>/.llmboard/katago_engine.log。

用法:
    eng = KataGoEngine(project_root)            # 读取 llmboard.json
    res = eng.analyze(**query_from_game(game), visits=200)
    eng.close()
"""

import json
import queue
import subprocess
import threading
import time
from pathlib import Path

from .game import normalize_komi_value

__all__ = ["KataGoEngine", "load_config", "build_query", "query_from_game"]

DEFAULT_PACKAGE = ""


def load_config(project_root):
    """读取 llmboard.json 的 katago 段; 不做机器相关的自动探测。

    cwd 为相对路径 (含 ".") 时锚定到 project_root; exe/model/config 仍按
    相对 cwd 的路径传给引擎 (引擎进程 cwd 即解析后的 cwd)。"""
    cfg = {
        "enabled": False,
        "cwd": "",
        "exe": "katago/katago_opencl.exe",
        "model": "weights/kata20bs438.bin.gz",
        "config": "katago/default_gtp.cfg",
        "logfile": "llmboard_katago.log",  # 引擎侧日志文件 (置于 cwd; 实测置空会报缺 logDir 而启动失败)
        "analysis_threads": 6,   # 并行分析的位置数
        "search_threads": 12,    # 每个位置的搜索线程数
        "max_batch": 16,         # nnMaxBatchSize
        "visits": 200,           # 默认每次分析的访问数
        "timeout": 120,          # 单次分析超时(秒)
        "idle_timeout": 900,     # 空闲多久后退出引擎进程(秒)
    }
    root = Path(project_root).expanduser()
    try:
        root = root.resolve()
    except OSError:
        pass
    path = root / "llmboard.json"
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            section = data.get("katago")
            if isinstance(section, dict):
                cfg.update(section)
        except (OSError, ValueError):
            pass
    cwd = Path(str(cfg.get("cwd") or ".")).expanduser()
    cfg["cwd"] = str(cwd if cwd.is_absolute() else (root / cwd))
    return cfg


_RULE_MAP = (
    ("tromp", "tromp-taylor"),
    ("japan", "japanese"),
    ("日本", "japanese"),
    ("korea", "korean"),
    ("韩国", "korean"),
    ("aga", "aga"),
    ("new zealand", "new-zealand"),
    ("新西兰", "new-zealand"),
)


def normalize_rules(ru):
    s = (ru or "").lower()
    for key, val in _RULE_MAP:
        if key in s:
            return val
    return "chinese"


def _engine_komi(komi):
    """引擎边界的最后一道归一: 野狐百分制先换算, 再吸附到半整数并夹到引擎接受范围,
    任何来源的贴目都不会再因 -150..150/半整数校验被引擎整批拒绝。"""
    value = normalize_komi_value(komi)
    if value is None:
        value = 7.5
    snapped = round(value * 2) / 2.0
    return max(-150.0, min(150.0, snapped))


def build_query(qid, moves, initial_stones=None, size=19, komi=7.5, rules="chinese", visits=200,
                turn=None, ownership=False, analyze_turns=None):
    q = {
        "id": qid,
        "moves": [list(m) for m in moves],
        "rules": normalize_rules(rules),
        "komi": _engine_komi(komi),
        "boardXSize": int(size),
        "boardYSize": int(size),
        "maxVisits": int(visits),
        # v1.4.2 forgets to initialize each request's perspective from the global
        # default. A nonempty overrideSettings executes loadParams for that request.
        "overrideSettings": {"reportAnalysisWinratesAs": "BLACK"},
    }
    if ownership:
        q["includeOwnership"] = True
    if analyze_turns:
        q["analyzeTurns"] = [int(t) for t in analyze_turns]
    if initial_stones:
        q["initialStones"] = [list(s) for s in initial_stones]
    if not moves and turn in ("b", "w"):
        # Handicap/setup positions have no move from which to infer the next player.
        q["initialPlayer"] = turn.upper()
    return q


def query_from_game(game, visits=None, timeout=None, ownership=False):
    """从 Game 现状构造分析查询参数 (供 server / cli 共用)。"""
    from .game import range_points, vertex_to_human

    st = game.state_dict()
    moves = [[c["color"].upper(), c["coord"]] for c in st["path"]]
    initial = []
    for val in game.root.props.get("AB", []):
        for pt in range_points(val, game.size):
            initial.append(["B", vertex_to_human(pt, game.size)])
    for val in game.root.props.get("AW", []):
        for pt in range_points(val, game.size):
            initial.append(["W", vertex_to_human(pt, game.size)])
    komi = normalize_komi_value(st["game_info"].get("KM"),
                                 apps=game.root.props.get("AP") or (),
                                 us=game.root.get("US") or "",
                                 ru=game.root.get("RU") or "")
    if komi is None:
        komi = 7.5
    kw = {
        "moves": moves,
        "initial_stones": initial or None,
        "size": st["size"],
        "komi": komi,
        "rules": st["game_info"].get("RU") or "chinese",
        "turn": st["turn"],
    }
    if visits:
        kw["visits"] = int(visits)
    if timeout:
        kw["timeout"] = float(timeout)
    if ownership:
        kw["ownership"] = True
    return kw


class KataGoEngine:
    """常驻 analysis 进程管理器 (线程安全)。"""

    def __init__(self, project_root, cfg=None):
        self.root = Path(project_root)
        self.cfg = cfg if cfg is not None else load_config(self.root)
        self._lock = threading.RLock()
        self._proc = None
        self._q = None
        self._logfh = None
        self._seq = 0
        self._last_use = 0.0
        self._timer = None

    @property
    def enabled(self):
        return bool(self.cfg.get("enabled"))

    @property
    def model_name(self):
        return Path(self.cfg.get("model", "?")).name

    def describe(self):
        return {
            "enabled": self.enabled,
            "cwd": self.cfg.get("cwd"),
            "exe": self.cfg.get("exe"),
            "model": self.model_name,
            "running": self._proc is not None and self._proc.poll() is None,
        }

    def _log_path(self):
        return self.root / ".llmboard" / "katago_engine.log"

    def _log_tail(self, n=600):
        try:
            data = self._log_path().read_bytes()
        except OSError:
            return ""
        return data[-n:].decode("utf-8", errors="replace").strip()

    def _fail(self, msg, extra=None):
        """构造失败返回; 附带引擎输出与日志尾部, 便于自诊断。"""
        if extra:
            msg = msg + "\n--- 引擎最后输出 ---\n" + extra
        tail = self._log_tail()
        if tail:
            msg = msg + "\n--- 引擎日志尾部 ---\n" + tail
        return {"ok": False, "error": msg}

    # -- 进程管理 ---------------------------------------------------------
    def _exe_abs(self):
        cwd = Path(self.cfg["cwd"])
        exe = Path(self.cfg["exe"])
        return exe if exe.is_absolute() else (cwd / exe)

    def _start(self):
        if self._proc is not None and self._proc.poll() is None:
            return
        if not self.enabled:
            raise RuntimeError(
                "KataGo 未启用: 请在 llmboard.json 中配置 katago 段 (或确认整合包路径存在)")
        exe = self._exe_abs()
        if not exe.exists():
            raise RuntimeError(f"KataGo 可执行文件不存在: {exe}")
        cwd = Path(self.cfg["cwd"])
        logpath = self.root / ".llmboard" / "katago_engine.log"
        logpath.parent.mkdir(parents=True, exist_ok=True)
        self._logfh = open(logpath, "ab")
        override = "reportAnalysisWinratesAs=BLACK,nnMaxBatchSize=%s,numSearchThreads=%s,logFile=%s" % (
            self.cfg["max_batch"], self.cfg["search_threads"], self.cfg.get("logfile", ""))
        cmd = [
            str(exe), "analysis",
            "-config", self.cfg["config"],
            "-model", self.cfg["model"],
            "-analysis-threads", str(self.cfg["analysis_threads"]),
            "-override-config", override,
        ]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._logfh.write(("=== spawn %s | cwd=%s\n=== cmd: %s\n" % (
            time.strftime("%Y-%m-%d %H:%M:%S"), cwd, " ".join(cmd))).encode("utf-8"))
        self._logfh.flush()
        self._proc = subprocess.Popen(
            cmd, cwd=str(cwd),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._logfh,
            creationflags=flags, bufsize=0,
        )
        self._q = queue.Queue()
        threading.Thread(target=self._read_loop, args=(self._proc, self._q), daemon=True).start()

    @staticmethod
    def _read_loop(proc, q):
        try:
            for line in iter(proc.stdout.readline, b""):
                q.put(line)
        except Exception:
            pass
        q.put(None)

    def _kill(self):
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=3)
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        if self._logfh:
            try:
                self._logfh.close()
            except OSError:
                pass
            self._logfh = None
        self._q = None

    def close(self):
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            self._kill()

    def _arm_idle(self):
        if self._timer:
            self._timer.cancel()
            self._timer = None
        idle = float(self.cfg.get("idle_timeout") or 0)
        if idle > 0:
            self._timer = threading.Timer(idle, self._on_idle)
            self._timer.daemon = True
            self._timer.start()

    def _on_idle(self):
        with self._lock:
            if self._proc is None:
                return
            idle = float(self.cfg.get("idle_timeout") or 0)
            if time.time() - self._last_use < idle * 0.9:
                self._arm_idle()
                return
            self._kill()

    # -- 主接口 -----------------------------------------------------------
    def analyze(self, moves, initial_stones=None, size=19, komi=7.5, rules="chinese",
                turn=None, visits=None, timeout=None, ownership=False):
        """分析一个局面。返回规范化字典; 失败时返回 {'ok': False, 'error': ...}。"""
        visits = int(visits or self.cfg["visits"])
        timeout = float(timeout or self.cfg["timeout"])
        with self._lock:
            # Queueing behind another board must not consume this query's timeout.
            t0 = time.time()
            try:
                self._start()
            except RuntimeError as e:
                return {"ok": False, "error": str(e)}
            # 清掉历史残留响应
            while True:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    break
            self._seq += 1
            qid = "q%d" % self._seq
            query = build_query(qid, moves, initial_stones, size, komi, rules, visits,
                                turn=turn, ownership=ownership)
            junk = None
            try:
                self._proc.stdin.write((json.dumps(query) + "\n").encode("utf-8"))
                self._proc.stdin.flush()
            except (OSError, ValueError):
                self._kill()
                return self._fail("写入引擎失败 (进程可能已退出)", junk)
            deadline = t0 + timeout
            resp = None
            while resp is None:
                remain = deadline - time.time()
                if remain <= 0:
                    self._kill()
                    return self._fail(f"KataGo 分析超时 (>{timeout:.0f}s), 引擎已停止 (下次调用会重启)",
                                      junk)
                try:
                    line = self._q.get(timeout=min(remain, 5.0))
                except queue.Empty:
                    if self._proc.poll() is not None:
                        self._kill()
                        return self._fail("引擎进程意外退出", junk)
                    continue
                if line is None:
                    self._kill()
                    return self._fail("引擎进程已退出", junk)
                try:
                    obj = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    junk = line.decode("utf-8", errors="replace").strip()[:300]
                    continue
                if obj.get("id") == qid:
                    if obj.get("warning") or obj.get("isDuringSearch"):
                        continue
                    if obj.get("error"):
                        return self._fail(str(obj["error"]), junk)
                    resp = obj
            self._last_use = time.time()
            self._arm_idle()
            return self._normalize(resp, turn, visits, time.time() - t0)

    def analyze_turns(self, moves, turns, initial_stones=None, size=19, komi=7.5, rules="chinese",
                      turn=None, visits=None, timeout=None, chunk=20, progress=None):
        """一次查询批量分析多个局面 (analyzeTurns)，供整盘复盘使用。

        turns 是局面序号 (0 = 落子前, n = 第 n 手之后)。按 chunk 分批提交，
        批与批之间释放引擎锁，避免整盘复盘长时间阻塞对局评估。
        返回 {"ok": True, "turns": {序号: 局面分析}}；各局面统一保留黑方视角。
        """
        wanted = sorted({int(t) for t in turns})
        if not wanted:
            return {"ok": True, "turns": {}, "elapsed": 0.0}
        visits = int(visits or self.cfg["visits"])
        step = max(1, int(chunk or 20))
        found = {}
        started = time.time()
        for start in range(0, len(wanted), step):
            part = wanted[start:start + step]
            response = self._analyze_chunk(moves, part, initial_stones, size, komi, rules,
                                           turn, visits, timeout)
            if not response.get("ok"):
                if not found:
                    return response
                return {"ok": True, "turns": found, "elapsed": round(time.time() - started, 2),
                        "requested_visits": visits, "partial": response.get("error")}
            found.update(response["turns"])
            if progress:
                progress(len(found), len(wanted))
        return {"ok": True, "turns": found, "elapsed": round(time.time() - started, 2),
                "requested_visits": visits}

    def _analyze_chunk(self, moves, turns, initial_stones, size, komi, rules, turn, visits, timeout):
        timeout = float(timeout or (self.cfg["timeout"] + 2.0 * len(turns)))
        with self._lock:
            t0 = time.time()
            try:
                self._start()
            except RuntimeError as e:
                return {"ok": False, "error": str(e)}
            while True:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    break
            self._seq += 1
            qid = "q%d" % self._seq
            query = build_query(qid, moves, initial_stones, size, komi, rules, visits,
                                turn=turn, analyze_turns=turns)
            junk = None
            try:
                self._proc.stdin.write((json.dumps(query) + "\n").encode("utf-8"))
                self._proc.stdin.flush()
            except (OSError, ValueError):
                self._kill()
                return self._fail("写入引擎失败 (进程可能已退出)", junk)
            found = {}
            deadline = t0 + timeout
            while len(found) < len(turns):
                remain = deadline - time.time()
                if remain <= 0:
                    self._kill()
                    return self._fail(
                        f"KataGo 批量分析超时 (>{timeout:.0f}s)，已完成 {len(found)}/{len(turns)} 个局面", junk)
                try:
                    line = self._q.get(timeout=min(remain, 5.0))
                except queue.Empty:
                    if self._proc.poll() is not None:
                        self._kill()
                        return self._fail("引擎进程意外退出", junk)
                    continue
                if line is None:
                    self._kill()
                    return self._fail("引擎进程已退出", junk)
                try:
                    obj = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    junk = line.decode("utf-8", errors="replace").strip()[:300]
                    continue
                if obj.get("id") != qid or obj.get("warning") or obj.get("isDuringSearch"):
                    continue
                if obj.get("error"):
                    return self._fail(str(obj["error"]), junk)
                number = obj.get("turnNumber")
                if number is None or int(number) in found:
                    continue
                found[int(number)] = self._normalize_turn(obj)
            self._last_use = time.time()
            self._arm_idle()
            return {"ok": True, "turns": found}

    @staticmethod
    def _normalize_turn(resp):
        """批量分析的归一化: 一律保留黑方视角，由调用方按行棋方换算。"""
        raw = resp.get("rootInfo") or {}
        candidates = []
        for m in (resp.get("moveInfos") or []):
            candidates.append({
                "move": m.get("move"),
                "winrate": m.get("winrate"),
                "score_lead": m.get("scoreLead"),
                "visits": m.get("visits", 0),
                "order": m.get("order"),
                "prior": m.get("prior"),
                "pv": m.get("pv") or [],
            })
        candidates.sort(key=lambda x: (x["order"] is None, x["order"] if x["order"] is not None else 999))
        return {
            "turn_number": int(resp.get("turnNumber") or 0),
            "root": {"winrate": raw.get("winrate"), "score_lead": raw.get("scoreLead"),
                     "visits": int(raw.get("visits") or 0)},
            "moves": candidates,
        }

    def _normalize(self, resp, turn, visits, elapsed):
        # Force BLACK at process startup. In KataGo 1.4.2 SIDETOMOVE rootInfo
        # uses the previous player, unlike moveInfos (upstream analysis.cpp).
        # Fixed BLACK avoids that bug; expose the usual side-to-move contract.
        def winrate(value):
            return 1 - value if turn == "w" and value is not None else value
        def score(value):
            return -value if turn == "w" and value is not None else value
        moves = []
        for m in (resp.get("moveInfos") or []):
            moves.append({
                "move": m.get("move"),
                "winrate": winrate(m.get("winrate")),
                "score_lead": score(m.get("scoreLead")),
                "visits": m.get("visits", 0),
                "order": m.get("order"),
                "prior": m.get("prior"),
                "pv": m.get("pv") or [],
            })
        moves.sort(key=lambda x: (x["order"] is None, x["order"] if x["order"] is not None else 999))
        raw = resp.get("rootInfo") or {}
        root = {"winrate": winrate(raw.get("winrate")), "score_lead": score(raw.get("scoreLead"))}
        result = {
            "ok": True,
            "engine": self.model_name,
            "turn": turn,
            "elapsed": round(elapsed, 2),
            "visits": int(raw.get("visits") or 0),
            "requested_visits": visits,
            "root": root,            # 整体局面统计，已转换为行棋方视角
            "moves": moves[:15],
        }
        ownership = resp.get("ownership")
        if isinstance(ownership, list) and ownership:
            # 引擎固定以黑方视角报告 (reportAnalysisWinratesAs=BLACK)，且实测该字段位于
            # 响应顶层、按下标 y * size + x 排列 (y=0 为最上一行)。保持黑方正值，
            # 不随行棋方翻转，便于直接画形势图。
            result["ownership"] = [float(v) for v in ownership]
        return result
