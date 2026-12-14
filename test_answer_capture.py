import unittest

from llmboard.answer_capture import AnswerFrame, capture_problem
from llmboard.game import Game, GameError


START = "(;FF[4]GM[1]SZ[9]PL[B]AB[de][fe][ef]AW[ee])"
JOB = {"id": "own-puzzle", "topic": "Capture", "question": "Black to capture.",
       "turn": "b", "url": "http://localhost/practice/1"}


def frame(moves, marks=()):
    game = Game.from_sgf(START)
    for move in moves:
        game.play(move)
    return AnswerFrame(tuple(map(tuple, game.replay()[0].grid)), marks)


class FixtureView:
    def __init__(self):
        self.frames = {
            (): frame([], (("E6", "green"), ("C3", "red"))),
            ("E6",): frame(["E6", "H8"], (("D4", "green"),)),
            ("E6", "D4"): frame(["E6", "H8", "D4"]),
            ("C3",): frame(["C3", "C4"]),
        }

    async def open_root(self, job):
        self.path = ()
        return self.frames[self.path]

    async def select(self, coord):
        self.path += (coord,)
        return self.frames[self.path]


class AnswerCaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_sgf_preserves_auto_reply_and_both_marker_colors(self):
        result = await capture_problem(FixtureView(), JOB, 10)
        self.assertEqual(result["answers"], ["E6"])
        self.assertEqual(result["answer_markers"]["red"], ["C3"])
        tree = Game.from_sgf(result["solution_sgf"])
        green, red = tree.root.children
        self.assertEqual(green.get("TE"), "1")
        self.assertEqual(red.get("BM"), "1")
        tree.goto_end()
        self.assertEqual([p["coord"] for p in tree.state_dict()["path"]], ["E6", "H8", "D4"])
        self.assertEqual(Game.from_sgf(result["sgf"]).root.children, [])

    async def test_rejects_multiple_unobserved_moves_instead_of_guessing(self):
        view = FixtureView()
        view.frames[("E6",)] = frame(["E6", "H8", "D4", "J8"])
        with self.assertRaisesRegex(GameError, "无法从盘面唯一确定"):
            await capture_problem(view, JOB, 10)


if __name__ == "__main__":
    unittest.main()
