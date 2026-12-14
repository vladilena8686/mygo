"""SGF (Smart Game Format) 解析与序列化 —— 纯标准库实现。

参考:
- SabakiHQ/sgf     节点结构 {id, data, parentId, children} 与 token 化解析思路
- sgfmill (Python) 容错与简单文本/文本类型的处理策略
- SGF FF[4] 规范   https://www.red-bean.com/sgf/

支持:
- 树与变体 (;..(..)(..)), 多值属性 AB[aa][bb], 属性值转义 \\] \\\\ 与软换行
- 输出为可读的多行 SGF (主分支竖排, 变体缩进)
"""

__all__ = ["Node", "parse", "parse_one", "stringify", "escape"]

_UPPER = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
_WS = " \t\r\n"


class Node:
    """棋谱树节点。props: {属性名: [值, ...]}, 空字符串值表示 pass 等。"""

    __slots__ = ("id", "props", "parent", "children")

    def __init__(self, nid, props=None):
        self.id = nid
        self.props = dict(props) if props else {}
        self.parent = None
        self.children = []

    # -- 属性 ------------------------------------------------------------
    def get(self, key, default=None):
        vs = self.props.get(key)
        if not vs:
            return default
        return vs[0]

    def set(self, key, value):
        if value is None:
            self.props.pop(key, None)
        else:
            self.props[key] = [value]

    def add(self, key, value):
        self.props.setdefault(key, []).append(value)

    # -- 树 --------------------------------------------------------------
    def is_root(self):
        return self.parent is None

    def walk(self):
        """先序遍历整棵子树。"""
        yield self
        for c in self.children:
            yield from c.walk()

    def path(self):
        """从根到本节点的列表。"""
        out = []
        cur = self
        while cur is not None:
            out.append(cur)
            cur = cur.parent
        out.reverse()
        return out

    def __repr__(self):
        keys = ",".join(self.props.keys())
        return f"<Node #{self.id} [{keys}] children={len(self.children)}>"


# ---------------------------------------------------------------- 解析 ---

def parse(text):
    """解析 SGF 文本, 返回根节点列表 (一个文件可含多局)。容错: 跳过无法识别的内容。"""
    trees = []
    state = {"next": 0}
    i, n = 0, len(text)
    while i < n:
        if text[i] == "(":
            root, i = _parse_tree(text, i, state, None)
            if root is not None:
                trees.append(root)
        else:
            i += 1
    return trees


def parse_one(text):
    trees = parse(text)
    if not trees:
        raise ValueError("SGF 内容为空或无法解析")
    return trees[0]


def _parse_tree(text, i, state, parent):
    """text[i] == '('; 返回 (本棵树首节点, 新位置)。"""
    i += 1
    n = len(text)
    tree_root = None
    seq_last = None
    while i < n:
        c = text[i]
        if c in _WS:
            i += 1
        elif c == ";":
            i += 1
            node = Node(state["next"])
            state["next"] += 1
            i = _parse_props(text, i, node.props)
            if tree_root is None:
                tree_root = node
                if parent is not None:
                    node.parent = parent
                    parent.children.append(node)
            else:
                node.parent = seq_last
                seq_last.children.append(node)
            seq_last = node
        elif c == "(":
            # 变体: 挂到当前序列最后一个节点上
            if seq_last is None:
                _sub, i = _parse_tree(text, i, state, None)  # 空变体, 忽略
            else:
                _sub, i = _parse_tree(text, i, state, seq_last)
        elif c == ")":
            return tree_root, i + 1
        else:
            i += 1  # 容错: 跳过杂字符
    return tree_root, i


def _parse_props(text, i, props):
    """解析 属性名[值][值]... 序列, 写入 props。"""
    n = len(text)
    while True:
        while i < n and text[i] in _WS:
            i += 1
        if i >= n or text[i] not in _UPPER:
            return i
        j = i
        while j < n and text[j] in _UPPER:
            j += 1
        ident = text[i:j]
        k = j
        vals = []
        while True:
            while k < n and text[k] in _WS:
                k += 1
            if k < n and text[k] == "[":
                val, k = _parse_value(text, k)
                vals.append(val)
            else:
                break
        if vals:
            props.setdefault(ident, []).extend(vals)
        else:
            return k  # 畸形属性 (无值), 避免死循环
        i = k


def _parse_value(text, i):
    """text[i] == '['; 解析到配对的 ']', 处理转义与软换行。"""
    i += 1
    n = len(text)
    out = []
    while i < n:
        c = text[i]
        if c == "\\":
            i += 1
            if i >= n:
                break
            nc = text[i]
            if nc == "\n":
                pass  # 软换行: 删除
            elif nc == "\r":
                if i + 1 < n and text[i + 1] == "\n":
                    i += 1
            else:
                out.append(nc)  # 转义字符按字面保留
            i += 1
        elif c == "]":
            return "".join(out), i + 1
        else:
            out.append(c)
            i += 1
    return "".join(out), i


# -------------------------------------------------------------- 序列化 ---

def escape(value):
    """转义属性值中的 \\ 和 ]。"""
    return value.replace("\\", "\\\\").replace("]", "\\]")


def _node_text(node):
    parts = []
    for key, vals in node.props.items():
        for v in vals:
            parts.append(f"{key}[{escape(v)}]")
    return ";" + "".join(parts)


def stringify(root, indent="  "):
    """序列化为可读多行 SGF。

    关键语法约束: 变体组 { GameTree } 必须紧跟在序列之后, 并附着于
    **该序列的最后一个节点**。因此当某节点有 >=2 个子节点时, 必须让序列
    在该节点结束, 并把**所有**子节点都写成独立的组; 若采用「首子节点内联、
    其余成组」的写法, 其余组会被错误地挂到首子节点延续链的末尾节点上,
    导致分支信息损坏。
    """

    def group(node, depth):
        """序列化以 node 为首的整棵 GameTree (含括号); depth 为缩进层级。"""
        s = "(" + _node_text(node)
        cur = node
        while True:
            kids = cur.children
            if not kids:
                break
            if len(kids) == 1:
                cur = kids[0]
                s += "\n" + indent * depth + _node_text(cur)
                continue
            for k in kids:
                s += "\n" + indent * (depth + 1) + group(k, depth + 2)
            break
        return s + ")"

    return group(root, 0)
