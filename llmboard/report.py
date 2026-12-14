"""文本渲染: 棋盘矩阵 / 现状快照 / 棋谱树 / 引擎分析结果。

所有函数接收「现状字典」(state dict, 与 HTTP API 返回同构), 便于
命令行与 GUI 共用一套数据结构。
"""

__all__ = ["matrix_lines", "format_matrix", "format_state", "format_tree",
           "format_analyze", "format_move_result"]

CN = {"b": "黑", "w": "白"}
SYM = {"b": "●", "w": "○"}
KO_CN = {"simple": "简单劫", "positional": "位置超级劫", "situational": "局面超级劫"}


def matrix_lines(grid, size, fmt="xo", labels=True, spaced=True):
    """棋盘文本行。fmt: 'xo' → X/O/. ; 'num' → 1/2/0。"""
    if fmt == "num":
        chars = {0: "0", 1: "1", 2: "2"}
    elif fmt == "abc":
        chars = {0: ".", 1: "B", 2: "W"}
    else:
        chars = {0: ".", 1: "X", 2: "O"}
    letters = "ABCDEFGHJKLMNOPQRST"
    lines = []
    if labels:
        if spaced:
            lines.append("    " + " ".join(letters[:size]))
        else:
            lines.append("    " + "".join(letters[:size]))
    for y in range(size):
        row = grid[y]
        if spaced:
            body = " ".join(chars[v] for v in row)
        else:
            body = "".join(chars[v] for v in row)
        lines.append(f"{size - y:>2}  {body}" if labels else body)
    return lines


def format_matrix(grid, size, fmt="xo", labels=True, spaced=True):
    return "\n".join(matrix_lines(grid, size, fmt, labels, spaced))


def format_state(st, file=None, version=None, updated=None):
    """现状快照: 供命令行显示与 board_state.txt 落盘。"""
    size = st["size"]
    turn = CN.get(st["turn"], "?")
    lines = []
    lines.append("=== LLM 棋盘 · 现状 ===")
    meta = []
    if file:
        meta.append(f"文件: {file}")
    if version is not None:
        meta.append(f"版本: {version}")
    if updated:
        meta.append(f"更新: {updated}")
    if meta:
        lines.append("   ".join(meta))
    game = st.get("game") or {}
    if game.get("id"):
        title = game.get("title") or ""
        lines.append("对局ID: " + str(game["id"]) + (f" ({title})" if title else "")
                     + (" · 默认盘" if game.get("default") else ""))
    lines.append("")

    last = st.get("last_move")
    last_txt = f"{CN.get(last['color'], '?')} {last['coord']}" if last else "(无)"
    lines.append(f"手数: {st['move_number']}    轮到: {turn}棋 ({st['turn'].upper()})    最后一步: {last_txt}")
    caps = st.get("captures") or {}
    ko = st.get("ko") or "无"
    lines.append(f"提子: 黑方提 {caps.get('black', 0)} 子 / 白方提 {caps.get('white', 0)} 子    劫禁着点: {ko}")

    info = st.get("game_info") or {}
    g = []
    if info.get("PB"):
        g.append(f"黑={info['PB']}")
    if info.get("PW"):
        g.append(f"白={info['PW']}")
    if info.get("KM"):
        g.append(f"贴目={info['KM']}")
    if info.get("RU"):
        g.append(f"规则={info['RU']}")
    kr = st.get("ko_rule")
    if kr:
        g.append(f"劫规则={KO_CN.get(kr, kr)}")
    g.append(f"结果={info.get('RE') or '(进行中)'}")
    lines.append("对局: " + "  ".join(g))
    lines.append("")

    path = st.get("path") or []
    if path:
        lines.append(f"当前手顺 (共 {st['move_number']} 手):")
        for mv in path:
            mark = " ← 当前" if mv["n"] == st["move_number"] else ""
            lines.append(f"  {mv['n']:>3}. {CN.get(mv['color'], '?')} {mv['coord']}{mark}")
    else:
        lines.append("当前手顺: (棋谱为空/尚未落子)")
    lines.append("")

    branches = st.get("branches") or []
    stats = st.get("stats") or {}
    if branches:
        lines.append("分支情况 (当前路线上可选的替代变化):")
        for br in branches:
            alts = " / ".join(f"{CN.get(a['color'], '?')} {a['coord']}" for a in br["alts"])
            lines.append(f"  - 第 {br['ply']} 手后: 另有 {len(br['alts'])} 个变化 → {alts}")
    else:
        lines.append("分支情况: 当前路线上无分支")
    if stats:
        lines.append(f"  (全谱统计: {stats.get('nodes', '?')} 个节点 / {stats.get('branch_points', '?')} 个分支点)")
    lines.append("")

    comment = (st.get("current_comment") or "").strip()
    if comment:
        lines.append("当前节点注释:")
        for cl in comment.splitlines():
            lines.append("  " + cl)
        lines.append("")

    lines.append(f"棋盘 {size}x{size} (X=黑 O=白 .=空; 上为第{size}线, 列 A-T 跳过 I):")
    lines.extend(matrix_lines(st["board"], size, "xo", labels=True, spaced=True))
    lines.append("")
    lines.append("提示: 落子 `python board.py move <坐标>`; 纯矩阵 `python board.py matrix --plain`")
    return "\n".join(lines)


def format_tree(st, max_rows=400):
    """棋谱树文本大纲: 主分支竖排, 变体缩进。"""
    lines = []
    counter = [0]

    def walk(node, depth):
        if counter[0] >= max_rows:
            return
        counter[0] += 1
        if node.get("color") is None:
            lines.append("[根节点] 初始局面")
            for ch in node.get("children", []):
                walk(ch, 0)
            return
        sym = SYM.get(node["color"], "?")
        pad = " " * (4 * depth)
        mark = "  *" if node.get("hasComment") else ""
        if node.get("id") == st.get("current_node_id"):
            mark += "  ← 当前"
        lines.append(f"{pad}{node['ply']:>3} {sym} {node['coord']}{mark}")
        kids = node.get("children", [])
        if len(kids) > 1:
            lines.append(f"{pad}     └ 分岔: 共 {len(kids)} 种走法")
        for i, ch in enumerate(kids):
            walk(ch, depth if i == 0 else depth + 1)

    walk(st["tree"], 0)
    if counter[0] >= max_rows:
        lines.append(f"... (超过 {max_rows} 行截断)")
    return "\n".join(lines)


def format_move_result(play, st=None):
    """落子确认信息。play 为 play() 的返回; st 为落子后的现状 (可省)。"""
    first = f"[OK] {CN.get(play.get('color'), '?')} {play.get('coord')} 落子"
    if play.get("navigated"):
        first = f"[跟随] 已跳转到既有的 {CN.get(play.get('color'), '?')} {play.get('coord')} 变化"
    elif play.get("new_variation"):
        first = f"[新分支] {CN.get(play.get('color'), '?')} {play.get('coord')} 创建了新的变化"
    out = [first]
    if st:
        caps = st.get("captures") or {}
        out.append(f"     第 {st.get('move_number')} 手 · 轮到 {CN.get(st.get('turn'), '?')}棋 · "
                   f"提子 黑{caps.get('black', 0)}/白{caps.get('white', 0)} · "
                   f"劫 {st.get('ko') or '无'}")
    return "\n".join(out)


def format_analyze(an, top=8, show_pv=12):
    """KataGo 分析结果渲染。an 为 katago.analyze() 的返回字典。"""
    if not an or not an.get("ok"):
        msg = (an or {}).get("error") or "引擎不可用"
        return f"[分析不可用] {msg}"
    lines = []
    eng = an.get("engine", "KataGo")
    lines.append(f"=== KataGo 分析 ({eng}) ===")
    turn = CN.get(an.get("turn"), "?")
    root = an.get("root") or {}
    wr = root.get("winrate")
    sl = root.get("score_lead")
    if wr is not None:
        lines.append(f"当前轮次: {turn}棋    {turn}方胜率: {wr * 100:.1f}%    目差({turn}方视角): {sl:+.1f}")
    moves = an.get("moves") or []
    if moves:
        lines.append(f"候选落子 (前 {min(top, len(moves))} 个):")
        for i, m in enumerate(moves[:top], 1):
            pvs = " ".join((m.get("pv") or [])[:show_pv])
            lines.append(f"  {i:>2}. {m['move']:<4} 胜率 {m['winrate'] * 100:5.1f}%  "
                         f"目差 {m.get('score_lead', 0):+5.1f}  访问 {m.get('visits', 0):>6}   PV: {pvs}")
    el = an.get("elapsed")
    if el is not None:
        lines.append(f"(用时 {el:.1f}s, 访问 {an.get('visits', '?')})")
    return "\n".join(lines)
