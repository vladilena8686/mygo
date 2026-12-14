#!/usr/bin/env python3
"""Scan bank topics for unambiguous eyespace geometry (empty region,
<=6 pts, >=90% single-colour neighbours). Prints geometry classification."""
import json, sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO))
from llmboard import sgf as sgfmod  # noqa
from llmboard.game import Board, BLACK, sgf_to_vertex, vertex_to_human  # noqa
from llmboard.life_rules import empty_regions  # noqa

BANK = REPO / ".llmboard" / "golaxy-workbook" / "problems"
TOPICS = sys.argv[1:] or ["直四和弯四", "直三和弯三", "丁四和方四"]


def classify(pts):
    pts = sorted(pts)
    xs, ys = {p[0] for p in pts}, {p[1] for p in pts}
    n = len(pts)
    if len(xs) == 1 or len(ys) == 1:
        return f"straight-{n}"
    if n == 3:
        return "bent-3"
    if n == 4 and len(xs) == 2 and len(ys) == 2:
        return "square-2x2"
    if n == 4:
        rows, cols = Counter(p[1] for p in pts), Counter(p[0] for p in pts)
        long_row = [k for k, v in rows.items() if v == 3]
        long_col = [k for k, v in cols.items() if v == 3]
        if long_row:
            stem = [p for p in pts if p[1] != long_row[0]][0]
            return "pyramid-T" if stem[0] == sorted(p[0] for p in pts if p[1] == long_row[0])[1] else "bent-4-L(col)"
        stem = [p for p in pts if p[0] != long_col[0]][0]
        return "pyramid-T" if stem[1] == sorted(p[1] for p in pts if p[0] == long_col[0])[1] else "bent-4-L(row)"
    return f"{n}pts-other"


for topic in TOPICS:
    found = Counter()
    examples = {}
    for p in sorted(BANK.rglob("question-*.json")):
        try:
            prob = json.loads(p.read_text(encoding="utf-8"))
            if prob.get("topic") != topic:
                continue
            sroot = sgfmod.parse_one(prob["sgf"])
            size = int(sroot.props.get("SZ", ["19"])[0])
            board = Board(size)
            for prop, col in (("AB", BLACK), ("AW", 2)):
                for v in sroot.props.get(prop, []):
                    xy = sgf_to_vertex(v, size)
                    if xy:
                        board.place(col, xy[0], xy[1])
            for region in empty_regions(board):
                if len(region) > 6:
                    continue
                neigh = Counter()
                for x, y in region:
                    for nx, ny in board.neighbors(x, y):
                        if (nx, ny) not in region:
                            neigh[board.grid[ny][nx]] += 1
                tot = sum(neigh.values())
                if not tot:
                    continue
                dom, dn = neigh.most_common(1)[0]
                if dom == 0 or dn / tot < 0.9:
                    continue
                g = classify(sorted(region))
                found[g] += 1
                examples.setdefault(g, (str(p.relative_to(BANK)), prob["id"], prob.get("question"), [vertex_to_human(pt, size) for pt in sorted(region)], prob.get("answers")))
        except Exception:
            continue
    print(f"== {topic}: {dict(found)}")
    for g, ex in sorted(examples.items()):
        print(f"  {g}: {ex}")
