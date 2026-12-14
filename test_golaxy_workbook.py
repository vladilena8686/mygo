import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from capture_golaxy_workbook import (
    GolaxyView, LoginRequired, WorkbookRun, as_matrix, board_geometry, explicit_topic, password_sign_in, reply_count,
)
from llmboard.answer_capture import AnswerFrame
from llmboard.game import BLACK, WHITE, Board


class WorkbookImageTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow is optional")
    def test_full_grid_not_confused_with_every_other_line(self):
        from PIL import Image, ImageDraw

        width = 403
        image = Image.new("RGB", (width, width), (215, 171, 126))
        draw = ImageDraw.Draw(image)
        step = width / 20.5
        xs = [round((i + 1.25) * step) for i in range(19)]
        ys = [x + 6 for x in xs]
        for x, y in zip(xs, ys):
            draw.line((x, ys[0], x, ys[-1]), fill="#342315")
            draw.line((xs[0], y, xs[-1], y), fill="#342315")
        for row, col in ((1, 1), (0, 1), (1, 2), (2, 3), (3, 2)):
            x, y, radius = xs[col], ys[row], .47 * step
            draw.ellipse((x-radius, y-radius, x+radius, y+radius), fill="#141414")
        size, bounds = board_geometry(image)
        self.assertEqual(size, 19)
        self.assertAlmostEqual(bounds[1] * width, ys[0], delta=3)

    def test_transient_extra_piece_is_not_accepted_as_an_auto_reply(self):
        selected = Board(9)
        selected.play(BLACK, 3, 3)
        self.assertEqual(reply_count(selected, BLACK, AnswerFrame(as_matrix(selected), ())), 0)
        real_reply = selected.clone()
        real_reply.play(WHITE, 4, 3)
        self.assertEqual(reply_count(selected, BLACK, AnswerFrame(as_matrix(real_reply), ())), 1)
        transient = selected.clone()
        transient.play(BLACK, 6, 4)
        self.assertIsNone(reply_count(selected, BLACK, AnswerFrame(as_matrix(transient), ())))


class WorkbookScopeTests(unittest.TestCase):
    def test_topic_scope_replaces_quota_and_filters_upper_ranks_on_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            inventory = [{"rank": "18k", "units": 13}, {"rank": "9d", "units": 3}]
            run = WorkbookRun(path)
            for rank, number in (("18k", 1), ("18k", 13), ("9d", 1), ("9d", 2)):
                question, _ = run.files(rank, number, 1)
                question.parent.mkdir(parents=True)
                question.write_text(json.dumps({"id": f"{rank}-{number}"}), encoding="utf-8")
            run = WorkbookRun(path)
            run.configure_scope(10, inventory)
            run.configure_scope(None, inventory, topic_only=True)
            low = [(i, "提子", 1) for i in range(1, 13)] + [(13, "综合１２", 1)]
            high = [(1, "综合 1", 1), (2, "死活", 1), (3, "未分类", 1)]
            self.assertEqual(len(run.units_for_rank("18k", low)), 12)
            self.assertEqual(run.units_for_rank("9d", high), [high[1]])
            self.assertEqual(run.scope_done, 2)
            self.assertTrue(explicit_topic("连接和分断"))
            self.assertFalse(explicit_topic("第５单元"))
            resume = WorkbookRun(path)
            resume.configure_scope(None, inventory)
            self.assertTrue(resume.plan["topic_only"])
            resume.export()
            data = json.loads((path / "bench.json").read_text(encoding="utf-8"))
            self.assertEqual({row["id"] for row in data["problems"]}, {"18k-1", "9d-2"})
            self.assertEqual(len(list(path.glob("problems/*/*/*.json"))), 4)

    def test_sample_reuses_finished_units_and_keeps_scope_across_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            inventory = [{"rank": "18k", "units": 40}, {"rank": "9k", "units": 18}]
            units = [(i, "capture", 1) for i in range(1, 41)]
            run = WorkbookRun(path)
            for number in range(1, 20):
                question, _ = run.files("18k", number, 1)
                question.parent.mkdir(parents=True)
                question.write_text(json.dumps({"id": str(number)}), encoding="utf-8")
            upper, _ = run.files("9k", 1, 1)
            upper.parent.mkdir(parents=True)
            upper.write_text('{"id":"upper"}', encoding="utf-8")
            run = WorkbookRun(path)
            run.configure_scope(10, inventory)
            self.assertEqual(run.plan["planned_units_from_inventory"], 28)
            result = run.units_for_rank("18k", units)
            self.assertEqual([row[0] for row in result], list(range(1, 20, 2)))
            self.assertEqual(run.scope_done, 11)
            resume = WorkbookRun(path)
            resume.configure_scope(None, inventory)
            self.assertEqual(resume.units_for_rank("18k", units), result)
            self.assertEqual(resume.units_for_rank("9k", units), units)
            resume.export()
            exported = json.loads((path / "bench.json").read_text(encoding="utf-8"))
            self.assertEqual(len(exported["problems"]), 11)
            self.assertEqual(len(list(path.glob("problems/*/*/*.json"))), 20)


class WorkbookAnswerTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_answer_mode_confirms_white_first_with_a_black_reply(self):
        page = MagicMock()
        page.get_by_role.return_value.get_attribute = AsyncMock(return_value="selected")
        view = GolaxyView(page, None, 0)
        view.board = MagicMock()
        view.board.bounding_box = AsyncMock(return_value={"width": 400, "height": 400})
        view.board.click = AsyncMock()
        view.size = 9
        view.bounds = (.1, .1, .9, .9)
        view.to_move = None
        board = Board(9)
        view.frame = AnswerFrame(as_matrix(board), (("E5", "green"),))
        board.play(WHITE, 4, 4)
        board.play(BLACK, 3, 5)
        after = AnswerFrame(as_matrix(board), ())

        async def settled(**options):
            self.assertEqual(options["accept"](after), [(WHITE, 1)])
            return after

        view._settled = settled
        self.assertEqual(await view.play_observed("E5"), (after, WHITE))
        self.assertEqual(view.to_move, WHITE)
        view.board.click.assert_awaited_once()


@unittest.skipUnless(importlib.util.find_spec("playwright"), "Playwright is optional")
class WorkbookLoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_uses_only_the_trusted_form_and_redacts_browser_errors(self):
        from playwright.async_api import Error

        page = MagicMock(url="https://19x19.com/engine/login")
        form = page.locator.return_value
        form.get_by_text.return_value.count = AsyncMock(return_value=0)
        field = form.get_by_placeholder.return_value
        field.wait_for = AsyncMock()
        field.fill = AsyncMock(side_effect=[None, Error("fixture value from a browser call")])
        paths = ("fixture-phone", "fixture-password")
        with patch("capture_golaxy_workbook.read_text", side_effect=["test-phone", "test-value"]):
            with self.assertRaises(LoginRequired) as failure:
                await password_sign_in(page, paths)
        self.assertNotIn("fixture value", str(failure.exception))
        page.url = "https://example.com/engine/login"
        with patch("capture_golaxy_workbook.read_text") as read:
            with self.assertRaises(LoginRequired):
                await password_sign_in(page, paths)
            read.assert_not_called()


if __name__ == "__main__":
    unittest.main()
