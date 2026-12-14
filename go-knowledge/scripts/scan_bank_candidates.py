#!/usr/bin/env python3
"""Scan local GoLX bank for a topic; replay solution main lines; report
candidates ranked by (total captures desc, moves desc). Read-only."""
import json, sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO))
from llmboard import sgf as sgfmod  # noqa
from llmboard.game import Board, BLACK, WHITE, sgf_to_vertex  # noqa

BANK = REPO / ".llmboard" / "golaxy-workbook" / "problems"
TOPICS = sys.argv[1:] or ["枷吃", "抱吃", "滚打包收", "简单对杀", "宽征"]


def main_line(root):
    moves, node = [], root
    while node.children:
        node = node.children[0]
        for prop, col in (("B", BLACK), ("W", WHITE)):
            for v in node.props.get(prop, []):
                moves.append((col, v))
    return moves


for topic in TOPICS:
    cands = []
    for p in BANK.rglob("question-*.json"):
        try:
            prob = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if prob.get("topic") != topic:
            continue
        try:
            sroot = sgfmod.parse_one(prob["sgf"])
            size = int(sroot.props.get("SZ", ["19"])[0])
            board = Board(size)
            for prop, col in (("AB", BLACK), ("AW", WHITE)):
                for v in sroot.props.get(prop, []):
                    xy = sgf_to_vertex(v, size)
                    if xy:
                        board.place(col, xy[0], xy[1])
            sol = sgfmod.parse_one(prob["solution_sgf"])
            moves = main_line(sol)
            caps, ok = [], True
            for col, v in moves:
                xy = sgf_to_vertex(v, size)
                if xy is None:
                    ok = False; break
                try:
                    caps.append(len(board.play(col, xy[0], xy[1])))
                except ValueError:
                    ok = False; break
            if ok:
                cands.append((sum(caps), len(moves), str(p.relative_to(BANK)), prob["id"], caps, prob.get("answers"), prob.get("question")))
        except Exception as e:
            continue
    cands.sort(reverse=True)
    print(f"== {topic}: {len(cands)} replayable, top5:")
    for total, n, rel, pid, caps, ans, q in cands[:5]:
        print(f"  total_caps={total} moves={n} {rel} ans={ans} caps={caps} Q={q}")
