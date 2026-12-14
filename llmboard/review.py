"""整盘复盘: 逐手评级与汇总指标。

评级口径:
- Perfect: 命中一选 (落子前候选中胜率最高的那个)。命中一选不再要求神经网络权重,
  因为 AI 自己也不确定时说明这一手难度大。
- Great:   胜率波动 < 2% 且排名前三 且 目差波动 < 1.5。
- Good:    胜率波动 < 3% 且 目差波动 < 3。
- Bad:     其余。

落子不在前十选时, 用"落子后局面的胜率/目差"作为该手成绩, 再与落子前的候选
一起按胜率重新排序, 避免 AI 盲点把好手判成坏手。

引擎侧统一以黑方视角报告 (reportAnalysisWinratesAs=BLACK), 本模块按行棋方换算。
"""

from .katago import query_from_game

__all__ = ["DEFAULT_THRESHOLDS", "GRADES", "analyze_game", "normalize_thresholds", "review"]

GRADES = ("perfect", "great", "good", "bad")

DEFAULT_THRESHOLDS = {
    "top_k": 10,          # 前十选以内算"AI 考虑过"
    "great_winrate": 0.02,
    "great_rank": 3,
    "great_score": 1.5,
    "good_winrate": 0.03,
    "good_score": 3.0,
}

_INT_KEYS = ("top_k", "great_rank")


def normalize_thresholds(values=None):
    merged = dict(DEFAULT_THRESHOLDS)
    for key, value in (values or {}).items():
        if key not in DEFAULT_THRESHOLDS:
            raise ValueError(f"未知的评级参数: {key}")
        merged[key] = int(value) if key in _INT_KEYS else float(value)
    if merged["top_k"] < 1 or merged["great_rank"] < 1:
        raise ValueError("评级参数必须为正数")
    return merged


def _mover_winrate(value, color):
    if value is None:
        return None
    return value if color == "b" else 1 - value


def _mover_lead(value, color):
    if value is None:
        return None
    return value if color == "b" else -value


PV_MAX_STEPS = 12          # 每条变化图保留的手数
TOP_CANDIDATES = 5         # 每手存下的候选数


def _candidates(turn, color):
    rows = []
    for item in turn.get("moves") or []:
        winrate = _mover_winrate(item.get("winrate"), color)
        if winrate is None:
            continue
        rows.append({
            "move": (item.get("move") or "").upper(),
            "winrate": winrate,
            "score_lead": _mover_lead(item.get("score_lead"), color),
            "prior": item.get("prior"),
            "order": item.get("order"),
            "visits": item.get("visits"),
            # 变化图: KataGo 给出的后续着法序列, 供点开候选时在棋盘上演示。
            "pv": [str(step) for step in (item.get("pv") or [])][:PV_MAX_STEPS],
        })
    rows.sort(key=lambda row: (-row["winrate"], row["order"] if row["order"] is not None else 999))
    return rows


def _grade(rank, winrate_drop, score_drop, limits):
    if rank == 1:
        return "perfect"
    if (winrate_drop < limits["great_winrate"] and rank <= limits["great_rank"]
            and score_drop < limits["great_score"]):
        return "great"
    if winrate_drop < limits["good_winrate"] and score_drop < limits["good_score"]:
        return "good"
    return "bad"


def review(path_moves, turns, thresholds=None):
    """逐手评级。

    path_moves: game.state_dict()["path"] 的条目 (n / color / coord)。
    turns:      {局面序号: {"root": {...}, "moves": [...]}}，黑方视角。
    """
    limits = normalize_thresholds(thresholds)
    rows = []
    for index, move in enumerate(path_moves):
        color = move.get("color")
        coord = (move.get("coord") or "").upper()
        row = {
            "n": move.get("n"), "color": color, "coord": coord,
            "grade": None, "rank": None, "source": None, "in_candidates": False,
            "prior": None, "candidates": 0,
            "winrate": None, "score_lead": None,
            "best_move": None, "best_winrate": None, "best_score_lead": None,
            "winrate_drop": None, "score_drop": None,
        }
        rows.append(row)
        before = turns.get(index)
        if not before:
            continue
        candidates = _candidates(before, color)
        row["candidates"] = len(candidates)
        if not candidates:
            continue
        found = next((item for item in candidates if item["move"] == coord), None)
        if found is not None and candidates.index(found) < limits["top_k"]:
            chosen = found
            ranked = candidates
            row.update(source="candidate", in_candidates=True, prior=found["prior"])
        else:
            after = turns.get(index + 1)
            root = (after or {}).get("root") or {}
            winrate = _mover_winrate(root.get("winrate"), color)
            if winrate is None:
                continue
            chosen = {"move": coord or "PASS", "winrate": winrate,
                      "score_lead": _mover_lead(root.get("score_lead"), color),
                      "prior": found["prior"] if found else None, "order": None,
                      "visits": root.get("visits")}
            ranked = sorted(candidates + [chosen],
                            key=lambda item: (-item["winrate"],
                                              item["order"] if item["order"] is not None else 999))
            row.update(source="post", in_candidates=found is not None,
                       prior=found["prior"] if found else None)
        best = ranked[0]
        rank = ranked.index(chosen) + 1
        winrate_drop = max(0.0, best["winrate"] - chosen["winrate"])
        score_drop = max(0.0, (best["score_lead"] or 0.0) - (chosen["score_lead"] or 0.0))
        row.update(
            rank=rank, winrate=chosen["winrate"], score_lead=chosen["score_lead"],
            best_move=best["move"], best_winrate=best["winrate"],
            best_score_lead=best["score_lead"],
            winrate_drop=winrate_drop, score_drop=score_drop,
            grade=_grade(rank, winrate_drop, score_drop, limits),
            # 该局面(落这一手之前)的候选与变化图, 详情页直接拿来展示。
            top=[{key: item.get(key) for key in ("move", "winrate", "score_lead", "prior", "pv")}
                 for item in ranked[:TOP_CANDIDATES]],
        )
    return {
        "thresholds": limits,
        "moves": rows,
        "curve": [{"turn": number,
                   "black_winrate": (turns[number].get("root") or {}).get("winrate"),
                   "black_score_lead": (turns[number].get("root") or {}).get("score_lead")}
                  for number in sorted(turns)],
        "sides": {"b": _side(rows, "b"), "w": _side(rows, "w")},
        "summary": {"moves": len(rows), "analyzed": sum(1 for row in rows if row["grade"]),
                    "missing": [row["n"] for row in rows if not row["grade"]]},
    }


def _side(rows, color):
    mine = [row for row in rows if row["color"] == color and row["grade"]]
    counts = {grade: sum(1 for row in mine if row["grade"] == grade) for grade in GRADES}
    if not mine:
        return {"moves": 0, **counts, "top1_rate": None, "top3_rate": None,
                "avg_score_drop": None, "avg_winrate_drop": None}
    total = len(mine)
    return {
        "moves": total, **counts,
        "top1_rate": counts["perfect"] / total,
        "top3_rate": sum(1 for row in mine if row["rank"] and row["rank"] <= 3) / total,
        "avg_score_drop": sum(row["score_drop"] for row in mine) / total,
        "avg_winrate_drop": sum(row["winrate_drop"] for row in mine) / total,
    }


def analyze_game(game, engine, visits=400, chunk=20, thresholds=None, progress=None):
    """整盘复盘: 批量分析每个局面后评级。game 需已 goto_end()。"""
    state = game.state_dict()
    path = state["path"]
    query = query_from_game(game, visits=visits)
    query.pop("visits", None)
    query.pop("timeout", None)
    turns = list(range(len(path) + 1))
    response = engine.analyze_turns(
        query["moves"], turns, initial_stones=query.get("initial_stones"),
        size=query["size"], komi=query["komi"], rules=query["rules"], turn=query.get("turn"),
        visits=visits, chunk=chunk, progress=progress)
    if not response.get("ok"):
        return {"ok": False, "error": response.get("error")}
    result = review(path, response["turns"], thresholds)
    result.update(ok=True, engine=engine.model_name, visits=response.get("requested_visits"),
                  elapsed=response.get("elapsed"), partial=response.get("partial"),
                  size=state["size"], move_number=state["move_number"])
    return result
