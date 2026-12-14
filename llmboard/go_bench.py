"""Use the same SGF positions for model evaluation and learner exercises."""

import json

from .ai import MODEL, ModelOutputError, MoveFormatError, messages, normalize_move, position_context
from .game import Game, GameError, parse_coord
from .util import local_path, read_text


REPORT_SCHEMA = "llmboard.go-bench.report.v1"
# 每题单次输出上限: 与作者流水线 max 强度的 24000 对齐, 给足推理空间。
BENCH_MAX_TOKENS = 24_000
BENCH_PROMPT = ("求解这道围棋题。turn 的 b 表示黑、w 表示白。盘面列出所有已落棋子的坐标，其余交叉点为空。"
                "坐标拼接为列字母+行号（如 G3）；列字母从左到右以 board.columns 为准，跳过 I；"
                "行号范围为 1~size，行号 1 在棋盘下方，向上递增（13 路盘为 1~13，9 路盘为 1~9）。"
                "只提交当前方的一手，先确认坐标没有出现在黑白棋子列表中。优先核对最直接的变化。"
                '返回 JSON 对象 {"move":"D4","explanation":"一句落子理由"}。')


def read_json(path):
    try:
        return json.loads(read_text(local_path(path)))
    except (OSError, ValueError) as exc:
        raise GameError(f"无法读取 JSON 文件 {path}") from exc


def grade_move(problem, expected, raw):
    game = Game.from_sgf(problem["sgf"])
    game.goto_end()
    move = None
    try:
        move = normalize_move(raw, game.size)
        game.play(move)
    except MoveFormatError as exc:
        return {"move": move, "status": "invalid_output", "reason": str(exc)}
    except GameError as exc:
        if move is not None and move != "pass":
            x, y = parse_coord(move, game.size)
            occupant = game.replay()[0].grid[y][x]
            if occupant:
                color = "黑" if occupant == 1 else "白"
                return {"move": move, "status": "illegal", "reason": f"{move} 已有{color}棋，不能在此落子。"}
        return {"move": move, "status": "illegal", "reason": str(exc)}
    if move in expected:
        return {"move": move, "status": "correct", "reason": "落子合法，符合参考首手。"}
    return {"move": move, "status": "wrong", "reason": "落子合法，未命中参考首手。"}


def model_question(question):
    position = question["position"]
    board = position["board"]
    stones = {"X": [], "O": []}
    for row in board["rows"]:
        for column, cell in zip(board["columns"], row["cells"]):
            if cell in stones:
                stones[cell].append(f"{column}{row['row']}")
    return {**question, "position": {**position, "board": {
        "columns": board["columns"], "rows": list(range(1, position["size"] + 1)),
        "coordinate_system": "列字母+行号（如G3）；列从左到右为columns（跳过I）；行1在下方，1~size向上递增",
        "black_stones": stones["X"], "white_stones": stones["O"],
    }}}


class GoBench:
    def __init__(self, path):
        self._load(read_json(path))

    @classmethod
    def from_problems(cls, dataset_id, problems):
        bench = cls.__new__(cls)
        bench._load({"id": dataset_id, "problems": problems})
        return bench

    def _load(self, dataset):
        try:
            self.id = dataset["id"]
            self.problems = {}
            for problem in dataset["problems"]:
                pid = problem["id"]
                if not isinstance(pid, str) or not pid or pid in self.problems:
                    raise ValueError(f"题目 ID 为空或重复：{pid}")
                if not all(isinstance(problem[key], str) and problem[key].strip()
                           for key in ("topic", "question", "sgf")):
                    raise ValueError(f"{pid} 缺少题干、主题或 SGF")
                game = Game.from_sgf(problem["sgf"])
                game.goto_end()
                answers = problem["answers"]
                if not isinstance(answers, list) or not answers:
                    raise ValueError(f"{pid} 缺少标准答案")
                answers = [normalize_move(answer, game.size) for answer in answers]
                for answer in answers:
                    node = game.current.id
                    game.play(answer)
                    game.goto(node)
                # The exported position includes no rule hints or answer-related children.
                context = position_context(game.state_dict())
                context.pop("groups_in_atari")
                context.pop("ko")
                self.problems[pid] = (problem, context, answers)
            if not isinstance(self.id, str) or not self.id or not self.problems:
                raise ValueError("题库需要 ID 和至少一道题")
        except (KeyError, TypeError, ValueError) as exc:
            raise GameError(f"无效围棋题库：{exc}") from exc

    def questions(self):
        return [{"id": pid, "question": problem["question"], "position": context}
                for pid, (problem, context, _) in self.problems.items()]

    def score(self, submitted, model=None, output_errors=None):
        if not isinstance(submitted, dict) or any(pid not in self.problems for pid in submitted):
            raise GameError("答题文件须为题目 ID 到坐标的 JSON 对象，ID 必须出现在题库中")
        results = []
        errors = output_errors or {}
        for pid, (problem, _, expected) in self.problems.items():
            raw = submitted.get(pid)
            if pid in errors:
                grade = {"move": None, "status": "invalid_output", "reason": errors[pid]}
            elif pid in submitted:
                grade = grade_move(problem, expected, raw)
            else:
                grade = {"move": None, "status": "unanswered", "reason": "答卷没有提交此题。"}
            results.append({"id": pid, "topic": problem["topic"],
                            "category": problem.get("category") or problem["topic"],
                            "question": problem["question"],
                            "submitted": raw[:100] if isinstance(raw, str) else None,
                            "answers": expected, **grade})
        correct = sum(row["status"] == "correct" for row in results)
        categories = []
        by_name = {}
        for row in results:
            cell = by_name.get(row["category"])
            if cell is None:
                cell = by_name[row["category"]] = {"name": row["category"], "correct": 0, "total": 0}
                categories.append(cell)
            cell["total"] += 1
            cell["correct"] += int(row["status"] == "correct")
        return {"schema": REPORT_SCHEMA, "dataset": self.id, "model": model,
                "correct": correct, "total": len(results), "results": results,
                "categories": categories}

    def run(self, client, progress=None, *, thought_stream=None, allow_followup=True, max_tokens=BENCH_MAX_TOKENS):
        submitted = {}
        output_errors = {}
        observations = {}
        prompt = BENCH_PROMPT
        for question in self.questions():
            pid = question["id"]
            reasoning = ""
            answer_note = ""
            request = model_question(question)
            try:
                context = messages(prompt, request)
                if thought_stream is None:
                    answer = client.ask(context, max_tokens)
                else:
                    thought_stream(question, "")
                    answer, reasoning, error = client.ask_with_reasoning(
                        context, max_tokens, lambda chunk: thought_stream(question, chunk))
                    if error and not allow_followup:
                        output_errors[pid] = error
                    elif error:
                        label = getattr(client, "label", "模型")
                        if not isinstance(label, str) or not label:
                            label = "模型"
                        answer_note = error + f"。{label} 使用同一题面另行补答。"
                        followup = {**request, "previous_reasoning_excerpt": reasoning[-2000:]}
                        try:
                            answer = client.ask(messages(prompt + "请参考已有推理摘录，直接给出最终答案。",
                                                         followup), 320)
                        except GameError as exc:
                            output_errors[pid] = f"{error}。补答失败。{exc}"
                            answer = None
                submitted[pid] = answer.get("move") if answer else None
            except ModelOutputError as exc:
                output_errors[pid] = str(exc)
                submitted[pid] = None
                answer = None
            explanation = answer.get("explanation") if answer else None
            observations[pid] = {"explanation": explanation[:1000] if isinstance(explanation, str) else "",
                                 "reasoning": reasoning, "answer_note": answer_note}
            if progress is not None:
                progress(len(submitted))
        report = self.score(submitted, model=getattr(client, "model", MODEL), output_errors=output_errors)
        for row in report["results"]:
            row.update(observations[row["id"]])
        return report
