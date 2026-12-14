"""死活题库审计与冻结抽样 (方案 §8.2)。

只读 .llmboard/golaxy-workbook 原文件, 不改写题库:
- 按专题关键词筛候选 (死活/做活/杀棋/眼/双活/劫);
- 重放每题 solution_sgf 的全部记录分支 (Board 合法性), 统计深度/正错分支;
- 按证据能力分层 R1/R2/R3 (保守, 见 classify);
- 对 R3 按对称+换色签名分组去重, 固定种子抽样冻结开发/保留集,
  每组不跨集合 (防同题旋转/镜像/换色泄漏);
- 输出 tests/fixtures/life/bank-selection-v1.json。

"命中参考首着" 与 "完整死活证明" 在这里严格分开: 本审计只产生
题面与分层清单, 不运行求解器, 不产生任何死活金标准结论。
"""

import hashlib
import json
import os
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BANK = ROOT / ".llmboard" / "golaxy-workbook"
OUT = ROOT / "tests" / "fixtures" / "life" / "bank-selection-v1.json"
SEED = 20261211
# 与方案 §8.2.1 盘点同口径: 按专题 (topic) 字段关键词筛选候选。
KEYWORDS = ("死活", "做活", "杀棋", "眼", "双活", "劫")


def replay_solution(solution_sgf):
    """重放解答树全部分支。返回 {paths, legal_paths, illegal_paths,
    max_depth, correct_leaves, wrong_leaves, mainline_captures}。"""
    from llmboard import sgf
    from llmboard.game import BLACK, Board, Game, WHITE, sgf_to_vertex

    trees = sgf.parse(solution_sgf or "")
    if not trees:
        return {"paths": 0, "legal_paths": 0, "illegal_paths": 0,
                "max_depth": 0, "correct_leaves": 0, "wrong_leaves": 0,
                "mainline_captures": 0, "parse_error": True}
    root = trees[0]
    size = int((root.get("SZ") or "19").split(":")[0] or 19)
    board0 = Board(size)
    # 根节点 setup (与 Game._apply_setup 同口径)
    game = Game.__new__(Game)
    game.size = size
    game._apply_setup(board0, root)
    stats = {"paths": 0, "legal_paths": 0, "illegal_paths": 0,
             "max_depth": 0, "correct_leaves": 0, "wrong_leaves": 0,
             "mainline_captures": 0, "parse_error": False}

    def walk(node, board, depth, captures, marks):
        if not node.children:
            stats["paths"] += 1
            stats["legal_paths"] += 1
            stats["max_depth"] = max(stats["max_depth"], depth)
            if "TE" in marks:
                stats["correct_leaves"] += 1
            if "BM" in marks:
                stats["wrong_leaves"] += 1
            return
        for child in node.children:
            color = None
            vertex = None
            if "B" in child.props:
                color, vertex = BLACK, sgf_to_vertex(child.get("B") or "", size)
            elif "W" in child.props:
                color, vertex = WHITE, sgf_to_vertex(child.get("W") or "", size)
            work = board.clone()
            ok = True
            gained = 0
            if color is not None:
                if vertex is None:
                    work.ko = None
                else:
                    try:
                        gained = len(work.play(color, vertex[0], vertex[1]))
                    except ValueError:
                        ok = False
            if not ok:
                # 非法分支: 整条路径计一次非法, 不再深入 (与采集口径一致:
                # 记录中的非法手尽力回放会掩盖问题, 这里如实计数)
                stats["paths"] += 1
                stats["illegal_paths"] += 1
                stats["max_depth"] = max(stats["max_depth"], depth + 1)
                continue
            play = board  # placeholder (avoid lint noise)
            new_marks = marks | ({p for p in ("TE", "BM") if p in child.props})
            walk(child, work, depth + (1 if color is not None else 0),
                 captures + gained, new_marks)

    walk(root, board0, 0, 0, frozenset())
    # 主线提子数 (第一子路径)
    node = root
    board = board0.clone()
    caps = 0
    while node.children:
        node = node.children[0]
        if "B" in node.props:
            color, vertex = BLACK, sgf_to_vertex(node.get("B") or "", size)
        elif "W" in node.props:
            color, vertex = WHITE, sgf_to_vertex(node.get("W") or "", size)
        else:
            continue
        if vertex is None:
            board.ko = None
            continue
        try:
            caps += len(board.play(color, vertex[0], vertex[1]))
        except ValueError:
            break
    stats["mainline_captures"] = caps
    return stats


def classify(task, special, replay, answers):
    """保守分层 (§8.2.2): 多手/有绿点/采集没报错都不自动升 R3。"""
    if replay.get("parse_error"):
        return "excluded", "solution_sgf_unparseable"
    legal_all = replay["paths"] > 0 and replay["illegal_paths"] == 0
    height = replay["max_depth"]
    explicit = task in ("kill", "life")
    if not legal_all:
        return "excluded", "recorded_branch_illegal"
    if height <= 1 and not (height == 1 and replay["mainline_captures"] > 0):
        return "R1", "short_answer_only"
    if explicit and not special and height >= 2 and replay["correct_leaves"] >= 1:
        return "R3", "explicit_goal_full_legal_tree"
    if explicit and not special and height == 1 and replay["mainline_captures"] > 0:
        return "R3", "explicit_goal_immediate_capture"
    return "R2", "partial_tree_or_subtask"


def task_of(question, topic):
    text = f"{question or ''} {topic or ''}"
    special = None
    if "双活" in text:
        special = "seki"
    elif "劫" in text:
        special = "ko"
    if "杀白" in text or "杀黑" in text or "杀棋" in text:
        return "kill", special
    if "做活" in text:
        return "life", special
    return "subtask", special


def position_signature(sgf_text):
    """对称+换色规范签名: 全盘旋转/镜像/换色版本得到同一签名 (分一组)。"""
    from llmboard.game import Game
    game = Game.from_sgf(sgf_text)
    game.goto_end()
    board, meta = game.replay()
    size = board.size
    grid = [row[:] for row in board.grid]
    turn = "b" if meta.get("turn") == 1 else "w"

    def variants(g, t):
        outs = []
        cur = [row[:] for row in g]
        for _ in range(4):
            outs.append(([row[:] for row in cur], t))
            outs.append(([row[::-1] for row in cur], t))
            cur = [list(row) for row in zip(*cur[::-1])]
        swapped = [[(0 if v == 0 else (2 if v == 1 else 1)) for v in row] for row in g]
        outs += variants_no_recurse(swapped, "w" if t == "b" else "b")
        return outs

    def variants_no_recurse(g, t):
        outs = []
        cur = [row[:] for row in g]
        for _ in range(4):
            outs.append(([row[:] for row in cur], t))
            outs.append(([row[::-1] for row in cur], t))
            cur = [list(row) for row in zip(*cur[::-1])]
        return outs

    keys = []
    for g, t in variants(grid, turn):
        flat = "".join(str(v) for row in g for v in row)
        keys.append(f"{size}:{t}:{flat}")
    return hashlib.sha256(min(keys).encode("utf-8")).hexdigest()[:16]


def main():
    sys.path.insert(0, str(ROOT))
    plan_path = BANK / "plan.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8")) if plan_path.is_file() else {}
    all_files = sorted(BANK.glob("problems/*/*/*.json"))
    candidates = []
    total_files = len(all_files)
    topic_counts = {}
    for path in all_files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        text = data.get("topic") or ""
        if not any(word in text for word in KEYWORDS):
            continue
        file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        replay = replay_solution(data.get("solution_sgf") or "")
        task, special = task_of(data.get("question") or "", data.get("topic") or "")
        tier, reason = classify(task, special, replay, data.get("answers") or [])
        topic_counts[data.get("topic") or ""] = topic_counts.get(data.get("topic") or "", 0) + 1
        rel = str(path.relative_to(ROOT)).replace("\\", "/")
        entry = {
            "id": data.get("id") or path.stem,
            "file": rel,
            "file_sha256": file_hash,
            "topic": data.get("topic") or "",
            "question": data.get("question") or "",
            "difficulty": data.get("difficulty") or "",
            "rank": path.parent.parent.name,
            "task": task,
            "special": special,
            "tier": tier,
            "tier_reason": reason,
            "answers_count": len(data.get("answers") or []),
            "replay": {k: replay[k] for k in
                       ("paths", "legal_paths", "illegal_paths", "max_depth",
                        "correct_leaves", "wrong_leaves", "mainline_captures")},
            "disposition": "excluded",
            "group_id": None,
            "split": None,
        }
        if tier in ("R3", "R2", "R1"):
            try:
                entry["group_id"] = position_signature(data.get("sgf") or "")
            except Exception:
                entry["group_id"] = None
                if tier == "R3":
                    entry["tier"] = "R2"
                    entry["tier_reason"] = "sgf_unparseable_for_signature"
        candidates.append(entry)

    # R3 分组去重 + 固定种子抽样 (§8.2.3)
    groups = {}
    for entry in candidates:
        if entry["tier"] == "R3" and entry["group_id"]:
            groups.setdefault(entry["group_id"], []).append(entry)
    representatives = []
    for gid, items in sorted(groups.items()):
        items.sort(key=lambda e: e["id"])
        representatives.append(items[0])
        for extra in items[1:]:
            extra["disposition"] = "excluded_duplicate_of_group"
    representatives.sort(key=lambda e: (e["task"], e["rank"], e["id"]))
    rng = random.Random(SEED)
    # 任务分层平衡: 杀棋/做活各半 (一侧不足时另一侧补足), 组内种子洗牌
    by_task = {}
    for entry in representatives:
        by_task.setdefault(entry["task"], []).append(entry)
    for items in by_task.values():
        rng.shuffle(items)
    target_total = min(100, len(representatives))
    half = target_total // 2
    selected = []
    for task in ("kill", "life"):
        quota = half if task == "kill" else target_total - half
        selected.extend(by_task.get(task, [])[:quota])
    if len(selected) < target_total:  # 某侧不足时从另一侧补
        rest = [e for e in representatives if e not in selected]
        rng.shuffle(rest)
        selected.extend(rest[:target_total - len(selected)])
    rng.shuffle(selected)
    dev_count = (target_total * 60 + 99) // 100 if target_total else 0
    dev_ids = set()
    for idx, entry in enumerate(selected):
        entry["split"] = "dev" if idx < dev_count else "holdout"
        entry["disposition"] = "selected"
        entry["smoke20"] = idx < min(20, dev_count)
        if entry["split"] == "dev":
            dev_ids.add(entry["id"])
    selected_ids = {e["id"] for e in selected}
    for entry in candidates:
        if entry["tier"] == "R3" and entry["id"] not in selected_ids \
                and entry["disposition"] == "excluded":
            entry["disposition"] = "excluded_not_sampled"

    summary = {
        "total_problem_files": total_files,
        "plan_ranks": len(plan.get("ranks") or {}),
        "candidates": len(candidates),
        "by_task": {t: sum(1 for e in candidates if e["task"] == t)
                    for t in ("kill", "life", "subtask")},
        "by_tier": {t: sum(1 for e in candidates if e["tier"] == t)
                    for t in ("R3", "R2", "R1", "excluded")},
        "r3_groups": len(groups),
        "selected_total": len(selected),
        "dev": sum(1 for e in selected if e["split"] == "dev"),
        "holdout": sum(1 for e in selected if e["split"] == "holdout"),
        "selected_by_task": {t: sum(1 for e in selected if e["task"] == t)
                             for t in ("kill", "life")},
        "shortfall": (None if len(selected) >= 100 else
                      f"R3 去重后仅 {len(representatives)} 组, 不足 100: "
                      "按实际合格数据冻结, 不降低 R3 条件凑数 (§8.2.3)"),
    }
    payload = {
        "schema": "llmboard.life-bank-selection.v1",
        "generated_by": "audit_life_bank.py",
        "seed": SEED,
        "source": {
            "workbook": ".llmboard/golaxy-workbook",
            "plan_file": ".llmboard/golaxy-workbook/plan.json",
            "summary": summary,
        },
        "tier_rules": ("R3: 明确杀白/做活目标 + 非劫非双活 + solution_sgf 全分支"
                       "重放合法 + (高度>=2 且有正解叶, 或一手净提); "
                       "R1: 仅短答案; R2: 部分树/子目标; 其余排除并记原因"),
        "candidates": candidates,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True),
                   encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    print("written:", OUT)


if __name__ == "__main__":
    main()
