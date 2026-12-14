"""Local workbench for API-key players, harness players and study."""

from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import random
import re
import secrets
import threading
import time
from urllib.error import HTTPError

from .ai import (MODEL, MODEL_OPTIONS, PROVIDER_KINDS, ModelClient, environment_key,
                 highest_effort, opencode_go_key, play_turn)
from .benchmarks import BenchmarkLibrary, PROTOCOL, definition, summary
from .ai_cli import commentary_facts, commentary_messages, training_messages, validate_text_result
from .catalog import finished
from .cli import OnlineApi
from .course_position import PARSER_VERSION as _POSITION_PARSER_VERSION
from .course_position import extract_position
from .coach_agent import CoachAgent, prefix_messages
from .coach_api import CoachApi
from .coach_migrate import migrate_legacy
from .conversation import ConversationStore
from .coach_session import (CoachSessionStore, KEEP_TOKENS, TRIGGER_TOKENS, WINDOW_TOKENS,
                            compact, needs_compaction, prefix_tokens, prune_tool_outputs,
                            sanitize, tokens_of, turns_of)
from .game import Game, GameError, normalize_komi_value, vertex_to_human
from .go_bench import GoBench, REPORT_SCHEMA, BENCH_PROMPT, grade_move, model_question
from .records import RecordLibrary
from .katago import query_from_game
from .review import _candidates, normalize_thresholds
from .scoring import count, dead_from_ownership, ownership_uncertain
from .util import write_text_atomic


ACTORS = {"human": "人类棋手", "model": "API 模型", "harness": "Harness 棋手", "katago": "KataGo"}
COLORS = ("b", "w")
RESULT_PATTERN = re.compile(r"(?:[BW]\+(?:R|T|\d+(?:\.\d+)?)|0|Draw|Void)")
BENCH_MAX_PARALLEL = 8   # Go Bench 同时运行的测评模型数上限 (多模型并行):
                         # 每个模型一个后台线程各自请求、独立成报告, 8 个足够
                         # 覆盖常用对比; 再高容易撞提供商账户并发/限流。
REASONING_MAX_CHARS = 100_000   # 自动落子时界面保留的推理文本上限 (字符, 非 token):
                                # 思考开启时单步输出预算可达 32768 tokens
                                # (见 ai.THINKING_MIN_TOKENS), 推理原文数万字符属常态,
                                # 旧 4000 连一轮长推理的尾部都装不下。此上限只截界面
                                # 展示的尾巴保留长度, 不影响发给模型的会话历史。

# 上下文/token 设置 (设置页「上下文与 token 设置」可改, 存工作台数据并即时生效):
# 键 -> (默认值, 最小值, 最大值)。教练窗口默认 600k 上限: 主流模型虽有 1M 窗口,
# 太长上下文有注意力退化, 封顶后触发压缩点约 510k; 模块常量仍是无设置时的回落。
# - match_context_reset_tokens: 对弈会话历史估算达到此值整段重置 (conversation)
# - match_thinking_min_tokens: 思考开启时单次请求输出下限 (ai.THINKING_MIN_TOKENS)
# - match_turn_max_tokens: 落子请求基础输出上限 (ai.TURN_MAX_TOKENS)
# - match_reasoning_max_chars: 自动落子推理面板保留字符数 (REASONING_MAX_CHARS)
# - coach_context_window_tokens: 教练窗口上限 (与模型真实窗口取较小者)
# - coach_context_keep_tokens: 摘要外逐字保留的最近对话
# - coach_summary_max_tokens: 压缩摘要单次输出上限
CONTEXT_SETTING_DEFS = {
    "match_context_reset_tokens": (250_000, 16_000, 2_000_000),
    "match_thinking_min_tokens": (32_768, 2_048, 131_072),
    "match_turn_max_tokens": (2_048, 256, 32_768),
    "match_reasoning_max_chars": (100_000, 4_000, 1_000_000),
    "coach_context_window_tokens": (600_000, 16_000, 2_000_000),
    "coach_context_keep_tokens": (64_000, 1_000, 256_000),
    "coach_summary_max_tokens": (8_000, 256, 32_000),
}
CONTEXT_SETTING_LABELS = {
    "match_context_reset_tokens": "对弈会话压缩阈值",
    "match_thinking_min_tokens": "思考输出下限",
    "match_turn_max_tokens": "落子输出上限（基础）",
    "match_reasoning_max_chars": "推理展示保留（字符）",
    "coach_context_window_tokens": "教练上下文窗口（上限）",
    "coach_context_keep_tokens": "教练摘要外保留",
    "coach_summary_max_tokens": "教练摘要输出上限",
}


def integer(body, field, default, minimum, maximum):
    value = body.get(field, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise GameError(f"{field} 必须是 {minimum} 到 {maximum} 的整数")
    return value


def board_view(state):
    fields = ("size", "board", "turn", "last_move", "move_number", "captures",
              "game_over", "game_info", "current_node_id", "can_play", "version")
    result = {key: state[key] for key in fields if key in state}
    result["root_node_id"] = state["tree"]["id"]
    result["path"] = [{key: move[key] for key in ("id", "n", "color", "coord")}
                      for move in state["path"]]
    return result


class QuizLog:
    """把工作台的答题记录包装成教练工具的数据源, 只读快照。"""

    def __init__(self, studio):
        self.studio = studio

    def _rows(self):
        with self.studio.lock:
            return [dict(row) for row in self.studio.data["attempts"]]

    @staticmethod
    def _match(row, filters):
        for key in ("topic", "rank", "status"):
            value = filters.get(key)
            if value and row.get(key) != value:
                return False
        return True

    def attempts(self, filters=None, limit=30):
        rows = [row for row in self._rows() if self._match(row, filters or {})]
        fields = ("id", "topic", "rank", "status", "move", "answers", "question", "reason", "created")
        return [{key: row[key] for key in fields if key in row} for row in rows[-limit:]]

    def stats(self, filters=None):
        filters = filters or {}
        rows = [row for row in self._rows() if self._match(row, filters)]
        topics = {}
        units = {}
        for row in rows:
            topic = row.get("topic") or ""
            cell = topics.setdefault(topic, {"topic": topic, "total": 0, "correct": 0})
            cell["total"] += 1
            cell["correct"] += int(row.get("status") == "correct")
            key = (row.get("rank") or "", topic)
            unit = units.setdefault(key, {"rank": key[0], "topic": topic,
                                          "total": 0, "correct": 0, "ids": set()})
            unit["total"] += 1
            unit["correct"] += int(row.get("status") == "correct")
            if row.get("id"):
                unit["ids"].add(row["id"])
        total = len(rows)
        correct = sum(cell["correct"] for cell in topics.values())
        return {
            "total": total, "correct": correct,
            "accuracy": (correct / total) if total else None,
            "topics": sorted(({"topic": topic, **cell} for topic, cell in topics.items()),
                             key=lambda cell: cell["correct"] / cell["total"]),
            "units": [{"rank": row["rank"], "topic": row["topic"], "total": row["total"],
                       "correct": row["correct"], "solved": len(row["ids"])}
                      for row in units.values()],
        }


def _longest_common_run(a, b):
    """最长公共连续子串长度 (标题短, 直接 DP)。"""
    best = 0
    previous = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        current = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                current[j] = previous[j - 1] + 1
                best = max(best, current[j])
        previous = current
    return best


def _match_course_for_step(text, concept_ids, catalog):
    """旧定稿步骤到课程的唯一最佳匹配: 标题互含或概念重叠才算候选,
    最高分不唯一时返回 None (不猜测链接)。"""
    def normalize(value):
        return "".join(str(value or "").split()).lower()

    haystack = normalize(text)
    wanted = {str(c).lower() for c in (concept_ids or [])}

    common_run = _longest_common_run

    scored = []
    for row in catalog or []:
        title = normalize(row.get("title"))
        score = common_run(title, haystack) if len(title) >= 2 else 0
        if score < 2:
            score = 0
        concepts = {str(c).lower() for c in (row.get("concept_ids") or [])}
        overlap = wanted & concepts
        if overlap:
            score = max(score, 2 * len(overlap))
        if score:
            scored.append((score, row))
    if not scored:
        return None
    top = max(score for score, _row in scored)
    winners = [row for score, row in scored if score == top]
    return winners[0] if len(winners) == 1 else None


def _learning_topic(message):
    """主入口明确的学习目标。概念问答、续学和课内辅导保持原语境。"""
    text = str(message or "").strip().rstrip("。！!？?")
    if re.search(r"接着|上次|继续学|不想学|不(?:用|要|需要).{0,8}(?:方案|课程|计划|课件)|"
                 r"只(?:想|需|要)?(?:问|了解|听|解释|回答|讲)|(?:举例|比如|例如|假如|如果).{0,8}想学", text):
        return None
    match = re.search(r"(?:^|[，。！？,;；\s])(?:今天|现在)?(?:我)?(?:想要学|想学|要学|希望学|请教我|先教我|教我|带我学|学一下)"
                      r"(?:习)?(?:一下)?\s*(.+)", text)
    if not match:
        return None
    topic = re.split(r"[，。！？,;；]", match.group(1))[0].strip()
    if len(topic) < 2 or topic in ("这个", "什么", "什么好", "哪一课"):
        return None
    return topic


def refine_task_intent(message, ref, detected, catalog=None):
    """主教练入口的语义修正 (main-coach-workspace-plan §5.2, MC-02/MC-03)。

    ``detected`` 是 CoachApi._detect_task_intent 的保守短语匹配结果; 这里只做
    语义层面的收窄/补齐, 不另建任务框架:
    - 能力询问 ("你能不能生成课程") 与评价 ("这门课怎么样") 不是行动请求,
      即使含 "生成课程" 也返回 None, 交给普通答疑回答, 不误开作者任务;
    - 明确的祈使做课请求 ("给我做一节吃子课") 补成 author_course (原短语表
      只认 "做一门课/帮我做一门", 认不出 "做一节…课");
    - 指着当前页的修订 ("把这页改简单并保存") 在有 Enrollment 引用时补成
      revise_course (原规则要求带页码);
    - 学习目标统一创建带课和题单的方案。课程库只影响选课，保留 catalog 参数兼容旧调用。
    其余情况原样返回 ``detected``。
    """
    text = str(message or "")
    ref = ref or {}
    if re.search(r"(不要|不用|无需|先别|不需要).{0,10}(计划|安排|方案|课程|课件)", text):
        return None
    if (not detected or detected[0] == "training_plan") and not _learning_topic(text) and re.search(
            r"修改|调整|变更|推迟|提前|延后|改到|改成|改为|查看|进度|还剩|能不能|是什么|为什么", text) and re.search(
            r"计划|方案|安排", text):
        return None
    # 能力询问: 以 "你能/能不能/可不可以/会不会" 之类指向教练能力的问句开头,
    # 或在问 "如何/怎么生成课程" 这类做法 —— 回答能力即可, 不执行。
    if re.search(r"(你能|能不能|可不可以|会不会|能否|你会不会)", text) \
            and re.search(r"(课程|课件|微课|课)", text) \
            and not re.search(r"(给我|帮我|请为我|制作|创建)\s*(做|生成|写|来|上)", text):
        return None
    if re.search(r"(如何|怎么|怎样)\s*(生成|制作|创建|做).{0,6}(课程|课件|微课)", text):
        return None
    # 评价类: 不开新任务。
    if re.search(r"(这门课|这节课|这堂课|课程|课件).{0,8}(怎么样|如何|好不好|质量|行不行)", text) \
            and not re.search(r"(生成|做|写|创建|新建)", text):
        return None
    # 指着当前页的修订请求 (无页码, 但引用里有 enrollment 时有确定基线)。
    if ref.get("enrollment_id") and detected is None and (
            re.search(r"(修订|修改|改|精简|简化|删改).{0,10}(这一页|这页|当前页|本页)", text)
            or re.search(r"(这一页|这页|当前页|本页).{0,10}(修订|修改|改|精简|简化|删改)", text)):
        constraints = {"instruction": text, "operation": "edit_slide"}
        for key in ("course_id", "course_version"):
            if ref.get(key) is not None:
                constraints[key] = ref[key]
        if ref.get("slide_id"):
            constraints["target_slide_ids"] = [ref["slide_id"]]
        return "revise_course", constraints
    if detected is None and re.search(r"(制定|安排|给我|做|生成|规划).{0,20}(学习方案|学习计划|训练方案)", text):
        if not re.search(r"(能不能|可不可以|是否|怎么|如何|不要|不用|不需要)", text):
            detected = ("training_plan", {"evidence_basis": "user_goal"})
    # 祈使安排训练: "给我安排两天训练/每日学习计划" (原短语表只认固定说法)。
    if detected is None and re.search(r"(安排|制定).{0,14}(训练|学习计划|每日计划)", text) \
            and not re.search(r"(怎么样|如何|吗\s*$|么\s*$)", text):
        days_match = re.search(r"([一二三四五六七]|\d+)\s*(天|周)", text)
        days = 2
        if days_match:
            numeral = days_match.group(1)
            days = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7}.get(numeral)
            if days is None:
                days = int(numeral)
            if days_match.group(2) == "周":
                days *= 7
        # 资料不足时按用户目标给基础安排 (§7.1), 不谎称已分析表现。
        detected = ("training_plan", {"days": days, "evidence_basis": "user_goal"})
    # 祈使做课: "做一节X课" 等原短语表未覆盖的说法。
    if detected is None and re.search(
            r"(给我|帮我|请|来|上|做|生成|写|建).{0,6}(一节|一门|一堂|一个系列).{0,14}课", text) \
            and not re.search(r"(怎么样|如何|吗\s*$|么\s*$)", text):
        constraints = {}
        if ref.get("course_id"):
            constraints["course_id"] = ref["course_id"]
        return "author_course", constraints
    if (detected is None or detected[0] == "training_plan") and not ref.get("enrollment_id"):
        topic = _learning_topic(text)
        if topic:
            return "training_plan", {**(detected[1] if detected else {}),
                                     "learning_topic": topic, "evidence_basis": "user_goal"}
    return detected


class Studio:
    def __init__(self, hub):
        self.hub = hub
        self.lock = threading.RLock()
        self.path = hub.root / ".llmboard" / "ai-studio.json"
        self.providers_path = hub.root / ".llmboard" / "ai-providers.json"
        self.data = self._read(self.path, {"matches": {}, "attempts": [], "reports": [], "plan": None})
        if self.path.exists() and not isinstance(self.data, dict):
            raise GameError("AI 工作台记录文件格式无效")
        self.providers = self._read(self.providers_path, None)
        if self.providers is None:
            self.providers = [{"id": "deepseek", "name": "DeepSeek", "kind": "deepseek", "base_url": "",
                               "key": "", "catalog": [], "models": [row["id"] for row in MODEL_OPTIONS]},
                              {"id": "opencode-go", "name": "OpenCode Go", "kind": "opencode-go",
                               "base_url": "", "key": "", "catalog": [], "models": []}]
            self._save_providers()
        elif not isinstance(self.providers, list) or any(not isinstance(row, dict) for row in self.providers):
            raise GameError("模型提供商文件格式无效")
        self.environment_key = environment_key()
        self.opencode_go_key = opencode_go_key()
        self.jobs = {}
        self.review_jobs = {}
        self.matches_running = {}
        self.index = None
        self._bank_index = None
        self._bank_index_dirty = False
        self._bank_index_path = hub.root / ".llmboard" / "bank-index.json"
        self.library = BenchmarkLibrary(hub.root)
        self.records = RecordLibrary(hub.root, hub, actors=self._match_actors,
                                     names=self._identity_names)
        self.coach = CoachSessionStore(hub.root)
        self.conversations = ConversationStore(hub.root)
        self._conversation_cache = {}
        self.quiz = QuizLog(self)
        # 教练工作区按需打开: 不用教练功能时不建库, 也不占着 SQLite 文件。
        self._coach_api = None
        self._coach_api_lock = threading.Lock()
        self.migration = {}
        # 内置 agent (教练/课程作者/棋手) 的默认选择: 模型支持的最高思考强度。
        config = self.data.setdefault(
            "model_config", {"model": MODEL, "effort": highest_effort(MODEL_OPTIONS[0]["efforts"])})
        self._migrate_config(config)
        for meta in self.data.get("matches", {}).values():
            if isinstance(meta, dict) and isinstance(meta.get("model_config"), dict):
                self._migrate_config(meta["model_config"])
        if self._migrate_actors(self.data):
            self._save()

    @property
    def coach_api(self):
        """第一次用到教练接口时才建库并迁移旧会话 (迁移幂等)。

        页内多个请求可能同时第一次碰到教练接口 (如习题页题单与内置教练
        并发), 用锁保证只建一份, 双检后直接返回已建的实例。
        """
        if self._coach_api is None:
            with self._coach_api_lock:
                if self._coach_api is None:
                    self._coach_api = self._build_coach_api()
        return self._coach_api

    def _build_coach_api(self):
        api = CoachApi(self)
        # 主教练语义修正 (§5.2): 在原短语匹配外补能力询问/评价的收窄与
        # 指页修订/做课祈使的识别。包装只改写意图判定结果, 不改任务契约与执行。
        _detect = api._detect_task_intent

        def _refined_detect(message, ref, _detect=_detect):
            detected = _detect(message, ref)
            return refine_task_intent(message, ref, detected)

        api._detect_task_intent = _refined_detect
        # 主入口未绑定任务的对话 Run 不再受默认 6 步上限 (MC-02 真实链路:
        # 教学探索在第 6 步被截断成 partial 且无正文)。仅 general Thread
        # 与习题页内置教练 (practice-session) 提升到与 answer 契约一致的
        # 16 步 (取题/读盘工具链需要多轮); 已绑定任务走各自任务配置,
        # 课程侧栏等资源 Thread 的默认行为不变。
        from .coach_runtime import RunConfig as _RunConfig
        _runtime = api.runtime
        _orig_create_run = _runtime.create_run
        _store = api.store

        def _main_create_run(thread_id, *args, **kwargs):
            if not kwargs.get("task_id"):
                try:
                    thread = _store.thread(thread_id)
                except Exception:            # noqa: BLE001
                    thread = None
                if thread is not None and (
                        thread.get("resource_key") == "general"
                        or str(thread.get("resource_key") or "").startswith(
                            "practice-session:")):
                    config = kwargs.get("config")
                    if config is None or getattr(config, "max_steps", 6) <= 6:
                        base = config or _RunConfig()
                        kwargs["config"] = _RunConfig(
                            max_output_tokens=base.max_output_tokens,
                            max_steps=16, max_tool_calls=32,
                            deadline_seconds=max(base.deadline_seconds, 900),
                            token_budget=base.token_budget)
            return _orig_create_run(thread_id, *args, **kwargs)

        _runtime.create_run = _main_create_run
        self.migration = migrate_legacy(api.store, self.hub.root, quiz=self.quiz)
        return api

    @staticmethod
    def _read(path, default=None):
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return default

    def _save(self):
        write_text_atomic(self.path, json.dumps(self.data, ensure_ascii=False, indent=2))

    def _save_providers(self):
        write_text_atomic(self.providers_path, json.dumps(self.providers, ensure_ascii=False, indent=2))

    @staticmethod
    def _migrate_actors(data):
        """旧存储里 API 模型棋手的代号叫 deepseek (任何模型都走它, 并非 DeepSeek 专属)。

        统一改名为 model; 返回是否有改动需要落盘。
        """
        changed = False
        for meta in (data.get("matches") or {}).values():
            actors = meta.get("actors") if isinstance(meta, dict) else None
            if not isinstance(actors, dict):
                continue
            for color, actor in list(actors.items()):
                if actor == "deepseek":
                    actors[color] = "model"
                    changed = True
        return changed

    def _migrate_config(self, config):
        """Model IDs used to be bare; they now carry the provider that serves them."""
        model = config.get("model")
        if not isinstance(model, str) or ":" in model or not self.providers:
            return
        provider = next((row for row in self.providers if row.get("kind") == "deepseek"), self.providers[0])
        config["model"] = f"{provider['id']}:{model}"

    def _env_key(self, provider):
        """服务进程环境里预置的 key: DeepSeek 与 OpenCode Go 各走自己的环境变量组。"""
        if provider["kind"] == "deepseek":
            return self.environment_key
        if provider["kind"] == "opencode-go":
            return self.opencode_go_key
        return ""

    def _configured(self, provider):
        return bool(provider.get("key")) or bool(self._env_key(provider))

    @staticmethod
    def _model_catalog(provider):
        catalog = provider.get("catalog") or PROVIDER_KINDS[provider["kind"]]["catalog"]
        return [row for row in catalog if isinstance(row, dict) and isinstance(row.get("id"), str)]

    def _models(self):
        rows = []
        for provider in self.providers:
            if not self._configured(provider):
                continue
            efforts = PROVIDER_KINDS[provider["kind"]]["efforts"]
            catalog = {row["id"]: row for row in self._model_catalog(provider)}
            for mid in provider["models"]:
                row = catalog.get(mid) or {}
                entry = {"id": f"{provider['id']}:{mid}", "name": row.get("name") or mid,
                         "provider": provider["id"], "provider_name": provider["name"],
                         "efforts": row.get("efforts") or efforts}
                if isinstance(row.get("context"), int) and row["context"] > 0:
                    entry["context"] = row["context"]
                if isinstance(row.get("output"), int) and row["output"] > 0:
                    entry["output"] = row["output"]
                rows.append(entry)
        return rows

    def _model_name(self, model_id):
        row = next((row for row in self._models() if row["id"] == model_id), None)
        return row["name"] if row else model_id

    def _provider(self, pid):
        provider = next((row for row in self.providers if row["id"] == pid), None)
        if provider is None:
            raise GameError("找不到该模型提供商")
        return provider

    def _provider_view(self, provider):
        kind = PROVIDER_KINDS[provider["kind"]]
        key = provider.get("key") or ""
        return {"id": provider["id"], "name": provider["name"], "kind": provider["kind"],
                "kind_label": kind["label"], "base_url": provider.get("base_url") or kind["base_url"],
                "has_key": bool(key), "key_hint": ("…" + key[-4:]) if key else "",
                "configured": self._configured(provider), "catalog": self._model_catalog(provider),
                "models": list(provider["models"])}

    def _config(self, value=None):
        config = value if value is not None else self.data["model_config"]
        if not isinstance(config, dict):
            raise GameError("请选择模型与思考强度")
        model = config.get("model")
        entry = next((row for row in self._models() if row["id"] == model), None)
        if entry is None:
            raise GameError("模型或思考强度不可用，请在设置 › 模型中重新选择")
        effort = config.get("effort")
        if effort is None:
            # 未选强度: 内置 agent 默认用该模型支持的最高强度 (显式选定值仍照旧尊重)。
            effort = highest_effort(entry["efforts"])
        elif effort not in entry["efforts"]:
            raise GameError("模型或思考强度不可用，请在设置 › 模型中重新选择")
        return {"model": model, "effort": effort}

    def _context_settings(self):
        """已保存的上下文设置补齐默认值后的完整字典 (存储被手改坏时逐项回落默认)。"""
        stored = self.data.get("context_settings")
        stored = stored if isinstance(stored, dict) else {}
        out = {}
        for key, (default, minimum, maximum) in CONTEXT_SETTING_DEFS.items():
            value = stored.get(key)
            out[key] = value if type(value) is int and minimum <= value <= maximum else default
        if out["coach_context_keep_tokens"] >= out["coach_context_window_tokens"]:
            # 保留量不得吞掉整个窗口: 默认保留 (64k) 在小窗口下同样过大时取半窗。
            default_keep = CONTEXT_SETTING_DEFS["coach_context_keep_tokens"][0]
            window = out["coach_context_window_tokens"]
            out["coach_context_keep_tokens"] = default_keep if default_keep < window \
                else max(1_000, window // 2)
        return out

    def _validate_context_settings(self, value):
        """校验并合并设置页提交的上下文设置 (部分更新), 返回完整字典。"""
        if not isinstance(value, dict):
            raise GameError("上下文设置必须是对象")
        merged = self._context_settings()
        for key, item in value.items():
            spec = CONTEXT_SETTING_DEFS.get(key)
            if spec is None:
                raise GameError(f"未知的上下文设置: {key}")
            _default, minimum, maximum = spec
            label = CONTEXT_SETTING_LABELS.get(key, key)
            if type(item) is not int or not minimum <= item <= maximum:
                raise GameError(f"{label} 必须是 {minimum} 到 {maximum} 的整数")
            merged[key] = item
        if merged["coach_context_keep_tokens"] >= merged["coach_context_window_tokens"]:
            raise GameError("教练摘要外保留必须小于教练上下文窗口")
        return merged

    def _client(self, config=None, timeout=None, session_id=None):
        config = self._config(config)
        provider_id, _, model_id = config["model"].partition(":")
        provider = self._provider(provider_id)
        key = provider.get("key") or self._env_key(provider)
        if not key:
            raise GameError(f"请先在设置 › 模型中为「{provider['name']}」填写 API key")
        return ModelClient(provider["kind"], key=key, model=model_id, effort=config["effort"],
                           base_url=provider.get("base_url"), label=provider["name"],
                           timeout=timeout, session_id=session_id,
                           thinking_min_tokens=self._context_settings()[
                               "match_thinking_min_tokens"])

    def _reselect(self):
        """Keep the stored selection usable after the provider list changed."""
        models = self._models()
        config = self.data["model_config"]
        entry = next((row for row in models if row["id"] == config.get("model")), None) or (models[0] if models else None)
        if entry is not None:
            config["model"] = entry["id"]
            if config.get("effort") not in entry["efforts"]:
                config["effort"] = highest_effort(entry["efforts"])
        self._save()

    def _save_provider(self, body):
        pid = body.get("id")
        with self.lock:
            existing = next((row for row in self.providers if row["id"] == pid), None) if isinstance(pid, str) else None
        if pid and existing is None:
            raise GameError("找不到该模型提供商")
        name = body.get("name")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
            raise GameError("请填写提供商名称，最多 60 字")
        kind = body.get("kind")
        if kind not in PROVIDER_KINDS:
            raise GameError("请选择提供商类型")
        base_url = body.get("base_url", existing["base_url"] if existing else "")
        if not isinstance(base_url, str) or len(base_url) > 300:
            raise GameError("请填写有效的接口地址")
        base_url = base_url.strip().rstrip("/")
        if base_url and not base_url.startswith(("http://", "https://")):
            raise GameError("接口地址需以 http:// 或 https:// 开头")
        if not base_url and not PROVIDER_KINDS[kind]["base_url"]:
            raise GameError("请填写接口地址")
        if "key" in body:
            key = body["key"]
            if not isinstance(key, str) or len(key) > 256:
                raise GameError("请提供有效的 API key")
            key = key.strip()
            if key and (not key.isascii() or not key.isprintable() or " " in key):
                raise GameError("API key 需为单行可见字符")
        else:
            key = existing["key"] if existing else ""
        # 显式清除已保存 key (不用删整个提供商); 若同时填了新 key, 新 key 优先。
        typed_key = body.get("key")
        if body.get("clear_key") and not (isinstance(typed_key, str) and typed_key.strip()):
            key = ""
        models = body.get("models", existing["models"] if existing else [])
        if (not isinstance(models, list) or len(models) > 400
                or any(not isinstance(mid, str) or not 1 <= len(mid) <= 120 for mid in models)):
            raise GameError("模型列表格式无效")
        catalog = list(existing["catalog"]) if existing and existing["kind"] == kind else []
        # 刷新预览得到的目录随保存一起落盘 (刷新本身不写盘, 见 _refresh_models)。
        raw_catalog = body.get("catalog")
        if isinstance(raw_catalog, list):
            if len(raw_catalog) > 400:
                raise GameError("模型目录过大")
            kind_efforts = PROVIDER_KINDS[kind]["efforts"]
            by_id = {row["id"]: row for row in catalog if isinstance(row, dict) and row.get("id")}
            for row in raw_catalog:
                if not isinstance(row, dict):
                    raise GameError("模型目录格式无效")
                mid = str(row.get("id") or "").strip()
                if not 1 <= len(mid) <= 120:
                    raise GameError("模型 ID 格式无效")
                # 注意: 这里不能复用外层 `name` (提供商名) 变量——曾导致保存时
                # 提供商名被最后一条目录的模型名覆盖 (显示成模型名而非提供商)。
                model_name = str(row.get("name") or mid).strip()[:120] or mid
                efforts = [eff for eff in (row.get("efforts") or []) if eff in kind_efforts]
                entry = {"id": mid, "name": model_name,
                         "efforts": efforts or list(kind_efforts)}
                for opt in ("context", "output"):
                    if isinstance(row.get(opt), int) and row[opt] > 0:
                        entry[opt] = row[opt]
                if mid in by_id:
                    catalog[catalog.index(by_id[mid])] = entry
                    by_id[mid] = entry
                else:
                    catalog.append(entry)
                    by_id[mid] = entry
        extra = body.get("add_models") or []
        if not isinstance(extra, list) or any(not isinstance(mid, str) or not 1 <= len(mid.strip()) <= 120
                                              for mid in extra):
            raise GameError("手动添加的模型 ID 格式无效")
        known = {row["id"] for row in catalog} | {row["id"] for row in PROVIDER_KINDS[kind]["catalog"]}
        for mid in extra:
            mid = mid.strip()
            if mid not in known:
                catalog.append({"id": mid, "name": mid, "efforts": PROVIDER_KINDS[kind]["efforts"]})
                known.add(mid)
        record = {"id": existing["id"] if existing else secrets.token_hex(4), "name": name.strip(),
                  "kind": kind, "base_url": base_url, "key": key, "catalog": catalog,
                  "models": [mid for mid in dict.fromkeys(models) if mid in known]}
        with self.lock:
            if existing:
                self.providers[self.providers.index(existing)] = record
            else:
                self.providers.append(record)
            self._save_providers()
            self._reselect()
        return self._overview()

    def _delete_provider(self, body):
        with self.lock:
            provider = next((row for row in self.providers if row["id"] == body.get("id")), None)
            if provider is None:
                raise GameError("找不到该模型提供商")
            self.providers.remove(provider)
            self._save_providers()
            self._reselect()
        return self._overview()

    def _refresh_models(self, body):
        """拉取模型目录做预览: 只用本次请求给的草稿字段 (可带未保存的 key/地址),
        不修改、不落盘任何已保存的提供商; 用户在界面点保存后才写入。"""
        pid = body.get("id") if isinstance(body.get("id"), str) else ""
        existing = self._provider(pid) if pid else None
        kind = body.get("kind") or (existing["kind"] if existing else "")
        if kind not in PROVIDER_KINDS:
            raise GameError("请选择提供商类型")
        raw_base = body.get("base_url")
        base_url = raw_base.strip() if isinstance(raw_base, str) else (
            existing.get("base_url") or "" if existing else "")
        base_url = base_url.rstrip("/")
        if base_url and not base_url.startswith(("http://", "https://")):
            raise GameError("接口地址需以 http:// 或 https:// 开头")
        if not base_url and not PROVIDER_KINDS[kind]["base_url"]:
            raise GameError("请填写接口地址")
        name = str(body.get("name") or (existing["name"] if existing else "模型提供商")).strip() \
            or "模型提供商"
        typed_key = body.get("key")
        if isinstance(typed_key, str) and typed_key.strip():
            key = typed_key.strip()
            if len(key) > 256 or not key.isascii() or not key.isprintable() or " " in key:
                raise GameError("API key 需为单行可见字符")
        elif body.get("clear_key"):
            key = ""
        elif existing:
            key = existing.get("key") or self._env_key(existing)
        else:
            key = self._env_key({"kind": kind})
        if not key:
            raise GameError(f"请先为「{name}」填写 API key（刷新仅预览，不会保存）")
        client = ModelClient(kind, key=key, model="", base_url=base_url or None, label=name)
        catalog = client.list_models()
        return {"catalog": catalog, "preview": True,
                "provider_id": existing["id"] if existing else ""}

    def _engine_ready(self):
        return bool(self.hub.engine and self.hub.engine.enabled)

    def _catalog(self, refresh=False):
        with self.lock:
            if self.index is not None and not refresh:
                return self.index
            index = {}
            starter = self._read(self.hub.root / "benchmarks" / "go-starter.json", {})
            starter_units = {}
            for problem in starter.get("problems", []):
                topic = problem["topic"]
                starter_units.setdefault(topic, len(starter_units) + 1)
                index[problem["id"]] = {"id": problem["id"], "topic": topic,
                                        "rank": "starter", "unit": starter_units[topic],
                                        "problem": problem}
            root = self.hub.root / ".llmboard" / "golaxy-workbook"
            plan = self._read(root / "plan.json", {})
            for rank, units in plan.get("ranks", {}).items():
                for unit, topic, _ in units:
                    if not topic or topic.startswith("综合"):
                        continue
                    for path in (root / "problems" / rank / f"unit-{unit:03}").glob("question-*.json"):
                        number = path.stem.removeprefix("question-")
                        pid = f"golaxy-{rank}-{unit:03}-{number}"
                        index[pid] = {"id": pid, "topic": topic, "rank": rank,
                                      "unit": unit, "file": path}
            self.index = index
            return index

    def _rows(self, filters):
        rank, topic = filters.get("rank"), filters.get("topic")
        return [row for row in self._catalog().values()
                if (not rank or row["rank"] == rank) and (not topic or row["topic"] == topic)]

    def _units(self, rank):
        if not isinstance(rank, str) or not rank or len(rank) > 40:
            raise GameError("请选择难度")
        groups = {}
        for row in self._catalog().values():
            if row["rank"] != rank:
                continue
            key = row.get("unit") or 0
            group = groups.setdefault(key, {"unit": key, "topic": row["topic"], "ids": []})
            group["ids"].append(row["id"])
        units = sorted(groups.values(), key=lambda item: (item["unit"], item["topic"]))
        return {"rank": rank, "units": [{**item, "rank": rank, "total": len(item["ids"])}
                                        for item in units]}

    @staticmethod
    def _unit_number(value):
        try:
            number = int(str(value))
        except (TypeError, ValueError):
            raise GameError("请选择题型（单元编号）") from None
        if not 0 <= number <= 10_000:
            raise GameError("请选择题型（单元编号）")
        return number

    def _unit_set(self, rank, unit):
        target = None
        for item in self._units(rank)["units"]:
            if item["unit"] == unit:
                target = item
                break
        if target is None:
            raise GameError("这个级别没有该题型")
        with self.lock:
            statuses = {attempt["id"]: attempt["status"] for attempt in self.data["attempts"]
                        if attempt.get("id")}
        exercises = []
        for order, pid in enumerate(target["ids"], start=1):
            _, problem = self._problem(pid)
            game = Game.from_sgf(problem["sgf"])
            game.goto_end()
            state = game.state_dict()
            suffix = pid.rsplit("-", 1)[-1]
            exercises.append({"id": pid, "no": int(suffix) if suffix.isdigit() else order,
                              "size": state["size"], "board": state["board"],
                              "question": problem.get("question") or "",
                              "status": statuses.get(pid, "")})
        exercises.sort(key=lambda item: item["no"])
        return {"rank": rank, "unit": unit, "topic": target["topic"],
                "total": len(exercises), "exercises": exercises}

    def _load_problem(self, row):
        problem = row.get("problem")
        if problem is None:
            problem = self._read(row["file"])
        if not problem:
            raise GameError("题目文件缺失，请刷新题库")
        return {**problem, "topic": row["topic"], "id": row["id"]}

    def _problem(self, pid):
        row = self._catalog().get(str(pid))
        if row is None:
            raise GameError("未找到该题目")
        return row, self._load_problem(row)

    def _sample(self, filters, count):
        rows = self._rows(filters)
        if not rows:
            raise GameError("当前筛选条件下没有题目")
        if count > len(rows):
            raise GameError(f"当前筛选只有 {len(rows)} 道题，请减少测评题数")
        return [self._load_problem(row) for row in random.sample(rows, count)]

    def _stats(self):
        with self.lock:
            attempts = list(self.data["attempts"])
            plan = self.data["plan"]
        topics = defaultdict(lambda: {"total": 0, "correct": 0})
        units = {}
        for attempt in attempts:
            row = topics[attempt["topic"]]
            row["total"] += 1
            row["correct"] += int(attempt["status"] == "correct")
            key = (attempt.get("rank", ""), attempt["topic"])
            unit = units.setdefault(key, {"rank": key[0], "topic": key[1],
                                          "total": 0, "correct": 0, "ids": set()})
            unit["total"] += 1
            unit["correct"] += int(attempt["status"] == "correct")
            if attempt.get("id"):
                unit["ids"].add(attempt["id"])
        return {"total": len(attempts), "correct": sum(row["correct"] for row in topics.values()),
                "topics": [{"topic": topic, **row} for topic, row in topics.items()],
                "units": [{"rank": row["rank"], "topic": row["topic"], "total": row["total"],
                           "correct": row["correct"], "solved": len(row["ids"])}
                          for row in units.values()],
                "plan": plan}

    def _overview(self):
        levels = {}
        for row in self._catalog().values():
            topics = levels.setdefault(row["rank"], {})
            topics[row["topic"]] = topics.get(row["topic"], 0) + 1
        with self.lock:
            matches = self.data["matches"].copy()
            reports = [{k: r[k] for k in ("id", "created", "correct", "total", "model",
                                          "model_config", "benchmark") if k in r}
                       for r in self.data["reports"][-12:]][::-1]
            providers = [self._provider_view(row) for row in self.providers]
            provider_ready = any(row["configured"] for row in providers)
        with self.hub.lock:
            games = dict(self.hub.games.items())
        # 概览要带上是否终局, 前端才能不把结束的棋当成当前对局恢复出来。
        # 只对工作台创建的对局取摘要, 其余对局只需要标题。
        brief = {gid: games[gid].summary() for gid in matches if gid in games}
        return {"provider_ready": provider_ready, "providers": providers,
                "provider_kinds": {kind: {"label": info["label"], "base_url": info["base_url"],
                                          "catalog": info["catalog"]}
                                   for kind, info in PROVIDER_KINDS.items()},
                "model": self.data["model_config"]["model"],
                "model_config": self.data["model_config"], "models": self._models(),
                "benchmarks": self.library.list(), "katago": self._engine_ready(),
                "levels": levels, "total": sum(sum(topics.values()) for topics in levels.values()),
                "matches": [{"id": gid, "title": brief[gid]["title"],
                             "game_over": brief[gid]["game_over"], "result": brief[gid]["result"],
                             **meta}
                            for gid, meta in reversed(list(matches.items())) if gid in brief],
                "games": [{"id": gid, "title": session.title, "game_over": brief.get(gid, {}).get("game_over")}
                          for gid, session in reversed(list(games.items()))],
                "reports": reports, "training": self._stats(),
                "identity": self.data.get("identity") or "",
                "context_settings": self._context_settings(),
                # 围棋知识图谱开关: 默认关闭 (data 无此键时为 False)。
                "knowledge_graph_enabled": bool(self.data.get("knowledge_graph_enabled"))}

    def _match(self, gid):
        with self.lock:
            meta = self.data["matches"].get(gid)
        if meta is None:
            raise GameError("此棋局未通过 AI 工作台创建")
        return self.hub.session(gid), meta

    def _conversation(self, gid, color, model):
        """取某局某一方的会话历史; 模型换了就重开一份。

        压缩阈值每次取用时按设置页当前值刷新 (改设置无需重开对局)。
        """
        cache = self._conversation_cache.setdefault(gid, {})
        found = cache.get(color)
        if found is None or found.model != model:
            found = self.conversations.get(gid, color, model)
            cache[color] = found
        found.reset_tokens = self._context_settings()["match_context_reset_tokens"]
        return found

    def _save_conversations(self, gid, conversations):
        self.conversations.save(gid, conversations)

    def _conversation_stats(self, gid, meta):
        """面板展示用: 重启后也从磁盘读回, 否则会显示成 0 轮。"""
        models = meta.get("models") or {}
        rows = {}
        for color in COLORS:
            cached = self._conversation_cache.get(gid, {}).get(color)
            conv = cached
            if conv is None:
                model = (models.get(color) or meta.get("model_config") or {}).get("model")
                if not model:
                    continue
                conv = self._conversation(gid, color, model)
            if not conv.history and not conv.memory:
                continue
            rows[color] = {"turns": conv.turns(), "tokens": conv.tokens(),
                           "resets": conv.resets, "memory": conv.memory}
        return rows

    def _match_configs(self, meta):
        """每盘棋黑白各自的模型配置; 某一方没单独配时回退到本盘默认。"""
        stored = meta.get("models") or {}
        fallback = meta.get("model_config") or self.data["model_config"]
        return {color: self._config(stored.get(color) or fallback) for color in COLORS}

    def _match_state(self, gid):
        session, meta = self._match(gid)
        state = session.snapshot()
        if not state["game"]["ai_error"]:
            self.hub.request_ai_turn(session)
        with self.lock:
            run = self.matches_running.get(gid)
            activity = ({key: run.get(key) for key in ("status", "done", "limit", "message",
                                                        "reasoning", "color", "round", "streaming")}
                        if run else None)
        return {"state": board_view(state), "actors": meta["actors"], "title": session.title,
                "activity": activity, "ai_error": state["game"]["ai_error"],
                "nigiri": state["game"].get("nigiri"), "models": meta.get("models") or {},
                "conversations": self._conversation_stats(gid, meta),
                "ai_thinking": state["game"]["ai_thinking"], "id": gid,
                "model_config": meta.get("model_config") or self.data["model_config"]}

    def _create(self, body):
        actors = {color: body.get(color) for color in COLORS}
        if any(not isinstance(actor, str) or actor not in ACTORS for actor in actors.values()):
            raise GameError("请选择黑白棋手")
        if sum(actor == "katago" for actor in actors.values()) > 1:
            raise GameError("请选择一方使用 KataGo")
        # 黑白各自一套模型配置: 同一盘棋可以两边用不同模型/强度, 也可以两边都用同一个模型。
        raw_models = body.get("models")
        configs = {}
        for color in COLORS:
            if actors[color] != "model":
                configs[color] = None
                continue
            raw = raw_models.get(color) if isinstance(raw_models, dict) else None
            configs[color] = self._config(raw if isinstance(raw, dict) else body.get("model_config"))
            self._client(configs[color])
        names = {color: self._model_name(configs[color]["model"]) if configs[color] else ACTORS[actors[color]]
                 for color in COLORS}
        config = next((cfg for cfg in configs.values() if cfg), dict(self.data["model_config"]))
        engine_color = next((color for color, actor in actors.items() if actor == "katago"), None)
        assignment = body.get("color_assignment") or "fixed"
        if assignment not in ("fixed", "nigiri"):
            raise GameError("执子方式请选择指定黑白或猜先")
        guess = body.get("nigiri_guess") or "odd"
        if guess not in ("odd", "even"):
            raise GameError("猜先请选择猜单或猜双")
        # 猜先时由棋手 A 猜; 人机局固定让人类一方猜。
        if assignment == "nigiri" and engine_color:
            human_color = "w" if engine_color == "b" else "b"
            player_a, player_b = names[human_color], names[engine_color]
        elif assignment == "nigiri":
            player_a, player_b = names["b"], names["w"]
        else:
            player_a, player_b = "", ""
        size = integer(body, "size", 9, 9, 19)
        if size not in (9, 13, 19):
            raise GameError("棋盘尺寸请选择 9、13 或 19")
        title = body.get("title") or f"{names['b']} vs {names['w']}"
        if not isinstance(title, str) or len(title) > 80:
            raise GameError("对局名称限 80 字")
        session = self.hub.create_game(title=title, size=size, black=names["b"],
                                       white=names["w"], kind="katago" if engine_color else "llm",
                                       human_color="b" if engine_color == "w" else "w",
                                       ai_visits=integer(body, "visits", 100, 25, 400),
                                       color_assignment=assignment, nigiri_guess=guess,
                                       player_a=player_a, player_b=player_b)
        if session.nigiri:
            # 猜先会互换黑白, actors 与各自的模型配置都要跟着最终棋手名重新对齐
            summary = session.summary()
            by_name, by_config = {}, {}
            for color in COLORS:
                by_name.setdefault(names[color], actors[color])
                by_config.setdefault(names[color], configs[color])
            actors = {"b": by_name.get(summary["black"], actors["b"]),
                      "w": by_name.get(summary["white"], actors["w"])}
            configs = {"b": by_config.get(summary["black"], configs["b"]),
                       "w": by_config.get(summary["white"], configs["w"])}
        with self.lock:
            self.data["matches"][session.id] = {
                "actors": actors, "size": size, "model_config": config,
                "models": {color: cfg for color, cfg in configs.items() if cfg}}
            self._save()
        return self._match_state(session.id)

    def _token(self, session, color):
        if session.kind != "llm":
            return None
        credentials = self._read(session.tokens_path(), {})
        token = credentials.get("black" if color == "b" else "white")
        if not token:
            raise GameError("对局缺少棋手凭证，请在棋局大厅检查")
        return token

    def _harness(self, gid, origin):
        session, meta = self._match(gid)
        result = {}
        for color, actor in meta["actors"].items():
            if actor != "harness":
                continue
            token = self._token(session, color)
            common = f"python board.py --server {origin} --game {gid}"
            move = f"move D4 --color {color}" + (f" --token {token}" if token else "")
            result[color] = {
                "observe": f"{common} observe",
                "wait": f"{common} wait --turn {color} --timeout 60",
                "move": f"{common} {move} --if-version VERSION",
            }
        return result

    def _control(self, gid, body, origin):
        session, meta = self._match(gid)
        action = body.get("action")
        if action not in ("run", "pause"):
            raise GameError("请选择运行或暂停")
        with self.lock:
            active = self.matches_running.get(gid)
            if action == "pause":
                if active and active["status"] == "running":
                    active["stop"].set()
                    active["message"] = "正在暂停，等待当前请求结束"
                return {"ok": True}
            if active and active["status"] == "running":
                raise GameError("本盘已有进行中的自动落子任务")
            if "model" not in meta["actors"].values():
                raise GameError("本盘没有 API 模型棋手")
            configs = self._match_configs(meta)
            clients = {color: self._client(configs[color]) for color in COLORS
                       if meta["actors"][color] == "model"}
            limit = integer(body, "limit", 1, 1, 200)   # 单次最多 200 手; 中途可随时暂停
            active = {"status": "running", "done": 0, "limit": limit, "message": "",
                      "reasoning": "", "stop": threading.Event()}
            conversations = {color: self._conversation(gid, color, configs[color]["model"])
                             for color in clients}
            sinks = {color: (None if configs[color].get("effort") == "none"
                             else self._reasoning_sink(active, conversations[color])) for color in clients}
            self.matches_running[gid] = active
        threading.Thread(target=self._run_match,
                         args=(session, meta, origin, clients, sinks, conversations, active),
                         daemon=True).start()
        return {"ok": True}

    def _run_match(self, session, meta, origin, clients, sinks, conversations, active):
        api = OnlineApi(origin, session.id)
        status, message = "complete", "已完成本轮自动落子"
        waiting_since = time.monotonic()
        try:
            while active["done"] < active["limit"] and not active["stop"].is_set():
                state = session.snapshot()
                if state["game_over"]:
                    message = "对局已结束"
                    break
                color = state["turn"]
                actor = meta["actors"][color]
                if actor != "model" or not state["can_play"]:
                    if state["game"]["ai_error"]:
                        raise GameError(state["game"]["ai_error"])
                    if actor != "katago" and state["can_play"]:
                        status, message = "waiting", f"等待{ACTORS[actor]}落子"
                        break
                    if time.monotonic() - waiting_since > 90:
                        raise GameError("等待 KataGo 或裁判超时，可以重试本轮")
                    self.hub.request_ai_turn(session)
                    active["stop"].wait(0.5)
                    continue
                # 棋盘的 turn 在提交后会立即翻转，流必须绑定到发起请求时的棋手。
                with self.lock:
                    active.update(reasoning="", color=color, round=conversations[color].turns() + 1,
                                  streaming=sinks.get(color) is not None)
                play_turn(api, clients[color], color, self._token(session, color), state,
                          on_reasoning=sinks.get(color),
                          conversation=conversations.get(color),
                          turn_max_tokens=self._context_settings()[
                              "match_turn_max_tokens"])
                self._save_conversations(session.id, conversations)
                with self.lock:
                    active["streaming"] = False
                    active["done"] += 1
                waiting_since = time.monotonic()
            if active["stop"].is_set():
                status, message = "paused", "自动落子已暂停"
        except (HTTPError, GameError) as exc:
            status, message = "error", self._error(exc)
        except Exception:
            status, message = "error", "自动落子中断，请检查服务连接后重试"
        with self.lock:
            active.update(status=status, message=message, streaming=False)

    def _reasoning_sink(self, active, conversation=None):
        """把模型思考流写进自动落子状态, 界面轮询时能边下边看。

        保留上限取设置页当前值 (建 sink 的这轮自动落子内固定), 只截展示。
        """
        active["reasoning"] = ""
        cap = self._context_settings()["match_reasoning_max_chars"]

        def push(chunk):
            with self.lock:
                if conversation and active.get("round") != conversation.turns() + 1:
                    # 同一手的纠正请求会新记一轮，不能混入上次被拒的答复。
                    active.update(round=conversation.turns() + 1, reasoning="")
                current = active.get("reasoning") or ""
                # 重试同一手时会重复推「未返回推理过程」之类的占位提示, 只追加一次。
                if chunk and current.endswith(chunk) and chunk.startswith("（"):
                    return
                active["reasoning"] = (current + chunk)[-cap:]

        return push

    @staticmethod
    def _error(exc):
        if isinstance(exc, HTTPError):
            with exc:
                try:
                    return json.load(exc).get("error") or f"棋局接口返回 HTTP {exc.code}"
                except (ValueError, OSError, AttributeError):
                    return f"棋局接口返回 HTTP {exc.code}"
        return str(exc)

    def _play(self, gid, body, origin):
        session, meta = self._match(gid)
        state = session.snapshot()
        color = state["turn"]
        if meta["actors"][color] != "human":
            raise GameError("当前由另一位棋手落子")
        if type(body.get("version")) is not int or state["version"] != body["version"]:
            raise GameError("盘面已更新，请重新落子")
        try:
            OnlineApi(origin, gid).play(body.get("coord"), color=color,
                                        token=self._token(session, color), if_version=state["version"])
        except HTTPError as exc:
            raise GameError(self._error(exc)) from exc
        return self._match_state(gid)

    # ------------------------------------------------ 对局管理
    def _games(self, live=False):
        listing = self.hub.games_list()["games"]
        with self.lock:
            actors = {gid: meta.get("actors") for gid, meta in self.data["matches"].items()}
        # 只保留工作台创建的对局; 大厅/赛事创建的旧对局不再进入工作台。
        rows = [{**row, "actors": actors[row["id"]]} for row in listing if row["id"] in actors]
        if live:
            for summary in rows:
                if not summary["game_over"]:
                    self.hub.request_evaluation(self.hub.session(summary["id"]))
        return {"games": rows}

    def _resign(self, gid, body):
        session = self.hub.session(gid)
        color = str(body.get("color") or "").lower()
        if color not in COLORS:
            raise GameError("认输必须明确本方棋色 b / w")
        with session.cond:
            if session.check_external():
                session._bump()
            if session.closed or finished(session.game):
                raise GameError("本盘已结束")
            if body.get("if_version") is not None and int(body["if_version"]) != session.version:
                raise GameError("盘面版本已变化，请刷新后重新认输")
            deny = session.check_play_token({"color": color, "token": self._token(session, color)},
                                            require_turn=False)
            if deny:
                raise GameError(deny)
            result = "W+R" if color == "b" else "B+R"
            session.mutate(lambda game: game.set_info(RE=result))
        self.hub.save_to_history(session.id, close=True)
        return {"result": result, "game": session.summary()}

    def _terminate(self, gid, body):
        """没有真人棋手的对局没有认输方, 收掉它只能记为中止 (SGF 的 Void)。"""
        session = self.hub.session(gid)
        with session.cond:
            if session.check_external():
                session._bump()
            if session.closed or finished(session.game):
                raise GameError("本盘已结束")
            if body.get("if_version") is not None and int(body["if_version"]) != session.version:
                raise GameError("盘面版本已变化，请刷新后重新终止")
            session.mutate(lambda game: game.set_info(RE="Void"))
        with self.lock:
            active = self.matches_running.get(gid)
            if active and active["status"] == "running":
                active["stop"].set()
        self.hub.save_to_history(session.id, close=True)
        return {"result": "Void", "game": session.summary()}

    def _score(self, gid, body):
        session = self.hub.session(gid)
        state = session.view("end")
        info = state.get("game_info") or {}
        komi = normalize_komi_value(info.get("KM"))
        if komi is None:
            komi = 7.5
        rules = info.get("RU") or ""
        dead = body.get("dead")
        if dead is not None and (not isinstance(dead, list) or len(dead) > 400):
            raise GameError("死子列表格式无效")
        ownership = None
        engine = {"used": False, "error": None}
        if dead is not None:
            # 手工改死子时沿用上一次的归属判断, 避免重复调用引擎。
            carried = body.get("ownership")
            if isinstance(carried, list) and len(carried) == state["size"] ** 2:
                ownership = carried
        if dead is None:
            # 第一次打开点目面板: 让 KataGo 给一份形势与死子建议。
            analysis = session.analyze(visits=integer(body, "visits", 200, 25, 1000),
                                       view="end", ownership=True)
            if analysis.get("ok"):
                ownership = analysis.get("ownership")
                engine = {"used": True, "error": None, "visits": analysis.get("visits"),
                          "winrate": analysis["root"]["winrate"],
                          "score_lead": analysis["root"]["score_lead"],
                          "turn": analysis.get("turn")}
            else:
                engine = {"used": False, "error": analysis.get("error")}
        try:
            if dead is None:
                dead = dead_from_ownership(state["board"], ownership or [])
            result = count(state["board"], komi=komi, rules=rules, dead=dead,
                           captures=state["captures"])
        except ValueError as exc:
            raise GameError(str(exc)) from exc
        verdict = self._endgame_verdict(state, ownership, result, dead)
        return {**result, "size": state["size"], "board": state["board"], "captures": state["captures"],
                "rules_name": rules, "ownership": ownership, "engine": engine,
                "game_over": state["game_over"], "move_number": state["move_number"],
                "verdict": verdict}

    @staticmethod
    def _endgame_verdict(state, ownership, counted, dead):
        """能不能现在终局: 只给判断和建议, 结不结束由棋手点确认。

        判定顺序: 已终局 > 无引擎(未知) > 有归属未定点(未收敛) > 只剩单官 > 可终局。
        """
        dame = counted.get("dame") or 0
        base = {"contested": [], "stones": 0, "dame": dame, "dead": len(dead or [])}
        if state["game_over"]:
            recorded = (state.get("game_info") or {}).get("RE") or ""
            # 棋谱里的结果可能只写了 B+/W+ 这种残值, 那就用点目算出来的完整结果。
            result = recorded if RESULT_PATTERN.fullmatch(recorded) else (counted.get("result") or recorded)
            # Void 是"中止", 直接摆给人看太生硬, 换成中文。
            label = "中止" if str(result).lower() == "void" else result
            return {**base, "status": "finished",
                    "text": "对局已结束" + ("（" + label + "）" if label else "") + "，下面是最终点目。"}
        if not ownership:
            return {**base, "status": "unknown",
                    "text": "KataGo 没给出形势判断，无法判断是否终局；可以按当前点目结果直接结束。"}
        empty_points, stone_points = ownership_uncertain(state["board"], ownership)
        size = state["size"]
        coords = [vertex_to_human(point, size) for point in empty_points]
        if coords or stone_points:
            parts = []
            if coords:
                parts.append(f"{len(coords)} 个空点归属未定")
            if stone_points:
                parts.append(f"{len(stone_points)} 颗子死活未定")
            return {**base, "status": "open", "contested": coords[:24], "stones": len(stone_points),
                    "text": "、".join(parts) + "，现在结束会算错，建议继续下。"}
        if dame:
            return {**base, "status": "nearly",
                    "text": f"地盘已定，只剩 {dame} 个单官没填；收完即可终局。"}
        return {**base, "status": "settled", "text": "地盘已收完，没有争议点，可以终局。"}

    def _result(self, gid, body):
        session = self.hub.session(gid)
        result = str(body.get("result") or "").strip()
        if not RESULT_PATTERN.fullmatch(result):
            raise GameError("结果须形如 B+3.5 / W+R / 0 / Void")
        with session.cond:
            if session.check_external():
                session._bump()
            session.mutate(lambda game: game.set_info(RE=result))
        self.hub.save_to_history(session.id, close=True)
        return {"result": result, "game": session.summary()}

    def _rename(self, gid, body):
        title = body.get("title")
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 80:
            raise GameError("对局名称限 80 字")
        return {"game": self.hub.rename(gid, title).summary()}

    def _remove(self, gid):
        session = self.hub.remove(gid)
        self.conversations.drop(gid)
        self._conversation_cache.pop(gid, None)
        with self.lock:
            # 工作台的棋手记录跟着删, 否则会留下指向已删对局的空记录
            self.data["matches"].pop(str(gid), None)
            self._save()
        return {"removed": session.id}

    # ------------------------------------------------ 我的棋谱
    def _records_analyze(self, body):
        if not self._engine_ready():
            raise GameError("KataGo 未启用，无法复盘")
        thresholds = body.get("thresholds")
        if thresholds is not None and not isinstance(thresholds, dict):
            raise GameError("评级参数格式无效")
        try:
            normalize_thresholds(thresholds)
        except (TypeError, ValueError) as exc:
            raise GameError(str(exc)) from exc
        visits = integer(body, "visits", 200, 25, 1000)
        listing = self.records.list({"scope": "all"})["records"]
        ids = body.get("ids")
        if ids is None:
            targets = [row["id"] for row in listing if not row["analyzed"]]
        else:
            if (not isinstance(ids, list) or not 1 <= len(ids) <= 200
                    or not all(isinstance(rid, str) for rid in ids)):
                raise GameError("请选择要复盘的棋谱")
            known = {row["id"] for row in listing}
            missing = [rid for rid in ids if rid not in known]
            if missing:
                raise GameError("找不到棋谱: " + "、".join(missing[:3]))
            targets = list(dict.fromkeys(ids))
        if not targets:
            raise GameError("没有需要复盘的棋谱")
        with self.lock:
            if any(job["status"] == "running" for job in self.review_jobs.values()):
                raise GameError("已有复盘任务在运行")
            jid = secrets.token_hex(8)
            self.review_jobs[jid] = {"status": "running", "total": len(targets), "done": 0,
                                     "current": "", "turns_done": 0, "turns_total": 0,
                                     "ids": targets, "results": {}, "visits": visits, "error": ""}
        threading.Thread(target=self._run_review, args=(jid, targets, visits, thresholds),
                         daemon=True).start()
        return {"job": jid, "total": len(targets), "ids": targets}

    def _run_review(self, jid, targets, visits, thresholds):
        for rid in targets:
            with self.lock:
                self.review_jobs[jid].update(current=rid, turns_done=0, turns_total=0)

            def progress(done, total):
                with self.lock:
                    self.review_jobs[jid].update(turns_done=done, turns_total=total)

            try:
                result = self.records.analyze(rid, self.hub.engine, visits=visits,
                                              thresholds=thresholds, progress=progress)
                entry = {"ok": bool(result.get("ok")), "error": result.get("error") or ""}
                if result.get("partial"):
                    entry["partial"] = result["partial"]
            except GameError as exc:
                entry = {"ok": False, "error": str(exc)}
            except Exception:  # noqa: BLE001 - 单盘失败不应中断整批
                entry = {"ok": False, "error": "复盘中断，请检查服务后重试"}
            with self.lock:
                self.review_jobs[jid]["results"][rid] = entry
                self.review_jobs[jid]["done"] += 1
        with self.lock:
            job = self.review_jobs[jid]
            failed = [f"{rid}: {row['error']}" for rid, row in job["results"].items() if not row["ok"]]
            job.update(status="complete", current="", error="；".join(failed[:3]))

    def _question(self, filters):
        pid = filters.get("id")
        if not pid:
            rows = self._rows(filters)
            if not rows:
                raise GameError("当前筛选没有习题")
            alternatives = [row for row in rows if row["id"] != filters.get("exclude")]
            pid = random.choice(alternatives or rows)["id"]
        row, problem = self._problem(pid)
        game = Game.from_sgf(problem["sgf"])
        game.goto_end()
        return {"id": row["id"], "rank": row["rank"], "topic": row["topic"],
                "question": problem["question"], "state": board_view(game.state_dict())}

    # ------------------------------------------------ 题库 (供教练工具调用, §6.2 find_materials)
    @staticmethod
    def _sgf_stone_count(sgf):
        """题面初始摆子数: AB/AW 的值个数 (多值写法 AB[aa][ab] 与重复写法都计)。"""
        total = 0
        for match in re.finditer(r"(?:AB|AW)((?:\[[a-s][a-s]\])+)", sgf or ""):
            total += match.group(1).count("[")
        return total

    def _load_bank_index(self):
        """增量索引懒加载: {problem_id: {stones, size, stat, parser}} (C2)。"""
        if self._bank_index is None:
            try:
                data = json.loads(self._bank_index_path.read_text(encoding="utf-8"))
            except Exception:                    # noqa: BLE001 - 索引坏了重建即可
                data = {}
            self._bank_index = data if isinstance(data, dict) else {}
        return self._bank_index

    def _flush_bank_index(self):
        if not self._bank_index_dirty:
            return
        try:
            self._bank_index_path.parent.mkdir(parents=True, exist_ok=True)
            self._bank_index_path.write_text(
                json.dumps(self._bank_index or {}, ensure_ascii=False),
                encoding="utf-8")
            self._bank_index_dirty = False
        except Exception:                        # noqa: BLE001 - 缓存写失败不挡查询
            pass

    @staticmethod
    def _rank_strength_key(rank):
        """难度排序键: 弱者在前 (starter 最先, 18k→1k→0.5d→8d), 未知等级最后。"""
        text = str(rank or "").strip().lower()
        if text == "starter":
            return (0, 0.0)
        kyu = re.fullmatch(r"(\d+)k", text)
        if kyu:
            return (1, -float(kyu.group(1)))
        dan = re.fullmatch(r"(\d+(?:\.\d+)?)d", text)
        if dan:
            return (2, float(dan.group(1)))
        return (3, 0.0)

    def _bank_meta(self, row):
        """候选过滤用的 (子数, 路数): 行内缓存优先, 再查跨进程增量索引
        (按文件 stat+解析器版本校验, 未变不重读题面); 读不到记 None。"""
        cached = row.get("_bank_meta")
        if cached is not None:
            return cached
        file_path = row.get("file")
        stat_signature = None
        if file_path is not None:
            try:
                stat = Path(file_path).stat()
                stat_signature = [stat.st_mtime_ns, stat.st_size]
            except OSError:
                stat_signature = None
            if stat_signature is not None:
                entry = self._load_bank_index().get(str(row.get("id")))
                if entry and entry.get("stat") == stat_signature \
                        and entry.get("parser") == _POSITION_PARSER_VERSION:
                    cached = {"stones": entry.get("stones"), "size": entry.get("size")}
                    try:
                        row["_bank_meta"] = cached
                    except Exception:            # noqa: BLE001
                        pass
                    return cached
        try:
            sgf = self._load_problem(row).get("sgf") or ""
        except Exception:                        # noqa: BLE001 - 坏题单不进过滤池
            cached = {"stones": None, "size": None}
        else:
            size_match = re.search(r"SZ\[(\d+)\]", sgf)
            cached = {"stones": self._sgf_stone_count(sgf),
                      "size": int(size_match.group(1)) if size_match else None}
        if file_path is not None and stat_signature is not None:
            self._load_bank_index()[str(row.get("id"))] = {
                **cached, "stat": stat_signature, "parser": _POSITION_PARSER_VERSION}
            self._bank_index_dirty = True
        try:
            row["_bank_meta"] = cached
        except Exception:                        # noqa: BLE001
            pass
        return cached

    def bank_sample(self, topic=None, rank=None, count=3, exclude_ids=None,
                    exclude_seen=False, max_stones=None, max_size=None,
                    allowed_ranks=None, deterministic=False):
        """按主题/难度抽题 (学生可见题面, 不含答案), 供教练在教学中调用题库题目。

        max_stones/max_size/allowed_ranks 是作者选材的硬过滤 (难度带与子数
        上限), 缺省 None 时行为与旧版一致; 过滤在抽样前做, 读不到题面的行
        不进过滤池。deterministic=True (作者检索) 时按子数/路数/难度/题号
        稳定排序取前 count 道, 同索引同条件下结果可复现; 学生抽题保持随机。
        """
        seen_ids = set()
        with self.lock:
            seen_ids = {row["id"] for row in self.data["attempts"] if row.get("id")}
        rows = self._rows({"topic": topic, "rank": rank})
        if allowed_ranks:
            allowed = {str(item) for item in allowed_ranks}
            rows = [row for row in rows if str(row.get("rank")) in allowed]
        if max_stones is not None or max_size is not None:
            def _within(row):
                meta = self._bank_meta(row)
                if max_stones is not None and (meta["stones"] is None
                                                or meta["stones"] > int(max_stones)):
                    return False
                if max_size is not None and meta["size"] is not None \
                        and meta["size"] > int(max_size):
                    return False
                return True
            rows = [row for row in rows if _within(row)]
        excluded = {str(item) for item in (exclude_ids or [])}
        rows = [row for row in rows if row["id"] not in excluded]
        if exclude_seen and rows:
            unseen = [row for row in rows if row["id"] not in seen_ids]
            if unseen:
                rows = unseen
        if not rows:
            self._flush_bank_index()
            return []
        if deterministic:
            def _sort_key(row):
                meta = self._bank_meta(row)
                return (meta["stones"] if meta["stones"] is not None else 9999,
                        meta["size"] if meta["size"] is not None else 999,
                        self._rank_strength_key(row.get("rank")),
                        str(row.get("id") or ""))
            rows.sort(key=_sort_key)
            picked = rows[:min(int(count or 3), len(rows))]
        else:
            picked = random.sample(rows, min(int(count or 3), len(rows)))
        self._flush_bank_index()
        return [self._bank_view(row, seen=row["id"] in seen_ids) for row in picked]

    def bank_get(self, pid, reveal=False):
        """取一道题的完整题面; reveal=True 才附答案 (调用方负责披露级别)。"""
        row, problem = self._problem(pid)
        with self.lock:
            seen = any(item.get("id") == row["id"] for item in self.data["attempts"])
        return self._bank_view(row, problem=problem, reveal=reveal, seen=seen)

    def _bank_view(self, row, problem=None, reveal=False, seen=False):
        problem = problem or self._load_problem(row)
        # 统一题面 (B1): 只认根节点布置, 与采用/播放/判分的初始局面一致;
        # 无法确定的旧题单回落到终局局面, 避免学生抽题整段报错。
        try:
            position = extract_position(problem["sgf"], row["id"])
            size, turn = position["size"], position["turn"]
            stone_count = position["stone_count"]
        except GameError:
            game = Game.from_sgf(problem["sgf"])
            game.goto_end()
            state = game.state_dict()
            size, turn = state["size"], state["turn"]
            stone_count = self._sgf_stone_count(problem["sgf"])
        view = {"id": row["id"], "topic": row["topic"], "rank": row["rank"],
                "question": problem.get("question") or "", "sgf": problem["sgf"],
                "size": size, "stone_count": stone_count,
                "turn": turn,
                "seen_before": bool(seen)}
        if reveal:
            view["answers"] = list(problem.get("answers") or [])
            if problem.get("solution_sgf"):
                view["solution_sgf"] = problem["solution_sgf"]
        return view

    def _solution(self, problem, node=None):
        text = problem.get("solution_sgf")
        game = Game.from_sgf(problem["sgf"])
        game.goto_end()
        start = game.current
        if not text:
            for answer in problem["answers"]:
                game.play(answer)
                game.current.props["TE"] = ["1"]
                game.goto(start.id)
        else:
            setup_depth = len(start.path()) - 1
            game = Game.from_sgf(text)
            for _ in range(setup_depth):
                game.goto_first_child()
            start = game.current
        if node is not None:
            game.goto(node)
            if start not in game.current.path():
                raise GameError("只能查看从题面开始的解答变化")
        state = game.state_dict()
        children = [{**move, "mark": ("correct" if child.get("TE") else
                                     "wrong" if child.get("BM") else "")}
                    for move in state["children"] for child in game.current.children
                    if child.id == move["id"]]
        return {"state": board_view(state), "branches": children,
                "parent": game.current.parent.id if game.current is not start else None}

    def _answer(self, body):
        row, problem = self._problem(body.get("id"))
        report = GoBench.from_problems(row["rank"], [problem]).score({row["id"]: body.get("move")})
        result = report["results"][0]
        if result["status"] in ("correct", "wrong"):
            with self.lock:
                self.data["attempts"].append({**result, "rank": row["rank"],
                                              "created": self._timestamp()})
                self._save()
        else:
            return {"result": {**result, "answers": []}}
        return {"result": result, "solution": self._solution(problem)}

    @staticmethod
    def _timestamp():
        return datetime.now().astimezone().isoformat(timespec="seconds")

    def _new_benchmark(self, body):
        if "definition" in body:
            item = self.library.validate(body["definition"])
        else:
            ids = body.get("ids")
            if ids is None:
                problems = self._sample(body, integer(body, "count", 6, 1, 500))
            else:
                if not isinstance(ids, list) or not all(isinstance(pid, str) for pid in ids):
                    raise GameError("请选择题目")
                categories = body.get("categories") or {}
                if not isinstance(categories, dict):
                    raise GameError("分类须为题目 ID 到分类名的对象")
                problems = []
                for pid in ids:
                    row, problem = self._problem(pid)
                    problems.append({**problem, "rank": row["rank"],
                                     "category": categories.get(pid) or problem.get("topic")})
            item = definition(body.get("name"), problems, body.get("description", ""))
        with self.lock:
            return self.library.save(item)

    def _bench_definition(self, body):
        if body.get("benchmark"):
            return self.library.get(body["benchmark"])
        if body.get("report"):
            with self.lock:
                previous = next((r for r in self.data["reports"] if r["id"] == body["report"]), None)
            if previous is None:
                raise GameError("找不到要重测的报告")
            if previous.get("benchmark"):
                return self.library.get(previous["benchmark"]["id"])
            problems = [self._problem(row["id"])[1] for row in previous["results"]]
            item = definition("历史报告固定题组", problems)
        elif "count" in body:
            # Older API callers can freeze a sample once. Subsequent runs use its ID.
            item = definition("已保存抽样基准", self._sample(body, integer(body, "count", 3, 1, 500)))
        else:
            return self.library.get(self.library.list()[0]["id"])
        with self.lock:
            self.library.save(item)
        return item

    def _bench(self, body):
        item = self._bench_definition(body)
        bench = GoBench.from_problems(item["id"], item["problems"])
        count = len(item["problems"])
        config = dict(body.get("model_config") or self.data["model_config"])
        if body.get("mode") == "export":
            entry = next((row for row in self._models() if row["id"] == config.get("model")), None)
            export_effort = config.get("effort") or \
                (highest_effort(entry["efforts"]) if entry else "max")
            return {"dataset": bench.id, "benchmark": summary(item), "protocol": PROTOCOL,
                    "model_config": config, "system_prompt": BENCH_PROMPT,
                    "questions": [model_question(q) for q in bench.questions()],
                    "answer_format": {"benchmark": item["id"], "model": "your-model",
                                      "effort": export_effort, "answers": {"problem-id": "D4"}}}
        # 多模型并行: model_configs 列表里每个配置各起一个后台任务同时测评,
        # 各自独立成报告进排行榜。未传该字段时沿用单个 model_config 的旧
        # 行为 (含 thinking 简写), 返回结构不变。
        plural = body.get("model_configs") is not None
        if plural:
            raw_configs = body["model_configs"]
            if not isinstance(raw_configs, list) or not 1 <= len(raw_configs) <= BENCH_MAX_PARALLEL:
                raise GameError(f"并行测评一次请选择 1 到 {BENCH_MAX_PARALLEL} 个模型")
            configs = []
            seen = set()
            for raw in raw_configs:
                validated = self._config(raw)
                key = (validated["model"], validated["effort"])
                if key in seen:
                    continue
                seen.add(key)
                configs.append(validated)
        else:
            if "thinking" in body and "model_config" not in body:
                if body["thinking"]:
                    # 只说开思考不带强度时, 用该模型支持的最高强度 (随后 _config 复验)。
                    entry = next((row for row in self._models() if row["id"] == config.get("model")), None)
                    config["effort"] = highest_effort(entry["efforts"]) if entry else "max"
                else:
                    config["effort"] = "none"
            configs = [self._config(config)]
        # 客户端全部先建好 (任一配置无效/缺 key 时在此报错, 不产生半截任务);
        # 每个模型独立 client, 并行互不共享用量计数。
        clients = [(cfg, self._client(cfg)) for cfg in configs]
        with self.lock:
            running = sum(1 for job in self.jobs.values() if job["status"] == "running")
            if running + len(clients) > BENCH_MAX_PARALLEL:
                raise GameError(f"已有 {running} 个模型在测评, 并行上限 {BENCH_MAX_PARALLEL} 个, "
                                "请等已有测评完成后再启动")
            jobs = []
            for cfg, _client in clients:
                jid = secrets.token_hex(8)
                self.jobs[jid] = {"status": "running", "total": count, "done": 0,
                                  "thinking": cfg["effort"] != "none",
                                  "benchmark": summary(item), "model_config": cfg}
                jobs.append(jid)
        for jid, (cfg, client) in zip(jobs, clients):
            threading.Thread(target=self._run_bench,
                             args=(jid, bench, client, cfg["effort"] != "none", item, cfg),
                             daemon=True).start()
        if plural:
            return {"jobs": jobs, "benchmark": summary(item), "model_configs": configs}
        return {"job": jobs[0], "benchmark": summary(item)}

    def _run_bench(self, jid, bench, client, thinking, item, config):
        def update(done):
            with self.lock:
                self.jobs[jid]["done"] = done

        def thought_stream(question, chunk):
            with self.lock:
                job = self.jobs[jid]
                current = job.get("current", {})
                if not chunk or current.get("id") != question["id"]:
                    current = {"id": question["id"], "question": question["question"],
                               "number": job["done"] + 1, "reasoning": ""}
                job["current"] = {**current, "reasoning": current["reasoning"] + chunk}

        try:
            report = bench.run(client, progress=update, thought_stream=thought_stream if thinking else None,
                               allow_followup=False, max_tokens=PROTOCOL["max_output_tokens"])
            report["model"] = config["model"]
            report["model_config"] = config
            self._attach_benchmark(report, item)
            self._store_report(report, jid, client.usage())
        except GameError as exc:
            with self.lock:
                self.jobs[jid].update(status="error", error=str(exc))
        except Exception:
            with self.lock:
                self.jobs[jid].update(status="error", error="测评中断，请检查服务后重试")

    @staticmethod
    def _attach_benchmark(report, item):
        report["benchmark"] = summary(item)
        for row, problem in zip(report["results"], item["problems"]):
            game = Game.from_sgf(problem["sgf"])
            game.goto_end()
            row.update(position=board_view(game.state_dict()), rank=problem.get("rank", ""),
                       category=problem.get("category") or problem.get("topic", ""))

    def _report_rows(self, report):
        rows = []
        for row in report["results"]:
            if row.get("position") and row.get("reason"):
                rows.append(row)
                continue
            detail = dict(row)
            try:
                problem_row, problem = self._problem(row["id"])
                game = Game.from_sgf(problem["sgf"])
                game.goto_end()
                detail.update(rank=problem_row["rank"], position=board_view(game.state_dict()),
                              category=row.get("category") or problem.get("category") or problem.get("topic", ""))
                if not row.get("reason") and row.get("move"):
                    grade = grade_move(problem, row["answers"], row["move"])
                    if grade["status"] == row["status"]:
                        detail["reason"] = grade["reason"]
            except (OSError, ValueError):
                pass
            if not detail.get("reason"):
                detail["reason"] = ("此题未提交答案。" if row["status"] == "unanswered" else
                                    "旧报告缺少原始作答或题面，无法核对原因。")
            rows.append(detail)
        return {**report, "results": rows}

    def _store_report(self, report, jid, usage=None):
        result = {**self._report_rows(report), "id": jid, "created": self._timestamp(), "usage": usage}
        with self.lock:
            self.data["reports"].append(result)
            self._save()
            if jid in self.jobs:
                self.jobs[jid].update(status="complete")
                self.jobs[jid].pop("current", None)
        return result

    def _delete_report(self, body):
        rid = str(body.get("id") or "")
        with self.lock:
            kept = [row for row in self.data["reports"] if row["id"] != rid]
            if len(kept) == len(self.data["reports"]):
                raise GameError("未找到该测评结果")
            self.data["reports"] = kept
            self.jobs.pop(rid, None)
            self._save()
        return self._overview()

    def _grade(self, body):
        if body.get("benchmark"):
            item = self.library.get(body["benchmark"])
            model = body.get("model", "Harness")
            effort = body.get("effort", "unspecified")
            if effort is None:
                effort = "unspecified"
            if isinstance(effort, str):
                # 外部答卷常手写成 "Max"/"HIGH" 这类界面标签, 入库前统一成规范小写值,
                # 否则同一强度的报告会在排行榜按大小写分成两组。
                effort = effort.strip().lower()
                effort = {"": "unspecified", "extra-high": "xhigh", "extra_high": "xhigh",
                          "x-high": "xhigh", "maximum": "max"}.get(effort, effort)
            if not isinstance(model, str) or not 1 <= len(model) <= 120 or effort not in (
                    "none", "minimal", "low", "medium", "high", "xhigh", "max", "unspecified"):
                raise GameError("请填写 Harness 模型名称和有效思考强度")
            report = GoBench.from_problems(item["id"], item["problems"]).score(body.get("answers"), model=model)
            report["model_config"] = {"model": model, "effort": effort, "transport": "harness"}
            self._attach_benchmark(report, item)
            return self._store_report(report, secrets.token_hex(8))
        ids = body.get("ids")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 20 or not all(isinstance(pid, str) for pid in ids):
            raise GameError("请先生成题卷，并提供包含答案的 JSON 对象")
        bench = GoBench.from_problems("studio-sample", [self._problem(pid)[1] for pid in ids])
        report = bench.score(body.get("answers"), model="Harness")
        return self._store_report(report, secrets.token_hex(8))

    def _record_game_at(self, rid, node="end"):
        """取一盘棋谱棋局并定位到节点 (临时对象, 修改不会写回棋谱)。"""
        game = self.records.game(rid)
        if node in ("", "end", None):
            game.goto_end()
        else:
            try:
                game.goto(int(node))
            except (TypeError, ValueError):
                raise GameError("无效的棋谱节点") from None
        return game

    def _record_position(self, rid, node="end"):
        """棋谱详情里的棋盘: 按节点返回当时局面, 供逐手评级表联动。"""
        return board_view(self._record_game_at(rid, node).state_dict())

    def _record_analysis(self, rid, node="end", visits=None):
        """按节点现场分析一个局面, 返回候选与变化图 (棋谱详情右侧的推荐选点表)。"""
        if not self._engine_ready():
            raise GameError("KataGo 未启用，无法分析局面")
        game = self._record_game_at(rid, node)
        state = game.state_dict()
        try:
            limit = max(25, min(1000, int(visits)))
        except (TypeError, ValueError):
            limit = 200
        analysis = self.hub.engine.analyze(**query_from_game(game, visits=limit))
        if not analysis.get("ok"):
            raise GameError(analysis.get("error") or "分析失败")
        color = state["turn"]
        root = analysis.get("root") or {}
        return {"node": state["current_node_id"], "turn": color,
                "candidates": _candidates({"moves": analysis.get("moves") or []}, color)[:8],
                "root": {"winrate": root.get("winrate"), "score_lead": root.get("score_lead"),
                         "visits": root.get("visits")},
                "visits": analysis.get("visits") or limit}

    def _record_trial(self, body):
        """棋谱页试下/形势判断: 从节点起落一串试着, 返回新局面、候选与可选形势图。

        每手都用 Game.play 验证 (占位/自杀/劫争等非法着法会被拒), 棋局是临时
        解析的副本, 试下不会写回棋谱。ownership=True 时一并返回归属图与根目差。"""
        if not self._engine_ready():
            raise GameError("KataGo 未启用，无法分析局面")
        moves_in = body.get("moves") or []
        if not isinstance(moves_in, list) or len(moves_in) > 40:
            raise GameError("试下手数无效")
        game = self._record_game_at(body.get("id"), body.get("node", "end"))
        applied = []
        for raw in moves_in:
            coord = str(raw).strip()
            if re.fullmatch(r"[A-Za-z][A-Za-z]", coord):
                coord = coord.lower()   # SGF 式两字母坐标 (ee) 也受理
            try:
                result = game.play(coord)
            except GameError as exc:
                raise GameError(f"试下 {coord} 不合法：{exc}") from None
            applied.append(result["coord"])
        try:
            limit = max(25, min(1000, int(body.get("visits"))))
        except (TypeError, ValueError):
            limit = 100
        want_ownership = body.get("ownership") is True
        analysis = self.hub.engine.analyze(
            **query_from_game(game, visits=limit, ownership=want_ownership))
        if not analysis.get("ok"):
            raise GameError(analysis.get("error") or "分析失败")
        state = game.state_dict()
        color = state["turn"]
        root = analysis.get("root") or {}
        result = {"state": board_view(state), "moves": applied, "turn": color,
                  "candidates": _candidates({"moves": analysis.get("moves") or []}, color)[:8],
                  "root": {"winrate": root.get("winrate"), "score_lead": root.get("score_lead"),
                           "visits": root.get("visits")},
                  "visits": analysis.get("visits") or limit}
        if want_ownership:
            result["ownership"] = analysis.get("ownership")
        return result

    def _commentary_for_state(self, state, evaluation=None, client=None):
        """局面解说的共用核心: 同一套上下文与回包结构。

        各界面的适配器只负责把自己的局面前端 (state) 与可选的引擎分析取出来,
        解说本身与界面无关; client 可由适配器预先创建 (如对局页先确认模型可用)。
        """
        prompt, evidence = commentary_messages(state, evaluation)
        answer = (client or self._client()).ask(prompt, 320)
        validate_text_result(answer, "comment")
        return {"commentary": answer["commentary"], "facts": commentary_facts(evidence),
                "model_config": self._config(),
                "state": board_view(state), "evidence": evidence}

    def _record_comment(self, body):
        """棋谱详情页的局面解说: 局面从棋谱按节点取, 其余走共用核心。

        node 是棋谱节点的 node id (前端传当前局面的 current_node_id, 缺省末手);
        engine=True 时先用 KataGo 现场分析该局面 (100 visits)。
        棋谱是不可变文件且整盘只在本次请求内解析一份副本, 无需对局页的版本校验。
        """
        rid = str(body.get("id") or "")
        if not rid:
            raise GameError("请选择棋谱")
        node = body.get("node", "end")
        if node != "end" and type(node) is not int:
            raise GameError("请选择有效的解说手数")
        use_engine = body.get("engine") is True
        if use_engine and not self._engine_ready():
            raise GameError("KataGo 未启用，无法结合引擎解说；取消勾选可只按盘面解说")
        game = self._record_game_at(rid, node)
        state = game.state_dict()
        evaluation = self.hub.engine.analyze(**query_from_game(game, visits=100)) if use_engine else None
        return self._commentary_for_state(state, evaluation)

    def _coach(self, body):
        days = integer(body, "days", 3, 1, 7)
        with self.lock:
            attempts = self.data["attempts"][-120:]
        if not attempts:
            raise GameError("请先在习题练习中完成至少一道题")
        client = self._client()
        report = {"schema": REPORT_SCHEMA, "dataset": "习题练习", "model": None,
                  "results": attempts}
        record_stats = self.records.stats({}, worst=5)
        answer = client.ask(training_messages([report], days, record_stats=record_stats), 350 * days)
        validate_text_result(answer, "coach", days)
        plan = {"assessment": answer["assessment"], "plan": answer["plan"],
                "created": self._timestamp(), "sample": len(attempts)}
        with self.lock:
            self.data["plan"] = plan
            self._save()
        return plan

    def _match_actors(self, gid):
        """工作台记录里这盘棋的双方类型; 没有记录返回 None。"""
        with self.lock:
            meta = self.data["matches"].get(str(gid))
        return (meta or {}).get("actors") if isinstance(meta, dict) else None

    def _identity_names(self):
        """「我的棋手名」, 用于判断棋谱归属; 未设置时为空集合。"""
        with self.lock:
            raw = self.data.get("identity") or ""
        if isinstance(raw, list):
            raw = ",".join(str(item) for item in raw)
        return {part.strip().lower() for part in str(raw).replace("，", ",").replace("、", ",").split(",")
                if part.strip()}

    @staticmethod
    def _coach_context(session):
        messages = session.get("messages") or []
        summary = session.get("summary") or ""
        boundary = max(0, min(int(session.get("compacted") or 0), len(messages)))
        live = messages[boundary:]
        return {"tokens": tokens_of(live, summary),
                "prefix": prefix_tokens(live, summary),
                "window": WINDOW_TOKENS, "trigger": TRIGGER_TOKENS, "keep": KEEP_TOKENS,
                "turns": turns_of(live), "compactions": session.get("compactions") or 0,
                "compacted": boundary, "total": len(messages), "summary": summary}

    def _coach_workspace(self):
        """主教练工作区首页数据 (MC0/MC1): 继续学习的位置、进行中的任务、
        已发布课程与真实数据计数。只读聚合已有存储, 不新建平行状态;
        没有证据时如实返回空列表与 0 计数, 由前端提示从零开始。"""
        api = self.coach_api
        store = api.store
        try:
            courses = api.courses.list_courses()
        except Exception:                        # noqa: BLE001 - 列表失败不挡首页
            courses = []
        continue_items = []
        for course in courses:
            if course.get("learning_state") != "in_progress" or not course.get("enrollment_id"):
                continue
            enrollment_id = course["enrollment_id"]
            slide_id = ""
            slide_number = 0
            done = total = 0
            try:
                progress = api.learning.progress(enrollment_id)
                done, total = progress.get("done_slides", 0), progress.get("total_slides", 0)
                # 无保存的离开位置字段时只能定位到第一个未完成环节 (§3.4 口径)。
                for index, slide in enumerate(progress.get("slides") or []):
                    if not slide.get("done"):
                        slide_id, slide_number = slide["slide_id"], index + 1
                        break
            except Exception:                    # noqa: BLE001
                pass
            continue_items.append({
                "enrollment_id": enrollment_id,
                "course_id": course["course_id"],
                "course_version": course["version"],
                "title": course.get("title") or course["course_id"],
                "slide_id": slide_id, "slide_number": slide_number,
                "done_slides": done, "total_slides": total,
            })
        active_tasks = []
        seen = set()
        for status in ("running", "queued", "waiting_task", "waiting_user"):
            try:
                rows = store.agent_tasks(status=status, limit=20)
            except Exception:                    # noqa: BLE001
                rows = []
            for task in rows:
                if task["task_id"] in seen:
                    continue
                seen.add(task["task_id"])
                active_tasks.append({
                    "task_id": task["task_id"], "intent": task.get("intent"),
                    "status": task.get("status"), "goal": task.get("goal"),
                    "thread_id": task.get("thread_id"),
                    "updated_at": task.get("updated_at"),
                })
        try:
            records_total = int(self.records.list({})["total"])
        except Exception:                        # noqa: BLE001
            records_total = 0
        with self.lock:
            attempts = len(self.data.get("attempts") or [])
        recent = [{"course_id": c["course_id"], "title": c.get("title") or c["course_id"],
                   "version": c["version"], "learning_state": c.get("learning_state"),
                   "created_at": c.get("created_at") or "",
                   "status": c.get("status")}
                  for c in courses[:8]]
        try:
            active_goals = store.learning_goals("local", status="active")
        except Exception:                        # noqa: BLE001
            active_goals = []
        try:
            plan = self._current_plan()
            candidates = store.plans("local", status="candidate")
            snapshot_key = None
            for row in ([plan] if plan else []) + candidates:
                change = store.one("SELECT reason, changed_steps, applied, thread_id, base_id, base_key "
                                   "FROM coach_plan_changes WHERE plan_id=?", (row["plan_id"],))
                if change:
                    change["changed_steps"] = json.loads(change["changed_steps"])
                    if not change["applied"]:
                        snapshot_key = snapshot_key or self.coach_api.planner.current()["key"]
                        change["stale"] = snapshot_key != change["base_key"]
                    del change["base_key"]
                    row["change"] = change
            today = datetime.now().date().isoformat()
            today_assignments = [
                {**row, "progress": store.assignment_progress(row["assignment_id"])}
                for row in store.assignments(date=today)]
        except Exception:                        # noqa: BLE001
            plan, candidates, today_assignments = None, [], []
        return {"continue": continue_items, "active_tasks": active_tasks,
                "recent_courses": recent, "goal": active_goals[0] if active_goals else None,
                "plan": plan, "plan_candidates": candidates,
                "assignments_today": today_assignments,
                "counts": {"records": records_total, "attempts": attempts}}

    def _create_coach_goal(self, body):
        text = str((body or {}).get("text") or "").strip()
        if not 2 <= len(text) <= 200:
            raise GameError("学习目标需要 2 到 200 字")
        store = self.coach_api.store
        enrollment_id = str(body.get("enrollment_id") or "").strip() or None
        if enrollment_id and store.enrollment(enrollment_id) is None:
            raise GameError(f"课程学习记录不存在: {enrollment_id}")
        thread_id = str(body.get("thread_id") or "").strip() or None
        return_context = body.get("return_context")
        goal = store.create_learning_goal(
            "local", text, enrollment_id=enrollment_id, thread_id=thread_id,
            return_context=return_context if isinstance(return_context, dict) else None,
            evidence_refs=body.get("evidence_refs")
            if isinstance(body.get("evidence_refs"), list) else None)
        return {"goal": goal}

    # ------------------------------------------------------------ 学习方案/题单/记忆
    def _plan_steps_validated(self, steps, trusted_step_ids=()):
        """校验方案步骤并把 assignment 资源先建成题单行 (需要 plan_id 时由调用方传入)。"""
        if not isinstance(steps, list) or not steps:
            raise GameError("方案至少需要一步")
        if len(steps) > 60:
            raise GameError("方案步数过多 (最多 60 步)")
        store = self.coach_api.store
        out = []
        for index, raw in enumerate(steps, 1):
            if not isinstance(raw, dict):
                raise GameError(f"第 {index} 步不是对象")
            date = str(raw.get("date") or "").strip()
            try:
                datetime.strptime(date, "%Y-%m-%d")
            except ValueError:
                raise GameError(f"第 {index} 步日期不合法: {date!r}")
            kind = str(raw.get("kind") or "note").strip()
            if kind not in ("course", "assignment", "generation", "review", "note"):
                raise GameError(f"第 {index} 步类型不支持: {kind}")
            resource = dict(raw.get("resource") or {})
            if kind == "course":
                course_id = str(resource.get("course_id") or "").strip()
                if not course_id:
                    raise GameError(f"第 {index} 步课程缺少 course_id")
                try:
                    bundle = self.coach_api.courses.bundle(
                        course_id, int(resource["version"]) if resource.get("version") else None)
                except Exception as exc:          # noqa: BLE001
                    raise GameError(f"第 {index} 步课程不存在: {course_id}") from exc
                resource = {"course_id": course_id, "version": int(bundle.version)}
            elif kind == "assignment":
                problem_ids = [str(p) for p in (resource.get("problem_ids") or []) if str(p)]
                if not problem_ids:
                    raise GameError(f"第 {index} 步题单没有题目")
                # 受信步骤 (调整时锁定的基线步) 创建时已校验过, 不重复查题库。
                if str(raw.get("step_id") or "") not in trusted_step_ids:
                    for problem_id in problem_ids:
                        self._problem(problem_id)  # 不存在直接报错, 不静默跳过
                resource = {"problem_ids": problem_ids,
                            "assignment_id": str(resource.get("assignment_id") or "")}
            elif kind == "generation":
                task_id = str(resource.get("task_id") or "").strip()
                if not task_id or store.agent_task(task_id) is None:
                    raise GameError(f"第 {index} 步备课任务不存在: {task_id}")
                resource = {"task_id": task_id}
            elif kind == "review":
                record_id = str(resource.get("record_id") or "").strip()
                if record_id:
                    self.records.get(record_id)
                resource = {"record_id": record_id}
            out.append({
                "step_id": str(raw.get("step_id") or f"step-{index}"),
                "date": date, "order": int(raw.get("order") or index),
                "purpose": str(raw.get("purpose") or raw.get("title") or "").strip(),
                "description": str(raw.get("description") or "").strip(),
                "concept_ids": [str(c) for c in (raw.get("concept_ids") or [])],
                "minutes": int(raw.get("minutes") or 10),
                "fixed": bool(raw.get("fixed")),
                "completion": str(raw.get("completion") or "").strip(),
                "kind": kind, "resource": resource,
            })
        return out

    def _create_plan(self, body):
        body = body or {}
        from .coach_store import new_id, sha256_json
        store = self.coach_api.store
        steps = self._plan_steps_validated(
            body.get("steps"), trusted_step_ids=body.get("_trusted_step_ids") or ())
        plan_id = new_id("plan")
        for step in steps:
            if step["kind"] == "assignment" and not step["resource"].get("assignment_id"):
                assignment = store.create_assignment(
                    plan_id, step["step_id"], step["date"],
                    step["purpose"] or "教练题单", step["resource"]["problem_ids"],
                    purpose=str(step["resource"].get("purpose") or "consolidate"),
                    bank_hash=sha256_json(step["resource"]["problem_ids"]))
                step["resource"]["assignment_id"] = assignment["assignment_id"]
        goal_id = str(body.get("goal_id") or "").strip() or None
        if goal_id and store.learning_goal(goal_id) is None:
            raise GameError(f"学习目标不存在: {goal_id}")
        plan = store.create_plan(
            "local", str(body.get("title") or "学习方案"), steps, goal_id=goal_id,
            timezone=str(body.get("timezone") or "Asia/Shanghai"),
            start_date=str(body.get("start_date") or steps[0]["date"]),
            daily_minutes=int(body.get("daily_minutes") or 15),
            update_mode=str(body.get("update_mode") or "confirm"),
            evidence_refs=body.get("evidence_refs")
            if isinstance(body.get("evidence_refs"), list) else None,
            source_task_id=str(body.get("source_task_id") or "").strip() or None,
            status="current" if body.get("activate") else "candidate",
            plan_id=plan_id, revision=int(body.get("revision") or 1))
        if plan["status"] == "current":
            plan = store.activate_plan(plan_id)
        return {"plan": self._resolved_plan(plan)}

    def _materialize_plan(self, body):
        """把已定稿的 training_plan artifact 转成版本化方案 (MC1 交接)。"""
        body = body or {}
        task_id = str(body.get("task_id") or "").strip()
        store = self.coach_api.store
        task = store.agent_task(task_id)
        if task is None:
            raise GameError(f"任务不存在: {task_id}")
        published = (task.get("result") or {}).get("published_training_plan") or {}
        if not published.get("artifact_id"):
            raise GameError("该任务没有已定稿的训练安排 (published_training_plan 缺失)")
        if published.get("plan_id"):
            return {"plan": self._resolved_plan(store.plan(published["plan_id"]))}
        row = store.draft(task_id, published["artifact_id"], published.get("revision"))
        if not row:
            raise GameError("定稿草稿不存在或已被清理")
        content = row.get("content") or {}
        days = content.get("days") or []
        if not days:
            raise GameError("训练安排没有 days, 无法转为方案步骤")
        from datetime import date as _date, timedelta
        start = str(body.get("start_date") or "").strip()
        try:
            cursor = datetime.strptime(start, "%Y-%m-%d").date() if start else _date.today()
        except ValueError:
            raise GameError(f"起始日期不合法: {start!r}")
        steps = []
        step_counter = 0
        for day_index, day in enumerate(days):
            day_date = str((day or {}).get("date") or (cursor + timedelta(days=day_index)).isoformat())
            for item in (day or {}).get("items") or []:
                if not isinstance(item, dict):
                    continue
                resource = {}
                nested = item.get("resource") if isinstance(item.get("resource"), dict) else {}
                course_obj = item.get("course") if isinstance(item.get("course"), dict) else {}
                course_ref = item.get("course_id") or nested.get("course_id") \
                    or course_obj.get("course_id") \
                    or (item.get("course") if isinstance(item.get("course"), str) else None)
                version = item.get("course_version") or nested.get("version") \
                    or course_obj.get("version")
                problem_refs = item.get("problem_ids") or nested.get("problem_ids") \
                    or item.get("problems") or item.get("exercise_ids") or []
                problem_ids = [str(p.get("id") or p.get("problem_id")) if isinstance(p, dict)
                               else str(p) for p in problem_refs if p]
                task_ref = item.get("task_id") or nested.get("task_id")
                record_ref = item.get("record_id") or nested.get("record_id")
                if course_ref:
                    kind = "course"
                    resource = {"course_id": str(course_ref),
                                **({"version": version} if version else {})}
                elif problem_ids:
                    kind = "assignment"
                    resource = {"problem_ids": problem_ids}
                elif task_ref:
                    kind = "generation"
                    resource = {"task_id": str(task_ref)}
                elif record_ref:
                    kind = "review"
                    resource = {"record_id": str(record_ref)}
                else:
                    kind = "note"
                step_counter += 1
                steps.append({
                    "step_id": str(item.get("step_id") or f"step-{step_counter}"),
                    "date": day_date,
                    "purpose": str(item.get("title") or item.get("step") or "").strip(),
                    "description": str(item.get("description") or "").strip(),
                    "concept_ids": [str(c) for c in (item.get("concept_ids") or [])],
                    "minutes": int(item.get("minutes") or item.get("duration_min") or 10),
                    "completion": str(item.get("completion") or "").strip(),
                    "kind": kind, "resource": resource,
                })
        base_plan = None
        trusted_step_ids = []
        base_plan_id = str(body.get("base_plan_id") or "").strip()
        if base_plan_id:
            base_plan = store.plan(base_plan_id)
            if base_plan is None:
                raise GameError(f"基线方案不存在: {base_plan_id}")
            # 锁定已开始步骤 (MC-20): 基线已开始的步原样保留, 不接受新版覆盖。
            resolved_base = self._resolved_plan(base_plan) or {}
            locked = {s["step_id"]: s for s in resolved_base.get("steps") or []
                      if self._step_started(s) or s.get("fixed") or s.get("locked")}
            trusted_step_ids = list(locked)
            for keep in locked.values():
                link = keep.get("link") or {}
                if link.get("type") == "assignment":
                    old = store.assignment(link["assignment_id"])
                    keep.update(kind="assignment", resource={"assignment_id": old["assignment_id"],
                                                            "problem_ids": old["problem_ids"]})
            steps = list(locked.values()) + [s for s in steps if s["step_id"] not in locked]
            steps.sort(key=lambda s: (s["date"], s.get("order", 0)))
        fallback_title = str((base_plan or {}).get("title") or task.get("goal") or "学习方案")
        if len(fallback_title) > 28:
            fallback_title = fallback_title[:28] + "…"
        return self._create_plan({
            "title": str(body.get("title") or fallback_title),
            "goal_id": body.get("goal_id") or (base_plan or {}).get("goal_id"),
            "start_date": cursor.isoformat(),
            "daily_minutes": body.get("daily_minutes")
            or (base_plan or {}).get("daily_minutes") or 15,
            "update_mode": body.get("update_mode")
            or (base_plan or {}).get("update_mode") or "confirm",
            "revision": int((base_plan or {}).get("revision") or 1) + 1 if base_plan else 1,
            "evidence_refs": content.get("evidence_refs") or [],
            "_trusted_step_ids": trusted_step_ids,
            "source_task_id": task_id, "steps": steps})

    def _resolved_plan(self, plan, readonly=False):
        """给每步解析当前可打开的链接与真实进度 (服务端生成链接, 模型只给引用)。"""
        if plan is None:
            return None
        store = self.coach_api.store
        api = self.coach_api
        resolved_steps = []
        for step in plan.get("steps") or []:
            entry = dict(step)
            entry["link"] = None
            entry["progress"] = None
            kind, resource = step.get("kind"), step.get("resource") or {}
            try:
                # 旧版 note 已绑定题单后固定其含义。新发布的同名课程不得冲掉题单进度。
                if kind == "note" and store.assignment_for_step(plan["plan_id"], step["step_id"]):
                    kind = "assignment"
                if kind == "course":
                    publication = api.courses.publication(
                        resource["course_id"], resource.get("version"))
                    if publication.get("status") == "ready":
                        enrollment = next(
                            (row for row in store.enrollments("local")
                             if row.get("course_id") == resource["course_id"]
                             and int(row.get("course_version") or 0)
                             == int(resource.get("version") or publication.get("version") or 0)),
                            None)
                        entry["link"] = {"type": "course",
                                         "course_id": resource["course_id"],
                                         "version": int(resource.get("version")
                                                      or publication.get("version") or 1)}
                        if enrollment is not None:
                            progress = api.learning.progress(enrollment["enrollment_id"])
                            entry["link"].update({
                                "mode": "continue",
                                "enrollment_id": enrollment["enrollment_id"],
                                "slide_id": next((s["slide_id"] for s in
                                                   progress.get("slides") or []
                                                   if not s.get("done")), "")})
                            entry["progress"] = {
                                "done_slides": progress.get("done_slides", 0),
                                "total_slides": progress.get("total_slides", 0)}
                    else:
                        entry["link_reason"] = "课程尚未正式发布"
                elif kind == "assignment":
                    assignment = store.assignment_for_step(plan["plan_id"], step["step_id"])
                    if not assignment and resource.get("assignment_id"):
                        assignment = store.assignment(resource["assignment_id"])
                    if assignment is not None:
                        entry["link"] = {"type": "assignment",
                                         "assignment_id": assignment["assignment_id"]}
                        entry["progress"] = store.assignment_progress(
                            assignment["assignment_id"])
                    else:
                        entry["link_reason"] = "题单尚未生成"
                elif kind == "generation":
                    task = store.agent_task(resource.get("task_id") or "")
                    if task is not None:
                        published = (task.get("result") or {}).get("published_course") or {}
                        entry["link"] = {"type": "generation",
                                         "task_id": task["task_id"],
                                         "task_status": task.get("status")}
                        if published.get("course_id"):
                            entry["link"].update({
                                "course_id": published["course_id"],
                                "version": published.get("version")})
                        entry["progress"] = {"task_status": task.get("status")}
                elif kind == "review" and resource.get("record_id"):
                    entry["link"] = {"type": "record", "record_id": resource["record_id"]}
                elif kind == "note":
                    # 旧定稿步骤没有结构化资源引用: 按标题/概念在已发布课程里
                    # 找唯一最佳匹配作为入口 (§7.2 服务端生成链接); 有歧义不猜。
                    by_id = {}
                    for row in api.courses.list_courses():
                        if row.get("status") not in ("ready", "demo"):
                            continue
                        cid = row.get("course_id")
                        if cid not in by_id or int(row.get("version") or 0) \
                                > int(by_id[cid].get("version") or 0):
                            by_id[cid] = row
                    catalog = []
                    for row in by_id.values():
                        concepts = [str(c) for c in (row.get("concept_ids") or [])]
                        if not concepts:
                            try:
                                manifest = api.courses.bundle(
                                    row.get("course_id"), row.get("version")).manifest
                                concepts = [str(c) for c in
                                            (manifest.get("concept_ids") or [])]
                            except Exception:    # noqa: BLE001
                                concepts = []
                        catalog.append({
                            "course_id": row.get("course_id"),
                            "version": row.get("version"),
                            "title": row.get("title") or "",
                            "concept_ids": concepts})
                    text = ((step.get("purpose") or "") + " "
                            + str(step.get("description") or ""))
                    matched = _match_course_for_step(text, step.get("concept_ids") or [], catalog)
                    if matched is not None:
                        entry["kind"] = "course"
                        entry["resource"] = {"course_id": matched["course_id"],
                                             "version": matched["version"]}
                        publication = api.courses.publication(
                            matched["course_id"], matched["version"])
                        if publication.get("status") in ("ready", "demo"):
                            enrollment = None
                            for row_ in store.enrollments("local"):
                                if row_.get("course_id") == matched["course_id"] \
                                        and int(row_.get("course_version") or 0) \
                                        == int(matched["version"] or 0):
                                    enrollment = row_
                                    break
                            entry["link"] = {"type": "course",
                                             "course_id": matched["course_id"],
                                             "version": int(matched["version"] or 1),
                                             "demo": publication.get("status") == "demo"}
                            if enrollment is not None:
                                progress = api.learning.progress(
                                    enrollment["enrollment_id"])
                                entry["link"].update({
                                    "mode": "continue",
                                    "enrollment_id": enrollment["enrollment_id"],
                                    "slide_id": next(
                                        (s["slide_id"] for s in progress.get("slides") or []
                                         if not s.get("done")), "")})
                                entry["progress"] = {
                                    "done_slides": progress.get("done_slides", 0),
                                    "total_slides": progress.get("total_slides", 0)}
                    else:
                        assignment_link = self._step_assignment_link(plan, step, readonly=readonly)
                        if assignment_link is not None:
                            entry["link"] = assignment_link
                            entry["progress"] = store.assignment_progress(
                                assignment_link["assignment_id"])
                        else:
                            entry["link"] = {"type": "practice"}
                            entry["link_reason"] = "暂无直接课程入口"
            except Exception as exc:                # noqa: BLE001 - 解析失败如实标注, 不挡整份方案
                entry["link_reason"] = str(exc)[:120]
            resolved_steps.append(entry)
        return {**plan, "steps": resolved_steps}

    def _step_assignment_link(self, plan, step, readonly=False):
        """无课程匹配的步骤按关键词自动备一份真实题单 (幂等: 同一步只建一次)。"""
        store = self.coach_api.store
        existing = store.assignment_for_step(plan["plan_id"], step["step_id"])
        if existing is not None:
            return {"type": "assignment", "assignment_id": existing["assignment_id"]}
        if readonly:
            return None
        text = ((step.get("purpose") or "") + " " + str(step.get("description") or ""))
        try:
            topics = {str(row.get("topic") or "")
                      for row in self._catalog().values() if row.get("topic")}
        except Exception:                        # noqa: BLE001
            topics = set()
        ordered = sorted((t for t in topics if t and t in text),
                         key=len, reverse=True)
        synonyms = [
            ("眼", ["做眼", "简单做眼和破眼", "保护眼位", "破坏眼位", "有眼杀无眼"]),
            ("数气", ["延气技巧", "紧气技巧", "利用气紧"]),
            ("对杀", ["简单对杀"]),
            ("弯三", ["直三和弯三"]),
            ("直四", ["直四和弯四"]),
        ]
        for keyword, candidates in synonyms:
            if keyword in text:
                ordered.extend(t for t in candidates if t in topics)
        seen = set()
        for topic in ordered:
            if topic in seen:
                continue
            seen.add(topic)
            try:
                picked = self.bank_sample(topic=topic, count=5)
            except Exception:                    # noqa: BLE001
                continue
            ids = [str(p.get("id")) for p in picked or [] if p.get("id")]
            if not ids:
                continue
            from .coach_store import sha256_json
            assignment = store.create_assignment(
                plan["plan_id"], step["step_id"], step.get("date") or "",
                step.get("purpose") or "教练题单", ids,
                purpose="consolidate", bank_hash=sha256_json(ids))
            return {"type": "assignment",
                    "assignment_id": assignment["assignment_id"]}
        return None

    @staticmethod
    def _step_started(resolved_step):
        progress = resolved_step.get("progress") or {}
        return bool(progress.get("done_slides") or progress.get("answered"))

    def _plan_latest_evidence_at(self, plan):
        store = self.coach_api.store
        ids = [a["assignment_id"] for a in store.assignments(plan_id=plan["plan_id"])]
        rows = store.query(
            "SELECT MAX(a.created_at) AS latest FROM assignment_attempts a"
            " WHERE a.assignment_id IN (SELECT value FROM json_each(?))", (json.dumps(ids),))
        return (rows[0]["latest"] if rows else None) or ""

    def _adjust_check(self, plan_id, model_config=None):
        """MC-20 证据触发检查: 有新作答证据且无在途/已处理调整时建调整任务。
        confirm 模式只产出候选方案待采用; auto 模式在物化时自动替代基线。"""
        store = self.coach_api.store
        plan = store.plan(plan_id)
        if plan is None:
            raise GameError(f"学习方案不存在: {plan_id}")
        if plan["status"] != "current":
            return {"adjusted": False, "reason": "not_current"}
        latest_evidence = self._plan_latest_evidence_at(plan)
        if not latest_evidence or latest_evidence < (plan.get("updated_at") or ""):
            return {"adjusted": False, "reason": "no_new_evidence"}
        existing = [task for task in store.agent_tasks(limit=200)
                    if (task.get("constraints") or {}).get("adjust_plan_id") == plan_id]
        for task in existing:
            if (task.get("created_at") or "") >= latest_evidence:
                return {"adjusted": False, "reason": "already_handled",
                        "task_id": task["task_id"]}
        resolved = self._resolved_plan(plan) or {}
        locked = [s["step_id"] for s in resolved.get("steps") or []
                  if self._step_started(s) or s.get("fixed") or s.get("locked")]
        days = len({s.get("date") for s in resolved.get("steps") or []}) or 1
        created = self.coach_api.create_agent_task_and_run(
            intent="training_plan",
            goal=f"根据新学习证据调整方案《{plan.get('title') or plan_id}》:"
                 "已开始的步骤保持不变，只调整尚未开始的步骤",
            constraints={"days": days, "evidence_basis": "user_goal",
                         "adjust_plan_id": plan_id,
                         "base_revision": plan.get("revision") or 1,
                         "locked_step_ids": locked},
            model_config=model_config)
        return {"adjusted": True, "pending": True, "task_id": created["task_id"],
                "mode": plan.get("update_mode") or "confirm", "locked_step_ids": locked}

    def _current_plan(self):
        store = self.coach_api.store
        # 惰性物化已定稿训练任务 (幂等, 按 source_task_id 去重):
        # - 普通定稿 -> 候选方案; 尚无当前方案时自动采用最近一份;
        # - 调整任务定稿 -> auto 且基线仍为当前时自动采用新版, confirm 只留候选。
        try:
            currents = store.plans("local", status="current")
            current = currents[0] if currents else None
            # 扫描节流: 30 秒内不重复全表扫描已定稿任务 (工作区每次加载都会走到这里)。
            now = time.monotonic()
            if now - getattr(self, "_plan_scan_at", 0) < 30:
                currents = store.plans("local", status="current")
                return self._resolved_plan(currents[0]) if currents else None
            self._plan_scan_at = now
            existing_sources = {p.get("source_task_id")
                                for p in store.plans("local")}
            for task in store.agent_tasks(limit=200):
                if task.get("intent") != "training_plan" \
                        or task.get("status") != "succeeded" \
                        or not (task.get("result") or {}).get("published_training_plan") \
                        or task["result"]["published_training_plan"].get("plan_id") \
                        or task["task_id"] in existing_sources:
                    continue
                base_id = (task.get("constraints") or {}).get("adjust_plan_id") or ""
                try:
                    body = {"task_id": task["task_id"]}
                    if base_id:
                        body["base_plan_id"] = base_id
                    materialized = self._materialize_plan(body)
                except Exception:                # noqa: BLE001 - 单份物化失败不挡其他
                    continue
                new_plan = materialized.get("plan") or {}
                if not new_plan.get("plan_id"):
                    continue
                if base_id:
                    if current is not None and current["plan_id"] == base_id \
                            and current.get("update_mode") == "auto":
                        store.activate_plan(new_plan["plan_id"])
                        current = store.plan(new_plan["plan_id"])
                elif current is None:
                    store.activate_plan(new_plan["plan_id"])
                    current = store.plan(new_plan["plan_id"])
        except Exception:                        # noqa: BLE001 - 物化失败不挡首页读取
            pass
        currents = store.plans("local", status="current")
        return self._resolved_plan(currents[0]) if currents else None

    def _coach_agent(self, body):
        question = body.get("question")
        if not isinstance(question, str) or not 2 <= len(question.strip()) <= 500:
            raise GameError("请填写要问教练的问题（2 到 500 字）")
        scope = body.get("scope") or {}
        if not isinstance(scope, dict):
            raise GameError("筛选条件格式无效")
        # 零数据不拒绝 (MC-01): 没有棋谱/作答也能从零学基础内容; 表现分析类
        # 问题由模型在回答中明确说明缺少样本, 不在此处拦截。兼容入口保留,
        # 新主教练界面改走 /coach/runs 的流式 Thread/Run/Task 路径。
        session = None
        sid = body.get("session")
        if isinstance(sid, str) and sid:
            session = self.coach.get(sid)
        if session is None:
            session = self.coach.create({key: value.strip() for key, value in scope.items()
                                         if isinstance(value, str) and value.strip()})
        merged = {key: value for key, value in (session.get("scope") or {}).items()
                  if isinstance(value, str) and value.strip()}
        merged.update({key: value.strip() for key, value in scope.items()
                       if isinstance(value, str) and value.strip()})
        model_config = self._config(body.get("model_config"))
        client = self._client(model_config, session_id=session["id"])
        history = session.get("messages") or []
        summary = session.get("summary") or ""
        boundary = max(0, min(int(session.get("compacted") or 0), len(history)))
        live = history[boundary:]
        dropped, mode, pruned = 0, "", 0
        if needs_compaction(live, summary):
            # 清理与摘要在同一次压缩事件里完成, 前缀只失效一次。
            pruned_live, pruned = prune_tool_outputs(live)
            if pruned:
                history = history[:boundary] + pruned_live
            packed = compact(pruned_live, summary, client, prefix=prefix_messages(summary))
            live, summary = packed["messages"], packed["summary"]
            dropped, mode = packed["dropped"], packed["mode"]
            boundary += dropped
        # 统一运行时接入 (§11): 旧会话的展示/历史格式不变, 执行走 CoachRuntime +
        # 同一工具注册表; 每个旧会话映射一条固定 Thread 与一个可续的 AgentTask。
        from .coach_agent import _scope_note
        from .coach_runtime import CoachRuntime, RunConfig
        store = self.coach_api.store
        resource_key = f"legacy-coach:{session['id']}"
        existing_threads = store.threads("local", resource_key)
        if existing_threads:
            thread_id = existing_threads[0]["thread_id"]
        else:
            thread_id = store.create_thread("local", "general", resource_key,
                                            title="教练会话", is_default=0)["thread_id"]
        session_tasks = [task for task in store.agent_tasks(thread_id=thread_id, limit=20)
                         if (task.get("constraints") or {}).get("legacy_session_id")
                         == session["id"]]
        if session_tasks:
            task = session_tasks[0]
        else:
            task = store.create_agent_task(
                "local", thread_id, intent="answer", goal=question.strip(),
                constraints={"legacy_session_id": session["id"]},
                deliverables=["answer"], completion_checks=["answer_delivered"],
                allowed_effects=["read_learning_data", "write_task_drafts"])
        max_steps = integer(body, "max_steps", 6, 1, 10)
        runtime = CoachRuntime(store, self.coach_api.registry, client=client)
        run = runtime.create_run(thread_id, role="coach", backend="api",
                                 model_config=model_config,
                                 config=RunConfig(max_steps=max_steps,
                                                  max_tool_calls=max_steps * 4,
                                                  max_output_tokens=10_000),
                                 task_id=task["task_id"])
        store.update_agent_task(task["task_id"], status="running",
                                current_run_id=run["run_id"], error="")
        before = len(store.messages(thread_id, limit=10000))
        store.append_message(thread_id, "user", question.strip())
        note = _scope_note(merged)
        builder_messages = prefix_messages(summary) + sanitize(live) + [
            {"role": "user", "content": question.strip() + ("\n" + note if note else "")}]
        finished = runtime.execute(
            run["run_id"], lambda checkpoint: list(builder_messages),
            mode="student", agent_task_id=task["task_id"])
        if finished.get("status") == "failed":
            raise GameError(finished.get("error") or "教练没有给出结论, 请重试")
        all_messages = store.messages(thread_id, limit=10000)
        delta = all_messages[before:]
        turn = []
        for item in delta:
            chat = {"role": item["role"], "content": item.get("content") or ""}
            if item.get("tool_calls"):
                chat["tool_calls"] = item["tool_calls"]
            if item.get("role") == "tool" and item.get("tool_call_id"):
                chat["tool_call_id"] = item["tool_call_id"]
            if isinstance(item.get("reasoning"), str):
                chat["reasoning_content"] = item["reasoning"]
            turn.append(chat)
        answer = next((str(item.get("content") or "") for item in reversed(delta)
                       if item.get("role") == "assistant"
                       and str(item.get("content") or "").strip()), "")
        flat_calls = []
        for item in delta:
            for call in item.get("tool_calls") or []:
                function = call.get("function") or {}
                try:
                    parsed = json.loads(function.get("arguments") or "{}")
                except ValueError:
                    parsed = {}
                flat_calls.append({"tool": function.get("name") or "", "args": parsed})
        steps_out = []
        notes = []
        call_index = 0
        for step in finished.get("steps") or []:
            if not step.get("tool"):
                continue
            entry = {"tool": step["tool"], "ok": bool(step.get("ok")), "args": {}}
            if call_index < len(flat_calls):
                entry["args"] = flat_calls[call_index].get("args") or {}
                call_index += 1
            steps_out.append(entry)
            if step["tool"] == "write_note" and isinstance(step.get("result"), dict) \
                    and step["result"].get("path"):
                notes.append(step["result"]["path"])
        try:
            usage = client.usage()
        except Exception:                        # noqa: BLE001
            usage = finished.get("usage") or {}
        result = {"answer": answer, "steps": steps_out, "notes": notes,
                  "messages": turn, "summary": summary or "", "usage": usage}
        saved = self.coach.append(session["id"], result.pop("messages"), history=history,
                                  summary=summary, scope=merged,
                                  compactions=1 if dropped else 0, compacted=boundary)
        result["session"] = saved
        result["context"] = {**self._coach_context(saved), "dropped": dropped,
                             "pruned": pruned, "mode": mode}
        result["model_config"] = model_config
        return result

    def _comment(self, body):
        """对局页的局面解说: 局面从进行中对局取, 生成期间版本变了就拒绝旧结果。"""
        client = self._client()
        session = self.hub.session(str(body.get("id") or ""))
        node = body.get("node", "end")
        if node != "end" and type(node) is not int:
            raise GameError("请选择有效的解说手数")
        state = session.view(node)
        evaluation = None
        if body.get("engine"):
            evaluation = session.analyze(visits=100, view=node)
            if evaluation.get("ok") and evaluation["state_version"] != state["version"]:
                raise GameError("分析期间局面已更新，请重新生成解说")
        return self._commentary_for_state(state, evaluation, client)

    def get(self, segments, query, origin):
        if not segments:
            return self._overview()
        if segments == ["games"]:
            return self._games(query.get("live") in ("1", "true", "yes"))
        if segments == ["records"]:
            return self.records.list(query)
        if segments == ["platform-accounts"]:
            return self.records.platform_accounts()
        if segments == ["records-stats"]:
            return self.records.stats(query)
        if segments[:1] == ["coach"] and segments[1:2] and segments[1] in (
                "threads", "runs", "concepts", "tasks"):
            return self.coach_api.get(segments, query)
        if segments[:1] == ["courses"] and len(segments) != 1:
            return self.coach_api.get(segments, query)
        if segments[:1] == ["courses"]:
            return self.coach_api.get(segments, query)
        if segments[:1] == ["enrollments"]:
            return self.coach_api.get(segments, query)
        if segments[:1] == ["harness"] and len(segments) >= 2 and segments[1] == "tasks":
            return self.coach_api.get(segments, query)
        if segments[:1] == ["review"] or segments == ["evidence"]:
            return self.coach_api.get(segments, query)
        if segments == ["coach", "workspace"]:
            return self._coach_workspace()
        if segments == ["coach", "goals"]:
            return {"goals": self.coach_api.store.learning_goals(
                "local", status=query.get("status") or "active")}
        if segments == ["coach", "plans"]:
            return {"plans": self.coach_api.store.plans(
                "local", status=query.get("status") or None)}
        if segments == ["coach", "plans", "current"]:
            return {"plan": self._current_plan(),
                    "candidates": self.coach_api.store.plans("local", status="candidate")}
        if segments == ["coach", "plans", "state"]:
            store = self.coach_api.store
            return {"versions": store.query(
                "SELECT plan_id, status, revision, update_mode FROM learning_plans"
                " WHERE learner_id='local' AND status IN ('current','candidate') ORDER BY plan_id"),
                "progress": store.one("SELECT (SELECT max(rowid) FROM assignment_attempts) AS attempts,"
                                      " (SELECT max(rowid) FROM learning_events) AS events")}
        if segments == ["coach", "assignments"]:
            store = self.coach_api.store
            rows = store.assignments(plan_id=query.get("plan_id") or None,
                                     date=query.get("date") or None)
            return {"assignments": [
                {**row, "progress": store.assignment_progress(row["assignment_id"])}
                for row in rows]}
        if len(segments) == 3 and segments[:2] == ["coach", "assignments"]:
            store = self.coach_api.store
            row = store.assignment(segments[2])
            if row is None:
                raise GameError(f"题单不存在: {segments[2]}")
            return {"assignment": row,
                    "progress": store.assignment_progress(segments[2])}
        if segments == ["coach", "memories"]:
            return {"memories": self.coach_api.store.memories(
                "local", status=query.get("status") or "active",
                kind=query.get("kind") or None)}
        if segments == ["coach", "sessions"]:
            return self.coach.list()
        if segments == ["coach", "session"]:
            session = self.coach.get(query.get("id", ""))
            if session is None:
                raise GameError("还没有教练会话")
            return {"session": session, "context": self._coach_context(session)}
        if segments == ["question"]:
            return self._question(query)
        if segments == ["units"]:
            return self._units(query.get("rank", ""))
        if segments == ["unit-set"]:
            return self._unit_set(query.get("rank", ""), self._unit_number(query.get("unit")))
        if segments == ["benchmarks"]:
            return {"benchmarks": self.library.list()}
        if segments == ["candidates"]:
            rows = self._rows(query)
            offset = max(0, int(query.get("offset", 0)))
            return {"total": len(rows), "offset": offset, "questions": [
                {**{key: row[key] for key in ("id", "rank", "topic")},
                 "question": self._load_problem(row)["question"]} for row in rows[offset:offset + 30]]}
        if len(segments) == 2:
            action, item = segments
            if action == "benchmarks":
                bench = self.library.get(item)
                # 给编辑器标注题目是否还在当前习题库中 (不在库中的题只能经导出 JSON 修改后导入)。
                problems = []
                for problem in bench["problems"]:
                    try:
                        self._problem(problem["id"])
                        known = True
                    except GameError:
                        known = False
                    # 带上盘面矩阵: 编辑器顶部直接展示原题小棋盘, 不必逐题再取。
                    game = Game.from_sgf(problem["sgf"])
                    game.goto_end()
                    state = game.state_dict()
                    problems.append({**problem, "in_catalog": known,
                                     "size": state["size"], "board": state["board"]})
                return {**bench, "problems": problems}
            if action == "comparisons":
                bench = self.library.get(item)
                with self.lock:
                    reports = [r for r in self.data["reports"]
                               if r.get("benchmark", {}).get("id") == item]
                # 分类顺序: 以本题库题目的分类首次出现序为准, 报告里多出的分类 (旧版本) 依次追加。
                names = []
                for problem in bench["problems"]:
                    name = problem.get("category") or problem["topic"]
                    if name not in names:
                        names.append(name)
                grouped_reports = []
                for report in reports:
                    grouped = {}
                    for row in report["results"]:
                        name = row.get("category") or row.get("topic") or "未分类"
                        if name not in names:
                            names.append(name)
                        cell = grouped.setdefault(name, {"name": name, "correct": 0, "total": 0})
                        cell["total"] += 1
                        cell["correct"] += int(row["status"] == "correct")
                    grouped_reports.append(grouped)
                return {"category_names": names, "results": [
                    {key: report.get(key) for key in ("id", "created", "correct", "total", "model", "model_config")}
                    | {"illegal": sum(r["status"] == "illegal" for r in report["results"]),
                       "invalid": sum(r["status"] in ("invalid_output", "unanswered") for r in report["results"]),
                       "categories": [grouped_reports[index][name] for name in names
                                      if name in grouped_reports[index]]}
                    for index, report in enumerate(reports)]}
            if action == "matches":
                return self._match_state(item)
            if action == "harness":
                return self._harness(item, origin)
            if action == "position":
                return board_view(self.hub.session(item).view(query.get("node", "end")))
            if action == "record-position":
                return self._record_position(item, query.get("node", "end"))
            if action == "record-analysis":
                return self._record_analysis(item, query.get("node", "end"),
                                             query.get("visits"))
            if action == "records":
                return self.records.get(item)
            if action == "records-jobs":
                with self.lock:
                    job = self.review_jobs.get(item)
                if job is not None:
                    return dict(job)
            if action == "jobs":
                with self.lock:
                    if item in self.jobs:
                        return dict(self.jobs[item])
                    if any(report["id"] == item for report in self.data["reports"]):
                        return {"status": "complete"}
            if action == "reports":
                with self.lock:
                    report = next((row for row in self.data["reports"] if row["id"] == item), None)
                if report is not None:
                    return self._report_rows(report)
        raise GameError("未知的工作台请求")

    def post(self, segments, body, origin):
        if segments == ["preferences"]:
            if ("identity" not in body and "knowledge_graph_enabled" not in body
                    and "context_settings" not in body):
                raise GameError("棋手名格式无效")
            kg = body.get("knowledge_graph_enabled")
            if "knowledge_graph_enabled" in body and not isinstance(kg, bool):
                raise GameError("知识图谱开关必须是布尔值")
            raw = body.get("identity")
            if "identity" in body and (not isinstance(raw, str) or len(raw) > 200):
                raise GameError("棋手名格式无效")
            merged_settings = None
            if "context_settings" in body:
                merged_settings = self._validate_context_settings(
                    body.get("context_settings"))
            with self.lock:
                if "identity" in body:
                    self.data["identity"] = raw.strip()
                if "knowledge_graph_enabled" in body:
                    self.data["knowledge_graph_enabled"] = kg
                if merged_settings is not None:
                    self.data["context_settings"] = merged_settings
                self._save()
            return self._overview()
        if segments == ["model"]:
            config = self._config(body)
            with self.lock:
                self.data["model_config"] = config
                self._save()
            return self._overview()
        if segments == ["benchmarks"]:
            return self._new_benchmark(body)
        if segments == ["benchmark-sample"]:
            problems = self._sample(body, integer(body, "count", 6, 1, 500))
            return {"ids": [p["id"] for p in problems]}
        if segments == ["providers"]:
            return self._save_provider(body)
        if segments == ["providers", "delete"]:
            return self._delete_provider(body)
        if segments == ["providers", "models"]:
            return self._refresh_models(body)
        if segments == ["reports", "delete"]:
            return self._delete_report(body)
        if segments == ["catalog"]:
            self._catalog(refresh=True)
            return self._overview()
        if segments == ["matches"]:
            return self._create(body)
        if len(segments) == 3 and segments[0] == "matches":
            if segments[2] == "play":
                return self._play(segments[1], body, origin)
            if segments[2] == "automation":
                return self._control(segments[1], body, origin)
            if segments[2] == "retry":
                session, _ = self._match(segments[1])
                self.hub.request_ai_turn(session)
                return self._match_state(segments[1])
        if len(segments) == 3 and segments[0] == "games":
            if segments[2] == "resign":
                return self._resign(segments[1], body)
            if segments[2] == "terminate":
                return self._terminate(segments[1], body)
            if segments[2] == "score":
                return self._score(segments[1], body)
            if segments[2] == "result":
                return self._result(segments[1], body)
            if segments[2] == "rename":
                return self._rename(segments[1], body)
            if segments[2] == "remove":
                return self._remove(segments[1])
        if segments == ["answer"]:
            return self._answer(body)
        if segments == ["platform-accounts"]:
            return self.records.claim_accounts(body.get("items"),
                                               mine=body.get("mine", True) is not False)
        if segments == ["records", "meta"]:
            return self.records.save_meta(body.get("id"), body)
        if segments == ["records", "trial"]:
            return self._record_trial(body)
        if segments == ["records", "comment"]:
            return self._record_comment(body)
        if segments == ["records", "upload"]:
            return self.records.add_upload(body.get("text"), body.get("filename") or "",
                                           body.get("title") or "")
        if segments == ["records", "remove"]:
            return self.records.remove(body.get("id"))
        if segments == ["records", "analyze"]:
            return self._records_analyze(body)
        if segments == ["records", "stats"]:
            return self.records.stats(body)
        if segments == ["solution"]:
            _, problem = self._problem(body.get("id"))
            node = integer(body, "node", 0, 0, 100_000) if "node" in body else None
            return self._solution(problem, node)
        if segments == ["bench"]:
            return self._bench(body)
        if segments == ["grade"]:
            return self._grade(body)
        if segments[:1] == ["coach"] and segments[1:2] and segments[1] in ("resolve", "runs", "tasks", "threads"):
            return self.coach_api.post(segments, body, origin)
        if segments[:1] == ["coach"] and len(segments) == 4 and segments[1] in ("runs", "tasks", "threads"):
            return self.coach_api.post(segments, body, origin)
        if segments[:1] == ["courses"] and (segments == ["courses", "generations"]
                                            or (len(segments) == 3
                                                and segments[2] in ("revisions", "delete"))):
            return self.coach_api.post(segments, body, origin)
        if segments == ["enrollments"]:
            return self.coach_api.post(segments, body, origin)
        if segments[:1] == ["enrollments"] and len(segments) == 3 \
                and segments[2] in ("transfer-problem", "transfer-grade", "complete"):
            return self.coach_api.post(segments, body, origin)
        if segments[:1] == ["activities"] and len(segments) == 3 and segments[2] == "events":
            return self.coach_api.post(segments, body, origin)
        if segments[:1] == ["harness"] or segments[:1] == ["review"] \
                or segments == ["evidence"]:
            return self.coach_api.post(segments, body, origin)
        if segments == ["coach", "plans"]:
            return self._create_plan(body)
        if segments == ["coach", "plans", "materialize"]:
            return self._materialize_plan(body)
        if len(segments) == 4 and segments[:2] == ["coach", "plans"]:
            store = self.coach_api.store
            if segments[3] == "activate":
                return {"plan": self._resolved_plan(self.coach_api.planner.activate(segments[2]))}
            if segments[3] == "dismiss":
                return self.coach_api.planner.dismiss(segments[2])
            if segments[3] == "settings":
                return {"plan": self._resolved_plan(store.set_plan_update_mode(
                    segments[2], str((body or {}).get("update_mode") or "")))}
            if segments[3] == "adjust-check":
                return self._adjust_check(
                    segments[2],
                    model_config=(body or {}).get("model_config"))
        if segments == ["coach", "assignments"]:
            from .coach_store import sha256_json
            store = self.coach_api.store
            problem_ids = [str(p) for p in ((body or {}).get("problem_ids") or []) if str(p)]
            if not problem_ids:
                raise GameError("题单没有题目")
            for problem_id in problem_ids:
                self._problem(problem_id)
            row = store.create_assignment(
                str(body.get("plan_id") or ""), str(body.get("step_id") or ""),
                str(body.get("date") or ""), str(body.get("title") or "教练题单"),
                problem_ids, purpose=str(body.get("purpose") or "consolidate"),
                bank_hash=sha256_json(problem_ids))
            return {"assignment": row}
        if len(segments) == 4 and segments[:2] == ["coach", "assignments"] \
                and segments[3] == "attempts":
            store = self.coach_api.store
            assignment = store.assignment(segments[2])
            if assignment is None:
                raise GameError(f"题单不存在: {segments[2]}")
            problem_id = str((body or {}).get("problem_id") or "")
            if problem_id not in (assignment.get("problem_ids") or []):
                raise GameError("题目不属于该题单")
            request_id = str((body or {}).get("request_id") or "").strip()
            if not request_id:
                raise GameError("作答记录需要 request_id (幂等)")
            correct = (body or {}).get("correct")
            hint_level = int((body or {}).get("hint_level") or 0)
            attempt, created = store.record_assignment_attempt(
                segments[2], problem_id, request_id,
                correct=None if correct is None else bool(correct),
                hint_level=hint_level)
            if created:
                current = store.plans("local", status="current")
                plan_id = current[0]["plan_id"] if current else None
                in_plan = plan_id and any(row["assignment_id"] == segments[2]
                                          for row in store.assignments(plan_id=plan_id))
                self.coach_api.learning.store.add_learning_event(
                    "local", "exercise_submitted", request_id,
                    payload={"problem_id": problem_id,
                             "assignment_id": segments[2],
                             "step_id": assignment.get("step_id"),
                             "plan_id": plan_id if in_plan else assignment.get("plan_id")},
                    hint_level=hint_level,
                    correct=None if correct is None else bool(correct))
                if in_plan:
                    try:
                        self._adjust_check(plan_id)
                    except Exception:            # noqa: BLE001 - 调整触发失败不回滚作答
                        pass
            return {"attempt": attempt, "created": created,
                    "progress": store.assignment_progress(segments[2])}
        if segments == ["coach", "memories"]:
            body = body or {}
            key = str(body.get("key") or "").strip()
            if not key:
                raise GameError("记忆条目需要 key")
            memory, applied = self.coach_api.store.upsert_memory(
                "local", key, body.get("value") if body.get("value") is not None else {},
                kind=str(body.get("kind") or "preference"),
                source=str(body.get("source") or "user"),
                scope=str(body.get("scope") or "ongoing"))
            return {"memory": memory, "applied": applied}
        if segments == ["coach", "memories", "forget"]:
            key = str((body or {}).get("key") or "").strip()
            if not key:
                raise GameError("遗忘记忆需要 key")
            return {"memory": self.coach_api.store.forget_memory("local", key)}
        if segments == ["coach", "goals"]:
            return self._create_coach_goal(body)
        if len(segments) == 4 and segments[:2] == ["coach", "goals"] \
                and segments[3] == "complete":
            return {"goal": self.coach_api.store.update_learning_goal(
                segments[2], status="completed")}
        if segments == ["coach"]:
            return self._coach(body)
        if segments == ["coach", "sessions", "new"]:
            scope = body.get("scope") if isinstance(body.get("scope"), dict) else {}
            return {"session": self.coach.create({key: value.strip() for key, value in scope.items()
                                                  if isinstance(value, str) and value.strip()})}
        if segments == ["coach", "sessions", "rename"]:
            return {"session": self.coach.rename(body.get("id"), body.get("title"))}
        if segments == ["coach", "sessions", "delete"]:
            return self.coach.delete(body.get("id"))
        if segments == ["coach", "agent"]:
            return self._coach_agent(body)
        if segments == ["comment"]:
            return self._comment(body)
        raise GameError("未知的工作台请求")
