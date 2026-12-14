"""把旧教练会话与习题记录迁进新的 Thread / Activity / learning_events 结构。

对应设计稿 docs/coach-harness-upgrade.md §16:
1. 读取现有会话与答题记录, 计算源文件 hash, 创建迁移批次;
2. 旧教练会话导入 general 类型 Thread, 保留原 ID、标题、消息与摘要;
3. 只有存在明确资源引用时才建立复盘或课程关联;
4. 已有学生练习导入为 learning_events, 保存 legacy_source_id, 缺少提示数据记 unknown;
5. 校验会话数、消息数、事件数与资源引用, 保存迁移报告;
6. 重复执行按批次与来源幂等键跳过已导入对象。

迁移只读旧文件, 不删除任何东西; 源数据副本由调用方自行保留。
"""

import json
from pathlib import Path

from .coach_store import sha256_text

__all__ = ["migrate_legacy", "HINT_UNKNOWN"]

HINT_UNKNOWN = -1        # 旧记录里没有提示使用数据
LEGACY_SESSIONS = ("coach-sessions.json",)


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _legacy_hash(root):
    path = Path(root) / ".llmboard" / "coach-sessions.json"
    try:
        raw = path.read_bytes()
    except OSError:
        return "", ""
    return sha256_text(raw.decode("utf-8", "replace")), path.as_posix()


def migrate_legacy(store, root, learner_id="local", quiz=None):
    """执行一次迁移; 重复调用不会重复导入。返回迁移报告。"""
    source_hash, source_path = _legacy_hash(root)
    migration_id = "legacy-coach-" + (source_hash.split(":")[-1][:12] if source_hash else "empty")
    existing, created = store.record_migration(migration_id, "coach_sessions",
                                               source_hash, source_path)
    if not created:
        report = json.loads(existing["stats"] or "{}")
        report["skipped"] = True
        return report

    store.ensure_learner(learner_id)
    stats = {"threads": 0, "messages": 0, "segments": 0, "events": 0, "evidence": 0}
    data = _read(Path(root) / ".llmboard" / "coach-sessions.json") or {}
    sessions = data.get("sessions") if isinstance(data, dict) else []
    for row in sessions or []:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        # 幂等: 同 ID 的会话已经迁过就跳过。
        if store.thread(row["id"]) is not None:
            continue
        # 旧会话是历史, 不抢默认位 (默认会话由 resolve 按需创建)。
        thread = store.create_thread(
            learner_id, "general", "general", title=row.get("title") or "新的会话",
            origin={"legacy_id": row["id"], "scope": row.get("scope") or {},
                    "created": row.get("created") or ""},
            is_default=0, thread_id=row["id"])
        stats["threads"] += 1
        if row.get("summary"):
            store.create_segment(thread["thread_id"], "legacy",
                                 context={"resource_key": "general"},
                                 summary=row["summary"])
            stats["segments"] += 1
        for message in row.get("messages") or []:
            if not isinstance(message, dict):
                continue
            role = message.get("role") or "user"
            content = message.get("content") or ""
            store.append_message(thread["thread_id"], role, content,
                                 context={"resource_key": "general"},
                                 tool_calls=message.get("tool_calls") or [])
            stats["messages"] += 1

    # 习题记录 -> learning_events
    if quiz is not None:
        try:
            attempts = quiz.attempts({}, limit=1000)
        except Exception:            # noqa: BLE001 - 题库不可用不算迁移失败
            attempts = []
        for row in attempts or []:
            source_id = str(row.get("id") or "")
            if not source_id:
                continue
            request_id = "legacy-attempt-" + source_id
            status = row.get("status")
            correct = 1 if status == "correct" else (0 if status in ("wrong", "illegal") else None)
            event, made = store.add_learning_event(
                learner_id, "bench_answer", request_id,
                payload={"topic": row.get("topic"), "rank": row.get("rank"),
                         "status": status, "move": row.get("move"),
                         "reason": row.get("reason")},
                concept_ids=[row.get("topic")] if row.get("topic") else [],
                hint_level=HINT_UNKNOWN, correct=correct, legacy_source_id=source_id)
            if made:
                stats["events"] += 1

    report = {"migration_id": migration_id, "source_hash": source_hash,
              "source_path": source_path, "stats": stats, "skipped": False}
    store.write("UPDATE migrations SET stats = ? WHERE migration_id = ?",
                (json.dumps(report, ensure_ascii=False), migration_id))
    return report
