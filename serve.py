#!/usr/bin/env python3
"""LLM 棋盘本地服务: Web GUI + JSON API + KataGo 分析。

用法:
    python serve.py                    前台启动 (默认 http://127.0.0.1:8765)
    python serve.py --open             启动并自动打开浏览器
    python serve.py --daemon           后台启动 (日志: .llmboard/server.log)
    python serve.py --stop             停止后台服务
    python serve.py --file games/x.sgf --no-katago
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from llmboard.katago import KataGoEngine, load_config as load_katago_config  # noqa: E402
from llmboard.server import run_server  # noqa: E402
from llmboard.util import local_path, write_text_atomic  # noqa: E402

RUNTIME = ROOT / ".llmboard"
URL = "http://127.0.0.1:8765"


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _health(url, timeout=1.0):
    try:
        with _opener().open(url.rstrip("/") + "/api/health", timeout=timeout) as r:
            if not r.headers.get("Server", "").startswith("LLMBoard/"):
                return None
            info = json.loads(r.read().decode("utf-8"))
            return info if info.get("ok") and info.get("pid") and info.get("file") else None
    except Exception:  # noqa: BLE001
        return None


def _post_json(url, data, timeout=10.0):
    body = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"})
    with _opener().open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def reuse_running(file=None, open_browser=True):
    """复用 8765 上已在运行的服务。

    多盘模式: 若指定了另一份棋谱, 不再报错, 而是让运行中的服务登记/打开该盘,
    浏览器直接打开它的 /g/<id>/ 页面 (不改变服务当前默认盘, 避免影响进行中的对局)。
    """
    info = _health(URL)
    if not info:
        return False
    if not info.get("ok") or not info.get("pid") or not info.get("file"):
        raise SystemExit("8765 已被其他服务占用，未启动新实例")
    open_url = URL
    game_id = info.get("default")
    if file:
        want = local_path(info["file"]).resolve()
        target = Path(file).resolve()
        if target != want:
            try:
                res = _post_json(URL + "/api/games/open", {"path": str(target)})
            except Exception as exc:  # noqa: BLE001
                raise SystemExit(f"8765 已在服务另一份棋谱 ({info['file']})，"
                                 f"且打开新棋谱失败: {exc}") from exc
            game_id = (res.get("game") or {}).get("id")
            if game_id and game_id != res.get("default"):
                open_url = f"{URL}/g/{game_id}/"
            print(f"[LLM棋盘] 已把棋谱加入运行中的服务: {game_id}")
    write_text_atomic(RUNTIME / "server.json", json.dumps({
        "pid": info["pid"], "port": 8765, "url": URL,
        "file": info["file"], "default": info.get("default") or game_id,
        "games": info.get("games"), "started": info.get("started"),
    }, ensure_ascii=False, indent=2) + "\n")
    print(f"[LLM棋盘] 服务已在运行，直接打开: {open_url} (pid {info['pid']})")
    if info.get("games") is None:
        print("[LLM棋盘] 注意: 运行中的是旧版单盘服务; 想用多盘并行/研究窗，"
              "请先 python serve.py --stop 再启动。")
    if open_browser:
        webbrowser.open(open_url)
    return True


def do_stop():
    info = _health(URL)
    if not info:
        print("[LLM棋盘] 8765 没有可确认的运行中服务")
        return 0
    url, pid = URL, info.get("pid")
    # 优先优雅停机
    if url and _health(url, timeout=1.0):
        try:
            req = urllib.request.Request(url + "/api/shutdown", data=b"{}",
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=3).read()
        except Exception:  # noqa: BLE001
            pass
        for _ in range(20):
            time.sleep(0.25)
            if not _health(url, timeout=0.5):
                print(f"[LLM棋盘] 已停止 {url} (pid {pid})")
                return 0
    # server.json may contain a stale PID or a PID from the other OS; do not kill it.
    print("[LLM棋盘] 未能停止服务")
    return 1


def do_daemon(args, file):
    if reuse_running(file):
        return 0
    RUNTIME.mkdir(parents=True, exist_ok=True)
    logf = (RUNTIME / "server.log").open("ab")
    cmd = [sys.executable, str(Path(__file__).resolve()),
           "--host", args.host, "--port", str(args.port)]
    if file:
        cmd.extend(["--file", str(file)])
    if args.no_katago:
        cmd.append("--no-katago")
    if args.no_state_file:
        cmd.append("--no-state-file")
    if args.open:
        cmd.append("--open")
    flags = 0
    if os.name == "nt":
        # 必须真正脱离父进程: 只加 CREATE_NO_WINDOW 时, 启动它的终端或任务一结束
        # 就会连带杀掉服务。DETACHED_PROCESS 去掉控制台, BREAKAWAY_FROM_JOB 允许
        # 跳出父进程所在的 Job 对象 (被拒绝时退回普通分离)。
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
    else:
        breakaway = 0

    def spawn(extra):
        return subprocess.Popen(cmd, cwd=str(ROOT), stdout=logf, stderr=logf,
                                creationflags=flags | extra,
                                start_new_session=(os.name != "nt"), close_fds=True)

    try:
        child = spawn(breakaway) if breakaway else spawn(0)
    except OSError:
        child = spawn(0)
    logf.close()
    # 等待子进程写入新的 server.json 并通过健康检查
    t0 = time.time()
    while time.time() - t0 < 40:
        time.sleep(0.5)
        info = _health(URL)
        if info and (file is None
                     or local_path(info.get("file", "")).resolve() == Path(file).resolve()):
            gid = info.get("default")
            open_url = URL if not file or not gid else f"{URL}/g/{gid}/"
            print(f"[LLM棋盘] 已后台启动: {open_url}")
            print(f"[LLM棋盘] 默认棋谱: {info.get('file')}  (共 {info.get('games', 1)} 盘)")
            print("[LLM棋盘] 停止: python serve.py --stop   (日志: .llmboard/server.log)")
            return 0
        if child.poll() is not None:
            break
    print("[LLM棋盘] 后台启动失败或超时, 请查看 .llmboard/server.log", file=sys.stderr)
    return 1


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True)  # 后台运行时日志实时写盘
        except Exception:  # noqa: BLE001
            pass
    p = argparse.ArgumentParser(prog="serve.py", description="启动 LLM 棋盘本地服务")
    p.add_argument("--host", default="0.0.0.0",
                   help="监听地址 (默认 0.0.0.0，支持 WSL/局域网；仅本机可用 127.0.0.1)")
    p.add_argument("--port", type=int, choices=[8765], default=8765, help="固定端口 8765，不自动递增")
    p.add_argument("--file", default=None,
                   help="指定棋谱并设为默认盘 (默认沿用注册表: .llmboard/games.json)")
    p.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    p.add_argument("--daemon", action="store_true", help="后台启动")
    p.add_argument("--stop", action="store_true", help="停止后台服务")
    p.add_argument("--no-katago", action="store_true", help="不加载 KataGo 引擎配置")
    p.add_argument("--no-state-file", action="store_true", help="不生成 board_state 现状快照文件")
    args = p.parse_args(argv)

    if args.stop:
        return do_stop()

    file = str(Path(args.file).resolve()) if args.file else None

    if reuse_running(file):
        return 0

    if args.daemon:
        return do_daemon(args, file)

    engine = None
    if not args.no_katago:
        engine = KataGoEngine(ROOT, load_katago_config(ROOT))
        if not engine.enabled:
            print("[LLM棋盘] 提示: KataGo 未启用 (llmboard.json), analyze 命令将不可用")
    try:
        run_server(file, ROOT, host=args.host, port=args.port, open_browser=args.open,
                   state_file=not args.no_state_file, engine=engine)
    except SystemExit:
        # A simultaneous launch may win the bind between our health check and bind.
        for _ in range(5):
            if reuse_running(file):
                return 0
            time.sleep(0.2)
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
