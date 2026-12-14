"""教练的教学工具 (§6.2): 领域事实、局面读取、学习事件与课程进度。

每个工具都是"只读事实 + 明确披露级别"的组合:
- get_learning_context / get_learner_summary / get_position / inspect_groups 只返回可核对的事实;
- submit_learning_event / get_course_progress 是唯一两个写入或读取进度的工具;
- 写棋谱笔记沿用 CoachAgent 的 write_note。

工具执行函数签名统一是 handler(args, allow) -> dict, allow 是当前披露级别。
"""

import json
import os

from . import life
from .ai import normalize_move
from .coach_runtime import ToolRegistry, is_learning_plan
from .coach_store import CoachError
from .evidence import EvidenceLedger
from .game import BLACK, EMPTY, Game, GameError, parse_coord, vertex_to_human

__all__ = ["build_registry", "load_board", "group_facts"]


def load_board(board_ref, records=None, courses=None):
    """按 board_ref 取一个盘面: 内联 SGF / 课程素材 / 棋谱文件。

    返回 (game, board, meta): board 是回放到当前的棋盘, meta 带行棋方与手数。
    """
    if not isinstance(board_ref, dict):
        raise CoachError("resource_missing", "board_ref 必须是对象")
    text = board_ref.get("sgf")
    if not text and board_ref.get("material_id") and courses is not None:
        text = courses.material_sgf(board_ref.get("material_id"))
    if not text and board_ref.get("record_id") and records is not None:
        text = _record_sgf(records, board_ref.get("record_id"))
    if not text:
        raise CoachError("resource_missing", "board_ref 里没有可用的盘面")
    try:
        game = Game.from_sgf(text)
    except Exception as exc:                     # noqa: BLE001
        raise CoachError("resource_missing", f"盘面解析失败: {exc}") from exc
    game.goto_end()
    board, meta = game.replay()
    return game, board, meta


def _record_sgf(records, record_id):
    """从「我的棋谱」里读一盘棋的 SGF 原文。"""
    row = records.get(str(record_id))
    if not row:
        return ""
    text = row.get("sgf") or row.get("source") or ""
    if text:
        return text
    path = row.get("file") or ""
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    return ""


def _human(board, point):
    return vertex_to_human(point, board.size)


def group_facts(board, coord):
    """一个坐标上的棋块与气 (数气的事实来源)。"""
    try:
        vertex = parse_coord(coord, board.size)
    except ValueError as exc:
        raise CoachError("resource_missing", f"坐标无法识别: {coord}") from exc
    if vertex is None:
        raise CoachError("resource_missing", f"坐标不能是虚手: {coord}")
    x, y = vertex
    if board.grid[y][x] == EMPTY:
        return {"coord": coord, "empty": True, "stones": [], "liberties": []}
    stones, libs = board.chain(x, y)
    color = "b" if board.grid[y][x] == BLACK else "w"
    return {
        "coord": coord,
        "empty": False,
        "color": color,
        "stones": sorted(_human(board, point) for point in stones),
        "liberties": sorted(_human(board, point) for point in libs),
        "liberty_count": len(libs),
        "in_atari": len(libs) == 1,
    }


def _position_facts(game, board, meta, coord=None):
    out = {
        "size": board.size,
        "turn": "b" if meta.get("turn") == BLACK else "w",
        "move_no": meta.get("move_no"),
        "stones": sum(1 for row in board.grid for value in row if value != EMPTY),
        "captures": meta.get("captures") or {},
        "komi": game.root.get("KM"),
        "rules": game.root.get("RU"),
        "ko": _human(board, board.ko) if board.ko else None,
    }
    if coord:
        out["target"] = group_facts(board, coord)
    return out


def build_registry(store, context, records=None, quiz=None, courses=None, agent=None,
                   learner_id="local", scope=None, api=None, skills=None,
                   knowledge_graph_enabled=None):
    """组装教练可用的工具集。"""
    # §2.3: 主教练与作者工具都就绪时才是完整的 51 项教学注册表, 启用权限矩阵。
    # 局部注册表 (单测替身、旧链路) 不启用, 保持既有角色/披露语义。
    policy_on = bool(agent is not None and api is not None and hasattr(api, "planner"))
    registry = ToolRegistry(enforce_agent_permissions=policy_on)
    scope = dict(scope or {})

    def tool_learning_context(args, allow):
        ref = context.bind(args.get("context_ref") or {})
        return {"context": ref, "label": context.context_label(ref),
                "disclosure": allow, "resource_key": ref.get("resource_key")}

    def tool_learner_summary(args, allow):
        concepts = args.get("concept_ids") or []
        rows = store.concept_progress(learner_id)
        if concepts:
            rows = [row for row in rows if row["concept_id"] in concepts]
        try:
            limit = min(200, max(1, int(args.get("limit") or 50)))
        except (TypeError, ValueError):
            raise CoachError("resource_missing", "limit 必须是整数")
        offset = 0
        try:
            offset = max(0, int(args.get("offset") or 0))
        except (TypeError, ValueError):
            raise CoachError("resource_missing", "offset 必须是整数")
        events = store.learning_events(learner_id, limit=offset + limit)[offset:]
        return {"fact_kind": "learning_record", "concepts": rows, "recent_events": [
            {"kind": row["kind"], "concept_ids": row["concept_ids"], "correct": row["correct"],
             "hint_level": row["hint_level"], "created_at": row["created_at"],
             "event_id": row["event_id"]} for row in events]}

    def tool_learning_snapshot(args, allow):
        """统计观察快照 (精炼 §5.1): 从真实学习事件聚合各知识点表现, 存成可引用
        的快照 (来源范围/口径/取数时点/内容哈希), 训练安排引用快照而不是
        模型临时编造的标签。快照不可变: 数据变了要重新取快照。"""
        from .coach_store import new_id, now_ts, sha256_json
        concept_filter = [str(item) for item in (args.get("concept_ids") or [])]
        events = store.learning_events(learner_id, limit=1000)
        metrics = {}
        for event in events:
            # 口径 (记忆方案 §7): 只有可判定作答计 attempts; 浏览只计 viewed;
            # 独立做对 (无提示) 与看提示后做对分开, 不把浏览冒充掌握。
            kind = str(event.get("kind") or "")
            for concept_id in event.get("concept_ids") or []:
                slot = metrics.setdefault(str(concept_id), {
                    "attempts": 0, "correct": 0, "hints": 0, "viewed": 0,
                    "first_correct": 0, "hinted_correct": 0})
                if kind == "page_viewed":
                    slot["viewed"] += 1
                    continue
                if kind != "exercise_submitted":
                    continue
                slot["attempts"] += 1
                hint_level = int(event.get("hint_level") or 0)
                slot["hints"] += hint_level
                if event.get("correct"):
                    slot["correct"] += 1
                    if hint_level > 0:
                        slot["hinted_correct"] += 1
                    else:
                        slot["first_correct"] += 1
        if concept_filter:
            metrics = {key: value for key, value in metrics.items()
                       if key in concept_filter}
        taken_at = now_ts()
        content_hash = sha256_json({"learner_id": learner_id,
                                    "concept_ids": concept_filter,
                                    "metrics": metrics})
        evidence_id = new_id("snap")
        store.save_evidence(evidence_id, "observation_snapshot",
                            resource_ref=learner_id, content_hash=content_hash,
                            verification={"learner_id": learner_id,
                                          "metrics": metrics,
                                          "filters": {"concept_ids": concept_filter},
                                          "source_event_count": len(events),
                                          "taken_at": taken_at,
                                          "content_hash": content_hash})
        return {"fact_kind": "learning_record",
                "snapshot_ref": f"snapshot:{evidence_id}",
                "evidence_id": evidence_id, "taken_at": taken_at,
                "content_hash": content_hash, "metrics": metrics,
                "capability_limits": ["快照是取数时点的统计口径, 不是新的学习事件; "
                                      "引用快照时说清这是当时的聚合表现"]}

    def tool_get_position(args, allow):
        game, board, meta = load_board(args.get("board_ref") or {}, records=records,
                                       courses=courses)
        out = _position_facts(game, board, meta, args.get("coord"))
        out["fact_kind"] = "board_fact"
        return out

    def tool_inspect_groups(args, allow):
        game, board, meta = load_board(args.get("board_ref") or {}, records=records,
                                       courses=courses)
        targets = args.get("targets") or ([args["coord"]] if args.get("coord") else [])
        groups = []
        for coord in targets:
            groups.append(group_facts(board, coord))
        return {"size": board.size, "groups": groups}

    def _bank_studio():
        studio = getattr(api, "studio", None)
        if studio is None or not hasattr(studio, "bank_sample"):
            raise CoachError("provider_error", "题库不可用")
        return studio

    def _allow_answer(allow):
        if isinstance(allow, dict):
            return bool(allow.get("allow_answer"))
        return str(allow or "") == "teacher"

    def tool_search_courses(args, allow):
        """检索已发布课程 (只读): 供主教练选课与计划引用真实 course_id 版本。"""
        if courses is None:
            raise CoachError("provider_error", "课程库不可用")
        keyword = str(args.get("keyword") or "").strip().lower()
        concept_ids = [str(c) for c in (args.get("concept_ids") or [])]
        try:
            limit = min(20, max(1, int(args.get("limit") or 10)))
        except (TypeError, ValueError):
            raise CoachError("resource_missing", "limit 必须是整数")
        matches = []
        for row in courses.list_courses():
            if row.get("status") != "ready":
                continue
            haystack = " ".join(str(row.get(k) or "") for k in
                                ("course_id", "title", "goal")).lower()
            concepts = [str(c) for c in (row.get("concept_ids") or [])]
            if not concepts:
                try:
                    manifest = courses.bundle(
                        row.get("course_id"), row.get("version")).manifest
                    concepts = [str(c) for c in (manifest.get("concept_ids") or [])]
                except Exception:                # noqa: BLE001
                    concepts = []
            if keyword and keyword not in haystack and not any(
                    keyword in c.lower() for c in concepts):
                continue
            if concept_ids and not set(concept_ids) & set(concepts):
                continue
            matches.append({
                "course_id": row.get("course_id"), "version": row.get("version"),
                "title": row.get("title"), "goal": row.get("goal"),
                "concept_ids": concepts, "slides": row.get("slides"),
                "learning_state": row.get("learning_state")})
        # 同课多版本只回最高版本, 避免模型在同名课之间歧义选择。
        by_id = {}
        for row in matches:
            previous = by_id.get(row["course_id"])
            if not previous or int(row["version"]) > int(previous["version"]):
                by_id[row["course_id"]] = row
        matches = list(by_id.values())[:limit]
        return {"fact_kind": "course_catalog", "courses": matches,
                "count": len(matches)}

    # 作者查经典棋形的入门难度带: starter 与 18k-12k (弱者行列), 配子数/路数
    # 硬上限先筛再抽样 —— 难度与无关棋子太高会污染模型对棋形的判断。
    BEGINNER_RANKS = ["starter", "18k", "17k", "16k", "15k", "14k", "13k", "12k"]

    def tool_find_problems(args, allow):
        """§6.2 find_materials: 按主题/难度从题库抽题 (只回题面, 不回答案)。

        作者角色缺省套入门带硬过滤 (难度带/<=20 子/<=9 路); 显式传
        max_stones/max_size/ranks/rank 时尊重显式值。缺省过滤后无候选时
        逐级放宽并在结果里以 relaxed 标记, 超限题只能作备选, 不静默混入。
        """
        studio = _bank_studio()
        try:
            count = min(10, max(1, int(args.get("count") or 3)))
        except (TypeError, ValueError):
            raise CoachError("resource_missing", "count 必须是整数")
        exclude = args.get("exclude_ids") or []
        if not isinstance(exclude, list):
            raise CoachError("resource_missing", "exclude_ids 必须是列表")
        explicit = any(args.get(key) is not None
                       for key in ("max_stones", "max_size", "ranks", "rank"))
        role = allow.get("role") if isinstance(allow, dict) else None
        is_author = role == "author" and not explicit
        filters = {"max_stones": args.get("max_stones"), "max_size": args.get("max_size"),
                   "allowed_ranks": args.get("ranks")}
        if args.get("ranks") is not None and not isinstance(args.get("ranks"), list):
            raise CoachError("resource_missing", "ranks 必须是数组")
        for key in ("max_stones", "max_size"):
            if filters[key] is not None:
                try:
                    filters[key] = int(filters[key])
                except (TypeError, ValueError):
                    raise CoachError("resource_missing", f"{key} 必须是整数")
        relaxed = None
        if is_author:
            filters = {"max_stones": 20, "max_size": 9,
                       "allowed_ranks": list(BEGINNER_RANKS)}

        def _sample(active):
            kwargs = dict(active)
            if role == "author":
                kwargs["deterministic"] = True   # 作者候选稳定排序, 可复现比较
            return studio.bank_sample(
                topic=str(args.get("topic") or "") or None,
                rank=str(args.get("rank") or "") or None,
                count=count, exclude_ids=exclude,
                exclude_seen=bool(args.get("exclude_seen")), **kwargs)

        problems = _sample(filters)
        if is_author and not problems:
            relaxed = {"max_stones": 30, "max_size": 13, "ranks": "all"}
            problems = _sample({"max_stones": 30, "max_size": 13, "allowed_ranks": None})
            filters = {"max_stones": 30, "max_size": 13, "allowed_ranks": None}
        if is_author and not problems:
            relaxed = {"max_stones": None, "max_size": None, "ranks": "all"}
            problems = _sample({"max_stones": None, "max_size": None,
                                "allowed_ranks": None})
            filters = {"max_stones": None, "max_size": None, "allowed_ranks": None}
        if is_learning_plan(allow.get("task")):
            # 给主教练选题所需的信息，棋形与答案留在练习页和作者工具内。
            topics = sorted({row["topic"] for row in studio._catalog().values()}) if not problems else []
            return {"fact_kind": "bank_reference",
                    "problems": [{k: p.get(k) for k in ("id", "topic", "rank", "question",
                                                         "seen_before", "stone_count",
                                                         "size")}
                                 for p in problems],
                    "available_topics": topics,
                    "hint": "按题型精确检索，使用返回的 id 组织 problem_ids 题单。"}
        result = {"fact_kind": "bank_reference", "problems": problems,
                  "hint": "用 get_problem 取题面 SGF 后可用 get_position/inspect_groups/prove_life 讲解;"}
        if is_author or explicit:
            result["filters"] = filters
        if relaxed is not None:
            result["relaxed"] = relaxed
            result["hint"] += ("入门带过滤无候选, 已逐级放宽 (relaxed 标记): "
                               "超限题只能作单列备选, 不得当作合格池首选; "
                               "仍不足时转图谱例局或可验证自建例并记录缺口。")
        return result

    def tool_get_problem(args, allow):
        """取一道题的题面与可直接喂给读盘工具的 board_ref; 答案按披露级别控制。"""
        studio = _bank_studio()
        pid = str(args.get("problem_id") or args.get("id") or "").strip()
        if not pid:
            raise CoachError("resource_missing", "get_problem 需要 problem_id")
        reveal = bool(args.get("reveal")) and _allow_answer(allow)
        try:
            problem = studio.bank_get(pid, reveal=reveal)
        except GameError as exc:
            raise CoachError("resource_missing", str(exc)) from exc
        problem["board_ref"] = {"sgf": problem["sgf"], "turn": problem["turn"]}
        problem["reveal_denied"] = bool(args.get("reveal")) and not reveal
        return problem

    def tool_grade_problem(args, allow):
        """给题库题判题并记一条学习事件: 答案只在服务端比对, 只回对错不回答案。

        request_id 幂等 (同一次作答重复提交只记一条); 坐标不合法直接报错不落记录。
        """
        studio = _bank_studio()
        pid = str(args.get("problem_id") or args.get("id") or "").strip()
        move_raw = str(args.get("move") or "").strip()
        request_id = str(args.get("request_id") or "").strip()
        if not pid:
            raise CoachError("resource_missing", "grade_problem 需要 problem_id")
        if not move_raw:
            raise CoachError("resource_missing", "grade_problem 需要 move (学生落点)")
        if not request_id:
            raise CoachError("resource_missing", "grade_problem 需要 request_id (幂等键)")
        try:
            problem = studio.bank_get(pid, reveal=True)
        except GameError as exc:
            raise CoachError("resource_missing", str(exc)) from exc
        answers = problem.get("answers") or []
        if not answers:
            return {"problem_id": pid, "gradable": False,
                    "hint": "这道题没有可直接判定的答案列表, 请用讲解引导学生作答。"}
        size = int(problem.get("size") or 19)
        try:
            move = normalize_move(move_raw, size)
        except Exception as exc:             # noqa: BLE001 - 坐标不合法不落记录
            raise CoachError("resource_missing", f"落子不合法: {move_raw}") from exc
        correct_set = set()
        for answer in answers:
            try:
                correct_set.add(normalize_move(str(answer), size))
            except Exception:                # noqa: BLE001
                continue
        correct = move in correct_set
        seen_before = bool(problem.get("seen_before"))
        event, created = store.add_learning_event(
            learner_id, "problem_answer", request_id,
            activity_id=args.get("activity_id"),
            payload={"problem_id": pid, "move": move, "correct": correct,
                     "topic": problem.get("topic") or ""},
            concept_ids=[], evidence_refs=[pid], hint_level=0,
            correct=correct, seen_before=seen_before)
        return {"problem_id": pid, "move": move, "correct": correct,
                "seen_before": seen_before, "recorded": created,
                "event_id": event["event_id"], "gradable": True}

    def tool_inspect_eyes(args, allow):
        """基础死活: 读目标棋块的眼形 (真眼/假眼/气数), 模型不数空点。"""
        game, board, meta = load_board(args.get("board_ref") or {}, records=records,
                                       courses=courses)
        coord = str(args.get("coord") or args.get("target") or "").strip().upper()
        report = life.eye_report(board, coord) if coord else None
        if report is None:
            raise CoachError("resource_missing", f"{coord or '(未给坐标)'} 上没有棋子")
        return report

    def tool_prove_life(args, allow):
        """结构化死活证明 (v2): 按题面命题搜索并返回已核验的结论与证书。

        参数: target/attacker (兼容旧调用)、to_move/to_play (实际行棋方,
        缺省素材盘面行棋方)、targets (多目标坐标列表)、goal_kind
        (force_clean_capture/force_stable_life/prevent_capture)、
        budget_tier (interactive|offline) 或显式 max_nodes/max_seconds;
        max_depth 仅在显式给出时生效为 ply 上限 (不再有 12 的隐式硬顶)。
        规则与同形历史取自盘面 SGF 的 Game (RU/KO), 不硬编码。
        """
        game, board, meta = load_board(args.get("board_ref") or {}, records=records,
                                       courses=courses)
        target = str(args.get("target") or args.get("coord") or "").strip().upper()
        attacker = str(args.get("attacker") or "").strip().lower()
        goal_kind = str(args.get("goal_kind") or "force_clean_capture").strip()
        if goal_kind not in ("force_clean_capture", "force_stable_life",
                             "prevent_capture"):
            raise CoachError("resource_missing", f"未知 goal_kind: {goal_kind}")
        if attacker not in ("b", "w"):
            if goal_kind == "force_clean_capture":
                raise CoachError("resource_missing", "prove_life 需要 attacker (b 或 w)")
            attacker = "w"  # 稳定活命题里攻方只作记录, 由目标色在 solve 内校正
        to_play = str(args.get("to_play") or args.get("to_move") or "").strip().lower()
        if to_play not in ("b", "w"):
            ref_turn = str((args.get("board_ref") or {}).get("turn") or "").strip().lower()
            turn_color = meta.get("turn")
            if ref_turn in ("b", "w"):
                to_play = ref_turn
            elif turn_color == BLACK:
                to_play = "b"
            elif turn_color == 2 or turn_color == "w":
                to_play = "w"
            else:
                to_play = attacker
        # 预算: 档位或显式参数; 不再用深度 12 硬顶冒充能力上限
        tier = str(args.get("budget_tier") or "").strip().lower()
        budget = None
        if tier in ("interactive", "offline"):
            from .life_problem import INTERACTIVE_BUDGET, OFFLINE_BUDGET
            budget = dict(INTERACTIVE_BUDGET if tier == "interactive" else OFFLINE_BUDGET)
        try:
            max_depth = args.get("max_depth")
            max_depth = int(max_depth) if max_depth is not None else None
            max_nodes = args.get("max_nodes")
            max_nodes = int(max_nodes) if max_nodes is not None else None
            max_seconds = args.get("max_seconds")
            max_seconds = float(max_seconds) if max_seconds is not None else None
        except (TypeError, ValueError):
            raise CoachError("resource_missing",
                             "max_depth/max_nodes/max_seconds 必须是数字")
        if max_depth is not None and max_depth < 1:
            raise CoachError("resource_missing", "max_depth 必须为正整数")
        if max_nodes is not None and max_nodes < 1:
            raise CoachError("resource_missing", "max_nodes 必须为正整数")
        first_moves = args.get("first_moves")
        if first_moves is not None and not isinstance(first_moves, list):
            raise CoachError("resource_missing", "first_moves 必须是坐标列表")
        targets = args.get("targets")
        if targets is not None and not isinstance(targets, list):
            raise CoachError("resource_missing", "targets 必须是坐标列表")
        from .life_problem import history_of
        hist = history_of(game)
        history = {"hashes": hist["hashes"], "turns": hist["turns"],
                   "_status": "known"}
        solved = life.solve(board, target, attacker, max_depth=max_depth,
                            max_nodes=max_nodes, max_seconds=max_seconds,
                            first_moves=first_moves, to_play=to_play,
                            targets=targets, goal_kind=goal_kind,
                            ko_rule=game.ko_rule, history=history, budget=budget)
        if isinstance(solved, dict):
            # 保留搜索原结论类型 (proven 只有证书核验通过时才由服务端写), 不在此升级。
            solved = {**solved, "fact_kind": "proof_search"}
        return solved

    def tool_replay_variation(args, allow):
        """基础死活: 重放一串着法, 核对合法性与提子数 (canonical 检查用)。"""
        game, board, meta = load_board(args.get("board_ref") or {}, records=records,
                                       courses=courses)
        moves = args.get("moves") or []
        if not isinstance(moves, list):
            raise CoachError("resource_missing", "moves 必须是坐标列表")
        first_color = str(args.get("first_color") or "").strip().lower()
        if first_color not in ("b", "w"):
            turn = (args.get("board_ref") or {}).get("turn") or meta.get("turn")
            first_color = "b" if turn in (BLACK, "b", 1) else "w" if turn else "b"
        return life.replay(board, [str(item) for item in moves], first_color=first_color)

    def tool_get_evidence(args, allow):
        """查素材的证据台账: 等级取最高一条, 附上全部证据记录。"""
        material_id = str(args.get("material_id") or "").strip()
        if not material_id:
            raise CoachError("resource_missing", "get_evidence 需要 material_id")
        ledger = EvidenceLedger(store)
        entries = ledger.entries(material_id)
        if not entries:
            entries = [row for row in ledger.entries()
                       if str(row.get("resource_ref") or "").endswith(":" + material_id)]
        level = "draft"
        for row in entries:
            from .evidence import level_rank, normalize_level
            candidate = normalize_level((row.get("verification") or {}).get("level")
                                        if isinstance(row.get("verification"), dict) else None)
            if level_rank(candidate) > level_rank(level):
                level = candidate
        return {"material_id": material_id, "level": level, "entries": entries}

    def tool_submit_learning_event(args, allow):
        request_id = str(args.get("request_id") or "").strip()
        if not request_id:
            raise CoachError("resource_missing", "submit_learning_event 需要 request_id")
        payload = args.get("payload") or {}
        correct = payload.get("correct")
        event, created = store.add_learning_event(
            learner_id, str(args.get("kind") or "learning"),
            request_id, activity_id=args.get("activity_id"), payload=payload,
            concept_ids=args.get("concept_ids") or [],
            evidence_refs=args.get("evidence_refs") or [],
            hint_level=int(payload.get("hint_level") or 0),
            correct=correct if isinstance(correct, bool) else None,
            seen_before=bool(payload.get("seen_before")))
        return {"event_id": event["event_id"], "created": created,
                "duplicate": not created, "kind": event["kind"]}

    def tool_load_teaching_skill(args, allow):
        """§6.1: 先看名称与描述, 匹配上了再读完整技能。"""
        if skills is None:
            raise CoachError("provider_error", "教学技能包不可用")
        name = str(args.get("name") or "").strip()
        skill = skills.get(name)
        if skill is None:
            raise CoachError("resource_missing", f"没有这个教学技能: {name}",
                             available=skills.names())
        return skill.full()

    def _knowledge_graph_on():
        """设置开关实时判定: 调用方传入 callable 时每次调用现查 (运行时开关生效);
        布尔直接用; 未接线 (None) 默认关闭。"""
        if callable(knowledge_graph_enabled):
            return bool(knowledge_graph_enabled())
        return bool(knowledge_graph_enabled)

    def tool_query_knowledge_graph(args, allow):
        """查围棋知识图谱 (go-knowledge): 术语消歧/手法讲解/先修/例局。

        设置中默认关闭: 未启用时明确拒绝 (feature_disabled), 不返回任何图谱内容。
        """
        if not _knowledge_graph_on():
            raise CoachError("feature_disabled",
                             "知识图谱未启用（默认关闭）: 请在设置 › 通用设置中开启「围棋知识图谱」后再查询。")
        operation = str(args.get("operation") or "").strip()
        if not operation:
            raise CoachError("invalid_request", "query_knowledge_graph 需要 operation")
        from .go_knowledge import query as kg_query
        try:
            return kg_query(operation, args)
        except KeyError as exc:
            raise CoachError("resource_missing", f"知识图谱中没有概念: {exc.args[0] if exc.args else operation}") from exc
        except ValueError as exc:
            raise CoachError("invalid_request", str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 图谱加载失败不崩教练
            raise CoachError("provider_error", f"知识图谱不可用: {exc}") from exc

    def tool_get_course_progress(args, allow):
        enrollment = store.enrollment(str(args.get("enrollment_id") or ""))
        if enrollment is None:
            raise CoachError("resource_missing", "课程学习记录不存在")
        return {"enrollment": enrollment,
                "activities": store.activities(enrollment_id=enrollment["enrollment_id"])}

    def tool_request_course_generation(args, allow):
        """精炼 §6/R4: 默认走自主 Agent 子任务 (executor=agent-v2), 不再默认启动
        固定七阶段流水线。只有显式 executor="legacy" 才走旧兼容路径并标记。"""
        if api is None:
            raise CoachError("provider_error", "当前环境不能生成课程")
        title = str(args.get("title") or "").strip()
        goal = str(args.get("goal") or "").strip()
        if not title and not goal:
            raise CoachError("resource_missing", "生成课程需要 title 或 goal")
        try:
            wait_seconds = max(0, int(args.get("wait_seconds") or 0))
        except (TypeError, ValueError):
            raise CoachError("resource_missing", "wait_seconds 必须是整数")
        fields = {"title": title, "goal": goal,
                  "concept_ids": [str(item) for item in (args.get("concept_ids") or [])],
                  "prerequisites": [str(item) for item in (args.get("prerequisites") or [])],
                  "slide_range": args.get("slide_range") or None,
                  "slide_count": args.get("slide_count"),
                  "evidence_required": bool(args.get("evidence_required")),
                  "course_id": str(args.get("course_id") or "").strip()}
        model_config = dict(allow.get("model_config") or {})
        parent_task = None
        if isinstance(allow, dict) and isinstance(allow.get("task"), dict):
            parent_task = allow["task"]
        elif isinstance(allow, dict) and allow.get("task_id"):
            parent_task = store.agent_task(str(allow["task_id"]))
        executor = str(args.get("executor") or "").strip().lower()
        if is_learning_plan(parent_task):
            executor, wait_seconds = "agent-v2", 0
            if not store.plan_catalog_checked(parent_task["task_id"]):
                raise CoachError("resource_missing", "先调用 search_courses 检查可复用课程。")
            child = store.one(
                "SELECT task_id, status FROM agent_tasks WHERE parent_task_id=?"
                " AND intent='author_course' AND status NOT IN ('failed','cancelled')"
                " AND goal=? LIMIT 1", (parent_task["task_id"], goal or title))
            if child:
                return {"status": "incomplete", "agent_task_id": child["task_id"],
                        "summary": "该目标已有备课任务，请查看 task_get 中的子任务结果。"}
        if executor != "legacy" and hasattr(api, "create_agent_task_and_run"):
            constraints = {key: fields[key] for key in
                           ("title", "concept_ids", "prerequisites", "slide_range",
                            "slide_count", "evidence_required", "course_id")
                           if fields[key] is not None and fields[key] not in ("", [])}
            try:
                child = api.create_agent_task_and_run(
                    intent="author_course", goal=goal or title,
                    parent_task=parent_task, constraints=constraints,
                    extra_request={key: value for key, value in fields.items()
                                   if value is not None},
                    model_config=model_config)
            except CoachError as exc:
                return {"status": "error", "code": "task_scope_conflict"
                        if "task_scope_conflict" in str(exc.message) else exc.code,
                        "summary": exc.message, "recoverable": True,
                        "detail": exc.detail,
                        "adjustments": ["子任务授权不能超过父任务; 在父任务范围内用草稿工具工作, "
                                        "或请用户以明确的生成请求创建作者任务"]}
            task_id = child["task_id"]
            if wait_seconds:
                import time as _time
                deadline = _time.monotonic() + min(wait_seconds, 180)
                status = "running"
                while _time.monotonic() < deadline:
                    current = store.agent_task(task_id)
                    status = (current or {}).get("status") or status
                    if status in ("succeeded", "failed", "partial", "cancelled",
                                  "needs_review"):
                        break
                    _time.sleep(0.5)
                current = store.agent_task(task_id) or {}
                published = (current.get("result") or {}).get("published_course") or {}
                return {"status": status, "executor_version": "agent-v2",
                        "agent_task_id": task_id, "run_id": child.get("run_id"),
                        "course_id": published.get("course_id") or fields["course_id"],
                        "version": published.get("version"),
                        "bundle_status": published.get("bundle_status"),
                        "task_status": (current.get("result") and current.get("status")) or status}
            return {"status": "waiting_task",
                    "summary": "课程子任务已在后台运行 (Agent 循环), 等待其完成事件后接续处理",
                    "waiting_on": {"kind": "agent_task", "task_id": task_id,
                                   "run_id": child.get("run_id")},
                    "agent_task_id": task_id, "run_id": child.get("run_id"),
                    "executor_version": "agent-v2",
                    "course_id": fields["course_id"], "recoverable": True,
                    "retry_after": 5,
                    "adjustments": ["父任务进入 waiting_task; 子任务完成后查看其发布记录"
                                    "与验证回执, 不要原样重复提交"]}
        # 显式 legacy 兼容路径 (旧固定流水线), 明确标记 executor_version。
        request = {"title": title, "goal": goal,
                   "concept_ids": fields["concept_ids"],
                   "prerequisites": fields["prerequisites"],
                   "slide_range": fields["slide_range"],
                   "evidence_required": fields["evidence_required"],
                   "course_id": fields["course_id"],
                   "model_config": model_config,
                   "parent_run_id": allow.get("run_id")}
        run = api.start_generation(request, course_id=request["course_id"] or None,
                                   wait=min(wait_seconds, 180))
        if wait_seconds:
            summary = api.generation_report(run["run_id"])
            summary["executor_version"] = "legacy-v1"
            summary["hint"] = ("课程已发布, 学生可以在课程列表里开始学习。"
                               if summary.get("bundle_status") == "ready"
                               else "草稿已保存但还没通过审查, 需要按问题清单修订。")
            return summary
        return {"status": "waiting_task",
                "summary": "课程子任务已在后台运行 (legacy 兼容路径), 等待其完成事件后接续处理",
                "waiting_on": {"kind": "generation_run", "run_id": run["run_id"]},
                "run_id": run["run_id"], "task_id": run["run_id"],
                "executor_version": "legacy-v1",
                "course_id": request["course_id"], "recoverable": True,
                "retry_after": 5,
                "adjustments": ["父任务进入 waiting_task; 子任务完成后查看 generation_report"
                                " 或课程版本状态, 不要原样重复提交"]}

    if api is not None and hasattr(api, "planner"):
        step_fields = {"date": {"type": "string", "description": "YYYY-MM-DD"},
                       "minutes": {"type": "integer"}, "title": {"type": "string"},
                       "course_id": {"type": "string"}, "course_version": {"type": "integer"},
                       "problem_ids": {"type": "array", "items": {"type": "string"}}}
        registry.register(
            "revise_study_plan", "根据本轮学员诉求与证据调整右侧当前学习。一次提交全部改动。"
            "changes 按 step_id 改期、调整分钟数或替换课程/题单。add 追加步骤。"
            "新增或替换必须有标题和已发布 course_id+course_version 或真实 problem_ids。"
            "已开始步骤受保护。返回 applied=false 表示仅提出建议，等待学员采用。",
            {"type": "object", "required": ["reason"], "properties": {
                "reason": {"type": "string"},
                "changes": {"type": "array", "items": {"type": "object", "required": ["step_id"],
                            "properties": {**step_fields, "step_id": {"type": "string"}}}},
                "add": {"type": "array", "items": {"type": "object", "properties": step_fields,
                        "required": ["date", "title"]}}}},
            api.planner.revise, roles=("coach",), writes=True, cost="local")

    registry.register(
        "get_learning_context", "读当前讨论对象: 页面、局面、状态与本轮披露级别。",
        {"type": "object", "properties": {"context_ref": {"type": "object"}}},
        tool_learning_context, roles=("coach", "author"))
    registry.register(
        "get_learner_summary", "读学习者档案: 知识点表现与最近学习事件。",
        {"type": "object", "properties": {
            "concept_ids": {"type": "array", "items": {"type": "string"}},
            "limit": {"type": "integer"}, "offset": {"type": "integer"}}},
        tool_learner_summary)
    registry.register(
        "learning_snapshot", "把真实学习事件聚合成可引用的统计快照 (返回 snapshot:<id> 与各知识点 "
                             "attempts/correct), 供训练安排的 evidence_refs 引用。",
        {"type": "object", "properties": {
            "concept_ids": {"type": "array", "items": {"type": "string"}}}},
        tool_learning_snapshot, roles=("coach", "author", "teacher"))
    registry.register(
        "search_courses", "检索已发布课程 (course_id/版本/标题/目标/知识点), "
                          "选好后在训练项里写真实 course_id, 不要只写课名散文。",
        {"type": "object", "properties": {
            "keyword": {"type": "string"},
            "concept_ids": {"type": "array", "items": {"type": "string"}},
            "limit": {"type": "integer"}}},
        tool_search_courses, roles=("coach", "author", "teacher"))
    registry.register(
        "get_position", "读盘面事实: 路数、行棋方、棋子数与目标棋块。",
        {"type": "object", "properties": {
            "board_ref": {"type": "object"}, "coord": {"type": "string"}},
         "required": ["board_ref"]},
        tool_get_position, roles=("coach", "author"))
    registry.register(
        "inspect_groups", "数气: 给棋盘与目标点, 返回棋块坐标与气点。",
        {"type": "object", "properties": {
            "board_ref": {"type": "object"},
            "targets": {"type": "array", "items": {"type": "string"}}},
         "required": ["board_ref"]},
        tool_inspect_groups, roles=("coach", "author"))
    registry.register(
        "find_problems", "从题库按主题/等级抽题来教 (只回题面); 可排除已见题。"
                         "作者编写素材前先用它多查几道 (count=10) 对比结构: 看摆子、关键子与问法,"
                         "选最经典干净的再采用 (adopt_bank_problem) 或创作, 不要只看一两道就动笔。"
                         "作者角色缺省按入门带硬过滤 (starter/18k-12k, max_stones<=20, max_size<=9),"
                         "返回含 stone_count/size/rank; 可用 max_stones/max_size/ranks 显式覆盖。",
        {"type": "object", "properties": {
            "topic": {"type": "string"}, "rank": {"type": "string"},
            "count": {"type": "integer"}, "exclude_seen": {"type": "boolean"},
            "max_stones": {"type": "integer"}, "max_size": {"type": "integer"},
            "ranks": {"type": "array", "items": {"type": "string"}},
            "exclude_ids": {"type": "array", "items": {"type": "string"}}}},
        tool_find_problems, roles=("coach", "teacher", "author"))
    registry.register(
        "get_problem", "取一道题的题面与 SGF (board_ref 可直接喂给读盘工具); 答案按披露控制。",
        {"type": "object", "properties": {
            "problem_id": {"type": "string"}, "reveal": {"type": "boolean"}},
         "required": ["problem_id"]},
        tool_get_problem, roles=("coach", "author", "teacher"))
    registry.register(
        "grade_problem", "给学生这道题的落点判对错并记学习事件 (答案不返回, 只回对错)。",
        {"type": "object", "properties": {
            "problem_id": {"type": "string"}, "move": {"type": "string"},
            "request_id": {"type": "string"}, "activity_id": {"type": "string"}},
         "required": ["problem_id", "move", "request_id"]},
        tool_grade_problem, roles=("coach", "teacher"))
    registry.register(
        "inspect_eyes", "读眼形: 给棋盘与目标点, 返回真眼/假眼、独立真眼数与气数。",
        {"type": "object", "properties": {
            "board_ref": {"type": "object"}, "coord": {"type": "string"},
            "target": {"type": "string"}},
         "required": ["board_ref"]},
        tool_inspect_eyes, roles=("coach", "author"))
    registry.register(
        "prove_life", "结构化死活证明: 返回 v2 结论/状态、证书与显示线 (dead/alive/unknown 为兼容投影)。",
        {"type": "object", "properties": {
            "board_ref": {"type": "object"}, "target": {"type": "string"},
            "attacker": {"type": "string"}, "to_move": {"type": "string"},
            "targets": {"type": "array", "items": {"type": "string"}},
            "goal_kind": {"type": "string"}, "budget_tier": {"type": "string"},
            "max_depth": {"type": "integer"},
            "max_nodes": {"type": "integer"}, "max_seconds": {"type": "number"},
            "first_moves": {"type": "array", "items": {"type": "string"}}},
         "required": ["board_ref", "target", "attacker"]},
        tool_prove_life, roles=("coach", "author"))
    registry.register(
        "replay_variation", "重放一串着法: 核对每步合法性与提子数。",
        {"type": "object", "properties": {
            "board_ref": {"type": "object"},
            "moves": {"type": "array", "items": {"type": "string"}},
            "first_color": {"type": "string"}},
         "required": ["board_ref", "moves"]},
        tool_replay_variation, roles=("coach", "author"))
    registry.register(
        "get_evidence", "查素材证据台账: 返回最高证据等级与全部记录。",
        {"type": "object", "properties": {"material_id": {"type": "string"}},
         "required": ["material_id"]},
        tool_get_evidence, roles=("coach", "author"))
    registry.register(
        "submit_learning_event", "记录一次学习行为 (作答、翻页、提示请求)。",
        {"type": "object", "properties": {
            "request_id": {"type": "string"}, "activity_id": {"type": "string"},
            "kind": {"type": "string"}, "concept_ids": {"type": "array",
                                                        "items": {"type": "string"}},
            "payload": {"type": "object"}},
         "required": ["request_id"]},
        tool_submit_learning_event)
    registry.register(
        "get_course_progress", "读一次课程学习的进度: 当前课时、页码与检查结果。",
        {"type": "object", "properties": {"enrollment_id": {"type": "string"}},
         "required": ["enrollment_id"]},
        tool_get_course_progress)
    registry.register(
        "request_course_generation",
        "生成一门新课程 (默认由自主 Agent 子任务执行并返回 waiting_task; executor=legacy 才走旧流水线): "
        "给出目标与知识点, 返回课程版本与审查问题。课程库缺少合适课程时委派备课，"
        "题单不能替代课程。",
        {"type": "object", "properties": {
            "title": {"type": "string"}, "goal": {"type": "string"},
            "course_id": {"type": "string"},
            "concept_ids": {"type": "array", "items": {"type": "string"}},
            "prerequisites": {"type": "array", "items": {"type": "string"}},
            "evidence_required": {"type": "boolean"},
            "wait_seconds": {"type": "integer"},
            "executor": {"type": "string"},
            "slide_count": {"type": "integer"},
            "slide_range": {"type": "array", "items": {"type": "integer"}}}},
        tool_request_course_generation)
    def tool_get_operation_result(args, allow):
        """按 operation_id 分段取回已保存的完整工具结果 (§5.1): 长结果在上下文里
        只放摘要与引用, 需要细节时按 path / offset 分页读, 不靠截断中段丢内容。"""
        operation_id = str(args.get("operation_id") or "").strip()
        if not operation_id:
            raise CoachError("resource_missing", "get_operation_result 需要 operation_id")
        operation = store.operation(operation_id)
        if operation is None:
            raise CoachError("resource_missing", f"工具操作不存在: {operation_id}")
        result = operation.get("result")
        path = str(args.get("path") or "").strip()
        if path:
            current = result
            try:
                for part in path.split("."):
                    if not part:
                        continue
                    current = current[int(part)] if isinstance(current, list) else current[part]
                result = current
            except (KeyError, IndexError, TypeError, ValueError):
                raise CoachError("resource_missing", f"结果路径不存在: {path}")
        try:
            offset = max(0, int(args.get("offset") or 0))
            limit = int(args.get("limit") or 0)
        except (TypeError, ValueError):
            raise CoachError("resource_missing", "offset/limit 必须是整数")
        total = len(result) if isinstance(result, (list, str, dict)) else None
        if limit and isinstance(result, (list, str)):
            result = result[offset:offset + limit]
        elif offset and isinstance(result, (list, str)):
            result = result[offset:]
        return {"fact_kind": "tool_result_record", "operation_id": operation_id,
                "tool": operation.get("name"), "operation_status": operation.get("status"),
                "path": path or None, "offset": offset, "total": total,
                "result": result}

    registry.register(
        "get_operation_result",
        "按 operation_id 取回完整工具结果并按 path/offset 分页 (长结果被截断时用)。",
        {"type": "object", "properties": {
            "operation_id": {"type": "string"}, "path": {"type": "string"},
            "offset": {"type": "integer"}, "limit": {"type": "integer"}},
         "required": ["operation_id"]},
        tool_get_operation_result, roles=("coach", "author", "teacher"))
    registry.register(
        "query_knowledge_graph",
        "查围棋知识图谱 (术语/概念分离的源头可溯图谱): 操作 op=resolve_term(术语消歧, 如「倒扑」)"
        " / explain_technique(手法机制+成立/失败条件) / search_terms / get_concept / "
        "get_prerequisites(教学先修) / get_examples / search_positions / related。"
        "学习进程层: learning_path(八阶段树) / stage_competencies(某阶段能力) / "
        "next_objectives(按学生已掌握/已练习能力算下一步目标) / remediation(补先修缺口)。"
        "设置中默认关闭, 未启用时拒绝。讲概念前先 resolve_term, 不要凭字面翻译猜英文对应。",
        {"type": "object", "required": ["operation"], "properties": {
            "operation": {"type": "string", "enum": ["resolve_term", "explain_technique",
                            "search_terms", "get_concept", "get_prerequisites",
                            "get_examples", "search_positions", "related",
                            "learning_path", "stage_competencies", "next_objectives", "remediation"]},
            "term": {"type": "string"}, "query": {"type": "string"},
            "language": {"type": "string"}, "concept_id": {"type": "string"},
            "stage_id": {"type": "string"}, "path_id": {"type": "string"},
            "mastered_competency_ids": {"type": "array", "items": {"type": "string"}},
            "practiced_competency_ids": {"type": "array", "items": {"type": "string"}},
            "concept_ids": {"type": "array", "items": {"type": "string"}},
            "difficulty": {"type": "integer"}, "depth": {"type": "integer"}}},
        tool_query_knowledge_graph, roles=("coach", "author", "teacher"))
    registry.register(
        "load_teaching_skill", "读一个教学技能的完整说明 (先按名称与描述匹配, 再读正文)。",
        {"type": "object", "properties": {"name": {"type": "string"}},
         "required": ["name"]},
        tool_load_teaching_skill, roles=("coach", "author"))

    # 原有教练工具 (棋谱与习题) 原样接入: 参数 schema 复用 CoachAgent.TOOLS 的真实声明,
    # 不再以空 properties 充数 (§5.1)。
    if agent is not None:
        from .coach_agent import TOOLS as _AGENT_TOOLS
        declared = {item["function"]["name"]: item["function"]
                    for item in _AGENT_TOOLS}
        for name in ("list_records", "get_review", "get_stats", "get_attempts",
                     "get_training_stats", "write_note"):
            spec = declared.get(name) or {}
            registry.register(
                name, spec.get("description") or ("既有教练工具: " + name),
                spec.get("parameters") or {"type": "object", "properties": {}},
                _wrap_agent(agent, name, scope), roles=("coach", "teacher"))
    # 任务工作区与作者工具 (§5/§6): 与既有工具同注册表, 按角色由 schemas 过滤。
    from .authoring_tools import build_authoring_tools
    build_authoring_tools(registry, store, courses, api_getter=lambda: api,
                          records=records, learner_id=learner_id)
    # §2.3: 注册期就报告未分配列的新工具, 未列出的工具运行时默认拒绝。
    from .agent_permissions import assert_complete
    assert_complete(registry.registered_names())
    return registry


def _wrap_agent(agent, name, scope):
    def handler(args, allow):
        return agent.call_tool(name, args, scope)
    return handler


def tool_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)
