"""真实模型 L3: 从 L2 已保存草稿的中断点恢复并完成发布。

复用 `qa/reports/20261214-real-l2-run2/` 对应的隔离工作区 (若临时目录已删除,
使用同目录的 db-snapshot), 复制为仓库内可保留的证据工作区。启动时服务会把
running/queued 任务标成 partial/recoverable; 通过任务恢复接口续跑作者, 再等待
父任务接续。凭据只走进程环境变量, 落盘 provider 配置的 key 为空。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from llmboard.server import Hub                          # noqa: E402
from qa import agent_trace                               # noqa: E402
from qa.model_guard import (EXPECTED_BASE_URL, EXPECTED_EFFORT,  # noqa: E402
                            EXPECTED_MODEL, guard_client)

PROVIDER_ID = "qa-opencode-go"
MODEL_ID = f"{PROVIDER_ID}:{EXPECTED_MODEL}"
TERMINAL = ("succeeded", "failed", "cancelled", "partial", "needs_review")


def _read_key(path):
    lines = Path(path).read_text(encoding="utf-8").strip().splitlines()
    return lines[0].strip() if lines else ""


def _source_db(source):
    source = Path(source)
    if source.is_dir():
        for candidate in (source / ".llmboard" / "coach.db",
                          source / "db-snapshot" / "coach.db",
                          source / "coach.db"):
            if candidate.exists():
                return candidate
    return source / "coach.db" if source.is_dir() else source


def _prepare(source, target, key):
    db = _source_db(source)
    if not db.exists():
        raise SystemExit(f"找不到中断工作区数据库: {db}")
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    (target / ".llmboard").mkdir(parents=True, exist_ok=True)
    source_bench = ROOT / "benchmarks"
    if source_bench.exists():
        shutil.copytree(source_bench, target / "benchmarks")
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    dst = sqlite3.connect(str(target / ".llmboard" / "coach.db"))
    src.backup(dst)
    dst.close()
    src.close()
    providers = [{
        "id": PROVIDER_ID, "name": "OpenCode Go (QA)", "kind": "opencode-go",
        "base_url": EXPECTED_BASE_URL, "key": "",
        "catalog": [{"id": EXPECTED_MODEL, "name": "DeepSeek V4.1 Flash 1017",
                     "efforts": ["low", "high", "max"]}],
        "models": [EXPECTED_MODEL]}]
    (target / ".llmboard" / "ai-providers.json").write_text(
        json.dumps(providers, ensure_ascii=False, indent=2), encoding="utf-8")
    studio_data = {
        "matches": {}, "attempts": [], "reports": [], "plan": None,
        "model_config": {"model": MODEL_ID, "effort": EXPECTED_EFFORT},
        "knowledge_graph_enabled": True,
    }
    (target / ".llmboard" / "ai-studio.json").write_text(
        json.dumps(studio_data, ensure_ascii=False, indent=2), encoding="utf-8")


def _usage(store, root_task_id):
    try:
        return store.subtree_usage(root_task_id)
    except Exception:                        # noqa: BLE001
        return {}


def _wait(api, task_id, timeout, label):
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        task = api.store.agent_task(task_id) or {}
        status = task.get("status") or ""
        if status != last:
            print(f"[{time.strftime('%H:%M:%S')}] {label} {status} "
                  f"usage={(task_usage(api, task_id))}", flush=True)
            last = status
        if status in TERMINAL:
            return task
        time.sleep(5)
    return api.store.agent_task(task_id)


def task_usage(api, task_id):
    task = api.store.agent_task(task_id) or {}
    usage = task.get("usage") or {}
    return {key: usage.get(key) for key in ("input", "output", "cached_input",
                                             "total_tokens", "model_calls")}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source",
                        default=str(ROOT / "qa" / "reports" /
                                    "20261214-real-l2-run2"))
    parser.add_argument("--workspace",
                        default=str(ROOT / "qa" / "reports" /
                                    "20261214-real-l3" / "workspace"))
    parser.add_argument("--out",
                        default=str(ROOT / "qa" / "reports" / "20261214-real-l3"))
    parser.add_argument("--key-file", default="opencode_api-key.txt")
    parser.add_argument("--timeout", type=int, default=7200)
    args = parser.parse_args(argv)
    key_path = Path(args.key_file)
    if not key_path.is_absolute():
        key_path = ROOT / key_path
    if not key_path.exists():
        print(f"BLOCKED: 凭据文件不存在: {key_path}")
        return 2
    key = _read_key(key_path)
    os.environ["OPENCODE_GO_API_KEY"] = key
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    target = Path(args.workspace)
    _prepare(Path(args.source), target, key)
    print(f"workspace: {target}", flush=True)
    studio = None
    try:
        hub = Hub(target, state_file=False)
        studio = hub.studio()
        api = studio.coach_api
        original_client = studio._client

        def guarded_client(config, **kwargs):
            return guard_client(original_client(config, **kwargs))

        studio._client = guarded_client
        tasks = [api.store.agent_task(row["task_id"])
                 for row in api.store.query(
                     "SELECT task_id FROM agent_tasks ORDER BY created_at")]
        author = next((task for task in tasks
                       if task and task.get("intent") == "author_course"), None)
        parent = next((task for task in tasks
                       if task and task.get("intent") == "training_plan"), None)
        if author is None or parent is None:
            raise SystemExit("工作区没有作者/父任务")
        print(f"parent={parent['task_id']} status={parent['status']}", flush=True)
        print(f"author={author['task_id']} status={author['status']} "
              f"usage={author.get('usage')}", flush=True)
        resumed = None
        if author.get("status") not in ("succeeded", "cancelled"):
            resumed = api._agent_task_resume(
                author["task_id"],
                {"model_config": {"model": MODEL_ID, "effort": EXPECTED_EFFORT}})
            print(f"resumed author run={resumed.get('run_id')}", flush=True)
        author = _wait(api, author["task_id"], args.timeout, "author")
        parent = _wait(api, parent["task_id"], min(900, args.timeout), "parent")
        checks = []

        def add(name, ok, detail=None):
            checks.append({"check": name, "status": "PASS" if ok else "FAIL",
                           "detail": detail})

        published = (author.get("result") or {}).get("published_course") or {}
        add("author_resumed", bool(resumed), resumed)
        add("author_succeeded", author.get("status") == "succeeded",
            {"status": author.get("status"), "error": author.get("error")})
        add("author_published_course", bool(published.get("course_id")), published)
        version = None
        if published.get("course_id"):
            version = api.store.course_version(
                published["course_id"], int(published.get("version") or 0))
        add("course_version_ready", bool(version)
            and version.get("status") == "ready",
            {"course_id": published.get("course_id"),
             "version": published.get("version"),
             "status": (version or {}).get("status")})
        child_results = (parent.get("result") or {}).get("child_results") or {}
        add("parent_received_child_result", author["task_id"] in child_results,
            list(child_results))
        add("parent_succeeded", parent.get("status") == "succeeded",
            {"status": parent.get("status"), "error": parent.get("error")})
        trace_checks, summary, by_id, roots = agent_trace.inspect(
            agent_trace.load(target), require_model=False)
        for item in trace_checks:
            checks.append({"check": "trace:" + item["check"],
                           "status": item["status"], "detail": item["detail"]})
        failed = [item for item in checks if item["status"] != "PASS"]
        result = {
            "status": "PASS" if not failed else "FAIL",
            "source": str(args.source), "workspace": str(target),
            "parent": {"task_id": parent["task_id"], "status": parent["status"],
                       "goal": parent.get("goal"), "usage": parent.get("usage"),
                       "result_keys": sorted(parent.get("result") or {})},
            "author": {"task_id": author["task_id"], "status": author["status"],
                       "goal": author.get("goal"), "usage": author.get("usage"),
                       "error": author.get("error"),
                       "published_course": published},
            "resumed_run": resumed,
            "subtree_usage": _usage(api.store, parent["task_id"]),
            "model_config": {"provider": "opencode-go", "model": EXPECTED_MODEL,
                             "effort": EXPECTED_EFFORT},
            "checks": checks, "trace_summary": summary,
        }
        (out / "real-l3.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        (out / "task-tree.json").write_text(
            json.dumps({"roots": roots, "tasks": list(by_id.values())},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        with (out / "timeline.jsonl").open("w", encoding="utf-8") as handle:
            for event in agent_trace.timeline(agent_trace.load(target)):
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        print(f"status: {result['status']}")
        for item in checks:
            print(f"  {item['status']:4} {item['check']}")
        print(f"evidence: {out}")
        return 0 if result["status"] == "PASS" else 1
    finally:
        try:
            if studio is not None:
                studio.coach_api.close()
        except Exception:                    # noqa: BLE001
            pass
        # 落盘配置里的 key 始终为空; 环境变量只在本进程内有效。
        providers_path = target / ".llmboard" / "ai-providers.json"
        if providers_path.exists():
            rows = json.loads(providers_path.read_text(encoding="utf-8"))
            for row in rows:
                row["key"] = ""
            providers_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2),
                                      encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
