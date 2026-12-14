"""真实模型 L2: 缺课委派 → 作者发布 → 主教练接续 (计划 §3.3)。

在隔离工作区用 OpenCode Go 的 deepseek-v4.1-flash + effort=max 跑一次后端
链路, 不启动浏览器。所有模型请求在发送前经 qa.model_guard 拦截; 失败时保留
任务树、时间线与脱敏证据。

用法:
    python -X utf8 qa/e2e/real_l2.py --key-file opencode_api-key.txt --timeout 900
    python -X utf8 qa/e2e/real_l2.py --resume <上一轮报告目录>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from llmboard.ai import PROVIDER_KINDS                    # noqa: E402
from llmboard.server import Hub                          # noqa: E402
from qa import agent_trace                               # noqa: E402
from qa.model_guard import guard_client                  # noqa: E402

MESSAGE = (
    "我刚学围棋，请安排三天学习打吃与逃气，每天 15 分钟。"
    "缺课就请课程作者制作一节可操作的短课，再给我配两道练习。")
TERMINAL = ("succeeded", "failed", "cancelled", "partial", "needs_review")


def _read_key(path):
    lines = Path(path).read_text(encoding="utf-8").strip().splitlines()
    return lines[0].strip() if lines else ""


def _provider_key(provider_id, kind):
    """从环境或本机 provider 配置取 key; 不打印、不写进证据目录。"""
    env_name = "DEEPSEEK_API_KEY" if kind == "deepseek" else "OPENCODE_GO_API_KEY"
    key = os.environ.get(env_name) or ""
    if key:
        return key
    source = ROOT / ".llmboard" / "ai-providers.json"
    if source.exists():
        try:
            rows = json.loads(source.read_text(encoding="utf-8"))
            for row in rows if isinstance(rows, list) else []:
                if row.get("id") == provider_id or row.get("kind") == kind:
                    key = str(row.get("key") or "").strip()
                    if key:
                        return key
        except (ValueError, OSError):
            pass
    if kind == "opencode-go":
        fallback = ROOT / "opencode_api-key.txt"
        if fallback.exists():
            return _read_key(fallback)
    return ""


def _prepare(root, key, provider_id, kind, model, effort):
    (root / ".llmboard").mkdir(parents=True, exist_ok=True)
    source = ROOT / "benchmarks"
    if source.exists():
        shutil.copytree(source, root / "benchmarks")
    spec = PROVIDER_KINDS[kind]
    catalog = [row for row in (spec.get("catalog") or [])
               if row.get("id") == model]
    if not catalog:
        catalog = [{"id": model, "name": model,
                    "efforts": list(spec.get("efforts") or ["none"])}]
    providers = [{
        "id": provider_id, "name": spec["label"],
        "kind": kind, "base_url": spec["base_url"], "key": "",
        "catalog": catalog, "models": [model]}]
    (root / ".llmboard" / "ai-providers.json").write_text(
        json.dumps(providers, ensure_ascii=False, indent=2), encoding="utf-8")
    studio_data = {
        "matches": {}, "attempts": [], "reports": [], "plan": None,
        "model_config": {"model": f"{provider_id}:{model}", "effort": effort},
        "knowledge_graph_enabled": True,
    }
    (root / ".llmboard" / "ai-studio.json").write_text(
        json.dumps(studio_data, ensure_ascii=False, indent=2), encoding="utf-8")


def _tree_rows(store):
    """按创建顺序返回已解码的任务行 (store.query 的 JSON 字段是字符串)。"""
    rows = store.query("SELECT task_id FROM agent_tasks ORDER BY created_at ASC")
    out = []
    for row in rows:
        task = store.agent_task(row["task_id"])
        if task is not None:
            out.append(task)
    return out


def _usage(store, root_task_id):
    try:
        return store.subtree_usage(root_task_id)
    except Exception:                        # noqa: BLE001
        return {}


def _wait(api, root_task_id, timeout):
    deadline = time.monotonic() + timeout
    timeline = []
    last = ""
    while time.monotonic() < deadline:
        task = api.store.agent_task(root_task_id) or {}
        status = task.get("status") or ""
        children = [row for row in _tree_rows(api.store)
                    if row.get("parent_task_id") == root_task_id]
        marker = (status, tuple(sorted(child.get("status") or "" for child in children)))
        if marker != last:
            timeline.append({"at": time.strftime("%H:%M:%S"), "root": status,
                             "children": [{"task_id": row["task_id"],
                                           "status": row["status"],
                                           "goal": row["goal"][:80]}
                                          for row in children],
                             "usage": _usage(api.store, root_task_id)})
            last = marker
            print(f"[{timeline[-1]['at']}] root={status} "
                  f"children={[(c['status'], c['goal'][:24]) for c in timeline[-1]['children']]}")
        if status in TERMINAL:
            return task, children, timeline
        time.sleep(3)
    return api.store.agent_task(root_task_id), children, timeline


def _assertions(store, root_task, children):
    checks = []

    def add(name, ok, detail=None):
        checks.append({"check": name, "status": "PASS" if ok else "FAIL",
                       "detail": detail})

    add("root_task_created", bool(root_task), root_task.get("task_id") if root_task else None)
    add("author_child_created", bool(children),
        [{"task_id": row["task_id"], "status": row["status"],
          "parent": row.get("parent_task_id")} for row in children])
    published = {}
    for child in children:
        published = (child.get("result") or {}).get("published_course") or published
    root_result = (root_task or {}).get("result") or {}
    child_results = root_result.get("child_results") or {}
    add("parent_has_child_result", bool(child_results), list(child_results))
    add("child_published_course", bool(published.get("course_id")), published)
    if published.get("course_id"):
        version = store.course_version(published["course_id"],
                                       int(published.get("version") or 0))
        add("course_version_ready", bool(version)
            and version.get("status") == "ready",
            {"course_id": published["course_id"],
             "version": published.get("version"),
             "status": (version or {}).get("status")})
    add("root_task_succeeded", bool(root_task)
        and root_task.get("status") == "succeeded",
        {"status": (root_task or {}).get("status"),
         "error": (root_task or {}).get("error")})
    return checks


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider-id", default="deepseek")
    parser.add_argument("--provider-kind", default="deepseek",
                        choices=sorted(PROVIDER_KINDS))
    parser.add_argument("--model", default="deepseek-flash")
    parser.add_argument("--effort", default="max")
    parser.add_argument("--key-file", default="")
    parser.add_argument("--timeout", type=int, default=7200)
    parser.add_argument("--keep", action="store_true",
                        help="保留临时工作区 (默认删除)")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)
    key = ""
    if args.key_file:
        key_path = Path(args.key_file)
        if not key_path.is_absolute():
            key_path = ROOT / key_path
        if key_path.exists():
            key = _read_key(key_path)
    if not key:
        key = _provider_key(args.provider_id, args.provider_kind)
    if not key:
        print("BLOCKED: 没有可用的提供商凭据")
        return 2
    env_name = "DEEPSEEK_API_KEY" if args.provider_kind == "deepseek" \
        else "OPENCODE_GO_API_KEY"
    os.environ[env_name] = key
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-real-l2"
    out = Path(args.out) if args.out else ROOT / "qa" / "reports" / run_id
    out.mkdir(parents=True, exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix="mygo-l2-"))
    print(f"workspace: {temp}")
    studio = None
    try:
        _prepare(temp, key, args.provider_id, args.provider_kind,
                 args.model, args.effort)
        hub = Hub(temp, state_file=False)
        studio = hub.studio()
        api = studio.coach_api
        original_client = studio._client
        policy = {"provider_kind": args.provider_kind,
                  "base_url": PROVIDER_KINDS[args.provider_kind]["base_url"],
                  "model": args.model, "effort": args.effort}

        def guarded_client(config, **kwargs):
            return guard_client(original_client(config, **kwargs), **policy)

        studio._client = guarded_client
        thread = api.store.create_thread(
            "local", "general", "general", title="L2 真实验收", is_default=1)
        request_id = "l2-" + uuid.uuid4().hex[:12]
        packet = api._create_run({
            "request_id": request_id, "thread_id": thread["thread_id"],
            "message": MESSAGE})
        root_task_id = packet.get("task_id")
        print(f"run={packet.get('run_id')} task={root_task_id}")
        if not root_task_id:
            root_task = api.store.agent_task("")
            result = {"status": "FAIL", "error": "消息没有创建根任务",
                      "packet": packet, "message": MESSAGE}
            (out / "real-l2.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            return 1
        root_task, children, timeline = _wait(api, root_task_id, args.timeout)
        checks = _assertions(api.store, root_task, children)
        trace_checks, summary, by_id, roots = agent_trace.inspect(
            agent_trace.load(temp), require_model=True,
            expected_kind=args.provider_kind, expected_model=args.model,
            expected_effort=args.effort)
        for item in trace_checks:
            checks.append({"check": "trace:" + item["check"],
                           "status": item["status"], "detail": item["detail"]})
        failed = [item for item in checks if item["status"] != "PASS"]
        result = {
            "status": "PASS" if not failed else "FAIL",
            "run_id": run_id, "request_id": request_id, "message": MESSAGE,
            "task_id": root_task_id,
            "root_task": {"status": root_task.get("status"),
                          "goal": root_task.get("goal"),
                          "error": root_task.get("error"),
                          "usage": root_task.get("usage"),
                          "result_keys": sorted(root_task.get("result") or {})},
            "children": [{"task_id": row["task_id"], "status": row["status"],
                          "goal": row["goal"], "error": row["error"],
                          "usage": row["usage"],
                          "result_keys": sorted(row.get("result") or {})}
                         for row in children],
            "subtree_usage": _usage(api.store, root_task_id),
            "model_config": {"provider": args.provider_kind,
                             "provider_id": args.provider_id,
                             "model": args.model, "effort": args.effort},
            "timeline": timeline,
            "checks": checks,
            "trace_summary": summary,
            "workspace": str(temp),
        }
        (out / "real-l2.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        (out / "task-tree.json").write_text(
            json.dumps({"roots": roots, "tasks": list(by_id.values())},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        with (out / "timeline.jsonl").open("w", encoding="utf-8") as handle:
            for event in agent_trace.timeline(agent_trace.load(temp)):
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        print(f"status: {result['status']}")
        for item in checks:
            print(f"  {item['status']:4} {item['check']}")
        print(f"evidence: {out}")
        return 0 if result["status"] == "PASS" else 1
    finally:
        try:
            studio.coach_api.close()
        except Exception:                    # noqa: BLE001
            pass
        if not args.keep:
            shutil.rmtree(temp, ignore_errors=True)
        else:
            print(f"kept workspace: {temp}")


if __name__ == "__main__":
    raise SystemExit(main())
