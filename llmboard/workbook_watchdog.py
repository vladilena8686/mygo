"""Supervise a local workbook collector without moving its credentials."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
from time import monotonic, sleep

from .util import FileLock, PlayerError
from .util import write_text_atomic


def read_state(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(path, data):
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def shutdown_worker(child):
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=8)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def watch(command, directory, heartbeat_timeout=180):
    """Keep one child alive and retry a crash or timeout from the last checkpoint."""
    directory = Path(directory)
    stop = directory / "stop.request"
    progress = directory / "status.json"
    heartbeat = directory / "heartbeat.json"
    supervision = directory / "supervisor.json"
    restarts = 0
    failures = 0

    def status(stage, **extra):
        write_state(supervision, {
            "stage": stage, "pid": os.getpid(), "restarts": restarts,
            "updated_at": datetime.now(timezone.utc).isoformat(), **extra,
        })

    try:
        with FileLock(directory / "supervisor.lock"):
            stop.unlink(missing_ok=True)
            while not stop.exists():
                before = read_state(progress).get("completed", 0)
                child = subprocess.Popen(command)
                started = monotonic()
                pulse = None
                timed_out = False
                try:
                    status("running", worker_pid=child.pid)
                    print(f"[守护] 采集进程 {child.pid} 已启动，续跑已有检查点。", flush=True)
                    while child.poll() is None and not stop.exists():
                        live = read_state(heartbeat)
                        if live.get("pid") == child.pid and live.get("tick") != pulse:
                            pulse = live.get("tick")
                            started = monotonic()
                        if monotonic() - started >= heartbeat_timeout:
                            timed_out = True
                            break
                        sleep(2)
                    if stop.exists() and child.poll() is None:
                        try:
                            child.wait(timeout=12)
                        except subprocess.TimeoutExpired:
                            pass
                finally:
                    shutdown_worker(child)
                if stop.exists():
                    status("stopped", detail="已按请求停止，检查点已保留")
                    return 0
                last = read_state(progress)
                stage = last.get("stage") if last.get("pid") == child.pid else None
                code = child.returncode
                if not timed_out and (code in (0, 2, 3, 4) or stage in ("complete", "needs_review", "sample_limit_reached")):
                    status("finished", worker_exit=code, worker_stage=stage)
                    return code
                failures = 0 if last.get("completed", 0) > before else failures + 1
                reason = "采集进程心跳超时" if timed_out else (last.get("detail") if stage else None) or "采集进程异常退出"
                if failures >= 3:
                    status("paused", worker_exit=code, detail=reason, consecutive_runs_without_progress=failures)
                    print(f"[守护暂停] 三次启动未产生新题：{reason}", flush=True)
                    return 1
                delay = min(30, 5 * 2 ** max(0, failures-1))
                restarts += 1
                status("restarting", worker_exit=code, detail=reason, retry_after_seconds=delay)
                print(f"[守护] {reason}，{delay} 秒后从检查点重启。", flush=True)
                until = monotonic() + delay
                while not stop.exists() and monotonic() < until:
                    sleep(1)
            status("stopped", detail="已按请求停止，检查点已保留")
            return 0
    except PlayerError:
        print("[错误] 该目录已有采集守护进程", flush=True)
        return 4
