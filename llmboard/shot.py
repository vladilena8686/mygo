"""棋盘截图渲染: PNG (Pillow) 优先, 无 Pillow 环境降级 SVG。

供 board.py shot 命令调用; 目的是让多模态 LLM (harness 里的对话模型)
直接"看图"理解局面, 而不是只读文本矩阵。

输出约定:
    shots/latest.png   每次覆盖, 提示词里写死这个路径
    shots/第NNN手.png  --keep 时按手数存档
"""

from html import escape
import shutil
from pathlib import Path

LETTERS = "ABCDEFGHJKLMNOPQRST"
WOOD = (219, 178, 122)
BG = (242, 235, 220)
LINE = (70, 45, 20)
BLACK = (25, 25, 25)
WHITE = (246, 246, 246)
RED = (200, 30, 30)
CN_TURN = {"b": "黑", "w": "白"}
CN_STONE = {"b": "●", "w": "○"}


def _star_points(size):
    if size == 19:
        e, m = 3, 9
    elif size == 13:
        e, m = 3, 6
    elif size == 9:
        e, m = 2, 4
    else:
        return []
    edge = size - 1 - e
    pts = {(e, e), (e, m), (e, edge),
           (m, e), (m, m), (m, edge),
           (edge, e), (edge, m), (edge, edge)}
    if size % 2 == 0 or m == e:
        return {p for p in pts if p[0] in (e, edge) or p[1] in (e, edge)}
    return pts


def _title(st):
    info = st.get("game_info") or {}
    caps = st.get("captures") or {}
    pb = info.get("PB") or "黑方"
    pw = info.get("PW") or "白方"
    parts = [f"第 {st.get('move_number', 0)} 手 | 轮到 {CN_TURN.get(st.get('turn'), '?')}棋",
             f"提子 黑{caps.get('black', 0)}/白{caps.get('white', 0)}"]
    if st.get("ko"):
        parts.append(f"劫: {st['ko']}")
    parts.append(f"{CN_STONE.get('b')} {pb}  {CN_STONE.get('w')} {pw}")
    return "   ".join(parts)


def _iter_stones(st):
    """yield (x, y, color01) —— color: 1 黑 2 白。"""
    grid = st.get("board") or []
    for y, row in enumerate(grid):
        for x, v in enumerate(row):
            if v:
                yield x, y, int(v)


def _last_xy(st):
    last = st.get("last_move")
    if not last or not last.get("coord"):
        return None
    return _from_human(last["coord"], st["size"])


def _ko_xy(st):
    ko = st.get("ko")
    if not ko:
        return None
    return _from_human(str(ko), st["size"])


def _from_human(coord, size):
    c = str(coord).strip().upper()
    if len(c) < 2:
        return None
    x = LETTERS.find(c[0])
    try:
        row = int(c[1:])
    except ValueError:
        return None
    if x < 0 or not (1 <= row <= size):
        return None
    return x, size - row


# ============================================================ PNG (Pillow)

def _layout(size):
    """Board axes have different origins because the title sits above the grid."""
    cell = 40 if size <= 13 else 36
    margin, title = 46, 42
    span = cell * (size - 1)
    left, top = margin, title + margin
    return {"cell": cell, "width": 2 * margin + span, "height": title + 2 * margin + span,
            "title": title, "left": left, "top": top,
            "right": left + span, "bottom": top + span, "pad": cell * .7,
            "label_left": left - margin * .72, "label_right": left + span + margin * .72,
            "label_top": top - margin * .75, "label_bottom": top + span + margin * .75}


def _render_png(st, path):
    from PIL import Image, ImageDraw, ImageFont

    size = st["size"]
    layout = _layout(size)
    cell, title = layout["cell"], layout["title"]
    img = Image.new("RGB", (layout["width"], layout["height"]), BG)
    d = ImageDraw.Draw(img)

    def font(sz):
        # 中文标题必须用含 CJK 字形的字体, arial 会画成方块
        for name in ("msyh.ttc", "simhei.ttf", "simsun.ttc",
                     "arial.ttf", "segoeui.ttf", "DejaVuSans.ttf"):
            try:
                return ImageFont.truetype(name, sz)
            except OSError:
                continue
        return ImageFont.load_default()

    f_big, f_small = font(18), font(15)

    # 标题条
    d.rectangle([0, 0, layout["width"], title - 6], fill=(52, 52, 52))
    d.text((14, 8), _title(st), fill=(255, 255, 255), font=f_big)

    # 木色棋盘
    bx, by = layout["left"], layout["top"]
    right, bottom, pad = layout["right"], layout["bottom"], layout["pad"]
    d.rectangle([bx - pad, by - pad, right + pad, bottom + pad], fill=WOOD)

    # 网格
    for i in range(size):
        x = bx + cell * i
        y = by + cell * i
        d.line([x, by, x, bottom], fill=LINE, width=2)
        d.line([bx, y, right, y], fill=LINE, width=2)

    # 星位
    for sx, sy in _star_points(size):
        cx, cy = bx + cell * sx, by + cell * sy
        r = 4
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=LINE)

    # 劫禁着点 (红×)
    ko = _ko_xy(st)
    if ko:
        kx, ky = bx + cell * ko[0], by + cell * ko[1]
        r = cell * 0.28
        d.line([kx - r, ky - r, kx + r, ky + r], fill=RED, width=5)
        d.line([kx - r, ky + r, kx + r, ky - r], fill=RED, width=5)

    # 棋子
    rad = cell * 0.47
    for x, y, c in _iter_stones(st):
        cx, cy = bx + cell * x, by + cell * y
        fill = BLACK if c == 1 else WHITE
        edge = LINE if c == 2 else (0, 0, 0)
        d.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], fill=fill, outline=edge, width=2)

    # 最后一手 (红环)
    last = _last_xy(st)
    if last:
        cx, cy = bx + cell * last[0], by + cell * last[1]
        r2 = rad * 0.62
        color = WHITE if (st.get("last_move") or {}).get("color") == "b" else RED
        d.ellipse([cx - r2, cy - r2, cx + r2, cy + r2], outline=color, width=4)

    # 坐标标签
    for i in range(size):
        x = bx + cell * i
        for ty in (layout["label_top"], layout["label_bottom"]):
            d.text((x, ty), LETTERS[i], fill=LINE, font=f_small, anchor="mm")
    for j in range(size):
        y = by + cell * j
        num = str(size - j)
        for tx in (layout["label_left"], layout["label_right"]):
            d.text((tx, y), num, fill=LINE, font=f_small, anchor="mm")

    img.save(path)


# ============================================================ SVG (降级)

def _render_svg(st, path):
    size = st["size"]
    layout = _layout(size)
    cell, title = layout["cell"], layout["title"]
    bx, by = layout["left"], layout["top"]
    right, bottom, pad = layout["right"], layout["bottom"], layout["pad"]
    W, H = layout["width"], layout["height"]

    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
             f'viewBox="0 0 {W} {H}">',
             f'<rect width="{W}" height="{H}" fill="rgb{BG}"/>',
             f'<rect x="0" y="0" width="{W}" height="{title - 6}" fill="#343434"/>',
             f'<text x="14" y="27" fill="#fff" font-size="17" '
             f'font-family="sans-serif">{escape(_title(st))}</text>',
             f'<rect x="{bx - pad}" y="{by - pad}" width="{right - bx + 2 * pad}" '
             f'height="{bottom - by + 2 * pad}" fill="rgb{WOOD}"/>']

    for i in range(size):
        x, y = bx + cell * i, by + cell * i
        parts.append(f'<line x1="{x}" y1="{by}" x2="{x}" y2="{bottom}" stroke="rgb{LINE}" stroke-width="2"/>')
        parts.append(f'<line x1="{bx}" y1="{y}" x2="{right}" y2="{y}" stroke="rgb{LINE}" stroke-width="2"/>')

    for sx, sy in _star_points(size):
        cx, cy = bx + cell * sx, by + cell * sy
        parts.append(f'<circle cx="{cx}" cy="{cy}" r="4" fill="rgb{LINE}"/>')

    ko = _ko_xy(st)
    if ko:
        kx, ky = bx + cell * ko[0], by + cell * ko[1]
        r = cell * 0.28
        parts.append(f'<path d="M{kx - r} {ky - r} L{kx + r} {ky + r} '
                     f'M{kx - r} {ky + r} L{kx + r} {ky - r}" stroke="rgb{RED}" '
                     f'stroke-width="5"/>')

    rad = cell * 0.47
    for x, y, c in _iter_stones(st):
        cx, cy = bx + cell * x, by + cell * y
        fill = "#191919" if c == 1 else "#f6f6f6"
        edge = "rgb{0}".format(LINE) if c == 2 else "#000"
        parts.append(f'<circle cx="{cx}" cy="{cy}" r="{rad:.1f}" fill="{fill}" '
                     f'stroke="{edge}" stroke-width="2"/>')

    last = _last_xy(st)
    if last:
        cx, cy = bx + cell * last[0], by + cell * last[1]
        col = "#f6f6f6" if (st.get("last_move") or {}).get("color") == "b" else "rgb{}".format(RED)
        parts.append(f'<circle cx="{cx}" cy="{cy}" r="{rad * 0.62:.1f}" fill="none" '
                     f'stroke="{col}" stroke-width="4"/>')

    for i in range(size):
        x = bx + cell * i
        for ty in (layout["label_top"], layout["label_bottom"]):
            parts.append(f'<text x="{x}" y="{ty}" fill="rgb{LINE}" font-size="14" '
                         f'text-anchor="middle" dominant-baseline="central" '
                         f'font-family="sans-serif">{LETTERS[i]}</text>')
    for j in range(size):
        y = by + cell * j
        num = size - j
        for tx in (layout["label_left"], layout["label_right"]):
            parts.append(f'<text x="{tx}" y="{y}" fill="rgb{LINE}" font-size="14" '
                         f'text-anchor="middle" dominant-baseline="central" '
                         f'font-family="sans-serif">{num}</text>')

    parts.append("</svg>")
    Path(path).write_text("\n".join(parts), encoding="utf-8")


# ============================================================ 入口

def render(st, root, out=None, keep=False, force_svg=False):
    """渲染截图。返回写入的文件路径。"""
    root = Path(root)
    shots = root / "shots"
    shots.mkdir(parents=True, exist_ok=True)

    fmt = "svg" if force_svg else "png"
    if fmt == "png":
        try:
            import PIL  # noqa: F401
        except ImportError:
            fmt = "svg"

    latest = str(Path(out).resolve()) if out else str(shots / f"latest.{fmt}")
    (renderer := _render_png if fmt == "png" else _render_svg)(st, latest)
    if keep:
        n = st.get("move_number", 0)
        archive = shots / f"第{n:03d}手.{fmt}"
        shutil.copyfile(latest, archive)
    return latest
