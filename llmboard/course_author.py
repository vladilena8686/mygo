"""课程自动创作 (§10): CourseSpec、大纲、素材、棋理验证、页面编写、教学审查、发布与局部修订。

对应设计稿 docs/coach-harness-upgrade.md:
- §10.1 CourseSpec: 目标知识点、学习者摘要引用、先修要求、页数/课时范围、
  素材来源策略、通过条件与生成配置;
- §10.2 七阶段与关口: 目标解析 -> 大纲 -> 素材 -> 棋理验证 -> 页面编写 -> 教学审查 -> 发布。
  每阶段有通过条件; 内容审查输出 issue_id / slide_id / severity / evidence_ref / suggested_fix;
  达不到发布条件的草稿保存为 needs_review;
- §10.3 LLM 可以提交布局、行棋方、规则、教学目标与参考变化, 先作为候选素材,
  由确定性验证器读实际棋盘算事实后再进课件。

职责分工:
- 正式写作由内置 Coach 的 ModelCourseDrafter 完成；离线实现只用于显式测试／演示;
- 关口 (棋理验证、教学审查) 是确定性的: 读实际棋盘算事实, 核对课件声明;
- 课件声明的事实与棋盘不符时以棋盘为准, 并留一条 warning; 非法坐标与非法变化直接判错;
- 发布走 course_store 的版本化落盘, 已发布版本不可原地改写, 修订形成新版本。
"""

import copy
import json
import re
import time

from . import life
from .coach_store import CoachError, now_ts, sha256_text
from .course_store import (COMPLETION_KINDS, MAX_VARIATION_LEN, SLIDE_TYPES,
                           TEACHING_ACTIONS, CourseBundle)
from .evidence import attach_evidence, material_level
from .game import BLACK, EMPTY, LETTERS, WHITE, Board, Game, parse_coord, vertex_to_human
from .learning_store import PASS_RULE

__all__ = ["CourseAuthor", "CourseSpec", "CourseDrafter", "ModelCourseDrafter",
           "TemplateCourseDrafter", "verify_materials", "review_deck", "normalize_deck",
           "material_from_layout", "redact_answers", "STAGES", "DEFAULT_SLIDE_RANGE",
           "MAX_NARRATION_CHARS", "MIN_HINTS", "REVISION_OPERATIONS", "IssueLog",
           "author_output_cap", "normalize_blueprint", "check_derivation_plan",
           "blueprint_repair_operations", "apply_blueprint_fallback",
           "blueprint_ready_steps", "blueprint_dependents",
           "invalidate_blueprint_steps", "derive_blueprint_from_outline",
           "bind_blueprint_pages", "ensure_blueprint_coverage",
           "BLUEPRINT_BOARD_FEATURES", "BLUEPRINT_STEP_STATUSES"]


def author_output_cap(effort):
    """单次作者调用的输出 token 上限 (不是整单上限)。

    推理文本也算进输出额度: max 强度下光推理就能吃掉上万 token, 再加整份
    JSON 很容易撞线 (真实运行里大纲阶段在 24000 上限被截断过), 所以按强度
    给足单次额度; 整单累计多少由 Run 的 max_total_tokens/max_model_calls
    约束 (见 create_task), 一门课通常分多批调用、合计十几万 token。
    截断重试时额度还会翻倍 (见 ModelCourseDrafter._ask)。
    """
    return {"high": 48000, "xhigh": 48000, "max": 64000}.get(
        str(effort or "").strip().lower(), 32000)


AUTHOR_MAX_TOTAL_TOKENS = 8_000_000   # 整单累计上限 (新增输入+输出), 原 2M 的 4 倍
AUTHOR_MAX_MODEL_CALLS = 320          # 整单调用次数上限, 原 80 的 4 倍
AUTHOR_BATCH_SLIDES = 3               # 素材/页面分批生成的每批页数, 压单次输出体积

# §10.2 的七个阶段
STAGES = ("spec", "outline", "materials", "verification", "deck", "review", "publish")

# §10.1: 默认吃子微课建议 6 到 8 页
DEFAULT_SLIDE_RANGE = (6, 8)

# 教学审查的硬指标
MAX_NARRATION_CHARS = 300
MIN_HINTS = 2

# §9 的局部修订操作
REVISION_OPERATIONS = ("edit_slide", "replace_demo", "add_exercise", "rewrite_narration")

COLORS = {"b": BLACK, "w": WHITE}

# 基础死活主题: 命中这些知识点或标题/目标里的死活字眼时, 课程必须走证据关口。
LIFE_CONCEPTS = {"eyes", "eye", "true-eye", "false-eye", "life-and-death",
                 "two-eyes", "eye-destruction", "alive-by-two-eyes"}


def _is_life_topic(spec):
    if set(spec.concept_ids) & LIFE_CONCEPTS:
        return True
    text = f"{spec.title} {spec.goal}"
    return any(word in text for word in ("死活", "真眼", "假眼", "两只眼", "两个独立眼"))


# --------------------------------------------------------------- 问题清单 ---

SEVERITY_ALIASES = {"error": "error", "high": "error", "critical": "error",
                    "blocker": "error", "fatal": "error", "major": "error",
                    "warning": "warning", "medium": "warning", "low": "warning",
                    "minor": "warning", "info": "warning", "note": "warning"}


def _severity(value):
    """把各种严重度写法折成 error / warning 两级。"""
    key = str(value or "").strip().lower()
    return SEVERITY_ALIASES.get(key, "error")


class IssueLog:
    """§10.2 的问题清单: issue_id / slide_id / severity / evidence_ref / suggested_fix。

    target_text 是可选的补充: 指出必须从页面里去掉的内容 (比如泄题的答案坐标),
    修订环节靠它把"哪里不对"变成"改成什么"。
    """

    def __init__(self, prefix="issue"):
        self.prefix = prefix
        self.items = []

    def add(self, slide_id, severity, evidence_ref, suggested_fix, target_text=None,
            code=None):
        item = {"issue_id": f"{self.prefix}-{len(self.items) + 1:02d}",
                "slide_id": slide_id or "",
                "severity": severity,
                "evidence_ref": evidence_ref or "",
                "suggested_fix": suggested_fix or ""}
        if code:
            # 稳定问题码 (turn_mismatch 等): 供同一规则在验证/预览/发布间对齐,
            # 只在显式给出时落盘, 不改既有问题的字段形状。
            item["code"] = str(code)
        if target_text:
            item["target_text"] = [str(value) for value in target_text]
        self.items.append(item)
        return item

    def error(self, slide_id, evidence_ref, suggested_fix, target_text=None, code=None):
        return self.add(slide_id, "error", evidence_ref, suggested_fix, target_text,
                        code=code)

    def warn(self, slide_id, evidence_ref, suggested_fix, target_text=None, code=None):
        return self.add(slide_id, "warning", evidence_ref, suggested_fix, target_text,
                        code=code)

    def errors(self):
        return [item for item in self.items if item.get("severity") == "error"]

    def warnings(self):
        return [item for item in self.items if item.get("severity") == "warning"]

    def extend(self, items, prefix_map=None):
        """把模型或别处给的问题并进来, 字段对齐后重新编号。

        模型的审查员习惯用 high/medium/low 表示严重度, 这里统一折成
        error/warning 两级: 折成 error 的才会挡住发布并进入修订回路。
        """
        for item in items or []:
            if not isinstance(item, dict):
                continue
            target_text = item.get("target_text")
            if not isinstance(target_text, (list, tuple)):
                target_text = [target_text] if target_text else None
            self.add(item.get("slide_id") or "", _severity(item.get("severity")),
                     item.get("evidence_ref") or item.get("detail") or "",
                     item.get("suggested_fix") or "", target_text)


# --------------------------------------------------------------- CourseSpec ---

class CourseSpec:
    """§10.1 的生成任务输入。"""

    def __init__(self, course_id="", title="", goal="", concept_ids=None,
                 prerequisites=None, learner_summary_ref="", slide_count=None,
                 slide_range=None, material_policy=None, pass_rule=None,
                 generation_config=None, evidence_required=False):
        self.course_id = str(course_id or "").strip()
        self.title = str(title or "").strip()
        self.goal = str(goal or "").strip()
        self.concept_ids = [str(item).strip() for item in (concept_ids or []) if str(item).strip()]
        self.prerequisites = [str(item).strip() for item in (prerequisites or [])
                              if str(item).strip()]
        self.learner_summary_ref = str(learner_summary_ref or "").strip()
        self.slide_count = int(slide_count) if slide_count else 0
        low, high = slide_range or DEFAULT_SLIDE_RANGE
        self.slide_range = (int(low), int(high))
        self.material_policy = dict(material_policy or {})
        self.pass_rule = dict(pass_rule) if pass_rule is not None else dict(PASS_RULE)
        self.generation_config = dict(generation_config or {})
        self.evidence_required = bool(evidence_required)

    # -- 序列化 ------------------------------------------------------
    def to_dict(self):
        return {
            "schema": "llmboard.course-spec.v1",
            "course_id": self.course_id,
            "title": self.title,
            "goal": self.goal,
            "concept_ids": list(self.concept_ids),
            "prerequisites": list(self.prerequisites),
            "learner_summary_ref": self.learner_summary_ref,
            "slide_count": self.slide_count,
            "slide_range": list(self.slide_range),
            "material_policy": dict(self.material_policy),
            "pass_rule": dict(self.pass_rule),
            "generation_config": dict(self.generation_config),
            "evidence_required": bool(self.evidence_required),
        }

    @classmethod
    def from_dict(cls, data):
        data = data or {}
        return cls(course_id=data.get("course_id") or "", title=data.get("title") or "",
                   goal=data.get("goal") or "", concept_ids=data.get("concept_ids") or [],
                   prerequisites=data.get("prerequisites") or [],
                   learner_summary_ref=data.get("learner_summary_ref") or "",
                   slide_count=data.get("slide_count") or 0,
                   slide_range=data.get("slide_range") or DEFAULT_SLIDE_RANGE,
                   material_policy=data.get("material_policy") or {},
                   pass_rule=data.get("pass_rule") or PASS_RULE,
                   generation_config=data.get("generation_config") or {},
                   evidence_required=bool(data.get("evidence_required")))

    def merge(self, patch):
        """把 Drafter 补写的部分并进来 (空值不覆盖)。"""
        patch = patch or {}
        for key in ("title", "goal", "learner_summary_ref"):
            value = patch.get(key)
            if value:
                setattr(self, key, str(value).strip())
        for key in ("concept_ids", "prerequisites"):
            value = patch.get(key)
            if value:
                setattr(self, key, [str(item).strip() for item in value if str(item).strip()])
        count = _as_int(patch.get("slide_count"))
        if count:
            self.slide_count = count
        span = patch.get("slide_range")
        if isinstance(span, (list, tuple)) and len(span) >= 2:
            low, high = _as_int(span[0]), _as_int(span[1])
            if low and high and low <= high:
                self.slide_range = (low, high)
        if "evidence_required" in patch:
            self.evidence_required = bool(patch.get("evidence_required"))
        for key in ("material_policy", "pass_rule", "generation_config"):
            value = patch.get(key)
            if isinstance(value, dict) and value:
                merged = dict(getattr(self, key))
                merged.update(value)
                setattr(self, key, merged)
        return self

    # -- 关口 --------------------------------------------------------
    def validate(self, log=None):
        """§10.2 目标解析的通过条件: 目标、先修、学习者范围与评价方式明确。"""
        log = log or IssueLog()
        if not self.goal:
            log.error("", "CourseSpec 缺少学习目标", "补上这节课要学生学会什么")
        if not self.title:
            log.warn("", "CourseSpec 缺少课程标题", "给课程起一个学生能看懂的标题")
        if not self.concept_ids:
            log.error("", "CourseSpec 没有目标知识点", "写出这节课要练的知识点")
        low, high = self.slide_range
        if low < 2 or high < low:
            log.error("", f"页数范围不合法: {low}-{high}", "页数范围至少 2 页, 上限由课程规格(短课/标准课/专题课)决定")
        if not self.pass_rule.get("kind"):
            log.error("", "CourseSpec 没有通过条件", "沿用首版规则: 至少两道不同棋形的独立检查, "
                                                    "其中包含一道未见迁移题")
        if not self.material_policy:
            self.material_policy = {"source": "llm", "reuse": []}
        return log


# --------------------------------------------------------------- 素材构造 ---

def _human_to_sgf(coord, size):
    """人类坐标 (D6) -> SGF 坐标 (dd)。"""
    try:
        vertex = parse_coord(coord, size)
    except Exception:                      # noqa: BLE001
        return ""
    if vertex is None:
        return ""
    x, y = vertex
    return chr(97 + x) + chr(97 + y)


def _as_int(value, default=None):
    """模型给的数字不可信: 能转就转, 不能转就退回默认值。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value.strip():
        try:
            return int(float(value.strip()))
        except ValueError:
            return default
    return default


def _as_text(value, default=""):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    return default


def _as_json(value):
    """模型偶尔把嵌套对象/数组写成 JSON 字符串; 解析失败时保留原值交给校验。

    只在字符串以 { 或 [ 开头时尝试, 普通文本 (SGF、指令) 不受影响。
    """
    if isinstance(value, str):
        text = value.strip()
        if text.startswith(("{", "[")):
            try:
                return json.loads(text)
            except ValueError:
                return value
    return value


def material_from_intent(intent):
    """§10.3: 按教学意图造局面。

    写手只说"哪块棋、什么颜色、留哪几口气", 围子由服务端按规则摆出来:
    先放目标棋块, 再把它的每个相邻空点填上对手 (留出来的气除外)。
    这样模型不用手数围子, 局面也不会算错。

    兜底: 目标棋块必须至少留一口气 —— 0 气的棋块在盘上不存在。
    """
    intent = _as_json(intent)
    if not isinstance(intent, dict):
        intent = {}
    size = _as_int(intent.get("size"), 9) or 9
    if not 2 <= size <= 19:
        size = 9
    color = _as_text(intent.get("color") or "w").lower()
    if color not in ("b", "w"):
        color = "w"
    opponent = "w" if color == "b" else "b"
    group = []
    for item in (intent.get("group") or []):
        coord = _as_text(item).upper()
        if coord:
            group.append(coord)
    if not group:
        coord = _as_text(intent.get("coord")).upper()
        if coord:
            group.append(coord)
    stones = {"b": [], "w": []}
    placed = set()
    for coord in group:
        try:
            vertex = parse_coord(coord, size)
        except Exception:                    # noqa: BLE001
            continue
        if vertex is None:
            continue
        stones[color].append(coord)
        placed.add(vertex)
    # 目标棋块周围: 除了要留的气, 其余空点都填上对手。
    # 目标子按相邻关系分组: 每个棋块至少要有一口气, 否则盘上会出现 0 气的棋块。
    blocks = []
    for vertex in sorted(placed):
        for block in blocks:
            if any(abs(vertex[0] - other[0]) + abs(vertex[1] - other[1]) == 1
                   for other in block):
                block.append(vertex)
                break
        else:
            blocks.append([vertex])
    ring = []
    candidates = []
    for block in blocks:
        block_points = []
        for (x, y) in block:
            for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if not (0 <= nx < size and 0 <= ny < size):
                    continue
                if (nx, ny) in placed:
                    continue
                coord = LETTERS[nx] + str(size - ny)
                if coord not in block_points:
                    block_points.append(coord)
                if coord not in ring:
                    ring.append(coord)
        candidates.append(sorted(block_points))
    # 模型写的气口必须真的挨着目标棋块, 不挨着的按没写处理。
    keep = {_as_text(item).upper() for item in (intent.get("liberties") or []) if _as_text(item)}
    keep = {item for item in keep if item in ring}
    for block_points in candidates:
        if not block_points:
            continue
        if not any(item in keep for item in block_points):
            keep.add(block_points[0])       # 兜底: 这个棋块至少留一口气
    stones[opponent].extend([coord for coord in ring if coord not in keep])
    # 额外的棋子 (第二块棋之类)
    extra = intent.get("stones") or {}
    if isinstance(extra, dict):
        for key in ("b", "w"):
            for item in (extra.get(key) or []):
                coord = _as_text(item).upper()
                if coord and coord not in stones[key] and coord not in stones[
                        "w" if key == "b" else "b"]:
                    stones[key].append(coord)
    turn = _as_text(intent.get("turn") or opponent).lower()
    if turn not in ("b", "w"):
        turn = opponent
    return material_from_layout({"size": size, "turn": turn, "stones": stones,
                                 "rules": intent.get("rules") or "Chinese"})


def material_from_layout(layout):
    """§10.3: 用布局生成素材 (棋子用人类坐标, 由服务端拼 SGF)。

    layout = {"size": 9, "turn": "w", "rules": "Chinese",
              "stones": {"b": ["D6"], "w": ["C5", "E5", "D4"]}}
    """
    layout = _as_json(layout)
    if not isinstance(layout, dict):
        layout = {}
    size = _as_int(layout.get("size"), 9) or 9
    if not 2 <= size <= 19:
        size = 9
    stones = _as_json(layout.get("stones")) or {}
    if not isinstance(stones, dict):
        stones = {}
    black = [_as_text(item).upper() for item in (stones.get("b") or []) if _as_text(item)]
    white = [_as_text(item).upper() for item in (stones.get("w") or []) if _as_text(item)]
    rules = str(layout.get("rules") or "Chinese").strip() or "Chinese"
    black_sgf = [_human_to_sgf(coord, size) for coord in black]
    white_sgf = [_human_to_sgf(coord, size) for coord in white]
    black_sgf = [item for item in black_sgf if item]
    white_sgf = [item for item in white_sgf if item]
    text = "(;GM[1]FF[4]SZ[%d]KM[0]RU[%s]" % (size, rules)
    if black_sgf:
        text += "AB" + "".join("[%s]" % item for item in black_sgf)
    if white_sgf:
        text += "AW" + "".join("[%s]" % item for item in white_sgf)
    text += ")"
    return text


def _derive_turn(board, targets, variations):
    """提子变化的行棋方只能是对方。

    目标棋块被围住时, 是在它最后一口气上由对方提子; 行棋方跟被围的棋块同色,
    这一手就是自己堵自己的气, 提不到任何子。模型常把这两种颜色写反,
    这里按棋理定死。
    """
    if board is None:
        return ""
    groups = _target_liberties(board, targets)
    if not groups:
        return ""
    group = groups[0]
    liberties = set(group["liberties"])
    if not liberties:
        return ""
    opponent = "w" if group["color"] == "b" else "b"
    for variation in variations or []:
        moves = variation.get("moves") or []
        if not moves:
            continue
        if _as_text(moves[0]).upper() in liberties:
            return opponent
    return ""


def _material_board(sgf_text):
    """读出素材的局面 (只读)。"""
    try:
        game = Game.from_sgf(sgf_text)
        game.goto_end()
        board, _meta = game.replay()
        return board
    except Exception:                        # noqa: BLE001
        return None


def _target_liberties(board, targets):
    """目标棋块在盘上的气点 (按气数从少到多排)。"""
    out = []
    for name in sorted(targets or {}):
        target = (targets or {})[name] or {}
        coord = _as_text(target.get("coord")).upper()
        if not coord:
            continue
        try:
            vertex = parse_coord(coord, board.size)
        except Exception:                    # noqa: BLE001
            continue
        if vertex is None:
            continue
        stones, libs = board.chain(vertex[0], vertex[1])
        entry = {"name": name, "coord": coord,
                 "color": "b" if board.grid[vertex[1]][vertex[0]] == BLACK else "w",
                 "stones": sorted(vertex_to_human(point, board.size) for point in stones),
                 "liberties": sorted(vertex_to_human(point, board.size) for point in libs)}
        if entry not in out:
            out.append(entry)
    out.sort(key=lambda item: len(item["liberties"]))
    return out


def _align_variation_moves(board, targets, variations):
    """变化的落子对齐到真实气点。

    模型写的首手常常落在已有子上 (那里根本不能下), 或者落在气口旁边。
    这里按实际棋盘把它改到气点上, 并按该棋块的气数重算提子数。
    """
    if board is None or not variations:
        return variations, []
    groups = _target_liberties(board, targets)
    if not groups:
        return variations, []
    notes = []
    for variation in variations:
        moves = variation.get("moves") or []
        if not moves:
            continue
        # 题库采用的变化 (bank-*) 是校对过的正解主线, 首手故意可能不在目标组气口上
        # (枷吃正解下在斜角而非直接堵气), 按气口对齐会把它改坏 —— 跳过。
        if str(variation.get("variation_id") or "").startswith("bank-"):
            continue
        first = _as_text(moves[0]).upper()
        matched = None
        for group in groups:
            if first in group["liberties"]:
                matched = group
                break
        if matched is None:
            matched = groups[0]
            if not matched["liberties"]:
                continue
            variation["moves"] = [matched["liberties"][0]] + [
                _as_text(item).upper() for item in moves[1:]]
            notes.append(f"变化 {variation.get('variation_id')} 的首手 {first} 不在气口上, "
                         f"已改到 {matched['liberties'][0]}")
        # 提子数能重放就算准: 合法变化按实际棋盘重放一遍数提子 (多步变化在
        # 最后一步才提子时, 按气数估算会算错); 落子不合法则留待验证器判错。
        expect = _replay_captures(board, matched, variation.get("moves") or [])
        if expect is None:
            expect = len(matched["stones"]) if len(matched["liberties"]) == 1 else 0
        if variation.get("expect_captures") != expect:
            variation["expect_captures"] = expect
            notes.append(f"变化 {variation.get('variation_id')} 的提子数按实际棋盘改成 {expect}")
    return variations, notes


def _replay_captures(board, group, moves):
    """从棋盘出发重放一串着法 (目标方对手先行), 返回总提子数; 不合法返回 None。"""
    play_color = WHITE if group.get("color") == "b" else BLACK
    work = _copy_board(board)
    captured = 0
    for coord in moves:
        try:
            vertex = parse_coord(_as_text(coord).upper(), work.size)
        except Exception:                    # noqa: BLE001
            return None
        if vertex is None:
            play_color = WHITE if play_color == BLACK else BLACK
            continue
        try:
            captured += len(work.play(play_color, vertex[0], vertex[1]))
        except Exception:                    # noqa: BLE001
            return None
        play_color = WHITE if play_color == BLACK else BLACK
    return captured


def _color_code(value):
    """颜色写法归一: black/white/黑/白 等写法统一成 b/w (模型常写全词)。"""
    text = str(value or "").strip().lower()
    if text in ("b", "black", "黑", "黑棋", "黑方"):
        return "b"
    if text in ("w", "white", "白", "白棋", "白方"):
        return "w"
    return text


def _normalize_material(raw, index):
    """把模型给的素材整理成 CourseBundle 的素材结构。"""
    raw = _as_json(raw)
    if not isinstance(raw, dict):
        raw = {}
    raw = dict(raw)
    material_id = _as_text(raw.get("material_id")) or f"board-{index:02d}"
    turn = _color_code(raw.get("turn"))
    if turn not in ("b", "w"):
        turn = ""
    # intent 优先: 局面由服务端按规则造, 比模型手写的 sgf 可靠。
    intent = _as_json(raw.get("intent"))
    if not isinstance(intent, dict):
        intent = {}
    sgf = ""
    if intent:
        sgf = material_from_intent(intent)
    if not sgf:
        sgf = _as_text(raw.get("sgf"))
    if not sgf:
        sgf = material_from_layout(raw)
    targets = {}
    if intent and (intent.get("coord") or intent.get("group")):
        name = _as_text(intent.get("target_name")) or "group-target"
        coord = _as_text(intent.get("coord")).upper()
        if not coord and intent.get("group"):
            group = _as_json(intent.get("group"))
            if isinstance(group, (list, tuple)) and group:
                coord = _as_text(group[0]).upper()
        if coord:
            targets[name] = {"coord": coord,
                             "color": _color_code(intent.get("color"))}
    raw_targets = _as_json(raw.get("targets")) or {}
    if isinstance(raw_targets, dict):
        target_items = list(raw_targets.items())
    elif isinstance(raw_targets, (list, tuple)):
        target_items = [(None, item) for item in raw_targets]
    else:
        target_items = []
    for index, (name_hint, item) in enumerate(target_items, 1):
        item = _as_json(item)
        if isinstance(item, str):
            name, coord, color = _as_text(name_hint) or f"group-{index:02d}", item, ""
        elif isinstance(item, dict):
            item = dict(item)
            name = _as_text(name_hint or item.get("name") or item.get("target_id"))
            coord = _as_text(item.get("coord"))
            color = _color_code(item.get("color"))
            if not name:
                name = f"group-{index:02d}"
        else:
            continue
        if not coord:
            continue
        # intent 摆出来的局面是准的: 目标名一样时不许模型改坐标。
        if name in targets and targets[name].get("coord"):
            continue
        targets[name] = {"coord": coord, "color": color}
    notes = []
    raw_notes = _as_json(raw.get("notes")) or []
    if isinstance(raw_notes, dict):
        raw_notes = list(raw_notes.values())
    if not isinstance(raw_notes, (list, tuple)):
        raw_notes = []
    for index, item in enumerate(raw_notes, 1):
        if not isinstance(item, dict):
            continue
        note_id = _as_text(item.get("note_id")) or f"note-{index:02d}"
        notes.append({"note_id": note_id, "coord": _as_text(item.get("coord")),
                      "text": _as_text(item.get("text"))})
    variations = []
    raw_variations = _as_json(raw.get("variations")) or []
    if isinstance(raw_variations, dict):
        raw_variations = list(raw_variations.values())
    if not isinstance(raw_variations, (list, tuple)):
        raw_variations = []
    for index, item in enumerate(raw_variations, 1):
        if not isinstance(item, dict):
            continue
        variation_id = _as_text(item.get("variation_id")) or f"variation-{index:02d}"
        raw_moves = item.get("moves") or []
        if not isinstance(raw_moves, (list, tuple)):
            raw_moves = [raw_moves]
        moves = [_as_text(move).upper() for move in raw_moves if _as_text(move)]
        entry = {"variation_id": variation_id, "moves": moves}
        captures = _as_int(item.get("expect_captures"))
        if captures is not None:
            entry["expect_captures"] = captures
        if item.get("intent"):
            entry["intent"] = _as_text(item.get("intent"))
        variations.append(entry)
    adjustments = []
    board = _material_board(sgf)
    # 目标颜色按棋盘事实纠正: 坐标上实际是什么颜色就写什么 (模型写错颜色
    # 不该反复弹回验证回路消耗轮次; 纠正以 adjustments 明示)。
    if board is not None:
        for target_name, target in targets.items():
            try:
                point = parse_coord(str(target.get("coord") or ""), board.size)
            except Exception:                        # noqa: BLE001
                continue
            if point is None:
                continue
            stone = board.grid[point[1]][point[0]]
            if stone == EMPTY:
                continue
            actual = "b" if stone == BLACK else "w"
            declared = str(target.get("color") or "").strip().lower()
            if declared and declared != actual:
                adjustments.append(
                    f"目标 {target_name} 颜色原写 {declared}, 按棋盘改为 {actual}")
            target["color"] = actual
    variations, align_notes = _align_variation_moves(board, targets, variations)
    adjustments.extend(align_notes)
    body = {"material_id": material_id, "sgf": sgf, "turn": turn,
            "targets": targets, "notes": notes, "variations": variations}
    # 行棋方按棋理定死: 提子的一手必须是对方下的。
    derived = _derive_turn(board, targets, variations)
    if derived:
        if turn and turn != derived:
            adjustments.append(f"行棋方原写成 {turn}, 但这一手是 {derived} 方在气口上提子, 已改正")
        turn = derived
    if not turn:
        turn = "b"
    body["turn"] = turn
    if adjustments:
        body["adjustments"] = adjustments
    if raw.get("goal"):
        body["goal"] = _as_text(raw.get("goal"))
    if raw.get("source"):
        body["source"] = _as_text(raw.get("source"))
    # 死活声明只保留声明本身 (target/attacker/result); 证据等级由服务端搜索后写入,
    # 写手自报的 evidence 等级不采信, 不往下传。
    claim = raw.get("life")
    if isinstance(claim, dict):
        body["life"] = {
            "target": _as_text(claim.get("target")).upper(),
            "attacker": _as_text(claim.get("attacker")).lower(),
            "result": _as_text(claim.get("result")).lower(),
        }
    return body


# --------------------------------------------------------------- 棋理验证 ---

def verify_materials(materials, evidence_required=False):
    """§10.3 的确定性验证: 读实际棋盘算事实, 核对素材声明。

    evidence_required 打开时 (基础死活), 每份素材还要给出 life 声明
    (target/attacker/result), 服务端用有限搜索核对: 搜索结论与声明一致才把
    证据等级写成 proven, 否则记 draft 并进修订回路。等级只由服务端写。

    返回 {"schema", "status", "checks", "issues", "facts"}; facts 是各素材的真实事实,
    后面写课件时以它为准。
    """
    log = IssueLog("mat-issue")
    checks = []
    facts = {}

    def check(name, ok, detail="", material_id=""):
        checks.append({"check": name, "status": "pass" if ok else "fail",
                       "material_id": material_id, "detail": detail})
        return ok

    for material_id in sorted(materials or {}):
        material = materials[material_id] or {}
        sgf_text = str(material.get("sgf") or "")
        if not sgf_text:
            check("material_schema", False, "素材没有 SGF", material_id)
            log.error("", f"素材 {material_id} 没有可用的局面", "补上 sgf 或用 stones 布局生成")
            continue
        try:
            game = Game.from_sgf(sgf_text)
            game.goto_end()
            board, _meta = game.replay()
        except Exception as exc:            # noqa: BLE001
            check("sgf_parse", False, f"SGF 解析失败: {exc}", material_id)
            log.error("", f"素材 {material_id} 的 SGF 解析失败: {exc}",
                      "检查坐标是否在盘内, 例如 9 路盘不能出现 E9 以外的点")
            continue
        check("sgf_parse", True, f"{board.size} 路盘", material_id)
        if not 2 <= board.size <= 19:
            check("board_size", False, f"路数 {board.size} 不在 2-19 之间", material_id)
            log.error("", f"素材 {material_id} 的路数 {board.size} 不支持",
                      "改用 9 路或 19 路棋盘")

        turn = str(material.get("turn") or "b").strip().lower()
        color = COLORS.get(turn, BLACK)
        material_facts = {"size": board.size, "turn": turn, "targets": {},
                          "board": board_text(board)}

        for name in sorted((material.get("targets") or {})):
            target = (material.get("targets") or {})[name] or {}
            coord = str(target.get("coord") or "").strip()
            try:
                vertex = parse_coord(coord, board.size)
            except Exception:               # noqa: BLE001
                vertex = None
                check("target_coord", False, f"坐标不合法: {coord}", material_id)
                log.error("", f"素材 {material_id} 的目标 {name} 坐标不合法: {coord}",
                          "改成盘内的坐标, 例如 D6")
                continue
            if vertex is None:
                check("target_coord", False, f"坐标不能是虚手: {coord}", material_id)
                log.error("", f"素材 {material_id} 的目标 {name} 用了虚手坐标",
                          "目标必须落在盘内的一个交叉点上")
                continue
            x, y = vertex
            if board.grid[y][x] == EMPTY:
                check("target_coord", False, f"{coord} 上没有棋子", material_id)
                log.error("", f"素材 {material_id} 的目标 {name} 指向空点 {coord}",
                          "把目标改到棋块上, 或在布局里补上这颗子")
                continue
            check("target_coord", True, f"{name} -> {coord}", material_id)
            stones, libs = board.chain(x, y)
            stone_color = "b" if board.grid[y][x] == BLACK else "w"
            material_facts["targets"][name] = {
                "coord": coord,
                "color": stone_color,
                "stones": sorted(vertex_to_human(point, board.size) for point in stones),
                "liberties": sorted(vertex_to_human(point, board.size) for point in libs),
                "liberty_count": len(libs),
                "stone_count": len(stones),
                "in_atari": len(libs) == 1,
            }
            if target.get("color") and str(target["color"]).lower() != stone_color:
                check("target_color", False,
                      f"{coord} 的颜色是 {stone_color}, 素材写的是 {target['color']}", material_id)
                log.warn("", f"素材 {material_id} 的目标 {name} 颜色写错了 ({coord})",
                         f"按棋盘改成 {stone_color}")
            if not libs:
                check("target_liberty", False, f"{coord} 的棋块一口气都没有", material_id)
                log.error("", f"素材 {material_id} 的目标 {name} ({coord}) 一口气都没有, "
                              "盘上不会出现 0 气的棋块",
                          "在 intent.liberties 里留一口气, 服务端会把围子松开")

        for variation in material.get("variations") or []:
            variation_id = variation.get("variation_id") or "(未命名)"
            moves = variation.get("moves") or []
            if len(moves) > MAX_VARIATION_LEN:
                check("variation_length", False,
                      f"变化 {variation_id} 有 {len(moves)} 手, 超过 {MAX_VARIATION_LEN} 手", material_id)
                log.error("", f"素材 {material_id} 的变化 {variation_id} 太长 "
                              f"({len(moves)} 手)", f"压到 {MAX_VARIATION_LEN} 手以内")
                continue
            play_board = _copy_board(board)
            play_color = color
            first_side = "b" if play_color == BLACK else "w"
            captured = 0
            ok = True
            for coord in moves:
                try:
                    vertex = parse_coord(coord, play_board.size)
                except Exception:           # noqa: BLE001
                    vertex = None
                if vertex is None:
                    play_color = WHITE if play_color == BLACK else BLACK
                    continue
                try:
                    captured += len(play_board.play(play_color, vertex[0], vertex[1]))
                except Exception as exc:     # noqa: BLE001
                    check("variation_moves", False,
                          f"变化 {variation_id} 的落子不合法: {coord} ({exc})", material_id)
                    hint = _liberty_hint(material_facts)
                    log.error("", f"素材 {material_id} 的变化 {variation_id} 落子不合法: {coord}"
                              + (f"; {hint}" if hint else ""),
                              "按当前局面重新算这一手")
                    ok = False
                    break
                play_color = WHITE if play_color == BLACK else BLACK
            if not ok:
                continue
            check("variation_moves", True, f"变化 {variation_id} 合法", material_id)
            expect = _as_int(variation.get("expect_captures"))
            if expect is not None and expect != captured:
                check("variation_captures", False,
                      f"变化 {variation_id} 实际提子 {captured} 子, 写的是 {expect}", material_id)
                hint = _liberty_hint(material_facts)
                # 行棋方取这一手开始前的颜色: 回放时 play_color 已经翻过了。
                side = _same_side_hint(material_facts, first_side, moves)
                log.error("", f"素材 {material_id} 的变化 {variation_id} 提子数写错了 "
                              f"(实际 {captured})" + (f"; {hint}" if hint else "")
                              + (f"; {side}" if side else ""),
                              "按棋盘重算提子数")
            else:
                check("variation_captures", True, f"变化 {variation_id} 提子 {captured} 子", material_id)

        for note in material.get("notes") or []:
            coord = str(note.get("coord") or "").strip()
            if not coord:
                continue
            try:
                vertex = parse_coord(coord, board.size)
            except Exception:               # noqa: BLE001
                vertex = None
                ok = False
            if vertex is None and not str(coord).lower() in ("pass", ""):
                check("note_coord", False, f"批注坐标不合法: {coord}", material_id)
                log.warn("", f"素材 {material_id} 的批注 {note.get('note_id')} 坐标不合法",
                         "改成盘内坐标")
            else:
                check("note_coord", True, f"批注 {note.get('note_id')} 坐标可用", material_id)

        if evidence_required:
            _verify_life_evidence(material, material_facts, board, material_id, check, log,
                                  game=game)

        facts[material_id] = material_facts

    status = "ready" if not log.errors() else "needs_review"
    return {"schema": "llmboard.material-verification.v1",
            "status": status, "checks": checks, "issues": log.items, "facts": facts}


def _verify_life_evidence(material, material_facts, board, material_id, check, log,
                          game=None):
    """基础死活证据关口 (v2, 方案 §7): 写手声明构造结构化命题, 证书核验通过
    才给 proven。

    - 声明 (target/attacker/result) 是写手的主张: 缺失 result 时服务端只把
      搜索结果放进 facts 供修订参考, 等级保持 draft 并记 error —— 不再把
      缺失声明默认改成搜索器答案 (旧 derived 路径已移除);
    - dead -> force_clean_capture 命题, alive -> force_stable_life 命题;
    - 规则/历史/行棋方取素材 Game 与声明 turn (不硬编码攻方先行);
    - proven 必须同时有已核验证书 (problem_hash 绑定到本题面)。
    """
    for target in (material_facts.get("targets") or {}).values():
        report = life.eye_report(board, target.get("coord"))
        if report:
            target["eyes"] = report["eyes"]
            target["true_eyes"] = report["true_eyes"]
            target["false_eyes"] = report["false_eyes"]
            target["alive_by_eyes"] = report["alive_by_eyes"]
            target["pass_alive"] = report["pass_alive"]
    claim = material.get("life") if isinstance(material.get("life"), dict) else {}
    targets = material_facts.get("targets") or {}
    first = targets[sorted(targets)[0]] if targets else {}
    target_coord = str(claim.get("target") or first.get("coord") or "").strip().upper()
    # 目标颜色以棋盘为准 (claims 里的颜色可错); 攻方缺失时由目标色唯一推出
    # 对手方 —— 这是由题面事实决定的字段, 不是搜索答案。
    target_color = str(first.get("color") or "").strip().lower()
    attacker = str(claim.get("attacker") or "").strip().lower()
    if attacker not in ("b", "w"):
        attacker = "w" if target_color == "b" else "b"
    want = str(claim.get("result") or "").strip().lower()
    if not target_coord:
        check("life_proof", False, "素材没有可证明的目标棋块", material_id)
        attach_evidence(material, "draft", life={"result": "unknown", "claimed": want})
        log.error("", f"素材 {material_id} 没有目标棋块, 无法证明死活",
                  "在 targets 里标出要证明的棋块, 并写明 life 声明")
        return
    ko_rule = "simple"
    history = None
    if game is not None:
        from .life_problem import history_of
        ko_rule = game.ko_rule
        hist = history_of(game)
        history = {"hashes": hist["hashes"], "turns": hist["turns"],
                   "_status": "known"}
    to_play = str(material.get("turn") or "").strip().lower() or attacker
    goal_kind = ("force_clean_capture" if want == "dead"
                 else "force_stable_life" if want == "alive"
                 else "force_clean_capture")
    outcome = life.solve(board, target_coord, attacker, goal_kind=goal_kind,
                         to_play=to_play, ko_rule=ko_rule, history=history)
    report = life.eye_report(board, target_coord)
    certificate = outcome.get("certificate_full") or {}
    material_facts["life"] = {
        "target": target_coord, "attacker": attacker, "claimed": want,
        "result": outcome.get("result"),
        "query_verdict": outcome.get("query_verdict"),
        "position_status": outcome.get("position_status"),
        "reason_code": outcome.get("reason_code"),
        "problem_hash": outcome.get("problem_hash"),
        "certificate_hash": certificate.get("hash"),
        "variation": outcome.get("variation") or [],
        "nodes": outcome.get("nodes"), "conditions": outcome.get("conditions") or {},
        "eye_report": report,
    }
    proven = bool(want in ("dead", "alive")
                  and outcome.get("query_verdict") == "proven"
                  and outcome.get("certificate"))
    check("life_proof", proven,
          f"{target_coord} 攻方 {attacker} 命题 {goal_kind} "
          f"verdict={outcome.get('query_verdict')} 状态={outcome.get('position_status')}, "
          f"声明 {want or '(缺失)'}", material_id)
    if not want:
        log.error("", f"素材 {material_id} 缺少 life.result 声明: 服务端搜索为 "
                      f"{outcome.get('query_verdict')}/{outcome.get('result')}, "
                      f"声明缺失不自动升级为 proven",
                  "按教学目标写明 result (dead 或 alive) 后重新证明")
    elif not proven:
        if outcome.get("query_verdict") == "unknown":
            log.error("", f"素材 {material_id} 的死活声明 {want} 未被证明 "
                          f"(reason={outcome.get('reason_code')})",
                      "换一个能在预算内证明的棋形, 或补齐规则/历史/行棋方后重新证明")
        else:
            log.error("", f"素材 {material_id} 的死活声明 {want} 与命题结论 "
                          f"{outcome.get('query_verdict')} 不符",
                      "按 facts.life 的 query_verdict/position_status 改声明或改棋形, "
                      "再重新证明")
    attach_evidence(
        material, "proven" if proven else "draft",
        life={"target": target_coord, "attacker": attacker,
              "result": outcome.get("result"), "claimed": want,
              "query_verdict": outcome.get("query_verdict"),
              "position_status": outcome.get("position_status")},
        certificate=certificate or None,
        certificate_hash=certificate.get("hash"),
        problem_hash=outcome.get("problem_hash"),
        variation=outcome.get("variation") or [],
        conditions=outcome.get("conditions") or {})


def board_text(board):
    """把棋盘画成文本图, 让写手能看见自己摆的子。"""
    size = board.size
    lines = ["   " + " ".join(LETTERS[x] for x in range(size))]
    for y in range(size):
        row = []
        for x in range(size):
            value = board.grid[y][x]
            row.append("X" if value == BLACK else ("O" if value == WHITE else "."))
        lines.append(f"{size - y:2d} " + " ".join(row))
    return "\n".join(lines)


def _liberty_hint(material_facts):
    """把目标棋块的气点写清楚, 写手才知道该往哪里落。"""
    targets = (material_facts or {}).get("targets") or {}
    parts = []
    for name in sorted(targets):
        target = targets[name]
        libs = target.get("liberties") or []
        parts.append(f"{target.get('coord')} 的棋块有 {target.get('liberty_count')} 口气 "
                     f"({', '.join(libs) if libs else '没有'})")
    return "; ".join(parts)


def _same_side_hint(material_facts, play_color, moves):
    """行棋方跟被围的棋块同色时, 这一手提不到子 —— 说清楚错在哪。"""
    targets = (material_facts or {}).get("targets") or {}
    first = _as_text((moves or [None])[0]).upper()
    for target in targets.values():
        if target.get("color") != play_color:
            continue
        liberties = [str(item).upper() for item in (target.get("liberties") or [])]
        if first and first not in liberties:
            continue
        return (f"这一手是{'黑' if play_color == 'b' else '白'}下的, "
                f"但被围的也是{'黑' if play_color == 'b' else '白'}棋 "
                f"({target.get('coord')}), 自己堵自己的气提不到子; "
                f"行棋方要写成对方")
    return ""


def _copy_board(board):
    """复制一个棋盘 (验证变化时不污染原局面)。"""
    clone = Board(board.size)
    for y in range(board.size):
        for x in range(board.size):
            value = board.grid[y][x]
            if value != EMPTY:
                clone.place(value, x, y)
    clone.ko = board.ko
    return clone


# --------------------------------------------------------------- 课件整理 ---

def _default_completion(kind, step_ids):
    if kind == "exercise":
        return {"kind": "answered", "step_ids": list(step_ids)}
    if kind == "prediction":
        return {"kind": "predicted", "step_ids": list(step_ids)}
    if kind == "comparison":
        return {"kind": "compared", "step_ids": list(step_ids)}
    if kind == "recap":
        return {"kind": "viewed", "step_ids": list(step_ids)}
    return {"kind": "viewed_steps", "step_ids": list(step_ids)}


def _ref_number(text):
    """取引用名末尾的数字: n2 / note-2 / v12 -> 2 / 2 / 12。"""
    digits = ""
    for char in reversed(str(text or "")):
        if char.isdigit():
            digits = char + digits
        elif digits:
            break
    return int(digits) if digits else None


def _resolve_target_ref(ref, material, action=""):
    """动作引用统一成裸 id。

    模型常写成 "M1:group-target" 这种"素材:对象"的复合引用, 而课件里一页只
    对应一块棋盘 (board_ref), 引用只需要对象本身。这里按动作类型把引用落到
    素材里真实存在的对象上: 精确匹配 → 尾号数字匹配 → 唯一对象直接用。
    """
    text = _as_text(ref)
    if not text:
        return text
    material = material or {}
    targets = material.get("targets") or {}
    notes = material.get("notes") or []
    variations = material.get("variations") or []
    if action == "show_annotation":
        pool = [item.get("note_id") for item in notes]
    elif action == "play_variation":
        pool = [item.get("variation_id") for item in variations]
    else:
        pool = list(targets.keys())
    pool = [_as_text(item) for item in pool if _as_text(item)]
    names = set(pool) | set(_as_text(key) for key in targets.keys())

    if ":" in text:
        tail = text.split(":", 1)[1].strip()
        if tail and tail in names:
            return tail
    if text in names:
        return text
    # 尾号数字相同的多半是同一个对象 (模型写成 n2, 素材里叫 note-2)。
    number = _ref_number(text)
    if number is not None:
        for item in pool:
            if _ref_number(item) == number:
                return item
    # 素材里只有一条批注时, 指的就是它。
    if action == "show_annotation" and len(pool) == 1:
        return pool[0]
    return text


def normalize_deck(spec, outline, materials, raw, facts, log=None):
    """把 Drafter 写的课件整理成 CourseBundle 的 deck 与 teacher 结构。"""
    log = log or IssueLog("deck-issue")
    raw = raw or {}
    raw_slides = []
    if isinstance(raw.get("slides"), list):
        raw_slides = list(raw["slides"])
    else:
        for lesson in raw.get("lessons") or []:
            for slide in (lesson or {}).get("slides") or []:
                raw_slides.append(slide)
    teacher_raw = raw.get("teacher") or {}
    if isinstance(teacher_raw, dict) and teacher_raw.get("slides"):
        teacher_raw = teacher_raw["slides"]

    outline_map = {}
    for lesson in outline.get("lessons") or []:
        for plan in (lesson or {}).get("slides") or []:
            if plan.get("slide_id"):
                outline_map[plan["slide_id"]] = plan

    slides = []
    teacher_slides = {}
    seen_ids = set()
    for index, item in enumerate(raw_slides, 1):
        item = dict(item or {})
        slide_id = _as_text(item.get("slide_id")) or f"slide-{index:02d}"
        if slide_id in seen_ids:
            slide_id = f"{slide_id}-{index:02d}"
        seen_ids.add(slide_id)
        plan = outline_map.get(slide_id) or {}
        kind = _as_text(item.get("type") or plan.get("type")).lower()
        if kind not in SLIDE_TYPES:
            log.error(slide_id, f"页面类型不合法: {kind or '(空)'}",
                      f"页面类型只能是 {'/'.join(SLIDE_TYPES)} 之一",
                      code="slide_type")
            kind = "concept"
        title = _as_text(item.get("title") or plan.get("title"))
        if not title:
            log.error(slide_id, "页面没有标题", "给这一页起一个标题")
        narration = _as_text(item.get("narration") or item.get("script"))
        board_ref = _as_text(item.get("board_ref") or item.get("material_id"))
        if board_ref and board_ref not in materials:
            log.error(slide_id, f"引用的素材不存在: {board_ref}",
                      "改用已生成的素材 id, 或在素材阶段补上这块棋盘",
                      code="material_ref")
            board_ref = ""
        steps = []
        raw_steps = item.get("steps") or []
        if not isinstance(raw_steps, (list, tuple)):
            raw_steps = []
        for step_index, step in enumerate(raw_steps, 1):
            if not isinstance(step, dict):
                continue
            action = _as_text(step.get("action"))
            if action not in TEACHING_ACTIONS:
                log.error(slide_id, f"动作不在白名单内: {action or '(空)'}",
                          f"动作只能是 {'/'.join(TEACHING_ACTIONS)} 之一",
                          code="action_whitelist")
                continue
            step_entry = {"id": _as_text(step.get("id")) or f"step-{step_index:02d}",
                          "action": action,
                          "target_ref": _resolve_target_ref(step.get("target_ref"),
                                                           materials.get(board_ref) or {},
                                                           action)}
            if _as_text(step.get("text")):
                step_entry["text"] = _as_text(step.get("text"))
            steps.append(step_entry)
        step_ids = [step["id"] for step in steps]
        completion = dict(item.get("completion") or {})
        if completion.get("kind") not in COMPLETION_KINDS:
            completion = _default_completion(kind, step_ids)
        completion.setdefault("step_ids", step_ids)
        completion["step_ids"] = [sid for sid in completion["step_ids"] if sid in step_ids]
        raw_concepts = item.get("concept_ids") or plan.get("concept_ids") or []
        if not isinstance(raw_concepts, (list, tuple)):
            raw_concepts = []
        concept_ids = [_as_text(item) for item in raw_concepts if _as_text(item)]
        slide = {
            "schema": "llmboard.lesson-slide.v1",
            "slide_id": slide_id,
            "type": kind,
            "title": title,
            "concept_ids": concept_ids,
            "board_ref": board_ref,
            "narration": narration,
            "steps": steps,
            "completion": completion,
            "verification_ref": f"verification-{slide_id}",
        }
        # 互动契约透传 (UI1): 作者在课件草稿里声明 interaction; 类型不合法记错误并丢弃,
        # 由播放器适配派生。判定集合不在 slide 上, 只在 teacher.grading (见下)。
        raw_interaction = item.get("interaction") if isinstance(item.get("interaction"), dict) else {}
        if raw_interaction:
            from .course_store import INTERACTION_KINDS as _IKINDS
            if raw_interaction.get("kind") in _IKINDS:
                inputs = raw_interaction.get("input") if isinstance(
                    raw_interaction.get("input"), dict) else {}
                slide["interaction"] = {
                    "interaction_id": _as_text(raw_interaction.get("interaction_id"))
                                      or f"{slide_id}-interaction",
                    "kind": raw_interaction["kind"],
                    "prompt": _as_text(raw_interaction.get("prompt")),
                    "input": {key: inputs[key] for key in ("mode", "options", "target_ref")
                              if key in inputs},
                    "disclosure_policy_ref": _as_text(
                        raw_interaction.get("disclosure_policy_ref")) or "guided-practice",
                    "transitions": dict(raw_interaction.get("transitions") or {}),
                }
            else:
                log.error(slide_id, f"互动类型不合法: {raw_interaction.get('kind')}",
                          "先看 list_interactions 能力目录, 用目录里的类型")
        if plan.get("goal"):
            slide["goal"] = plan["goal"]
        # 教学步骤映射透传 (增量计划与执行): 页面声明属于蓝图的哪一步,
        # 供按步验证棋盘特征与失效传播使用; 未声明则不写 (不臆测)。
        step_ref = _as_text(item.get("step_id") or plan.get("step_id"))
        if step_ref:
            slide["step_id"] = step_ref
        truth = _truth_facts(materials, facts, slide)
        if truth:
            slide["facts"] = truth
            claimed = item.get("facts")
            if isinstance(claimed, dict) and claimed:
                diff = _facts_diff(claimed, truth)
                if diff:
                    log.warn(slide_id, f"课件声明的事实与棋盘不符: {diff}",
                             "已按棋盘事实改正, 以后声明前先读实际局面")
        slides.append(slide)

        note = dict(teacher_raw.get(slide_id) or {}) if isinstance(teacher_raw, dict) else {}
        raw_hints = note.get("hints") or []
        if not isinstance(raw_hints, (list, tuple)):
            raw_hints = []
        hints = [_as_text(hint) for hint in raw_hints if _as_text(hint)]
        raw_moves = note.get("correct_moves") or []
        if not isinstance(raw_moves, (list, tuple)):
            raw_moves = [raw_moves]
        correct_moves = [_as_text(move).upper() for move in raw_moves if _as_text(move)]
        answer = _as_text(note.get("answer"))
        if not answer and correct_moves:
            answer = correct_moves[0]
        if answer and not correct_moves:
            correct_moves = [answer]
        teacher_entry = {"goal": _as_text(note.get("goal") or plan.get("goal")),
                         "hints": hints, "answer": answer,
                         "correct_moves": correct_moves}
        grading = note.get("grading")
        if isinstance(grading, dict):
            kept = {}
            for key in ("mode", "correct_points", "correct_count", "correct_choice"):
                if grading.get(key) is not None:
                    kept[key] = grading[key]
            if kept:
                teacher_entry["grading"] = kept
        feedback = note.get("feedback")
        if isinstance(feedback, dict):
            teacher_entry["feedback"] = {str(key): str(value) for key, value in feedback.items()}
        teacher_slides[slide_id] = teacher_entry

    deck = {"schema": "llmboard.course-deck.v1", "lessons": []}
    lessons = raw.get("lessons") or []
    if lessons:
        for lesson in lessons:
            lesson = dict(lesson or {})
            ids = [slide.get("slide_id") for slide in lesson.get("slides") or []]
            deck["lessons"].append({"lesson_id": str(lesson.get("lesson_id") or "lesson-01"),
                                    "title": str(lesson.get("title") or spec.title or ""),
                                    "slides": [slide for slide in slides if slide["slide_id"] in ids]})
    if not deck["lessons"]:
        deck["lessons"].append({"lesson_id": "lesson-01", "title": spec.title or spec.course_id,
                                 "slides": slides})
    else:
        placed = {slide["slide_id"] for lesson in deck["lessons"] for slide in lesson["slides"]}
        rest = [slide for slide in slides if slide["slide_id"] not in placed]
        if rest:
            deck["lessons"][-1]["slides"].extend(rest)
    teacher = {"schema": "llmboard.course-teacher.v1", "slides": teacher_slides}
    return deck, teacher, log


def merge_materials(old, raw_items):
    """把修订后的素材并进来 (同 id 覆盖, 没提到的保留)。"""
    out = dict(old or {})
    items = raw_items
    if isinstance(items, dict):
        items = list(items.values())
    for index, item in enumerate(items or [], 1):
        if not isinstance(item, dict):
            continue
        body = _normalize_material(item, index)
        out[body["material_id"]] = body
    return out


def merge_deck(deck, teacher, patch):
    """把修订后的页面与教师材料并回课件 (只改补丁里提到的页面)。"""
    slides = {}
    order = []
    for lesson in deck.get("lessons") or []:
        for slide in lesson.get("slides") or []:
            slides[slide.get("slide_id")] = slide
            order.append(slide.get("slide_id"))
    for item in patch.get("slides") or []:
        if not isinstance(item, dict):
            continue
        slide_id = _as_text(item.get("slide_id"))
        if not slide_id:
            continue
        base = dict(slides.get(slide_id) or {})
        for key, value in item.items():
            # 页面事实以棋盘为准: 不接受模型改写。
            if key == "facts":
                continue
            # 模型只改讲解时会把 steps 漏掉, 空列表不要覆盖原来的内容。
            if isinstance(value, (list, tuple)) and not value and base.get(key):
                continue
            base[key] = value
        base["slide_id"] = slide_id
        base["schema"] = "llmboard.lesson-slide.v1"
        if slide_id not in slides:
            order.append(slide_id)
        slides[slide_id] = base
    out = {"schema": deck.get("schema") or "llmboard.course-deck.v1", "lessons": []}
    for lesson in deck.get("lessons") or []:
        kept = []
        for slide in lesson.get("slides") or []:
            slide_id = slide.get("slide_id")
            if slide_id in slides:
                kept.append(slides[slide_id])
        out["lessons"].append({"lesson_id": lesson.get("lesson_id"),
                               "title": lesson.get("title"), "slides": kept})
    extra = [slide_id for slide_id in order if slide_id not in
             [slide.get("slide_id") for lesson in out["lessons"] for slide in lesson["slides"]]]
    for slide_id in extra:
        out["lessons"][-1]["slides"].append(slides[slide_id])
    teacher_slides = dict((teacher.get("slides") or {}))
    for slide_id, note in (patch.get("teacher") or {}).items():
        if not isinstance(note, dict):
            continue
        merged = dict(teacher_slides.get(slide_id) or {})
        merged.update(note)
        teacher_slides[slide_id] = merged
    return out, {"schema": teacher.get("schema") or "llmboard.course-teacher.v1",
                 "slides": teacher_slides}


def _facts_diff(claimed, truth):
    """课件声明的事实与棋盘事实的差异 (只报关键字段)。"""
    diff = []
    for key in ("target", "color", "stone_count", "liberty_count"):
        want = claimed.get(key)
        real = truth.get(key)
        if want is None or real is None:
            continue
        if str(want).strip().upper() != str(real).strip().upper():
            diff.append(f"{key}: 课件写 {want}, 棋盘是 {real}")
    return "; ".join(diff)


def _truth_facts(materials, facts, slide):
    """页面事实以棋盘为准: 找到这一页引用的目标棋块。"""
    board_ref = slide.get("board_ref")
    if not board_ref:
        return None
    material_facts = (facts or {}).get(board_ref) or {}
    targets = material_facts.get("targets") or {}
    if not targets:
        return None
    picked = None
    for step in slide.get("steps") or []:
        target_ref = step.get("target_ref")
        if target_ref in targets:
            picked = targets[target_ref]
            break
    if picked is None:
        picked = targets[sorted(targets)[0]]
    return {"target": picked.get("coord"), "color": picked.get("color"),
            "stone_count": picked.get("stone_count"), "liberty_count": picked.get("liberty_count"),
            "liberties": list(picked.get("liberties") or [])}


# --------------------------------------------------------------- 教学审查 ---

def _position_fingerprint(material):
    """局面精确指纹: 盘面 + 行棋方, 并对八种旋转/镜像取规范形式。

    换 material_id、旋转或镜像同一题面仍得到同一指纹, 供重复考题检查识别;
    读不出棋盘时返回 None (调用方回落到 board_ref 比较)。只认初始局面:
    变化里的后续落子属于解法, 不进题面指纹。
    """
    try:
        game = Game.from_sgf(str((material or {}).get("sgf") or ""))
        board, _meta = game.replay()   # 根布局即题面, 不追变化里的解法着手
    except Exception:                                # noqa: BLE001
        return None
    blacks = tuple(sorted((x, y) for y in range(board.size) for x in range(board.size)
                            if board.grid[y][x] == BLACK))
    whites = tuple(sorted((x, y) for y in range(board.size) for x in range(board.size)
                            if board.grid[y][x] == WHITE))
    if not blacks and not whites:
        return None
    last = board.size - 1
    transforms = (
        lambda x, y: (x, y), lambda x, y: (last - y, x),
        lambda x, y: (last - x, last - y), lambda x, y: (y, last - x),
        lambda x, y: (last - x, y), lambda x, y: (x, last - y),
        lambda x, y: (y, x), lambda x, y: (last - y, last - x),
    )
    canonical = min((tuple(sorted(f(x, y) for x, y in blacks)),
                       tuple(sorted(f(x, y) for x, y in whites)))
                    for f in transforms)
    turn = str((material or {}).get("turn") or "b").strip().lower()
    return (board.size, "w" if turn == "w" else "b", canonical)


def _material_known_moves(material, teacher_note=None):
    """素材全部变化里每一步的 (坐标 -> 行棋方集合), 含教师正解首手。

    供讲义颜色核对: 坐标只在某颜色下作为落子出现过才比对, 目标棋块坐标
    (只是被讨论的已有棋子) 不在其中, 不误报。
    """
    known = {}
    turn = str((material or {}).get("turn") or "b").strip().lower()
    start = "w" if turn == "w" else "b"
    other = "b" if start == "w" else "w"
    for variation in (material or {}).get("variations") or []:
        if not isinstance(variation, dict):
            continue
        for ply, move in enumerate(variation.get("moves") or []):
            coord = str(move or "").strip().upper()
            if coord:
                known.setdefault(coord, set()).add(start if ply % 2 == 0 else other)
    for move in (teacher_note or {}).get("correct_moves") or []:
        coord = str(move or "").strip().upper()
        if coord:
            known.setdefault(coord, set()).add(start)
    return known


_COLOR_CLAIM_RE = re.compile(
    r"(黑棋|白棋|黑方|白方)\s*(?:下|落子|落在|下在|下到|走到|走)?\s*(?:在|到)?\s*"
    r"([A-T](?:[1-9]|1[0-9]|2[0-9]))")
_COLOR_LABELS = {"黑棋": "b", "黑方": "b", "白棋": "w", "白方": "w"}
_COLOR_NAMES = {"b": "黑", "w": "白"}


# 先修链 (泛用教学顺序): 概念 -> 其前置概念。自由文本讲义无法机检的部分
# 不在此列; 这里只把概念 id 的依赖做成可检查的先后约束, 避免在没教气之前
# 就用打吃/提子/眼等词要求学生作答。
CONCEPT_PREREQUISITES = {
    "group": ("liberties",),
    "capture": ("liberties",),
    "atari": ("liberties", "capture"),
    "connection": ("liberties", "group"),
    "escape": ("liberties", "atari"),
    "ko": ("capture",),
    "eye": ("liberties", "group"),
    "life_death": ("eye", "capture"),
}


def _canonical_concept(raw):
    """把自由概念 id 归一到先修链表里的规范名; 认不出的返回 None (不臆测)。"""
    text = str(raw or "").strip().lower()
    if not text:
        return None
    if "libert" in text or "气" in text:
        return "liberties"
    if "atari" in text or "打吃" in text:
        return "atari"
    if "capture" in text or "提子" in text or "吃子" in text:
        return "capture"
    if "connect" in text or "连接" in text:
        return "connection"
    if "escape" in text or "逃" in text:
        return "escape"
    if text == "ko" or "劫" in text:
        return "ko"
    if "eye" in text or "眼" in text:
        return "eye"
    if "life" in text or "death" in text or "死活" in text:
        return "life_death"
    if "group" in text or "block" in text or "棋块" in text or "连块" in text:
        return "group"
    return None


def _canonical_concepts(raw):
    """自由文本 (如规格先修「会数气与提子」) 里能认出的全部规范概念。"""
    text = str(raw or "").strip().lower()
    if not text:
        return []
    found = []
    if "libert" in text or "气" in text:
        found.append("liberties")
    if "atari" in text or "打吃" in text:
        found.append("atari")
    if "capture" in text or "提子" in text or "吃子" in text:
        found.append("capture")
    if "connect" in text or "连接" in text:
        found.append("connection")
    if "escape" in text or "逃" in text:
        found.append("escape")
    if text == "ko" or "劫" in text:
        found.append("ko")
    if "eye" in text or "眼" in text:
        found.append("eye")
    if "life" in text or "death" in text or "死活" in text:
        found.append("life_death")
    if "group" in text or "block" in text or "棋块" in text or "连块" in text:
        found.append("group")
    return found


def _root_board(material):
    """素材题面棋盘与行棋方 (根布局回放; 读不出返回 (None, None))。"""
    try:
        game = Game.from_sgf(str((material or {}).get("sgf") or ""))
        board, meta = game.replay()
        return board, meta["turn"]
    except Exception:                                # noqa: BLE001
        return None, None


def _target_chains(material, board):
    """素材 targets 指向的每个棋块的 (子集, 气集); 空点/坏坐标跳过。"""
    targets = (material or {}).get("targets") or {}
    if isinstance(targets, list):
        targets = {str(t.get("name")): t for t in targets if isinstance(t, dict)}
    if not isinstance(targets, dict):
        return []
    chains = []
    for target in targets.values():
        try:
            vx, vy = parse_coord(str((target or {}).get("coord") or ""), board.size)
        except Exception:                            # noqa: BLE001
            continue
        if board.grid[vy][vx] == EMPTY:
            continue
        chains.append(board.chain(vx, vy))
    return chains


# --------------------------------------------------------------- 教学蓝图 ---
# 增量式教学规划与执行 (Plan–Execute–Verify–Repair): 蓝图是生成过程中持续
# 修订的中间状态 (按 step 保存), 不是动笔前的全局审批文件。页面生成按
# 步骤增量推进: 某一步有问题只回滚该步及其后继, 不阻塞其他就绪步骤;
# 验证给出结构化诊断, 修复映射为可执行操作 (见 blueprint_repair_operations);
# 三轮修复失败走降级阶梯 (局部改 → 换例 → 缩目标/弃非核心步), 发布关口仍
# 要求核心目标与棋盘事实正确。

BLUEPRINT_SCHEMA = "llmboard.course-blueprint.v1"
BLUEPRINT_STEP_STATUSES = ("planned", "generating", "verifying", "repairing",
                           "completed", "dropped")
BLUEPRINT_BOARD_FEATURES = ("isolated_stone", "center_stone", "edge_corner_stone",
                            "connected_stones", "shared_liberties",
                            "opponent_adjacent", "reduced_liberties",
                            "one_liberty", "two_liberties", "capture_variation")
BLUEPRINT_MAX_RETRIES = 3

# 必须映射到教学步骤的页面类型 (封面/recap 可不映射)。
_STEP_REQUIRED_PAGE_TYPES = ("concept", "comparison", "demonstration",
                             "exercise", "prediction")


def _bp_text_list(value):
    if isinstance(value, (list, tuple)):
        return [_as_text(item) for item in value if _as_text(item)]
    if value:
        return [_as_text(value)]
    return []


def normalize_blueprint(raw, spec=None):
    """把模型/草稿给的蓝图归一成 DAG 步骤列表 (字段缺失给确定性默认值)。"""
    raw = raw or {}
    if isinstance(raw, list):
        raw = {"steps": raw}
    if not isinstance(raw, dict):
        raw = {}
    steps_in = raw.get("steps") or raw.get("derivation_plan") or raw.get("plan") or []
    if not isinstance(steps_in, (list, tuple)):
        steps_in = []
    steps = []
    seen = set()
    for index, item in enumerate(steps_in, 1):
        if not isinstance(item, dict):
            continue
        step_id = _as_text(item.get("step_id") or item.get("id")) or f"step-{index:02d}"
        if step_id in seen:
            step_id = f"{step_id}-{index:02d}"
        seen.add(step_id)
        board_req = item.get("board_requirements") if isinstance(
            item.get("board_requirements"), dict) else {}
        features = _bp_text_list(board_req.get("features") or item.get("features"))
        status = _as_text(item.get("status") or "planned").lower()
        if status not in BLUEPRINT_STEP_STATUSES:
            status = "planned"
        step = {
            "step_id": step_id,
            "concept": _as_text(item.get("concept") or item.get("concept_id")),
            "objective": _as_text(item.get("objective") or item.get("goal")),
            "prerequisites": _bp_text_list(
                item.get("prerequisites") or item.get("depends_on")),
            "board_requirements": {
                "required": bool(board_req.get("required", True)),
                "features": features,
            },
            "learner_action": _as_text(item.get("learner_action")),
            "expected_observation": _as_text(item.get("expected_observation")),
            "assessment": _as_text(item.get("assessment")),
            "page_ids": _bp_text_list(item.get("page_ids") or item.get("slides")),
            "material_ids": _bp_text_list(item.get("material_ids")),
            "status": status,
            "retry_count": _as_int(item.get("retry_count"), 0) or 0,
        }
        if isinstance(item.get("fallback"), dict):
            step["fallback"] = dict(item["fallback"])
        if item.get("objective_scope"):
            step["objective_scope"] = _as_text(item.get("objective_scope"))
        steps.append(step)
    out = {"schema": BLUEPRINT_SCHEMA, "version": _as_int(raw.get("version"), 1) or 1,
           "steps": steps}
    source = _as_text(raw.get("source"))
    if source:
        out["source"] = source
    return out


def _blueprint_index(blueprint):
    return {step["step_id"]: step for step in (blueprint or {}).get("steps") or []}


def _topo_blueprint_steps(blueprint):
    """拓扑排序 (保持声明顺序的稳定结果); 返回 (有序步骤, 成环步骤id集合)。"""
    steps = list((blueprint or {}).get("steps") or [])
    index = _blueprint_index(blueprint)
    indegree = {step["step_id"]: 0 for step in steps}
    children = {}
    for step in steps:
        for pre in step.get("prerequisites") or []:
            if pre in index and pre != step["step_id"]:
                indegree[step["step_id"]] += 1
                children.setdefault(pre, []).append(step["step_id"])
    ready = [step["step_id"] for step in steps if indegree[step["step_id"]] == 0]
    ordered = []
    while ready:
        current = ready.pop(0)
        ordered.append(index[current])
        for child in children.get(current) or []:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    cyclic = {step_id for step_id, degree in indegree.items() if degree > 0}
    if cyclic:                      # 成环部分按声明顺序附在后面, 供定位与修复
        ordered.extend(step for step in steps if step["step_id"] in cyclic)
    return ordered, cyclic


def blueprint_dependents(blueprint, step_id):
    """step_id 的全部后继步骤 (拓扑序), 不含自身。"""
    children = {}
    for step in (blueprint or {}).get("steps") or []:
        for pre in step.get("prerequisites") or []:
            children.setdefault(pre, []).append(step["step_id"])
    found = []
    queue = list(children.get(step_id) or [])
    seen = set(queue)
    while queue:
        current = queue.pop(0)
        found.append(current)
        for child in children.get(current) or []:
            if child not in seen:
                seen.add(child)
                queue.append(child)
    ordered, _cyclic = _topo_blueprint_steps(blueprint)
    rank = {step["step_id"]: pos for pos, step in enumerate(ordered)}
    return sorted(found, key=lambda sid: rank.get(sid, 1 << 30))


def blueprint_ready_steps(blueprint, completed_ids=None):
    """调度器: 前置已完成 (或已降级弃置) 且自身待执行的步骤, 按拓扑序返回。

    并行步骤 (如中心孤子与边角孤子同依赖认识气) 会同时就绪, 不必互等。
    """
    blueprint = blueprint or {}
    if completed_ids is None:
        resolved = {step["step_id"] for step in blueprint.get("steps") or []
                    if step.get("status") in ("completed", "dropped")}
    else:
        resolved = set(completed_ids)
        resolved.update(step["step_id"] for step in blueprint.get("steps") or []
                        if step.get("status") == "dropped")
    ordered, _cyclic = _topo_blueprint_steps(blueprint)
    return [step["step_id"] for step in ordered
            if step.get("status") in ("planned", "generating", "verifying", "repairing")
            and step["step_id"] not in resolved
            and all(pre in resolved for pre in step.get("prerequisites") or [])]


def invalidate_blueprint_steps(blueprint, step_id):
    """计划修订的失效传播: 本步与全部后继回到 planned, 版本号 +1。

    前面已完成且不在后继链上的步骤不受影响 (增量执行, 不整门重生成)。
    返回 (新蓝图, 受影响步骤id列表)。"""
    updated = copy.deepcopy(blueprint or {"schema": BLUEPRINT_SCHEMA, "version": 1,
                                          "steps": []})
    index = _blueprint_index(updated)
    affected = [step_id] + [sid for sid in blueprint_dependents(updated, step_id)
                            if sid in index]
    affected = [sid for sid in dict.fromkeys(affected) if sid in index]
    for sid in affected:
        if index[sid].get("status") != "dropped":
            index[sid]["status"] = "planned"
    updated["version"] = int(updated.get("version") or 1) + 1
    return updated, affected


def apply_blueprint_fallback(blueprint, step_id, spec=None):
    """自动降级阶梯 (作用于单个步骤, 不整门重试):

    第 1 次失败 → 局部修复 (repairing); 第 2 次 → 换教学例题 (保留目标);
    第 3 次 → 非唯一覆盖时弃置该步 (排除不可靠证明的扩展内容), 唯一覆盖
    核心概念时缩小该步目标而非整门失败。返回 (新蓝图, 修复操作)。
    """
    updated = copy.deepcopy(blueprint or {"schema": BLUEPRINT_SCHEMA, "version": 1,
                                          "steps": []})
    index = _blueprint_index(updated)
    step = index.get(step_id)
    if step is None:
        return updated, {"operation": "noop", "step_id": step_id,
                         "diagnosis": "step_not_found", "regenerate_step_ids": []}
    step["retry_count"] = int(step.get("retry_count") or 0) + 1
    retry = step["retry_count"]
    if retry <= 1:
        step["status"] = "repairing"
        step["fallback"] = {"action": "local_repair", "level": 1}
        operation = {"operation": "regenerate_step", "step_id": step_id,
                     "diagnosis": "step_failed", "retry_count": retry,
                     "regenerate_step_ids": [step_id]}
        return updated, operation
    if retry == 2:
        step["status"] = "repairing"
        step["fallback"] = {"action": "replace_example", "level": 2,
                            "needs_new_material": True}
        operation = {"operation": "replace_material_for_step", "step_id": step_id,
                     "diagnosis": "step_failed", "retry_count": retry,
                     "regenerate_step_ids": [step_id]}
        return updated, operation
    canonical = _canonical_concept(step.get("concept"))
    others = [other for other in updated.get("steps") or []
              if other["step_id"] != step_id and other.get("status") != "dropped"
              and _canonical_concept(other.get("concept")) == canonical
              and canonical is not None]
    if others:
        step["status"] = "dropped"
        step["fallback"] = {"action": "drop_step", "level": 3}
        dependents = blueprint_dependents(updated, step_id)
        for sid in dependents:
            target = index.get(sid)
            if target is not None and target.get("status") != "dropped":
                target["status"] = "planned"
        operation = {"operation": "drop_step", "step_id": step_id,
                     "diagnosis": "retry_limit_reached", "retry_count": retry,
                     "regenerate_step_ids": dependents}
    else:
        step["status"] = "repairing"
        step["objective_scope"] = "reduced"
        step["fallback"] = {"action": "shrink_objective", "level": 3}
        operation = {"operation": "shrink_step_objective", "step_id": step_id,
                     "diagnosis": "retry_limit_reached", "retry_count": retry,
                     "regenerate_step_ids": [step_id]}
    updated["version"] = int(updated.get("version") or 1) + 1
    return updated, operation


def _material_board_features(material):
    """从实际棋盘算素材呈现的教学特征 (Go Rules Validator 的事实层)。

    不看讲义自称: 孤子/连块/共享气/异色紧气/一气等都按根局面实测。
    """
    board, _mover = _root_board(material)
    if board is None:
        return set()
    features = set()
    mover = str((material or {}).get("turn") or "b").strip().lower()
    mover_color = COLORS.get(mover, BLACK)
    for stones, libs in _target_chains(material, board):
        if not stones:
            continue
        color = board.grid[next(iter(stones))[1]][next(iter(stones))[0]]
        opponent_adjacent = any(
            board.grid[ny][nx] not in (EMPTY, color)
            for (x, y) in stones for nx, ny in board.neighbors(x, y))
        if len(stones) == 1 and not opponent_adjacent:
            features.add("isolated_stone")
            sx, sy = next(iter(stones))
            if sx in (0, board.size - 1) or sy in (0, board.size - 1):
                features.add("edge_corner_stone")
            else:
                features.add("center_stone")
        if len(stones) >= 2:
            features.add("connected_stones")
        for lx, ly in libs:
            adjacent = sum(1 for nx, ny in board.neighbors(lx, ly)
                           if (nx, ny) in stones)
            if adjacent >= 2:
                features.add("shared_liberties")
                break
        if opponent_adjacent:
            features.add("opponent_adjacent")
            if len(libs) >= 2:
                features.add("reduced_liberties")
        if len(libs) == 1:
            features.add("one_liberty")
        if len(libs) == 2:
            features.add("two_liberties")
        if len(libs) == 1:
            for variation in (material or {}).get("variations") or []:
                moves = variation.get("moves") or [] if isinstance(variation, dict) else []
                if not moves:
                    continue
                try:
                    point = parse_coord(str(moves[0]), board.size)
                except Exception:                    # noqa: BLE001
                    continue
                if point is None or point not in libs:
                    continue
                clone = board.clone()
                try:
                    captured = clone.play(mover_color, point[0], point[1])
                except Exception:                    # noqa: BLE001
                    continue
                if stones <= set(captured):
                    features.add("capture_variation")
                    break
    return features


def _blueprint_pages(blueprint, deck=None, outline=None):
    """有效页面映射: 声明 page_ids 与页面自带 step_id 取并集 (防漏绑)。"""
    pages = []
    source = deck if deck else outline
    if source:
        for lesson in source.get("lessons") or []:
            for page in (lesson or {}).get("slides") or []:
                if isinstance(page, dict) and page.get("slide_id"):
                    pages.append(page)
        for page in source.get("slides") or []:
            if isinstance(page, dict) and page.get("slide_id"):
                pages.append(page)
    step_pages = {}
    for step in (blueprint or {}).get("steps") or []:
        step_pages[step["step_id"]] = list(step.get("page_ids") or [])
    by_step_field = {}
    for page in pages:
        ref = _as_text(page.get("step_id"))
        if ref:
            by_step_field.setdefault(ref, []).append(str(page["slide_id"]))
    for step_id, ids in by_step_field.items():
        merged = step_pages.setdefault(step_id, [])
        for slide_id in ids:
            if slide_id not in merged:
                merged.append(slide_id)
    return pages, step_pages


def bind_blueprint_pages(blueprint, outline_or_deck):
    """把页面绑到步骤: 先认页面 step_id, 其余按概念匹配最早同概念步。

    只补 page_ids, 不改步骤的前置/目标; 绑不上 (无同概念步) 的页面留空,
    由 check_derivation_plan 报 derivation_slide_unmapped 走增量修复。
    """
    updated = copy.deepcopy(blueprint or {"schema": BLUEPRINT_SCHEMA, "version": 1,
                                          "steps": []})
    pages, _declared = _blueprint_pages(updated, deck=outline_or_deck)
    if not pages:
        return updated
    _ordered, _cyclic = _topo_blueprint_steps(updated)
    index = _blueprint_index(updated)
    for page in pages:
        slide_id = str(page["slide_id"])
        ref = _as_text(page.get("step_id"))
        target = index.get(ref) if ref else None
        if target is None:
            # 按页面概念的先后匹配 (首概念优先; 次概念只在首概念无对应步时兜底)。
            ordered_steps = _topo_blueprint_steps(updated)[0]
            for raw_concept in page.get("concept_ids") or []:
                canonical = _canonical_concept(raw_concept)
                for step in ordered_steps:
                    if step.get("status") == "dropped":
                        continue
                    if _canonical_concept(step.get("concept")) == canonical:
                        target = step
                        break
                if target is not None:
                    break
        if target is not None and slide_id not in target.get("page_ids", []):
            target.setdefault("page_ids", []).append(slide_id)
    return updated


def derive_blueprint_from_outline(spec, outline, deck=None, materials=None):
    """无蓝图时的服务端脚手架: 按页面顺序建步 (同概念相邻成链, 先修概念连边)。

    这是兜底不是橡皮图章: 步骤的目标/页面来自大纲实际内容, 后续按步验证
    与修复照样执行; 模型蓝图可用时优先用模型的 (见 CourseAuthor 蓝图阶段)。
    """
    pages, _declared = _blueprint_pages({}, deck=deck, outline=outline)
    steps = []
    last_by_concept = {}
    previous = None
    for position, page in enumerate(pages, 1):
        raw_concepts = [_as_text(c) for c in page.get("concept_ids") or [] if _as_text(c)]
        canonicals = [c for c in (_canonical_concept(item) for item in raw_concepts) if c]
        primary = canonicals[0] if canonicals else (raw_concepts[0] if raw_concepts else "")
        step_id = _as_text(page.get("step_id")) or f"step-{position:02d}"
        if any(step["step_id"] == step_id for step in steps):
            step_id = f"{step_id}-{position:02d}"
        prerequisites = []
        for prereq_concept in CONCEPT_PREREQUISITES.get(primary, ()):
            if prereq_concept in last_by_concept:
                prerequisites.append(last_by_concept[prereq_concept])
        if previous is not None and previous[1] == primary:
            prerequisites.append(previous[0])
        steps.append({
            "step_id": step_id,
            "concept": primary,
            "objective": _as_text(page.get("goal") or page.get("title")),
            "prerequisites": list(dict.fromkeys(prerequisites)),
            "board_requirements": {
                "required": page.get("type") in _STEP_REQUIRED_PAGE_TYPES,
                "features": [],
            },
            "learner_action": "",
            "expected_observation": "",
            "assessment": "",
            "page_ids": [str(page["slide_id"])],
            "status": "planned",
        })
        if primary:
            last_by_concept[primary] = step_id
        previous = (step_id, primary)
    return normalize_blueprint(
        {"steps": steps, "source": "derived-from-outline", "version": 1}, spec)


def ensure_blueprint_coverage(spec, blueprint, outline):
    """兜底补齐 (旧流水线专用): 未映射教学页各成一步、未覆盖概念各补一步。

    工具作者路径不走这里 —— 那里由 blueprint_repair_operations 驱动模型
    在生成阶段自己补计划, 服务端不替它凑数。
    """
    updated = bind_blueprint_pages(
        copy.deepcopy(blueprint or {"schema": BLUEPRINT_SCHEMA, "version": 1,
                                    "steps": []}), outline)
    pages, step_pages = _blueprint_pages(updated, outline=outline)
    mapped = {slide_id for ids in step_pages.values() for slide_id in ids}
    index = _blueprint_index(updated)
    last_by_concept = {}
    for step in _topo_blueprint_steps(updated)[0]:
        canonical = _canonical_concept(step.get("concept"))
        if canonical:
            last_by_concept[canonical] = step["step_id"]
    counter = len(updated.get("steps") or [])
    for page in pages:
        if page.get("type") not in _STEP_REQUIRED_PAGE_TYPES:
            continue
        slide_id = str(page["slide_id"])
        if slide_id in mapped:
            continue
        counter += 1
        raw_concepts = [_as_text(c) for c in page.get("concept_ids") or [] if _as_text(c)]
        canonicals = [c for c in (_canonical_concept(item) for item in raw_concepts) if c]
        primary = canonicals[0] if canonicals else (raw_concepts[0] if raw_concepts else "")
        prerequisites = [last_by_concept[c] for c in
                         CONCEPT_PREREQUISITES.get(primary, ()) if c in last_by_concept]
        step = {"step_id": _as_text(page.get("step_id")) or f"step-auto-{counter:02d}",
                "concept": primary,
                "objective": _as_text(page.get("goal") or page.get("title")),
                "prerequisites": prerequisites,
                "board_requirements": {"required": True, "features": []},
                "learner_action": "", "expected_observation": "", "assessment": "",
                "page_ids": [slide_id], "status": "planned"}
        if step["step_id"] in index:
            step["step_id"] = f"{step['step_id']}-{counter:02d}"
        updated.setdefault("steps", []).append(step)
        index[step["step_id"]] = step
        if primary:
            last_by_concept[primary] = step["step_id"]
    covered = {_canonical_concept(step.get("concept"))
               for step in updated.get("steps") or [] if step.get("status") != "dropped"}
    covered.update(step.get("concept") for step in updated.get("steps") or [])
    # 页面带着的次概念也算覆盖 (与 check_derivation_plan 同口径, 免重复建步)。
    _pages2, _step_pages2 = _blueprint_pages(updated, outline=outline)
    _by_id = {str(p["slide_id"]): p for p in _pages2}
    for _step in updated.get("steps") or []:
        if _step.get("status") == "dropped":
            continue
        for _sid in _step_pages2.get(_step["step_id"], []):
            _page = _by_id.get(_sid)
            if _page is not None:
                for _carried in _page.get("concept_ids") or []:
                    covered.add(str(_carried))
                    covered.add(_canonical_concept(_carried))
    page_order = {str(p["slide_id"]): pos for pos, p in enumerate(_pages2)}
    step_first_page = {}
    for _step in updated.get("steps") or []:
        _positions = [page_order[s] for s in _step_pages2.get(_step["step_id"], [])
                      if s in page_order]
        if _positions:
            step_first_page[_step["step_id"]] = min(_positions)
    for concept in (spec.concept_ids or []):
        if concept in covered or _canonical_concept(concept) in covered:
            continue
        counter += 1
        canonical = _canonical_concept(concept) or concept
        # 找最早带着该概念的页面, 把新步绑到它上 (不留无页步骤)。
        carrier = None
        for page in _pages2:
            carried = [str(c) for c in page.get("concept_ids") or []]
            if concept in carried or canonical in {
                    _canonical_concept(c) for c in carried}:
                carrier = page
                break
        carrier_at = page_order.get(str(carrier["slide_id"]), 1 << 30) if carrier else 1 << 30
        prerequisites = [last_by_concept[c] for c in
                         CONCEPT_PREREQUISITES.get(canonical, ())
                         if c in last_by_concept
                         and step_first_page.get(last_by_concept[c], 1 << 30) <= carrier_at]
        step = {"step_id": f"step-{_slug(concept)}", "concept": concept,
                "objective": f"掌握 {concept}",
                "prerequisites": prerequisites,
                "board_requirements": {"required": True, "features": []},
                "learner_action": "", "expected_observation": "",
                "assessment": "对应概念的练习页",
                "page_ids": [str(carrier["slide_id"])] if carrier else [],
                "status": "planned"}
        if step["step_id"] in index:
            step["step_id"] = f"{step['step_id']}-{counter:02d}"
        updated.setdefault("steps", []).append(step)
        index[step["step_id"]] = step
    updated = normalize_blueprint(updated, spec)
    updated["version"] = int((blueprint or {}).get("version") or 1) + 1
    return updated


def check_derivation_plan(spec, blueprint, outline=None, deck=None, materials=None,
                          strict=True):
    """分层验证蓝图: 结构 (Python) → 覆盖/映射/顺序 → 盘面特征 (棋盘事实)。

    生成阶段调用不阻塞其他步骤 (只产诊断); 发布关口把缺失/未覆盖/未映射
    升为 error。统一严格: 不再有宽松模式, strict 入参不改变结论 (保留形参
    兼容旧调用)。结构性错误 (成环/悬空前置/特征与盘面不符) 同样恒为 error。
    """
    strict = True
    issues = []

    def add(code, evidence, fix, step_id="", slide_id="", severity=None,
            always_error=False, **extra):
        if severity is None:
            severity = "error" if (strict or always_error) else "warning"
        item = {"issue_id": f"derivation-{len(issues) + 1:02d}",
                "slide_id": slide_id or "", "step_id": step_id or "",
                "code": code, "severity": severity,
                "evidence_ref": evidence, "suggested_fix": fix}
        item.update(extra)
        issues.append(item)
        return item

    if not blueprint or not (blueprint.get("steps") or []):
        add("derivation_missing",
            "缺少教学蓝图 (course-blueprint): 还没有任何带前置关系的教学步骤",
            "先用蓝图拆步骤 (每步写 objective/prerequisites/step_id), "
            "再按就绪步骤生成页面; 无现成蓝图时不要跳过规划直接写页",
            always_error=False)
        return {"status": "needs_review" if any(
            i["severity"] == "error" for i in issues) else "ready",
            "issues": issues, "blueprint": None}

    blueprint = normalize_blueprint(blueprint, spec)
    index = _blueprint_index(blueprint)
    ordered, cyclic = _topo_blueprint_steps(blueprint)

    for step in blueprint["steps"]:
        step_id = step["step_id"]
        if not step.get("objective"):
            add("derivation_invalid_step",
                f"步骤 {step_id} 没有写教学目标 (objective)",
                "写清学生完成这一步后能做什么 (可观察行为), 再继续生成",
                step_id=step_id, always_error=True)
        if not step.get("concept"):
            add("derivation_invalid_step",
                f"步骤 {step_id} 没有概念归属 (concept)",
                "把这一步归到课程概念之一, 或先补进课程规格的概念列表",
                step_id=step_id, always_error=True)
        for pre in step.get("prerequisites") or []:
            if pre == step_id:
                add("derivation_cycle", f"步骤 {step_id} 把自己设为前置 (自环)",
                    "去掉自环前置; 并行步骤不要互设前置",
                    step_id=step_id, always_error=True)
            elif pre not in index:
                add("derivation_unknown_prerequisite",
                    f"步骤 {step_id} 的前置 {pre} 不在蓝图里 (悬空依赖)",
                    f"先创建步骤 {pre}, 或把 {step_id} 的前置改到已有步骤",
                    step_id=step_id, always_error=True, prerequisite=pre)
        for feature in step["board_requirements"].get("features") or []:
            if feature not in BLUEPRINT_BOARD_FEATURES:
                add("derivation_unknown_feature",
                    f"步骤 {step_id} 声明了未知棋盘特征 {feature}",
                    f"特征只能取 {'/'.join(BLUEPRINT_BOARD_FEATURES)} 之一",
                    step_id=step_id)
    if cyclic:
        add("derivation_cycle",
            f"教学步骤成环: {sorted(cyclic)}, 无法排出教学顺序",
            "去掉成环的一条前置边 (同层步骤改并行, 不要互设前置)",
            step_id=sorted(cyclic)[0], always_error=True,
            cycle_steps=sorted(cyclic))

    # 概念覆盖: 规格每个核心概念至少一步未弃置步骤承担; 页面若在步骤下
    # 明确带着该概念 (次概念), 也算这一步覆盖了它 (页面真讲了才算)。
    early_pages, early_step_pages = _blueprint_pages(
        blueprint, deck=deck, outline=outline)
    page_by_id_early = {str(p["slide_id"]): p for p in early_pages}
    covered_raw = {step.get("concept") for step in blueprint["steps"]
                   if step.get("status") != "dropped"}
    covered_canonical = {_canonical_concept(c) for c in covered_raw}
    for step in blueprint["steps"]:
        if step.get("status") == "dropped":
            continue
        for slide_id in early_step_pages.get(step["step_id"], []):
            page = page_by_id_early.get(slide_id)
            if page is None:
                continue
            for carried in page.get("concept_ids") or []:
                covered_raw.add(str(carried))
                covered_canonical.add(_canonical_concept(carried))
    for concept in spec.concept_ids or []:
        if concept not in covered_raw and _canonical_concept(concept) not in covered_canonical:
            add("derivation_concept_uncovered",
                f"课程概念 {concept} 没有任何教学步骤承担",
                f"新增一步教 {concept} (写清目标与前置), 或把已有步骤的概念改对",
                concept=concept)

    # 概念层先修: 步骤概念的前置概念必须由更早的步骤教过 (或在课程先修里,
    # 规格先修的自由文本按全部可认概念计); 步骤映射页带的次概念也算已教。
    taught = {c for p in (getattr(spec, "prerequisites", None) or [])
              for c in _canonical_concepts(p)}
    for step in ordered:
        canonical = _canonical_concept(step.get("concept"))
        if canonical:
            # 同一步的页面若同时带着前置概念 (同页先讲前置), 不算跳步。
            own_page_concepts = set()
            for slide_id in early_step_pages.get(step["step_id"], []):
                own_page = page_by_id_early.get(slide_id)
                if own_page is not None:
                    own_page_concepts.update(
                        _canonical_concept(c) for c in own_page.get("concept_ids") or [])
            missing = [pre for pre in CONCEPT_PREREQUISITES.get(canonical, ())
                       if pre not in taught and pre not in own_page_concepts]
            if missing:
                add("derivation_missing_prerequisite",
                    f"步骤 {step['step_id']} 教 {canonical}, 但前面还没教过前置 {missing}",
                    "在该步之前插入教前置概念的步骤 (或写进课程先修); "
                    "不要在下一句话里默认学生已经会",
                    step_id=step["step_id"], missing_prerequisites=missing)
            taught.add(canonical)
        for slide_id in early_step_pages.get(step["step_id"], []):
            page = page_by_id_early.get(slide_id)
            if page is None:
                continue
            for carried in page.get("concept_ids") or []:
                canonical_carried = _canonical_concept(carried)
                if canonical_carried:
                    taught.add(canonical_carried)

    # 页面映射与顺序 (有大纲/页面时; 蓝图刚建、页面未写时不报未映射)。
    pages, step_pages = _blueprint_pages(blueprint, deck=deck, outline=outline)
    if pages:
        page_index = {}
        for position, page in enumerate(pages):
            page_index.setdefault(str(page["slide_id"]), position)
        mapped_anywhere = set()
        for ids in step_pages.values():
            mapped_anywhere.update(ids)
        for step in blueprint["steps"]:
            if step.get("status") == "dropped":
                continue
            effective = [sid for sid in step_pages.get(step["step_id"], [])
                         if sid in page_index]
            if not effective:
                add("derivation_step_unmapped",
                    f"步骤 {step['step_id']} 还没有页面承担 (大纲/页面里找不到它的页)",
                    "为这一步生成页面并填 step_id/page_ids, 或确认弃置该步 (降级)",
                    step_id=step["step_id"])
        for page in pages:
            if page.get("type") in _STEP_REQUIRED_PAGE_TYPES \
                    and str(page["slide_id"]) not in mapped_anywhere:
                add("derivation_slide_unmapped",
                    f"页面 {page['slide_id']} ({page.get('type')}) 没有归属任何教学步骤",
                    "把该页的 step_id 填成所属步骤, 或为它新建一步; "
                    "无归属的页无法按步验证与增量修复",
                    slide_id=str(page["slide_id"]))
        first_page = {}
        for step in blueprint["steps"]:
            positions = [page_index[sid] for sid in step_pages.get(step["step_id"], [])
                         if sid in page_index]
            if positions:
                first_page[step["step_id"]] = min(positions)
        for step in blueprint["steps"]:
            if step["step_id"] not in first_page:
                continue
            for pre in step.get("prerequisites") or []:
                if pre in first_page and first_page[step["step_id"]] < first_page[pre]:
                    add("derivation_order",
                        f"步骤顺序颠倒: {step['step_id']} 的页排在前置 {pre} 之前",
                        f"把 {pre} 的页面移到 {step['step_id']} 之前, 或调整步骤前置关系",
                        step_id=step["step_id"], slide_id=str(
                            pages[first_page[step["step_id"]]]["slide_id"]),
                        prerequisite=pre)

    # 盘面特征核对: 步骤声明的特征必须在它页面绑定的素材上真实成立。
    if deck and materials:
        _pages, step_pages = _blueprint_pages(blueprint, deck=deck)
        page_by_id = {str(p["slide_id"]): p for p in pages}
        for step in blueprint["steps"]:
            declared = step["board_requirements"].get("features") or []
            declared = [f for f in declared if f in BLUEPRINT_BOARD_FEATURES]
            if not declared:
                continue
            for slide_id in step_pages.get(step["step_id"], []):
                page = page_by_id.get(slide_id)
                if page is None:
                    continue
                material = materials.get(str(page.get("board_ref") or "")) or {}
                if not material:
                    add("derivation_board_feature",
                        f"步骤 {step['step_id']} 声明特征 {declared}, 但页面 "
                        f"{slide_id} 没有可核对的素材 (board_ref 缺失或不存在)",
                        "给该页绑上能呈现这些特征的素材, 再重新验证",
                        step_id=step["step_id"], slide_id=slide_id,
                        always_error=True)
                    continue
                observed = _material_board_features(material)
                missing = [f for f in declared if f not in observed]
                if missing:
                    add("derivation_board_feature",
                        f"页面 {slide_id} 的棋盘没有呈现步骤 {step['step_id']} "
                        f"要求的特征 {missing} (素材实测特征: {sorted(observed)})",
                        "换素材或改步骤目标 (缩小到棋盘能证明的结论); "
                        "不要改讲义去迁就错棋形",
                        step_id=step["step_id"], slide_id=slide_id,
                        always_error=True, missing_features=missing)

    # 掌握检验: 每个核心概念至少一页练习/预测承担 (与页面层 practice 覆盖互补)。
    if deck and pages:
        for concept in spec.concept_ids or []:
            canonical = _canonical_concept(concept)
            has_assessment = any(
                page.get("type") in ("exercise", "prediction")
                and (concept in [str(c) for c in page.get("concept_ids") or []]
                     or canonical in {_canonical_concept(c)
                                      for c in page.get("concept_ids") or []})
                for page in pages)
            if not has_assessment:
                add("derivation_no_assessment",
                    f"概念 {concept} 没有练习/预测页检验掌握",
                    f"为 {concept} 增加一道独立练习或预测 (换新棋形, 不要复用演示题)",
                    concept=concept)

    ready = not any(item["severity"] == "error" for item in issues)
    return {"status": "ready" if ready else "needs_review", "issues": issues,
            "blueprint": blueprint}


# 诊断码 → 自动修复操作 (结构化, 供调用方直接执行而不是再读自然语言)。
_REPAIR_OPERATION_MAP = {
    "derivation_missing": "create_blueprint",
    "derivation_cycle": "remove_prerequisite_edge",
    "derivation_unknown_prerequisite": "create_or_fix_prerequisite_step",
    "derivation_invalid_step": "fix_step_definition",
    "derivation_unknown_feature": "fix_board_feature_name",
    "derivation_concept_uncovered": "insert_step",
    "derivation_missing_prerequisite": "insert_step",
    "derivation_step_unmapped": "generate_pages_for_step",
    "derivation_slide_unmapped": "map_slide_to_step",
    "derivation_order": "reorder_step",
    "derivation_board_feature": "replace_material_for_step",
    "derivation_no_assessment": "add_assessment_page",
    "prerequisite_missing": "insert_prerequisite_step",
    "concept_sequence": "insert_micro_step",
    "missing_board": "attach_material_to_page",
    "interaction_too_few": "add_interaction_step",
    "assessment_duplicate": "replace_duplicate_assessment",
    "demo_reuse": "merge_or_replace_pages",
    "material_overuse": "merge_or_replace_pages",
    "turn_mismatch": "regenerate_page",
    "answer_set_mismatch": "regenerate_page",
    "hint_leak": "regenerate_page",
    "slide_count_mismatch": "adjust_page_count",
    "slide_range_mismatch": "adjust_page_count",
}


def blueprint_repair_operations(issues, blueprint=None):
    """把问题清单映射成可执行修复操作 (每个操作定位到步骤/页面并给出重生成范围)。"""
    slide_to_step = {}
    if blueprint:
        _pages, step_pages = _blueprint_pages(blueprint, deck=blueprint.get("_deck"))
        for step_id, ids in step_pages.items():
            for slide_id in ids:
                slide_to_step.setdefault(slide_id, step_id)
    operations = []
    seen = set()
    for item in issues or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "")
        operation_name = _REPAIR_OPERATION_MAP.get(code)
        if operation_name is None:
            continue
        step_id = str(item.get("step_id") or "")
        slide_id = str(item.get("slide_id") or "")
        if not step_id and slide_id in slide_to_step:
            step_id = slide_to_step[slide_id]
        key = (operation_name, step_id, slide_id, code)
        if key in seen:
            continue
        seen.add(key)
        operation = {"operation": operation_name, "diagnosis": code,
                     "severity": item.get("severity") or "error",
                     "step_id": step_id, "slide_id": slide_id,
                     "evidence_ref": item.get("evidence_ref") or "",
                     "suggested_fix": item.get("suggested_fix") or ""}
        if item.get("prerequisite"):
            operation["prerequisite_step_id"] = item["prerequisite"]
            if operation_name == "reorder_step":
                operation["before_step_id"] = item["prerequisite"]
        if item.get("missing_prerequisites"):
            operation["missing_prerequisites"] = list(item["missing_prerequisites"])
            operation["insert_before_step_id"] = step_id
        if item.get("missing_features"):
            operation["missing_features"] = list(item["missing_features"])
        if item.get("concept"):
            operation["concept"] = item["concept"]
        regenerate = []
        if step_id:
            regenerate = [step_id] + blueprint_dependents(blueprint, step_id) \
                if blueprint else [step_id]
        operation["regenerate_step_ids"] = regenerate
        operations.append(operation)
    return operations


def review_deck(spec, deck, teacher, materials=None, model_issues=None, strict=True,
                blueprint=None):
    """§10.2 教学审查: 表述、难度、提示递进与答案展示阶段。

    确定性规则给出可复现的问题; 模型给的审查意见并进来 (issue 编号重新排)。
    blueprint 给定时一并跑推导计划检查 (结构/映射/顺序/盘面特征), 其问题
    与页面层检查同级呈现; 不给则不查 (兼容旧调用与历史课件)。
    统一严格 (用户决策): 不再有宽松灰度, strict 入参保留兼容但恒按严格执行。
    """
    strict = True
    log = IssueLog("issue")
    checks = []

    def check(name, ok, detail="", slide_id=""):
        checks.append({"check": name, "status": "pass" if ok else "fail",
                       "slide_id": slide_id, "detail": detail})
        return ok

    def report(strict_error, slide_id, evidence, fix, code):
        """strict 模式下记 error 挡发布, 否则同码记 warning 留观察 (灰度开关)。"""
        if strict_error:
            return log.error(slide_id, evidence, fix, code=code)
        return log.warn(slide_id, evidence, fix, code=code)

    slides = []
    for lesson in deck.get("lessons") or []:
        for slide in (lesson or {}).get("slides") or []:
            slides.append(slide)
    teacher_slides = (teacher or {}).get("slides") or {}

    check("slide_count", True, f"共 {len(slides)} 页")
    low, high = spec.slide_range
    if not low <= len(slides) <= high:
        check("slide_count", False, f"页数 {len(slides)} 不在 {low}-{high} 之间")
        log.error("", f"课件有 {len(slides)} 页, 超出要求的 {low}-{high} 页",
                  "删掉重复页面或补上缺的目标页")
    else:
        check("slide_count", True, f"页数 {len(slides)} 在 {low}-{high} 之间")

    covered = set()
    liberty_stages = []   # (slide_id, 阶段): 数气教学递进顺序检查用
    taught_concepts = set()   # 已在前面的教学页讲过的规范概念 (先修链用)
    spec_prereqs = {c for p in (getattr(spec, "prerequisites", None) or [])
                    for c in _canonical_concepts(p)}
    for slide_index, slide in enumerate(slides):
        sid = slide.get("slide_id") or ""
        narration = (slide.get("narration") or "").strip()
        if not narration:
            check("narration", False, "这一页没有讲解", sid)
            log.error(sid, "页面没有讲解文本", "补一段学生能读懂的讲解")
        else:
            check("narration", True, f"{len(narration)} 字", sid)
        if len(narration) > MAX_NARRATION_CHARS:
            check("narration_length", False, f"讲解 {len(narration)} 字, 超过 {MAX_NARRATION_CHARS}", sid)
            log.warn(sid, f"讲解过长 ({len(narration)} 字)",
                     f"压到 {MAX_NARRATION_CHARS} 字以内, 一页只讲一件事")
        else:
            check("narration_length", True, f"{len(narration)} 字", sid)

        concepts = [str(item) for item in (slide.get("concept_ids") or [])]
        covered.update(concepts)
        unknown = [item for item in concepts if item not in spec.concept_ids]
        if unknown:
            check("concept_consistency", False, f"出现目标外的知识点: {unknown}", sid)
            log.error(sid, f"页面引用了 CourseSpec 里没有的知识点 {unknown}",
                      "只保留 CourseSpec 里的知识点")

        # 先修链: 本页用到的概念, 其前置必须已在前面的教学页讲过 (或在先修里),
        # 或本页是讲解页且同页一并讲了前置。练习页不算“教过”, 不能靠同页自证。
        kind = slide.get("type")
        slide_concepts = {c for c in (_canonical_concept(x) for x in concepts) if c}
        missing_prereqs = set()
        for canonical in slide_concepts:
            for prereq in CONCEPT_PREREQUISITES.get(canonical, ()):
                if prereq in taught_concepts or prereq in spec_prereqs:
                    continue
                if prereq in slide_concepts and kind in ("concept", "comparison", "demonstration"):
                    continue
                missing_prereqs.add(prereq)
        if missing_prereqs:
            check("prerequisite", False,
                  f"页 {sid} 用到未教概念的前置: {sorted(missing_prereqs)}", sid)
            report(strict, sid,
                   f"页 {sid} 在学生还没学过前置时就用 {sorted(slide_concepts)}: "
                   f"缺 {sorted(missing_prereqs)}",
                   "先修链顺序重排: 先一页讲清缺的前置 (数一数/摆一摆再给结论), "
                   "或写进课程先修; 不要在下一句话里默认学生已经会",
                   code="prerequisite_missing")
        if kind in ("concept", "comparison", "demonstration", "recap"):
            taught_concepts.update(slide_concepts)

        note = teacher_slides.get(sid) or {}
        needs_answer = kind in ("exercise", "prediction")
        if needs_answer:
            if not note.get("correct_moves") and not note.get("answer"):
                check("answer_present", False, "练习页没有标准答案", sid)
                log.error(sid, "练习页没有标准答案", "在教师材料里补上 answer 与 correct_moves")
            else:
                check("answer_present", True, "有标准答案", sid)
            hints = note.get("hints") or []
            if len(hints) < MIN_HINTS:
                check("hint_levels", False, f"只有 {len(hints)} 级提示", sid)
                log.error(sid, f"练习页只有 {len(hints)} 级提示",
                          f"至少写 {MIN_HINTS} 级提示, 从指路到指到具体位置")
            else:
                check("hint_levels", True, f"{len(hints)} 级提示", sid)
            if len(hints) >= 2 and len(hints[0]) > len(hints[-1]):
                check("hint_progression", False, "后面的提示比前面还短", sid)
                log.warn(sid, "提示没有递进 (后面的更短)", "让后面的提示给出更具体的信息")
            elif len(hints) >= 2 and hints[0] == hints[-1]:
                check("hint_progression", False, "首尾提示相同", sid)
                log.warn(sid, "首尾提示相同", "把最后一级提示写成最具体的那个")
            else:
                check("hint_progression", True, "提示逐级具体", sid)
            answer = str(note.get("answer") or "").strip().upper()
            correct = [str(item).strip().upper() for item in (note.get("correct_moves") or [])]
            leaked = [item for item in [answer] + correct if item and item in narration.upper()]
            if leaked:
                check("answer_disclosure", False, f"讲解里直接写出了答案 {leaked}", sid)
                log.error(sid, f"讲解里直接给出了答案 {leaked}",
                          "把答案留在教师材料里, 讲解改成引导性的说法: "
                          "用位置或棋理描述代替坐标, 不要出现 "
                          + "、".join(leaked),
                          target_text=leaked)
            else:
                check("answer_disclosure", True, "讲解没有泄题", sid)
            # 首级提示不得直接给出正解坐标 (逐级提示的最后一环才可以具体):
            # 学生还没观察就被点名落点, 等于没做题。
            if hints and correct:
                first_hint = str(hints[0] or "").upper()
                first_leaked = [move for move in correct if move and move in first_hint]
                if first_leaked:
                    check("hint_first_leak", False,
                          f"第一级提示直接写出了答案 {first_leaked}", sid)
                    log.error(sid, f"第一级提示泄题: 直接给出 {first_leaked}",
                              "第一级提示只指出观察对象或缩小范围, 具体落点留到最后一级",
                              target_text=first_leaked, code="hint_leak")
                else:
                    check("hint_first_leak", True, "第一级提示没有点名落点", sid)

        # ---- 讲义颜色与棋盘事实核对 (旧案例: 讲义说黑下 E5, 素材行棋方却是白):
        # 只比对「讲义点名的坐标确实是某一步落子」时颜色是否一致; 坐标只是
        # 被讨论的已有棋子或假设分支里不存在的落点时不误报。
        board_ref = str(slide.get("board_ref") or "")
        material = (materials or {}).get(board_ref) or {}
        if narration and material:
            known_moves = _material_known_moves(material, note)
            for label, coord in _COLOR_CLAIM_RE.findall(narration.upper()):
                claimed = _COLOR_LABELS.get(label)
                actual = known_moves.get(coord)
                if claimed and actual and claimed not in actual:
                    actual_names = "、".join(f"{_COLOR_NAMES[c]}方" for c in sorted(actual))
                    check("turn_match", False,
                          f"讲义称{label}下{coord}, 实际为{actual_names}", sid)
                    log.error(sid,
                              f"讲义颜色与落子不一致: 称{label}下 {coord}, "
                              f"该步实际行棋方为{actual_names} (素材 {board_ref})",
                              f"把讲义改成{actual_names}下 {coord}, 或更换变化使第一手与讲义一致",
                              code="turn_mismatch")
                    break
            else:
                check("turn_match", True, "讲义颜色与落子一致", sid)
        # ---- 题库练习: 教师答案必须包含题库主变化首手 (答案集合核对)。
        if needs_answer and material:
            bank_first = set()
            for variation in material.get("variations") or []:
                if not isinstance(variation, dict):
                    continue
                if str(variation.get("variation_id") or "").startswith("bank-"):
                    moves = variation.get("moves") or []
                    if moves:
                        bank_first.add(str(moves[0]).strip().upper())
            note_correct = {str(m).strip().upper()
                            for m in (note.get("correct_moves") or []) if str(m).strip()}
            if bank_first and note_correct and not bank_first & note_correct:
                check("answer_set", False,
                      f"教师答案 {sorted(note_correct)} 未包含题库正解 {sorted(bank_first)}", sid)
                log.error(sid,
                          f"题库答案对不齐: 教师答案 {sorted(note_correct)} "
                          f"不含题库正解首手 {sorted(bank_first)} (素材 {board_ref})",
                          "把 correct_moves 改为题库正解坐标 (可保留多解并集), 再重新验证",
                          code="answer_set_mismatch")
            elif bank_first:
                check("answer_set", True, "教师答案与题库正解一致", sid)
        # ---- 自建练习解集核对: 答案着法必须合法, 计数/标记与实算一致;
        # 单气目标时枚举全部合法着法模拟, 教师答案至少要提掉该目标。
        # (题库练习另有上面的答案集核对; 这里对两类都做合法性。)
        if needs_answer and material:
            board, mover = _root_board(material)
            if board is not None:
                note_correct = {str(m).strip().upper()
                                for m in (note.get("correct_moves") or []) if str(m).strip()}
                illegal = []
                for coord in sorted(note_correct):
                    try:
                        point = parse_coord(coord, board.size)
                    except Exception:                # noqa: BLE001
                        illegal.append(coord)
                        continue
                    if point is None or board.grid[point[1]][point[0]] != EMPTY:
                        illegal.append(coord)
                if illegal:
                    check("answer_legal", False, f"答案包含非法着法 {illegal}", sid)
                    log.error(sid,
                              f"练习答案包含非法着法 {illegal} (盘外或已有棋子), 素材 {board_ref}",
                              "把答案改到题面空点上, 并重新枚举该题的可接受解",
                              code="answer_set_mismatch")
                else:
                    check("answer_legal", True, "答案着法都合法", sid)
                chains = _target_chains(material, board)
                grading = note.get("grading") if isinstance(note.get("grading"), dict) else {}
                if grading.get("correct_count") is not None and len(chains) == 1:
                    expected_count = len(chains[0][1])
                    try:
                        given_count = int(grading["correct_count"])
                    except (TypeError, ValueError):
                        given_count = None
                    if given_count != expected_count:
                        check("answer_count", False,
                              f"计数答案 {grading.get('correct_count')} 与实算气数 {expected_count} 不符", sid)
                        log.error(sid,
                                  f"计数答案与棋盘实算不符: 给 {grading.get('correct_count')}, "
                                  f"目标棋块实有 {expected_count} 口气 (素材 {board_ref})",
                                  "按题面重新数气并改计数答案",
                                  code="answer_set_mismatch")
                if grading.get("correct_points") and len(chains) == 1:
                    marked = {str(p).strip().upper() for p in grading["correct_points"]}
                    expected_points = {vertex_to_human(point, board.size)
                                       for point in chains[0][1]}
                    if marked != expected_points:
                        check("answer_points", False,
                              f"标记点 {sorted(marked)} 与目标全部气点 {sorted(expected_points)} 不一致", sid)
                        log.error(sid,
                                  f"标记点集与实算不一致: 给 {sorted(marked)}, "
                                  f"目标全部气点为 {sorted(expected_points)} (素材 {board_ref})",
                                  "按题面标出全部气点再重新验证",
                                  code="answer_set_mismatch")
                if not bank_first and note_correct and len(chains) == 1 \
                        and len(chains[0][1]) == 1:
                    target_stones = chains[0][0]
                    accepted = set()
                    for y in range(board.size):
                        for x in range(board.size):
                            if board.grid[y][x] != EMPTY:
                                continue
                            clone = board.clone()
                            try:
                                captured = clone.play(mover, x, y)
                            except ValueError:
                                continue
                            if target_stones <= set(captured):
                                accepted.add(vertex_to_human((x, y), board.size))
                    if accepted and not note_correct & accepted:
                        check("answer_capture", False,
                              f"答案 {sorted(note_correct)} 未提掉目标 (可接受解 {sorted(accepted)})", sid)
                        log.error(sid,
                                  f"自建练习答案未提掉单气目标: 给 {sorted(note_correct)}, "
                                  f"枚举可接受解为 {sorted(accepted)} (素材 {board_ref})",
                                  "把答案改到能提掉目标棋块的落点, 多解时保留全部可接受解",
                                  code="answer_set_mismatch")
        # ---- 无棋盘的概念/比较页: 服务端恒禁止 (封面首页除外)。
        # 讲气/讲概念必须有棋子可看; 空棋盘页连同孤点标记一起没有教学内容。
        if kind in ("concept", "comparison") and not board_ref:
            step_actions = [str(st.get("action") or "") for st in (slide.get("steps") or [])
                            if isinstance(st, dict)]
            is_cover = slide_index == 0 and all(
                action in ("", "navigate_slide") for action in step_actions)
            if not is_cover:
                check("board_present", False, "概念/比较页没有棋盘", sid)
                log.error(sid,
                          f"{kind} 页 {sid} 没有 board_ref, 学生只能看到空棋盘",
                          "给这页分配一块素材棋盘并把步骤落到目标/气点上; "
                          "封面页才可无棋盘 (且只能是翻页步骤)",
                          code="missing_board")
        # ---- 数气概念首现顺序: 先孤子无干扰地数四气, 再连子, 最后异色贴近减气。
        # 第一页讲气就拿被异色子围死的棋, 学生没学过最基本的数气就被扔进打吃。
        _is_first_liberty = False
        if kind in ("concept", "comparison") and "liberties" in concepts:
            _is_first_liberty = not any(
                "liberties" in [str(c) for c in (prev.get("concept_ids") or [])]
                for prev in slides[:slide_index]
                if prev.get("type") in ("concept", "comparison"))
        if kind in ("concept", "comparison", "demonstration") \
                and "liberties" in concepts and board_ref and material:
            _board, _mover = _root_board(material)
            _chains = _target_chains(material, _board) if _board is not None else []
            if _board is not None and len(_chains) == 1:
                _stones, _libs = _chains[0]
                _opponent_adjacent = any(
                    _board.grid[ny][nx] not in (EMPTY, _board.grid[y][x])
                    for (x, y) in _stones for nx, ny in _board.neighbors(x, y))
                # 六个可观察小阶段 (由棋盘事实推断, 不采信讲义自称):
                # 0 中心孤子四气 / 1 边角孤子 / 2 连子并集数气 /
                # 3 异色贴近减气 (≥2气) / 4 只剩一气 / 5 演示播放提子变化。
                _is_capture_demo = kind == "demonstration" and len(_libs) == 1 and any(
                    isinstance(v, dict) and (v.get("moves") or [])
                    for v in (material.get("variations") or []))
                _stage = (5 if _is_capture_demo else 4 if len(_libs) == 1
                          else 3 if _opponent_adjacent
                          else 2 if len(_stones) >= 2
                          else 0 if len(_libs) == 4 else 1)
                liberty_stages.append((sid, _stage))
                # 规格先修已声明「会数气/会提子」的课程不再在本课重走对应小步。
                _prereq_stages = set()
                if "liberties" in spec_prereqs:
                    _prereq_stages.update((0, 1, 2, 3))
                if "atari" in spec_prereqs:
                    _prereq_stages.update((3, 4))
                if "capture" in spec_prereqs:
                    _prereq_stages.update((4, 5))
                if _is_first_liberty and _stage != 0 and 0 not in _prereq_stages:
                    check("concept_sequence", False,
                          "数气概念首现不是中心孤子无干扰棋形", sid)
                    report(strict, sid,
                           f"数气概念首次出现就跳过了最基础的一步 (页 {sid}, 阶段 {_stage}): "
                           f"目标 {_stones} 气 {sorted(_libs)}, 应先从中心孤子数四气讲起",
                           "第一页讲气时用一颗孤子、周围无异色子, 先数清四气; "
                           "边角气数、连块并集、异色减气依次放到后续页面",
                           code="concept_sequence")
        # ---- 概念/比较页互动下限: 有棋盘却只有一步高亮, 学生看不到任何变化。
        if kind in ("concept", "comparison") and board_ref:
            step_count = len(slide.get("steps") or [])
            if step_count < 2:
                check("interaction_steps", False,
                      f"只有 {step_count} 步展示动作", sid)
                report(strict, sid,
                       f"{kind} 页 {sid} 只有 {step_count} 步互动, "
                       "一次高亮后翻页不能独立承担讲解",
                       "至少两步: 先标出目标/气点, 再播放变化或指出第二处对象/差异",
                       code="interaction_too_few")
            else:
                check("interaction_steps", True, f"{step_count} 步展示动作", sid)

    missing = [item for item in spec.concept_ids if item not in covered]
    if missing:
        check("concept_coverage", False, f"没有页面覆盖: {missing}")
        log.error("", f"知识点 {missing} 没有任何页面", "补上练习页或概念页")
    else:
        check("concept_coverage", True, "目标知识点都有页面")

    for concept in spec.concept_ids:
        has_practice = any(concept in (slide.get("concept_ids") or [])
                           and slide.get("type") in ("exercise", "prediction")
                           for slide in slides)
        if not has_practice:
            check("practice_coverage", False, f"知识点 {concept} 没有练习页")
            log.error("", f"知识点 {concept} 没有对应的练习页",
                      "每个目标知识点都要有一道练习或预测题")
        else:
            check("practice_coverage", True, f"知识点 {concept} 有练习页", "")

    # 数气六小步递进: 阶段只许前进, 且进后一步前前面的小步必须真出现过。
    # (棋盘事实推断的阶段, 不是讲义自称的概念标签 —— 标签写了 liberties 不算教过。)
    _STAGE_NAMES = {0: "中心孤子数四气", 1: "边角孤子数气", 2: "连子并集数气",
                    3: "异色贴近减气", 4: "只剩一气", 5: "播放提子变化"}
    _REQUIRED_BEFORE = {1: {0}, 2: {0, 1}, 3: {0, 1, 2}, 4: {0, 1, 2, 3}, 5: {0, 1, 2, 3, 4}}
    _seen_stages = set()
    if "liberties" in spec_prereqs:
        _seen_stages.update((0, 1, 2, 3))
    if "atari" in spec_prereqs:
        _seen_stages.update((3, 4))
    if "capture" in spec_prereqs:
        _seen_stages.update((4, 5))
    _max_stage = -1
    for _sid, _stage in liberty_stages:
        _missing_stages = _REQUIRED_BEFORE.get(_stage, set()) - _seen_stages
        if _missing_stages:
            check("concept_sequence_prereq", False,
                  f"页 {_sid} 阶段 {_stage} 前缺小步 {sorted(_missing_stages)}", _sid)
            report(strict, _sid,
                   f"数气讲解跳步 (页 {_sid}): 已到「{_STAGE_NAMES.get(_stage, _stage)}」, "
                   f"但前面还没教过 {[ _STAGE_NAMES[s] for s in sorted(_missing_stages) ]}",
                   "按中心孤子→边角孤子→连子并集→异色减气→一气→提子补齐前面的小步页再往下讲; "
                   "每小步先让学生自己数/摆出来, 再给结论",
                   code="concept_sequence")
        if _stage < _max_stage:
            check("concept_sequence_order", False,
                  f"数气阶段倒退: 页 {_sid} 阶段 {_stage} 低于此前 {_max_stage}", _sid)
            report(strict, _sid,
                   f"数气讲解阶段倒退 (页 {_sid}): 前面已讲到阶段 {_max_stage}, 这页又回到阶段 {_stage}",
                   "按中心孤子→边角孤子→连子并集→异色减气→一气→提子的顺序重排页面, 不要来回跳",
                   code="concept_sequence")
        _seen_stages.add(_stage)
        _max_stage = max(_max_stage, _stage)

    # 推导计划与页面执行对齐 (增量计划层): 步骤覆盖/映射/顺序与盘面特征。
    if blueprint is not None:
        plan = check_derivation_plan(spec, blueprint, deck=deck,
                                     materials=materials, strict=strict)
        if plan["issues"]:
            check("derivation_plan", False,
                  f"{len(plan['issues'])} 个计划层问题", "")
            log.extend(plan["issues"])
        else:
            check("derivation_plan", True, "教学蓝图与页面执行一致", "")

    # 概念聚焦 (用户实测反馈): 10 分钟微课同时主讲数气与连接会让初学者超纲。
    # 短课 (<=9 页) 含两个以上核心概念时告警: 聚焦一个核心概念, 另一个只作
    # 一页前置回顾, 或拆成两门课。告警不阻断发布, 但会回馈作者修订。
    if len(spec.concept_ids) >= 2 and len(slides) <= 9:
        check("concept_focus", False,
              f"短课同时含 {len(spec.concept_ids)} 个概念: {list(spec.concept_ids)}")
        log.warn("", f"这门短课同时主讲 {list(spec.concept_ids)} 两个概念, 对初学者跨度太大",
                 "聚焦一个核心概念讲透 (其余概念最多用一页作前置回顾), "
                 "或把两个概念拆成两门循序渐进的课")
    else:
        check("concept_focus", True, "概念聚焦")

    # 重复考题与跨页复用 (修复方案 B3): 同一素材、或换 material_id/旋转镜像
    # 后指纹相同的局面被两页作答考查, 不能计为两题; 演示跨页同例最多两页;
    # 一块素材全课用四页只剩重复叙述。新问题经 strict 灰度开关升为 error,
    # 非 strict 模式维持 warning (先试跑再全量启用)。局部棋形雷同仍只告警。
    answerable = [s for s in slides if s.get("type") in ("exercise", "prediction")]
    _fingerprints = {}

    def _fp(ref):
        if ref not in _fingerprints:
            _fingerprints[ref] = _position_fingerprint(
                (materials or {}).get(ref) or {}) if materials else None
        return _fingerprints[ref]

    def _duplicate_groups(group_slides):
        groups = {}
        for slide in group_slides:
            ref = str(slide.get("board_ref") or "")
            if not ref:
                continue
            groups.setdefault(_fp(ref) or ("ref", ref), []).append(slide)
        return {key: value for key, value in groups.items() if len(value) >= 2}

    duplicate_groups = _duplicate_groups(answerable) if len(answerable) >= 2 else {}
    if duplicate_groups:
        check("assessment_duplicate", False,
              f"重复考题: {[[str(x.get('slide_id') or '') for x in group] for group in duplicate_groups.values()]}")
        for group in duplicate_groups.values():
            group_ids = [str(x.get("slide_id") or "") for x in group]
            group_refs = sorted({str(x.get("board_ref") or "") for x in group})
            report(strict, group_ids[0] if group_ids else "",
                   f"同一道题出现在多页 {group_ids} (素材 {group_refs}), 不能计为多道独立检查",
                   "每道练习/预测换一块不同局面的素材; 同一题面只考查一次 (旋转/镜像换名也不算新题)",
                   code="assessment_duplicate")
    demo_groups = {key: value for key, value in
                   _duplicate_groups([s for s in slides if s.get("type") == "demonstration"]).items()
                   if len(value) >= 3}
    if demo_groups:
        check("demo_reuse", False,
              f"演示同例超过两页: {[[str(x.get('slide_id') or '') for x in group] for group in demo_groups.values()]}")
        for group in demo_groups.values():
            group_ids = [str(x.get("slide_id") or "") for x in group]
            report(strict, group_ids[0] if group_ids else "",
                   f"同一演示案例跨页超过两页 {group_ids}, 只剩重复播放",
                   "连续演示合并到一页逐步播放, 或换例/重排, 不要同例重播三页以上",
                   code="demo_reuse")

    # 素材多样性 (用户实测反馈): 练习页棋形雷同 ("换了三个 board 但白块位置一样")
    # 只是局部筛查信号, 仍只告警; 精确重复已由 assessment_duplicate 报告, 不重复记。
    if len(answerable) >= 2:
        refs = [str(s.get("board_ref") or "") for s in answerable]
        same_shape = False
        if materials:
            # 比目标棋块的相对形状 ( stones 归一化到原点 + 气数 ), 而不是全盘:
            # "换三个 board 但白块位置/形状一样" 正是这种伪多样。
            def _target_shape(material):
                try:
                    targets = material.get("targets") or {}
                    if isinstance(targets, list):
                        targets = {str(t.get("name")): t for t in targets
                                   if isinstance(t, dict)}
                    if not isinstance(targets, dict) or not targets:
                        return None
                    game = Game.from_sgf(str(material.get("sgf") or ""))
                    board, _meta = game.replay()
                    first = next(iter(targets.values()))
                    coord = str((first or {}).get("coord") or "")
                    vx, vy = parse_coord(coord, board.size)
                    color = board.grid[vy][vx]
                    if color == EMPTY:
                        return None
                    stack, seen, libs = [(vx, vy)], {(vx, vy)}, set()
                    while stack:
                        x, y = stack.pop()
                        for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                            if not (0 <= nx < board.size and 0 <= ny < board.size):
                                continue
                            value = board.grid[ny][nx]
                            if value == EMPTY:
                                libs.add((nx, ny))
                            elif value == color and (nx, ny) not in seen:
                                seen.add((nx, ny))
                                stack.append((nx, ny))
                    min_x = min(x for x, _ in seen)
                    min_y = min(y for _, y in seen)
                    normalized = frozenset((x - min_x, y - min_y) for x, y in seen)
                    return (color, normalized, len(libs))
                except Exception:                                # noqa: BLE001
                    return None

            shapes = {}
            for ref in set(refs):
                if not ref:
                    continue
                shape = _target_shape(materials.get(ref) or {})
                if shape is not None:
                    shapes.setdefault(shape, []).append(ref)
            same_shape = any(len(v) >= 2 for v in shapes.values())
        if duplicate_groups:
            check("material_diversity", False, "重复考题见 assessment_duplicate")
        elif same_shape:
            check("material_diversity", False,
                  f"{len(answerable)} 道练习页只用了 {len(set(refs))} 块不同素材, 且棋形雷同")
            # 目标棋形归一化后同形 (不含方向/位置): 对初学者就是同一道题换地方,
            # 只换位置不算新内容。strict 时挡发布, 逼作者换目标形状 (连子数/气口结构)。
            report(strict, "", "练习反复使用同一棋形, 学生只是在认同一个位置",
                   "为每道练习准备不同的目标棋形 (如单子一气、连子两气、边角封口结构各一), "
                   "不要用同一块棋换几个黑子或换位置凑数",
                   code="material_diversity")
        else:
            check("material_diversity", True, "练习素材各不相同")

    # 跨页复用: 同一 board_ref 出现在 3 页以上统一严格直接挡发布
    # (技能口径: 同一素材全课最多用两页)。回顾引用旧页不算铺棋盘。
    from collections import Counter as _Counter
    ref_counts = _Counter(str(s.get("board_ref") or "") for s in slides
                          if s.get("board_ref"))
    overused = {ref: n for ref, n in ref_counts.items() if n >= 3}
    if overused:
        check("material_reuse", False, f"素材复用: {overused}")
        log.error("", f"同一素材在全课出现三页以上 {overused}, 只剩重复叙述",
                  "每块素材最多用两页, 其余页面换镜像或不同位置的变体素材",
                  code="material_overuse")
    else:
        check("material_reuse", True, "素材复用在合理范围")

    if model_issues:
        log.extend(model_issues)

    status = "ready" if not log.errors() else "needs_review"
    return {"schema": "llmboard.course-review.v1", "status": status,
            "checks": checks, "issues": log.items}


# --------------------------------------------------------------- 泄题兜底 ---

_COORD_PATTERN = re.compile(r"^[A-T]\d{1,2}$")


def _leaked_tokens(narration, note):
    """讲解里泄出来的答案: 答案文本或正确落点。"""
    note = note or {}
    answer = str(note.get("answer") or "").strip().upper()
    correct = [str(item).strip().upper() for item in (note.get("correct_moves") or [])]
    text = str(narration or "").upper()
    out = []
    for item in [answer] + correct:
        if item and item in text and item not in out:
            out.append(item)
    return out


def _point_description(coord, facts, board_ref):
    """给一个坐标找不泄题的说法: 它是目标棋块的气时, 用气来称呼它。"""
    material = (facts or {}).get(board_ref) or {}
    for target in (material.get("targets") or {}).values():
        liberties = [str(item).strip().upper() for item in (target.get("liberties") or [])]
        if coord.upper() not in liberties:
            continue
        if _as_int(target.get("liberty_count")) == 1:
            return "最后一口气"
        return "其中一口气"
    return ""


def redact_answers(narration, leaks, facts=None, board_ref=""):
    """把讲解里泄出来的答案去掉 (服务端兜底)。

    坐标能用棋理说法替换就替换 ("A6" -> "最后一口气"); 换不掉的
    (比如直接抄了答案句) 就删掉整句。返回 (新讲解, 改没改, 处理记录)。
    """
    text = str(narration or "")
    if not text:
        return text, False, []
    notes = []
    drop_tokens = []
    for token in leaks or []:
        value = str(token or "").strip()
        if not value:
            continue
        if _COORD_PATTERN.match(value.upper()):
            description = _point_description(value.upper(), facts, board_ref)
            if description:
                pattern = re.compile(r"(?<![A-Za-z0-9])" + re.escape(value.upper())
                                     + r"(?![0-9])点?")
                new_text, count = pattern.subn(lambda _m: description, text, count=1)
                if count:
                    text = new_text
                    notes.append(f"把 {value} 换成「{description}」")
                    continue
        drop_tokens.append(value)
    for token in drop_tokens:
        sentences = re.split(r"(?<=[。!?!?；;])", text)
        kept = [part for part in sentences if token.upper() not in part.upper()]
        if len(kept) != len(sentences):
            text = "".join(kept).strip()
            notes.append(f"删掉了含「{token}」的句子")
    return text, bool(notes), notes


# --------------------------------------------------------------- Drafter ---

class CourseDrafter:
    """课件草稿来源。

    写作部分 (大纲、素材、课件、修订) 由这里提供; 关口与验证不归它管。
    """

    name = "base"

    def spec(self, spec, request):
        return {}

    def outline(self, spec):
        return {"lessons": []}

    def repair_outline(self, spec, outline, issues):
        """按问题清单改大纲; 修不了就返回空。"""
        return {"lessons": []}

    def blueprint(self, spec, outline=None):
        """教学蓝图规划: 按大纲页面拆带前置关系的步骤; 无规划返回空 (由编排兜底派生)。"""
        return {}

    def repair_blueprint(self, spec, outline, blueprint, issues):
        """按结构化诊断修蓝图; 修不了就返回空 (由编排走降级/兜底)。"""
        return {}

    def materials(self, spec, outline):
        return {"materials": []}

    def deck(self, spec, outline, materials, facts=None):
        return {"lessons": [], "teacher": {"slides": {}}}

    def review(self, spec, outline, deck, teacher, materials, verification):
        return {"issues": []}

    def repair_materials(self, spec, materials, issues, facts=None):
        """按问题清单修素材; 修不了就返回空, 草稿存 needs_review。"""
        return {"materials": []}

    def repair_deck(self, spec, deck, teacher, materials, issues):
        """按问题清单修课件 (只改有问题的页面)。"""
        return {"slides": [], "teacher": {}}

    def revise(self, spec, bundle, slide_ids, operation, instruction):
        return {"slides": [], "teacher": {}, "materials": {}, "removed_slide_ids": []}


class ModelCourseDrafter(CourseDrafter):
    """用 ModelClient 写课件: 每一步一个结构化请求, 输出必须是 JSON。"""

    name = "model"

    SYSTEM = ("你是围棋课程的编写者。写给一位业余棋手看, 用中文, 术语要准。"
              "只返回 JSON 对象, 不要加解释、不要用 Markdown 代码块。")

    def __init__(self, client_factory, max_tokens=32000, skill_text="", on_response=None):
        self.client_factory = client_factory
        self.max_tokens = max_tokens
        self.skill_text = skill_text or ""
        self.on_response = on_response
        self.session_id = None

    # -- 取模型 ------------------------------------------------------
    def _ask(self, instruction, payload):
        """问一次模型要 JSON。输出不完整时重试一次。

        截断多由高强度思考占满输出额度引起: 原样重试只会再截断一次, 因此
        截断重试同时追加精简指令、把单次额度翻倍 (封顶 128000), 给推理留
        出空间又不让单次调用无限膨胀; JSON 不合法只精简重试、不动额度。
        """
        last = None
        text_instruction = instruction
        cap = max(1, int(self.max_tokens or 32000))
        for _ in range(2):
            client = self.client_factory()
            if client is None:
                raise CoachError("provider_error", "没有可用的模型客户端")
            result = client.chat([{"role": "system", "content": self._system()},
                                   {"role": "user", "content": text_instruction + "\n\n输入:\n"
                                    + json.dumps(payload, ensure_ascii=False)}],
                                  cap)
            content = (result.get("message") or {}).get("content") or ""
            if self.on_response:
                self.on_response({"model": getattr(client, "model", ""),
                                  "effort": getattr(client, "effort", ""),
                                  "max_output_tokens": cap,
                                  "finish_reason": result.get("finish_reason"),
                                  "output_hash": sha256_text(content),
                                  "input_tokens": (result.get("usage") or {}).get(
                                      "input", 0),
                                  "cached_tokens": (result.get("usage") or {}).get(
                                      "cached_input", 0),
                                  "total_tokens": getattr(client, "total_tokens", 0)})
            if result.get("finish_reason") == "length":
                last = CoachError("budget_exhausted", f"课程生成单次输出达到 {cap} token 上限，请缩小单次课程范围。")
                cap = min(cap * 2, 128000)
                text_instruction = (instruction + "\n注意: 上次输出达到 token 上限被截断。"
                                    "这次只输出 JSON 本身, 所有文本字段尽量简短, 不要输出任何额外内容。")
                continue
            try:
                return _json_from(content)
            except CoachError as exc:
                last = exc
        raise last

    def _skill(self):
        if not self.skill_text:
            return ""
        return "\n\n【教学技能: 入门微课编写】\n" + self.skill_text + "\n"

    def _system(self):
        """系统提示 = 常量指令 + 教学技能文本。

        技能文本原来拼在每个阶段的用户指令末尾, 各阶段前缀从第一个字就不同,
        服务端前缀缓存几乎命不中; 放进系统提示后每次调用的前缀逐字相同,
        缓存可跨阶段命中, 内容也只发一份。"""
        return self.SYSTEM + self._skill()

    # -- 各阶段 ------------------------------------------------------
    def spec(self, spec, request):
        return self._ask(
            "把课程需求补全成 CourseSpec。只返回 JSON, 字段: title, goal, concept_ids "
            "(知识点英文 id 列表), prerequisites (先修要求), slide_count, pass_rule。",
            {"request": request, "current": spec.to_dict()})

    def outline(self, spec):
        return self._ask(
            "给出课程大纲。只返回 JSON: {\"lessons\":[{\"lesson_id\",\"title\",\"slides\":["
            "{\"slide_id\",\"type\",\"title\",\"goal\",\"concept_ids\",\"board_intent\","
            "\"step_id\"}]}]}。"
            "type 只能是 concept/demonstration/prediction/exercise/comparison/recap。"
            "每一页都要服务一个具体目标, 每个知识点都要有练习页或预测页。"
            "step_id 是该页所属教学步骤: 先把每个概念拆成有序微步骤 (如数气拆中心孤子→"
            "边角孤子→连子并集→异色减气→一气→提子), 同一步骤的多页用同一 step_id, "
            "不同微步骤不要共用一个粗标签; 并行微步骤 (如中心与边角孤子) 排页顺序可以相邻但概念上不互为前置。",
            {"spec": spec.to_dict()})

    def blueprint(self, spec, outline=None):
        return self._ask(
            "你是教学规划器。根据课程规格与大纲页面构建教学步骤 DAG。只返回 JSON: "
            "{\"steps\":[{\"step_id\",\"concept\",\"objective\",\"prerequisites\":[前置step_id],"
            "\"board_requirements\":{\"required\":true/false,\"features\":[...]},"
            "\"learner_action\",\"expected_observation\",\"assessment\",\"page_ids\":[slide_id]}]}。"
            "要求: 每个核心概念至少一步, 概念太粗时拆微步骤 (数气至少拆中心孤子/边角孤子/"
            "连块并集/异色减气/一气/提子); prerequisites 只能引用已存在的 step_id, 整体无环; "
            "可并行的步骤不要互设前置; features 只能取 " + "/".join(BLUEPRINT_BOARD_FEATURES) + "; "
            "page_ids 覆盖大纲每一页 (封面与回顾页可空), assessment 写该步用什么练习检验掌握。",
            {"spec": spec.to_dict(), "outline": outline or {}})

    def repair_blueprint(self, spec, outline, blueprint, issues):
        return self._ask(
            "下面的教学蓝图没通过检查。请按问题清单的诊断码修蓝图 (补步骤/改前置/改特征/补映射), "
            "其他步骤保持不变。只返回完整 JSON: {\"steps\":[...]} (字段与规划蓝图相同), "
            "不要返回解释文字。",
            {"spec": spec.to_dict(), "outline": outline or {},
             "blueprint": blueprint, "issues": issues})

    def repair_outline(self, spec, outline, issues):
        return self._ask(
            "下面的大纲没通过检查, 请按问题清单改, 其他部分保持不变。"
            "只返回 JSON: {\"lessons\":[{\"lesson_id\",\"title\",\"slides\":["
            "{\"slide_id\",\"type\",\"title\",\"goal\",\"concept_ids\"}]}]}。",
            {"spec": spec.to_dict(), "outline": outline, "issues": issues})

    def materials(self, spec, outline):
        life_help = ""
        if spec.evidence_required:
            life_help = (
                " 这是基础死活课, 每份素材必须另写 life 声明: "
                "{\"target\": 目标棋块上的一个坐标, \"attacker\": 攻方颜色 b/w, "
                "\"result\": \"dead\" 或 \"alive\"}。服务端会用有限搜索按你的声明核对: "
                "搜出 dead/alive 且与声明一致才算证明成功, 等级由服务端写, 不要自己报 evidence 等级。"
                "眼形用 intent 摆: group 写围住眼位空间的全部本方子, liberties 写眼位点"
                "(如菱形 group 写 8 子、liberties 写 [\"B2\"]; 两只独立眼 liberties 写两个眼点)。"
                "attacker 是要提掉目标棋块的一方, 与目标棋块异色。")
        return self._ask(
            "为大纲准备棋盘素材。本次只为输入大纲里的页面准备素材, 其它页面的素材不要返回。"
            "只返回 JSON: {\"materials\":[{\"material_id\",\"size\","
            "\"turn\",\"intent\":{\"coord\",\"color\",\"liberties\",\"group\"},\"goal\","
            "\"life\":{\"target\",\"attacker\",\"result\"},"
            "\"targets\":[{\"name\",\"coord\",\"color\"}],\"notes\":[{\"note_id\",\"coord\","
            "\"text\"}],\"variations\":[{\"variation_id\",\"moves\",\"expect_captures\"}]}]}。"
            "不要自己摆围子: 用 intent 说明目标棋块在哪 (如 D6)、什么颜色 (w 或 b)、"
            "要留哪几口气 (如 [\"D5\"]), 服务端会按规则把对手的围子摆好, 局面不会算错。"
            "group 写目标棋块的全部棋子 (如 [\"A1\",\"B1\"]), 单独一块就不用写。"
            "要在一块棋盘上比较两种局面时, group 写多个目标子 (如 [\"A5\",\"B2\"] = "
            "边上一颗、角上一颗), liberties 列出它们各自的气 (如 [\"A4\",\"C3\"]); "
            "不要把两种局面拆成两块素材, 一页只看得到一块棋盘。"
            "size 默认 9, turn 是下一个行棋方。"
            "turn 必须是提子的一方: 目标棋块被围住时, 是对方在它最后一口气上提子, "
            "所以 turn 不能和 intent.color 一样。"
            "变化的第一手必须落在 intent.liberties 里, expect_captures 是这一手之后提掉的子数; "
            "留一口气时 expect_captures 是 1, 留两口气时这一手提不掉子, 写 0。"
            "每个素材都要能支撑它承担的教学目标, 变化最多 12 手。"
            + life_help,
            {"spec": spec.to_dict(), "outline": outline})

    def deck(self, spec, outline, materials, facts=None):
        life_help = ""
        if spec.evidence_required:
            life_help = (
                " facts 里每份素材都有 life (服务端搜索结论 result 与完整主变 variation) "
                "和目标棋块的 eyes 眼形事实; 讲解与练习的结论必须与搜索结论一致, "
                "死活结论不要讲反。")
        return self._ask(
            "写出课件。本次只写输入大纲里的页面, 其它页面不要返回, 多批结果由服务端合并。"
            "只返回 JSON: {\"lessons\":[{\"lesson_id\",\"title\",\"slides\":["
            "{\"slide_id\",\"type\",\"title\",\"concept_ids\",\"board_ref\",\"narration\","
            "\"step_id\",\"steps\":[{\"id\",\"action\",\"target_ref\"}]}]}],"
            "\"teacher\":{\"slides\":{\"slide-02\":{\"goal\",\"hints\":[\"第一级\",\"第二级\"],"
            "\"answer\",\"correct_moves\":[],\"feedback\":{\"wrong\":\"\",\"correct\":\"\"}}}}}。"
            "每页的 step_id 必须填大纲/blueprint 给的步骤 id, 写页面时只完成该步骤的目标"
            "(该步的棋形特征以 outline.blueprint 的 board_requirements 为准), 不要在本页顺手教后一步;"
            "board_ref 用素材的 material_id; steps 的 action 只能是 highlight_group、"
            "mark_liberties、show_annotation、play_variation、seek_position、ask_question、"
            "show_hint、assign_exercise、navigate_slide。"
            "steps 的 target_ref 只写对象本身, 不要带素材前缀: "
            "highlight_group/mark_liberties 写素材里的 targets 名 (如 group-target) 或坐标, "
            "show_annotation 写 note_id, play_variation 写 variation_id, "
            "ask_question/show_hint/assign_exercise 写本页的 slide_id。"
            "练习页与预测页必须写分级提示和标准答案, 讲解里不要直接写出答案。"
            + life_help,
            {"spec": spec.to_dict(), "outline": outline, "materials": materials,
             "facts": facts or {}})

    def review(self, spec, outline, deck, teacher, materials, verification):
        result = self._ask(
            "你是内容审查员。检查这份课件的目标一致性、表述难度、提示递进与答案展示阶段。"
            "只返回 JSON: {\"issues\":[{\"slide_id\",\"severity\",\"evidence_ref\","
            "\"suggested_fix\"}]}。没问题就返回空列表。",
            {"spec": spec.to_dict(), "outline": outline, "deck": deck,
             "teacher": teacher, "materials": materials, "verification": verification})
        if isinstance(result, dict):
            return result
        return {"issues": []}

    def repair_materials(self, spec, materials, issues, facts=None):
        life_help = ""
        if spec.evidence_required:
            life_help = (
                " facts.life 是服务端搜索结论: result 是实际死活, variation 是完整主变, "
                "conditions 是搜索条件。声明与 result 不符时优先改 life.result 对齐搜索结论"
                "(或改棋形), 并保留 life 声明的 target/attacker。")
        return self._ask(
            "下面的素材没通过棋理验证, 请只改有问题的部分, 其余保持不变。"
            "facts 是服务端从实际棋盘算出来的事实: facts.board 是棋盘文本图 "
            "(X 是黑子, O 是白子, 字母是列、数字是行), "
            "facts.targets 是每个目标棋块实测的气点。"
            "优先用 intent 重写素材 (coord/color/liberties/group), 围子交给服务端摆;"
            "变化的落子必须是该棋块的气点, expect_captures 必须等于实际提子数。"
            "行棋方 (turn) 必须是提子的一方: 目标棋块被围时, 对方在它最后一口气上提子, "
            "turn 不能和目标棋块同色。"
            + life_help
            + "只返回 JSON: {\"materials\":[{\"material_id\",\"size\",\"turn\","
            "\"life\":{\"target\",\"attacker\",\"result\"},"
            "\"stones\":{\"b\":[],\"w\":[]},\"targets\":[{\"name\",\"coord\","
            "\"color\"}],\"notes\":[{\"note_id\",\"coord\",\"text\"}],"
            "\"variations\":[{\"variation_id\",\"moves\",\"expect_captures\"}]}]}。",
            {"spec": spec.to_dict(), "materials": materials, "issues": issues,
             "facts": facts or {}})

    def repair_deck(self, spec, deck, teacher, materials, issues):
        pages = self._focus_slides(deck, teacher, issues)
        names = "、".join(item["slide_id"] for item in pages) or "(没有点名页面)"
        return self._ask(
            "审查没通过。下面这些页面要改: " + names + "。"
            "只改这些页面, 其他页面一个也不要返回。"
            "每条问题里的 target_text 是页面里必须去掉的内容 (答案坐标或答案原句)。"
            "改法: 用棋理或位置的说法代替它, 不要换个说法把答案继续写出来。"
            "例: 原句「黑棋如果下在标记的A6点, 白棋会不会被提掉?」"
            "改成「黑棋如果下在白棋最后一口气的地方, 白棋会不会被提掉?」。"
            "必须真的改写: 和原文一字不差的页面等于没改。"
            "问题里带 code/step_id 的属于计划层诊断: 按 suggested_fix 执行对应操作 "
            "(补前置步/换素材/重排/补互动), 保留页面的 step_id 不乱改归属。"
            "只返回 JSON: {\"slides\":[{\"slide_id\",\"type\",\"title\","
            "\"concept_ids\",\"board_ref\",\"narration\",\"step_id\","
            "\"steps\":[{\"id\",\"action\",\"target_ref\"}]}]}。",
            {"spec": spec.to_dict(), "issues": issues, "pages": pages})

    @staticmethod
    def _focus_slides(deck, teacher, issues):
        """把问题点名的页面连同教师材料单独摘出来, 让模型只盯着这几页改。"""
        wanted = []
        for issue in issues or []:
            slide_id = _as_text((issue or {}).get("slide_id"))
            if slide_id and slide_id not in wanted:
                wanted.append(slide_id)
        teacher_slides = (teacher or {}).get("slides") or {}
        pages = []
        for lesson in (deck or {}).get("lessons") or []:
            for slide in lesson.get("slides") or []:
                slide_id = slide.get("slide_id")
                if slide_id not in wanted:
                    continue
                pages.append({"slide_id": slide_id, "type": slide.get("type"),
                              "title": slide.get("title"),
                              "concept_ids": slide.get("concept_ids"),
                              "board_ref": slide.get("board_ref"),
                              "narration": slide.get("narration"),
                              "steps": slide.get("steps"),
                              "teacher": teacher_slides.get(slide_id) or {}})
        return pages

    def revise(self, spec, bundle, slide_ids, operation, instruction):
        return self._ask(
            f"这是局部修订 (操作: {operation})。只改指定的页面, 其他页面不要动。"
            "只返回 JSON: {\"slides\":[{\"slide_id\",\"type\",\"title\",\"concept_ids\","
            "\"board_ref\",\"narration\",\"steps\":[{\"id\",\"action\",\"target_ref\"}]}],"
            "\"teacher\":{\"slide-02\":{\"goal\",\"hints\":[],\"answer\",\"correct_moves\":[],"
            "\"feedback\":{}}},\"materials\":{},\"removed_slide_ids\":[]}。",
            {"spec": spec.to_dict(), "operation": operation, "instruction": instruction,
             "target_slides": [slide for slide in bundle.slides()
                               if slide.get("slide_id") in (slide_ids or [])],
             "current_teacher": bundle.teacher})


class TemplateCourseDrafter(CourseDrafter):
    """Explicit test/demo fixture. Production authoring uses ModelCourseDrafter."""

    name = "template"

    def __init__(self, bundle=None, keywords=None):
        from .course_store import build_capture_beginner
        self.bundle = bundle or build_capture_beginner()
        manifest = self.bundle.manifest
        self.title = manifest.get("title") or ""
        self.goal = manifest.get("goal") or ""
        self.concepts = list(manifest.get("concept_ids") or [])
        self.keywords = list(keywords or ["气", "提子", "吃子", "atari", "liberties",
                                          "capture"])

    def _matches(self, spec, request):
        text = " ".join(str(item or "") for item in
                        (spec.goal, spec.title, request.get("goal"), request.get("title")))
        if not any(word in text for word in self.keywords):
            return False
        if spec.concept_ids and not set(spec.concept_ids) <= set(self.concepts):
            return False
        return True

    def spec(self, spec, request):
        if not self._matches(spec, request):
            raise CoachError("provider_error",
                             "没有配置模型, 当前主题没有可用的内置模板",
                             template=self.title, keywords=self.keywords)
        return {"title": spec.title or self.title,
                "goal": spec.goal or self.goal,
                "concept_ids": list(self.concepts),
                "prerequisites": list(self.bundle.manifest.get("prerequisites") or [])}

    def outline(self, spec):
        lessons = []
        for lesson in self.bundle.deck.get("lessons") or []:
            plans = []
            for slide in lesson.get("slides") or []:
                plans.append({"slide_id": slide.get("slide_id"),
                              "type": slide.get("type"),
                              "title": slide.get("title"),
                              "goal": slide.get("title"),
                              "concept_ids": list(slide.get("concept_ids") or [])})
            lessons.append({"lesson_id": lesson.get("lesson_id"),
                            "title": lesson.get("title"), "slides": plans})
        return {"lessons": lessons}

    def materials(self, spec, outline):
        return {"materials": [dict(body) for body in self.bundle.materials.values()]}

    def blueprint(self, spec, outline=None):
        # 内置模板的步骤直接由其页面派生 (每页一步 scaffold), 与编排兜底同源。
        return derive_blueprint_from_outline(spec, outline or self.outline(spec))

    def deck(self, spec, outline, materials, facts=None):
        return {"lessons": json.loads(json.dumps(self.bundle.deck.get("lessons") or [])),
                "teacher": json.loads(json.dumps(self.bundle.teacher.get("slides") or {}))}

    def review(self, spec, outline, deck, teacher, materials, verification):
        return {"issues": []}

    def revise(self, spec, bundle, slide_ids, operation, instruction):
        # 内置模板没有新的文字可写, 局部修订要靠模型。
        raise CoachError("provider_error",
                         "内置模板不支持局部修订, 请先在设置里配置模型",
                         template=self.title)


# --------------------------------------------------------------- 编排 ---

class CourseAuthor:
    """§10 的生成流水线: 七阶段 + 关口 + 发布 + 局部修订。"""

    def __init__(self, store, courses, drafter=None, runtime=None, learner_id="local",
                 drafter_factory=None, skill_loader=None, max_fix_rounds=2):
        self.store = store
        self.courses = courses
        self.drafter = drafter
        self.drafter_factory = drafter_factory
        self.runtime = runtime
        self.learner_id = learner_id
        self.skill_loader = skill_loader
        self.max_fix_rounds = max(0, int(max_fix_rounds or 0))

    def _pick_drafter(self, config=None, run_id=None, request=None):
        """Resolve the author using this run's saved model configuration."""
        if self.drafter_factory is not None:
            try:
                drafter = self.drafter_factory(config, request)
            except TypeError:
                drafter = self.drafter_factory(config)
        else:
            drafter = self.drafter
        if isinstance(drafter, ModelCourseDrafter) and run_id:
            drafter.on_response = lambda data: self._model_response(run_id, data)
            drafter.session_id = self.store.run(run_id)["thread_id"]
        return drafter

    @staticmethod
    def _slide_batches(outline, size=AUTHOR_BATCH_SLIDES):
        """把大纲页面按课次切成每批至多 size 页的子大纲 (分批生成用)。

        整份课件一次写完, 单次输出随页数线性涨, 高强度下光推理加正文就
        撞单次上限; 按批生成后单次输出只随批大小走, 整单累计再多页也够。
        """
        batches = []
        for lesson in (outline or {}).get("lessons") or []:
            slides = (lesson or {}).get("slides") or []
            for start in range(0, len(slides), size):
                chunk = dict(lesson)
                chunk["slides"] = slides[start:start + size]
                batches.append({"lessons": [chunk]})
        return batches or [{"lessons": []}]

    @staticmethod
    def _merge_deck_parts(parts):
        """合并分批写出的课件: 按 lesson_id 分组、按 slide_id 去重 (先到先留)。

        写手偶尔无视本批范围返回整份课件时, 靠去重兜住不会重复成页。
        """
        lessons = []
        by_lesson = {}
        seen_slides = set()
        teacher = {}
        for raw in parts or []:
            raw = raw or {}
            groups = []
            if isinstance(raw.get("slides"), list):
                groups.append({"lesson_id": "lesson-01", "slides": raw["slides"]})
            groups.extend(lesson or {} for lesson in raw.get("lessons") or [])
            for lesson in groups:
                lesson_id = str(lesson.get("lesson_id") or "lesson-01")
                if lesson_id not in by_lesson:
                    entry = {"lesson_id": lesson_id,
                             "title": str(lesson.get("title") or ""), "slides": []}
                    by_lesson[lesson_id] = entry
                    lessons.append(entry)
                for slide in lesson.get("slides") or []:
                    slide_id = (slide or {}).get("slide_id")
                    if slide_id and slide_id in seen_slides:
                        continue
                    if slide_id:
                        seen_slides.add(slide_id)
                    by_lesson[lesson_id]["slides"].append(slide)
            teacher_raw = raw.get("teacher") or {}
            if isinstance(teacher_raw, dict) and isinstance(teacher_raw.get("slides"), dict):
                teacher_raw = teacher_raw["slides"]
            if isinstance(teacher_raw, dict):
                for slide_id, note in teacher_raw.items():
                    teacher.setdefault(slide_id, note)
        return {"lessons": lessons, "teacher": {"slides": teacher}}

    def _model_response(self, run_id, data):
        run = self.store.run(run_id)
        usage = dict(run.get("usage") or {})
        usage["model_calls"] = usage.get("model_calls", 0) + 1
        usage["total_tokens"] = usage.get("total_tokens", 0) + int(data.get("total_tokens") or 0)
        usage["input_tokens"] = usage.get("input_tokens", 0) \
            + int(data.get("input_tokens") or 0)
        usage["cached_tokens"] = usage.get("cached_tokens", 0) \
            + int(data.get("cached_tokens") or 0)
        if usage["input_tokens"] > 0:
            usage["cache_hit_rate"] = round(
                usage["cached_tokens"] / usage["input_tokens"], 4)
        # 计费口径与工具路径一致: 只计新增输入 (输入减缓存) + 输出,
        # 缓存命中的历史重发不重复烧名义上限。
        call_billable = max(0, int(data.get("input_tokens") or 0)
                             - int(data.get("cached_tokens") or 0)) \
            + max(0, int(data.get("total_tokens") or 0)
                  - int(data.get("input_tokens") or 0))
        usage["billable_tokens"] = usage.get("billable_tokens", 0) + call_billable
        self.store.update_run(run_id, usage=usage)
        self._emit(run_id, "model.completed", data)
        # 整单累计预算只防跑飞: 一门课分多批生成本来就要十几万 token,
        # 上限给到百万级与 80 次调用, 越界才停 (usage 已先落盘便于核账)。
        budget = run.get("budget") or {}
        max_calls = int(budget.get("max_model_calls") or AUTHOR_MAX_MODEL_CALLS)
        max_total = int(budget.get("max_total_tokens") or AUTHOR_MAX_TOTAL_TOKENS)
        if usage["model_calls"] > max_calls or usage["billable_tokens"] > max_total:
            raise CoachError(
                "budget_exhausted",
                f"课程生成累计用量超过预算: {usage['model_calls']} 次调用、"
                f"{usage['billable_tokens']} 计费 tokens (上限 {max_calls} 次、{max_total} tokens)。")

    # ------------------------------------------------------------ 任务
    def create_task(self, request, thread_id=None, kind="generation", course_id=None):
        """建一个生成/修订任务 (一次 Run)。"""
        request = dict(request or {})
        course_id = str(course_id or request.get("course_id") or "").strip()
        if not thread_id:
            thread_id = self._thread(course_id, kind)
        model_config = request.get("model_config") or {}
        run = self.store.create_run(thread_id, role="author", backend="api",
                                    model_config=model_config,
                                    parent_run_id=request.get("parent_run_id"),
                                    budget={"max_output_tokens": author_output_cap(
                                                (model_config or {}).get("effort")),
                                            "max_total_tokens": AUTHOR_MAX_TOTAL_TOKENS,
                                            "max_model_calls": AUTHOR_MAX_MODEL_CALLS,
                                            "max_steps": 48,
                                            "max_tool_calls": 0, "deadline_seconds": 3600})
        checkpoint = {"goal": str(request.get("goal") or request.get("title") or ""),
                      "kind": kind, "request": request, "course_id": course_id,
                      "stages": {}, "artifacts": [], "started_monotonic": time.monotonic()}
        self.store.update_run(run["run_id"], checkpoint=checkpoint)
        return self.store.run(run["run_id"])

    def _thread(self, course_id, kind):
        """生成任务自己的会话: 不跟学生的课程会话混在一起。"""
        self.store.ensure_learner(self.learner_id)
        resource_key = f"course-author:{kind}:{course_id or 'new'}"
        thread = self.store.create_thread(self.learner_id, "course-author", resource_key,
                                         title=f"课程生成 {course_id or ''}".strip(),
                                         is_default=0)
        return thread["thread_id"]

    # ------------------------------------------------------------ 执行
    def execute(self, run_id):
        """跑完生成流水线 (可从检查点续跑)。"""
        run = self.store.run(run_id)
        if run is None:
            raise CoachError("resource_missing", f"运行不存在: {run_id}")
        checkpoint = dict(run.get("checkpoint") or {})
        kind = checkpoint.get("kind") or "generation"
        self.store.update_run(run_id, status="running")
        if self.runtime is not None:
            self.runtime.emit(run_id, "run.started", {"role": "author",
                                                      "kind": kind})
        try:
            if kind == "revision":
                report = self._run_revision(run_id, checkpoint)
            else:
                report = self._run_generation(run_id, checkpoint)
        except CoachError as exc:
            self.store.update_run(run_id, status="failed", error=f"{exc.code}: {exc.message}")
            if self.runtime is not None:
                self.runtime.emit(run_id, "run.finished", {"status": "failed",
                                                           "error": exc.message})
            raise
        except Exception as exc:            # noqa: BLE001
            self.store.update_run(run_id, status="failed", error=str(exc))
            if self.runtime is not None:
                self.runtime.emit(run_id, "run.finished", {"status": "failed", "error": str(exc)})
            raise
        status = report.get("status") or "succeeded"
        run_status = {"succeeded": "succeeded", "needs_review": "awaiting_review",
                      "failed": "failed"}.get(status, "partial")
        current = dict(self.store.run(run_id).get("checkpoint") or {})
        self.store.update_run(run_id, status=run_status, error=report.get("error") or "",
                              checkpoint=self._checkpoint_with(report, current))
        if self.runtime is not None:
            self.runtime.emit(run_id, "run.finished", {"status": run_status,
                                                       "course_id": report.get("course_id"),
                                                       "version": report.get("version"),
                                                       "result": status})
        return report

    def _checkpoint_with(self, report, checkpoint):
        out = dict(checkpoint)
        out["report"] = report
        out["stages"] = report.get("stages") or out.get("stages") or {}
        out["artifacts"] = report.get("artifacts") or []
        return out

    def _cancelled(self, run_id):
        return self.runtime is not None and self.runtime.is_cancelled(run_id)

    def _emit(self, run_id, event_type, payload):
        if self.runtime is not None:
            self.runtime.emit(run_id, event_type, payload)

    def _save_stage(self, run_id, checkpoint, stage, payload):
        """阶段产物落检查点: 原地改 stages, 续跑时不会丢。"""
        stages = checkpoint.setdefault("stages", {})
        stages[stage] = payload
        self.store.update_run(run_id, checkpoint=checkpoint)
        return checkpoint

    # ------------------------------------------------------------ 生成
    def _run_generation(self, run_id, checkpoint):
        request = dict(checkpoint.get("request") or {})
        drafter = self._pick_drafter(request.get("model_config"), run_id, request)
        stages = dict(checkpoint.get("stages") or {})
        log = IssueLog("issue")
        report = {"schema": "llmboard.course-generation.v1", "kind": "generation",
                  "stages": stages, "issues": [], "artifacts": []}

        # 1) 目标解析 -----------------------------------------------------
        spec = CourseSpec.from_dict(request.get("spec") or {})
        spec.course_id = str(request.get("course_id") or spec.course_id or
                             _slug(request.get("title") or request.get("goal") or "course"))
        spec.title = spec.title or str(request.get("title") or "")
        spec.goal = spec.goal or str(request.get("goal") or "")
        spec.concept_ids = spec.concept_ids or [str(item) for item in
                                                (request.get("concept_ids") or [])]
        spec.prerequisites = spec.prerequisites or [str(item) for item in
                                                    (request.get("prerequisites") or [])]
        spec.learner_summary_ref = spec.learner_summary_ref or str(
            request.get("learner_summary_ref") or "")
        count = _as_int(request.get("slide_count"))
        if count:
            spec.slide_count = count
        span = request.get("slide_range")
        if isinstance(span, (list, tuple)) and len(span) >= 2:
            low, high = _as_int(span[0]), _as_int(span[1])
            if low and high and low <= high:
                spec.slide_range = (low, high)
        if request.get("evidence_required"):
            spec.evidence_required = True
        if not spec.slide_count:
            spec.slide_count = int(spec.slide_range[0])
        if "spec" not in stages:
            self._emit(run_id, "stage.started", {"stage": "spec"})
            self._emit(run_id, "skill.loaded", {"skill": "beginner-course-authoring",
                                                 "stage": "spec"})
            try:
                spec.merge(drafter.spec(spec, request))
            except CoachError:
                raise
            if _is_life_topic(spec):
                spec.evidence_required = True
            spec.generation_config = {
                **dict(request.get("model_config") or {}),
                "source": "builtin-coach" if isinstance(drafter, ModelCourseDrafter) else "fixture",
                "run_id": run_id, "drafter": drafter.name,
            }
            spec.validate(log)
            if log.errors():
                return self._finish(run_id, report, log, "目标解析", "spec")
            stages["spec"] = spec.to_dict()
            checkpoint = self._save_stage(run_id, checkpoint, "spec", stages["spec"])
            self._emit(run_id, "stage.completed", {"stage": "spec"})
        else:
            spec = CourseSpec.from_dict(stages["spec"])
        report["spec"] = spec.to_dict()
        report["course_id"] = spec.course_id
        self._emit(run_id, "artifact.saved", {"kind": "course-spec",
                                              "course_id": spec.course_id})

        # 2) 大纲 (不过就定位问题局部修订) ---------------------------------
        if "outline" not in stages:
            self._emit(run_id, "stage.started", {"stage": "outline"})
            outline = drafter.outline(spec) or {"lessons": []}
            outline_issues = self._check_outline(spec, outline)
            for attempt in range(self.max_fix_rounds + 1):
                if not outline_issues.errors():
                    break
                if attempt >= self.max_fix_rounds:
                    break
                try:
                    patched = drafter.repair_outline(spec, outline,
                                                    outline_issues.items) or {}
                except CoachError as exc:
                    log.warn("", f"大纲修订没有完成: {exc.message}", "按问题清单手工调大纲")
                    break
                fixed = patched.get("lessons")
                if not fixed:
                    break
                outline = {"lessons": fixed}
                outline_issues = self._check_outline(spec, outline)
            if outline_issues.errors():
                log.extend(outline_issues.items)
                return self._finish(run_id, report, log, "大纲", "outline")
            stages["outline"] = outline
            checkpoint = self._save_stage(run_id, checkpoint, "outline", outline)
            self._emit(run_id, "stage.completed", {"stage": "outline"})
        else:
            outline = stages["outline"]
        report["outline"] = outline

        # 2.5) 教学蓝图 (增量规划: 页面生成前先有带前置关系的步骤 DAG;
        # 结构不对在动笔写页之前修, 与大纲合看; 修不了由服务端脚手架兜底
        # 补齐映射后仍不过才停在 needs_review, 不发布无推导的课)。
        if "blueprint" not in stages:
            self._emit(run_id, "stage.started", {"stage": "blueprint"})
            blueprint = {"schema": BLUEPRINT_SCHEMA, "version": 1, "steps": []}
            try:
                try:
                    raw_blueprint = drafter.blueprint(spec, outline) or {}
                except TypeError:
                    raw_blueprint = drafter.blueprint(spec) or {}
            except CoachError as exc:
                log.warn("", f"教学蓝图规划没有完成: {exc.message}",
                         "按大纲派生步骤脚手架后继续")
                raw_blueprint = {}
            blueprint = normalize_blueprint(raw_blueprint, spec)
            if not blueprint["steps"]:
                blueprint = derive_blueprint_from_outline(spec, outline)
                log.warn("", "没有生成教学蓝图, 已按大纲派生步骤脚手架",
                         "步骤的目标与页面来自大纲实际内容, 仍按步验证")
            blueprint = bind_blueprint_pages(blueprint, outline)
            plan = {"issues": [], "status": "ready"}
            for attempt in range(self.max_fix_rounds + 1):
                plan = check_derivation_plan(spec, blueprint, outline=outline,
                                             strict=True)
                operations = blueprint_repair_operations(plan["issues"], blueprint)
                self._emit(run_id, "validation.completed",
                           {"stage": "blueprint", "status": plan["status"],
                            "issues": len(plan["issues"]), "attempt": attempt,
                            "repair_operations": operations,
                            "ready_steps": blueprint_ready_steps(blueprint)})
                if plan["status"] == "ready":
                    break
                if attempt >= self.max_fix_rounds:
                    break
                patched_blueprint = {}
                try:
                    try:
                        patched_blueprint = drafter.repair_blueprint(
                            spec, outline, blueprint, plan["issues"]) or {}
                    except TypeError:
                        patched_blueprint = {}
                except CoachError as exc:
                    log.warn("", f"蓝图修订没有完成: {exc.message}", "走服务端兜底补齐")
                    patched_blueprint = {}
                candidate = normalize_blueprint(patched_blueprint, spec)
                if candidate["steps"]:
                    blueprint = bind_blueprint_pages(candidate, outline)
                else:
                    # 模型修不动时: 结构/盘面类问题按降级阶梯处理首个失败步,
                    # 其余问题兜底补齐映射/覆盖 (不因启发式概念链误杀整门课)。
                    first = plan["issues"][0] if plan["issues"] else {}
                    today_step = str(first.get("step_id") or "")
                    if first.get("code") in (
                            "derivation_cycle", "derivation_unknown_prerequisite",
                            "derivation_board_feature", "derivation_invalid_step") \
                            and today_step in _blueprint_index(blueprint):
                        blueprint, _op = apply_blueprint_fallback(
                            blueprint, today_step, spec)
                    blueprint = ensure_blueprint_coverage(spec, blueprint, outline)
            # 统一严格: 蓝图阶段与工具路径同一门槛, 任何诊断未过都不进素材/页面生成。
            plan = check_derivation_plan(spec, blueprint, outline=outline, strict=True)
            if plan["issues"]:
                log.extend(plan["issues"])
            if plan["status"] != "ready":
                report["blueprint"] = blueprint
                return self._finish(run_id, report, log, "教学蓝图", "blueprint")
            stages["blueprint"] = blueprint
            checkpoint = self._save_stage(run_id, checkpoint, "blueprint", blueprint)
            self._emit(run_id, "stage.completed",
                       {"stage": "blueprint",
                        "ready_steps": blueprint_ready_steps(blueprint)})
        else:
            blueprint = stages["blueprint"]
        report["blueprint"] = blueprint
        # 素材/页面生成都在蓝图之下进行: 大纲载荷带上 blueprint, 写手按步完成目标。
        gen_outline = dict(outline)
        gen_outline["blueprint"] = blueprint

        # 3) 素材 (按页分批生成, 压住单次输出体积; 整份归一化后一道验证) -----
        if "materials" not in stages:
            self._emit(run_id, "stage.started", {"stage": "materials"})
            materials = {}
            index = 0
            for batch_outline in self._slide_batches(gen_outline):
                raw_materials = drafter.materials(spec, batch_outline) or {}
                for item in raw_materials.get("materials") or []:
                    index += 1
                    body = _normalize_material(item, index)
                    materials[body["material_id"]] = body
            stages["materials"] = materials
            checkpoint = self._save_stage(run_id, checkpoint, "materials", materials)
            self._emit(run_id, "stage.completed", {"stage": "materials"})
        else:
            materials = stages["materials"]
        report["materials"] = materials

        # 4) 棋理验证 (不过就定位问题局部修订, 再回到验证) -----------------
        self._emit(run_id, "stage.started", {"stage": "verification"})
        verification = None
        for attempt in range(self.max_fix_rounds + 1):
            verification = verify_materials(materials,
                                            evidence_required=spec.evidence_required)
            if spec.evidence_required:
                self._record_evidence(spec, materials)
            stages["verification"] = verification
            checkpoint = self._save_stage(run_id, checkpoint, "verification", verification)
            self._emit(run_id, "validation.completed",
                       {"stage": "verification", "status": verification["status"],
                        "issues": len(verification["issues"]), "attempt": attempt})
            if verification["status"] == "ready":
                self._emit(run_id, "stage.completed", {"stage": "verification"})
                break
            if attempt >= self.max_fix_rounds:
                log.extend(verification["issues"])
                return self._finish(run_id, report, log, "棋理验证", "materials")
            try:
                repaired = drafter.repair_materials(spec, materials,
                                                  verification["issues"],
                                                  verification.get("facts") or {}) or {}
            except CoachError as exc:
                log.warn("", f"素材修订没有完成: {exc.message}", "按问题清单手工改素材")
                repaired = {}
            fixed = merge_materials(materials, repaired.get("materials") or [])
            if not fixed:
                log.extend(verification["issues"])
                return self._finish(run_id, report, log, "棋理验证", "materials")
            materials = fixed
            stages["materials"] = materials
            checkpoint = self._save_stage(run_id, checkpoint, "materials", materials)

        # 5) 页面编写 (同样按页分批, 合并后一次归一化) -------------------------
        if "deck" not in stages:
            self._emit(run_id, "stage.started", {"stage": "deck"})
            parts = []
            for batch_outline in self._slide_batches(gen_outline):
                parts.append(drafter.deck(spec, batch_outline, materials,
                                          verification.get("facts") or {}) or {})
            raw_deck = self._merge_deck_parts(parts)
            deck, teacher, deck_log = normalize_deck(spec, outline, materials, raw_deck,
                                                     verification["facts"])
            stages["deck"] = deck
            stages["teacher"] = teacher
            checkpoint = self._save_stage(run_id, checkpoint, "deck", deck)
            self._save_stage(run_id, checkpoint, "teacher", teacher)
            self._emit(run_id, "stage.completed", {"stage": "deck"})
            log.extend(deck_log.items)
        else:
            deck = stages["deck"]
            teacher = stages.get("teacher") or {}
        report["deck"] = deck
        report["teacher"] = teacher

        # 6) 教学审查 -----------------------------------------------------
        self._emit(run_id, "stage.started", {"stage": "review"})
        model_issues = []
        try:
            reviewed = drafter.review(spec, outline, deck, teacher, materials,
                                           verification) or {}
            model_issues = reviewed.get("issues") or []
        except CoachError:
            raise
        review = None
        redacted = []
        for attempt in range(self.max_fix_rounds + 1):
            bundle_issues = self._bundle_issues(spec, deck, teacher, materials)
            review = review_deck(spec, deck, teacher, materials,
                                  list(model_issues) + bundle_issues,
                                  blueprint=blueprint)
            stages["review"] = review
            checkpoint = self._save_stage(run_id, checkpoint, "review", review)
            self._emit(run_id, "validation.completed",
                       {"stage": "review", "status": review["status"],
                        "issues": len(review["issues"]), "attempt": attempt})
            if review["status"] == "ready":
                break
            if attempt >= self.max_fix_rounds:
                break
            try:
                patched = drafter.repair_deck(spec, deck, teacher, materials,
                                             review["issues"]) or {}
            except CoachError as exc:
                log.warn("", f"课件修订没有完成: {exc.message}", "按问题清单手工改页面")
                patched = {}
            deck, teacher = merge_deck(deck, teacher, patched)
            # 模型没改掉的泄题, 服务端按棋理规则兜底脱敏, 再回到审查。
            redacted = self._redact_leaks(deck, teacher, verification.get("facts") or {})
            for item in redacted:
                log.warn(item["slide_id"],
                         "模型没有改掉泄题, 服务端已脱敏: " + "; ".join(item["detail"]),
                         "把答案留在教师材料里, 讲解只留引导")
            stages["deck"] = deck
            stages["teacher"] = teacher
            checkpoint = self._save_stage(run_id, checkpoint, "deck", deck)
            self._save_stage(run_id, checkpoint, "teacher", teacher)
            model_issues = []
            if not (patched.get("slides") or patched.get("teacher")):
                break

        if redacted:
            review = review_deck(spec, deck, teacher, materials,
                                 list(model_issues)
                                 + self._bundle_issues(spec, deck, teacher, materials),
                                 blueprint=blueprint)
            stages["review"] = review
            checkpoint = self._save_stage(run_id, checkpoint, "review", review)
            self._emit(run_id, "validation.completed",
                       {"stage": "review", "status": review["status"],
                        "issues": len(review["issues"]), "redacted": len(redacted)})

        if review and review.get("status") == "ready":
            self._emit(run_id, "stage.completed", {"stage": "review"})

        # 7) 发布 ---------------------------------------------------------
        self._emit(run_id, "stage.started", {"stage": "publish"})
        version = self._next_version(spec.course_id)
        bundle = self._build_bundle(spec, deck, teacher, materials, version, verification,
                                    review, blueprint=blueprint)
        status = "ready" if review["status"] == "ready" else "needs_review"
        published = self.courses.write_bundle(bundle, status=status)
        self._emit(run_id, "stage.completed", {"stage": "publish"})
        report["course_id"] = bundle.course_id
        report["version"] = bundle.version
        report["bundle_status"] = published.get("status")
        report["verification"] = published.get("verification")
        if review["status"] != "ready":
            log.extend(review["issues"])
            return self._finish(run_id, report, log, "教学审查", "review",
                                 course_id=bundle.course_id, version=bundle.version)
        report["status"] = "succeeded"
        report["stages"] = stages
        report["issues"] = log.items
        self._save_artifact(run_id, report)
        self._emit(run_id, "artifact.saved", {"kind": "course-bundle",
                                              "course_id": bundle.course_id,
                                              "version": bundle.version,
                                              "status": published.get("status")})
        return report

    # ------------------------------------------------------------ 修订
    def _run_revision(self, run_id, checkpoint):
        request = dict(checkpoint.get("request") or {})
        drafter = self._pick_drafter(request.get("model_config"), run_id, request)
        course_id = str(request.get("course_id") or checkpoint.get("course_id") or "")
        base_version = int(request.get("base_version") or 0)
        operation = str(request.get("operation") or "edit_slide")
        if operation not in REVISION_OPERATIONS:
            raise CoachError("resource_missing", f"未知的修订操作: {operation}")
        slide_ids = [str(item) for item in (request.get("slide_ids") or [])]
        instruction = str(request.get("instruction") or "")
        log = IssueLog("issue")
        report = {"schema": "llmboard.course-revision.v1", "kind": "revision",
                  "course_id": course_id, "base_version": base_version,
                  "operation": operation, "stages": {}, "issues": [], "artifacts": []}
        if not course_id:
            raise CoachError("resource_missing", "修订需要 course_id")
        bundle = self.courses.bundle(course_id, base_version or None)
        spec = CourseSpec.from_dict(bundle.manifest.get("spec") or {})
        spec.course_id = course_id
        spec.title = spec.title or bundle.manifest.get("title") or ""
        spec.goal = spec.goal or bundle.manifest.get("goal") or ""
        spec.concept_ids = spec.concept_ids or list(bundle.manifest.get("concept_ids") or [])
        spec.prerequisites = spec.prerequisites or list(bundle.manifest.get("prerequisites") or [])
        spec.evidence_required = bool(spec.evidence_required
                                      or bundle.manifest.get("evidence_required")
                                      or _is_life_topic(spec))
        spec.generation_config = {
            **dict(request.get("model_config") or {}),
            "source": "builtin-coach" if isinstance(drafter, ModelCourseDrafter) else "fixture",
            "run_id": run_id, "drafter": drafter.name,
        }
        targets = slide_ids or [slide.get("slide_id") for slide in bundle.slides()]
        targets = [item for item in targets if item]
        report["target_slides"] = targets

        patch = drafter.revise(spec, bundle, targets, operation, instruction) or {}
        deck = json.loads(json.dumps(bundle.deck))
        teacher = json.loads(json.dumps(bundle.teacher))
        materials = dict(bundle.materials)
        changed = []

        # 新素材要先过验证器。
        for index, item in enumerate((patch.get("materials") or {}).values(), 1):
            body = _normalize_material(item, index)
            materials[body["material_id"]] = body
        if patch.get("materials"):
            verification_materials = verify_materials(
                materials, evidence_required=spec.evidence_required)
            if verification_materials["status"] != "ready":
                log.extend(verification_materials["issues"])
                return self._finish(run_id, report, log, "素材验证", "materials",
                                    course_id=course_id, base_version=base_version)

        replaced = {}
        for item in patch.get("slides") or []:
            item = dict(item or {})
            slide_id = str(item.get("slide_id") or "").strip()
            if not slide_id:
                continue
            replaced[slide_id] = item
        removed = set(str(item) for item in (patch.get("removed_slide_ids") or []))

        for lesson in deck.get("lessons") or []:
            slides = lesson.get("slides") or []
            kept = []
            for slide in slides:
                slide_id = slide.get("slide_id")
                if slide_id in removed:
                    changed.append(slide_id)
                    continue
                if slide_id in replaced:
                    merged = dict(slide)
                    merged.update(replaced[slide_id])
                    merged["schema"] = "llmboard.lesson-slide.v1"
                    merged["slide_id"] = slide_id
                    kept.append(merged)
                    changed.append(slide_id)
                    continue
                kept.append(slide)
            lesson["slides"] = kept
        added = []
        for slide_id, item in replaced.items():
            if any(slide.get("slide_id") == slide_id
                   for lesson in deck.get("lessons") or []
                   for slide in lesson.get("slides") or []):
                continue
            slide = {"schema": "llmboard.lesson-slide.v1", "slide_id": slide_id,
                     "type": item.get("type") or "exercise",
                     "title": item.get("title") or slide_id,
                     "concept_ids": item.get("concept_ids") or [],
                     "board_ref": item.get("board_ref") or "",
                     "narration": item.get("narration") or "",
                     "steps": item.get("steps") or [],
                     "completion": item.get("completion") or {},
                     "verification_ref": f"verification-{slide_id}"}
            deck["lessons"][-1]["slides"].append(slide)
            added.append(slide_id)
            changed.append(slide_id)

        for slide_id, note in (patch.get("teacher") or {}).items():
            if slide_id in teacher.get("slides") or slide_id in added:
                merged = dict(teacher["slides"].get(slide_id) or {})
                merged.update(dict(note or {}))
                teacher["slides"][slide_id] = merged

        verification = verify_materials(materials,
                                        evidence_required=spec.evidence_required)
        if spec.evidence_required:
            self._record_evidence(spec, materials)
        facts = verification["facts"]
        for lesson in deck.get("lessons") or []:
            for slide in lesson.get("slides") or []:
                truth = _truth_facts(materials, facts, slide)
                if truth:
                    slide["facts"] = truth
                elif slide.get("facts"):
                    slide.pop("facts", None)

        # 局部修订可能增删页面: 页数范围跟着实际页数走, 并写进新版本的 manifest。
        total = sum(len((lesson or {}).get("slides") or [])
                    for lesson in deck.get("lessons") or [])
        low, high = spec.slide_range
        spec.slide_range = (min(low, total), max(high, total))

        review = review_deck(spec, deck, teacher, materials)
        report["stages"] = {"verification": verification, "review": review}
        report["changed_slides"] = sorted(set(changed))
        report["added_slides"] = added
        self._emit(run_id, "validation.completed",
                   {"stage": "revision", "status": review["status"],
                    "issues": len(review["issues"])})

        version = self._next_version(course_id)
        new_bundle = self._build_bundle(spec, deck, teacher, materials, version, verification,
                                        review, base=bundle)
        status = "ready" if review["status"] == "ready" else "needs_review"
        published = self.courses.write_bundle(new_bundle, status=status)
        report["version"] = new_bundle.version
        report["bundle_status"] = published.get("status")
        report["verification"] = published.get("verification")
        if review["status"] != "ready":
            log.extend(review["issues"])
            return self._finish(run_id, report, log, "教学审查", "review",
                                 course_id=course_id, version=new_bundle.version)
        report["status"] = "succeeded"
        report["issues"] = log.items
        self._save_artifact(run_id, report)
        self._emit(run_id, "artifact.saved", {"kind": "course-bundle",
                                              "course_id": course_id,
                                              "version": new_bundle.version})
        return report

    # ------------------------------------------------------------ 关口
    def _check_outline(self, spec, outline, blueprint=None):
        log = IssueLog("outline-issue")
        lessons = outline.get("lessons") or []
        if not lessons:
            log.error("", "大纲没有任何页面", "先排出课程的几页结构")
            return log
        plans = [plan for lesson in lessons for plan in (lesson or {}).get("slides") or []]
        low, high = spec.slide_range
        if not low <= len(plans) <= high:
            log.error("", f"大纲有 {len(plans)} 页, 超出 {low}-{high} 页",
                      "调整页数范围或补齐缺的目标页")
        covered = set()
        practice = set()
        for plan in plans:
            plan = plan or {}
            slide_id = str(plan.get("slide_id") or "")
            if not slide_id:
                log.error("", "大纲里有页面没有 slide_id", "给每一页一个 slide_id")
            kind = str(plan.get("type") or "")
            if kind not in SLIDE_TYPES:
                log.error(slide_id, f"页面类型不合法: {kind or '(空)'}",
                          f"页面类型只能是 {'/'.join(SLIDE_TYPES)} 之一")
            if not str(plan.get("goal") or "").strip():
                log.error(slide_id, "页面没有写目标", "写清这一页要学生做到什么")
            for concept in (plan.get("concept_ids") or []):
                covered.add(str(concept))
                if kind in ("exercise", "prediction"):
                    practice.add(str(concept))
        unknown = [item for item in covered if item not in spec.concept_ids]
        if unknown:
            log.error("", f"大纲出现目标外的知识点 {unknown}", "只保留 CourseSpec 里的知识点")
        missing = [item for item in spec.concept_ids if item not in covered]
        if missing:
            log.error("", f"知识点 {missing} 在大纲里没有页面", "补上对应页面")
        no_practice = [item for item in spec.concept_ids if item not in practice]
        if no_practice:
            log.error("", f"知识点 {no_practice} 没有练习页或预测页",
                      "每个目标知识点都要有对应的检查题")
        if blueprint is not None:
            plan = check_derivation_plan(spec, blueprint, outline=outline, strict=True)
            log.extend(plan["issues"])
        return log

    def _bundle_issues(self, spec, deck, teacher, materials):
        """课程包级验证: 动作引用、素材引用、页面 schema 这些发布前的硬条件。

        发布时才跑的话, 作者拿不到原因; 这里提前跑, 让问题进修订回路。
        """
        from .course_store import CourseBundle, verify_bundle
        course_id = spec.course_id or "draft-course"
        bundle = CourseBundle(course_id, 0,
                               manifest={"course_id": course_id, "goal": spec.goal,
                                         "title": spec.title or course_id, "version": 0,
                                         "evidence_required": bool(spec.evidence_required)},
                               deck=deck, teacher=teacher, materials=materials)
        try:
            report = verify_bundle(bundle)
        except Exception:                    # noqa: BLE001
            return []
        return [item for item in (report.get("issues") or [])
                if item.get("severity") == "error"]

    def _redact_leaks(self, deck, teacher, facts):
        """把还泄着答案的页面按规则脱敏 (模型改不掉的兜底)。

        只动练习页与预测页, 只改讲解文本, 不碰教师材料里的答案。
        """
        notes = []
        teacher_slides = (teacher or {}).get("slides") or {}
        for lesson in deck.get("lessons") or []:
            for slide in lesson.get("slides") or []:
                if slide.get("type") not in ("exercise", "prediction"):
                    continue
                slide_id = slide.get("slide_id")
                note = teacher_slides.get(slide_id) or {}
                leaked = _leaked_tokens(slide.get("narration"), note)
                if not leaked:
                    continue
                text, changed, detail = redact_answers(slide.get("narration"), leaked,
                                                        facts, slide.get("board_ref"))
                if changed:
                    slide["narration"] = text
                    notes.append({"slide_id": slide_id, "detail": detail})
        return notes

    def _finish(self, run_id, report, log, stage, failed_stage, course_id=None, version=None,
                base_version=None):
        report["stages"] = report.get("stages") or {}
        report["issues"] = log.items
        report["status"] = "needs_review"
        report["failed_stage"] = failed_stage
        report["error"] = f"{stage}未通过: " + "; ".join(
            f"{item.get('evidence_ref')}" for item in log.errors()[:3])
        if course_id:
            report["course_id"] = course_id
        if version:
            report["version"] = version
        if base_version:
            report["base_version"] = base_version
        self._save_artifact(run_id, report)
        self._emit(run_id, "validation.completed",
                   {"stage": failed_stage, "status": "needs_review",
                    "issues": len(log.errors())})
        return report

    def _record_evidence(self, spec, materials):
        """把每份素材的证据等级与搜索条件登记进证据台账 (按课程+素材定位)。"""
        from .evidence import EvidenceLedger
        ledger = EvidenceLedger(self.store)
        for material_id in sorted(materials or {}):
            material = materials[material_id] or {}
            level = material_level(material)
            ref = f"{spec.course_id}:{material_id}"
            ledger.record(ref, level,
                          kind="proof" if level == "proven" else "draft",
                          ref=ref,
                          content_hash=sha256_text(material.get("sgf") or ""),
                          verification={"level": level, "course_id": spec.course_id,
                                        "material_id": material_id,
                                        "life": material.get("life"),
                                        "evidence": material.get("evidence")})

    # ------------------------------------------------------------ 发布
    def _next_version(self, course_id):
        versions = self.courses.versions(course_id) or []
        return (max(versions) + 1) if versions else 1

    def _build_bundle(self, spec, deck, teacher, materials, version, verification, review,
                      base=None, blueprint=None):
        manifest = {
            "schema": "llmboard.course-manifest.v1",
            "course_id": spec.course_id,
            "version": int(version),
            "title": spec.title or spec.course_id,
            "goal": spec.goal,
            "prerequisites": list(spec.prerequisites),
            "concept_ids": list(spec.concept_ids),
            "learner_summary_ref": spec.learner_summary_ref,
            "pass_rule": dict(spec.pass_rule),
            "slide_range": list(spec.slide_range),
            "material_policy": dict(spec.material_policy),
            "spec": spec.to_dict(),
            "model_version": (spec.generation_config.get("model") or
                              spec.generation_config.get("model_version") or
                              spec.generation_config.get("drafter") or "unrecorded"),
            "evidence_required": bool(spec.evidence_required),
            "generation": dict(spec.generation_config),
            "skill_version": "beginner-course-authoring-v1",
            "created_at": now_ts(),
        }
        if blueprint is not None:
            manifest["blueprint"] = blueprint
        elif base is not None and (base.manifest or {}).get("blueprint") is not None:
            manifest["blueprint"] = copy.deepcopy(base.manifest["blueprint"])
        if base is not None:
            manifest["base_version"] = base.version
            manifest["revision_of"] = base.version
        bundle = CourseBundle(spec.course_id, int(version), manifest=manifest,
                              deck=deck, teacher=teacher, materials=materials)
        bundle.verification = {"schema": "llmboard.course-verification.v1",
                               "status": "ready" if (review or {}).get("status") == "ready"
                               else "needs_review",
                               "material_verification": verification,
                               "review": review}
        return bundle

    def _save_artifact(self, run_id, report):
        body = json.dumps(report, ensure_ascii=False, sort_keys=True)
        artifact_id = f"course-gen-{run_id}"
        try:
            self.store.save_artifact(artifact_id, 1, kind="course-generation-report",
                                     path=(f"courses/{report.get('course_id') or ''}/"
                                           f"v{report.get('version') or 0}"),
                                     content_hash=sha256_text(body),
                                     producer_run_id=run_id,
                                     meta={"course_id": report.get("course_id"),
                                           "version": report.get("version"),
                                           "status": report.get("status"),
                                           "kind": report.get("kind")})
        except Exception:                    # noqa: BLE001
            pass                              # 产物记录失败不该让任务失败


# --------------------------------------------------------------- 工具函数 ---

def _json_from(text):
    """从模型输出里取出 JSON 对象。"""
    text = (text or "").strip()
    if not text:
        raise CoachError("provider_error", "模型没有返回内容")
    if text.startswith("```"):
        text = text.split("```", 2)[1] if text.count("```") >= 2 else text
        if text.lstrip().lower().startswith("json"):
            text = text.lstrip()[4:]
    try:
        obj = json.loads(text)
    except ValueError:
        start = text.find("{")
        if start < 0:
            raise CoachError("provider_error", "模型没有返回 JSON 对象")
        try:
            # raw_decode 只取第一个完整对象: 尾随的说明文字/第二个对象不再让整份 JSON 陪葬。
            obj, _end = json.JSONDecoder().raw_decode(text[start:])
        except ValueError as exc:
            raise CoachError("provider_error", f"模型返回的 JSON 解析失败: {exc}") from exc
    if not isinstance(obj, dict):
        raise CoachError("provider_error", "模型返回的不是 JSON 对象")
    return obj


def _slug(text):
    """课程 id: 保留字母数字与短横线。"""
    out = []
    for char in str(text or "").strip().lower():
        if char.isalnum():
            out.append(char)
        elif char in " -_/":
            out.append("-")
    slug = "".join(out).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug[:48] or "course"
