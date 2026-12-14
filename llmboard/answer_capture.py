"""Walk a rendered Go answer tree and replay its observed positions as SGF."""

from dataclasses import dataclass

from .game import BLACK, WHITE, Game, GameError, vertex_to_human, vertex_to_sgf


@dataclass(frozen=True)
class AnswerFrame:
    board: tuple
    marks: tuple  # (human coordinate, "green" or "red")


def _matrix(game):
    board, _ = game.replay()
    return tuple(tuple(row) for row in board.grid)


def _root_game(board, turn, ko_rule):
    size = len(board)
    if not 2 <= size <= 19 or any(len(row) != size for row in board):
        raise GameError("需要 2 到 19 路的方形棋盘")
    if any(cell not in (0, BLACK, WHITE) for row in board for cell in row):
        raise GameError("无法识别棋盘中的棋子颜色")
    game = Game(size)
    game.root.set("PL", turn.upper())
    if ko_rule:
        game.root.set("KO", ko_rule)
    for y, row in enumerate(board):
        for x, color in enumerate(row):
            if color:
                game.root.add("AB" if color == BLACK else "AW", vertex_to_sgf((x, y)))
    return game


def _add_step(game, coord, mark, render):
    move = game.play(coord)
    game.current.set("TE" if mark == "green" else "BM", "1")
    after_click = _matrix(game)
    if after_click == render.board:
        return

    other = WHITE if move["color"] == "b" else BLACK
    additions = [(x, y) for y, row in enumerate(render.board) for x, color in enumerate(row)
                 if color == other and after_click[y][x] != color]
    if len(additions) != 1:
        raise GameError(f"点击 {coord} 后无法从盘面唯一确定一手自动应手")
    game.play(vertex_to_human(additions[0], game.size))
    if _matrix(game) != render.board:
        raise GameError(f"点击 {coord} 后回放盘面与页面不符")


async def capture_problem(view, job, max_branches):
    """The view opens a marked root, then returns its settled frame after each click."""
    root = await view.open_root(job)
    answers = [coord for coord, mark in root.marks if mark == "green"]
    if not answers:
        raise GameError("起始答案页没有识别到绿色正解")
    game = _root_game(root.board, job["turn"], job.get("ko_rule"))
    question_sgf = game.to_sgf()
    stack = [(game.root.id, (), root)]
    current_path = ()
    branch_count = 0
    leaves = 0
    while stack:
        node, path, expected = stack.pop()
        if not expected.marks:
            leaves += 1
            continue
        for coord, mark in expected.marks:
            branch_count += 1
            if branch_count > max_branches:
                raise GameError(f"可见分支达到上限，已读 {branch_count - 1} 条")
            if current_path != path:
                if await view.open_root(job) != root:
                    raise GameError("重开答案页后起始盘面或标记发生变化")
                for previous_coord, previous_frame in path:
                    if await view.select(previous_coord) != previous_frame:
                        raise GameError(f"重放 {previous_coord} 时页面给出了不同盘面或标记")
            after = await view.select(coord)
            if after == expected:
                raise GameError(f"点击 {coord} 后页面未推进")
            if len(after.board) != game.size or any(len(row) != game.size for row in after.board):
                raise GameError(f"点击 {coord} 后棋盘大小发生了变化")
            game.goto(node)
            _add_step(game, coord, mark, after)
            current_path = path + ((coord, after),)
            stack.append((game.current.id, current_path, after))
    return {
        "id": job["id"], "topic": job["topic"], "question": job["question"],
        "sgf": question_sgf, "answers": answers, "solution_sgf": game.to_sgf(),
        "answer_markers": {color: [coord for coord, mark in root.marks if mark == color]
                           for color in ("green", "red")},
        "capture": {"source": job["url"], "branches": branch_count,
                    "ends_without_visible_marks": leaves},
    }
