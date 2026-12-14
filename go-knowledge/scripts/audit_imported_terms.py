#!/usr/bin/env python3
"""Audit imported problem_bank examples: render setup board (cropped),
replay main line, report per-move captures and final chain liberty counts
for stones touched by the last moves. Read-only diagnostic."""
import json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent
sys.path.insert(0, str(REPO))
from llmboard import sgf as sgfmod  # noqa
from llmboard.game import Board, BLACK, WHITE, sgf_to_vertex, vertex_to_human  # noqa

exs = [json.loads(l) for l in (ROOT / "data" / "examples.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
concepts = {c["concept_id"]: c for c in [json.loads(l) for l in (ROOT / "data" / "concepts.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]}

for ex in exs:
    if ex["source_type"] != "problem_bank":
        continue
    root = sgfmod.parse_one(ex["sgf"])
    size = ex["board_size"]
    board = Board(size)
    pts = []
    for prop, color in (("AB", BLACK), ("AW", WHITE)):
        for v in root.props.get(prop, []):
            xy = sgf_to_vertex(v, size)
            board.place(color, xy[0], xy[1])
            pts.append(xy)
    moves = []
    for node in root.walk():
        if node is root:
            continue
        for prop, col in (("B", BLACK), ("W", WHITE)):
            for v in node.props.get(prop, []):
                moves.append((col, v, sgf_to_vertex(v, size)))
    caps = []
    for col, v, xy in moves:
        got = board.play(col, xy[0], xy[1])
        caps.append(len(got))
        pts.append(xy)
    # cropped render
    xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
    x0, x1 = max(0, min(xs) - 1), min(size - 1, max(xs) + 1)
    y0, y1 = max(0, min(ys) - 1), min(size - 1, max(ys) + 1)
    # render SETUP only (before moves) for shape inspection: rebuild
    b2 = Board(size)
    for prop, color in (("AB", BLACK), ("AW", WHITE)):
        for v in root.props.get(prop, []):
            xy = sgf_to_vertex(v, size)
            b2.place(color, xy[0], xy[1])
    lines = []
    for y in range(y0, y1 + 1):
        row = ""
        for x in range(x0, x1 + 1):
            c = b2.grid[y][x]
            row += "X" if c == BLACK else ("O" if c == WHITE else ".")
        lines.append(f"y{y} {row}")
    print("=" * 80)
    print(ex["example_id"], "| concepts:", ex["related_concepts"])
    print("Q:", ex["initial_position"]["description_zh"])
    print("setup crop (X=black O=white):")
    print("\n".join(lines))
    print("moves:", [(("B" if c == BLACK else "W"), vertex_to_human(xy, size)) for c, v, xy in moves], "caps:", caps)
    for cid in ex["related_concepts"]:
        c = concepts[cid]
        print(f"DEF {cid}: {c['definition_zh'][:90]}...")
