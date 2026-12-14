"""CLI entry points for API-key and existing-harness workflows."""

import argparse
from collections import defaultdict
import json
import os
import re
import sys
from urllib.parse import urlsplit

from .ai import (BOARD_GUIDE, EFFORT_ORDER, MODEL, PROVIDER_KINDS, DeepSeek,
                 ModelClient, messages, play_turn, position_context, read_key_file)
from .catalog import finished
from .cli import ROOT, _Context
from .game import Game, GameError, parse_coord
from .go_bench import REPORT_SCHEMA, GoBench, read_json
from .katago import KataGoEngine, query_from_game
from .observation import liberties
from .util import local_path, read_text, tokens_path, write_text_atomic


def positive_int(value):
    value = int(value)
    if value < 1:
        raise argparse.ArgumentTypeError("需要正整数")
    return value


def add_ai_parser(sub):
    parser = sub.add_parser("ai", help="API 棋手、围棋 Bench、教练和解说")
    parser.add_argument("--kind", choices=list(PROVIDER_KINDS), default="deepseek",
                        help="模型提供商类型 (默认 deepseek 官方; 其余见设置里的提供商类型)")
    parser.add_argument("--base-url", help="覆盖接口地址 (留空用该类型默认地址)")
    parser.add_argument("--key-file", help="API key 文件 (DeepSeek 官方或所选提供商的 key)")
    parser.add_argument("--model", default=MODEL,
                        help="模型 ID (deepseek 只接受官方目录里的模型, 其余类型任意)")
    parser.add_argument("--effort", choices=EFFORT_ORDER, default="none")
    tasks = parser.add_subparsers(dest="ai_task", required=True)

    play = tasks.add_parser("play", help="指定颜色由 API 棋手走一手")
    play.add_argument("--color", required=True, choices=["b", "w"])

    duel = tasks.add_parser("duel", help="新开一盘 API 模型自对弈并运行指定手数")
    duel.add_argument("--size", type=int, choices=[9, 13, 19], default=9)
    duel.add_argument("--plies", type=positive_int, default=6)
    duel.add_argument("--title", help="对局标题 (默认按模型生成)")

    katago = tasks.add_parser("katago", help="创建 KataGo 对局，由人或 agent 操作另一方")
    katago.add_argument("--color", choices=["b", "w"], default="b", help="外部棋手的颜色")
    katago.add_argument("--size", type=int, choices=[9, 13, 19], default=9)
    katago.add_argument("--visits", type=positive_int, default=150)
    katago.add_argument("--player", default="我")
    katago.add_argument("--title", help="对局标题")

    bench = tasks.add_parser("bench", help="导出围棋题、评分或测试模型")
    bench.add_argument("--dataset", default=ROOT / "benchmarks" / "go-starter.json", help="JSON 题库")
    actions = bench.add_subparsers(dest="bench_action", required=True)
    questions = actions.add_parser("questions", help="导出题面")
    questions.add_argument("--out", help="保存题面 JSON")
    grade = actions.add_parser("grade", help="离线评阅答题 JSON")
    grade.add_argument("answers", help="题目 ID 到落子坐标的 JSON 对象文件")
    grade.add_argument("--out", help="保存评分 JSON")
    run = actions.add_parser("run", help="由模型独立解答每题并评分")
    run.add_argument("--out", help="保存评分 JSON")

    coach = tasks.add_parser("coach", help="根据围棋习题表现生成训练方案")
    coach.add_argument("reports", nargs="+", help="由 bench grade/run 生成的评分 JSON")
    coach.add_argument("--days", type=int, choices=range(1, 8), default=3)
    comment = tasks.add_parser("comment", help="为在线局面或本地 SGF 主线末手生成解说")
    comment.add_argument("--sgf", help="离线读取 SGF 主线末手")
    comment.add_argument("--visits", type=positive_int, help="结合 KataGo 评估，该值指定访问数")
    for task in (coach, comment):
        task.add_argument("--context", action="store_true", help="输出提示词和上下文字段，交由当前 agent 执行")
        task.add_argument("--out", help="保存结果 JSON")


def print_json(value, path=None):
    text = json.dumps(value, ensure_ascii=False, indent=2)
    if path:
        write_text_atomic(local_path(path), text + "\n")
    print(text)


def _cli_client(args):
    """按 --kind 构造模型客户端; deepseek 保持官方目录校验与环境 key 习惯不变。"""
    kind = getattr(args, "kind", "deepseek") or "deepseek"
    if kind == "deepseek":
        return DeepSeek(args.key_file, model=args.model, effort=args.effort)
    if args.key_file:
        key = read_key_file(args.key_file)
    else:
        key = (os.environ.get("LLMBOARD_API_KEY") or "").strip()
    return ModelClient(kind, key=key, model=args.model, effort=args.effort,
                       base_url=getattr(args, "base_url", None) or None)


def move_record(result):
    state = result["state"]
    return {"color": result["play"]["color"], "move": result["play"]["coord"],
            "move_number": state["move_number"], "version": state["version"],
            "game_over": state["game_over"]}


def game_details(api, game):
    return {"game_id": game["id"], "url": api.for_game(game["id"]).base + "/", "sgf": game["file"]}


def duel(api, args):
    if urlsplit(api.url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise GameError("自动自对弈需要本工作区的本机棋盘服务，以读取新局凭证")
    client = _cli_client(args)
    title = args.title or ("DeepSeek Flash 自对弈" if args.kind == "deepseek"
                           else f"{args.model} 自对弈")
    game = api.games_create(kind="llm", size=args.size, title=title, rules="Chinese", komi=7.5,
                            black=args.model, white=args.model)["game"]
    details = game_details(api, game)
    print(f"[新局] {game['id']} {details['url']}", file=sys.stderr, flush=True)
    gid = game["id"]
    if not re.fullmatch(r"live-[0-9a-f]{12}", gid):
        raise GameError("棋盘服务未返回有效的 LLM 对局 ID")
    tokens = read_json(tokens_path(ROOT, gid))
    board = api.for_game(gid)
    records = []
    for _ in range(args.plies):
        state = board.state()
        if state["game_over"]:
            break
        color = state["turn"]
        token = tokens["black" if color == "b" else "white"]
        records.append(move_record(play_turn(board, client, color, token, state)))
        if records[-1]["game_over"]:
            break
    return {**details, "kind": args.kind, "model": args.model, "effort": args.effort,
            "moves": records, **client.usage()}


def coach_messages(args):
    return training_messages([read_json(path) for path in args.reports], args.days)


def training_messages(reports, days, record_stats=None):
    performance = []
    for report in reports:
        if not isinstance(report, dict) or report.get("schema") != REPORT_SCHEMA:
            raise GameError("教练需要由 bench grade 或 bench run 导出的评分报告")
        by_topic = defaultdict(lambda: defaultdict(int))
        examples = []
        try:
            for row in report["results"]:
                by_topic[row["topic"]][row["status"]] += 1
                if row["status"] in {"wrong", "illegal"} and len(examples) < 8:
                    examples.append({key: row[key] for key in ("id", "topic", "question", "move", "answers")})
            performance.append({"dataset": report["dataset"], "model": report["model"],
                                "by_topic": by_topic, "missed_examples": examples})
        except (KeyError, TypeError) as exc:
            raise GameError("评分报告缺少逐题结果，请重新评阅后导出") from exc
    prompt = ("你是围棋教练。结合实际错题和分类命中情况，制定接下来每天的训练。"
              "区分非法手、合法错手和未作答。样本小时只评价已测项目。"
              "引用已有题目时使用错题 ID。额外练习只描述需要寻找的题型，勿声称题库中已有。"
              '返回中文 JSON，格式为 {"assessment":"表现概述","plan":[{"day":1,"focus":"主题",'
              '"practice":"具体练习","success":"可核验的通过条件"}]}。按给定天数逐天提供安排。')
    payload = {"days": days, "reports": performance}
    if record_stats:
        payload["record_review"] = {key: record_stats.get(key) for key in
                                    ("records", "analyzed", "moves", "grades", "top1_rate",
                                     "top3_rate", "avg_score_drop", "worst")}
        prompt += ("另附「棋谱复盘汇总」：一选率、三选率、单手平均目差下降与最差手。"
                   "安排训练时让习题重点与棋谱里最常丢目的阶段对齐，并在 assessment 里说明两边的对应关系。")
    return messages(prompt, payload)


def comment_messages(args):
    if args.sgf:
        try:
            game = Game.from_sgf(read_text(local_path(args.sgf)))
        except OSError as exc:
            raise GameError("无法读取解说用 SGF 文件") from exc
        game.goto_end()
        state = game.state_dict()
        state["game_over"] = finished(game)
        evaluation = None
        if args.visits:
            engine = KataGoEngine(ROOT)
            try:
                evaluation = engine.analyze(**query_from_game(game, visits=args.visits))
            finally:
                engine.close()
    else:
        if args.offline:
            raise GameError("解说本地 SGF 请使用 ai comment --sgf 路径")
        api = _Context(args).api
        state = api.state()
        evaluation = api.analyze(visits=args.visits) if args.visits else None
        if evaluation and evaluation.get("ok") and evaluation.get("state_version") != state["version"]:
            raise GameError("分析期间局面已变化，请重新生成解说")
    return commentary_messages(state, evaluation)


def commentary_messages(state, evaluation=None):
    context = position_context(state)
    recent = context["recent_moves"][-2:]
    occupied = []
    for move in recent:
        point = parse_coord(move["coord"], state["size"])
        if point is not None:
            x, y = point
            if state["board"][y][x] == (1 if move["color"] == "b" else 2):
                occupied.append(move["coord"])
    groups = liberties(state, occupied)["groups"] if occupied else []
    context["recent_stone_groups"] = groups
    if evaluation is not None:
        if not evaluation.get("ok"):
            raise GameError(evaluation.get("error") or "KataGo 分析失败")
        context["katago"] = {"perspective": evaluation["turn"], "visits": evaluation["visits"],
                             "root": evaluation["root"], "candidates": evaluation["moves"][:3]}
    prompt = (BOARD_GUIDE + "你是围棋解说。给观众一个基于当前局面的中文观察问题，用于引导复盘。"
              "程序会单独呈现实际着法、胜率及第一候选的变化。"
              "用‘上一手’或‘首选’指代局面，避免复述坐标、气数、胜率和手顺。"
              "有 KataGo 时可结合首选与备选的取舍发问。"
              '返回 JSON 对象 {"commentary":"一句观察问题"}。')
    evidence = {"move_number": context["move_number"], "turn": context["turn"],
                "recent_moves": recent, "recent_stone_groups": groups}
    if evaluation is not None:
        evidence["katago"] = context["katago"]
    return messages(prompt, context), evidence


def commentary_facts(evidence):
    lines = []
    if evidence["recent_moves"]:
        move = evidence["recent_moves"][-1]
        color = "黑" if move["color"] == "b" else "白"
        action = "停一手" if move["coord"] == "pass" else f"下在 {move['coord']}"
        lines.append(f"第 {move['n']} 手{color}棋{action}。")
    engine = evidence.get("katago")
    if engine:
        side = "黑" if engine["perspective"] == "b" else "白"
        rate, score = engine["root"]["winrate"], engine["root"]["score_lead"]
        if rate is not None and score is not None:
            lines.append(f"KataGo 访问 {engine['visits']} 次，估计{side}方胜率 {rate:.1%}，目差 {score:+.1f}。")
        if engine["candidates"]:
            top = engine["candidates"][0]
            variation = " → ".join(top["pv"][:4])
            lines.append(f"首选 {top['move']}。" + (f"参考变化为 {variation}。" if variation else ""))
    return lines


def validate_text_result(answer, task, days=None):
    if task == "comment":
        commentary = answer.get("commentary")
        if isinstance(commentary, str) and commentary.strip():
            return
    else:
        plan = answer.get("plan")
        assessment = answer.get("assessment")
        if (isinstance(assessment, str) and assessment.strip() and isinstance(plan, list)
                and len(plan) == days and all(
                    isinstance(row, dict) and row.get("day") == day
                    and all(isinstance(row.get(key), str) and row[key].strip()
                            for key in ("focus", "practice", "success"))
                    for day, row in enumerate(plan, 1))):
            return
    raise GameError("模型返回的解说或计划缺少必需字段")


def run_ai(args):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    task = args.ai_task
    if task == "bench":
        bench = GoBench(args.dataset)
        if args.bench_action == "questions":
            print_json({"dataset": bench.id, "questions": bench.questions()}, args.out)
        elif args.bench_action == "grade":
            print_json(bench.score(read_json(args.answers)), args.out)
        else:
            client = _cli_client(args)
            report = bench.run(client, allow_followup=False,
                               thought_stream=(lambda *_: None) if args.effort != "none" else None)
            print_json({**report, "model_config": {"kind": args.kind, "model": args.model,
                                                   "effort": args.effort},
                        **client.usage()}, args.out)
    elif task in {"coach", "comment"}:
        if task == "coach":
            prompts, evidence = coach_messages(args), {}
        else:
            prompts, position = comment_messages(args)
            evidence = {"evidence": position}
        if args.context:
            print_json({"messages": prompts}, args.out)
        else:
            client = _cli_client(args)
            answer = client.ask(prompts, 2200 if task == "coach" else 600)
            validate_text_result(answer, task, getattr(args, "days", None))
            if task == "comment":
                answer["commentary"] = "\n".join([*commentary_facts(position), answer["commentary"]])
            print_json({"model": args.model, "result": answer, **evidence, **client.usage()}, args.out)
    else:
        if args.offline:
            raise GameError("AI 对局需要在线棋盘，请启动 python serve.py")
        ctx = _Context(args)
        if task == "play":
            if not ctx.game:
                raise GameError("请通过 --game 明确指定要落子的对局")
            state = ctx.api.state()
            token = os.environ.get("LLMBOARD_TOKEN")
            if state["game"]["kind"] == "llm" and not token:
                raise GameError("请通过 LLMBOARD_TOKEN 提供本盘本方落子凭证")
            client = _cli_client(args)
            result = play_turn(ctx.api, client, args.color, token, state)
            print_json({"game_id": ctx.game, "model": args.model, **move_record(result), **client.usage()})
        elif task == "duel":
            if ctx.game:
                raise GameError("duel 会新开一盘，请省略 --game；接入已有对局可用 ai play")
            print_json(duel(ctx.api, args))
        else:
            if ctx.game:
                raise GameError("katago 会新开一盘，请省略 --game")
            game = ctx.api.games_create(kind="katago", size=args.size, rules="Chinese", komi=7.5,
                                        title=args.title or f"{args.player} vs KataGo", ai_visits=args.visits,
                                        human_color=args.color,
                                        black=args.player if args.color == "b" else "KataGo",
                                        white=args.player if args.color == "w" else "KataGo")["game"]
            print_json({**game_details(ctx.api, game), "player_color": args.color})
    return 0
