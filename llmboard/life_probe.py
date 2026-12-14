"""小棋盘 KataGo 形势交叉核验探针 (思路: 题面裁剪到小棋盘 + 引擎评估)。

定位 (方案 §7): 这是 engine_reviewed 级别的交叉核验, 不是证明 ——
ownership/形势分再干净也不能授予 proven, 更不能替代证书。它的价值是:
1. 语义未固定时快速发现"哪种读法与标签一致" (如行棋方、裁剪边界);
2. 给搜索器提供独立对照: 若探针与搜索结论冲突, 优先怀疑题面语义
   或候选生成是否漏了关键着法 (A/B 的 N19 教训)。

方法: 把题面按原盘边角对齐裁剪到 s×s 小棋盘 (保留真实盘边两条,
另两条为裁剪边界), 以 initialStones 摆子, KataGo analysis 带
ownership; 指标是目标白子各点 ownership (黑视角正值) 的均值:
< -0.5 记 white_alive_like, > 0 记 white_dead_like, 其间 borderline。
阈值是经验启发, 不是定理; 访问数低时结论不稳定, 调用方须记录 visits。
"""

from pathlib import Path

from .game import parse_coord, vertex_to_human
from .katago import KataGoEngine, load_config

__all__ = ["small_board_probe", "engine_available", "PROJECT_ROOT",
           "probe_position", "crop_window"]

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def engine_available(root=None):
    cfg = load_config(root or PROJECT_ROOT)
    return bool(cfg.get("enabled"))


def crop_initial_stones(white_coords, black_coords, size):
    """19 路坐标裁剪到保留右上真实盘边的 s×s: x 偏移 19-s, y 不变。"""
    offset = 19 - size

    def conv(coords, color):
        out = []
        for coord in coords:
            x, y = parse_coord(coord, 19)
            if x < offset or y >= size:
                continue
            out.append([color, vertex_to_human((x - offset, y), size)])
        return out

    return conv(white_coords, "W") + conv(black_coords, "B")


def target_ownership_mean(ownership, white_coords, size):
    offset = 19 - size
    values = []
    for coord in white_coords:
        x, y = parse_coord(coord, 19)
        if x < offset or y >= size:
            continue
        values.append(ownership[y * size + (x - offset)])
    if not values:
        return None, []
    return sum(values) / len(values), values


def crop_window(board_size, stone_points, margin=3, size=None):
    """围绕棋形 bbox 的方盘窗口 (x0, y0, side)。

    side = max(bbox 宽高) + 2*margin, 夹在 [7, board_size]; 窗口尽量让
    bbox 居中附近且不越盘界 (靠边角时与真实盘边对齐)。边距 3 线是实测
    甜区 (留少墙死逃路判反、留多首选着飘走), 见 pair-ab.json 扫测记录。
    """
    points = [tuple(p) for p in stone_points]
    if not points:
        side = size or min(board_size, 13)
        return 0, 0, side
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    side = size or (max(max(xs) - min(xs), max(ys) - min(ys)) + 1 + 2 * margin)
    side = max(1, min(board_size, side))
    if side < 7 and board_size >= 7:
        side = 7
    x0 = min(max(min(xs) - margin, 0), board_size - side)
    y0 = min(max(min(ys) - margin, 0), board_size - side)
    return x0, y0, side


def probe_position(board, target_points, margin=3, turn="b", visits=800,
                   komi=7.5, root=None, engine=None, size=None):
    """任意盘面位置的小棋盘交叉核验 (泛化版)。

    board: game.Board; target_points: 目标棋子坐标元组列表 (其 ownership
    均值决定 criterion)。裁剪窗口见 crop_window; 窗口内全部棋子摆到
    小棋盘上分析。返回值同 small_board_probe, 另含 window。
    """
    own_engine = engine is None
    eng = engine or KataGoEngine(root or PROJECT_ROOT)
    try:
        stone_points = [(x, y) for y in range(board.size) for x in range(board.size)
                        if board.grid[y][x] != 0]
        x0, y0, side = crop_window(board.size, stone_points, margin=margin,
                                   size=size)
        initial = []
        for x, y in stone_points:
            if x0 <= x < x0 + side and y0 <= y < y0 + side:
                color = "B" if board.grid[y][x] == 1 else "W"
                initial.append([color, vertex_to_human((x - x0, y - y0), side)])
        result = eng.analyze([], initial_stones=initial, size=side, komi=komi,
                             rules="chinese", turn=turn, visits=visits,
                             ownership=True)
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error"), "size": side,
                    "turn": turn, "window": (x0, y0, side)}
        ownership = result.get("ownership") or []
        values = []
        for x, y in target_points:
            if x0 <= x < x0 + side and y0 <= y < y0 + side:
                values.append(ownership[(y - y0) * side + (x - x0)])
        mean = sum(values) / len(values) if values else None
        if mean is None:
            criterion = "borderline"
        elif mean < -0.5:
            criterion = "white_alive_like"
        elif mean > 0:
            criterion = "white_dead_like"
        else:
            criterion = "borderline"
        return {
            "ok": True,
            "size": side,
            "window": (x0, y0, side),
            "turn": turn,
            "requested_visits": visits,
            "visits": result.get("visits"),
            "engine": result.get("engine"),
            "root": result.get("root"),
            "target_ownership_mean": mean,
            "target_ownerships": values,
            "criterion": criterion,
            "top_moves": [(m.get("move"), m.get("score_lead"))
                          for m in (result.get("moves") or [])[:5]],
            "level": "engine_reviewed",
        }
    finally:
        if own_engine:
            eng.close()


def small_board_probe(white_coords, black_coords, size=13, turn="b",
                      visits=800, komi=7.5, root=None, engine=None):
    """对裁剪后的小棋盘做一次 KataGo ownership 分析。

    返回 {ok, size, turn, target_ownership_mean, criterion, root,
    top_moves, visits(实际), requested_visits, engine}。
    criterion: white_alive_like / white_dead_like / borderline (启发阈值)。
    """
    own_engine = engine is None
    eng = engine or KataGoEngine(root or PROJECT_ROOT)
    try:
        initial = crop_initial_stones(white_coords, black_coords, size)
        result = eng.analyze([], initial_stones=initial, size=size, komi=komi,
                             rules="chinese", turn=turn, visits=visits,
                             ownership=True)
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error"), "size": size,
                    "turn": turn}
        mean, values = target_ownership_mean(result.get("ownership") or [],
                                             white_coords, size)
        if mean is None:
            criterion = "borderline"
        elif mean < -0.5:
            criterion = "white_alive_like"
        elif mean > 0:
            criterion = "white_dead_like"
        else:
            criterion = "borderline"
        return {
            "ok": True,
            "size": size,
            "turn": turn,
            "requested_visits": visits,
            "visits": result.get("visits"),
            "engine": result.get("engine"),
            "root": result.get("root"),
            "target_ownership_mean": mean,
            "target_ownerships": values,
            "criterion": criterion,
            "top_moves": [(m.get("move"), m.get("score_lead"))
                          for m in (result.get("moves") or [])[:5]],
            "level": "engine_reviewed",
        }
    finally:
        if own_engine:
            eng.close()
