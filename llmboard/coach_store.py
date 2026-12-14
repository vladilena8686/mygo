"""教练工作区的结构化存储: SQLite 表、ID 生成、ContextRef 与错误码。

设计来自 docs/coach-harness-upgrade.md §3 / §12 / §13:
- 关系固定为 Learner → Workspace → Threads, Thread → Segments / Runs / Activities;
  Enrollment 把课程版本、课堂 Thread 和学习进度绑在一起。
- 结构化元数据放 SQLite (.llmboard/coach.db), 课程正文、SGF 与大素材走版本化文件。
- 每个线程用独立连接 (threading.local), 开启 foreign_keys 与 WAL。

本模块只管数据, 不做业务判断; 会话路由在 coach_context, 执行在 coach_runtime。
"""

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path

__all__ = ["CoachStore", "CoachError", "ERROR_CODES", "context_ref",
           "new_id", "now_ts", "sha256_text", "sha256_json"]

# §13: 机器可读错误码
ERROR_CODES = (
    "context_stale",        # 旧局面的教学动作无法直接应用到新局面
    "resource_missing",     # 引用的资源不存在
    "revision_conflict",    # 乐观并发检查失败
    "budget_exhausted",     # 输出/步骤预算用尽
    "provider_error",       # 模型提供商报错
    "validation_failed",    # 产物验证不通过
    "run_interrupted",      # 运行中断, 可从检查点恢复
    "invalid_request",      # 请求参数无效 (如游标不是整数)
    "feature_disabled",     # 功能开关关闭 (如知识图谱默认关闭未启用)
)

# ContextRef 允许出现的字段 (资源定位与版本)
# list[str] 字段 (selected_coords) 给多选作答/指点用: 不能压成最后一个坐标 (§7.1)。
CONTEXT_FIELDS = {
    "enrollment_id": str,
    "course_id": str,
    "course_version": int,
    "lesson_id": str,
    "slide_id": str,
    "board_id": str,
    "board_revision": int,
    "record_id": str,
    "move_number": int,
    "position_hash": str,
    "selected_coord": str,
    "selected_coords": list,
    "interaction_id": str,
    "step_index": int,
    "attempt_id": str,
    "branch_id": str,
    "game_id": str,
    "report_id": str,
    "practice_session_id": str,
    "practice_state": str,
    "unit_id": str,
    "question_id": str,
    "resource_key": str,
}

CONTEXT_LIST_MAX = 36           # 多选坐标上限 (防超长上下文)

SCHEMA = """
CREATE TABLE IF NOT EXISTS learners (
    learner_id   TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    preferences  TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS threads (
    thread_id        TEXT PRIMARY KEY,
    learner_id       TEXT NOT NULL,
    kind             TEXT NOT NULL DEFAULT 'general',
    resource_key     TEXT NOT NULL DEFAULT 'general',
    title            TEXT NOT NULL DEFAULT '',
    is_default       INTEGER NOT NULL DEFAULT 1,
    parent_thread_id TEXT,
    status           TEXT NOT NULL DEFAULT 'active',
    origin           TEXT NOT NULL DEFAULT '{}',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS threads_default
    ON threads(learner_id, resource_key) WHERE is_default = 1;
CREATE INDEX IF NOT EXISTS threads_resource ON threads(learner_id, resource_key);

CREATE TABLE IF NOT EXISTS segments (
    segment_id  TEXT PRIMARY KEY,
    thread_id   TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'lesson',
    context_ref TEXT NOT NULL DEFAULT '{}',
    summary     TEXT NOT NULL DEFAULT '',
    compacted_seq INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS segments_thread ON segments(thread_id);

CREATE TABLE IF NOT EXISTS messages (
    message_id  TEXT PRIMARY KEY,
    thread_id   TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    role        TEXT NOT NULL,
    content     TEXT NOT NULL DEFAULT '',
    context_ref TEXT NOT NULL DEFAULT '{}',
    tool_calls  TEXT NOT NULL DEFAULT '[]',
    run_id      TEXT,
    tool_call_id TEXT NOT NULL DEFAULT '',
    reasoning   TEXT,
    created_at  TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS messages_seq ON messages(thread_id, seq);

CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    thread_id     TEXT NOT NULL,
    task_id       TEXT,
    activity_id   TEXT,
    role          TEXT NOT NULL DEFAULT 'coach',
    backend       TEXT NOT NULL DEFAULT 'api',
    model_config  TEXT NOT NULL DEFAULT '{}',
    status        TEXT NOT NULL DEFAULT 'queued',
    parent_run_id TEXT,
    budget        TEXT NOT NULL DEFAULT '{}',
    usage         TEXT NOT NULL DEFAULT '{}',
    checkpoint    TEXT NOT NULL DEFAULT '{}',
    error         TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_thread ON runs(thread_id, created_at);

CREATE TABLE IF NOT EXISTS run_events (
    run_id    TEXT NOT NULL,
    seq       INTEGER NOT NULL,
    type      TEXT NOT NULL,
    payload   TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
);

CREATE TABLE IF NOT EXISTS tool_operations (
    operation_id   TEXT PRIMARY KEY,
    run_id         TEXT NOT NULL,
    thread_id      TEXT NOT NULL,
    name           TEXT NOT NULL,
    args           TEXT NOT NULL DEFAULT '{}',
    status         TEXT NOT NULL DEFAULT 'pending',
    result         TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT UNIQUE,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tool_ops_run ON tool_operations(run_id);

CREATE TABLE IF NOT EXISTS activities (
    activity_id        TEXT PRIMARY KEY,
    parent_activity_id TEXT,
    thread_id          TEXT NOT NULL,
    enrollment_id      TEXT,
    kind               TEXT NOT NULL DEFAULT 'lesson',
    state              TEXT NOT NULL DEFAULT 'ready',
    revision           INTEGER NOT NULL DEFAULT 1,
    payload            TEXT NOT NULL DEFAULT '{}',
    return_context_ref TEXT NOT NULL DEFAULT '{}',
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS activities_thread ON activities(thread_id);

CREATE TABLE IF NOT EXISTS enrollments (
    enrollment_id  TEXT PRIMARY KEY,
    learner_id     TEXT NOT NULL,
    course_id      TEXT NOT NULL,
    course_version INTEGER NOT NULL,
    thread_id      TEXT NOT NULL,
    state          TEXT NOT NULL DEFAULT 'active',
    progress       TEXT NOT NULL DEFAULT '{}',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS enrollments_learner ON enrollments(learner_id, course_id);

CREATE TABLE IF NOT EXISTS learning_events (
    event_id      TEXT PRIMARY KEY,
    request_id    TEXT NOT NULL UNIQUE,
    learner_id    TEXT NOT NULL,
    activity_id   TEXT,
    kind          TEXT NOT NULL,
    payload       TEXT NOT NULL DEFAULT '{}',
    evidence_refs TEXT NOT NULL DEFAULT '[]',
    concept_ids   TEXT NOT NULL DEFAULT '[]',
    hint_level    INTEGER NOT NULL DEFAULT 0,
    correct       INTEGER,
    seen_before   INTEGER NOT NULL DEFAULT 0,
    legacy_source_id TEXT,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS learning_events_learner ON learning_events(learner_id, created_at);

CREATE TABLE IF NOT EXISTS concept_progress (
    learner_id        TEXT NOT NULL,
    concept_id        TEXT NOT NULL,
    attempts          INTEGER NOT NULL DEFAULT 0,
    first_correct     INTEGER NOT NULL DEFAULT 0,
    hints             INTEGER NOT NULL DEFAULT 0,
    seen              INTEGER NOT NULL DEFAULT 0,
    transfer_attempts INTEGER NOT NULL DEFAULT 0,
    transfer_correct  INTEGER NOT NULL DEFAULT 0,
    last_practiced    TEXT,
    updated_at        TEXT NOT NULL,
    PRIMARY KEY (learner_id, concept_id)
);

CREATE TABLE IF NOT EXISTS course_versions (
    course_id     TEXT NOT NULL,
    version       INTEGER NOT NULL,
    status        TEXT NOT NULL DEFAULT 'draft',
    manifest_hash TEXT NOT NULL DEFAULT '',
    title         TEXT NOT NULL DEFAULT '',
    files         TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (course_id, version)
);

CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id     TEXT NOT NULL,
    version         INTEGER NOT NULL,
    kind            TEXT NOT NULL DEFAULT '',
    path            TEXT NOT NULL DEFAULT '',
    content_hash    TEXT NOT NULL DEFAULT '',
    producer_run_id TEXT,
    meta            TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL,
    PRIMARY KEY (artifact_id, version)
);

CREATE TABLE IF NOT EXISTS evidence (
    evidence_id   TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    resource_ref  TEXT NOT NULL DEFAULT '',
    content_hash  TEXT NOT NULL DEFAULT '',
    verification  TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS review_items (
    item_id    TEXT PRIMARY KEY,
    kind       TEXT NOT NULL DEFAULT 'evidence',
    ref        TEXT NOT NULL DEFAULT '',
    level      TEXT NOT NULL DEFAULT 'draft',
    title      TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '{}',
    status     TEXT NOT NULL DEFAULT 'pending',
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS review_items_status ON review_items(status);

CREATE TABLE IF NOT EXISTS harness_tasks (
    task_id       TEXT PRIMARY KEY,
    kind          TEXT NOT NULL DEFAULT 'course_revision',
    title         TEXT NOT NULL DEFAULT '',
    payload       TEXT NOT NULL DEFAULT '{}',
    status        TEXT NOT NULL DEFAULT 'pending',
    lease_owner   TEXT NOT NULL DEFAULT '',
    lease_expires REAL NOT NULL DEFAULT 0,
    revision      INTEGER NOT NULL DEFAULT 1,
    result        TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS harness_tasks_status ON harness_tasks(status);

CREATE TABLE IF NOT EXISTS harness_ops (
    operation_id TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL,
    owner        TEXT NOT NULL DEFAULT '',
    kind         TEXT NOT NULL DEFAULT 'submit',
    args         TEXT NOT NULL DEFAULT '{}',
    result       TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS harness_ops_task ON harness_ops(task_id);

CREATE TABLE IF NOT EXISTS agent_tasks (
    task_id            TEXT PRIMARY KEY,
    learner_id         TEXT NOT NULL DEFAULT 'local',
    thread_id          TEXT NOT NULL,
    parent_task_id     TEXT,
    intent             TEXT NOT NULL DEFAULT 'answer',
    goal               TEXT NOT NULL DEFAULT '',
    constraints        TEXT NOT NULL DEFAULT '{}',
    deliverables       TEXT NOT NULL DEFAULT '[]',
    source_context_ref TEXT NOT NULL DEFAULT '{}',
    completion_checks  TEXT NOT NULL DEFAULT '[]',
    allowed_effects    TEXT NOT NULL DEFAULT '[]',
    plan               TEXT NOT NULL DEFAULT '[]',
    findings           TEXT NOT NULL DEFAULT '[]',
    open_questions     TEXT NOT NULL DEFAULT '[]',
    status             TEXT NOT NULL DEFAULT 'queued',
    revision           INTEGER NOT NULL DEFAULT 1,
    current_run_id     TEXT,
    budget             TEXT NOT NULL DEFAULT '{}',
    usage              TEXT NOT NULL DEFAULT '{}',
    result             TEXT NOT NULL DEFAULT '{}',
    error              TEXT NOT NULL DEFAULT '',
    depth              INTEGER NOT NULL DEFAULT 0,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_tasks_thread ON agent_tasks(thread_id, created_at);
CREATE INDEX IF NOT EXISTS agent_tasks_status ON agent_tasks(status);

CREATE TABLE IF NOT EXISTS agent_task_events (
    task_id    TEXT NOT NULL,
    seq        INTEGER NOT NULL,
    type       TEXT NOT NULL,
    payload    TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    PRIMARY KEY (task_id, seq)
);

CREATE TABLE IF NOT EXISTS draft_artifacts (
    task_id          TEXT NOT NULL,
    artifact_id      TEXT NOT NULL,
    kind             TEXT NOT NULL DEFAULT '',
    revision         INTEGER NOT NULL,
    content          TEXT NOT NULL DEFAULT '{}',
    content_hash     TEXT NOT NULL DEFAULT '',
    producer_run_id  TEXT,
    source_refs      TEXT NOT NULL DEFAULT '[]',
    dependencies     TEXT NOT NULL DEFAULT '[]',
    validation_refs  TEXT NOT NULL DEFAULT '[]',
    meta             TEXT NOT NULL DEFAULT '{}',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (task_id, artifact_id, revision)
);
CREATE INDEX IF NOT EXISTS draft_artifacts_task ON draft_artifacts(task_id, artifact_id);

CREATE TABLE IF NOT EXISTS migrations (
    migration_id TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,
    source_hash  TEXT NOT NULL DEFAULT '',
    source_path  TEXT NOT NULL DEFAULT '',
    stats        TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL
);

-- ------------------------------------------------------------------
-- 精炼方案 (docs/builtin-coach-agent-refinement-plan.md) 增量表:
-- agent_publications: 课程发布的 prepared/committed 两阶段账本, 幂等键绑定
--   任务/目标资源/契约哈希/候选组装, 文件先 staging、短事务再提交 ready。
-- model_call_ledger: 按稳定 call_id 去重的模型用量账本, 支撑任务树预算;
--   无 usage 的调用记 status='unknown', 不默认免费。
-- task_budget_reservations: 子任务创建时在事务内预留父树剩余额度, 并发不超卖。
CREATE TABLE IF NOT EXISTS agent_publications (
    publication_id   TEXT PRIMARY KEY,
    task_id          TEXT NOT NULL,
    course_id        TEXT NOT NULL,
    version          INTEGER NOT NULL,
    idempotency_key  TEXT NOT NULL UNIQUE,
    contract_hash    TEXT NOT NULL DEFAULT '',
    assembled_hash   TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'prepared',
    result           TEXT NOT NULL DEFAULT '{}',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_publications_task ON agent_publications(task_id);
CREATE INDEX IF NOT EXISTS agent_publications_course ON agent_publications(course_id, version);

CREATE TABLE IF NOT EXISTS model_call_ledger (
    call_id      TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL DEFAULT '',
    root_task_id TEXT NOT NULL DEFAULT '',
    run_id       TEXT NOT NULL DEFAULT '',
    usage        TEXT,
    status       TEXT NOT NULL DEFAULT 'reported',
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS model_call_root ON model_call_ledger(root_task_id);

CREATE TABLE IF NOT EXISTS task_budget_reservations (
    task_id        TEXT PRIMARY KEY,
    root_task_id   TEXT NOT NULL DEFAULT '',
    reserved_tokens INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'active',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS task_budget_root ON task_budget_reservations(root_task_id, status);
CREATE TABLE IF NOT EXISTS learning_goals (
    goal_id        TEXT PRIMARY KEY,
    learner_id     TEXT NOT NULL,
    text           TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'active',
    enrollment_id  TEXT,
    thread_id      TEXT,
    return_context TEXT NOT NULL DEFAULT '{}',
    evidence_refs  TEXT NOT NULL DEFAULT '[]',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS learning_goals_learner
    ON learning_goals(learner_id, status, updated_at);
CREATE TABLE IF NOT EXISTS learning_plans (
    plan_id        TEXT PRIMARY KEY,
    learner_id     TEXT NOT NULL,
    goal_id        TEXT,
    revision       INTEGER NOT NULL DEFAULT 1,
    status         TEXT NOT NULL DEFAULT 'candidate',
    title          TEXT NOT NULL DEFAULT '',
    timezone       TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    start_date     TEXT NOT NULL DEFAULT '',
    daily_minutes  INTEGER NOT NULL DEFAULT 15,
    update_mode    TEXT NOT NULL DEFAULT 'confirm',
    steps          TEXT NOT NULL DEFAULT '[]',
    evidence_refs  TEXT NOT NULL DEFAULT '[]',
    source_task_id TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS learning_plans_learner
    ON learning_plans(learner_id, status, updated_at);
CREATE TABLE IF NOT EXISTS coach_plan_changes (
    plan_id TEXT PRIMARY KEY,
    base_id TEXT NOT NULL,
    base_key TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    run_id TEXT NOT NULL UNIQUE,
    reason TEXT NOT NULL,
    changed_steps TEXT NOT NULL,
    applied INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS plan_assignments (
    assignment_id TEXT PRIMARY KEY,
    plan_id       TEXT NOT NULL,
    step_id       TEXT NOT NULL,
    date          TEXT NOT NULL,
    title         TEXT NOT NULL DEFAULT '',
    purpose       TEXT NOT NULL DEFAULT 'consolidate',
    problem_ids   TEXT NOT NULL DEFAULT '[]',
    bank_hash     TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS plan_assignments_date
    ON plan_assignments(date, plan_id);
CREATE TABLE IF NOT EXISTS assignment_attempts (
    attempt_id     TEXT PRIMARY KEY,
    assignment_id  TEXT NOT NULL,
    problem_id     TEXT NOT NULL,
    request_id     TEXT NOT NULL UNIQUE,
    correct        INTEGER,
    hint_level     INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS assignment_attempts_assignment
    ON assignment_attempts(assignment_id, created_at);
CREATE TABLE IF NOT EXISTS learner_memories (
    memory_id   TEXT PRIMARY KEY,
    learner_id  TEXT NOT NULL,
    key         TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'preference',
    value       TEXT NOT NULL DEFAULT '{}',
    status      TEXT NOT NULL DEFAULT 'active',
    source      TEXT NOT NULL DEFAULT 'user',
    scope       TEXT NOT NULL DEFAULT 'ongoing',
    revision    INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS learner_memories_learner
    ON learner_memories(learner_id, status, kind);
"""


JSON_COLUMNS = {
    "learners": ("preferences",),
    "threads": ("origin",),
    "segments": ("context_ref",),
    "messages": ("context_ref", "tool_calls"),
    "runs": ("model_config", "budget", "usage", "checkpoint"),
    "run_events": ("payload",),
    "tool_operations": ("args", "result"),
    "activities": ("payload", "return_context_ref"),
    "enrollments": ("progress",),
    "learning_goals": ("return_context", "evidence_refs"),
    "learning_plans": ("steps", "evidence_refs"),
    "plan_assignments": ("problem_ids",),
    "learner_memories": ("value",),
    "learning_events": ("payload", "evidence_refs", "concept_ids"),
    "concept_progress": (),
    "course_versions": ("files",),
    "artifacts": ("meta",),
    "evidence": ("verification",),
    "review_items": ("detail",),
    "harness_tasks": ("payload", "result"),
    "harness_ops": ("args", "result"),
    "agent_tasks": ("constraints", "deliverables", "source_context_ref",
                    "completion_checks", "allowed_effects", "plan", "findings",
                    "open_questions", "budget", "usage", "result"),
    "agent_task_events": ("payload",),
    "agent_publications": ("result",),
    "model_call_ledger": ("usage",),
    "draft_artifacts": ("content", "source_refs", "dependencies",
                         "validation_refs", "meta"),
    "migrations": ("stats",),
}


def _json(value):
    """写库前统一编码: dict/list 直接 dumps, 字符串原样存。"""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


def _decode(table, row):
    """把 JSON 列还原成对象; 读出来的行直接能用, 不用调用方再 parse。"""
    if row is None:
        return None
    out = dict(row)
    for key in JSON_COLUMNS.get(table, ()):
        value = out.get(key)
        if isinstance(value, str):
            try:
                out[key] = json.loads(value)
            except ValueError:
                pass
    return out


class CoachError(Exception):
    """带机器可读 code 的教练错误。"""

    def __init__(self, code, message, **detail):
        super().__init__(message)
        self.code = code if code in ERROR_CODES else "provider_error"
        self.message = message
        self.detail = detail

    def to_dict(self):
        return {"error": self.message, "code": self.code, "detail": self.detail}


def now_ts():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def new_id(prefix):
    """§3 的对象 ID: 前缀 + 随机片段, 人眼可读且不冲突。"""
    return f"{prefix}-{secrets.token_hex(5)}"


def sha256_text(text):
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_json(value):
    return sha256_text(json.dumps(value, ensure_ascii=False, sort_keys=True))


def context_ref(value):
    """校验并归一化 ContextRef: 只保留已知字段, 类型不符直接报错。"""
    if value in (None, "", {}):
        return {}
    if not isinstance(value, dict):
        raise CoachError("context_stale", "context_ref 必须是对象")
    out = {}
    for key, item in value.items():
        if key not in CONTEXT_FIELDS:
            continue
        if item is None:
            continue
        want = CONTEXT_FIELDS[key]
        if want is int:
            if isinstance(item, bool) or not isinstance(item, int):
                raise CoachError("context_stale", f"context_ref.{key} 必须是整数")
        elif want is list:
            if not isinstance(item, (list, tuple)) or \
                    not all(isinstance(entry, str) for entry in item):
                raise CoachError("context_stale",
                                 f"context_ref.{key} 必须是字符串列表")
            item = [entry.strip().upper() for entry in item if entry.strip()]
            item = list(dict.fromkeys(item))[:CONTEXT_LIST_MAX]
            if not item:
                continue
        else:
            if not isinstance(item, str):
                raise CoachError("context_stale", f"context_ref.{key} 必须是字符串")
            item = item.strip()
            if not item:
                continue
        out[key] = item
    return out


class CoachStore:
    """教练工作区的 SQLite 存储。每个线程一条连接。"""

    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / ".llmboard" / "coach.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._all = []
        self._all_lock = threading.Lock()
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            # 旧库的 segments 没有 compacted_seq (摘要水位): 补列, 缺省 0 = 未压缩。
            columns = {row[1] for row in conn.execute("PRAGMA table_info(segments)")}
            if "compacted_seq" not in columns:
                conn.execute("ALTER TABLE segments ADD COLUMN "
                             "compacted_seq INTEGER NOT NULL DEFAULT 0")
            # 工具结果消息要带 tool_call_id 才能原样重建历史 (前缀缓存的前提)。
            msg_columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
            if "tool_call_id" not in msg_columns:
                conn.execute("ALTER TABLE messages ADD COLUMN "
                             "tool_call_id TEXT NOT NULL DEFAULT ''")
            run_columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
            if "task_id" not in run_columns:
                conn.execute("ALTER TABLE runs ADD COLUMN task_id TEXT")
            # 答复交付绑定 (精炼 §5.3): 消息落盘时记下生成它的模型实际看到的
            # 任务 revision; 交付检查按这个版本与当前契约版本比对, 不采信事后最新版。
            if "task_revision" not in msg_columns:
                conn.execute("ALTER TABLE messages ADD COLUMN "
                             "task_revision INTEGER NOT NULL DEFAULT 0")
            # DeepSeek 思考模式带 tools 时, 历史 assistant 的 reasoning_content
            # 必须原样回传; NULL 表示这条消息不是思考回合 (其他提供商)。
            if "reasoning" not in msg_columns:
                conn.execute("ALTER TABLE messages ADD COLUMN reasoning TEXT")
            # 多会话工作区 (main-coach §6.4): 已读游标、手动标题标记、首发幂等键。
            thread_columns = {row[1] for row in conn.execute("PRAGMA table_info(threads)")}
            if "read_cursor" not in thread_columns:
                conn.execute("ALTER TABLE threads ADD COLUMN "
                             "read_cursor INTEGER NOT NULL DEFAULT 0")
            if "manual_title" not in thread_columns:
                conn.execute("ALTER TABLE threads ADD COLUMN "
                             "manual_title INTEGER NOT NULL DEFAULT 0")
            if "client_key" not in thread_columns:
                conn.execute("ALTER TABLE threads ADD COLUMN client_key TEXT")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS threads_client_key"
                " ON threads(learner_id, client_key) WHERE client_key IS NOT NULL")
            if "request_id" not in run_columns:
                conn.execute("ALTER TABLE runs ADD COLUMN request_id TEXT")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS runs_request_id"
                " ON runs(request_id) WHERE request_id IS NOT NULL AND request_id <> ''")

    # ------------------------------------------------------------ 连接
    def connect(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            # check_same_thread=False: 每线程一条连接, 但 close() 可能从别的线程调用,
            # 不这样的话关不掉, Windows 上临时目录删不掉。
            conn = sqlite3.connect(str(self.path), timeout=15, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 8000")
            self._local.conn = conn
            with self._all_lock:
                self._all.append(conn)
        return conn

    def close(self):
        """关掉所有线程的连接; Windows 上删临时目录前需要。"""
        with self._all_lock:
            conns = list(self._all)
            self._all.clear()
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass          # 关不掉也不该中断清理流程
        self._local.conn = None

    def query(self, sql, args=()):
        return [dict(row) for row in self.connect().execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.query(sql, args)
        return rows[0] if rows else None

    def write(self, sql, args=()):
        """单条写操作自带事务; 涉及多步时用 transaction()。"""
        conn = self.connect()
        with conn:
            cur = conn.execute(sql, args)
            return cur.lastrowid

    class _Tx:
        def __init__(self, conn):
            self.conn = conn

        def __enter__(self):
            self.conn.execute("BEGIN IMMEDIATE")
            return self.conn

        def __exit__(self, exc_type, exc, tb):
            if exc_type is None:
                self.conn.commit()
            else:
                self.conn.rollback()
            return False

    def transaction(self):
        """§4.1 的"新话题"要在一个事务里改默认会话, 用这个。"""
        return self._Tx(self.connect())

    # ------------------------------------------------------------ 学习者
    def ensure_learner(self, learner_id="local", display_name=""):
        row = self.one("SELECT * FROM learners WHERE learner_id = ?", (learner_id,))
        if row is None:
            self.write("INSERT INTO learners(learner_id, display_name, preferences, created_at)"
                       " VALUES(?,?,?,?)", (learner_id, display_name, "{}", now_ts()))
            row = self.one("SELECT * FROM learners WHERE learner_id = ?", (learner_id,))
        return row

    def learner(self, learner_id="local"):
        return _decode("learners", self.one(
            "SELECT * FROM learners WHERE learner_id = ?", (learner_id,)))

    # ------------------------------------------------------------ 会话
    def create_thread(self, learner_id, kind, resource_key, title="", origin=None,
                      parent_thread_id=None, is_default=1, thread_id=None):
        thread_id = thread_id or new_id("thread")
        stamp = now_ts()
        self.write(
            "INSERT INTO threads(thread_id, learner_id, kind, resource_key, title, is_default,"
            " parent_thread_id, status, origin, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,'active',?,?,?)",
            (thread_id, learner_id, kind, resource_key, title or "", int(is_default),
             parent_thread_id, json.dumps(origin or {}, ensure_ascii=False), stamp, stamp))
        return self.thread(thread_id)

    def thread(self, thread_id):
        return _decode("threads", self.one(
            "SELECT * FROM threads WHERE thread_id = ?", (thread_id,)))

    def threads(self, learner_id, resource_key=None):
        if resource_key is None:
            rows = self.query("SELECT * FROM threads WHERE learner_id = ?"
                              " ORDER BY updated_at DESC", (learner_id,))
        else:
            rows = self.query("SELECT * FROM threads WHERE learner_id = ? AND resource_key = ?"
                              " ORDER BY updated_at DESC", (learner_id, resource_key))
        return [_decode("threads", row) for row in rows]

    def default_thread(self, learner_id, resource_key):
        return self.one("SELECT * FROM threads WHERE learner_id = ? AND resource_key = ?"
                        " AND is_default = 1", (learner_id, resource_key))

    def new_default_thread(self, learner_id, kind, resource_key, title="", origin=None):
        """§4.1 的"新话题": 原默认会话让位, 新会话成为默认, 两步在一个事务里。"""
        thread_id = new_id("thread")
        stamp = now_ts()
        with self._Tx(self.connect()) as conn:
            conn.execute("UPDATE threads SET is_default = 0, updated_at = ?"
                         " WHERE learner_id = ? AND resource_key = ? AND is_default = 1",
                         (stamp, learner_id, resource_key))
            conn.execute(
                "INSERT INTO threads(thread_id, learner_id, kind, resource_key, title, is_default,"
                " parent_thread_id, status, origin, created_at, updated_at)"
                " VALUES(?,?,?,?,?,1,NULL,'active',?,?,?)",
                (thread_id, learner_id, kind, resource_key, title or "",
                 json.dumps(origin or {}, ensure_ascii=False), stamp, stamp))
        return self.thread(thread_id)

    def touch_thread(self, thread_id):
        self.write("UPDATE threads SET updated_at = ? WHERE thread_id = ?", (now_ts(), thread_id))

    def set_thread_title(self, thread_id, title, manual=True):
        # 改名不算会话活动 (§2.1 顺序口径): 不更新 updated_at, 也不动活动时间。
        if manual:
            self.write("UPDATE threads SET title = ?, manual_title = 1 WHERE thread_id = ?",
                       (title, thread_id))
        else:
            self.write("UPDATE threads SET title = ? WHERE thread_id = ?",
                       (title, thread_id))

    def set_thread_status(self, thread_id, status):
        self.write("UPDATE threads SET status = ? WHERE thread_id = ?",
                   (status, thread_id))
        return self.thread(thread_id)

    def mark_thread_read(self, thread_id, seq=None):
        """已读游标只前进 (前端实际看到内容后推进, §6.4)。"""
        if seq is None:
            row = self.one(
                "SELECT COALESCE(MAX(seq), 0) AS s FROM messages WHERE thread_id = ?"
                " AND ((role = 'user' AND content <> '')"
                "      OR (role = 'assistant' AND content <> ''))", (thread_id,))
            seq = int((row or {}).get("s") or 0)
        self.write("UPDATE threads SET read_cursor = MAX(read_cursor, ?)"
                   " WHERE thread_id = ?", (int(seq), thread_id))
        return self.thread(thread_id)

    def thread_by_client_key(self, learner_id, client_key):
        if not client_key:
            return None
        return _decode("threads", self.one(
            "SELECT * FROM threads WHERE learner_id = ? AND client_key = ?",
            (learner_id, client_key)))

    def create_thread_idempotent(self, learner_id, client_key, title=""):
        """新会话首发幂等 (§6.4): 同 client_key 只建一条 general Thread。

        显式新建不改全局默认标记 (is_default=0), 旧入口解析不受影响。"""
        existing = self.thread_by_client_key(learner_id, client_key)
        if existing is not None:
            return existing, False
        thread_id = new_id("thread")
        stamp = now_ts()
        try:
            self.write(
                "INSERT INTO threads(thread_id, learner_id, kind, resource_key, title,"
                " is_default, parent_thread_id, status, origin, created_at, updated_at,"
                " client_key)"
                " VALUES(?,?, 'general', 'general', ?, 0, NULL, 'active', '{}', ?, ?, ?)",
                (thread_id, learner_id, title or "", stamp, stamp, client_key))
        except sqlite3.IntegrityError:
            return self.thread_by_client_key(learner_id, client_key), False
        return self.thread(thread_id), True

    # 通用默认标题: 列表展示时用首条学员消息代替 (§6.4)。
    _GENERIC_TITLES = {"", "综合学习"}

    def display_title(self, thread):
        if thread is None:
            return ""
        if int(thread.get("manual_title") or 0):
            return thread.get("title") or ""
        title = str(thread.get("title") or "").strip()
        if title and title not in self._GENERIC_TITLES:
            return title
        row = self.one(
            "SELECT content FROM messages WHERE thread_id = ? AND role = 'user'"
            " AND content <> '' ORDER BY seq LIMIT 1", (thread["thread_id"],))
        text = " ".join(str((row or {}).get("content") or "").split())
        if not text:
            row = self.one(
                "SELECT content FROM messages WHERE thread_id = ? AND role = 'assistant'"
                " AND content <> '' ORDER BY seq LIMIT 1", (thread["thread_id"],))
            text = " ".join(str((row or {}).get("content") or "").split())
        if len(text) > 28:
            text = text[:28] + "…"
        return text or title or "新会话"

    def thread_summaries(self, learner_id, status=None, search="", cursor=None, limit=20):
        """主教练 general 会话摘要 (§6.4): 只含可见且有内容的记录。

        排序: 最后活动时间 (学员消息/教练可见回复/任务更新) 倒序, 同刻按
        thread_id 稳定排序; 打开/改名/轮询不改变顺序 (updated_at 不参与)。
        cursor 为上一页末行 (activity_at, thread_id) 的不透明编码由 API 层处理,
        这里接收已解码的 (activity_at, thread_id) 或 None。
        """
        limit = max(1, min(int(limit or 20), 100))
        clauses = [
            "t.learner_id = ?",
            "t.resource_key = 'general'",
            "t.thread_id NOT LIKE 'legacy-coach:%'",
            "EXISTS (SELECT 1 FROM messages m WHERE m.thread_id = t.thread_id"
            " AND ((m.role = 'user' AND m.content <> '')"
            "      OR (m.role = 'assistant' AND m.content <> '')))",
        ]
        params = [learner_id]
        if status and status != "all":
            clauses.append("t.status = ?")
            params.append(status)
        needle = str(search or "").strip()
        if needle:
            like = "%" + needle + "%"
            clauses.append(
                "(t.title LIKE ? OR EXISTS (SELECT 1 FROM messages m"
                " WHERE m.thread_id = t.thread_id AND m.role = 'user'"
                " AND m.content LIKE ?))")
            params.extend([like, like])
        activity_expr = (
            "COALESCE("
            "(SELECT MAX(m.created_at) FROM messages m WHERE m.thread_id = t.thread_id"
            " AND ((m.role = 'user' AND m.content <> '')"
            "      OR (m.role = 'assistant' AND m.content <> ''))),"
            "(SELECT MAX(a.updated_at) FROM agent_tasks a"
            " WHERE a.thread_id = t.thread_id),"
            " t.created_at)")
        activity_sql = activity_expr + " AS activity_at"
        where = " AND ".join(clauses)
        total_row = self.one(f"SELECT COUNT(*) AS n FROM threads t WHERE {where}", params)
        total = int((total_row or {}).get("n") or 0)
        page_clauses = []
        page_params = list(params)
        if cursor:
            cur_at, cur_id = str(cursor[0]), str(cursor[1])
            page_clauses.append(
                f"({activity_expr} < ? OR ({activity_expr} = ? AND t.thread_id > ?))")
            page_params.extend([cur_at, cur_at, cur_id])
        where2 = where + ((" AND " + " AND ".join(page_clauses)) if page_clauses else "")
        sql = (
            "SELECT t.thread_id, t.kind, t.resource_key, t.title, t.manual_title,"
            " t.is_default, t.status, t.read_cursor, t.created_at, t.updated_at,"
            f" {activity_sql},"
            " (SELECT COUNT(*) FROM messages m WHERE m.thread_id = t.thread_id"
            "  AND ((m.role = 'user' AND m.content <> '')"
            "       OR (m.role = 'assistant' AND m.content <> ''))) AS message_count,"
            " (SELECT COALESCE(MAX(m.seq), 0) FROM messages m"
            "  WHERE m.thread_id = t.thread_id"
            "  AND ((m.role = 'user' AND m.content <> '')"
            "       OR (m.role = 'assistant' AND m.content <> ''))) AS latest_seq"
            f" FROM threads t WHERE {where2}"
            " ORDER BY activity_at DESC, t.thread_id ASC LIMIT ?")
        rows = self.query(sql, page_params + [limit])
        out = []
        for row in rows:
            latest_seq = int(row.get("latest_seq") or 0)
            read_cursor = int(row.get("read_cursor") or 0)
            task = self.one(
                "SELECT task_id, status FROM agent_tasks WHERE thread_id = ?"
                " ORDER BY CASE WHEN status IN ('queued','running','waiting_task',"
                "'waiting_user') THEN 0 ELSE 1 END, updated_at DESC LIMIT 1",
                (row["thread_id"],))
            has_active = bool(task and task.get("status") in
                              ("queued", "running", "waiting_task", "waiting_user"))
            summary = {
                "thread_id": row["thread_id"],
                "title": self.display_title(row),
                "manual_title": bool(int(row.get("manual_title") or 0)),
                "status": row.get("status") or "active",
                "is_default": bool(int(row.get("is_default") or 0)),
                "created_at": row.get("created_at") or "",
                "activity_at": row.get("activity_at") or row.get("created_at") or "",
                "message_count": int(row.get("message_count") or 0),
                "latest_seq": latest_seq,
                "read_cursor": read_cursor,
                "unread": latest_seq > read_cursor,
                "task_id": (task or {}).get("task_id") or "",
                "task_status": (task or {}).get("status") or "",
                "has_active_task": has_active,
            }
            out.append(summary)
        return out, total

    def messages_page(self, thread_id, before_seq=None, limit=60):
        """详情向前翻页 (§6.4): 默认最新一窗; before_seq 给出更早一窗。

        返回 (messages, has_more, latest_seq)。"""
        limit = max(1, min(int(limit or 60), 200))
        if before_seq:
            rows = [_decode("messages", row) for row in self.query(
                "SELECT * FROM messages WHERE thread_id = ? AND seq < ?"
                " ORDER BY seq DESC LIMIT ?", (thread_id, int(before_seq), limit))]
        else:
            rows = [_decode("messages", row) for row in self.query(
                "SELECT * FROM messages WHERE thread_id = ?"
                " ORDER BY seq DESC LIMIT ?", (thread_id, limit))]
        rows.reverse()
        has_more = False
        if rows:
            older = self.one(
                "SELECT COUNT(*) AS n FROM messages WHERE thread_id = ? AND seq < ?",
                (thread_id, int(rows[0]["seq"])))
            has_more = bool(older and int(older["n"]) > 0)
        latest = self.one(
            "SELECT COALESCE(MAX(seq), 0) AS s FROM messages WHERE thread_id = ?",
            (thread_id,))
        return rows, has_more, int((latest or {}).get("s") or 0)

    def run_by_request_id(self, request_id):
        if not request_id:
            return None
        return _decode("runs", self.one(
            "SELECT * FROM runs WHERE request_id = ?", (str(request_id),)))

    # ------------------------------------------------------------ 阶段
    def create_segment(self, thread_id, kind="lesson", context=None, summary=""):
        segment_id = new_id("seg")
        stamp = now_ts()
        self.write("INSERT INTO segments(segment_id, thread_id, kind, context_ref, summary,"
                   " created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
                   (segment_id, thread_id, kind,
                    json.dumps(context_ref(context), ensure_ascii=False), summary, stamp, stamp))
        return self.segment(segment_id)

    def segment(self, segment_id):
        return _decode("segments", self.one(
            "SELECT * FROM segments WHERE segment_id = ?", (segment_id,)))

    def segments(self, thread_id):
        return [_decode("segments", row) for row in self.query(
            "SELECT * FROM segments WHERE thread_id = ? ORDER BY created_at", (thread_id,))]

    def update_segment(self, segment_id, summary=None, context=None, compacted_seq=None):
        row = self.segment(segment_id)
        if row is None:
            return None
        new_summary = row["summary"] if summary is None else summary
        new_context = _json(row["context_ref"]) if context is None else json.dumps(
            context_ref(context), ensure_ascii=False)
        new_seq = row.get("compacted_seq") or 0 if compacted_seq is None \
            else int(compacted_seq)
        self.write("UPDATE segments SET summary = ?, context_ref = ?,"
                   " compacted_seq = ?, updated_at = ?"
                   " WHERE segment_id = ?",
                   (new_summary, new_context, new_seq, now_ts(), segment_id))
        return self.segment(segment_id)

    # ------------------------------------------------------------ 消息
    def append_message(self, thread_id, role, content, context=None, tool_calls=None,
                       run_id=None, tool_call_id="", task_revision=0, reasoning=None):
        # 序号在事务里取, 否则并发写入会撞 (thread_id, seq) 唯一约束。
        message_id = new_id("msg")
        with self.transaction() as conn:
            seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM messages"
                               " WHERE thread_id = ?", (thread_id,)).fetchone()[0]
            conn.execute("INSERT INTO messages(message_id, thread_id, seq, role, content,"
                         " context_ref, tool_calls, run_id, created_at, tool_call_id,"
                         " task_revision, reasoning)"
                         " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                         (message_id, thread_id, seq, role, content or "",
                          json.dumps(context_ref(context), ensure_ascii=False),
                          json.dumps(tool_calls or [], ensure_ascii=False), run_id, now_ts(),
                          tool_call_id or "", int(task_revision or 0),
                          reasoning if isinstance(reasoning, str) else None))
        self.touch_thread(thread_id)
        return self.message(message_id)

    def message(self, message_id):
        return _decode("messages", self.one(
            "SELECT * FROM messages WHERE message_id = ?", (message_id,)))

    def messages(self, thread_id, limit=200):
        rows = [_decode("messages", row) for row in self.query(
            "SELECT * FROM messages WHERE thread_id = ? ORDER BY seq", (thread_id,))]
        return rows[-limit:] if limit else rows

    # ------------------------------------------------------------ 运行
    def create_run(self, thread_id, activity_id=None, role="coach", backend="api",
                   model_config=None, budget=None, parent_run_id=None, task_id=None,
                   request_id=None):
        run_id = new_id("run")
        stamp = now_ts()
        self.write("INSERT INTO runs(run_id, thread_id, task_id, activity_id, role, backend, model_config,"
                   " status, parent_run_id, budget, usage, checkpoint, error, created_at, updated_at,"
                   " request_id)"
                   " VALUES(?,?,?,?,?,?,?,'queued',?,?,?,'{}','',?,?,?)",
                   (run_id, thread_id, task_id, activity_id, role, backend,
                    json.dumps(model_config or {}, ensure_ascii=False), parent_run_id,
                    json.dumps(budget or {}, ensure_ascii=False),
                    json.dumps({}, ensure_ascii=False), stamp, stamp,
                    str(request_id) if request_id else None))
        return self.run(run_id)

    def run(self, run_id):
        return _decode("runs", self.one("SELECT * FROM runs WHERE run_id = ?", (run_id,)))

    def runs(self, thread_id, limit=20):
        return [_decode("runs", row) for row in self.query(
            "SELECT * FROM runs WHERE thread_id = ? ORDER BY created_at DESC"
            " LIMIT ?", (thread_id, int(limit)))]

    def update_run(self, run_id, **fields):
        allowed = ("status", "usage", "checkpoint", "error", "model_config", "budget",
                   "activity_id", "parent_run_id", "task_id")
        sets, args = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            sets.append(f"{key} = ?")
            args.append(_json(value) if key in ("usage", "checkpoint", "model_config", "budget")
                        else (value or ""))
        if not sets:
            return self.run(run_id)
        args.extend([now_ts(), run_id])
        self.write(f"UPDATE runs SET {', '.join(sets)}, updated_at = ? WHERE run_id = ?", args)
        return self.run(run_id)

    def append_event(self, run_id, event_type, payload=None):
        # 序号在事务里取: 运行线程与取消请求可能同时写事件。
        with self.transaction() as conn:
            seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM run_events"
                               " WHERE run_id = ?", (run_id,)).fetchone()[0]
            conn.execute("INSERT INTO run_events(run_id, seq, type, payload, created_at)"
                         " VALUES(?,?,?,?,?)",
                         (run_id, seq, event_type,
                          json.dumps(payload or {}, ensure_ascii=False), now_ts()))
        return seq

    def events(self, run_id, since=0, limit=500):
        return [_decode("run_events", row) for row in self.query(
            "SELECT * FROM run_events WHERE run_id = ? AND seq > ?"
            " ORDER BY seq LIMIT ?", (run_id, int(since), int(limit)))]

    # ------------------------------------------------------------ 工具操作
    def begin_operation(self, run_id, thread_id, name, args=None, idempotency_key=None):
        """幂等: 同一个 idempotency_key 只会真的执行一次。"""
        if idempotency_key:
            row = self.one("SELECT * FROM tool_operations WHERE idempotency_key = ?",
                            (idempotency_key,))
            if row is not None:
                return row, False
        operation_id = new_id("op")
        stamp = now_ts()
        self.write("INSERT INTO tool_operations(operation_id, run_id, thread_id, name, args, status,"
                   " result, idempotency_key, created_at, updated_at)"
                   " VALUES(?,?,?,?,?,'pending','',?,?,?)",
                   (operation_id, run_id, thread_id, name,
                    json.dumps(args or {}, ensure_ascii=False), idempotency_key, stamp, stamp))
        return self.operation(operation_id), True

    def operation(self, operation_id):
        return _decode("tool_operations", self.one(
            "SELECT * FROM tool_operations WHERE operation_id = ?", (operation_id,)))

    def finish_operation(self, operation_id, result, status="done"):
        self.write("UPDATE tool_operations SET status = ?, result = ?, updated_at = ?"
                   " WHERE operation_id = ?",
                   (status, json.dumps(result, ensure_ascii=False), now_ts(), operation_id))
        return self.operation(operation_id)

    def operations(self, run_id):
        return [_decode("tool_operations", row) for row in self.query(
            "SELECT * FROM tool_operations WHERE run_id = ? ORDER BY created_at", (run_id,))]

    # ------------------------------------------------------------ 活动
    def create_activity(self, thread_id, kind="lesson", parent_activity_id=None,
                        enrollment_id=None, payload=None, state="ready"):
        activity_id = new_id("act")
        stamp = now_ts()
        self.write("INSERT INTO activities(activity_id, parent_activity_id, thread_id,"
                   " enrollment_id, kind, state, revision, payload, return_context_ref,"
                   " created_at, updated_at) VALUES(?,?,?,?,?,?,1,?,'{}',?,?)",
                   (activity_id, parent_activity_id, thread_id, enrollment_id, kind, state,
                    json.dumps(payload or {}, ensure_ascii=False), stamp, stamp))
        return self.activity(activity_id)

    def activity(self, activity_id):
        return _decode("activities", self.one(
            "SELECT * FROM activities WHERE activity_id = ?", (activity_id,)))

    def activities(self, thread_id=None, enrollment_id=None):
        if thread_id:
            rows = self.query("SELECT * FROM activities WHERE thread_id = ? ORDER BY created_at",
                              (thread_id,))
        else:
            rows = self.query("SELECT * FROM activities WHERE enrollment_id = ? ORDER BY created_at",
                              (enrollment_id,))
        return [_decode("activities", row) for row in rows]

    def update_activity(self, activity_id, state=None, payload=None, revision=None,
                        return_context=None):
        row = self.activity(activity_id)
        if row is None:
            raise CoachError("resource_missing", f"活动不存在: {activity_id}")
        new_state = row["state"] if state is None else state
        new_payload = _json(row["payload"]) if payload is None else json.dumps(
            payload or {}, ensure_ascii=False)
        new_revision = row["revision"] if revision is None else int(revision)
        new_return = _json(row["return_context_ref"]) if return_context is None else json.dumps(
            context_ref(return_context), ensure_ascii=False)
        if revision is not None and int(revision) != int(row["revision"]):
            raise CoachError("revision_conflict",
                             "活动已被其他操作更新，请刷新后重试",
                             expected=int(revision), actual=int(row["revision"]))
        self.write("UPDATE activities SET state = ?, payload = ?, revision = ?, return_context_ref = ?,"
                   " updated_at = ? WHERE activity_id = ?",
                   (new_state, new_payload, new_revision + (1 if revision is not None else 0),
                    new_return, now_ts(), activity_id))
        return self.activity(activity_id)

    # ------------------------------------------------------------ 课程学习
    def create_enrollment(self, learner_id, course_id, course_version, thread_id):
        enrollment_id = new_id("enr")
        stamp = now_ts()
        self.write("INSERT INTO enrollments(enrollment_id, learner_id, course_id, course_version,"
                   " thread_id, state, progress, created_at, updated_at)"
                   " VALUES(?,?,?,?,?,'active','{}',?,?)",
                   (enrollment_id, learner_id, course_id, int(course_version), thread_id,
                    stamp, stamp))
        return self.enrollment(enrollment_id)

    def enrollment(self, enrollment_id):
        return _decode("enrollments", self.one(
            "SELECT * FROM enrollments WHERE enrollment_id = ?", (enrollment_id,)))

    def enrollments(self, learner_id):
        return [_decode("enrollments", row) for row in self.query(
            "SELECT * FROM enrollments WHERE learner_id = ? ORDER BY created_at DESC",
            (learner_id,))]

    def update_enrollment(self, enrollment_id, progress=None, state=None, thread_id=None):
        row = self.enrollment(enrollment_id)
        if row is None:
            raise CoachError("resource_missing", f"课程学习记录不存在: {enrollment_id}")
        new_progress = _json(row["progress"]) if progress is None else json.dumps(
            progress or {}, ensure_ascii=False)
        new_state = row["state"] if state is None else state
        new_thread = row["thread_id"] if thread_id is None else thread_id
        self.write("UPDATE enrollments SET progress = ?, state = ?, thread_id = ?, updated_at = ?"
                   " WHERE enrollment_id = ?",
                   (new_progress, new_state, new_thread, now_ts(), enrollment_id))
        return self.enrollment(enrollment_id)

    # ------------------------------------------------------------ 学习目标 (轻量)
    def create_learning_goal(self, learner_id, text, enrollment_id=None, thread_id=None,
                             return_context=None, evidence_refs=None):
        """新建当前目标同时把先前 active 目标标记 superseded (同一时刻只有一个当前目标)。"""
        goal_id = new_id("goal")
        stamp = now_ts()
        self.write("UPDATE learning_goals SET status = 'superseded', updated_at = ?"
                   " WHERE learner_id = ? AND status = 'active'", (stamp, learner_id))
        self.write(
            "INSERT INTO learning_goals(goal_id, learner_id, text, status, enrollment_id,"
            " thread_id, return_context, evidence_refs, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (goal_id, learner_id, str(text), "active", enrollment_id, thread_id,
             json.dumps(return_context or {}, ensure_ascii=False),
             json.dumps(evidence_refs or [], ensure_ascii=False), stamp, stamp))
        return self.learning_goal(goal_id)

    def learning_goal(self, goal_id):
        return _decode("learning_goals", self.one(
            "SELECT * FROM learning_goals WHERE goal_id = ?", (goal_id,)))

    def learning_goals(self, learner_id, status=None):
        if status:
            rows = self.query(
                "SELECT * FROM learning_goals WHERE learner_id = ? AND status = ?"
                " ORDER BY updated_at DESC", (learner_id, status))
        else:
            rows = self.query(
                "SELECT * FROM learning_goals WHERE learner_id = ?"
                " ORDER BY updated_at DESC", (learner_id,))
        return [_decode("learning_goals", row) for row in rows]

    def update_learning_goal(self, goal_id, status=None, enrollment_id=None,
                             thread_id=None, return_context=None, evidence_refs=None):
        row = self.learning_goal(goal_id)
        if row is None:
            raise CoachError("resource_missing", f"学习目标不存在: {goal_id}")
        self.write(
            "UPDATE learning_goals SET status = ?, enrollment_id = ?, thread_id = ?,"
            " return_context = ?, evidence_refs = ?, updated_at = ? WHERE goal_id = ?",
            (status or row["status"],
             enrollment_id if enrollment_id is not None else row.get("enrollment_id"),
             thread_id if thread_id is not None else row.get("thread_id"),
             json.dumps(return_context if return_context is not None
                        else row.get("return_context") or {}, ensure_ascii=False),
             json.dumps(evidence_refs if evidence_refs is not None
                        else row.get("evidence_refs") or [], ensure_ascii=False),
             now_ts(), goal_id))
        return self.learning_goal(goal_id)

    # ------------------------------------------------------------ 学习方案与题单
    def plan_catalog_checked(self, task_id):
        return bool(self.one(
            "SELECT 1 FROM tool_operations o JOIN runs r ON o.run_id=r.run_id"
            " WHERE r.task_id=? AND o.name='search_courses' AND o.status='done'"
            " AND json_extract(o.result,'$.fact_kind')='course_catalog' LIMIT 1", (task_id,)))

    def create_plan(self, learner_id, title, steps, goal_id=None, timezone="Asia/Shanghai",
                    start_date="", daily_minutes=15, update_mode="confirm",
                    evidence_refs=None, source_task_id=None, status="candidate",
                    plan_id=None, revision=1, conn=None):
        plan_id = plan_id or new_id("plan")
        stamp = now_ts()
        write = conn.execute if conn is not None else self.write
        write(
            "INSERT INTO learning_plans(plan_id, learner_id, goal_id, revision, status,"
            " title, timezone, start_date, daily_minutes, update_mode, steps,"
            " evidence_refs, source_task_id, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (plan_id, learner_id, goal_id, int(revision or 1), status, str(title or ""), timezone,
             start_date, int(daily_minutes or 15), update_mode,
             json.dumps(steps or [], ensure_ascii=False),
             json.dumps(evidence_refs or [], ensure_ascii=False),
             source_task_id, stamp, stamp))
        return self.plan(plan_id)

    def plan(self, plan_id):
        return _decode("learning_plans", self.one(
            "SELECT * FROM learning_plans WHERE plan_id = ?", (plan_id,)))

    def plans(self, learner_id, status=None):
        if status:
            rows = self.query(
                "SELECT * FROM learning_plans WHERE learner_id = ? AND status = ?"
                " ORDER BY updated_at DESC", (learner_id, status))
        else:
            rows = self.query(
                "SELECT * FROM learning_plans WHERE learner_id = ?"
                " ORDER BY updated_at DESC", (learner_id,))
        return [_decode("learning_plans", row) for row in rows]

    def activate_plan(self, plan_id):
        """设为当前方案: 先前 current 退回 candidate 以便随时切回 (MC-19)。"""
        row = self.plan(plan_id)
        if row is None:
            raise CoachError("resource_missing", f"学习方案不存在: {plan_id}")
        self.write("UPDATE learning_plans SET status = 'candidate', updated_at = ?"
                   " WHERE learner_id = ? AND status = 'current' AND plan_id <> ?",
                   (now_ts(), row["learner_id"], plan_id))
        self.write("UPDATE learning_plans SET status = 'current', updated_at = ?"
                   " WHERE plan_id = ?", (now_ts(), plan_id))
        return self.plan(plan_id)

    def set_plan_update_mode(self, plan_id, update_mode):
        if update_mode not in ("confirm", "auto"):
            raise CoachError("resource_missing", "更新方式只能是 confirm 或 auto")
        row = self.plan(plan_id)
        if row is None:
            raise CoachError("resource_missing", f"学习方案不存在: {plan_id}")
        self.write("UPDATE learning_plans SET update_mode = ?, updated_at = ?"
                   " WHERE plan_id = ?", (update_mode, now_ts(), plan_id))
        return self.plan(plan_id)

    def create_assignment(self, plan_id, step_id, date, title, problem_ids,
                          purpose="consolidate", bank_hash="", conn=None):
        assignment_id = new_id("asg")
        write = conn.execute if conn is not None else self.write
        write(
            "INSERT INTO plan_assignments(assignment_id, plan_id, step_id, date, title,"
            " purpose, problem_ids, bank_hash, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (assignment_id, plan_id, step_id, date, str(title or ""), purpose,
             json.dumps([str(p) for p in problem_ids or []], ensure_ascii=False),
             bank_hash, now_ts()))
        return self.assignment(assignment_id)

    def assignment(self, assignment_id):
        return _decode("plan_assignments", self.one(
            "SELECT * FROM plan_assignments WHERE assignment_id = ?", (assignment_id,)))

    def assignments(self, plan_id=None, date=None):
        clauses, params = [], []
        # 新版方案可以沿用原题单，按引用保留同一份进度。待确认题单不进入日常练习。
        references = ("SELECT json_extract(step.value, '$.resource.assignment_id') "
                      "FROM learning_plans p, json_each(p.steps) step WHERE ")
        if plan_id:
            clauses.append("(plan_id = ? OR assignment_id IN (" + references + "p.plan_id = ?))")
            params.extend((plan_id, plan_id))
        else:
            clauses.append("(plan_id NOT IN (SELECT plan_id FROM learning_plans WHERE status <> 'current')"
                           " OR assignment_id IN (" + references + "p.status = 'current')"
                           " OR assignment_id IN (SELECT assignment_id FROM assignment_attempts))")
        if date:
            clauses.append("date = ?")
            params.append(date)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.query(
            f"SELECT * FROM plan_assignments{where} ORDER BY date, created_at", params)
        return [_decode("plan_assignments", row) for row in rows]

    def assignment_for_step(self, plan_id, step_id):
        rows = self.query(
            "SELECT * FROM plan_assignments WHERE plan_id = ? AND step_id = ?"
            " ORDER BY created_at DESC", (plan_id, step_id))
        return _decode("plan_assignments", rows[0]) if rows else None

    def record_assignment_attempt(self, assignment_id, problem_id, request_id,
                                  correct=None, hint_level=0):
        """幂等记录一次题单作答: 同 request_id 只记一次, 返回 (attempt, created)。"""
        existing = self.one(
            "SELECT * FROM assignment_attempts WHERE request_id = ?", (request_id,))
        if existing is not None:
            return dict(existing), False
        attempt_id = new_id("att")
        self.write(
            "INSERT INTO assignment_attempts(attempt_id, assignment_id, problem_id,"
            " request_id, correct, hint_level, created_at) VALUES(?,?,?,?,?,?,?)",
            (attempt_id, assignment_id, str(problem_id), str(request_id),
             None if correct is None else (1 if correct else 0),
             int(hint_level or 0), now_ts()))
        row = self.one("SELECT * FROM assignment_attempts WHERE attempt_id = ?",
                       (attempt_id,))
        return dict(row), True

    def assignment_progress(self, assignment_id):
        assignment = self.assignment(assignment_id)
        if assignment is None:
            return None
        rows = self.query(
            "SELECT problem_id, correct, hint_level FROM assignment_attempts"
            " WHERE assignment_id = ? ORDER BY created_at", (assignment_id,))
        answered = {}
        for row in rows:
            entry = answered.setdefault(row["problem_id"], {
                "attempts": 0, "first_correct": None, "hinted": False})
            if entry["attempts"] == 0:
                entry["first_correct"] = None if row["correct"] is None else bool(row["correct"])
            entry["attempts"] += 1
            if int(row["hint_level"] or 0) > 0:
                entry["hinted"] = True
        problem_ids = assignment.get("problem_ids") or []
        done = sum(1 for pid in problem_ids if pid in answered)
        return {"assignment_id": assignment_id, "total": len(problem_ids),
                "answered": done, "per_problem": answered}

    # ------------------------------------------------------------ 学员长期记忆
    def upsert_memory(self, learner_id, key, value, kind="preference",
                      source="user", scope="ongoing"):
        """按 (learner, key) 写稳定条目: 已有则 revision+1; 被遗忘(suppressed)
        的键不因迟到写入复活 (抑制标记)。返回 (memory, applied)。"""
        stamp = now_ts()
        existing = self.one(
            "SELECT * FROM learner_memories WHERE learner_id = ? AND key = ?"
            " ORDER BY updated_at DESC", (learner_id, key))
        if existing is not None and existing["status"] == "suppressed":
            return _decode("learner_memories", existing), False
        if existing is not None:
            self.write(
                "UPDATE learner_memories SET value = ?, kind = ?, source = ?, scope = ?,"
                " status = 'active', revision = revision + 1, updated_at = ?"
                " WHERE memory_id = ?",
                (json.dumps(value, ensure_ascii=False), kind, source, scope, stamp,
                 existing["memory_id"]))
            return self.memory(existing["memory_id"]), True
        memory_id = new_id("mem")
        self.write(
            "INSERT INTO learner_memories(memory_id, learner_id, key, kind, value,"
            " status, source, scope, revision, created_at, updated_at)"
            " VALUES(?,?,?,?,?,'active',?,?,1,?,?)",
            (memory_id, learner_id, key, kind,
             json.dumps(value, ensure_ascii=False), source, scope, stamp, stamp))
        return self.memory(memory_id), True

    def memory(self, memory_id):
        return _decode("learner_memories", self.one(
            "SELECT * FROM learner_memories WHERE memory_id = ?", (memory_id,)))

    def memories(self, learner_id, status="active", kind=None):
        clauses = ["learner_id = ?"]
        params = [learner_id]
        if status:
            clauses.append("status = ?")
            params.append(status)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        rows = self.query(
            "SELECT * FROM learner_memories WHERE " + " AND ".join(clauses)
            + " ORDER BY kind, key", params)
        decoded = [_decode("learner_memories", row) for row in rows]
        if status == "active":
            # 作用域时效 (记忆方案 §4): scope 为日期 (YYYY-MM-DD) 的临时条目
            # 过期后不再进入读取视图; "ongoing" 等非日期作用域长期有效。
            from datetime import date as _date
            today = _date.today().isoformat()
            decoded = [row for row in decoded
                       if not (len(str(row.get("scope") or "")) == 10
                               and str(row["scope"])[4] == "-"
                               and str(row["scope"]) < today)]
        return decoded

    def forget_memory(self, learner_id, key):
        """遗忘: 标记 suppressed (保留最小抑制标记), 不物理删除。"""
        stamp = now_ts()
        existing = self.one(
            "SELECT * FROM learner_memories WHERE learner_id = ? AND key = ?"
            " ORDER BY updated_at DESC", (learner_id, key))
        if existing is None:
            memory_id = new_id("mem")
            self.write(
                "INSERT INTO learner_memories(memory_id, learner_id, key, kind, value,"
                " status, source, scope, revision, created_at, updated_at)"
                " VALUES(?,?,?,?,?,'suppressed','user','ongoing',1,?,?)",
                (memory_id, learner_id, key, "preference", "{}", stamp, stamp))
            return self.memory(memory_id)
        self.write(
            "UPDATE learner_memories SET status = 'suppressed',"
            " revision = revision + 1, updated_at = ? WHERE memory_id = ?",
            (stamp, existing["memory_id"]))
        return self.memory(existing["memory_id"])

    # ------------------------------------------------------------ 学习事件
    def add_learning_event(self, learner_id, kind, request_id, activity_id=None, payload=None,
                           concept_ids=None, evidence_refs=None, hint_level=0, correct=None,
                           seen_before=False, legacy_source_id=None):
        """§18 A06: 同一个 request_id 只产生一条事件。"""
        existing = self.one("SELECT * FROM learning_events WHERE request_id = ?", (request_id,))
        if existing is not None:
            return existing, False
        event_id = new_id("evt")
        self.write("INSERT INTO learning_events(event_id, request_id, learner_id, activity_id, kind,"
                   " payload, evidence_refs, concept_ids, hint_level, correct, seen_before,"
                   " legacy_source_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (event_id, request_id, learner_id, activity_id, kind,
                    json.dumps(payload or {}, ensure_ascii=False),
                    json.dumps(evidence_refs or [], ensure_ascii=False),
                    json.dumps(concept_ids or [], ensure_ascii=False),
                    int(hint_level or 0), correct, 1 if seen_before else 0,
                    legacy_source_id, now_ts()))
        return self.one("SELECT * FROM learning_events WHERE event_id = ?", (event_id,)), True

    def learning_events(self, learner_id, limit=200):
        # rowid 兜底排序: created_at 只到秒, 同秒事件也要有稳定顺序。
        return [_decode("learning_events", row) for row in self.query(
            "SELECT * FROM learning_events WHERE learner_id = ?"
            " ORDER BY created_at DESC, rowid DESC LIMIT ?", (learner_id, int(limit)))]

    def learning_event(self, event_id):
        """按稳定 ID 取一条学习事件 (不按学习者过滤: 调用方负责核对归属)。"""
        return _decode("learning_events", self.one(
            "SELECT * FROM learning_events WHERE event_id = ?", (event_id,)))

    def learning_events_for(self, learner_id, activity_id):
        return [_decode("learning_events", row) for row in self.query(
            "SELECT * FROM learning_events WHERE learner_id = ? AND activity_id = ?"
            " ORDER BY created_at, rowid", (learner_id, activity_id))]

    def update_concept_progress(self, learner_id, concept_id, **fields):
        row = self.one("SELECT * FROM concept_progress WHERE learner_id = ? AND concept_id = ?",
                        (learner_id, concept_id))
        base = {"attempts": 0, "first_correct": 0, "hints": 0, "seen": 0,
                "transfer_attempts": 0, "transfer_correct": 0}
        if row is not None:
            base.update({key: row[key] for key in base})
        base.update({key: value for key, value in fields.items() if key in base})
        self.write("INSERT INTO concept_progress(learner_id, concept_id, attempts, first_correct,"
                   " hints, seen, transfer_attempts, transfer_correct, last_practiced, updated_at)"
                   " VALUES(?,?,?,?,?,?,?,?,?,?)"
                   " ON CONFLICT(learner_id, concept_id) DO UPDATE SET attempts = excluded.attempts,"
                   " first_correct = excluded.first_correct, hints = excluded.hints,"
                   " seen = excluded.seen, transfer_attempts = excluded.transfer_attempts,"
                   " transfer_correct = excluded.transfer_correct,"
                   " last_practiced = excluded.last_practiced, updated_at = excluded.updated_at",
                   (learner_id, concept_id, base["attempts"], base["first_correct"],
                    base["hints"], base["seen"], base["transfer_attempts"],
                    base["transfer_correct"], now_ts(), now_ts()))
        return self.one("SELECT * FROM concept_progress WHERE learner_id = ? AND concept_id = ?",
                        (learner_id, concept_id))

    def concept_progress(self, learner_id):
        return self.query("SELECT * FROM concept_progress WHERE learner_id = ?"
                          " ORDER BY concept_id", (learner_id,))

    # ------------------------------------------------------------ 课程版本与产物
    def save_course_version(self, course_id, version, status="ready", manifest_hash="",
                            title="", files=None):
        stamp = now_ts()
        self.write("INSERT INTO course_versions(course_id, version, status, manifest_hash, title,"
                   " files, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)"
                   " ON CONFLICT(course_id, version) DO UPDATE SET status = excluded.status,"
                   " manifest_hash = excluded.manifest_hash, title = excluded.title,"
                   " files = excluded.files, updated_at = excluded.updated_at",
                   (course_id, int(version), status, manifest_hash, title,
                    json.dumps(files or {}, ensure_ascii=False), stamp, stamp))
        return self.course_version(course_id, version)

    def course_version(self, course_id, version):
        return _decode("course_versions", self.one(
            "SELECT * FROM course_versions WHERE course_id = ? AND version = ?",
            (course_id, int(version))))

    def course_versions(self, course_id=None):
        if course_id:
            rows = self.query("SELECT * FROM course_versions WHERE course_id = ?"
                              " ORDER BY version DESC", (course_id,))
        else:
            rows = self.query("SELECT * FROM course_versions ORDER BY course_id, version DESC")
        return [_decode("course_versions", row) for row in rows]

    def delete_course_versions(self, course_id, version=None):
        """删课程版本记录, 顺带清掉绑在这些版本上的学习记录与活动。

        version 为 None 时删整门课 (全部版本)。学习事件与会话线程保留:
        它们是历史记录, payload 里还带着 course_id 可供追溯。
        """
        with self.transaction() as conn:
            if version is None:
                enrollment_ids = [row[0] for row in conn.execute(
                    "SELECT enrollment_id FROM enrollments WHERE course_id = ?",
                    (course_id,)).fetchall()]
                conn.execute("DELETE FROM enrollments WHERE course_id = ?", (course_id,))
                cur = conn.execute("DELETE FROM course_versions WHERE course_id = ?",
                                   (course_id,))
            else:
                enrollment_ids = [row[0] for row in conn.execute(
                    "SELECT enrollment_id FROM enrollments"
                    " WHERE course_id = ? AND course_version = ?",
                    (course_id, int(version),)).fetchall()]
                conn.execute("DELETE FROM enrollments"
                             " WHERE course_id = ? AND course_version = ?",
                             (course_id, int(version)))
                cur = conn.execute("DELETE FROM course_versions"
                                   " WHERE course_id = ? AND version = ?",
                                   (course_id, int(version)))
            deleted_versions = max(0, cur.rowcount)
            activities = 0
            for enrollment_id in enrollment_ids:
                cur = conn.execute("DELETE FROM activities WHERE enrollment_id = ?",
                                   (enrollment_id,))
                activities += max(0, cur.rowcount)
        return {"course_id": course_id, "version": version,
                "enrollments": len(enrollment_ids), "activities": activities,
                "version_rows_deleted": deleted_versions}

    def save_artifact(self, artifact_id, version, kind="", path="", content_hash="",
                      producer_run_id=None, meta=None):
        self.write("INSERT INTO artifacts(artifact_id, version, kind, path, content_hash,"
                   " producer_run_id, meta, created_at) VALUES(?,?,?,?,?,?,?,?)"
                   " ON CONFLICT(artifact_id, version) DO UPDATE SET kind = excluded.kind,"
                   " path = excluded.path, content_hash = excluded.content_hash,"
                   " producer_run_id = excluded.producer_run_id, meta = excluded.meta",
                   (artifact_id, int(version), kind, path, content_hash, producer_run_id,
                    json.dumps(meta or {}, ensure_ascii=False), now_ts()))
        return self.one("SELECT * FROM artifacts WHERE artifact_id = ? AND version = ?",
                        (artifact_id, int(version)))

    def artifacts(self, artifact_id=None):
        if artifact_id:
            rows = self.query("SELECT * FROM artifacts WHERE artifact_id = ? ORDER BY version",
                              (artifact_id,))
        else:
            rows = self.query("SELECT * FROM artifacts ORDER BY created_at DESC LIMIT 200")
        return [_decode("artifacts", row) for row in rows]

    def save_evidence(self, evidence_id, kind, resource_ref="", content_hash="", verification=None):
        self.write("INSERT INTO evidence(evidence_id, kind, resource_ref, content_hash,"
                   " verification, created_at) VALUES(?,?,?,?,?,?)"
                   " ON CONFLICT(evidence_id) DO UPDATE SET kind = excluded.kind,"
                   " resource_ref = excluded.resource_ref, content_hash = excluded.content_hash,"
                   " verification = excluded.verification",
                   (evidence_id, kind, resource_ref, content_hash,
                    json.dumps(verification or {}, ensure_ascii=False), now_ts()))
        return self.one("SELECT * FROM evidence WHERE evidence_id = ?", (evidence_id,))

    def evidence(self, evidence_id):
        return _decode("evidence", self.one(
            "SELECT * FROM evidence WHERE evidence_id = ?", (evidence_id,)))

    def evidences(self):
        return [_decode("evidence", row) for row in self.query(
            "SELECT * FROM evidence ORDER BY created_at DESC LIMIT 200")]

    # ------------------------------------------------------------ 复核队列
    def add_review_item(self, item_id, kind="evidence", ref="", level="draft", title="",
                        detail=None):
        """把一条待复核的证据放进队列 (同一个 id 只会有一条)。"""
        stamp = now_ts()
        self.write("INSERT INTO review_items(item_id, kind, ref, level, title, detail, status,"
                   " decided_by, decided_at, created_at, updated_at)"
                   " VALUES(?,?,?,?,?,?, 'pending', '', NULL, ?, ?)"
                   " ON CONFLICT(item_id) DO UPDATE SET kind = excluded.kind,"
                   " ref = excluded.ref, level = excluded.level, title = excluded.title,"
                   " detail = excluded.detail, updated_at = excluded.updated_at",
                   (item_id, kind, ref, level, title,
                    json.dumps(detail or {}, ensure_ascii=False), stamp, stamp))
        return self.review_item(item_id)

    def review_item(self, item_id):
        return _decode("review_items", self.one(
            "SELECT * FROM review_items WHERE item_id = ?", (item_id,)))

    def review_items(self, status="pending", kind=None):
        if status and kind:
            rows = self.query("SELECT * FROM review_items WHERE status = ? AND kind = ?"
                              " ORDER BY created_at", (status, kind))
        elif status:
            rows = self.query("SELECT * FROM review_items WHERE status = ? ORDER BY created_at",
                              (status,))
        elif kind:
            rows = self.query("SELECT * FROM review_items WHERE kind = ? ORDER BY created_at",
                              (kind,))
        else:
            rows = self.query("SELECT * FROM review_items ORDER BY created_at")
        return [_decode("review_items", row) for row in rows]

    def decide_review_item(self, item_id, decision, decided_by=""):
        """approve / reject; 只有这两种, 别的按 reject 处理。"""
        status = "approved" if decision == "approve" else "rejected"
        self.write("UPDATE review_items SET status = ?, decided_by = ?, decided_at = ?,"
                   " updated_at = ? WHERE item_id = ?",
                   (status, decided_by, now_ts(), now_ts(), item_id))
        return self.review_item(item_id)

    # ------------------------------------------------------------ 外部任务
    def create_task(self, kind="course_revision", title="", payload=None):
        """外部 Harness 领的任务 (§14): 带 lease 与 revision。"""
        task_id = new_id("task")
        stamp = now_ts()
        self.write("INSERT INTO harness_tasks(task_id, kind, title, payload, status,"
                   " lease_owner, lease_expires, revision, result, created_at, updated_at)"
                   " VALUES(?,?,?,?, 'pending', '', 0, 1, '{}', ?, ?)",
                   (task_id, kind, title, json.dumps(payload or {}, ensure_ascii=False),
                    stamp, stamp))
        return self.task(task_id)

    def task(self, task_id):
        return _decode("harness_tasks", self.one(
            "SELECT * FROM harness_tasks WHERE task_id = ?", (task_id,)))

    def tasks(self, status=None, kind=None, limit=100):
        sql = "SELECT * FROM harness_tasks"
        args = []
        where = []
        if status:
            where.append("status = ?")
            args.append(status)
        if kind:
            where.append("kind = ?")
            args.append(kind)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(int(limit))
        return [_decode("harness_tasks", row) for row in self.query(sql, tuple(args))]

    def claim_task(self, task_id, owner, ttl=900):
        """领取 lease: 别人持有且没过期时不许抢。"""
        task = self.task(task_id)
        if task is None:
            raise CoachError("resource_missing", f"任务不存在: {task_id}")
        if task["status"] in ("done", "cancelled"):
            raise CoachError("revision_conflict", f"任务已经结束: {task_id}",
                             status=task["status"])
        now = time.time()
        if (task["lease_owner"] and task["lease_owner"] != owner
                and float(task["lease_expires"] or 0) > now):
            raise CoachError("revision_conflict",
                             f"任务已被 {task['lease_owner']} 领走", lease_owner=task["lease_owner"],
                             lease_expires=task["lease_expires"])
        expires = now + float(ttl or 0)
        self.write("UPDATE harness_tasks SET status = 'leased', lease_owner = ?,"
                   " lease_expires = ?, updated_at = ? WHERE task_id = ?",
                   (owner, expires, now_ts(), task_id))
        return self.task(task_id)

    def renew_task(self, task_id, owner, ttl=900):
        task = self.task(task_id)
        if task is None:
            raise CoachError("resource_missing", f"任务不存在: {task_id}")
        if task["lease_owner"] != owner:
            raise CoachError("revision_conflict", f"lease 不在你手上: {task_id}")
        self.write("UPDATE harness_tasks SET lease_expires = ?, updated_at = ? WHERE task_id = ?",
                   (time.time() + float(ttl or 0), now_ts(), task_id))
        return self.task(task_id)

    def submit_task(self, task_id, owner, operation_id, expected_revision=None, result=None):
        """提交产物: 带 operation_id 幂等, 带 expected_revision 做乐观并发。"""
        if not operation_id:
            raise CoachError("resource_missing", "提交需要 operation_id")
        done = self.one("SELECT * FROM harness_ops WHERE operation_id = ?", (operation_id,))
        if done is not None:
            # 同一个 operation_id 再交一次: 幂等, 直接把上次的结果还回去。
            return {"task": self.task(task_id), "operation": _decode("harness_ops", done),
                    "idempotent": True}
        task = self.task(task_id)
        if task is None:
            raise CoachError("resource_missing", f"任务不存在: {task_id}")
        if task["lease_owner"] and task["lease_owner"] != owner:
            raise CoachError("revision_conflict", f"lease 不在你手上: {task_id}")
        if expected_revision is not None and int(expected_revision) != int(task["revision"]):
            raise CoachError("revision_conflict",
                             f"任务版本已经变了 (当前 {task['revision']}, 提交的是 {expected_revision})",
                             expected=int(task["revision"]), got=int(expected_revision))
        stamp = now_ts()
        payload = result or {}
        self.write("INSERT INTO harness_ops(operation_id, task_id, owner, kind, args, result,"
                   " created_at) VALUES(?,?,?, 'submit', '{}', ?, ?)",
                   (operation_id, task_id, owner,
                    json.dumps(payload, ensure_ascii=False), stamp))
        self.write("UPDATE harness_tasks SET status = 'done', revision = revision + 1,"
                   " result = ?, updated_at = ? WHERE task_id = ?",
                   (json.dumps(payload, ensure_ascii=False), stamp, task_id))
        return {"task": self.task(task_id),
                "operation": self.operation_row(operation_id), "idempotent": False}

    def operation_row(self, operation_id):
        return _decode("harness_ops", self.one(
            "SELECT * FROM harness_ops WHERE operation_id = ?", (operation_id,)))

    def task_ops(self, task_id):
        return [_decode("harness_ops", row) for row in self.query(
            "SELECT * FROM harness_ops WHERE task_id = ? ORDER BY created_at", (task_id,))]

    # ------------------------------------------------------------ 通用 Agent 任务
    def create_agent_task(self, learner_id, thread_id, intent="answer", goal="",
                          constraints=None, deliverables=None, source_context_ref=None,
                          completion_checks=None, allowed_effects=None, plan=None,
                          budget=None, parent_task_id=None, depth=0, status="queued"):
        task_id = new_id("atask")
        stamp = now_ts()
        self.write(
            "INSERT INTO agent_tasks(task_id, learner_id, thread_id, parent_task_id, intent,"
            " goal, constraints, deliverables, source_context_ref, completion_checks,"
            " allowed_effects, plan, findings, open_questions, status, revision,"
            " current_run_id, budget, usage, result, error, depth, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'[]','[]',?,1,'',?,'{}','{}','',?,?,?)",
            (task_id, learner_id, thread_id, parent_task_id, intent, goal,
             json.dumps(constraints or {}, ensure_ascii=False),
             json.dumps(deliverables or [], ensure_ascii=False),
             json.dumps(context_ref(source_context_ref or {}), ensure_ascii=False),
             json.dumps(completion_checks or [], ensure_ascii=False),
             json.dumps(allowed_effects or [], ensure_ascii=False),
             json.dumps(plan or [], ensure_ascii=False),
             status, json.dumps(budget or {}, ensure_ascii=False), int(depth or 0),
             stamp, stamp))
        return self.agent_task(task_id)

    def agent_task(self, task_id):
        return _decode("agent_tasks", self.one(
            "SELECT * FROM agent_tasks WHERE task_id = ?", (task_id,)))

    def agent_tasks(self, learner_id="local", thread_id=None, status=None, limit=100):
        sql, args, where = "SELECT * FROM agent_tasks", [], []
        if learner_id:
            where.append("learner_id = ?")
            args.append(learner_id)
        if thread_id:
            where.append("thread_id = ?")
            args.append(thread_id)
        if status:
            where.append("status = ?")
            args.append(status)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        args.append(int(limit))
        return [_decode("agent_tasks", row) for row in self.query(sql, tuple(args))]

    _AGENT_TASK_FIELDS = ("goal", "constraints", "deliverables", "source_context_ref",
                          "completion_checks", "allowed_effects", "plan", "findings",
                          "open_questions", "status", "current_run_id", "budget",
                          "usage", "result", "error", "intent")

    def update_agent_task(self, task_id, expected_revision=None, bump=False, **fields):
        """更新任务; expected_revision 不符报 revision_conflict; bump=True 时 revision +1。"""
        task = self.agent_task(task_id)
        if task is None:
            raise CoachError("resource_missing", f"任务不存在: {task_id}")
        if expected_revision is not None and int(expected_revision) != int(task["revision"]):
            raise CoachError("revision_conflict",
                             f"任务版本已经变了 (当前 {task['revision']}, 提交的是 {expected_revision})",
                             expected=int(task["revision"]), got=int(expected_revision))
        sets, args = [], []
        for key, value in fields.items():
            if key not in self._AGENT_TASK_FIELDS:
                continue
            sets.append(f"{key} = ?")
            args.append(_json(value) if key in (
                "constraints", "deliverables", "source_context_ref", "completion_checks",
                "allowed_effects", "plan", "findings", "open_questions", "budget",
                "usage", "result") else (value or ""))
        if bump:
            sets.append("revision = revision + 1")
        if not sets:
            return task
        args.extend([now_ts(), task_id])
        self.write(f"UPDATE agent_tasks SET {', '.join(sets)}, updated_at = ?"
                   " WHERE task_id = ?", args)
        return self.agent_task(task_id)

    def add_agent_task_usage(self, task_id, delta):
        task = self.agent_task(task_id)
        if task is None:
            return None
        usage = dict(task.get("usage") or {})
        for key, value in (delta or {}).items():
            if isinstance(value, (int, float)):
                usage[key] = (usage.get(key) or 0) + value
        return self.update_agent_task(task_id, usage=usage)

    def append_agent_task_event(self, task_id, event_type, payload=None):
        with self.transaction() as conn:
            seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM agent_task_events"
                               " WHERE task_id = ?", (task_id,)).fetchone()[0]
            conn.execute("INSERT INTO agent_task_events(task_id, seq, type, payload, created_at)"
                         " VALUES(?,?,?,?,?)",
                         (task_id, seq, event_type,
                          json.dumps(payload or {}, ensure_ascii=False), now_ts()))
        return seq

    # ------------------------------------------------------------ 并发状态迁移 (§3.5)
    def claim_agent_task(self, task_id, from_status="waiting_task",
                         expected_revision=None, waiting_key=None):
        """原子领取一次任务后继续 (等待唤醒/轮询接续)。

        同一个等待点只允许一个执行者从 from_status 迁到 running: 其余并发
        轮询看到状态已变或 revision 不符就返回 None, 不再写子结果、不再续跑。
        waiting_key 是 result.waiting_on 的稳定 JSON 串, 防止旧等待对象迟到
        后唤醒新目标。
        """
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT status, revision, result FROM agent_tasks WHERE task_id = ?",
                (task_id,)).fetchone()
            if row is None or row["status"] != from_status:
                return None
            if expected_revision is not None \
                    and int(row["revision"] or 0) != int(expected_revision):
                return None
            if waiting_key is not None:
                result = json.loads(row["result"] or "{}")
                actual = json.dumps(result.get("waiting_on") or {}, sort_keys=True,
                                    ensure_ascii=False)
                if actual != waiting_key:
                    return None
            cursor = conn.execute(
                "UPDATE agent_tasks SET status = 'running', current_run_id = '',"
                " updated_at = ? WHERE task_id = ? AND status = ? AND revision = ?",
                (now_ts(), task_id, from_status, int(row["revision"] or 0)))
            if cursor.rowcount != 1:
                return None
        return self.agent_task(task_id)

    def fail_agent_task_waiting(self, task_id, error, expected_revision=None):
        """等待对象丢失/非法时进入明确可恢复状态, 不无声地永久等待。"""
        sql = ("UPDATE agent_tasks SET status = 'needs_review', error = ?,"
               " updated_at = ? WHERE task_id = ? AND status = 'waiting_task'")
        args = [str(error), now_ts(), task_id]
        if expected_revision is not None:
            sql += " AND revision = ?"
            args.append(int(expected_revision))
        with self.transaction() as conn:
            cursor = conn.execute(sql, tuple(args))
            return cursor.rowcount == 1

    def release_agent_task_claim(self, task_id, current_run_id=""):
        """接续失败时把空转的 running 退回等待态并恢复旧 Run 引用。

        已取消/已绑定新 Run 的任务不动。
        """
        with self.transaction() as conn:
            cursor = conn.execute(
                "UPDATE agent_tasks SET status = 'waiting_task', current_run_id = ?,"
                " updated_at = ? WHERE task_id = ? AND status = 'running'"
                " AND COALESCE(current_run_id, '') = ''",
                (current_run_id or "", now_ts(), task_id))
            return cursor.rowcount == 1

    def attach_agent_task_run(self, task_id, run_id, allowed_statuses=(
            "queued", "running", "waiting_task", "waiting_user", "needs_review",
            "partial", "failed")):
        """把新 Run 绑到任务; 已取消/已成功的任务不能被迟到的续跑复活。"""
        statuses = tuple(allowed_statuses)
        if not statuses:
            return None
        marks = ",".join("?" for _ in statuses)
        with self.transaction() as conn:
            cursor = conn.execute(
                f"UPDATE agent_tasks SET status = 'running', current_run_id = ?,"
                f" error = '', updated_at = ? WHERE task_id = ?"
                f" AND status IN ({marks})",
                (run_id, now_ts(), task_id, *statuses))
            if cursor.rowcount != 1:
                return None
        return self.agent_task(task_id)

    def cancel_agent_task(self, task_id, error="用户取消"):
        """原子取消; 已成功或已取消的任务不被覆盖。返回是否真的取消了。"""
        with self.transaction() as conn:
            cursor = conn.execute(
                "UPDATE agent_tasks SET status = 'cancelled', error = ?,"
                " updated_at = ? WHERE task_id = ?"
                " AND status NOT IN ('succeeded', 'cancelled')",
                (error, now_ts(), task_id))
            return cursor.rowcount == 1

    def descendant_agent_tasks(self, root_task_id):
        """全部后代 (含多层拆分), 不依赖单页查询上限, 深的先返回。"""
        rows = self.query(
            "WITH RECURSIVE tree(task_id, depth) AS ("
            " SELECT task_id, 0 FROM agent_tasks WHERE parent_task_id = ?"
            " UNION ALL SELECT t.task_id, tree.depth + 1 FROM agent_tasks t"
            " JOIN tree ON t.parent_task_id = tree.task_id)"
            " SELECT a.* FROM agent_tasks a JOIN tree ON a.task_id = tree.task_id"
            " ORDER BY tree.depth DESC, a.created_at ASC", (root_task_id,))
        return [_decode("agent_tasks", row) for row in rows]

    def page_agent_tasks(self, status=None, after_task_id="", limit=100,
                         learner_id="local"):
        """按 task_id 游标分页; 轮询不因超过单页上限而永远看不到最早的任务。"""
        sql = "SELECT * FROM agent_tasks WHERE learner_id = ?"
        args = [learner_id]
        if status:
            sql += " AND status = ?"
            args.append(status)
        if after_task_id:
            sql += " AND task_id > ?"
            args.append(after_task_id)
        sql += " ORDER BY task_id ASC LIMIT ?"
        args.append(max(1, int(limit or 100)))
        return [_decode("agent_tasks", row) for row in self.query(sql, tuple(args))]

    def agent_task_events(self, task_id, since=0, limit=500):
        return [_decode("agent_task_events", row) for row in self.query(
            "SELECT * FROM agent_task_events WHERE task_id = ? AND seq > ?"
            " ORDER BY seq LIMIT ?", (task_id, int(since or 0), int(limit)))]

    # ------------------------------------------------------------ 发布账本 (§3.3)
    def publication_by_key(self, idempotency_key):
        return _decode("agent_publications", self.one(
            "SELECT * FROM agent_publications WHERE idempotency_key = ?",
            (idempotency_key,)))

    def publication(self, publication_id):
        return _decode("agent_publications", self.one(
            "SELECT * FROM agent_publications WHERE publication_id = ?",
            (publication_id,)))

    def publications(self, task_id=None, course_id=None, status=None, limit=200):
        sql, args, where = "SELECT * FROM agent_publications", [], []
        if task_id:
            where.append("task_id = ?")
            args.append(task_id)
        if course_id:
            where.append("course_id = ?")
            args.append(course_id)
        if status:
            where.append("status = ?")
            args.append(status)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        args.append(int(limit))
        return [_decode("agent_publications", row) for row in self.query(sql, tuple(args))]

    def reserve_publication(self, task_id, course_id, version, idempotency_key,
                            contract_hash="", assembled_hash=""):
        """预留一次发布 (prepared): 同一幂等键已有记录时返回既有行, 不另开版本。

        已废弃 (abandoned) 的同键记录重新预留时复用该行并更新到新版本号,
        避免 UNIQUE 键挡住重试、或旧版本号被别的发布占用后误提交。"""
        existing = self.publication_by_key(idempotency_key)
        if existing is not None:
            if existing.get("status") == "abandoned":
                self.write("UPDATE agent_publications SET status = 'prepared',"
                           " version = ?, contract_hash = ?, assembled_hash = ?,"
                           " result = '{}', updated_at = ? WHERE publication_id = ?",
                           (int(version), contract_hash, assembled_hash, now_ts(),
                            existing["publication_id"]))
                return self.publication(existing["publication_id"]), False
            return existing, False
        publication_id = new_id("pub")
        stamp = now_ts()
        self.write(
            "INSERT INTO agent_publications(publication_id, task_id, course_id, version,"
            " idempotency_key, contract_hash, assembled_hash, status, result,"
            " created_at, updated_at) VALUES(?,?,?,?,?,?,?, 'prepared', '{}', ?, ?)",
            (publication_id, task_id, course_id, int(version), idempotency_key,
             contract_hash, assembled_hash, stamp, stamp))
        return self.publication(publication_id), True

    def update_publication(self, publication_id, status=None, result=None):
        row = self.publication(publication_id)
        if row is None:
            return None
        new_status = row["status"] if status is None else status
        new_result = row.get("result") if result is None else result
        self.write("UPDATE agent_publications SET status = ?, result = ?, updated_at = ?"
                   " WHERE publication_id = ?",
                   (new_status, json.dumps(new_result or {}, ensure_ascii=False),
                    now_ts(), publication_id))
        return self.publication(publication_id)

    # ------------------------------------------------------------ 调用账本 (§4.2)
    def record_model_call(self, call_id, task_id, root_task_id, usage=None,
                          status="reported", run_id=""):
        """按稳定 call_id 去重记账; 重复回执返回既有行且不重复计入子树用量。"""
        existing = self.one("SELECT * FROM model_call_ledger WHERE call_id = ?", (call_id,))
        if existing is not None:
            return _decode("model_call_ledger", existing), False
        stamp = now_ts()
        self.write(
            "INSERT INTO model_call_ledger(call_id, task_id, root_task_id, run_id, usage,"
            " status, created_at) VALUES(?,?,?,?,?,?,?)",
            (call_id, task_id or "", root_task_id or "", run_id or "",
             json.dumps(usage, ensure_ascii=False) if usage is not None else None,
             status, stamp))
        return _decode("model_call_ledger", self.one(
            "SELECT * FROM model_call_ledger WHERE call_id = ?", (call_id,))), True

    def subtree_usage(self, root_task_id):
        """任务树去重后的真实用量合计 (含未知用量的调用次数单独计数)。"""
        rows = self.query("SELECT usage, status FROM model_call_ledger"
                          " WHERE root_task_id = ?", (root_task_id,))
        totals = {"total_tokens": 0, "billable_tokens": 0, "input": 0, "output": 0,
                  "cached_input": 0, "model_calls": 0, "unknown_calls": 0}
        for row in rows:
            if row.get("status") == "unknown" or row.get("usage") is None:
                totals["unknown_calls"] += 1
                totals["model_calls"] += 1
                continue
            try:
                usage = json.loads(row["usage"])
            except (TypeError, ValueError):
                totals["unknown_calls"] += 1
                totals["model_calls"] += 1
                continue
            totals["model_calls"] += 1
            for key in ("total_tokens", "input", "output", "cached_input"):
                value = usage.get(key) if isinstance(usage, dict) else None
                totals[key] += value if isinstance(value, (int, float)) else 0
            # 计费口径: 前缀缓存命中的输入不重复计入预算 (只计新增输入+输出),
            # 否则长任务每轮重发历史会被缓存部分迅速耗尽名义上限。
            if isinstance(usage, dict):
                totals["billable_tokens"] += max(
                    0, int(usage.get("input") or 0)
                    - int(usage.get("cached_input") or 0)) \
                    + int(usage.get("output") or 0)
        if not totals["total_tokens"]:
            totals["total_tokens"] = totals["input"] + totals["output"]
        return totals

    # ------------------------------------------------------------ 预算预留 (§4.2)
    def budget_reservation(self, task_id):
        return self.one("SELECT * FROM task_budget_reservations WHERE task_id = ?",
                        (task_id,))

    def active_reservations(self, root_task_id):
        return self.query("SELECT * FROM task_budget_reservations"
                          " WHERE root_task_id = ? AND status = 'active'", (root_task_id,))

    def reserved_tokens(self, root_task_id):
        rows = self.active_reservations(root_task_id)
        return sum(int(row.get("reserved_tokens") or 0) for row in rows)

    def reserve_task_budget(self, task_id, root_task_id, amount):
        """在短事务内登记预留; 并发创建靠 BEGIN IMMEDIATE 串行, 不超卖由调用方
        在同一事务语义下先查后写 (reserve_child_budget 见 coach_api)。"""
        stamp = now_ts()
        self.write(
            "INSERT INTO task_budget_reservations(task_id, root_task_id, reserved_tokens,"
            " status, created_at, updated_at) VALUES(?,?,?, 'active', ?, ?)"
            " ON CONFLICT(task_id) DO UPDATE SET root_task_id = excluded.root_task_id,"
            " reserved_tokens = excluded.reserved_tokens, status = 'active',"
            " updated_at = excluded.updated_at",
            (task_id, root_task_id or "", int(amount or 0), stamp, stamp))
        return self.budget_reservation(task_id)

    def release_task_budget(self, task_id):
        row = self.budget_reservation(task_id)
        if row is None or row.get("status") != "active":
            return row
        self.write("UPDATE task_budget_reservations SET status = 'released', updated_at = ?"
                   " WHERE task_id = ?", (now_ts(), task_id))
        return self.budget_reservation(task_id)

    # ------------------------------------------------------------ 工作草稿
    def save_draft(self, task_id, artifact_id, kind="", content=None, producer_run_id=None,
                   source_refs=None, dependencies=None, meta=None):
        """往草稿的版本链尾插一版 (不可变行); 返回新行。"""
        latest = self.one("SELECT COALESCE(MAX(revision), 0) AS r FROM draft_artifacts"
                          " WHERE task_id = ? AND artifact_id = ?", (task_id, artifact_id))
        revision = int((latest or {}).get("r") or 0) + 1
        body = content if content is not None else {}
        stamp = now_ts()
        self.write(
            "INSERT INTO draft_artifacts(task_id, artifact_id, kind, revision, content,"
            " content_hash, producer_run_id, source_refs, dependencies, validation_refs,"
            " meta, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,'[]',?,?,?)",
            (task_id, artifact_id, kind, revision,
             json.dumps(body, ensure_ascii=False), sha256_json(body), producer_run_id,
             json.dumps(source_refs or [], ensure_ascii=False),
             json.dumps(dependencies or [], ensure_ascii=False),
             json.dumps(meta or {}, ensure_ascii=False), stamp, stamp))
        return self.draft(task_id, artifact_id, revision)

    def draft(self, task_id, artifact_id, revision=None):
        if revision is None:
            row = self.one("SELECT * FROM draft_artifacts WHERE task_id = ? AND artifact_id = ?"
                           " ORDER BY revision DESC LIMIT 1", (task_id, artifact_id))
        else:
            row = self.one("SELECT * FROM draft_artifacts WHERE task_id = ? AND artifact_id = ?"
                           " AND revision = ?", (task_id, artifact_id, int(revision)))
        return _decode("draft_artifacts", row)

    def drafts(self, task_id, kind=None):
        rows = self.query(
            "SELECT d.* FROM draft_artifacts d JOIN"
            " (SELECT artifact_id, MAX(revision) AS r FROM draft_artifacts"
            "  WHERE task_id = ? GROUP BY artifact_id) m"
            " ON d.artifact_id = m.artifact_id AND d.revision = m.r"
            " WHERE d.task_id = ? ORDER BY d.artifact_id", (task_id, task_id))
        out = [_decode("draft_artifacts", row) for row in rows]
        if kind:
            out = [row for row in out if row.get("kind") == kind]
        return out

    def draft_revisions(self, task_id, artifact_id):
        return [_decode("draft_artifacts", row) for row in self.query(
            "SELECT * FROM draft_artifacts WHERE task_id = ? AND artifact_id = ?"
            " ORDER BY revision", (task_id, artifact_id))]

    def patch_draft(self, task_id, artifact_id, expected_revision, content,
                    producer_run_id=None, source_refs=None, dependencies=None, meta=None):
        """按预期版本补丁: 最新版本不符直接报 revision_conflict, 不静默覆盖。"""
        current = self.draft(task_id, artifact_id)
        if current is None:
            raise CoachError("resource_missing", f"草稿不存在: {artifact_id}")
        if int(expected_revision) != int(current["revision"]):
            raise CoachError("revision_conflict",
                             f"草稿 {artifact_id} 已从 v{expected_revision} 变到 "
                             f"v{current['revision']}, 请先重读再补丁",
                             expected=int(current["revision"]), got=int(expected_revision))
        return self.save_draft(task_id, artifact_id, kind=current.get("kind") or "",
                               content=content, producer_run_id=producer_run_id,
                               source_refs=source_refs if source_refs is not None
                               else current.get("source_refs"),
                               dependencies=dependencies if dependencies is not None
                               else current.get("dependencies"),
                               meta=meta if meta is not None else current.get("meta"))

    def add_draft_validation_refs(self, task_id, artifact_id, revision, refs):
        row = self.draft(task_id, artifact_id, revision)
        if row is None:
            return None
        merged = list(row.get("validation_refs") or [])
        for ref in refs or []:
            if ref not in merged:
                merged.append(ref)
        self.write("UPDATE draft_artifacts SET validation_refs = ?, updated_at = ?"
                   " WHERE task_id = ? AND artifact_id = ? AND revision = ?",
                   (json.dumps(merged, ensure_ascii=False), now_ts(),
                    task_id, artifact_id, int(revision)))
        return self.draft(task_id, artifact_id, revision)

    # ------------------------------------------------------------ 迁移
    def record_migration(self, migration_id, kind, source_hash="", source_path="", stats=None):
        existing = self.one("SELECT * FROM migrations WHERE migration_id = ?", (migration_id,))
        if existing is not None:
            return existing, False
        self.write("INSERT INTO migrations(migration_id, kind, source_hash, source_path, stats,"
                   " created_at) VALUES(?,?,?,?,?,?)",
                   (migration_id, kind, source_hash, source_path,
                    json.dumps(stats or {}, ensure_ascii=False), now_ts()))
        return self.one("SELECT * FROM migrations WHERE migration_id = ?", (migration_id,)), True

    def migrations(self):
        return [_decode("migrations", row) for row in self.query(
            "SELECT * FROM migrations ORDER BY created_at")]


def db_path(root):
    return Path(root) / ".llmboard" / "coach.db"


def default_learner_id():
    """本机单学习者; 多学习者的隔离留在 learner_id 上。"""
    return os.environ.get("LLMBOARD_LEARNER_ID", "local")
