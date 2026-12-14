"""统一题面解析 (课程质量修复方案 B1): 检索、采用、播放、判分共用同一初始局面。

题面只认 SGF 根节点的布置 (AB/AW/AE、PL 行棋方、HA 让子约定、规则与
KO): 根节点之后的着手是解法/变化内容, 不是题面。没有摆子则无法确定
题面, 直接报错, 不猜。输出含局面哈希与来源哈希, 供回执绑定与去重。
"""

import hashlib

from .game import BLACK, EMPTY, WHITE, Game, GameError, vertex_to_human

PARSER_VERSION = "course-position-v1"


def extract_position(sgf_text, source_id=""):
    """解析一份问题 SGF 的题面, 返回结构化局面 (坐标为人类坐标, 已排序)。

    Raises:
        GameError: SGF 为空/无法解析, 或题面没有摆子。
    """
    text = str(sgf_text or "")
    if not text.strip():
        raise GameError("题面 SGF 为空, 无法确定局面")
    game = Game.from_sgf(text)
    game.current = game.root            # 只回放根节点布置, 不追解法着手
    board, meta = game.replay()
    blacks, whites = [], []
    for y in range(board.size):
        for x in range(board.size):
            value = board.grid[y][x]
            if value == BLACK:
                blacks.append(vertex_to_human((x, y), board.size))
            elif value == WHITE:
                whites.append(vertex_to_human((x, y), board.size))
    if not blacks and not whites:
        raise GameError("题面没有摆子, 无法确定局面")
    turn = "b" if meta["turn"] == BLACK else "w"
    ko_rule = game.ko_rule
    canonical = "|".join([
        f"size={board.size}", f"turn={turn}",
        "B=" + ",".join(sorted(blacks)), "W=" + ",".join(sorted(whites)),
        f"ko={ko_rule}",
    ])
    return {
        "source_id": str(source_id or ""),
        "parser_version": PARSER_VERSION,
        "size": board.size,
        "turn": turn,
        "blacks": sorted(blacks),
        "whites": sorted(whites),
        "black_count": len(blacks),
        "white_count": len(whites),
        "stone_count": len(blacks) + len(whites),
        "ko_rule": ko_rule,
        "rules": game.root.get("RU") or "",
        "komi": game.root.get("KM") or "",
        "position_hash": "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "source_hash": "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


__all__ = ["PARSER_VERSION", "extract_position"]
