"""死活求解的规则状态层 (方案 §4)。

职责只有一个: 在声明的局部游戏里做合法着法生成与局面推进。
- 复用 game.Board 的落子/提子/简单劫/自杀判定, 不重写对弈规则;
- 在 Board 之上叠加行棋方、pass 计数、超级劫历史、目标身份追踪;
- Benson pass-alive 严格终点 (方案 §5.1), 不用眼形启发式冒充定理。

本模块不知道搜索, 也不知道证明 —— 它只回答"这一步在声明规则下
是否合法、走完是什么局面"。搜索在 life_search, 独立核验在 life_proof,
两者共用这里的规则定义 (规则是题目的一部分, 不是结论)。
"""

import hashlib

from .game import BLACK, EMPTY, WHITE, Board

__all__ = [
    "BensonResult", "benson_chains", "pass_alive_points",
    "RulesState", "state_key", "board_hash", "board_bytes", "legal_moves",
    "apply_move",
    "relevant_candidate_points", "compute_region", "chains_of", "chain_at",
    "empty_regions", "grid_rows", "board_from_rows",
]

KO_RULES = ("simple", "positional", "situational")


def other_color(color):
    return WHITE if color == BLACK else BLACK


def color_letter(color):
    return "b" if color == BLACK else "w"


def letter_color(letter):
    return BLACK if str(letter).strip().lower() == "b" else WHITE


# --------------------------------------------------------------- 棋盘小工具 ---

def grid_rows(board):
    return ["".join(".XO"[v] for v in row) for row in board.grid]


def board_from_rows(rows):
    size = len(rows)
    board = Board(size)
    for y, row in enumerate(rows):
        for x, ch in enumerate(row[:size]):
            if ch == "X":
                board.place(BLACK, x, y)
            elif ch == "O":
                board.place(WHITE, x, y)
    return board


def board_hash(board, ko=None):
    payload = "\n".join(grid_rows(board)) + "|ko=" + (str(ko) if ko is not None else "")
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def board_bytes(board):
    """快速棋盘键基元 (逐行 bytes 拼接, C 实现逐行拷贝)。"""
    return b"".join(bytes(row) for row in board.grid)


def _flood(board, x, y, accept):
    """从 (x,y) 沿 accept(value) 为真的点洪泛 (内联邻居, 避生成器开销);
    起点默认纳入, 调用方保证起点满足谓词。"""
    grid = board.grid
    size = board.size
    points = {(x, y)}
    stack = [(x, y)]
    while stack:
        px, py = stack.pop()
        if px > 0:
            qx, qy = px - 1, py
            if (qx, qy) not in points and accept(grid[qy][qx]):
                points.add((qx, qy))
                stack.append((qx, qy))
        if px + 1 < size:
            qx, qy = px + 1, py
            if (qx, qy) not in points and accept(grid[qy][qx]):
                points.add((qx, qy))
                stack.append((qx, qy))
        if py > 0:
            qx, qy = px, py - 1
            if (qx, qy) not in points and accept(grid[qy][qx]):
                points.add((qx, qy))
                stack.append((qx, qy))
        if py + 1 < size:
            qx, qy = px, py + 1
            if (qx, qy) not in points and accept(grid[qy][qx]):
                points.add((qx, qy))
                stack.append((qx, qy))
    return points


def chains_of(board, color=None):
    """全盘同色连通块列表 [(color, frozenset(points)), ...]。"""
    seen = set()
    out = []
    grid = board.grid
    size = board.size
    for y in range(size):
        for x in range(size):
            value = grid[y][x]
            if value == EMPTY or (x, y) in seen or (color is not None and value != color):
                continue
            stones = _flood(board, x, y, lambda v, c=value: v == c)
            seen |= stones
            out.append((value, frozenset(stones)))
    return out


def chain_at(board, point):
    x, y = point
    value = board.grid[y][x]
    if value == EMPTY:
        return frozenset()
    return frozenset(_flood(board, x, y, lambda v, c=value: v == c))


def empty_regions(board):
    """连通空点区域列表 [frozenset(points), ...] (全盘)。"""
    seen = set()
    out = []
    grid = board.grid
    size = board.size
    for y in range(size):
        for x in range(size):
            if grid[y][x] != EMPTY or (x, y) in seen:
                continue
            region = _flood(board, x, y, lambda v: v == EMPTY)
            seen |= region
            out.append(frozenset(region))
    return out


# --------------------------------------------------------------- Benson ---

class BensonResult:
    """Benson pass-alive 判定结果 (严格充分条件)。

    算法 (Benson 1985 的 vital-region 迭代剪枝, 与 KataGo calculateAreaForPla
    同一数学结构, 实现独立重写):
    - blocks: 目标颜色的全部连通块;
    - regions: (空点 ∪ 对手子) 的连通区域 —— 眼内被攻方占住的点与相邻空点
      同属一个区域 (直四被攻一子后剩两眼即靠此识别);
    - 一个区域对某个 block 是 vital 的, 当且仅当区域中每一点都正交相邻
      该 block;
    - 迭代: 任一 block 只剩 <2 个 vital 区域时该 block 被剪掉; 与被剪 block
      正交相邻的区域随即失效; 直到不动点。
    - 不动点里剩下的 block 都是 pass-alive: 对手无论怎么下都提不掉
      (经典 Benson 定理)。未被识别的棋块不等于死 —— 直四等需要应手的
      活形由搜索走到 Benson 终点来证明。
    """

    def __init__(self, board, color, window=None):
        """window=(x0,x1,y0,y1) 闭区间: 只在窗口内算链与区域。
        调用方须保证窗口包含 color 的全部棋子且四周留 ≥2 格边距
        (safe_window 构造): vital 区域的每一点必正交邻目标链, 故真 vital
        区域全在窗口内; 窗口外伸出的非 vital 区域在裁剪后仍含距棋块 ≥2
        的点, 不会误判 vital —— 与全盘计算结果一致 (测试对照)。"""
        self.color = color
        self.window = window
        if window is None:
            self.blocks = [stones for (c, stones) in chains_of(board, color)]
        else:
            self.blocks = _chains_in_window(board, color, window)
        self.block_of = {}
        for idx, stones in enumerate(self.blocks):
            for point in stones:
                self.block_of[point] = idx
        self.regions = _noncolor_regions(board, color, bounds=window)
        # region -> (border_blocks:set[int], vital:set[int], empty_points)
        grid = board.grid
        size = board.size
        self.region_info = []
        for region in self.regions:
            border_blocks = set()
            adjacent_blocks = {}   # block idx -> set(points of region adjacent)
            for px, py in region:
                if px > 0 and grid[py][px - 1] == color:
                    idx = self.block_of.get((px - 1, py))
                    if idx is not None:
                        border_blocks.add(idx)
                        adjacent_blocks.setdefault(idx, set()).add((px, py))
                if px + 1 < size and grid[py][px + 1] == color:
                    idx = self.block_of.get((px + 1, py))
                    if idx is not None:
                        border_blocks.add(idx)
                        adjacent_blocks.setdefault(idx, set()).add((px, py))
                if py > 0 and grid[py - 1][px] == color:
                    idx = self.block_of.get((px, py - 1))
                    if idx is not None:
                        border_blocks.add(idx)
                        adjacent_blocks.setdefault(idx, set()).add((px, py))
                if py + 1 < size and grid[py + 1][px] == color:
                    idx = self.block_of.get((px, py + 1))
                    if idx is not None:
                        border_blocks.add(idx)
                        adjacent_blocks.setdefault(idx, set()).add((px, py))
            vital = {idx for idx, pts in adjacent_blocks.items() if len(pts) == len(region)}
            self.region_info.append({
                "points": region,
                "empty_points": frozenset(p for p in region
                                          if board.grid[p[1]][p[0]] == EMPTY),
                "border_blocks": border_blocks,
                "vital": vital,
            })
        self._prune()
        self.alive_blocks = [self.blocks[i] for i in sorted(self.alive_block_idx)]
        self.alive_points = set()
        for stones in self.alive_blocks:
            self.alive_points |= set(stones)
        self.alive_regions = [info["empty_points"] for ri, info in enumerate(self.region_info)
                              if ri in self.alive_region_idx and info["empty_points"]]

    def _prune(self):
        alive_blocks = set(range(len(self.blocks)))
        alive_regions = {ri for ri, info in enumerate(self.region_info)
                         if info["vital"]}
        changed = True
        while changed:
            changed = False
            for idx in sorted(alive_blocks):
                count = sum(1 for ri in alive_regions if idx in self.region_info[ri]["vital"])
                if count < 2:
                    alive_blocks.discard(idx)
                    changed = True
                    dead_regions = {ri for ri in alive_regions
                                    if idx in self.region_info[ri]["border_blocks"]}
                    alive_regions -= dead_regions
            # 一轮可同时剪多个 block; 上面的循环已在同一轮内更新 alive_regions,
            # 保证剪枝只删事实来源, 不依赖顺序的结论 (不动点唯一)。
        self.alive_block_idx = alive_blocks
        self.alive_region_idx = alive_regions

    def is_alive_at(self, point):
        return point in self.alive_points

    def __bool__(self):
        return bool(self.alive_block_idx)


def _bounded_flood(board, x, y, accept, x0, x1, y0, y1):
    grid = board.grid
    points = {(x, y)}
    stack = [(x, y)]
    while stack:
        px, py = stack.pop()
        for _pt in (((px - 1, py) if px > x0 else None),
                    ((px + 1, py) if px < x1 else None),
                    ((px, py - 1) if py > y0 else None),
                    ((px, py + 1) if py < y1 else None)):
            if _pt is None:
                continue
            qx, qy = _pt
            if (qx, qy) not in points and accept(grid[qy][qx]):
                points.add((qx, qy))
                stack.append((qx, qy))
    return points


def _chains_in_window(board, color, window):
    x0, x1, y0, y1 = window
    grid = board.grid
    seen = set()
    out = []
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            if grid[y][x] != color or (x, y) in seen:
                continue
            stones = _bounded_flood(board, x, y, lambda v, c=color: v == c,
                                    x0, x1, y0, y1)
            seen |= stones
            out.append(frozenset(stones))
    return out


def safe_window(board, color):
    """包含 color 全部棋子并留 2 格边距的窗口 (Benson 窗口计算用)。"""
    xs = []
    ys = []
    for y, row in enumerate(board.grid):
        for x, value in enumerate(row):
            if value == color:
                xs.append(x)
                ys.append(y)
    if not xs:
        return (0, board.size - 1, 0, board.size - 1)
    return (max(0, min(xs) - 2), min(board.size - 1, max(xs) + 2),
            max(0, min(ys) - 2), min(board.size - 1, max(ys) + 2))


def _noncolor_regions(board, color, bounds=None):
    """非目标颜色点 (空 ∪ 对手) 的连通区域; bounds 给定时只在窗口内洪泛。"""
    seen = set()
    out = []
    grid = board.grid
    size = board.size
    if bounds is None:
        x0, x1, y0, y1 = 0, size - 1, 0, size - 1
    else:
        x0, x1, y0, y1 = bounds
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            if grid[y][x] == color or (x, y) in seen:
                continue
            region = _bounded_flood(board, x, y, lambda v, c=color: v != c,
                                    x0, x1, y0, y1)
            seen |= region
            out.append(frozenset(region))
    return out


def benson_chains(board, color):
    return BensonResult(board, color)


def pass_alive_points(board, point):
    """point 所在棋块是否 Benson pass-alive。"""
    y, x = point[1], point[0]
    color = board.grid[y][x]
    if color == EMPTY:
        return False
    return BensonResult(board, color).is_alive_at(point)


# --------------------------------------------------------------- 区域 ---

def compute_region(board, seed_points, pad=2):
    """声明局部游戏的点集 (含被占点, 提子后变空仍可落子)。

    依赖闭包: 从种子棋块出发, 反复纳入正交相邻的棋块 (两色), 直到不动点;
    再取这些棋块包围盒外扩 pad 的矩形作为点集上界。矩形保证提子后新空点、
    相关棋块的气都在集内; 集外的点在本 declared_local_game 内不可落子
    (假设写进题面 boundary, 不外推为整盘结论)。
    """
    seeds = [tuple(p) for p in seed_points if 0 <= p[0] < board.size and 0 <= p[1] < board.size]
    if not seeds:
        return []
    relevant_stones = set()
    frontier = []
    for point in seeds:
        if board.grid[point[1]][point[0]] != EMPTY:
            chain = chain_at(board, point)
            if not chain <= relevant_stones:
                relevant_stones |= chain
                frontier.append(chain)
        else:
            relevant_stones.add(point)
            frontier.append({point})
    seen_chains = set()
    while frontier:
        new_frontier = []
        for chain in frontier:
            key = frozenset(chain)
            if key in seen_chains:
                continue
            seen_chains.add(key)
            neighbor_points = set()
            for px, py in chain:
                for qx, qy in board.neighbors(px, py):
                    neighbor_points.add((qx, qy))
            for point in neighbor_points:
                if board.grid[point[1]][point[0]] == EMPTY or point in relevant_stones:
                    continue
                other = chain_at(board, point)
                if not other <= relevant_stones:
                    relevant_stones |= other
                    new_frontier.append(other)
        frontier = new_frontier
    # 矩形上界只由种子+其初始气决定 (+pad), 相关棋块的石点并入点集:
    # 提子后这些已占点变空仍在集内可落子 (§4.2), 而不是把整条外围链的
    # 外侧气全部变成首步候选 (那会让无意义的外围落子污染搜索树)。
    base_points = set(seeds)
    for point in seeds:
        if board.grid[point[1]][point[0]] != EMPTY:
            for qx, qy in board.neighbors(point[0], point[1]):
                if board.grid[qy][qx] == EMPTY:
                    base_points.add((qx, qy))
    xs = [p[0] for p in base_points]
    ys = [p[1] for p in base_points]
    x0, x1 = max(0, min(xs) - pad), min(board.size - 1, max(xs) + pad)
    y0, y1 = max(0, min(ys) - pad), min(board.size - 1, max(ys) + pad)
    region_set = set(relevant_stones) | base_points
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            region_set.add((x, y))
    return sorted(region_set, key=lambda p: (p[1], p[0]))


def relevant_candidate_points(board, region_points, core_points,
                              include_contact=False):
    """当前局面下与目标判定相关的空点 (声明游戏的候选着法点)。

    相关性定义 (写进题面, 核验器同定义复核):
    - 核心链: 含任意核心点的当前棋块;
    - 深度 ≤2 空壳: 从核心子出发沿空点正交 BFS 的第 1、2 层点
      (气、眼内落点、连点、向外扩张/封锁的第一二步);
    - 内包空域: 区域内不触声明边界、且至少一点正交邻核心链的空点连通块
      全部点 (大眼中央等深处着法)。
    穿过外围墙子从外侧提墙不产生候选: 围墙是本局的固定边界条件
    (boundary 披露), 墙内被提子的空点在提掉后成为核心的气自然进入
    空壳。pass 始终保留作节奏手段。该收窄是声明游戏的一部分,
    不冒充整盘全着法; 需要墙外手段的题必须扩大 region 或改全盘范围。

    include_contact=True (题面显式声明时): 额外纳入与核心链正交相邻的
    弱接触棋块 (气 ≤2, 两手内可提且直接改变核心气数) 的气 —— 例如
    隔着一子提掉中间单子 (N19 提 O19) 这类手段。气多的外围链不纳入:
    提它需要先在外围填满一圈气, 与本局判定无关。它会让弱外围子在
    几何上可被提, 因此只能由题面 boundary 显式选择, 不能设为缺省。
    """
    region_set = set(region_points)
    core_stones = set()
    seen = set()
    for point in core_points:
        x, y = point
        if not (0 <= x < board.size and 0 <= y < board.size):
            continue
        if board.grid[y][x] == EMPTY or point in seen:
            continue
        chain = chain_at(board, point)
        seen |= chain
        core_stones |= chain
    if not core_stones:
        return []
    candidates = set()
    grid = board.grid
    size = board.size
    # 深度 ≤2 空壳 BFS (只能穿空点)
    frontier = set(core_stones)
    reached = set()
    for _depth in (1, 2):
        nxt = set()
        for px, py in frontier:
            for _pt in (((px - 1, py) if px > 0 else None),
                        ((px + 1, py) if px + 1 < size else None),
                        ((px, py - 1) if py > 0 else None),
                        ((px, py + 1) if py + 1 < size else None)):
                if _pt is None:
                    continue
                qx, qy = _pt
                point = (qx, qy)
                if point in region_set and point not in reached \
                        and point not in core_stones \
                        and grid[qy][qx] == EMPTY:
                    nxt.add(point)
        reached |= nxt
        frontier = nxt
        if not frontier:
            break
    candidates |= reached
    # 内包空域: 区域内空点连通块, 不触区域边界且邻核心链
    empties_in_region = {p for p in region_set if grid[p[1]][p[0]] == EMPTY}
    visited = set()
    for start in empties_in_region:
        if start in visited:
            continue
        component = set()
        stack = [start]
        touches_boundary = False
        touches_core = False
        while stack:
            px, py = stack.pop()
            if (px, py) in component:
                continue
            component.add((px, py))
            for _pt in (((px - 1, py) if px > 0 else None),
                        ((px + 1, py) if px + 1 < size else None),
                        ((px, py - 1) if py > 0 else None),
                        ((px, py + 1) if py + 1 < size else None)):
                if _pt is None:
                    continue
                qx, qy = _pt
                if (qx, qy) in core_stones:
                    touches_core = True
                if (qx, qy) not in region_set:
                    touches_boundary = True
                elif grid[qy][qx] == EMPTY and (qx, qy) not in component:
                    stack.append((qx, qy))
        visited |= component
        if touches_core and not touches_boundary:
            candidates |= component
    if include_contact:
        contact_chains = []
        seen_chains = set()
        for px, py in core_stones:
            for _pt in (((px - 1, py) if px > 0 else None),
                        ((px + 1, py) if px + 1 < size else None),
                        ((px, py - 1) if py > 0 else None),
                        ((px, py + 1) if py + 1 < size else None)):
                if _pt is None:
                    continue
                qx, qy = _pt
                if (qx, qy) in core_stones:
                    continue
                if grid[qy][qx] != EMPTY:
                    chain = chain_at(board, (qx, qy))
                    marker = frozenset(chain)
                    if marker not in seen_chains:
                        seen_chains.add(marker)
                        contact_chains.append(chain)
        for chain in contact_chains:
            # 弱链门槛: 全盘气数 <=2 才纳入其气 (见 docstring)
            chain_libs = set()
            for px, py in chain:
                for _pt in (((px - 1, py) if px > 0 else None),
                            ((px + 1, py) if px + 1 < size else None),
                            ((px, py - 1) if py > 0 else None),
                            ((px, py + 1) if py + 1 < size else None)):
                    if _pt is None:
                        continue
                    qx, qy = _pt
                    if grid[qy][qx] == EMPTY:
                        chain_libs.add((qx, qy))
            if len(chain_libs) > 2:
                continue
            for point in chain_libs:
                if point in region_set:
                    candidates.add(point)
    return sorted(candidates)


# --------------------------------------------------------------- 规则状态 ---

class RulesState:
    """一局声明局部博弈的完整状态 (规则层)。

    包含: 棋盘 + ko 点、行棋方、连续 pass、超级劫历史 (按规则)、
    目标核心点的原始身份 token。token: 每个被追踪坐标若仍是原封不动的
    那颗子, token 就是它自己的坐标; 被提掉后 token 消失; 之后同色子再
    落回同一点拿到新 token (不复活)。
    """

    def __init__(self, board, to_move, ko_rule="simple", tracked_points=(),
                 history_hashes=(), history_turns=(), history_status="known",
                 tokens=None):
        self.board = board
        self.to_move = to_move            # BLACK/WHITE 颜色值
        self.ko_rule = ko_rule if ko_rule in KO_RULES else "simple"
        self.passes = 0
        self.history_hashes = frozenset(history_hashes)   # positional: pos_all
        self.history_turns = frozenset(history_turns)     # situational: (hash, next_to_move)
        self.history_status = history_status
        self.tracked = tuple(tuple(p) for p in tracked_points)
        self.captured = frozenset()      # 原子已被提掉的被追踪坐标 (单调)
        if tokens is None:
            tokens = {}
            for point in self.tracked:
                x, y = point
                if board.grid[y][x] != EMPTY:
                    tokens[point] = point
            self.tokens = tokens
        else:
            self.tokens = dict(tokens)

    def clone(self):
        state = RulesState.__new__(RulesState)
        state.board = self.board.clone()
        state.to_move = self.to_move
        state.ko_rule = self.ko_rule
        state.passes = self.passes
        state.history_hashes = self.history_hashes
        state.history_turns = self.history_turns
        state.history_status = self.history_status
        state.tracked = self.tracked
        state.tokens = dict(self.tokens)
        state.captured = self.captured
        state.last_captured = []
        return state

    def present_original(self):
        """被追踪坐标中、原子仍在原地且颜色未变的集合。"""
        out = set()
        for point, token in self.tokens.items():
            if token == point:
                x, y = point
                if self.board.grid[y][x] != EMPTY:
                    out.add(point)
        return frozenset(out)

    def captured_original(self):
        """被追踪坐标中原子已被提掉 (历史中出现过被提) 的集合由搜索维护;
        此处只报告当前不存在的原子, 供终点辅助判断 (present 的补集需结合
        已提记录)。终点逻辑见 life_search 的状态记录。"""
        return frozenset(self.tracked) - self.present_original()

    def key(self):
        """置换表键: 棋盘+行棋方+ko+pass+身份+影响合法性的历史。
        历史不同而棋面相同的状态不合并 (§4.1)。"""
        if self.ko_rule == "positional":
            hist = ("all", self.history_hashes)
        elif self.ko_rule == "situational":
            hist = ("turn", self.history_turns)
        else:
            hist = ("simple",)
        return (board_bytes(self.board),
                self.to_move, self.board.ko or (),
                min(self.passes, 2), self.present_original(), hist)


def _initial_history(state):
    """state 已含问题给定的历史; 若为空则按本局面起步记账。
    simple 规则不记账 (只看简单劫点), 避免搜索热路径上的无谓哈希。"""
    if state.ko_rule == "simple":
        return
    if state.history_hashes or state.history_turns:
        return
    h = board_hash(state.board, None)
    if state.ko_rule == "positional":
        state.history_hashes = frozenset([h])
    elif state.ko_rule == "situational":
        state.history_turns = frozenset([(h, state.to_move)])


def apply_move(state, point):
    """走一步 (point=None 为 pass)。合法返回新状态 (captured 点列表附在
    新状态的 last_captured 上); 非法返回 None。

    劫规则与 Game 的选择一致: simple 只禁简单劫点; positional 禁全局
    同形再现; situational 禁 (局面, 行棋方) 同形再现。自杀一律非法
    (Board.play)。pass 在本声明游戏里合法但连续 pass 由终点逻辑处理。
    """
    _initial_history(state)
    child = state.clone()
    nxt = other_color(state.to_move)
    if point is None:
        child.board.ko = None
        child.passes = state.passes + 1
        child.to_move = nxt
        child.last_captured = []
        if child.ko_rule == "positional":
            child.history_hashes = state.history_hashes | {board_hash(child.board, None)}
        elif child.ko_rule == "situational":
            child.history_turns = state.history_turns | {
                (board_hash(child.board, None), nxt)}
        return child
    work = child.board
    try:
        captured = work.play(state.to_move, point[0], point[1])
    except ValueError:
        return None
    if child.ko_rule != "simple":
        h = board_hash(work, None)
        if child.ko_rule == "positional" and h in state.history_hashes:
            return None
        if child.ko_rule == "situational" and (h, nxt) in state.history_turns:
            return None
        if child.ko_rule == "positional":
            child.history_hashes = state.history_hashes | {h}
        else:
            child.history_turns = state.history_turns | {(h, nxt)}
    # 身份: 被提点失去 token; 落子点若被追踪拿到新 token (永不等于原点自身
    # 除非原子的 token 转移 —— 新落子是新子, token 用带序号的哨兵)。
    captured_original = set(state.captured)
    for cap in captured:
        point = tuple(cap)
        if child.tokens.get(point) == point:
            captured_original.add(point)
        child.tokens.pop(point, None)
    child.captured = frozenset(captured_original)
    if point in child.tracked and point not in child.tokens:
        child.tokens[point] = (point, "new")
    child.passes = 0
    child.to_move = nxt
    child.last_captured = list(captured)
    return child


def legal_moves(state, region_points, core_points, include_contact=False):
    """声明游戏的合法着法: 相关空点 (play 后合法) + pass (None)。

    返回 [(point_or_None, child_state, captured_points), ...],
    pass 排在最后 (搜索排序会再排 pass)。"""
    out = []
    for point in relevant_candidate_points(state.board, region_points, core_points,
                                           include_contact=include_contact):
        child = apply_move(state, point)
        if child is not None:
            out.append((point, child, child.last_captured))
    child_pass = apply_move(state, None)
    if child_pass is not None:
        out.append((None, child_pass, []))
    return out


def state_key(state):
    return state.key()
