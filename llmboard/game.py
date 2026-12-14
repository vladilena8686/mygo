"""围棋规则引擎与棋局树 (纯标准库)。

- Board   : 落子/提子/自杀/简单劫
- Game    : SGF 树导航、分支、现状 (矩阵 / 手顺 / 分支点 / 提子统计)
- 坐标换算: 人类坐标 Q16 (列 A-T 跳过 I, 行 19→1 自上而下) <-> SGF 坐标 pd
"""

import math
import re
from datetime import date

from . import sgf

EMPTY, BLACK, WHITE = 0, 1, 2
LETTERS = "ABCDEFGHJKLMNOPQRST"

_COLOR_ALIAS = {
    "b": BLACK, "black": BLACK, "1": BLACK, "x": BLACK, "黑": BLACK,
    "w": WHITE, "white": WHITE, "2": WHITE, "o": WHITE, "白": WHITE,
}


class GameError(ValueError):
    """棋局操作错误 (非法坐标 / 禁着点 / 节点不存在等)。"""


# ------------------------------------------------------------ 坐标换算 ---

def vertex_to_sgf(v):
    if v is None:
        return ""
    x, y = v
    return chr(97 + x) + chr(97 + y)


def sgf_to_vertex(s, size=19):
    if not s or len(s) < 2:
        return None
    x, y = ord(s[0]) - 97, ord(s[1]) - 97
    if not (0 <= x < size and 0 <= y < size):
        return None
    return (x, y)


def vertex_to_human(v, size):
    if v is None:
        return "pass"
    x, y = v
    return LETTERS[x] + str(size - y)


def parse_coord(text, size):
    """解析坐标: 'Q16' / 'q16' (人类坐标), 'pd' (SGF 坐标), pass/空 → None。"""
    if text is None:
        return None
    t = str(text).strip()
    if t == "" or t.lower() in ("pass", "tt", "-", "弃权", "虚手", "停一手"):
        return None
    if len(t) == 2 and "a" <= t[0] <= "s" and "a" <= t[1] <= "s":
        x, y = ord(t[0]) - 97, ord(t[1]) - 97
        if x < size and y < size:
            return (x, y)
    m = re.fullmatch(r"([A-Za-z])\s*(\d{1,2})", t)
    if m:
        col, row = m.group(1).upper(), int(m.group(2))
        if col == "I":
            raise GameError("围棋坐标不使用字母 I (列为 A-H, J-T)")
        if col not in LETTERS:
            raise GameError(f"无效的列: {col}")
        x = LETTERS.index(col)
        if x >= size or not (1 <= row <= size):
            raise GameError(f"坐标越界: {text} (本盘 {size} 路)")
        return (x, size - row)
    raise GameError(f"无法识别的坐标: {text!r} (示例: Q16 / D4 / pass)")


# ---------------------------------------------------------------- 棋盘 ---

class Board:
    """19x19 等任意路数棋盘。grid[y][x], y=0 为最上行 (第 19 线)。"""

    def __init__(self, size):
        self.size = size
        self.grid = [[EMPTY] * size for _ in range(size)]
        self.ko = None  # 简单劫禁着点 (x, y)

    def clone(self):
        b = Board(self.size)
        b.grid = [row[:] for row in self.grid]
        b.ko = self.ko
        return b

    def place(self, color, x, y):
        self.grid[y][x] = color

    def erase(self, x, y):
        self.grid[y][x] = EMPTY

    def neighbors(self, x, y):
        if x > 0:
            yield x - 1, y
        if x + 1 < self.size:
            yield x + 1, y
        if y > 0:
            yield x, y - 1
        if y + 1 < self.size:
            yield x, y + 1

    def chain(self, x, y):
        """返回 (同色连通块坐标集合, 气坐标集合)。"""
        color = self.grid[y][x]
        stack = [(x, y)]
        seen = {(x, y)}
        libs = set()
        while stack:
            cx, cy = stack.pop()
            for nx, ny in self.neighbors(cx, cy):
                v = self.grid[ny][nx]
                if v == EMPTY:
                    libs.add((nx, ny))
                elif v == color and (nx, ny) not in seen:
                    seen.add((nx, ny))
                    stack.append((nx, ny))
        return seen, libs

    def play(self, color, x, y):
        """落子。返回被提子坐标列表; 非法则抛 ValueError。"""
        if self.grid[y][x] != EMPTY:
            raise ValueError("该点已有棋子")
        if self.ko == (x, y):
            raise ValueError("劫争禁着点 (ko)")
        self.grid[y][x] = color
        opp = WHITE if color == BLACK else BLACK
        captured = []
        for nx, ny in self.neighbors(x, y):
            if self.grid[ny][nx] == opp:
                stones, libs = self.chain(nx, ny)
                if not libs:
                    for sx, sy in stones:
                        self.grid[sy][sx] = EMPTY
                        captured.append((sx, sy))
        stones, libs = self.chain(x, y)
        if not libs:  # 自杀
            for sx, sy in captured:  # 理论到不了, 防御性恢复
                self.grid[sy][sx] = opp
            self.grid[y][x] = EMPTY
            raise ValueError("禁着点 (自杀)")
        self.ko = None
        if len(captured) == 1 and len(stones) == 1 and len(libs) == 1:
            self.ko = captured[0]  # 简单劫
        return captured


def range_points(val, size):
    """SGF 压缩点 'aa:cc' 或单点 'pd' → 坐标列表。"""
    if not val:
        return []
    if ":" in val:
        a, b = val.split(":", 1)
        x1, y1 = ord(a[0]) - 97, ord(a[1]) - 97
        x2, y2 = ord(b[0]) - 97, ord(b[1]) - 97
        return [(x, y) for y in range(min(y1, y2), max(y1, y2) + 1)
                for x in range(min(x1, x2), max(x1, x2) + 1)
                if 0 <= x < size and 0 <= y < size]
    v = sgf_to_vertex(val, size)
    return [v] if v else []


_HANDICAP_BASES = {
    19: (3, 9, 15),
    13: (3, 6, 9),
    9: (2, 4, 6),
}


def handicap_points(size, n):
    """标准让子点 (0 基坐标)。19 路支持 2-9 子, 13/9 路支持 2-5 子。"""
    if size in _HANDICAP_BASES:
        o, c, m = _HANDICAP_BASES[size]
    else:
        o = 3 if size >= 13 else 2
        c = size // 2
        m = size - 1 - o
    base = {
        2: [(m, o), (o, m)],
        3: [(m, o), (o, m), (o, o)],
        4: [(m, o), (o, m), (o, o), (m, m)],
        5: [(m, o), (o, m), (o, o), (m, m), (c, c)],
        6: [(m, o), (o, m), (o, o), (m, m), (o, c), (m, c)],
        7: [(m, o), (o, m), (o, o), (m, m), (o, c), (m, c), (c, c)],
        8: [(m, o), (o, m), (o, o), (m, m), (o, c), (m, c), (c, m), (c, o)],
        9: [(m, o), (o, m), (o, o), (m, m), (o, c), (m, c), (c, m), (c, o), (c, c)],
    }
    n = max(2, min(int(n), 9))
    if size == 19:
        return base[n]
    return base[n][: min(5, len(base[n]))]


# ---------------------------------------------------------------- 劫规则 ---

KO_RULES = ("simple", "positional", "situational")

_KO_BY_RULE_NAME = {
    "chinese": "positional", "中国": "positional",
    "japanese": "simple", "日本": "simple",
    "korean": "simple", "韩国": "simple",
    "aga": "situational",
    "new zealand": "situational", "新西兰": "situational",
    "tromp": "positional",
}


def ko_rule_from_rules(ru):
    """按规则名推断劫规则。默认中国式: 位置超级劫 (禁全局同形再现)。"""
    s = (ru or "").lower()
    for key, val in _KO_BY_RULE_NAME.items():
        if key in s:
            return val
    return "positional"


def _pos_hash(board):
    """局面哈希 (全盘逐点字节串), 供超级劫同形判定。"""
    return bytes(v for row in board.grid for v in row)


# 野狐 (foxwq) 等旧式导出把贴目写成百分制的半目数: KM[375] 是 3.75 子 = 7.5 目,
# 直接当目数传给 KataGo 会被拒 (-150..150 的整数/半整数)。映射表与 KataGo 上游
# sgf.cpp 的 foxwq/SGFC hack 一致; 表中值都 >150, 不可能是真实贴目, 故无 AP 时也适用。
_FOX_KOMI = {550.0: 5.5, 275.0: 5.5, 325.0: 6.5, 650.0: 6.5,
             375.0: 7.5, 750.0: 7.5, 350.0: 7.0, 700.0: 7.0}


def _is_half_int(value):
    return abs(value * 2 - round(value * 2)) < 1e-9


def normalize_komi_value(raw, apps=(), us="", ru=""):
    """把 SGF 的 KM 原始值归一为数值贴目 (目); 为空或解析不了返回 None。

    只做有依据的换算: 野狐百分制表, 以及 GoGoD 中国规则棋谱把 3.75 子记成四分目
    (3.75 子 = 7.5 目)。其余数值原样返回, 范围钳制由引擎边界负责。
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    if isinstance(apps, str):
        apps = (apps,)
    app_names = [str(a).strip().lower() for a in (apps or ())]
    is_fox = any("foxwq" in a or a.startswith("sgfc") for a in app_names)
    if value in _FOX_KOMI and (is_fox or abs(value) > 150):
        return _FOX_KOMI[value]
    if (not _is_half_int(value) and _is_half_int(value * 2)
            and str(us or "").strip().lower().startswith("gogod")
            and "chinese" in str(ru or "").lower()):
        return value * 2
    return value


def normalize_komi(raw, apps=(), us="", ru=""):
    """归一后的 SGF KM 字符串; 为空返回 '', 解析不了则原样返回 (供本地兜底处理)。"""
    if raw is None:
        return ""
    value = normalize_komi_value(raw, apps=apps, us=us, ru=ru)
    if value is None:
        return str(raw).strip()
    return "%g" % value


# ---------------------------------------------------------------- 棋局 ---

class Game:
    def __init__(self, size=19):
        self._init_empty(size)

    # -- 构造 ------------------------------------------------------------
    def _init_empty(self, size):
        self.size = size
        root = sgf.Node(0, {
            "FF": ["4"], "GM": ["1"], "CA": ["UTF-8"],
            "AP": ["LLMBoard:%s" % "1.0"], "SZ": [str(size)],
            "DT": [date.today().isoformat()],
        })
        self.root = root
        self.current = root
        self._next_id = 1

    @classmethod
    def from_sgf(cls, text):
        trees = sgf.parse(text)
        if not trees:
            raise GameError("SGF 内容为空或无法解析")
        g = cls.__new__(cls)
        g.root = trees[0]
        raw = (g.root.get("SZ") or "19").split(":")[0]
        try:
            g.size = int(raw)
        except ValueError:
            g.size = 19
        if not (2 <= g.size <= 52):
            g.size = 19
        g.root.set("SZ", str(g.size))
        # 野狐旧导出 KM[375] 之类在读入时就归一成目数, 后续分析/点目/展示共用同一值。
        km = normalize_komi(g.root.get("KM"), apps=g.root.props.get("AP") or (),
                            us=g.root.get("US") or "", ru=g.root.get("RU") or "")
        if km:
            g.root.set("KM", km)
        g._next_id = max((nd.id for nd in g.root.walk()), default=0) + 1
        g.current = g.root
        return g

    # -- 基础 ------------------------------------------------------------
    def path(self):
        return self.current.path()

    @property
    def ko_rule(self):
        """劫规则: root 的 KO[..] 优先, 其次按 RU 推断 (默认位置超级劫)。"""
        v = (self.root.get("KO") or "").strip().lower()
        if v in KO_RULES:
            return v
        return ko_rule_from_rules(self.root.get("RU"))

    def _move_of(self, nd):
        """返回 ('b'|'w', (x,y)|None) 或 None。"""
        if "B" in nd.props:
            return ("b", sgf_to_vertex(nd.get("B") or "", self.size))
        if "W" in nd.props:
            return ("w", sgf_to_vertex(nd.get("W") or "", self.size))
        return None

    def find_node(self, nid):
        for nd in self.root.walk():
            if nd.id == nid:
                return nd
        return None

    # -- 回放 ------------------------------------------------------------
    def _apply_setup(self, board, nd):
        for val in nd.props.get("AB", []):
            for pt in range_points(val, self.size):
                board.place(BLACK, pt[0], pt[1])
        for val in nd.props.get("AW", []):
            for pt in range_points(val, self.size):
                board.place(WHITE, pt[0], pt[1])
        for val in nd.props.get("AE", []):
            for pt in range_points(val, self.size):
                board.erase(pt[0], pt[1])

    def replay(self, with_history=False):
        """沿当前路径回放, 返回 (board, meta)。

        with_history=True 时 meta 额外携带局面历史 (pos_all / pos_turn),
        供超级劫判定; 仅 play() 需要, 日常渲染不用以省开销。
        """
        board = Board(self.size)
        caps = {BLACK: 0, WHITE: 0}
        path = self.path()
        self._apply_setup(board, self.root)
        turn = BLACK
        try:
            ha = int(self.root.get("HA") or 0)
        except ValueError:
            ha = 0
        if ha >= 2:
            turn = WHITE
        elif not ha and self.root.props.get("AB") and not self.root.props.get("AW") \
                and len(self.root.props["AB"]) >= 2:
            turn = WHITE  # 无 HA 的让子局面约定
        pos_all = set()
        pos_turn = set()

        def record():
            h = _pos_hash(board)
            pos_all.add(h)
            pos_turn.add((h, turn))

        if with_history:
            record()  # 初始局面
        move_no = 0
        last = None
        for nd in path:
            if nd is not self.root:
                self._apply_setup(board, nd)
            mv = self._move_of(nd)
            if mv is not None:
                key, xy = mv
                color = BLACK if key == "b" else WHITE
                if xy is not None:
                    try:
                        caps[color] += len(board.play(color, xy[0], xy[1]))
                    except ValueError:
                        pass  # 记录中的非法手, 尽力回放
                else:
                    board.ko = None
                move_no += 1
                last = {"color": key, "coord": vertex_to_human(xy, self.size), "node_id": nd.id}
                turn = WHITE if color == BLACK else BLACK
            pl = (nd.get("PL") or "").lower()
            if pl in ("b", "w"):
                turn = BLACK if pl == "b" else WHITE
            if with_history:
                record()
        return board, {"turn": turn, "move_no": move_no, "last": last, "captures": caps,
                       "pos_all": pos_all, "pos_turn": pos_turn}

    # -- 操作 ------------------------------------------------------------
    def play(self, coord, color=None):
        """coord: 'Q16' / 'pd' / pass / None。color: None=按轮次。"""
        board, meta = self.replay(with_history=True)
        if color is None:
            c = meta["turn"]
        elif isinstance(color, int):
            c = color
        else:
            key = str(color).strip().lower()
            if key not in _COLOR_ALIAS:
                raise GameError(f"无法识别的颜色: {color!r} (用 b/w)")
            c = _COLOR_ALIAS[key]
        xy = parse_coord(coord, self.size)
        key = "b" if c == BLACK else "w"
        for ch in self.current.children:  # 已有相同走法 → 跟随既有变化
            mv = self._move_of(ch)
            if mv is not None and mv[0] == key and mv[1] == xy:
                self.current = ch
                return {"navigated": True, "new_variation": False,
                        "color": key, "coord": vertex_to_human(xy, self.size)}
        if xy is not None:
            try:
                board.play(c, xy[0], xy[1])
            except ValueError as e:
                raise GameError(str(e))
            rule = self.ko_rule
            if rule != "simple":
                h = _pos_hash(board)
                nxt = WHITE if c == BLACK else BLACK
                if rule == "positional" and h in meta["pos_all"]:
                    raise GameError("禁止全局同形再现 (位置超级劫): 该手会回到已经出现过的局面")
                if rule == "situational" and (h, nxt) in meta["pos_turn"]:
                    raise GameError("禁止局面同形再现 (局面超级劫): 该手会回到已出现过的局面 (轮次相同)")
        nd = sgf.Node(self._next_id)
        self._next_id += 1
        nd.props["B" if c == BLACK else "W"] = [vertex_to_sgf(xy)]
        nd.parent = self.current
        self.current.children.append(nd)
        self.current = nd
        return {"navigated": False, "new_variation": len(nd.parent.children) > 1,
                "color": key, "coord": vertex_to_human(xy, self.size)}

    def undo(self):
        if self.current.parent is None:
            raise GameError("已经在棋谱开头, 无法再回退")
        self.current = self.current.parent

    def goto(self, nid):
        nd = self.find_node(nid)
        if nd is None:
            raise GameError(f"节点不存在: {nid}")
        self.current = nd

    def goto_parent(self):
        self.undo()

    def goto_first_child(self):
        if not self.current.children:
            raise GameError("当前节点没有后续手")
        self.current = self.current.children[0]

    def goto_end(self):
        while self.current.children:
            self.current = self.current.children[0]

    def goto_root(self):
        self.current = self.root

    def set_comment(self, text):
        text = text if text is not None else ""
        if text.strip():
            self.current.set("C", text)
        else:
            self.current.props.pop("C", None)

    def delete_node(self, nid):
        """删除节点及其子树 (不能删根节点)。"""
        nd = self.find_node(nid)
        if nd is None:
            raise GameError(f"节点不存在: {nid}")
        if nd.parent is None:
            raise GameError("不能删除根节点")
        if nd is self.current or self._is_ancestor(nd, self.current):
            self.current = nd.parent
        nd.parent.children.remove(nd)

    def _is_ancestor(self, a, b):
        cur = b
        while cur is not None:
            if cur is a:
                return True
            cur = cur.parent
        return False

    def set_info(self, **kw):
        for k, v in kw.items():
            if v is None:
                continue
            k = k.upper()
            if k == "KO":
                val = str(v).strip().lower()
                if val in KO_RULES:
                    self.root.set("KO", val)
                continue
            if k not in ("PB", "PW", "BR", "WR", "KM", "RE", "DT", "EV", "GN", "RU", "HA", "AN", "CP", "SO"):
                continue
            if str(v) == "":
                self.root.props.pop(k, None)
            else:
                if k == "KM":
                    v = normalize_komi(v, apps=self.root.props.get("AP") or (),
                                       us=self.root.get("US") or "", ru=self.root.get("RU") or "")
                self.root.set(k, str(v))

    # -- 新建 / 装载 ------------------------------------------------------
    _ROOT_ORDER = ["FF", "GM", "CA", "AP", "SZ", "PB", "PW", "BR", "WR", "KM",
                   "HA", "RU", "KO", "DT", "EV", "RE", "AN", "SO", "US", "CP", "GN", "ON", "PC", "RO"]

    def new_game(self, size=19, komi=6.5, handicap=0, black="", white="", rules="", ko_rule=None):
        if not (2 <= size <= 52):
            raise GameError(f"不支持的棋盘路数: {size}")
        try:
            komi_value = float(komi)
        except (TypeError, ValueError):
            raise GameError(f"贴目无效: {komi!r}") from None
        if not (-150 <= komi_value <= 150) or not _is_half_int(komi_value):
            raise GameError("贴目须为 -150 到 150 的整数或半整数")
        self._init_empty(size)
        root = self.root
        root.props["KM"] = ["%g" % komi_value]
        if black:
            root.props["PB"] = [black]
        if white:
            root.props["PW"] = [white]
        if rules:
            root.props["RU"] = [rules]
        kr = (ko_rule or "").strip().lower()
        if kr not in KO_RULES:
            kr = ko_rule_from_rules(rules) if rules else "positional"
        root.props["KO"] = [kr]
        if handicap and int(handicap) >= 2:
            pts = handicap_points(size, int(handicap))
            root.props["HA"] = [str(int(handicap))]
            root.props["AB"] = [vertex_to_sgf(p) for p in pts]
        # 规范属性顺序
        old = root.props
        new = {}
        for k in self._ROOT_ORDER:
            if k in old:
                new[k] = old[k]
        for k, v in old.items():
            if k not in new:
                new[k] = v
        root.props = new
        return self

    def load_sgf(self, text):
        g = Game.from_sgf(text)
        self.root, self.size, self.current, self._next_id = g.root, g.size, g.current, g._next_id
        return self

    def to_sgf(self):
        return sgf.stringify(self.root) + "\n"

    # -- 现状 ------------------------------------------------------------
    def state_dict(self):
        board, meta = self.replay()
        size = self.size
        path = self.path()
        cur = self.current

        ply = 0
        branches = []
        for i, nd in enumerate(path):
            if self._move_of(nd) is not None:
                ply += 1
            if len(nd.children) <= 1:
                continue  # 只有 >1 个子节点才是真正的分支点
            nxt = path[i + 1] if i + 1 < len(path) else None
            alts = []
            for ch in nd.children:
                if ch is nxt:
                    continue
                cm = self._move_of(ch)
                if cm is None:
                    continue
                c, xy = cm
                alts.append({"id": ch.id, "color": c, "coord": vertex_to_human(xy, size)})
            if alts:
                branches.append({"node_id": nd.id, "ply": ply, "alts": alts})

        nodes = bps = 0
        for nd in self.root.walk():
            nodes += 1
            if len(nd.children) > 1:
                bps += 1

        info = {}
        for k in ("PB", "PW", "BR", "WR", "KM", "HA", "RE", "DT", "EV", "GN", "RU", "AP"):
            v = self.root.get(k)
            if v:
                info[k] = v

        path_moves = []
        n = 0
        for nd in path:
            mv = self._move_of(nd)
            if mv is None:
                continue
            n += 1
            c, xy = mv
            path_moves.append({"id": nd.id, "n": n, "color": c,
                               "coord": vertex_to_human(xy, size),
                               "comment": nd.get("C") or ""})

        kids = []
        for ch in cur.children:
            cm = self._move_of(ch)
            if cm is None:
                continue
            c, xy = cm
            kids.append({"id": ch.id, "color": c, "coord": vertex_to_human(xy, size)})

        return {
            "size": size,
            "board": [row[:] for row in board.grid],
            "turn": "b" if meta["turn"] == BLACK else "w",
            "move_number": meta["move_no"],
            "last_move": None if meta["last"] is None else
                {"color": meta["last"]["color"], "coord": meta["last"]["coord"]},
            "captures": {"black": meta["captures"][BLACK], "white": meta["captures"][WHITE]},
            "ko": vertex_to_human(board.ko, size) if board.ko else None,
            "ko_rule": self.ko_rule,
            "current_node_id": cur.id,
            "current_comment": cur.get("C") or "",
            "path": path_moves,
            "children": kids,
            "branches": branches,
            "stats": {"nodes": nodes, "branch_points": bps},
            "game_info": info,
            "game_over": bool(self.root.get("RE")),
            "tree": self.tree_json(),
        }

    def tree_json(self):
        def visit(nd, ply):
            mv = self._move_of(nd)
            color = coord = None
            if mv is not None:
                color, xy = mv
                coord = vertex_to_human(xy, self.size)
                ply = ply + 1
            return {
                "id": nd.id,
                "color": color,
                "coord": coord,
                "ply": ply,
                "hasComment": bool(nd.get("C")),
                "children": [visit(c, ply) for c in nd.children],
            }

        return visit(self.root, 0)
