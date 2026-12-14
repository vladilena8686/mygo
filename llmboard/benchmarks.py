"""Portable, content-addressed Go benchmark definitions shared by a workspace."""

import hashlib
import json
from pathlib import Path

from .game import Game, GameError
from .go_bench import BENCH_MAX_TOKENS, GoBench, normalize_move
from .util import write_text_atomic


SCHEMA = "llmboard.benchmark.v1"
PROTOCOL = {
    "id": "go-first-move-v1", "scoring": "合法性与参考首手匹配",
    "prompt_version": "go-stones-v1", "attempts_per_question": 1,
    "representation": "stone-coordinates-v1",
    "max_output_tokens": BENCH_MAX_TOKENS,
}
# 输出上限是运行时参数, 不进题库指纹: 调高上限不能作废已保存题库与历史报告。
# 指纹保留上限旧值 10000 参与哈希, 使既有 bench-* 的 id/指纹不变。
_FINGERPRINT_MAX_OUTPUT_TOKENS = 10_000


def definition(name, problems, description=""):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
        raise GameError("基准名称须为 1 到 80 字")
    if not isinstance(description, str) or len(description) > 1000:
        raise GameError("基准说明最多 1000 字")
    if not isinstance(problems, list) or not 1 <= len(problems) <= 500:
        raise GameError("一套基准须包含 1 到 500 道题")
    normalized = []
    for problem in problems:
        if not isinstance(problem, dict):
            raise GameError("题目须为 JSON 对象")
        try:
            game = Game.from_sgf(problem["sgf"])
            item = {key: problem[key] for key in ("id", "topic", "question")}
            item["sgf"] = game.to_sgf()
            item["answers"] = sorted(set(normalize_move(move, game.size) for move in problem["answers"]))
            item["rank"] = str(problem.get("rank", problem.get("difficulty", "")))[:40]
            # 用户对题目的进一步分类: 留空或未填时按题型 (topic) 计分, 与旧题库行为一致。
            item["category"] = str(problem.get("category") or problem["topic"]).strip()[:40] or problem["topic"]
        except (KeyError, TypeError, ValueError) as exc:
            raise GameError("题目需要 id、topic、question、sgf 和合法的 answers") from exc
        normalized.append(item)
    GoBench.from_problems("validation", normalized)
    content = {"problems": normalized, "protocol": PROTOCOL}
    # 分类全为默认 (按题型) 时指纹与旧题库一致 (不含 category 字段), 已存题库不失效;
    # 任一题改用自定义分类即产生新指纹 (编辑保存为新版本语义)。
    if all(problem["category"] == problem["topic"] for problem in normalized):
        identity_problems = [{key: value for key, value in problem.items() if key != "category"}
                             for problem in normalized]
    else:
        identity_problems = normalized
    identity = {"problems": identity_problems,
                "protocol": {**PROTOCOL, "max_output_tokens": _FINGERPRINT_MAX_OUTPUT_TOKENS}}
    fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True,
                                           separators=(",", ":")).encode("utf-8")).hexdigest()
    return {"schema": SCHEMA, "id": "bench-" + fingerprint, "name": name.strip(),
            "description": description, "fingerprint": fingerprint,
            "version": fingerprint[:12], **content}


def summary(item):
    return {key: item[key] for key in
            ("id", "name", "description", "fingerprint", "version", "protocol")} | {"total": len(item["problems"])}


class BenchmarkLibrary:
    def __init__(self, root):
        self.root = Path(root)
        self.folder = self.root / "benchmarks" / "public"
        self.items = {}
        starter = self.root / "benchmarks" / "go-starter.json"
        if starter.is_file():
            source = json.loads(starter.read_text(encoding="utf-8-sig"))
            item = definition("围棋基础基准", source["problems"], "固定 6 道入门习题，采用统一首手评分。")
            self.items[item["id"]] = item
        for path in sorted(self.folder.glob("bench-*.json")):
            try:
                packet = json.loads(path.read_text(encoding="utf-8-sig"))
                item = self.validate(packet)
                self.items[item["id"]] = item
            except (OSError, ValueError, KeyError, TypeError):
                continue

    @staticmethod
    def validate(packet):
        if not isinstance(packet, dict) or packet.get("schema") != SCHEMA:
            raise GameError("请选择导出的公共基准 JSON 文件")
        item = definition(packet.get("name"), packet.get("problems"), packet.get("description", ""))
        if packet.get("fingerprint") not in (None, item["fingerprint"]):
            raise GameError("基准内容与指纹不符，请使用原文件或另存新基准")
        # 上限字段不参与协议兼容判定: 旧文件 (10000) 与新文件 (24,000) 都可导入。
        stored = packet.get("protocol") or PROTOCOL
        if ({key: value for key, value in stored.items() if key != "max_output_tokens"} !=
                {key: value for key, value in PROTOCOL.items() if key != "max_output_tokens"}):
            raise GameError("当前版本不支持该基准的评分协议")
        return item

    def get(self, bid):
        if not isinstance(bid, str) or bid not in self.items:
            raise GameError("请选择一套公共基准")
        return self.items[bid]

    def save(self, item):
        known = self.items.get(item["id"])
        if known:
            return summary(known)
        write_text_atomic(self.folder / (item["id"] + ".json"),
                          json.dumps(item, ensure_ascii=False, indent=2))
        self.items[item["id"]] = item
        return summary(item)

    def list(self):
        return [summary(item) for item in self.items.values()]
