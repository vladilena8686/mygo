#!/usr/bin/env python3
"""Import SGF examples from the local GoLX workbook problem bank.

Each selected problem provides sgf (setup) + solution_sgf (main line =
first-child path, TE markers) + answers (first move). The import replays
the main line through llmboard.Board.play; a problem is imported only if
every move is legal, and expected_captures are the replayed counts.
Appends to data/examples.jsonl, links concepts' examples[] and adds
demonstrated_by relations. Idempotent by example_id.
"""
import json, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REPO = ROOT.parent
sys.path.insert(0, str(REPO))
from llmboard import sgf as sgfmod  # noqa: E402
from llmboard.game import Board, BLACK, WHITE, sgf_to_vertex, vertex_to_human  # noqa: E402

BANK = REPO / ".llmboard" / "golaxy-workbook" / "problems"

# (bank rel path, example_id, concept_ids, difficulty)
SELECTIONS = [
    ("10k/unit-003/question-001.json", "ex.ladder.golaxy_10k_003_001", ["go.technique.ladder", "go.fundamental.atari"], 2),
    ("2k/unit-003/question-019.json", "ex.ladder_loose.golaxy_2k_003_019", ["go.technique.ladder"], 3),
    ("10k/unit-004/question-001.json", "ex.double_atari.golaxy_10k_004_001", ["go.technique.double_atari", "go.fundamental.atari"], 2),
    ("11k/unit-003/question-007.json", "ex.net.golaxy_11k_003_007", ["go.technique.net"], 3),
    ("15k/unit-002/question-001.json", "ex.men_chi.golaxy_15k_002_001", ["go.technique.men_chi", "go.fundamental.atari"], 2),
    ("16k/unit-007/question-001.json", "ex.connect_and_die.golaxy_16k_007_001", ["go.technique.connect_and_die"], 3),
    ("16k/unit-010/question-013.json", "ex.bao_chi.golaxy_16k_010_013", ["go.technique.bao_chi", "go.fundamental.atari"], 2),
    ("7k/unit-005/question-008.json", "ex.squeeze.golaxy_7k_005_008", ["go.technique.squeeze"], 4),
    ("2k/unit-005/question-014.json", "ex.capturing_race.golaxy_2k_005_014", ["go.fundamental.capturing_race"], 4),
    ("16k/unit-011/question-001.json", "ex.ko_take.golaxy_16k_011_001", ["go.fundamental.ko", "go.fundamental.take_ko"], 2),
    ("16k/unit-004/question-001.json", "ex.pyramid_four.golaxy_16k_004_001", ["go.shape.pyramid_four"], 3),
    ("7k/unit-002/question-001.json", "ex.bent_four.golaxy_7k_002_001", ["go.shape.bent_four"], 2),
    ("7k/unit-001/question-008.json", "ex.straight_three.golaxy_7k_001_008", ["go.shape.straight_three"], 3),
    ("5k/unit-001/question-009.json", "ex.bent_three.golaxy_5k_001_009", ["go.shape.bent_three"], 3),
    ("5k/unit-003/question-001.json", "ex.square_four.golaxy_5k_003_001", ["go.shape.square_four"], 3),
    ("2k/unit-001/question-001.json", "ex.bent_four_corner.golaxy_2k_001_001", ["go.shape.bent_four"], 4),
    ("1d/unit-001/question-001.json", "ex.under_the_stones.golaxy_1d_001_001", ["go.technique.under_the_stones"], 5),
]


def main_line_moves(root):
    moves = []
    node = root
    while node.children:
        node = node.children[0]
        for prop, color in (("B", "black"), ("W", "white")):
            for v in node.props.get(prop, []):
                moves.append((color, v))
    return moves


def build(rel,example_id, concept_ids, difficulty):
    prob = json.loads((BANK / rel).read_text(encoding="utf-8"))
    setup_root = sgfmod.parse_one(prob["sgf"])
    sol_root = sgfmod.parse_one(prob["solution_sgf"]) if prob.get("solution_sgf") else setup_root
    size = int(setup_root.props.get("SZ", ["19"])[0])
    pl = setup_root.props.get("PL", ["B"])[0]
    board = Board(size)
    for prop, color in (("AB", BLACK), ("AW", WHITE)):
        for v in setup_root.props.get(prop, []):
            xy = sgf_to_vertex(v, size)
            board.place(color, xy[0], xy[1])
    moves = main_line_moves(sol_root)
    if not moves:
        return None, f"{rel}: no solution moves"
    seq, caps = [], []
    total = {"black": 0, "white": 0}
    for color, v in moves:
        xy = sgf_to_vertex(v, size)
        if xy is None:
            return None, f"{rel}: pass/illegal vertex {v}"
        try:
            got = board.play(BLACK if color == "black" else WHITE, xy[0], xy[1])
        except ValueError as e:
            return None, f"{rel}: move {v} illegal during replay: {e}"
        caps.append(len(got))
        if got:
            total[color] += len(got)
        seq.append({"color": color, "vertex": v, "note_zh": f"{vertex_to_human(xy, size)}（{v}）题库主线着，提子{len(got)}"})
    ab = "".join(f"[{v}]" for v in setup_root.props.get("AB", []))
    aw = "".join(f"[{v}]" for v in setup_root.props.get("AW", []))
    body = "".join(f";{'B' if c == 'black' else 'W'}[{v}]" for c, v in moves)
    sgf_text = f"(;FF[4]GM[1]SZ[{size}]PL[{pl}]AB{ab}AW{aw}C[{example_id} imported from local golaxy bank {prob['id']}];{body[1:]})" if body else ""
    first = seq[0]
    rec = {
        "example_id": example_id,
        "related_concepts": concept_ids,
        "sgf": sgf_text,
        "board_size": size,
        "initial_position": {
            "description_zh": f"本地GoLX题库题 {prob['id']}（主题：{prob['topic']}）：{prob['question']}。摆盘见 SGF AB/AW，行棋方 PL={pl}。",
            "description_en": f"Local GoLX bank problem {prob['id']} (topic: {prob['topic']}): {prob['question']}",
        },
        "player_to_move": "black" if pl == "B" else "white",
        "move_sequence": seq,
        "expected_tactical_result": {
            "description_zh": f"题库主线共{len(seq)}手，逐步提子数{caps}，合计黑提{total['black']}子、白提{total['white']}子；第一手答案 {prob.get('answers')}（{first['vertex']}）。结果以主线回放为准。",
            "description_en": f"Bank main line of {len(seq)} moves; per-move captures {caps}.",
            "expected_captures": caps,
        },
        "difficulty": difficulty,
        "source_type": "problem_bank",
        "source_evidence": [
            {"source_id": "src.local.golaxy_workbook", "locator": f".llmboard/golaxy-workbook/problems/{rel} id={prob['id']} topic={prob['topic']} source={prob.get('capture', {}).get('source', '')}", "supports": "sgf setup, solution main line, answers"},
            {"source_id": "src.internal.board_rules", "locator": f"llmboard/game.py Board.play replay of main line, captures={caps}", "supports": "mechanical legality+capture verification"},
        ],
        "validation_status": "mechanically_validated",
    }
    return rec, None


def main():
    ex_path = ROOT / "data" / "examples.jsonl"
    existing = [json.loads(l) for l in ex_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    have = {e["example_id"] for e in existing}
    added = []
    for rel, eid, cids, diff in SELECTIONS:
        if eid in have:
            print(f"skip (exists) {eid}")
            continue
        rec, err = build(rel, eid, cids, diff)
        if err:
            print(f"FAIL {err}")
            continue
        added.append(rec)
        print(f"import {eid}: {len(rec['move_sequence'])} moves caps={rec['expected_tactical_result']['expected_captures']}")
    if added:
        with ex_path.open("a", encoding="utf-8") as f:
            for r in added:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        # link concepts
        cpath = ROOT / "data" / "concepts.jsonl"
        concepts = [json.loads(l) for l in cpath.read_text(encoding="utf-8").splitlines() if l.strip()]
        by_id = {c["concept_id"]: c for c in concepts}
        for r in added:
            for cid in r["related_concepts"]:
                c = by_id.get(cid)
                if c and r["example_id"] not in c["examples"]:
                    c["examples"].append(r["example_id"])
        cpath.write_text("\n".join(json.dumps(c, ensure_ascii=False) for c in concepts) + "\n", encoding="utf-8")
        # relations
        rpath = ROOT / "data" / "relations.jsonl"
        rels = [json.loads(l) for l in rpath.read_text(encoding="utf-8").splitlines() if l.strip()]
        have_rel = {r["relation_id"] for r in rels}
        for r in added:
            for cid in r["related_concepts"]:
                rid = f"rel.{cid.split('.')[-1]}.demo_{r['example_id'].replace('.', '_')}"
                if rid in have_rel:
                    continue
                rels.append({
                    "relation_id": rid, "source_id": cid, "relation_type": "demonstrated_by",
                    "target_id": r["example_id"],
                    "conditions": "本地题库主线回放例局",
                    "explanation": f"{r['example_id']} 由 Board.play 逐步验证（captures 见例局记录）。",
                    "source_evidence": [{"source_id": "src.local.golaxy_workbook", "locator": r["example_id"]}],
                    "confidence": "high", "review_status": "approved",
                })
        rpath.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rels) + "\n", encoding="utf-8")
    print(f"added {len(added)} examples")


if __name__ == "__main__":
    main()
