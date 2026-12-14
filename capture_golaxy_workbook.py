#!/usr/bin/env python3
"""Replay visible Golaxy workbook answers and checkpoint one question at a time."""

import argparse
import asyncio
from datetime import datetime, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
from time import monotonic
from unicodedata import normalize
from urllib.parse import parse_qs, urlsplit

from capture_go_answers import BrowserView
from llmboard.answer_capture import capture_problem
from llmboard.util import FileLock, PlayerError
from llmboard.game import BLACK, WHITE, Board, GameError, parse_coord
from llmboard.util import read_text, write_text_atomic
from llmboard.workbook_watchdog import watch


ROOT = Path(__file__).resolve().parent
MENU = "https://19x19.com/engine/ldp/common/training/menu"
LEVEL = re.compile(r"^(?:准)?\d+(?:级|段)$")
FIRST = re.compile(r"([黑白])(?:方|棋)?\s*(?:先|下)")
UNITS = re.compile(r"第(\d+)单元\s+(\S[^\n]*?)\s+(\d+)\s*/\s*(\d+)")
QUESTION = re.compile(r"^第(\d+)题$")
EXERCISE = re.compile(r"/training/exercise(?:\?|$)")
GENERIC_TOPIC = re.compile(r"^(?:其他|其它|未分类|无分类|无专题|通用|杂题|题目|习题|练习|复习|测试|第?\d+单元)\s*\d*$")


class LoginRequired(GameError):
    pass


class RateLimited(GameError):
    pass


class UnconfirmedTurn(GameError):
    pass


class StopRequested(GameError):
    pass


def save_json(path, value):
    write_text_atomic(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def sample_rank(rank):
    return rank.endswith("k") and 10 <= int(rank[:-1]) <= 18


def spread_units(units, limit):
    if len(units) <= limit:
        return units
    if limit == 1:
        return units[:1]
    return [units[round(i * (len(units)-1) / (limit-1))] for i in range(limit)]


def explicit_topic(title):
    title = normalize("NFKC", title).strip()
    return (any(char.isalpha() for char in title)
            and not any(label in title for label in ("综合", "混合"))
            and not GENERIC_TOPIC.fullmatch(title))


class WorkbookRun:
    def __init__(self, path):
        self.path = path
        self.done = sum(1 for _ in path.glob("problems/*/*/*.json"))
        self.errors = sum(1 for _ in path.glob("errors/*/*/*.json"))
        self.expected = 14287
        self.workers = 1
        self.active = {}
        self.lane_completed = {}
        self.parallel_fallback = None
        self.rate_limited = False
        self.plan = {"sample_18k_to_10k": 0, "ranks": {}}
        self.scope_done = self.done
        self.scope_errors = self.errors

    def configure_scope(self, sample_units, inventory, topic_only=False):
        plan_path = self.path / "plan.json"
        if plan_path.exists():
            self.plan = json.loads(plan_path.read_text(encoding="utf-8"))
        if topic_only and not self.plan.get("topic_only"):
            self.plan = {"topic_only": True, "sample_18k_to_10k": 0, "ranks": {}}
        elif sample_units is not None and (self.plan.get("topic_only") or
                                          sample_units != self.plan["sample_18k_to_10k"]):
            self.plan = {"sample_18k_to_10k": sample_units, "ranks": {}}
        limit = self.plan["sample_18k_to_10k"]
        self.plan["rank_count"] = len(inventory)
        self.plan["planned_units_from_inventory"] = None if self.plan.get("topic_only") else sum(
            min(item["units"], limit) if limit and sample_rank(item["rank"]) else item["units"]
            for item in inventory
        )
        self.scope_done = sum(self.in_scope(p) for p in self.path.glob("problems/*/*/*.json"))
        self.scope_errors = sum(self.in_scope(p) for p in self.path.glob("errors/*/*/*.json"))
        save_json(plan_path, self.plan)

    def in_scope(self, path):
        rank, unit_dir = path.parts[-3:-1]
        if not self.plan.get("topic_only") and (not self.plan["sample_18k_to_10k"] or not sample_rank(rank)):
            return True
        unit = self.unit_number(unit_dir)
        return any(row[0] == unit for row in self.plan["ranks"].get(rank, []))

    @staticmethod
    def unit_number(unit_dir):
        return int(unit_dir.split("-")[-1])

    def remember_units(self, rank, selected):
        saved = self.plan["ranks"]
        rows = [list(row) for row in selected]
        if saved.get(rank) == rows:
            return False
        old = {row[0] for row in saved.get(rank, [])}
        new = {row[0] for row in rows}
        for shelf, counter in (("problems", "scope_done"), ("errors", "scope_errors")):
            delta = 0
            for path in (self.path / shelf / rank).glob("*/*.json"):
                unit = self.unit_number(path.parent.name)
                delta += (unit in new) - (unit in old)
            setattr(self, counter, getattr(self, counter) + delta)
        saved[rank] = rows
        save_json(self.path / "plan.json", self.plan)
        return True

    def units_for_rank(self, rank, units):
        if self.plan.get("topic_only"):
            selected = [row for row in units if explicit_topic(row[1])]
            if self.remember_units(rank, selected):
                print(f"[专题] {rank} 选中 {len(selected)}/{len(units)} 个单元，"
                      f"共 {sum(row[2] for row in selected)} 题", flush=True)
            return selected
        limit = self.plan["sample_18k_to_10k"]
        if not limit or not sample_rank(rank):
            return units
        saved = self.plan["ranks"]
        if rank in saved:
            selected = {row[0] for row in saved[rank]}
            current = [row for row in units if row[0] in selected]
            if len(current) != len(selected):
                raise GameError(f"{rank} 当前目录缺少已计划的采样单元")
            return current
        complete = [row for row in units if all(
            self.files(rank, row[0], number)[0].exists() for number in range(1, row[2]+1)
        )]
        selected = spread_units(complete if len(complete) >= limit else units, limit)
        self.remember_units(rank, selected)
        print(f"[抽样] {rank} 保留单元 {', '.join(str(row[0]) for row in selected)}", flush=True)
        return selected

    def status(self, stage, **extra):
        checked = self.plan["ranks"]
        classified = self.plan.get("topic_only", False)
        selected_units = sum(map(len, checked.values())) if classified else None
        planned_units = self.plan.get("planned_units_from_inventory")
        if classified and len(checked) == self.plan.get("rank_count"):
            planned_units = selected_units
        save_json(self.path / "status.json", {
            "stage": stage, "pid": os.getpid(), "completed": self.done,
            "errors": self.errors, "expected_from_inventory": self.expected,
            "workers": self.workers, "active": self.active,
            "completed_in_plan": self.scope_done, "errors_in_plan": self.scope_errors,
            "planned_units": planned_units, "topic_only": classified,
            "topic_ranks_checked": len(checked) if classified else None,
            "topic_units_selected": selected_units,
            "topic_questions_selected": sum(row[2] for rows in checked.values() for row in rows)
            if classified else None,
            "sample_18k_to_10k": self.plan["sample_18k_to_10k"],
            "lane_completed": self.lane_completed,
            "parallel_fallback": self.parallel_fallback,
            "updated_at": datetime.now(timezone.utc).isoformat(), **extra,
        })

    def on_response(self, response):
        host = urlsplit(response.url).hostname or ""
        if response.status == 429 and (host == "19x19.com" or host.endswith(".19x19.com")):
            self.rate_limited = True

    def check_rate(self):
        if self.rate_limited:
            raise RateLimited("星阵返回 HTTP 429，批次已保留进度并暂停")

    def files(self, rank, unit, question):
        key = Path(rank) / f"unit-{unit:03}" / f"question-{question:03}.json"
        return self.path / "problems" / key, self.path / "errors" / key

    def record(self, path, error_path, result):
        sgf_file = (self.path / "sgf" / path.relative_to(self.path / "problems")).with_suffix(".sgf")
        write_text_atomic(sgf_file, result["solution_sgf"] + "\n")
        save_json(path, result)
        self.done += 1
        self.scope_done += 1
        if error_path.exists():
            error_path.unlink()
            self.errors -= 1
            self.scope_errors -= 1

    def record_error(self, path, details):
        if not path.exists():
            self.errors += 1
            self.scope_errors += 1
        save_json(path, details)

    def export(self):
        problems = [json.loads(p.read_text(encoding="utf-8"))
                    for p in sorted(self.path.glob("problems/*/*/*.json")) if self.in_scope(p)]
        save_json(self.path / "bench.json", {"id": "golaxy-workbook", "problems": problems})


async def navigate(page, url):
    response = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    if response and response.status == 429:
        raise RateLimited("星阵返回 HTTP 429，批次已保留进度并暂停")
    if response and response.status == 403:
        raise LoginRequired("星阵拒绝访问页面，请核对账号会话后续跑")


def login_page(page):
    return "/engine/login" in page.url


def trusted_login_page(page):
    site = urlsplit(page.url)
    return site.scheme == "https" and site.netloc.lower() == "19x19.com" and site.path == "/engine/login"


async def password_sign_in(page, files):
    from playwright.async_api import Error as BrowserError

    if not trusted_login_page(page):
        raise LoginRequired("自动登录只使用星阵的官方 HTTPS 登录页")
    form = page.locator(".login-form:visible")
    phone_field = form.get_by_placeholder("手机号", exact=True)
    password_field = form.get_by_placeholder("密码", exact=True)
    try:
        await phone_field.wait_for(state="visible", timeout=10000)
        await password_field.wait_for(state="visible", timeout=10000)
        if (await form.get_by_text(re.compile(r"同意.*(?:协议|条款)|(?:协议|条款).*同意")).count()
                and await form.locator('input[type="checkbox"]:not(:checked)').count()):
            raise LoginRequired("登录页需要手动确认协议")
        if not trusted_login_page(page):
            raise LoginRequired("星阵登录页发生跳转，请在窗口完成登录")
        phone = read_text(files[0]).strip()
        password = read_text(files[1]).rstrip("\r\n")
        if not phone or not password:
            raise LoginRequired("本地登录文件缺少手机号或密码")
        await phone_field.fill(phone)
        if not trusted_login_page(page):
            raise LoginRequired("星阵登录页发生跳转，请在窗口完成登录")
        await password_field.fill(password)
        if not trusted_login_page(page):
            raise LoginRequired("星阵登录页发生跳转，请在窗口完成登录")
        await form.get_by_role("button", name="登录", exact=True).click()
    except (BrowserError, OSError, UnicodeError):
        # Do not emit Playwright call logs, which can include values passed to fill.
        raise LoginRequired("无法完成自动登录，请在星阵窗口检查登录表单") from None
    try:
        await page.wait_for_url(lambda url: not urlsplit(url).path.endswith("/engine/login"), timeout=16000)
    except BrowserError:
        raise LoginRequired("星阵未完成密码登录，请在窗口检查是否需要验证") from None


async def enter_workbook(page, run, login_timeout, login_files=None):
    await navigate(page, MENU)
    deadline = monotonic() + 25
    reported = False
    tried_password = False
    password_submitted = False
    detail = "请在打开的专用 Edge 窗口登录星阵"
    while monotonic() < deadline:
        run.check_rate()
        if await page.get_by_text("18级", exact=True).is_visible():
            await page.get_by_text("9段", exact=True).wait_for(state="attached")
            if password_submitted:
                print("[登录] 星阵密码登录成功，已打开练习册。", flush=True)
            return
        if login_page(page):
            if login_files and not tried_password:
                tried_password = True
                run.status("signing_in")
                print("[登录] 在星阵官方表单尝试本地凭证。", flush=True)
                try:
                    await password_sign_in(page, login_files)
                except LoginRequired as exc:
                    run.check_rate()
                    detail = str(exc)
                else:
                    password_submitted = True
                    deadline = monotonic() + 25
                    if page.url != MENU:
                        await navigate(page, MENU)
                    continue
            if not reported:
                if not login_timeout:
                    raise LoginRequired(detail)
                deadline = monotonic() + login_timeout
                await page.bring_to_front()
                run.status("awaiting_login", detail=detail)
                print(f"[等待登录] {detail}，登录成功后自动继续。", flush=True)
                reported = True
        elif reported and page.url != MENU:
            await navigate(page, MENU)
        await asyncio.sleep(.5)
    if login_page(page):
        raise LoginRequired("等待星阵登录超时，可重新启动以继续")
    raise GameError("练习册目录未显示")


def axis_fit(image, horizontal):
    """Score the thin rendered grid lines, reducing the effect of the stones."""
    if not horizontal:
        from PIL import Image
        image = image.transpose(Image.Transpose.TRANSPOSE)
    width, height = image.size
    px = image.load()
    rows = range(int(height * .17), int(height * .84), 3)
    projected = [sum(px[x, y] < 112 for y in rows) / len(rows) for x in range(width)]
    profiles = {}
    for size in (9, 13, 19, 5, 7, 11, 15, 17):
        nominal = width / (size + 1.5)
        best = (-1, 0, 0)
        for correction in (-.02, -.01, 0, .01, .02):
            step = nominal * (1 + correction)
            start = (width - step * (size - 1)) / 2
            for shift in range(-int(width * .065), int(width * .065) + 1):
                points = [round(start + shift + n * step) for n in range(size)]
                if points[0] < 6 or points[-1] >= width-6:
                    continue
                side = max(3, round(step * .16))
                def line_score(x):
                    peak = max(projected[x-1:x+2])
                    baseline = (projected[max(0, x-side)] + projected[min(width-1, x+side)]) / 2
                    return max(0, peak-baseline)
                hits = [line_score(x) for x in points]
                gaps = [line_score(round((a+b)/2)) for a, b in zip(points, points[1:])]
                score = (sum(hits) / size * (sum(hit > .06 for hit in hits) / size)
                         - .75 * sum(gaps) / (size-1))
                if score > best[0]:
                    best = (score, points[0] / width, points[-1] / width)
        profiles[size] = best
    return profiles


def board_geometry(image):
    gray = image.convert("L")
    x, y = axis_fit(gray, True), axis_fit(gray, False)
    size = max(x, key=lambda n: x[n][0] + y[n][0])
    if min(x[size][0], y[size][0]) < .10:
        raise GameError("画面中的棋盘线不足以确认路数和坐标")
    return size, [x[size][1], y[size][1], x[size][2], y[size][2]]


def as_matrix(board):
    return tuple(map(tuple, board.grid))


def reply_count(board, turn, render):
    if as_matrix(board) == render.board:
        return 0
    other = WHITE if turn == BLACK else BLACK
    added = [(x, y) for y, row in enumerate(render.board) for x, color in enumerate(row)
             if color == other and board.grid[y][x] != color]
    if len(added) != 1:
        return None
    replied = board.clone()
    try:
        replied.play(other, *added[0])
    except ValueError:
        return None
    return 1 if as_matrix(replied) == render.board else None


class GolaxyView(BrowserView):
    async def describe(self, job):
        await self.page.get_by_role("button", name="答案", exact=True).wait_for(state="visible")
        self.board = self.page.locator(".wgo-board:visible")
        await self.board.wait_for(state="visible")
        body = self.page.locator("body")
        for _ in range(8):
            if login_page(self.page):
                raise LoginRequired("登录状态已过期")
            instruction = next((line.strip() for line in (await body.inner_text()).splitlines()
                                if FIRST.match(line.strip())), None)
            if instruction:
                break
            await asyncio.sleep(.25)
        for _ in range(12):
            screenshot = await self.board.screenshot(timeout=5000)
            try:
                with self.image_module.open(BytesIO(screenshot)) as image:
                    size, bounds = board_geometry(image)
                break
            except GameError:
                await asyncio.sleep(.25)
        else:
            raise GameError("画面中的棋盘线不足以确认路数和坐标")
        turn = {"黑": "b", "白": "w"}[instruction[0]] if instruction else None
        job.update(question=instruction or "请选择符合本题专题的正确首着。", turn=turn,
                   size=size, bounds=bounds, url=self.page.url,
                   busy_selector=".el-loading-mask:visible", turn_source="instruction")
        self.at_root = True
        if turn is None:
            try:
                root = await self.open_root(job)
                first = next((point for point, color in root.marks if color == "green"), None)
                if first is None:
                    raise UnconfirmedTurn("答案模式没有可用于确认先手的绿色着点")
                _, player = await self.play_observed(first)
            except (LoginRequired, RateLimited):
                raise
            except GameError as exc:
                raise UnconfirmedTurn(f"题干未标先手，答案盘面也无法确认：{exc}") from exc
            job.update(turn="b" if player == BLACK else "w", turn_source="observed_answer")

    async def open_root(self, job):
        self.job, self.size, self.bounds = job, job["size"], job["bounds"]
        if not self.at_root:
            reset = self.page.get_by_role("button", name="重来", exact=True)
            if await reset.count() and "set-disabled" not in (await reset.get_attribute("class") or ""):
                await reset.click()
            else:
                await navigate(self.page, job["url"])
        if login_page(self.page):
            raise LoginRequired("登录状态已过期")
        await self.board.wait_for(state="visible")
        answer = self.page.get_by_role("button", name="答案", exact=True)
        if "selected" not in (await answer.get_attribute("class") or "").split():
            await answer.click()
        for _ in range(24):
            if "selected" in (await answer.get_attribute("class") or "").split():
                break
            await asyncio.sleep(.2)
        else:
            raise GameError("答案模式未启用，已停止点击棋盘")
        self.frame = await self._settled(require_marks=True)
        self.to_move = {"b": BLACK, "w": WHITE}.get(job["turn"])
        self.at_root = True
        return self.frame

    async def select(self, coord):
        frame, _ = await self.play_observed(coord)
        return frame

    async def play_observed(self, coord):
        answer = self.page.get_by_role("button", name="答案", exact=True)
        if "selected" not in (await answer.get_attribute("class") or "").split():
            raise GameError("答案模式已退出，已停止点击棋盘")
        if not any(point == coord for point, _ in self.frame.marks):
            raise GameError(f"当前画面没有可点的 {coord}")
        x, y = parse_coord(coord, self.size)
        choices = (self.to_move,) if self.to_move else (BLACK, WHITE)
        candidates = {}
        for player in choices:
            expected = Board(self.size)
            expected.grid = [list(row) for row in self.frame.board]
            try:
                expected.play(player, x, y)
            except ValueError:
                continue
            candidates[player] = expected
        if not candidates:
            raise GameError(f"标记坐标 {coord} 无法按识别出的盘面落子")

        def matching(shown):
            matches = []
            for player, expected in candidates.items():
                count = reply_count(expected, player, shown)
                if count is not None:
                    matches.append((player, count))
            return matches

        dimensions = await self.board.bounding_box()
        if not dimensions:
            raise GameError("当前棋盘已不可见")
        left, top, right, bottom = self.bounds
        self.at_root = False
        await self.board.click(position={
            "x": dimensions["width"] * (left + (right-left)*x/(self.size-1)),
            "y": dimensions["height"] * (top + (bottom-top)*y/(self.size-1)),
        })
        self.frame = await self._settled(changed_from=self.frame, accept=matching)
        matches = matching(self.frame)
        if len(matches) != 1:
            raise UnconfirmedTurn("答案盘面对应多种先手，无法确认唯一结果")
        player, replies = matches[0]
        self.to_move = player if replies else (WHITE if player == BLACK else BLACK)
        return self.frame, player


async def rank_units(page, label):
    if page.url != MENU:
        await navigate(page, MENU)
    if login_page(page):
        raise LoginRequired("登录状态已过期")
    await page.get_by_text(label, exact=True).click()
    await page.get_by_text("第1单元", exact=True).wait_for(state="visible")
    text = await page.locator("body").inner_text()
    units = [(int(unit), topic.strip(), int(total)) for unit, topic, _, total in UNITS.findall(text)]
    if not units or [u[0] for u in units] != list(range(1, len(units)+1)):
        raise GameError(f"{label} 单元目录不连续")
    return page.url, units


async def visit_unit(page, level_url, unit):
    if page.url != level_url:
        await navigate(page, level_url)
    if login_page(page):
        raise LoginRequired("登录状态已过期")
    await page.get_by_text(f"第{unit}单元", exact=True).click()
    await page.get_by_text("第1题", exact=True).wait_for(state="visible")
    numbers = [int(m[1]) for line in (await page.locator("body").inner_text()).splitlines()
               if (m := QUESTION.fullmatch(line.strip()))]
    return page.url, numbers


async def return_to_unit(page, unit_url, browser_errors):
    if page.url != unit_url and EXERCISE.search(page.url):
        try:
            await page.go_back(wait_until="domcontentloaded", timeout=5000)
        except browser_errors:
            pass
    if page.url != unit_url:
        await navigate(page, unit_url)


async def open_question(page, unit_url, number, run, browser_errors):
    await return_to_unit(page, unit_url, browser_errors)
    if login_page(page):
        raise LoginRequired("登录状态已过期")
    label = page.get_by_text(f"第{number}题", exact=True)
    try:
        await label.click(timeout=5000)
    except browser_errors:
        run.check_rate()
        if page.is_closed():
            raise GameError("采集窗口已关闭，进度已保存") from None
        if login_page(page):
            raise LoginRequired("登录状态已过期") from None
        if EXERCISE.search(page.url):
            return
        await navigate(page, unit_url)
        await label.click()


async def capture_ranks(page, view, run, inventory, args, browser_errors, lane):
    streak = 0
    for item in inventory:
        run.check_rate()
        label, rank = item["label"], item["rank"]
        try:
            rank_url, units = await rank_units(page, label)
        except browser_errors as exc:
            if login_page(page):
                raise LoginRequired("进入级段目录时登录状态已过期") from exc
            raise
        for unit, topic, count in run.units_for_rank(rank, units):
            files = [(n, *run.files(rank, unit, n)) for n in range(1, count+1)]
            if all(path.exists() for _, path, _ in files):
                continue
            try:
                unit_url, numbers = await visit_unit(page, rank_url, unit)
            except browser_errors as exc:
                if login_page(page):
                    raise LoginRequired("进入单元时登录状态已过期") from exc
                raise
            if numbers != list(range(1, count+1)):
                raise GameError(f"{label}第{unit}单元题号与目录题量不符")
            for number, path, error_path in files:
                if path.exists():
                    continue
                run.check_rate()
                position = {"rank": label, "unit": unit, "question": number}
                run.active[str(lane)] = position
                run.status("capturing", **position)
                try:
                    await open_question(page, unit_url, number, run, browser_errors)
                    await page.wait_for_url(EXERCISE)
                    params = parse_qs(urlsplit(page.url).query)
                    if any(params.get(key) != [str(value)] for key, value in
                           (("level", rank), ("unit", unit), ("exerciseNo", number))):
                        raise GameError("题目页级段、单元或题号与目录不符")
                    job = {"id": f"golaxy-{rank}-{unit:03}-{number:03}", "topic": topic,
                           "ko_rule": "simple"}
                    await view.describe(job)
                    result = await capture_problem(view, job, args.max_branches)
                    run.check_rate()
                    result["difficulty"] = label
                    result["capture"].update(position)
                    result["capture"]["turn_source"] = job["turn_source"]
                    run.record(path, error_path, result)
                    run.lane_completed[str(lane)] += 1
                    streak = 0
                    print(f"[完成] {job['id']}，累计 {run.done}", flush=True)
                except (LoginRequired, RateLimited):
                    raise
                except UnconfirmedTurn as exc:
                    run.check_rate()
                    if login_page(page):
                        raise LoginRequired("登录状态已过期") from exc
                    run.record_error(error_path, {**position, "reason": str(exc), "url": page.url})
                    print(f"[待复核] {label}/{unit}/{number} {exc}", flush=True)
                    streak = 0
                except (GameError, browser_errors) as exc:
                    run.check_rate()
                    if page.is_closed():
                        raise GameError("采集窗口已关闭，进度已保存") from exc
                    if login_page(page):
                        raise LoginRequired("登录状态已过期") from exc
                    run.record_error(error_path, {**position, "reason": str(exc), "url": page.url})
                    print(f"[待复核] {label}/{unit}/{number} {exc}", flush=True)
                    streak += 1
                    if streak >= 5:
                        raise GameError("连续五题采集失败，已保存检查点") from exc
                if args.limit and run.done >= args.limit:
                    return True
    run.active.pop(str(lane), None)
    return False


async def open_worker_tab(page, browser_errors):
    """Use the browser's normal opener behavior for a session-scoped sign-in."""
    tab = None
    try:
        async with page.expect_popup(timeout=8000) as popup:
            await page.evaluate('() => { window.open("", "_blank"); }')
        tab = await popup.value
        tab.set_default_timeout(10000)
        await navigate(tab, MENU)
        await tab.get_by_text("18级", exact=True).wait_for(timeout=10000)
        return tab
    except (browser_errors, LoginRequired):
        if tab and login_page(tab):
            print("[会话] 新标签页被星阵退回登录页。", flush=True)
        if tab and not tab.is_closed():
            await tab.close()
        return None


async def process_workbook(page, view, run, inventory, args, browser_errors):
    requested = 1 if args.limit else min(args.workers, len(inventory))
    tabs = [page]
    for _ in range(requested - 1):
        run.check_rate()
        tab = await open_worker_tab(page, browser_errors)
        if tab is None:
            print("[会话] 新标签页未显示已登录目录，继续用已就绪的页面。", flush=True)
            break
        tabs.append(tab)
    run.workers = len(tabs)
    run.lane_completed = {str(lane+1): 0 for lane in range(run.workers)}
    run.status("capturing")
    tasks = []
    try:
        for lane, tab in enumerate(tabs):
            reader = view if lane == 0 else GolaxyView(tab, view.image_module, args.settle)
            ranks = inventory[lane::run.workers]
            tasks.append(asyncio.create_task(capture_ranks(tab, reader, run, ranks, args, browser_errors, lane+1)))
        print(f"[开始] {run.workers} 页并行，继续现有逐题检查点。", flush=True)
        stopped_early = any(await asyncio.gather(*tasks))
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*(tab.close() for tab in tabs[1:] if not tab.is_closed()),
                             return_exceptions=True)
        run.active.clear()
    run.export()
    run.status("sample_limit_reached" if stopped_early else "needs_review" if run.scope_errors else "complete")
    return int(bool(run.scope_errors))


async def execute(args, run, inventory):
    from PIL import Image
    from playwright.async_api import async_playwright, Error as BrowserError

    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            args.profile, channel="msedge", headless=not args.visible,
            viewport={"width": 1160, "height": 920},
        )
        try:
            context.on("response", run.on_response)
            page = context.pages[0] if context.pages else await context.new_page()
            page.set_default_timeout(10000)
            login_files = (args.phone_file, args.password_file) if args.phone_file else None
            while True:
                await enter_workbook(page, run, args.login_timeout if args.visible else 0, login_files)
                visible = [label.strip() for label in await page.locator(".level-item-body").all_inner_texts()]
                if [label for label in visible if LEVEL.fullmatch(label)] != [i["label"] for i in inventory]:
                    raise GameError("当前目录与 18 级到 9 段的级段清单不一致")
                view = GolaxyView(page, Image, args.settle)
                try:
                    return await process_workbook(page, view, run, inventory, args, BrowserError)
                except LoginRequired as exc:
                    if not args.visible and not login_files:
                        raise
                    if run.workers > 1:
                        run.parallel_fallback = {"workers": run.workers, "completed": dict(run.lane_completed),
                                                 "detail": str(exc)}
                        args.workers = 1
                    run.workers = 1
                    run.status("reauthenticating", detail=str(exc))
                    print(f"[会话] 保留主窗口，恢复登录后尝试 {args.workers} 页。", flush=True)
        finally:
            await context.close()


async def execute_guarded(args, run, inventory):
    task = asyncio.create_task(execute(args, run, inventory))
    stop = run.path / "stop.request"
    tick = 0
    try:
        while not task.done():
            if stop.exists():
                raise StopRequested("已按请求停止，检查点已保留")
            tick += 1
            save_json(run.path / "heartbeat.json", {"pid": os.getpid(), "tick": tick})
            await asyncio.wait((task,), timeout=5)
        return await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / ".llmboard" / "golaxy-workbook")
    parser.add_argument("--profile", type=Path, default=ROOT / ".llmboard" / "golaxy-browser-profile")
    parser.add_argument("--visible", action="store_true")
    parser.add_argument("--login-timeout", type=int, default=3600)
    parser.add_argument("--settle", type=float, default=1.1)
    parser.add_argument("--workers", type=int, default=1, help="共享已登录会话的并行题页数（默认 1）")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--sample-lower-units", type=int, help="18 至 10 级每级抽取的单元数，0 表示全取")
    scope.add_argument("--topic-only", action="store_true", help="18 级到 9 段仅采集有明确专题的单元")
    parser.add_argument("--phone-file", type=Path, help="星阵手机号的本地文件")
    parser.add_argument("--password-file", type=Path, help="星阵密码的本地文件")
    parser.add_argument("--supervise", action="store_true", help="异常退出或心跳超时时自动续跑")
    parser.add_argument("--stop", action="store_true", help="请求守护进程和采集进程保留检查点并停止")
    parser.add_argument("--worker-guard", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--max-branches", type=int, default=1024)
    parser.add_argument("--limit", type=int, default=0, help="测试用，0 表示全部")
    args = parser.parse_args()
    directory = args.out.resolve()
    if args.stop:
        write_text_atomic(directory / "stop.request", "stop\n")
        print("[停止] 已请求采集守护程序从当前检查点停止。", flush=True)
        return 0
    if args.workers < 1 or args.max_branches < 1 or args.limit < 0 or args.settle <= 0:
        parser.error("workers、max-branches 和 settle 须为正数，limit 须为非负数")
    if args.sample_lower_units is not None and args.sample_lower_units < 0:
        parser.error("sample-lower-units 须为非负数")
    if bool(args.phone_file) != bool(args.password_file):
        parser.error("自动登录须同时提供 --phone-file 和 --password-file")
    if args.phone_file:
        os.environ.pop("DEBUG", None)
        os.environ.pop("PWDEBUG", None)
    if args.supervise:
        worker_args = [arg for arg in sys.argv[1:] if arg != "--supervise"]
        command = [sys.executable, "-X", "utf8", "-u", str(Path(__file__).resolve()),
                   *worker_args, "--worker-guard"]
        return watch(command, directory)
    inventory = json.loads((ROOT / ".llmboard" / "golaxy-training-inventory.json").read_text(encoding="utf-8"))
    run = WorkbookRun(directory)
    run.expected = inventory["listed_question_slots"]
    try:
        with FileLock(run.path / "capture.lock"):
            run.configure_scope(args.sample_lower_units, inventory["ranks"], topic_only=args.topic_only)
            run.status("starting")
            try:
                method = execute_guarded if args.worker_guard else execute
                return asyncio.run(method(args, run, inventory["ranks"]))
            except StopRequested as exc:
                run.status("stopped", detail=str(exc))
                return 0
            except LoginRequired as exc:
                run.status("login_required", detail=str(exc))
                print(f"[暂停] {exc}", file=sys.stderr, flush=True)
                return 2
            except RateLimited as exc:
                run.status("rate_limited", detail=str(exc))
                print(f"[暂停] {exc}", file=sys.stderr, flush=True)
                return 3
            except Exception as exc:
                run.status("paused", detail=str(exc))
                print(f"[暂停] {exc}", file=sys.stderr, flush=True)
                return 1
    except PlayerError:
        print("[错误] 该目录已有批次在运行", file=sys.stderr, flush=True)
        return 4


if __name__ == "__main__":
    sys.exit(main())
