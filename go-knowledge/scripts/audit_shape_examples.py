#!/usr/bin/env python3
"""Classify eyespaces in shape examples via empty_regions (life_rules):
regions <=8 pts whose stone neighbours are >=80% one colour."""
import json, sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent
sys.path.insert(0, str(REPO))
from llmboard import sgf as sgfmod  # noqa
from llmboard.game import Board, BLACK, WHITE, EMPTY, sgf_to_vertex, vertex_to_human  # noqa
from llmboard.life_rules import empty_regions  # noqa

TARGETS = ["ex.pyramid_square_four.golaxy_16k_004_001", "ex.straight_bent_four.golaxy_4k_001_001",
           "ex.straight_bent_three.golaxy_5k_001_001", "ex.bent_four_corner.golaxy_2k_001_001"]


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
        rows = Counter(p[1] for p in pts)
        cols = Counter(p[0] for p in pts)
        # T/pyramid: a line of 3 plus stem from the middle; bent/L: stem from an end; dogleg: 2+2 offset rows
        if sorted(rows.values()) == [1, 3] or sorted(cols.values()) == [1, 3]:
            return f"4pt-3+1 rows={dict(rows)} cols={dict(cols)} -> {'pyramid(T)' if max(rows.values())==3 and cols.get(sorted(cols)[0])!=3 else 'bent-L/check'}"
        return f"4pt-other rows={dict(rows)} cols={dict(cols)}"
    return f"{n}pts rows={dict(Counter(p[1] for p in pts))}"


exs = {e["example_id"]: e for e in [json.loads(l) for l in (ROOT / "data" / "examples.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]}
for eid in TARGETS:
    ex = exs[eid]
    root = sgfmod.parse_one(ex["sgf"])
    size = ex["board_size"]
    board = Board(size)
    for prop, col in (("AB", BLACK), ("AW", WHITE)):
        for v in root.props.get(prop, []):
            xy = sgf_to_vertex(v, size)
            board.place(col, xy[0], xy[1])
    print("==", eid, "related:", ex["related_concepts"])
    for region in empty_regions(board):
        if len(region) > 8:
            continue
        neigh = Counter()
        for x, y in region:
            for nx, ny in board.neighbors(x, y):
                if (nx, ny) not in region:
                    neigh[board.grid[ny][nx]] += 1
        total = sum(neigh.values())
        if not total:
            continue
        dom_color, dom_n = neigh.most_common(1)[0]
        if dom_color == EMPTY or dom_n / total < 0.8:
            continue
        pts = sorted(region)
        print(f"  eyespace n={len(pts)} surround={'B' if dom_color==BLACK else 'W'} ({dom_n}/{total}) geom={classify(pts)} coords={[vertex_to_human(p, size) for p in pts]}")
