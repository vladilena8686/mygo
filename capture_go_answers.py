#!/usr/bin/env python3
"""Capture visible answer branches from a batch of Go exercise pages."""

import argparse
import asyncio
from collections import Counter
from io import BytesIO
import json
from pathlib import Path
import sys
from time import monotonic
from urllib.parse import urlsplit

from llmboard.answer_capture import AnswerFrame, capture_problem
from llmboard.util import FileLock, PlayerError
from llmboard.game import GameError, parse_coord, vertex_to_human
from llmboard.util import write_text_atomic


def read_marks(image, size, bounds):
    """The ring separates solid hints from small colored move numbers."""
    left, top, right, bottom = bounds
    dx = (right - left) * image.width / (size - 1)
    dy = (bottom - top) * image.height / (size - 1)
    radius = min(dx, dy) * .42
    if radius < 4:
        raise GameError("棋盘画面太小，无法可靠地分辨棋子和标记")
    pixels = image.load()
    board = []
    marks = []
    for row in range(size):
        cells = []
        for col in range(size):
            cx, cy = left * image.width + col * dx, top * image.height + row * dy
            counts = Counter()
            votes = 0
            for y in range(max(0, int(cy-radius)), min(image.height, int(cy+radius)+1)):
                for x in range(max(0, int(cx-radius)), min(image.width, int(cx+radius)+1)):
                    distance = (x-cx)**2 + (y-cy)**2
                    if not (radius**2 * .36 <= distance <= radius**2):
                        continue
                    votes += 1
                    r, g, b = pixels[x, y]
                    if g - r >= 20 and g - b >= 15:
                        counts["green"] += 1
                    elif r - g >= 52 and r - b >= 46 and g <= 145:
                        counts["red"] += 1
                    elif max(r, g, b) < 95:
                        counts[1] += 1
                    elif min(r, g, b) > 164 and max(r, g, b) - min(r, g, b) < 55:
                        counts[2] += 1
            kind, count = counts.most_common(1)[0] if counts else (0, 0)
            kind = kind if count > votes * .55 else 0
            if kind in ("green", "red"):
                marks.append((vertex_to_human((col, row), size), kind))
                kind = 0
            cells.append(kind)
        board.append(tuple(cells))
    marks.sort(key=lambda item: item[1])  # green first in the exported SGF
    return AnswerFrame(tuple(board), tuple(marks))


class BrowserView:
    def __init__(self, page, image_module, settle):
        self.page = page
        self.image_module = image_module
        self.settle = settle

    async def open_root(self, job):
        self.job = job
        self.size = job["size"]
        margin = 1.25 / (self.size + 1.5)
        self.bounds = job.get("bounds", [margin, margin, 1-margin, 1-margin])
        self.board = self.page.locator(job.get("board_selector", "canvas"))
        if self.page.url == job["url"]:
            await self.page.reload(wait_until="domcontentloaded")
        else:
            await self.page.goto(job["url"], wait_until="domcontentloaded")
        await self.board.wait_for(state="visible")
        await self.page.get_by_role("button", name=job.get("answer_button", "答案"),
                                    exact=True).click()
        self.frame = await self._settled(require_marks=True)
        return self.frame

    async def select(self, coord):
        if not any(candidate == coord for candidate, _ in self.frame.marks):
            raise GameError(f"当前画面没有可点的 {coord}")
        x, y = parse_coord(coord, self.size)
        left, top, right, bottom = self.bounds
        dimensions = await self.board.bounding_box()
        if not dimensions:
            raise GameError("当前棋盘已不可见")
        await self.board.click(position={
            "x": dimensions["width"] * (left + (right-left)*x/(self.size-1)),
            "y": dimensions["height"] * (top + (bottom-top)*y/(self.size-1)),
        })
        self.frame = await self._settled(changed_from=self.frame)
        return self.frame

    async def _settled(self, changed_from=None, require_marks=False, accept=None):
        deadline = monotonic() + max(12, self.settle * 4)
        previous = None
        stable_since = 0
        busy = self.job.get("busy_selector")
        while monotonic() < deadline:
            if not busy or not await self.page.locator(busy).first.is_visible():
                screenshot = await self.board.screenshot(timeout=4000)
                with self.image_module.open(BytesIO(screenshot)) as image:
                    frame = read_marks(image.convert("RGB"), self.size, self.bounds)
                if accept and not accept(frame):
                    previous = None
                    await asyncio.sleep(.2)
                    continue
                if frame != previous:
                    previous = frame
                    stable_since = monotonic()
                if (frame != changed_from and (frame.marks or not require_marks)
                        and monotonic() - stable_since >= self.settle):
                    return frame
            else:
                previous = None
            await asyncio.sleep(.2)
        raise GameError("等待稳定盘面或答案标记超时")


def load_jobs(path):
    manifest = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    seen = set()
    for job in manifest["pages"]:
        for key in ("id", "topic", "question", "url"):
            if not isinstance(job[key], str) or not job[key].strip():
                raise ValueError(f"{key} 需要非空文本")
        if job["id"] in seen:
            raise ValueError(f"重复题号 {job['id']}")
        seen.add(job["id"])
        url = urlsplit(job["url"])
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError(f"题目 URL 无效 {job['id']}")
        if job["turn"] not in ("b", "w") or not 2 <= job["size"] <= 19:
            raise ValueError(f"无效的棋盘路数或先手 {job['id']}")
        if "bounds" in job:
            l, t, r, b = job["bounds"]
            if not (0 <= l < r <= 1 and 0 <= t < b <= 1):
                raise ValueError(f"无效的棋盘交叉点范围 {job['id']}")
    if not manifest["pages"] or not isinstance(manifest["id"], str) or not manifest["id"].strip():
        raise ValueError("清单需要题库 ID 和至少一道题")
    return manifest


async def run(args):
    from PIL import Image
    from playwright.async_api import async_playwright, Error as BrowserError

    manifest = load_jobs(args.manifest)
    out = Path(args.out)
    report = {"id": manifest["id"], "problems": [], "errors": {}}
    if out.exists():
        if not args.resume:
            raise ValueError("输出文件已存在。继续上次批次请加 --resume")
        report = json.loads(out.read_text(encoding="utf-8-sig"))
        sources = {job["id"]: job["url"] for job in manifest["pages"]}
        if report["id"] != manifest["id"] or any(
                sources.get(problem["id"]) != problem["capture"]["source"] for problem in report["problems"]):
            raise ValueError("输出文件和当前清单不匹配")
    done = {problem["id"] for problem in report["problems"]}
    pending = [job for job in manifest["pages"] if job["id"] not in done]
    if not pending:
        return int(bool(report["errors"]))
    async with async_playwright() as playwright:
        options = {"headless": not args.visible, "channel": args.channel}
        if args.profile:
            context = await playwright.chromium.launch_persistent_context(args.profile, **options)
        else:
            browser = await playwright.chromium.launch(**options)
            context = await browser.new_context()
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            page.set_default_timeout(8000)
            view = BrowserView(page, Image, args.settle)
            for job in pending:
                pid = job["id"]
                try:
                    report["problems"].append(await capture_problem(view, job, args.max_branches))
                    report["errors"].pop(pid, None)
                    print(f"[完成] {pid}", flush=True)
                except (GameError, BrowserError) as exc:
                    report["errors"][pid] = str(exc)
                    print(f"[待核对] {pid} {exc}", file=sys.stderr, flush=True)
                write_text_atomic(out, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        finally:
            await context.close()
    return int(bool(report["errors"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", help="多个已获准处理的题页及棋盘配置 JSON")
    parser.add_argument("--out", required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--channel", default="msedge" if sys.platform == "win32" else None)
    parser.add_argument("--visible", action="store_true")
    parser.add_argument("--profile", help="可选，专用浏览器配置目录")
    parser.add_argument("--settle", type=float, default=1.3, help="状态持续稳定的秒数")
    parser.add_argument("--max-branches", type=int, default=256, help="每题可见分支上限")
    args = parser.parse_args()
    if args.settle <= 0 or args.max_branches < 1:
        parser.error("--settle 和 --max-branches 需要是正数")
    try:
        from playwright.async_api import Error as BrowserError
    except ImportError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1
    try:
        output = Path(args.out).resolve()
        with FileLock(output.with_name(output.name + ".lock")):
            return asyncio.run(run(args))
    except PlayerError:
        print("[错误] 另一个批次正在写入同一输出文件", file=sys.stderr)
        return 1
    except (BrowserError, ImportError, KeyError, OSError, ValueError) as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
