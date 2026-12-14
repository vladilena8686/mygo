"""One coherent player snapshot, and deterministic liberties of existing chains."""
import re

from .game import GameError, LETTERS, parse_coord, vertex_to_human
from .matchrules import RULES_VERSION


def liberties(st, coords=()):
    size, grid = st["size"], st["board"]
    selected = []
    for coord in coords:
        if not re.fullmatch(r"[A-Za-z]\d{1,2}", str(coord)):
            raise GameError("数气坐标使用 A1 / Q16 等棋盘坐标，不接受 pass 或模拟落子")
        x, y = parse_coord(coord, size)
        if grid[y][x] == 0:
            raise GameError(f"{coord} 是空点：数气只接受已经存在的棋块，不推演落子")
        selected.append((x, y))
    if not selected:
        selected = [(x, y) for y in range(size) for x in range(size) if grid[y][x]]
    groups, seen = [], set()
    for point in selected:
        if point in seen:
            continue
        x, y = point
        color, stones, air, stack = grid[y][x], set(), set(), [point]
        while stack:
            x, y = stack.pop()
            if (x, y) in stones:
                continue
            stones.add((x, y))
            for nx, ny in ((x-1, y), (x+1, y), (x, y-1), (x, y+1)):
                if not (0 <= nx < size and 0 <= ny < size):
                    continue
                if grid[ny][nx] == 0:
                    air.add((nx, ny))
                elif grid[ny][nx] == color and (nx, ny) not in stones:
                    stack.append((nx, ny))
        seen.update(stones)
        ordered = lambda points: [vertex_to_human(p, size) for p in sorted(points, key=lambda p: (p[1], p[0]))]
        groups.append({"color": "b" if color == 1 else "w", "stones": ordered(stones),
                       "stone_count": len(stones), "liberties": ordered(air),
                       "liberty_count": len(air), "in_atari": len(air) == 1})
    return {"schema": "llmboard.liberties.v1", "game_id": (st.get("game") or {}).get("id"),
            "version": st.get("version"), "move_number": st["move_number"],
            "size": size, "groups": groups}


def observe(st):
    """No engine estimates, recommendations, secrets, file paths or full SGF tree."""
    game, info = st.get("game") or {}, st.get("game_info") or {}
    size = st["size"]
    board = {"encoding": "X=black O=white .=empty", "columns": list(LETTERS[:size]),
             "rows": [{"row": size-y, "cells": "".join(".XO"[v] for v in row)}
                      for y, row in enumerate(st["board"])]}
    return {"schema": "llmboard.observe.v1", "rules_version": RULES_VERSION,
            "game_id": game.get("id"), "version": st.get("version"),
            "position_epoch": game.get("position_epoch", 0),
            "move_number": st["move_number"], "turn": st["turn"],
            "game_over": st.get("game_over", False), "result": info.get("RE") or None,
            "can_play": st.get("can_play", not st.get("game_over", False)),
            "referee": game.get("referee") or {"status": "not_started", "blocking": False},
            "size": size, "players": {"b": info.get("PB", ""), "w": info.get("PW", "")},
            "rules": {"scoring": info.get("RU", ""), "komi": info.get("KM", ""),
                      "ko_rule": st.get("ko_rule")},
            "board": board, "last_move": st.get("last_move"),
            "captures": st.get("captures"), "ko": st.get("ko"),
            "annotations_visibility": "spectator_only"}
