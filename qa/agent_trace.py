"""任务树、事件与发布账本核对 (计划 §3.1/§3.5/§5.1)。

从隔离测试工作区的 .llmboard/coach.db 只读构建:
    task-tree.json  父子任务与 Run 链
    timeline.jsonl  按事件序号/时间排列的事件
    checks.json     委派真实性、重复写入、预算、模型与发布一致性

用法:
    python -X utf8 qa/agent_trace.py --root <测试工作区> --out qa/reports/<run-id>
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

JSON_COLUMNS = {
    "agent_tasks": ("constraints", "deliverables", "source_context_ref",
                    "completion_checks", "allowed_effects", "plan", "findings",
                    "open_questions", "budget", "usage", "result"),
    "runs": ("model_config", "budget", "usage", "checkpoint"),
    "tool_operations": ("args", "result"),
    "agent_publications": ("result",),
    "agent_task_events": ("payload",),
    "run_events": ("payload",),
    "model_call_ledger": ("usage",),
}

TERMINAL = ("succeeded", "failed", "cancelled", "partial", "needs_review")


def _rows(conn, sql, args=()):
    try:
        return [dict(row) for row in conn.execute(sql, args).fetchall()]
    except sqlite3.Error:
        return []


def _decode(table, row):
    out = dict(row)
    for key in JSON_COLUMNS.get(table, ()):
        value = out.get(key)
        if isinstance(value, str):
            try:
                out[key] = json.loads(value)
            except ValueError:
                pass
    return out


def load(root):
    path = Path(root) / ".llmboard" / "coach.db"
    if not path.exists():
        raise SystemExit(f"找不到工作区数据库: {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    data = {}
    for table in ("agent_tasks", "runs", "agent_task_events", "run_events",
                  "tool_operations", "agent_publications",
                  "task_budget_reservations", "model_call_ledger",
                  "course_versions"):
        data[table] = [_decode(table, row) for row in
                       _rows(conn, f"SELECT * FROM {table}")]
    conn.close()
    providers = {}
    providers_path = Path(root) / ".llmboard" / "ai-providers.json"
    if providers_path.exists():
        try:
            rows = json.loads(providers_path.read_text(encoding="utf-8"))
            for row in rows if isinstance(rows, list) else []:
                if isinstance(row, dict) and row.get("id"):
                    providers[str(row["id"])] = str(row.get("kind") or "")
        except (ValueError, OSError):
            providers = {}
    data["providers"] = providers
    return data


def build_tree(tasks):
    by_id = {task["task_id"]: {**task, "children": []} for task in tasks}
    roots = []
    for task in by_id.values():
        parent = by_id.get(task.get("parent_task_id") or "")
        if parent is None:
            roots.append(task)
        else:
            parent["children"].append(task)
    return by_id, roots


def check_model(run, require_model, provider_kinds=None,
                expected_kind="opencode-go", expected_model="deepseek-v4.1-flash",
                expected_effort="max"):
    config = run.get("model_config") or {}
    model = str(config.get("model") or "")
    effort = str(config.get("effort") or "")
    provider, _, name = model.partition(":")
    kind = (provider_kinds or {}).get(provider, provider)
    if require_model:
        return (kind == expected_kind and name == expected_model
                and effort == expected_effort)
    return True


def inspect(data, require_model=False, expected_kind="opencode-go",
            expected_model="deepseek-v4.1-flash", expected_effort="max"):
    tasks = data["agent_tasks"]
    runs = data["runs"]
    by_id, roots = build_tree(tasks)
    checks = []

    def add(name, ok, detail=None):
        checks.append({"check": name, "status": "PASS" if ok else "FAIL",
                       "detail": detail})

    orphan = [task["task_id"] for task in tasks
              if task.get("parent_task_id")
              and task["parent_task_id"] not in by_id]
    add("parent_task_exists", not orphan, {"orphans": orphan})

    active = {row["task_id"]: row for row
              in data["task_budget_reservations"]
              if row.get("status") == "active"}
    leaked = [task["task_id"] for task in tasks
              if task.get("status") in TERMINAL and task["task_id"] in active]
    add("terminal_tasks_release_budget", not leaked,
        {"tasks_with_active_reservation": leaked})

    duplicate_ops = _rows_dup(data["tool_operations"])
    add("tool_operation_idempotency_key_unique", not duplicate_ops,
        {"duplicates": duplicate_ops})

    running_without_run = [
        task["task_id"] for task in tasks
        if task.get("status") == "running" and not task.get("current_run_id")]
    add("running_tasks_have_current_run", not running_without_run,
        {"tasks": running_without_run})

    missing_run_rows = [
        run["run_id"] for run in runs
        if run.get("task_id") and run["task_id"] not in by_id]
    add("runs_belong_to_existing_tasks", not missing_run_rows,
        {"runs": missing_run_rows})

    bad_models = []
    if require_model:
        for run in runs:
            if run.get("model_config") and not check_model(
                    run, True, data.get("providers"), expected_kind,
                    expected_model, expected_effort):
                bad_models.append({"run_id": run["run_id"],
                                   "task_id": run.get("task_id"),
                                   "model_config": run.get("model_config")})
    add("model_and_effort_pinned", not bad_models, {"runs": bad_models})

    versions = {(row["course_id"], int(row["version"])): row
                for row in data["course_versions"]}
    bad_publications = []
    duplicate_publications = []
    seen = {}
    for pub in data["agent_publications"]:
        key = (pub.get("course_id"), int(pub.get("version") or 0))
        if pub.get("status") == "committed":
            if key not in versions or versions[key].get("status") != "ready":
                bad_publications.append(
                    {"publication_id": pub["publication_id"], "course": key,
                     "course_version_state": (versions.get(key) or {}).get("status")})
            seen[key] = seen.get(key, 0) + 1
    for key, count in seen.items():
        if count > 1:
            duplicate_publications.append({"course": key, "count": count})
    add("committed_publications_have_ready_version", not bad_publications,
        {"publications": bad_publications})
    add("course_version_committed_once", not duplicate_publications,
        {"duplicates": duplicate_publications})

    pending = [pub["publication_id"] for pub in data["agent_publications"]
               if pub.get("status") == "prepared"
               and (by_id.get(pub.get("task_id")) or {}).get("status") in TERMINAL]
    add("terminal_tasks_have_no_prepared_publication", not pending,
        {"publications": pending})

    active_states = ("queued", "running", "waiting_task", "waiting_user")
    terminal_roots = [task for task in tasks
                      if not task.get("parent_task_id")
                      and task.get("status") in TERMINAL]
    orphan_active = []
    for root in terminal_roots:
        for task in tasks:
            cursor = task
            seen = set()
            while cursor and cursor.get("parent_task_id") and cursor["task_id"] not in seen:
                seen.add(cursor["task_id"])
                if cursor["parent_task_id"] == root["task_id"]:
                    if task.get("status") in active_states:
                        orphan_active.append(task["task_id"])
                    break
                cursor = by_id.get(cursor["parent_task_id"])
    add("terminal_tree_has_no_active_descendant", not orphan_active,
        {"tasks": sorted(set(orphan_active))})

    # 每个任务的 Run 链: 可用于人工核对“恰好接续一次”。
    run_chains = {}
    for run in runs:
        if run.get("task_id"):
            run_chains.setdefault(run["task_id"], []).append({
                "run_id": run["run_id"], "parent_run_id": run.get("parent_run_id"),
                "status": run.get("status"), "role": run.get("role"),
                "created_at": run.get("created_at")})
    updates = {}
    for event in data["agent_task_events"]:
        if event.get("type") == "task.updated" \
                and (event.get("payload") or {}).get("status") == "running":
            updates[event["task_id"]] = updates.get(event["task_id"], 0) + 1
    summary = {
        "task_count": len(tasks),
        "root_count": len(roots),
        "run_count": len(runs),
        "publication_count": len(data["agent_publications"]),
        "unknown_usage_calls": sum(
            1 for row in data["model_call_ledger"]
            if str(row.get("status") or "") == "unknown"),
        "tasks_started_running_events": updates,
        "run_chains": run_chains,
    }
    return checks, summary, by_id, roots


def _rows_dup(operations):
    seen = {}
    for row in operations:
        key = row.get("idempotency_key") or ""
        if key:
            seen.setdefault(key, []).append(row["operation_id"])
    return [{"idempotency_key": key, "operations": ids}
            for key, ids in seen.items() if len(ids) > 1]


def timeline(data):
    events = []
    for event in data["agent_task_events"]:
        events.append({"source": "agent_task", "task_id": event["task_id"],
                       "seq": event.get("seq"), "type": event.get("type"),
                       "created_at": event.get("created_at"),
                       "payload": event.get("payload")})
    for event in data["run_events"]:
        events.append({"source": "run", "run_id": event.get("run_id"),
                       "seq": event.get("seq"), "type": event.get("type"),
                       "created_at": event.get("created_at"),
                       "payload": event.get("payload")})
    events.sort(key=lambda item: (str(item.get("created_at") or ""),
                                  item["source"],
                                  int(item.get("seq") or 0)))
    return events


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, help="隔离测试工作区")
    parser.add_argument("--out", default="", help="输出目录 (默认 <root>/qa-trace)")
    parser.add_argument("--require-model", action="store_true",
                        help="要求每次带任务的 Run 都是 opencode-go/deepseek-v4.1-flash/max")
    args = parser.parse_args(argv)
    data = load(args.root)
    checks, summary, by_id, roots = inspect(data, args.require_model)
    out = Path(args.out) if args.out else Path(args.root) / "qa-trace"
    out.mkdir(parents=True, exist_ok=True)
    (out / "task-tree.json").write_text(json.dumps(
        {"roots": roots, "tasks": list(by_id.values())},
        ensure_ascii=False, indent=2), encoding="utf-8")
    with (out / "timeline.jsonl").open("w", encoding="utf-8") as handle:
        for event in timeline(data):
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    failed = [item for item in checks if item["status"] != "PASS"]
    result = {"checks": checks, "summary": summary,
              "status": "FAIL" if failed else "PASS"}
    (out / "checks.json").write_text(json.dumps(
        result, ensure_ascii=False, indent=2), encoding="utf-8")
    for item in checks:
        print(f"{item['status']:4} {item['check']}")
    print(f"trace: {out}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
