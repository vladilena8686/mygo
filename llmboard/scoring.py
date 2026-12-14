"""终局点目: 标记死子后按规则计算双方地盘、子数与结果。

纯计算模块, 不依赖引擎。死子既可由 KataGo ownership 推断, 也可由棋手在
点目面板上手工点选; 后者始终以手工结果为准。
"""

from .game import BLACK, EMPTY, WHITE, vertex_to_human

__all__ = ["count", "dead_from_ownership", "is_territory_rules", "normalize_dead",
           "ownership_uncertain"]

# 归属概率落在 ±这个值之内算「未定」: 0.6 表示黑方概率在 20%~80% 之间。
CONTEST_OWNERSHIP = 0.6

_TERRITORY_KEYS = ("japan", "日本", "korea", "韩国", "territory")


def is_territory_rules(rules):
    """日本/韩国规则按空计目, 其余 (中国 / AGA / 新西兰 / Tromp-Taylor / 未声明) 按子空皆地。"""
    text = (rules or "").lower()
    return any(key in text for key in _TERRITORY_KEYS)


def normalize_dead(board, dead):
    """把请求里的死子坐标 (人类坐标或 SGF 坐标) 收敛为盘面上的 (x, y) 列表。"""
    from .game import parse_coord

    size = len(board)
    points = set()
    for item in dead or []:
        vertex = parse_coord(item, size)
        if vertex is None:
            raise ValueError(f"死子坐标无效: {item!r}")
        if board[vertex[1]][vertex[0]] == EMPTY:
            raise ValueError(f"{vertex_to_human(vertex, size)} 没有棋子")
        points.add(vertex)
    return sorted(points)


def dead_from_ownership(board, ownership, threshold=0.25):
    """KataGo 判为对方所有的棋子视为死子; 归属不明 (|ownership| 偏小) 的按活子处理。

    返回人类坐标串, 与 count(dead=...) 的入参约定一致。
    """
    size = len(board)
    if len(ownership) != size * size:
        return []
    dead = []
    for y, row in enumerate(board):
        for x, color in enumerate(row):
            if color == EMPTY:
                continue
            value = ownership[y * size + x]
            if (color == BLACK and value <= -threshold) or (color == WHITE and value >= threshold):
                dead.append((x, y))
    return [vertex_to_human(point, size) for point in sorted(dead)]


def ownership_uncertain(board, ownership, threshold=CONTEST_OWNERSHIP):
    """找出归属未定的点, 返回 (空点, 棋子点)。

    KataGo 的 ownership 是黑方视角的概率 (正=黑, 负=白)。空点落在中间带说明
    这块地还没定; 棋子落在中间带说明死活没定。两者都意味着「现在结束会算错」。
    """
    size = len(board)
    if len(ownership) != size * size:
        return [], []
    empty_points, stone_points = [], []
    for y, row in enumerate(board):
        for x, color in enumerate(row):
            if abs(ownership[y * size + x]) >= threshold:
                continue
            (stone_points if color != EMPTY else empty_points).append((x, y))
    return empty_points, stone_points


def _regions(grid, size):
    """把空点按连通块切开, 返回 [(points, 接触到的棋子颜色集合)]。"""
    seen = [[False] * size for _ in range(size)]
    regions = []
    for y in range(size):
        for x in range(size):
            if grid[y][x] != EMPTY or seen[y][x]:
                continue
            stack = [(x, y)]
            seen[y][x] = True
            points = []
            borders = set()
            while stack:
                cx, cy = stack.pop()
                points.append((cx, cy))
                for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                    if not (0 <= nx < size and 0 <= ny < size):
                        continue
                    value = grid[ny][nx]
                    if value == EMPTY:
                        if not seen[ny][nx]:
                            seen[ny][nx] = True
                            stack.append((nx, ny))
                    else:
                        borders.add(value)
            regions.append((points, borders))
    return regions


def count(board, komi=7.5, rules="", dead=(), captures=None):
    """数子/点目。board 为 grid[y][x] (0 空 / 1 黑 / 2 白)。

    captures 形如 {"black": n, "white": n}, 仅日本规则计目时用于加提子。
    返回双方子数、地盘、提子、总分与 SGF 结果串 (如 B+3.5 / 0)。
    """
    size = len(board)
    grid = [row[:] for row in board]
    dead_points = normalize_dead(board, dead)
    for x, y in dead_points:
        grid[y][x] = EMPTY
    territory = {BLACK: 0, WHITE: 0}
    owner = [[EMPTY] * size for _ in range(size)]
    dame = 0
    for points, borders in _regions(grid, size):
        side = BLACK if borders == {BLACK} else WHITE if borders == {WHITE} else None
        if side is None:
            dame += len(points)
            continue
        territory[side] += len(points)
        for x, y in points:
            owner[y][x] = side
    stones = {BLACK: 0, WHITE: 0}
    for row in grid:
        for value in row:
            if value in stones:
                stones[value] += 1
    captured = {BLACK: 0, WHITE: 0}
    for x, y in dead_points:
        captured[BLACK if board[y][x] == WHITE else WHITE] += 1
    if is_territory_rules(rules):
        prisoners = {BLACK: captured[BLACK] + int((captures or {}).get("black", 0)),
                     WHITE: captured[WHITE] + int((captures or {}).get("white", 0))}
        total = {BLACK: territory[BLACK] + prisoners[BLACK],
                 WHITE: territory[WHITE] + prisoners[WHITE]}
    else:
        prisoners = captured
        total = {BLACK: territory[BLACK] + stones[BLACK],
                 WHITE: territory[WHITE] + stones[WHITE]}
    margin = total[BLACK] - total[WHITE] - float(komi)
    result = "0" if abs(margin) < 1e-9 else ("B+" if margin > 0 else "W+") + f"{abs(margin):g}"
    return {
        "rules": "territory" if is_territory_rules(rules) else "area",
        "komi": float(komi),
        "black": {"stones": stones[BLACK], "territory": territory[BLACK],
                  "prisoners": prisoners[BLACK], "total": total[BLACK]},
        "white": {"stones": stones[WHITE], "territory": territory[WHITE],
                  "prisoners": prisoners[WHITE], "total": total[WHITE]},
        "dame": dame,
        "score": margin,
        "result": result,
        "dead": [vertex_to_human(point, size) for point in dead_points],
        "owner": owner,
    }
