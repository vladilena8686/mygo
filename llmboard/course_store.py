"""课程包 (CourseBundle) 的读写、版本化与确定性验证。

对应设计稿 docs/coach-harness-upgrade.md:
- §9   CourseBundle = manifest.json + deck.json + materials/ + teacher.json + verification.json,
       产物落在 .llmboard/courses/{course_id}/v{version}/, 已发布版本不可原地改写;
- §8.1 六种页面: concept / demonstration / prediction / exercise / comparison / recap;
- §8.2 教学动作白名单: highlight_group、mark_liberties、show_annotation、play_variation、
       seek_position、ask_question、show_hint、assign_exercise、navigate_slide;
- §10.3 首批自动验证: 合法落子、数气、棋块识别、一步提子与明确的短变化;
- §12  课程包写完并通过 hash 检查后, 再提交数据库里的 ready 引用。

验证器只做确定性检查: 读实际棋盘算事实, 再核对课件上的声明。
模型写的讲解与提示是否讲得清楚, 不在这层的判断范围里。
"""

import json
import os
import shutil
import tempfile
import time

from .coach_store import CoachError, sha256_json, sha256_text
from .game import BLACK, EMPTY, WHITE, Game, parse_coord, vertex_to_human

__all__ = ["CourseStore", "CourseLibrary", "CourseBundle", "verify_bundle",
           "build_capture_beginner", "SLIDE_TYPES", "TEACHING_ACTIONS",
           "COMPLETION_KINDS", "SEED_COURSE_ID", "SEED_COURSE_VERSION"]

SLIDE_TYPES = ("concept", "demonstration", "prediction", "exercise", "comparison", "recap")
TEACHING_ACTIONS = ("highlight_group", "mark_liberties", "show_annotation",
                    "play_variation", "seek_position", "ask_question", "show_hint",
                    "assign_exercise", "navigate_slide")
COMPLETION_KINDS = ("viewed_steps", "viewed", "compared", "predicted", "answered")
MAX_VARIATION_LEN = 12          # "明确的短变化" 的上限

# 互动契约 (coach-page-interaction-plan §5.1, UI1): 每页可选 interaction 块声明
# 学生操作类型/输入/披露策略; 判定集合只存在教师侧 (teacher.grading), 学生投影
# 绝不包含。旧课件无 interaction 时由 student_interaction() 按页类型适配派生。
INTERACTION_KINDS = ("observe", "step_demo", "single_move", "mark_points",
                     "count_prediction", "choice_prediction")
INTERACTION_PLAYER_VERSION = 1
ANSWERABLE_INTERACTIONS = ("single_move", "mark_points", "count_prediction",
                           "choice_prediction")
DISCLOSURE_POLICIES = ("guided-practice", "independent", "demonstration", "no-hints")


def student_interaction(slide, teacher_note=None):
    """学生投影的互动定义: 显式 interaction 经白名单投影; 缺省按页类型/教师判定适配。

    只含可公开信息 (类型、任务描述、输入模式、选项文本、转移语义), 不含任何
    判定集合。旧 CourseBundle 由此升级为可学习形态, 不改历史课件数据。
    """
    raw = slide.get("interaction") if isinstance(slide.get("interaction"), dict) else {}
    kind = raw.get("kind")
    note = teacher_note or {}
    grading = note.get("grading") if isinstance(note.get("grading"), dict) else {}
    if kind not in INTERACTION_KINDS:
        if grading.get("correct_points"):
            kind = "mark_points"
        elif grading.get("correct_count") is not None:
            kind = "count_prediction"
        elif grading.get("correct_choice"):
            kind = "choice_prediction"
        elif slide.get("type") in ("exercise", "prediction"):
            kind = "single_move"
        elif slide.get("type") == "demonstration":
            kind = "step_demo"
        else:
            kind = "observe"
    inputs = raw.get("input") if isinstance(raw.get("input"), dict) else {}
    mode = inputs.get("mode") or {
        "mark_points": "multi_select", "single_move": "single_select",
        "count_prediction": "count", "choice_prediction": "choice",
        "step_demo": "playback", "observe": "none"}[kind]
    out = {
        "interaction_id": str(raw.get("interaction_id")
                              or f"{slide.get('slide_id') or 'slide'}-{kind}"),
        "kind": kind,
        "prompt": str(raw.get("prompt") or ""),
        "player_version": INTERACTION_PLAYER_VERSION,
        "input": {"mode": mode},
        "disclosure_policy_ref": str(raw.get("disclosure_policy_ref")
                                     or ("guided-practice"
                                         if kind in ANSWERABLE_INTERACTIONS
                                         else "demonstration")),
        "transitions": dict(raw.get("transitions") or {
            "correct": "next", "retryable": "retry", "unknown": "ask-coach"}),
    }
    options = inputs.get("options")
    if kind == "choice_prediction" and isinstance(options, list) and options:
        out["input"]["options"] = [
            {"id": str(item.get("id")), "label": str(item.get("label") or item.get("id"))}
            for item in options if isinstance(item, dict) and item.get("id")]
    count_options = inputs.get("options")
    if kind == "count_prediction" and isinstance(count_options, list) and count_options \
            and count_options and isinstance(count_options[0], int):
        out["input"]["options"] = [int(item) for item in count_options]
    return out

SEED_COURSE_ID = "capture-beginner"
SEED_COURSE_VERSION = 1


# --------------------------------------------------------------- 课程包 ---

class CourseBundle:
    """一份课程包的内存形态。"""

    def __init__(self, course_id, version, manifest=None, deck=None, teacher=None,
                 materials=None, verification=None):
        self.course_id = course_id
        self.version = int(version)
        self.manifest = dict(manifest or {})
        self.deck = dict(deck or {})
        self.teacher = dict(teacher or {})
        self.materials = dict(materials or {})
        self.verification = dict(verification or {})

    # -- 读取 --------------------------------------------------------
    def slides(self):
        """按课件顺序摊平所有页面。"""
        out = []
        for lesson in self.deck.get("lessons") or []:
            for slide in lesson.get("slides") or []:
                out.append(slide)
        return out

    def lesson_of(self, slide_id):
        for lesson in self.deck.get("lessons") or []:
            for slide in lesson.get("slides") or []:
                if slide.get("slide_id") == slide_id:
                    return lesson
        return None

    def slide(self, slide_id):
        for slide in self.slides():
            if slide.get("slide_id") == slide_id:
                return slide
        return None

    def material(self, material_id):
        return self.materials.get(material_id)

    def teacher_note(self, slide_id):
        return (self.teacher.get("slides") or {}).get(slide_id) or {}

    # -- 哈希 --------------------------------------------------------
    def file_hashes(self):
        """课程包各文件的 hash: manifest 之外的文件都算进去。"""
        out = {}
        for name, text in self.text_files().items():
            if name == "manifest.json":
                continue
            out[name] = sha256_text(text)
        return out

    def text_files(self):
        """课程包落盘时要写的全部文本文件。"""
        files = {
            "deck.json": json.dumps(self.deck, ensure_ascii=False, indent=2, sort_keys=True),
            "teacher.json": json.dumps(self.teacher, ensure_ascii=False, indent=2,
                                       sort_keys=True),
        }
        for name, body in self.materials.items():
            files[f"materials/{name}.json"] = json.dumps(body, ensure_ascii=False,
                                                        indent=2, sort_keys=True)
        if self.verification:
            files["verification.json"] = json.dumps(self.verification, ensure_ascii=False,
                                                    indent=2, sort_keys=True)
        return files

    def manifest_text(self):
        return json.dumps(self.manifest, ensure_ascii=False, indent=2, sort_keys=True)


# --------------------------------------------------------------- 验证器 ---

class _Issues:
    def __init__(self):
        self.checks = []
        self.issues = []

    def check(self, name, ok, detail="", slide_id="", severity="error"):
        self.checks.append({"check": name, "status": "pass" if ok else "fail",
                            "slide_id": slide_id, "detail": detail})
        if not ok:
            self.issues.append({
                "issue_id": f"issue-{len(self.issues) + 1:02d}",
                # 稳定码: 同一检查规则跨页面/跨轮次保持同名, 运行时靠它识别
                # “同类问题反复出现”的循环 (issue_id 每轮重编号, 不能当码用)。
                "code": name,
                "slide_id": slide_id,
                "severity": severity,
                "evidence_ref": detail,
                "suggested_fix": _suggest(name),
            })
        return ok


def _as_int(value):
    """课件里的数字可能是模型写的, 能转就转, 不能转就当没写。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value.strip():
        try:
            return int(float(value.strip()))
        except ValueError:
            return None
    return None


def _suggest(check_name):
    return {
        "manifest": "补齐 manifest 里的必填字段并重新生成课程包",
        "slide_schema": "按 llmboard.lesson-slide.v1 补齐页面字段",
        "slide_type": "页面类型只能是六种之一",
        "action_whitelist": "教学动作必须在白名单内, 或改用允许的动作",
        "completion": "补齐完成条件, 并确认它引用的步骤存在",
        "material_ref": "页面引用的素材不存在, 补进 materials/ 或改正引用",
        "target_ref": "动作引用的目标不存在, 在素材里补上 targets 或改动动作",
        "board_facts": "页面声明的气数/提子数与实际棋盘不符, 按棋盘事实改正",
        "variation": "变化不合法或提子数不符, 按棋盘重算",
        "teacher": "练习页缺少标准答案或提示",
        "evidence_level": "基础死活素材需要 canonical/proven 证据: 先跑有限搜索证明或送内容复核",
    }.get(check_name, "修正后重新生成课程包")


def verify_bundle(bundle):
    """确定性验证: 返回验证报告 (§10.2 的产出格式)。"""
    issues = _Issues()
    manifest = bundle.manifest
    course_id = bundle.course_id
    version = bundle.version

    issues.check("manifest", bool(manifest.get("course_id")) and
                 bool(manifest.get("goal")) and bool(manifest.get("title")),
                 "manifest 缺少 course_id/goal/title")
    if manifest.get("course_id") and manifest.get("course_id") != course_id:
        issues.check("manifest", False,
                     f"manifest 的 course_id 与包名不一致: {manifest.get('course_id')}")
    if int(manifest.get("version") or 0) != int(version):
        issues.check("manifest", False,
                     f"manifest 的 version 与包版本不一致: {manifest.get('version')}")

    slides = bundle.slides()
    slide_ids = [slide.get("slide_id") for slide in slides]
    if len(set(slide_ids)) != len(slide_ids):
        issues.check("slide_schema", False, "slide_id 有重复")

    for slide in slides:
        sid = slide.get("slide_id") or "(无 slide_id)"
        ok = (slide.get("schema") == "llmboard.lesson-slide.v1"
              and bool(sid) and bool(slide.get("title"))
              and slide.get("type") in SLIDE_TYPES)
        if not ok:
            issues.check("slide_schema", False,
                         f"页面 schema/标题/类型不合规: {slide.get('schema')} "
                         f"{slide.get('type')}", sid)
        steps = slide.get("steps") or []
        step_ids = [step.get("id") for step in steps]
        for step in steps:
            if step.get("action") not in TEACHING_ACTIONS:
                issues.check("action_whitelist", False,
                             f"动作不在白名单内: {step.get('action')}", sid)
            if not _target_exists(bundle, slide, step):
                issues.check("target_ref", False,
                             f"动作 {step.get('action')} 的目标不存在: "
                             f"{step.get('target_ref')}", sid)
        completion = slide.get("completion") or {}
        if completion.get("kind") not in COMPLETION_KINDS:
            issues.check("completion", False,
                         f"完成条件类型不合法: {completion.get('kind')}", sid)
        for step_id in completion.get("step_ids") or []:
            if step_id not in step_ids:
                issues.check("completion", False,
                             f"完成条件引用了不存在的步骤: {step_id}", sid)
        # 互动契约校验 (UI1): 显式 interaction 必须类型合法、判定可解析; 判定集合
        # 只查教师侧, 学生投影不出现。无 interaction 的旧页走适配派生, 不在此报错。
        interaction = slide.get("interaction")
        if isinstance(interaction, dict) and interaction:
            ikind = interaction.get("kind")
            if ikind not in INTERACTION_KINDS:
                issues.check("interaction", False,
                             f"互动类型不合法: {ikind}", sid)
            elif ikind in ANSWERABLE_INTERACTIONS:
                note = bundle.teacher_note(sid)
                grading = note.get("grading") if isinstance(note.get("grading"), dict) else {}
                if ikind == "single_move":
                    gradable = bool(note.get("answer") or note.get("correct_moves"))
                elif ikind == "mark_points":
                    gradable = bool(grading.get("correct_points"))
                elif ikind == "count_prediction":
                    gradable = grading.get("correct_count") is not None
                else:
                    gradable = bool(grading.get("correct_choice"))
                if not gradable:
                    issues.check("interaction", False,
                                 f"互动 {ikind} 缺少教师侧判定定义, 播放器无法判题", sid)
                if ikind == "mark_points" and gradable:
                    board_ref = slide.get("board_ref") or ""
                    material = bundle.material(board_ref) or {}
                    view = board_view(material.get("sgf") or "", None,
                                      material.get("turn") or "b")
                    points = [str(p).strip().upper()
                              for p in grading.get("correct_points") or []]
                    if len(set(points)) != len(points):
                        issues.check("interaction", False,
                                     "标记点判定集合有重复坐标", sid)
                    if view:
                        grid = view.get("board") or []
                        size = view.get("size") or 19
                        for point in points:
                            try:
                                vx, vy = parse_coord(point, size)
                            except (ValueError, TypeError):
                                issues.check("interaction", False,
                                             f"标记点坐标不合法: {point}", sid)
                                continue
                            if grid and grid[vy][vx] != EMPTY:
                                issues.check("interaction", False,
                                             f"标记点 {point} 不是空点, 不能作标气/标点答案", sid)
            if not str(interaction.get("prompt") or "").strip():
                issues.check("interaction", False, "互动缺少给学生的任务描述 prompt", sid)
        if slide.get("type") == "exercise":
            note = bundle.teacher_note(sid)
            grading = note.get("grading") if isinstance(note.get("grading"), dict) else {}
            has_grading = bool(grading.get("correct_points")
                               or grading.get("correct_count") is not None
                               or grading.get("correct_choice"))
            if not note.get("answer") and not note.get("correct_moves") and not has_grading:
                issues.check("teacher", False, "练习页缺少标准答案", sid)
            if not note.get("hints"):
                issues.check("teacher", False, "练习页缺少分级提示", sid, severity="warning")

        board_ref = slide.get("board_ref")
        if board_ref and not bundle.material(board_ref):
            issues.check("material_ref", False, f"素材不存在: {board_ref}", sid)
        if board_ref and bundle.material(board_ref):
            _verify_facts(bundle, slide, board_ref, issues)
            _verify_variations(bundle, slide, board_ref, issues)

    if manifest.get("evidence_required"):
        _verify_evidence_levels(bundle, issues)

    errors = [item for item in issues.issues if item.get("severity") == "error"]
    status = "ready" if not errors else "needs_review"
    return {
        "schema": "llmboard.course-verification.v1",
        "verifier": "deterministic-v1",
        "course_id": course_id,
        "version": version,
        "status": status,
        "checks": issues.checks,
        "issues": issues.issues,
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _verify_evidence_levels(bundle, issues):
    """§10.3 证据关口 (v2): 不只看素材自报等级 —— proven 必须有与当前素材
    题面绑定且独立核验通过的证书, canonical 必须有可信审定来源标记;
    缺绑定的一律按 draft 处理 (§7)。engine_reviewed 进内容复核。"""
    from .evidence import material_level, publishable
    referenced = []
    for slide in bundle.slides():
        ref = slide.get("board_ref")
        if ref and ref not in referenced and bundle.material(ref):
            referenced.append(ref)
    if not referenced:
        referenced = sorted(bundle.materials)
    for material_id in referenced:
        material = bundle.material(material_id)
        level = material_level(material)
        if level == "proven":
            ok, detail = _check_proven_binding(material)
            if ok:
                issues.check("evidence_level", True,
                             f"素材 {material_id} 证据等级 proven ({detail})")
            else:
                issues.check("evidence_level", False,
                             f"素材 {material_id} 自报 proven 但证书绑定未通过: {detail}")
        elif level == "canonical":
            issues.check("evidence_level", True, f"素材 {material_id} 证据等级 canonical")
        elif level == "engine_reviewed":
            issues.check("evidence_level", False,
                         f"素材 {material_id} 只有引擎复核证据 (engine_reviewed), "
                         "进入内容复核后才能发布")
        else:
            issues.check("evidence_level", False,
                         f"素材 {material_id} 证据等级是 draft (或缺证书/可信来源的 "
                         "legacy 自报), 死活目标仍待验证")


def _check_proven_binding(material):
    """proven 素材的证书必须与 素材 SGF+life 声明 构造的题面完全一致并独立
    核验通过; 引用其他局面/其他命题的证书在此被拒。"""
    try:
        from .life_problem import from_game
        from .life_proof import verify_certificate
        from .game import Game as _Game, parse_coord

        evidence = material.get("evidence") or {}
        claim = evidence.get("life") or {}
        certificate = evidence.get("certificate") or {}
        if not certificate:
            return False, "素材没有证书"
        target = str(claim.get("target") or "").strip().upper()
        attacker = str(claim.get("attacker") or "").strip().lower()
        result = str(claim.get("result") or claim.get("claimed") or "").strip().lower()
        if not target or attacker not in ("b", "w") or result not in ("dead", "alive"):
            return False, "素材缺少 life.target/attacker/result 声明"
        game = _Game.from_sgf(material.get("sgf") or "")
        game.goto_end()
        board, _meta = game.replay(with_history=True)
        vertex = parse_coord(target, board.size)
        if vertex is None or board.grid[vertex[1]][vertex[0]] == EMPTY:
            return False, f"声明目标 {target} 不在棋子上"
        stones, _libs = board.chain(vertex[0], vertex[1])
        chain_coords = sorted(vertex_to_human(p, board.size) for p in stones)
        target_color = "b" if board.grid[vertex[1]][vertex[0]] == BLACK else "w"
        to_move = str(material.get("turn") or attacker).strip().lower()
        if to_move not in ("b", "w"):
            to_move = attacker
        if result == "dead":
            problem = from_game(game, to_move=to_move,
                                goal_kind="force_clean_capture", prover=attacker,
                                capture_targets=chain_coords)
        else:
            problem = from_game(game, to_move=to_move,
                                goal_kind="force_stable_life", prover=target_color,
                                required_survivors=chain_coords)
        check = verify_certificate(problem, certificate)
        if not check.get("ok"):
            return False, "; ".join(check.get("errors") or ["证书核验失败"])[:200]
        return True, "证书独立核验通过"
    except Exception as exc:                    # noqa: BLE001
        return False, f"核验异常: {exc}"


def _target_exists(bundle, slide, step):
    """动作引用的目标必须能在素材或课件里找到。"""
    action = step.get("action")
    target = step.get("target_ref")
    if target is None:
        return False
    if action in ("navigate_slide",):
        return bundle.slide(target) is not None
    if action == "play_variation":
        material = bundle.material(slide.get("board_ref"))
        return bool(material) and any(item.get("variation_id") == target
                                      for item in material.get("variations") or [])
    if action in ("highlight_group", "mark_liberties", "seek_position"):
        material = bundle.material(slide.get("board_ref"))
        if material and (material.get("targets") or {}).get(target):
            return True
        board = _board_of(material)
        if board is None:
            return False
        return _coord_ok(board, target)
    if action == "show_annotation":
        material = bundle.material(slide.get("board_ref"))
        return bool(material) and any(item.get("note_id") == target
                                      for item in material.get("notes") or [])
    if action in ("ask_question", "show_hint", "assign_exercise"):
        return True
    return False


def _coord_ok(board, coord):
    try:
        return parse_coord(coord, board.size) is not None
    except ValueError:
        return False


def _board_of(material):
    if not material or not material.get("sgf"):
        return None
    try:
        game = Game.from_sgf(material["sgf"])
    except Exception:                    # noqa: BLE001
        return None
    game.goto_end()
    board, _meta = game.replay()
    return board


def _verify_facts(bundle, slide, board_ref, issues):
    """核对页面声明的棋盘事实: 棋块、气数、提子数。"""
    facts = slide.get("facts") or {}
    if not facts:
        return
    material = bundle.material(board_ref)
    board = _board_of(material)
    if board is None:
        issues.check("board_facts", False, "素材的 SGF 解析失败", slide.get("slide_id"))
        return
    sid = slide.get("slide_id")
    target = facts.get("target")
    if target:
        try:
            vertex = parse_coord(target, board.size)
        except ValueError as exc:
            issues.check("board_facts", False, f"坐标不合法: {target}", sid)
            return
        if vertex is None:
            issues.check("board_facts", False, f"坐标不能是虚手: {target}", sid)
            return
        x, y = vertex
        if board.grid[y][x] == EMPTY:
            issues.check("board_facts", False, f"{target} 上没有棋子", sid)
            return
        stones, libs = board.chain(x, y)
        color = "b" if board.grid[y][x] == BLACK else "w"
        claimed_libs = _as_int(facts.get("liberty_count"))
        if claimed_libs is not None and claimed_libs != len(libs):
            issues.check("board_facts", False,
                         f"{target} 实际有 {len(libs)} 口气, 课件写的是 "
                         f"{facts['liberty_count']}", sid)
        claimed_stones = _as_int(facts.get("stone_count"))
        if claimed_stones is not None and claimed_stones != len(stones):
            issues.check("board_facts", False,
                         f"{target} 的棋块有 {len(stones)} 子, 课件写的是 "
                         f"{facts['stone_count']}", sid)
        if facts.get("color") and facts["color"] != color:
            issues.check("board_facts", False,
                         f"{target} 的颜色是 {color}, 课件写的是 {facts['color']}", sid)
        if facts.get("liberties") is not None:
            real = sorted(vertex_to_human(point, board.size) for point in libs)
            if sorted(facts["liberties"]) != real:
                issues.check("board_facts", False,
                             f"{target} 的气点是 {real}, 课件写的是 "
                             f"{sorted(facts['liberties'])}", sid)


def _verify_variations(bundle, slide, board_ref, issues):
    """核对变化: 落子合法、提子数对得上、长度在上限内。"""
    sid = slide.get("slide_id")
    material = bundle.material(board_ref)
    for variation in material.get("variations") or []:
        vid = variation.get("variation_id")
        moves = variation.get("moves") or []
        if len(moves) > MAX_VARIATION_LEN:
            issues.check("variation", False,
                         f"变化 {vid} 有 {len(moves)} 手, 超过 {MAX_VARIATION_LEN} 手上限", sid)
            continue
        board = _board_of(material)
        if board is None:
            issues.check("variation", False, f"变化 {vid} 的素材解析失败", sid)
            continue
        turn = (material.get("turn") or "b").strip().lower()
        color = BLACK if turn == "b" else 2
        captured = 0
        ok = True
        for coord in moves:
            try:
                vertex = parse_coord(coord, board.size)
            except ValueError:
                issues.check("variation", False, f"变化 {vid} 的坐标不合法: {coord}", sid)
                ok = False
                break
            if vertex is None:
                color = 2 if color == BLACK else BLACK
                continue
            try:
                captured += len(board.play(color, vertex[0], vertex[1]))
            except ValueError as exc:
                issues.check("variation", False, f"变化 {vid} 的落子不合法: {coord} ({exc})", sid)
                ok = False
                break
            color = 2 if color == BLACK else BLACK
        if not ok:
            continue
        expect = _as_int(variation.get("expect_captures"))
        if expect is not None and expect != captured:
            issues.check("variation", False,
                         f"变化 {vid} 实际提子 {captured} 子, 写的是 {expect}", sid)


# --------------------------------------------------------------- 存储 ---

class CourseStore:
    """课程包的落盘与版本管理。"""

    def __init__(self, root, store=None):
        self.root = str(root)
        self.store = store
        self.courses_dir = os.path.join(self.root, ".llmboard", "courses")

    # -- 路径 --------------------------------------------------------
    def course_dir(self, course_id, version):
        return os.path.join(self.courses_dir, course_id, f"v{int(version)}")

    def version_dir(self, course_id):
        return os.path.join(self.courses_dir, course_id)

    # -- 写 ----------------------------------------------------------
    def _write_bundle_files(self, bundle, dest_dir):
        """把 bundle 的全部文件与 verification.json 写进 dest_dir (必须已存在)。

        返回包级校验报告并回填 bundle.verification; 调用方给的 status 不能把
        没过校验的包提成 ready (与 write_bundle 既有语义一致)。
        """
        files = bundle.text_files()
        manifest = dict(bundle.manifest)
        manifest.setdefault("schema", "llmboard.course-manifest.v1")
        manifest["course_id"] = bundle.course_id
        manifest["version"] = bundle.version
        manifest["material_hashes"] = {
            name: sha256_text(text) for name, text in files.items()
            if name.startswith("materials/")}
        manifest["file_hashes"] = {name: sha256_text(text)
                                   for name, text in files.items()}
        manifest["manifest_hash"] = sha256_json(manifest)
        bundle.manifest = manifest
        all_files = dict(files)
        all_files["manifest.json"] = bundle.manifest_text()
        for name, text in all_files.items():
            path = os.path.join(dest_dir, name.replace("/", os.sep))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
        report = verify_bundle(bundle)
        # 作者阶段写下的验证记录 (素材验证、教学审查) 一并留在 verification.json 里。
        reserved = {"schema", "verifier", "course_id", "version", "status",
                    "checks", "issues", "checked_at"}
        extra = {key: value for key, value in (bundle.verification or {}).items()
                 if key not in reserved}
        if extra:
            report["sections"] = extra
        if (bundle.verification or {}).get("status") == "needs_review" \
                and report["status"] == "ready":
            report["status"] = "needs_review"
        with open(os.path.join(dest_dir, "verification.json"), "w", encoding="utf-8") as handle:
            handle.write(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        bundle.verification = report
        return report

    @staticmethod
    def _final_status(report, status):
        # 包级校验没过就是草稿: 调用方给的 status 不能把草稿提成 ready。
        return (status or "ready") if report.get("status") == "ready" else "needs_review"

    def write_bundle(self, bundle, status=None):
        """写一个课程版本: 先落临时目录, 校验通过后整体改名, 最后提交数据库引用。"""
        target = self.course_dir(bundle.course_id, bundle.version)
        if os.path.exists(target):
            raise CoachError("revision_conflict",
                             f"课程版本已存在, 不能原地改写: {bundle.course_id} "
                             f"v{bundle.version}")
        os.makedirs(self.version_dir(bundle.course_id), exist_ok=True)
        temp = tempfile.mkdtemp(prefix=".tmp-", dir=self.version_dir(bundle.course_id))
        try:
            report = self._write_bundle_files(bundle, temp)
            final_status = self._final_status(report, status)
            os.rename(temp, target)
            temp = ""
        finally:
            if temp and os.path.isdir(temp):
                shutil.rmtree(temp, ignore_errors=True)
        self._commit(bundle, final_status)
        return {"course_id": bundle.course_id, "version": bundle.version,
                "status": final_status, "path": target,
                "verification": bundle.verification}

    # -- 两阶段发布 (精炼 §3.3): staging 不进版本扫描, 提交才改名进 vN 并落库 --
    def staging_dir(self, course_id, staging_name):
        return os.path.join(self.version_dir(course_id), f".staging-{staging_name}")

    def stage_bundle(self, bundle, staging_name):
        """把不可变文件写进 staging 目录 (不改名进版本目录, 对用户不可见)。"""
        os.makedirs(self.version_dir(bundle.course_id), exist_ok=True)
        dest = self.staging_dir(bundle.course_id, staging_name)
        if os.path.isdir(dest):
            shutil.rmtree(dest, ignore_errors=True)
        os.makedirs(dest, exist_ok=True)
        self._write_bundle_files(bundle, dest)
        return dest

    def discard_staging(self, course_id, staging_name):
        dest = self.staging_dir(course_id, staging_name)
        if os.path.isdir(dest):
            shutil.rmtree(dest, ignore_errors=True)
        return dest

    def commit_staged(self, bundle, staging_name, status=None):
        """提交已 staging 的版本: 改名进 vN 后提交数据库引用并返回结果。

        崩溃窗口只剩"已改名、未落库": 该版本目录存在但没有 course_versions 行,
        publication() 据此不认 ready (见 course_provenance), 重试同幂等键可续提交。
        """
        target = self.course_dir(bundle.course_id, bundle.version)
        staging = self.staging_dir(bundle.course_id, staging_name)
        if os.path.isdir(target):
            # 上次已改名进版本目录但事务没完成: staging 残留清掉, 直接补落库。
            if os.path.isdir(staging):
                shutil.rmtree(staging, ignore_errors=True)
        elif os.path.isdir(staging):
            os.rename(staging, target)
        else:
            raise CoachError("resource_missing",
                             f"发布 staging 不存在: {bundle.course_id} "
                             f"v{bundle.version} ({staging_name})")
        on_disk = self.read_bundle(bundle.course_id, bundle.version)
        report = on_disk.verification or {}
        final_status = self._final_status(report, status)
        self._commit(on_disk, final_status)
        return {"course_id": bundle.course_id, "version": bundle.version,
                "status": final_status, "path": target,
                "verification": report}

    def _commit(self, bundle, status):
        """§12: 文件写完并通过 hash 检查后, 再提交数据库里的引用。"""
        if self.store is None:
            return None
        files = {name: sha256_text(text) for name, text in bundle.text_files().items()}
        return self.store.save_course_version(
            bundle.course_id, bundle.version, status=status,
            manifest_hash=bundle.manifest.get("manifest_hash") or "",
            title=bundle.manifest.get("title") or "",
            files=files)

    # -- 读 ----------------------------------------------------------
    def read_bundle(self, course_id, version):
        path = self.course_dir(course_id, version)
        if not os.path.isdir(path):
            raise CoachError("resource_missing", f"课程版本不存在: {course_id} v{version}")
        manifest = _read_json(os.path.join(path, "manifest.json")) or {}
        deck = _read_json(os.path.join(path, "deck.json")) or {}
        teacher = _read_json(os.path.join(path, "teacher.json")) or {}
        verification = _read_json(os.path.join(path, "verification.json")) or {}
        materials = {}
        materials_dir = os.path.join(path, "materials")
        if os.path.isdir(materials_dir):
            for name in sorted(os.listdir(materials_dir)):
                if not name.endswith(".json"):
                    continue
                body = _read_json(os.path.join(materials_dir, name)) or {}
                material_id = body.get("material_id") or name[:-5]
                body.setdefault("material_id", material_id)
                materials[material_id] = body
        bundle = CourseBundle(course_id, version, manifest=manifest, deck=deck,
                              teacher=teacher, materials=materials, verification=verification)
        return bundle

    def list_versions(self, course_id=None):
        out = []
        if not os.path.isdir(self.courses_dir):
            return out
        for name in sorted(os.listdir(self.courses_dir)):
            path = os.path.join(self.courses_dir, name)
            if not os.path.isdir(path):
                continue
            if course_id and name != course_id:
                continue
            for entry in sorted(os.listdir(path)):
                if entry.startswith("v") and entry[1:].isdigit():
                    out.append((name, int(entry[1:])))
        return out

    # -- 未完成的写入 ------------------------------------------------
    def scan_incomplete(self):
        """§12: 扫描没写完的课程目录, 标成可修复状态。"""
        out = []
        if not os.path.isdir(self.courses_dir):
            return out
        for course_id in sorted(os.listdir(self.courses_dir)):
            path = os.path.join(self.courses_dir, course_id)
            if not os.path.isdir(path):
                continue
            for entry in sorted(os.listdir(path)):
                if entry.startswith(".tmp-"):
                    out.append({"course_id": course_id, "dir": entry,
                                "path": os.path.join(path, entry)})
        return out

    def discard_incomplete(self):
        """清掉没写完的临时目录; 返回清掉的数量。"""
        count = 0
        for item in self.scan_incomplete():
            shutil.rmtree(item["path"], ignore_errors=True)
            count += 1
        return count

    # -- 删 ----------------------------------------------------------
    @staticmethod
    def _safe_course_id(course_id):
        """删除路径只接受普通课程 id, 不许借 ../ 跳出 courses 目录。"""
        course_id = str(course_id or "").strip()
        if (not course_id or course_id in (".", "..") or "/" in course_id
                or "\\" in course_id or "\x00" in course_id):
            raise CoachError("resource_missing", f"课程 id 不合法: {course_id!r}")
        return course_id

    def delete_course(self, course_id, version=None):
        """删一门课 (version 为 None) 或单个版本: 先删文件目录, 再清数据库记录。

        数据库行与文件有一方已不在时仍把另一方清干净, 两边都没有才报错。
        """
        course_id = self._safe_course_id(course_id)
        base = os.path.abspath(self.courses_dir)
        whole = os.path.abspath(self.version_dir(course_id))
        if os.path.commonpath([base, whole]) != base:
            raise CoachError("resource_missing", f"课程 id 不合法: {course_id!r}")
        if version is not None:
            versions = [int(version)] if os.path.isdir(
                self.course_dir(course_id, int(version))) else []
        else:
            versions = [v for _cid, v in self.list_versions(course_id)]
        db_result = None
        if self.store is not None:
            db_result = self.store.delete_course_versions(
                course_id, int(version) if version is not None else None)
        if not versions and not (db_result and db_result.get("version_rows_deleted")):
            raise CoachError("resource_missing", f"课程不存在: {course_id}")
        for item in versions:
            path = os.path.abspath(self.course_dir(course_id, item))
            if os.path.commonpath([base, path]) != base:
                continue
            shutil.rmtree(path, ignore_errors=True)
        if version is None:
            shutil.rmtree(whole, ignore_errors=True)
        elif versions and os.path.isdir(whole) and not os.listdir(whole):
            os.rmdir(whole)
        return {"course_id": course_id,
                "version": int(version) if version is not None else None,
                "versions": versions, "deleted_versions": len(versions),
                "db": db_result}


class CourseLibrary:
    """给运行时用只读入口: 按 course_id/version 取课件, 按 material_id 取 SGF。"""

    def __init__(self, root, store=None):
        self.courses = CourseStore(root, store=store)
        self.store = store
        self._index = None

    def _build_index(self):
        """扫描已落盘的课程版本, 建一份 (course_id, version) -> bundle 的索引。"""
        index = {}
        materials = {}
        for course_id, version in self.courses.list_versions():
            try:
                bundle = self.courses.read_bundle(course_id, version)
            except CoachError:
                continue
            index[(course_id, version)] = bundle
            for material_id, body in bundle.materials.items():
                materials.setdefault(material_id, (course_id, version, body))
        self._index = index
        self._materials = materials
        return index

    def _ensure_index(self):
        # 索引按 (course_id, version) 目录扫描比对: 别的进程发布/删除版本后
        # 本进程也能看见 (此前长驻服务端缓存索引会一直看不到新课)。
        scanned = set(self.courses.list_versions())
        if self._index is None or set(self._index.keys()) != scanned:
            self._build_index()
        return self._index

    def versions(self, course_id=None):
        self._ensure_index()
        if course_id:
            return sorted(version for (cid, version) in self._index if cid == course_id)
        return sorted(self._index.keys())

    def write_bundle(self, bundle, status=None):
        """发布一个课程版本 (课程生成与局部修订都走这里)。"""
        result = self.courses.write_bundle(bundle, status=status)
        self._index = None          # 索引作废, 下次读取重新扫盘
        return result

    def delete_course(self, course_id, version=None):
        """删课 (version 为 None 删整门课): 文件与数据库记录一并清理。"""
        result = self.courses.delete_course(course_id, version=version)
        self._index = None          # 索引作废, 下次读取重新扫盘
        return result

    def ensure_seed(self, bundle=None):
        """显式安装演示样例；生产启动与模型生成均不得调用。"""
        if self.versions():
            return None
        from .course_store import build_capture_beginner
        bundle = bundle or build_capture_beginner()
        return self.write_bundle(bundle, status="demo")

    def latest_version(self, course_id):
        versions = self.versions(course_id)
        return versions[-1] if versions else None

    def bundle(self, course_id, version=None):
        self._ensure_index()
        if version is None:
            version = self.latest_version(course_id)
            if version is None:
                raise CoachError("resource_missing", f"课程不存在: {course_id}")
        bundle = self._index.get((course_id, int(version)))
        if bundle is None:
            raise CoachError("resource_missing", f"课程版本不存在: {course_id} v{version}")
        return bundle

    def material(self, material_id):
        self._ensure_index()
        return self._materials.get(material_id)

    def material_sgf(self, material_id):
        found = self.material(material_id)
        if not found:
            raise CoachError("resource_missing", f"素材不存在: {material_id}")
        return found[2].get("sgf") or ""

    def check_slide(self, course_id, slide_id):
        bundle = self.bundle(course_id)
        if bundle.slide(slide_id) is None:
            raise CoachError("resource_missing", f"页面不存在: {course_id} {slide_id}")
        return True

    def list_courses(self, learner_id="local"):
        """给 API 用: 已发布课程 + 草稿, 并标注学习者已学/未学状态。

        learning_state: not_started (无 enrollment) | in_progress (学过未过) |
        learned (学员已手动标记学完, 未过通过条件) | passed (达到本课通过条件)。
        前端据此标「未学习/学习中/已学习/已通过」。
        """
        self._ensure_index()
        enrollments = {}
        if self.store is not None:
            try:
                for row in self.store.enrollments(learner_id):
                    enrollments.setdefault(str(row.get("course_id")), row)
            except Exception:                                    # noqa: BLE001
                enrollments = {}
        out = []
        passed_cache = {}
        for (course_id, version), bundle in sorted(self._index.items()):
            enrollment = enrollments.get(course_id)
            learning_state = "not_started"
            passed = False
            enrollment_id = None
            if enrollment is not None and int(enrollment.get("course_version") or 0) == int(version):
                enrollment_id = enrollment.get("enrollment_id")
                # 已通过判定以 outcome 为准 (按其 enrollment 的课程版本);
                # 判定失败不阻塞列表, 退回学习中。同课多版本共用一次判定。
                if enrollment_id not in passed_cache:
                    try:
                        from .learning_store import LearningStore
                        outcome = LearningStore(
                            self.store, courses=self).outcome(enrollment_id)
                        passed_cache[enrollment_id] = bool(outcome.get("passed"))
                    except Exception:                            # noqa: BLE001
                        passed_cache[enrollment_id] = False
                passed = passed_cache[enrollment_id]
                learned = bool((enrollment.get("progress") or {}).get("self_learned"))
                learning_state = "passed" if passed else (
                    "learned" if learned else "in_progress")
            out.append({
                "course_id": course_id,
                "version": version,
                "title": bundle.manifest.get("title") or course_id,
                "goal": bundle.manifest.get("goal") or "",
                "created_at": bundle.manifest.get("created_at") or "",
                **self.publication(course_id, version),
                "slides": len(bundle.slides()),
                "lessons": len(bundle.deck.get("lessons") or []),
                "learning_state": learning_state,
                "passed": passed,
                "learned": learning_state in ("learned", "passed"),
                "enrollment_id": enrollment_id,
            })
        return out

    def publication(self, course_id, version=None):
        from .course_provenance import publication
        return publication(self.bundle(course_id, version), self.store)

    def student_view(self, course_id, version=None):
        """学生看到的课件: 去掉教师材料, 只留页面与素材引用。

        每页带投影后的 interaction (无判定集合) 与本页 board 视图: 作答页的
        board 不含目标气坐标/变化着法 (防答案经学生响应泄露, UX-07); 同一素材
        被讲解页复用时该页 board 仍完整。全局 materials 按最严口径过滤。
        """
        bundle = self.bundle(course_id, version)
        answerable_refs = set()
        interactions = {}
        for slide in bundle.slides():
            projected = student_interaction(slide, bundle.teacher_note(
                slide.get("slide_id") or ""))
            interactions[slide.get("slide_id")] = projected
            if projected["kind"] in ANSWERABLE_INTERACTIONS and slide.get("board_ref"):
                answerable_refs.add(str(slide["board_ref"]))
        lessons = []
        for lesson in bundle.deck.get("lessons") or []:
            slides = []
            for slide in lesson.get("slides") or []:
                projected = interactions.get(slide.get("slide_id")) or {}
                material = bundle.materials.get(str(slide.get("board_ref") or "")) or {}
                board = (material_view(material, for_answer=(
                    projected.get("kind") in ANSWERABLE_INTERACTIONS))
                    if material else None)
                slides.append({
                    "slide_id": slide.get("slide_id"),
                    "type": slide.get("type"),
                    "title": slide.get("title"),
                    "concept_ids": slide.get("concept_ids") or [],
                    "board_ref": slide.get("board_ref"),
                    "narration": slide.get("narration") or "",
                    "steps": slide.get("steps") or [],
                    "completion": slide.get("completion") or {},
                    "interaction": projected,
                    "board": board,
                })
            lessons.append({"lesson_id": lesson.get("lesson_id"),
                            "title": lesson.get("title"),
                            "slides": slides})
        return {
            "course_id": bundle.course_id,
            "version": bundle.version,
            **self.publication(bundle.course_id, bundle.version),
            "title": bundle.manifest.get("title") or bundle.course_id,
            "goal": bundle.manifest.get("goal") or "",
            "lessons": lessons,
            "materials": {name: material_view(
                body, for_answer=name in answerable_refs)
                for name, body in bundle.materials.items()},
        }


def board_view(sgf_text, moves=None, turn="b"):
    """把 SGF (加上若干手) 解成前端能直接画的局面。"""
    try:
        game = Game.from_sgf(sgf_text)
    except Exception:                            # noqa: BLE001
        return None
    game.goto_end()
    board, meta = game.replay()
    color = BLACK if turn == "b" else WHITE
    captured = 0
    played = []
    for coord in moves or []:
        try:
            vertex = parse_coord(coord, board.size)
        except ValueError:
            return None
        if vertex is None:
            color = WHITE if color == BLACK else BLACK
            continue
        try:
            taken = board.play(color, vertex[0], vertex[1])
        except ValueError:
            return None
        captured += len(taken)
        played.append({"coord": coord, "color": "b" if color == BLACK else "w",
                       "captured": len(taken)})
        color = WHITE if color == BLACK else BLACK
    return {"size": board.size, "board": [list(row) for row in board.grid],
            "turn": "b" if color == BLACK else "w", "captured": captured,
            "moves": played, "stones": sum(1 for row in board.grid for value in row
                                           if value != EMPTY)}


COLUMNS = "ABCDEFGHJKLMNOPQRST"


def group_view(board_state, coord):
    """一个坐标上的棋块与气 (前端标气用)。"""
    size = board_state.get("size") or 0
    try:
        vertex = parse_coord(coord, size)
    except ValueError:
        return None
    if vertex is None:
        return None
    grid = board_state.get("board") or []
    x, y = vertex
    if y >= len(grid) or x >= len(grid[y]) or grid[y][x] == EMPTY:
        return None
    color = grid[y][x]
    stack = [(x, y)]
    seen = {(x, y)}
    libs = set()
    while stack:
        cx, cy = stack.pop()
        for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
            if not (0 <= nx < size and 0 <= ny < size):
                continue
            value = grid[ny][nx]
            if value == EMPTY:
                libs.add((nx, ny))
            elif value == color and (nx, ny) not in seen:
                seen.add((nx, ny))
                stack.append((nx, ny))
    human = lambda point: COLUMNS[point[0]] + str(size - point[1])
    return {"coord": coord, "color": "b" if color == BLACK else "w",
            "stones": sorted(human(point) for point in seen),
            "liberties": sorted(human(point) for point in libs),
            "liberty_count": len(libs), "in_atari": len(libs) == 1}


def material_view(material, for_answer=False):
    """素材的派生视图: 局面、目标棋块的气、变化的每一步。

    for_answer=True (学生作答页): 判定相关信息不下发 —— 目标气的坐标列表清空、
    变化只保留首局面 (着法序列与后续局面是待考查信息, 服务端按披露阶段另行给出)。
    """
    body = dict(material or {})
    sgf_text = body.get("sgf") or ""
    turn = body.get("turn") or "b"
    start = board_view(sgf_text, None, turn)
    body["position"] = start
    targets = {}
    for name, target in (body.get("targets") or {}).items():
        coord = (target or {}).get("coord")
        resolved = group_view(start, coord) if (start and coord) else None
        merged = {**(target or {}), **(resolved or {})}
        if for_answer:
            merged["liberties"] = []
            merged.pop("liberty_count", None)
            merged.pop("in_atari", None)
        targets[name] = merged
    body["targets"] = targets
    variations = []
    for variation in body.get("variations") or []:
        moves = variation.get("moves") or []
        states = []
        for index in range(len(moves) + 1):
            state = board_view(sgf_text, moves[:index], turn)
            if state is None:
                break
            states.append(state)
        view = {**variation, "states": states}
        if for_answer:
            view.pop("moves", None)
            view["states"] = states[:1]
            view.pop("expect_captures", None)
        variations.append(view)
    body["variations"] = variations
    return body


def _read_json(path):
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


# --------------------------------------------------------------- 种子课程 ---

def _material(material_id, sgf, turn="w", targets=None, variations=None, notes=None):
    # 字段叫 notes 而不是 annotations: 服务端的 player_packet 会过滤掉
    # annotations 这个键, 课件素材不该被当成棋盘批注。
    return {
        "material_id": material_id,
        "sgf": sgf,
        "turn": turn,
        "targets": targets or {},
        "notes": notes or [],
        "variations": variations or [],
    }


def build_capture_beginner():
    """§11.1 的吃子入门微课: 8 页数气递进 (中心孤子→边角孤子→连块并集→异色减气→
    一气→练习→提子演示→边上预测), 与统一严格的教学审查口径一致。"""
    materials = {
        # 中心孤子四气: 黑 D6 独子, 周围无干扰
        "board-iso-center-01": _material(
            "board-iso-center-01",
            "(;GM[1]FF[4]SZ[9]KM[0]RU[Chinese]AB[dd])",
            turn="b",
            targets={"group-black-01": {"coord": "D6", "color": "b"}}),
        # 边上一颗孤子三气: 黑 A5 独子
        "board-iso-edge-01": _material(
            "board-iso-edge-01",
            "(;GM[1]FF[4]SZ[9]KM[0]RU[Chinese]AB[ae])",
            turn="b",
            targets={"group-black-01": {"coord": "A5", "color": "b"}}),
        # 两子连块六气: 黑 D6、E6 并集数气
        "board-connected-01": _material(
            "board-connected-01",
            "(;GM[1]FF[4]SZ[9]KM[0]RU[Chinese]AB[dd][ed])",
            turn="b",
            targets={"group-black-01": {"coord": "D6", "color": "b"}}),
        # 中心一气: 黑 D6 只剩 D5 一口气
        "board-atari-01": _material(
            "board-atari-01",
            "(;GM[1]FF[4]SZ[9]KM[0]RU[Chinese]AB[dd]AW[cd][ed][dc])",
            turn="w",
            targets={"group-black-01": {"coord": "D6", "color": "b"}},
            variations=[{"variation_id": "variation-fill-last",
                         "moves": ["D5"], "expect_captures": 1}],
            notes=[{"note_id": "note-liberty",
                          "coord": "D5",
                          "text": "这是黑棋最后一口气, 白棋下在这里就能提子。"}]),
        # 中心两气: 黑 D6 还剩 D5、E6
        "board-two-libs-01": _material(
            "board-two-libs-01",
            "(;GM[1]FF[4]SZ[9]KM[0]RU[Chinese]AB[dd]AW[cd][dc])",
            turn="w",
            targets={"group-black-01": {"coord": "D6", "color": "b"}}),
        # 边上一气: 黑 A5 只剩 A4
        "board-atari-edge-01": _material(
            "board-atari-edge-01",
            "(;GM[1]FF[4]SZ[9]KM[0]RU[Chinese]AB[ae]AW[be][ad])",
            turn="w",
            targets={"group-black-01": {"coord": "A5", "color": "b"}},
            variations=[{"variation_id": "variation-fill-last",
                         "moves": ["A4"], "expect_captures": 1}]),
        # 角上两子一气: 黑 A1、B1 只剩 B2
        "board-atari-corner-01": _material(
            "board-atari-corner-01",
            "(;GM[1]FF[4]SZ[9]KM[0]RU[Chinese]AB[ai][bi]AW[ci][ah])",
            turn="w",
            targets={"group-black-01": {"coord": "A1", "color": "b"}},
            variations=[{"variation_id": "variation-fill-last",
                         "moves": ["B2"], "expect_captures": 2}]),
        # 两子连块一气: 黑 F4、G4 只剩 F3 (目标形状与边上一气不同)
        "board-exercise-01": _material(
            "board-exercise-01",
            "(;GM[1]FF[4]SZ[9]KM[0]RU[Chinese]AB[ff][gf]AW[ef][fe][ge][hf][gg])",
            turn="w",
            targets={"group-black-01": {"coord": "F4", "color": "b"}},
            variations=[{"variation_id": "variation-fill-last",
                         "moves": ["F3"], "expect_captures": 2}]),
    }

    def slide(slide_id, kind, title, board_ref, narration, steps, completion,
              concept_ids=None, facts=None):
        out = {
            "schema": "llmboard.lesson-slide.v1",
            "slide_id": slide_id,
            "type": kind,
            "title": title,
            "concept_ids": concept_ids or [],
            "board_ref": board_ref,
            "narration": narration,
            "steps": steps,
            "completion": completion,
            "verification_ref": f"verification-{slide_id}",
        }
        if facts:
            out["facts"] = facts
        return out

    deck = {
        "schema": "llmboard.course-deck.v1",
        "lessons": [{
            "lesson_id": "lesson-01",
            "title": "吃子入门",
            "slides": [
                slide("slide-01", "concept", "先认识气",
                      "board-iso-center-01",
                      "棋盘中间只有一颗黑子。棋子紧挨着的空点就是气: 先自己数一数,"
                      "它的上下左右一共有几口气?",
                      [{"id": "step-01", "action": "highlight_group",
                        "target_ref": "group-black-01"},
                       {"id": "step-02", "action": "mark_liberties", "target_ref": "D6"}],
                      {"kind": "viewed_steps", "step_ids": ["step-01", "step-02"]},
                      concept_ids=["liberties"],
                      facts={"target": "D6", "color": "b", "stone_count": 1,
                             "liberty_count": 4,
                             "liberties": ["C6", "D5", "D7", "E6"]}),
                slide("slide-02", "concept", "边上一颗子有几气",
                      "board-iso-edge-01",
                      "把同一颗子放到边上再数一数: 少了哪个方向的气? 边上和角上的气为什么更少?",
                      [{"id": "step-01", "action": "highlight_group",
                        "target_ref": "group-black-01"},
                       {"id": "step-02", "action": "mark_liberties", "target_ref": "A5"}],
                      {"kind": "viewed_steps", "step_ids": ["step-01", "step-02"]},
                      concept_ids=["liberties"],
                      facts={"target": "A5", "color": "b", "stone_count": 1,
                             "liberty_count": 3,
                             "liberties": ["A4", "A6", "B5"]}),
                slide("slide-03", "concept", "两子连块一起数气",
                      "board-connected-01",
                      "两颗黑子连成一块。气要把两颗子的空邻居合在一起数: 两子相邻的那格不算,"
                      "同一空格挨着两颗子也只算一口气。",
                      [{"id": "step-01", "action": "highlight_group",
                        "target_ref": "group-black-01"},
                       {"id": "step-02", "action": "mark_liberties", "target_ref": "D6"}],
                      {"kind": "viewed_steps", "step_ids": ["step-01", "step-02"]},
                      concept_ids=["liberties"],
                      facts={"target": "D6", "color": "b", "stone_count": 2,
                             "liberty_count": 6,
                             "liberties": ["C6", "D5", "D7", "E5", "E7", "F6"]}),
                slide("slide-04", "comparison", "对方贴近后还剩几气",
                      "board-two-libs-01",
                      "白子贴近之后占掉了几口气? 还剩下哪两口? 对方要连下两手才能提掉这块棋。",
                      [{"id": "step-01", "action": "highlight_group",
                        "target_ref": "group-black-01"},
                       {"id": "step-02", "action": "mark_liberties", "target_ref": "D6"}],
                      {"kind": "compared", "step_ids": ["step-01", "step-02"]},
                      concept_ids=["liberties"],
                      facts={"target": "D6", "color": "b", "stone_count": 1,
                             "liberty_count": 2, "liberties": ["D5", "E6"]}),
                slide("slide-05", "concept", "只剩一口气",
                      "board-atari-01",
                      "再贴一子之后, 先数一数这块黑棋还剩几口气, 剩下的那口在哪里? "
                      "确认了再往下看。",
                      [{"id": "step-01", "action": "highlight_group",
                        "target_ref": "group-black-01"},
                       {"id": "step-02", "action": "mark_liberties", "target_ref": "D6"}],
                      {"kind": "viewed_steps", "step_ids": ["step-01", "step-02"]},
                      concept_ids=["liberties"],
                      facts={"target": "D6", "color": "b", "stone_count": 1,
                             "liberty_count": 1, "liberties": ["D5"]}),
                slide("slide-06", "exercise", "自己提一次子",
                      "board-exercise-01",
                      "黑棋 F4、G4 两子连着, 先把它们当成一块数气。点出它的气, 然后把子提掉。",
                      [{"id": "step-01", "action": "highlight_group",
                        "target_ref": "group-black-01"},
                       {"id": "step-02", "action": "mark_liberties", "target_ref": "F4"}],
                      {"kind": "answered", "step_ids": ["step-01", "step-02"]},
                      concept_ids=["capture", "liberties"],
                      facts={"target": "F4", "color": "b", "stone_count": 2,
                             "liberty_count": 1, "liberties": ["F3"]}),
                slide("slide-07", "demonstration", "角上填最后一口气",
                      "board-atari-corner-01",
                      "看清楚: 角上的两子连块只剩一口气。填掉它, 两颗子一起被提走。",
                      [{"id": "step-01", "action": "mark_liberties", "target_ref": "A1"},
                       {"id": "step-02", "action": "play_variation",
                        "target_ref": "variation-fill-last"}],
                      {"kind": "viewed_steps",
                       "step_ids": ["step-01", "step-02"]},
                      concept_ids=["capture", "liberties"],
                      facts={"target": "A1", "color": "b", "stone_count": 2,
                             "liberty_count": 1, "liberties": ["B2"]}),
                slide("slide-08", "prediction", "边上只剩一气",
                      "board-atari-edge-01",
                      "这次黑棋在边上, 只剩一口气。先想好该下在哪里, 再看答案。",
                      [{"id": "step-01", "action": "highlight_group",
                        "target_ref": "group-black-01"},
                       {"id": "step-02", "action": "ask_question", "target_ref": "slide-08"}],
                      {"kind": "predicted", "step_ids": ["step-01", "step-02"]},
                      concept_ids=["capture", "liberties", "atari"],
                      facts={"target": "A5", "color": "b", "stone_count": 1,
                             "liberty_count": 1, "liberties": ["A4"]}),
            ],
        }],
    }

    teacher = {
        "schema": "llmboard.course-teacher.v1",
        "slides": {
            "slide-08": {
                "goal": "在边上的棋形里同样找得到最后一口气",
                "hints": ["先找出黑棋的相邻空点。",
                          "边上少了一个方向, 气往往只有一两个。",
                          "黑棋在 A5, 它唯一的气在 A4。"],
                "answer": "A4",
                "correct_moves": ["A4"],
                "feedback": {"wrong": "再数一遍 A5 相邻的空点, 只有一处。",
                             "correct": "对, A4 就是黑棋最后一口气。"},
            },
            "slide-06": {
                "goal": "独立完成一次提子",
                "hints": ["黑棋在 F4、G4 是连着的一块, 先数整块的气。",
                          "把气标出来, 只有一处。",
                          "白棋下在 F3 就能把两子一起提掉。"],
                "answer": "F3",
                "correct_moves": ["F3"],
                "feedback": {"wrong": "再看看 F4、G4 周围的空点。",
                             "correct": "F3 填掉最后一口气, 两子一起被提。"},
            },
        },
    }

    manifest = {
        "schema": "llmboard.course-manifest.v1",
        "course_id": SEED_COURSE_ID,
        "version": SEED_COURSE_VERSION,
        "title": "吃子入门",
        "goal": "学会找到棋块的最后一口气, 并在中心、边和角上完成提子。",
        "prerequisites": ["能看懂棋盘坐标"],
        "concept_ids": ["liberties", "capture", "atari"],
        "model_version": "seed-authored-v1",
        "skill_version": "teaching-basics-v1",
        "created_at": "2026-12-10",
    }

    return CourseBundle(SEED_COURSE_ID, SEED_COURSE_VERSION, manifest=manifest, deck=deck,
                        teacher=teacher, materials=materials)
