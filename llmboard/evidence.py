"""素材证据等级与复核队列 (§10.3)。

四种等级, 从上到下:

| 等级 | 条件 | 教学状态 |
| --- | --- | --- |
| canonical | 匹配人工审定的标准棋形或题库答案, 重放与引用检查通过 | 可发布 |
| proven | 在明确规则、局部边界和资源上限下, 有限搜索证明题目目标 | 可发布, 并保存搜索条件 |
| engine_reviewed | KataGo 复核提供支持, 保存访问数和候选变化 | 进入内容复核 |
| draft | 规则检查通过, 目标仍待验证 | 草稿预览 |

同一份素材可以同时挂多条证据 (审定来源 + 有限搜索), 等级取最高的一条。
只有 canonical 与 proven 能直接发布; engine_reviewed 要先进复核队列,
人工通过后补一条 canonical 证据才能发布。
"""

from .coach_store import CoachError, new_id, sha256_text
from . import life

__all__ = ["EVIDENCE_LEVELS", "LEVEL_RANK", "PUBLISHABLE_LEVELS", "REVIEW_REQUIRED_LEVELS",
           "EvidenceLedger", "normalize_level", "level_rank", "publishable", "needs_review",
           "material_level", "attach_evidence", "canonical_check", "proof_check",
           "trusted_source", "effective_level", "LEGACY_UNVERIFIED"]

# §7: 旧版自报 proven/canonical 没有证书或可信来源绑定时只算
# legacy_unverified (显示为 draft), 不再凭字符串授予等级。
LEGACY_UNVERIFIED = "legacy_unverified"
_TRUSTED_SOURCE_PREFIXES = ("canonical://", "bank:", "golaxy:", "题库:", "人工复核")


def trusted_source(source):
    """可信审定来源的显式标记: 带登记前缀的来源引用或人工复核。
    空字符串/任意自由文本不算 (旧 canonical_check 对空来源也给 canonical
    的洞已封, 回归 LD-12)。"""
    text = str(source or "").strip()
    if not text:
        return False
    return text.startswith(_TRUSTED_SOURCE_PREFIXES)


def _cert_hash_of(block):
    if not isinstance(block, dict):
        return ""
    nested = block.get("evidence") or {}
    if isinstance(nested, dict) and nested:
        value = _cert_hash_of(nested)
        if value:
            return value
    value = block.get("certificate_hash") or ""
    cert = block.get("certificate") or {}
    if isinstance(cert, dict):
        value = value or cert.get("hash") or ""
    search = block.get("search") or {}
    if isinstance(search, dict):
        cert2 = search.get("certificate") or {}
        if isinstance(cert2, dict):
            value = value or cert2.get("hash") or ""
        value = value or (search.get("certificate_full") or {}).get("hash") or ""
    return str(value or "")


def effective_level(level, block):
    """按绑定证据的有效等级: proven 须有证书哈希, canonical 须有可信来源。
    无绑定者降为 draft (legacy_unverified 语义)。"""
    level = normalize_level(level)
    block = block if isinstance(block, dict) else {}
    if level == "proven" and not _cert_hash_of(block):
        return "draft"
    if level == "canonical" and not trusted_source(
            block.get("source") or block.get("canonical_source") or ""):
        return "draft"
    return level

EVIDENCE_LEVELS = ("canonical", "proven", "engine_reviewed", "draft")
LEVEL_RANK = {"draft": 0, "engine_reviewed": 1, "proven": 2, "canonical": 3}
PUBLISHABLE_LEVELS = ("canonical", "proven")
REVIEW_REQUIRED_LEVELS = ("engine_reviewed", "draft")

_EVIDENCE_KIND = {
    "canonical": "canonical",
    "proven": "proof",
    "engine_reviewed": "engine",
    "draft": "draft",
}


def normalize_level(value):
    """认得的等级原样返回, 认不出的当 draft (最保守的一档)。"""
    key = str(value or "").strip().lower()
    if key in LEVEL_RANK:
        return key
    return "draft"


def level_rank(level):
    return LEVEL_RANK.get(normalize_level(level), 0)


def publishable(level):
    return normalize_level(level) in PUBLISHABLE_LEVELS


def needs_review(level):
    return normalize_level(level) in REVIEW_REQUIRED_LEVELS


def material_level(material):
    """素材的有效证据等级; 没写就是 draft。
    自报 proven 无证书绑定 / canonical 无可信来源的一律降 draft (§7)。"""
    if not isinstance(material, dict):
        return "draft"
    block = material.get("evidence") or {}
    if not isinstance(block, dict):
        return "draft"
    return effective_level(block.get("level"), block)


def attach_evidence(material, level, **detail):
    """把证据块写进素材 (材料副本, 原样返回同一个 dict)。"""
    block = dict(material.get("evidence") or {})
    block["level"] = normalize_level(level)
    for key, value in detail.items():
        if value is not None:
            block[key] = value
    material["evidence"] = block
    return material


# --------------------------------------------------------------- 检查 ---

def canonical_check(material, claims=None, source="", notes=""):
    """重放与引用检查: 数出来的眼形/气数要跟课件上写的对得上。

    claims 可以写 {"target": "B2", "eyes": [{"coord": "B1", "kind": "true"}],
                   "liberty_count": 2}
    返回一份可写进证据的 verification。
    """
    board = life.board_from_sgf((material or {}).get("sgf") or "")
    if board is None:
        return {"ok": False, "error": "素材的 SGF 解析失败", "level": "draft"}
    claims = claims or {}
    target = claims.get("target")
    report = life.eye_report(board, target) if target else None
    if target and report is None:
        return {"ok": False, "error": f"{target} 上没有棋子", "level": "draft"}
    problems = []
    if report:
        want_libs = claims.get("liberty_count")
        if want_libs is not None and int(want_libs) != report["liberty_count"]:
            problems.append(f"{target} 实际有 {report['liberty_count']} 口气, 写的是 {want_libs}")
        want_stones = claims.get("stone_count")
        if want_stones is not None and int(want_stones) != report["stone_count"]:
            problems.append(f"{target} 的棋块有 {report['stone_count']} 子, 写的是 {want_stones}")
        want_eyes = claims.get("eyes")
        if want_eyes:
            real = {item["coords"][0]: item["kind"] for item in report["eyes"]}
            for item in want_eyes:
                coord = item.get("coord")
                kind = item.get("kind")
                if coord not in real:
                    problems.append(f"{coord} 不是眼位")
                elif real[coord] != kind:
                    problems.append(f"{coord} 是{'真眼' if real[coord] == 'true' else '假眼'}, "
                                    f"写的是{'真眼' if kind == 'true' else '假眼'}")
    answer = claims.get("answer_moves")
    replay = None
    if answer:
        replay = life.replay(board, answer,
                             first_color=str((material or {}).get("turn") or "b"))
        if not replay.get("ok"):
            problems.append(f"标准着法重放失败: {replay.get('error')}")
        elif claims.get("expect_captures") is not None:
            if int(replay.get("captured") or 0) != int(claims["expect_captures"]):
                problems.append(f"重放提子 {replay.get('captured')} 子, 写的是 "
                                f"{claims['expect_captures']} 子")
    # §7/LD-12: canonical 必须同时具备 (a) 可核对的实质声明 (b) 可信审定来源。
    # 空声明/空来源/任意自由文本来源只支持"事实性检查"结果, 不给 canonical。
    substantive = bool(target or answer or claims.get("eyes")
                       or claims.get("liberty_count") is not None
                       or claims.get("stone_count") is not None
                       or claims.get("result") or claims.get("verdict"))
    if not substantive:
        problems.append("没有可核对的声明 (target/eyes/answer_moves 均缺失)")
    if not trusted_source(source):
        problems.append("缺少可信审定来源 (source 须为登记引用或人工复核)")
    payload = {
        "ok": not problems,
        "level": "canonical" if not problems else "draft",
        "source": source,
        "notes": notes,
        "problems": problems,
        "eye_report": report,
        "replay": replay,
        "content_hash": sha256_text((material or {}).get("sgf") or ""),
    }
    return payload


def proof_check(material, target, attacker, claims=None, max_depth=None,
                max_nodes=None, max_seconds=None, to_play=None):
    """有限搜索证明 (v2): 命题按声明构造并独立核验证书后才授予 proven。

    claims 写 {"result": "dead"|"alive"}:
    - dead -> 命题 force_clean_capture (attacker 净提目标链), 须 proven;
    - alive -> 命题 force_stable_life (目标链达 Benson 稳定活), 须 proven。
    只有"搜索字符串与声明一致"不再够 (§7): 必须有证书且对题面哈希、
    规则、历史、行棋方与范围一致, 并通过 life_proof 独立核验。
    规则与历史从素材 SGF 的 Game 取 (RU/KO/同形集), 不硬编码中国规则。
    """
    from .game import Game
    from .life_problem import history_of
    from .life_proof import verify_certificate

    sgf_text = (material or {}).get("sgf") or ""
    try:
        game = Game.from_sgf(sgf_text)
        game.goto_end()
        board, _meta = game.replay(with_history=True)
        ko_rule = game.ko_rule
        hist = history_of(game)
        # 素材声明的 turn 是场景行棋方 (intent 模式无 PL 节点时 SGF 推不出),
        # 优先于 SGF 默认行棋方; 两者都没有再落到攻方。
        material_turn = str((material or {}).get("turn") or "").strip().lower() \
            or hist.get("turn")
        history = {"hashes": hist["hashes"], "turns": hist["turns"],
                   "_status": "known"}
    except Exception:                    # noqa: BLE001
        board = life.board_from_sgf(sgf_text)
        if board is None:
            return {"ok": False, "level": "draft", "error": "素材的 SGF 解析失败"}
        ko_rule = "simple"
        material_turn = None
        history = None
    claims = claims or {}
    want = str(claims.get("result") or "").strip().lower()
    if want not in ("dead", "alive"):
        return {"ok": False, "level": "draft", "error": "声明 result 须为 dead/alive",
                "target": target, "attacker": attacker, "claimed": want,
                "search": None,
                "content_hash": sha256_text(sgf_text)}
    goal_kind = "force_clean_capture" if want == "dead" else "force_stable_life"
    outcome = life.solve(board, target, attacker, max_depth=max_depth,
                         max_nodes=max_nodes, max_seconds=max_seconds,
                         to_play=to_play or material_turn or attacker,
                         goal_kind=goal_kind, ko_rule=ko_rule, history=history)
    certificate = outcome.get("certificate_full")
    verified = False
    if outcome.get("query_verdict") == "proven" and certificate \
            and outcome.get("problem"):
        check = verify_certificate(outcome["problem"], certificate)
        verified = bool(check.get("ok"))
    ok = bool(verified and outcome.get("query_verdict") == "proven")
    result = {
        "ok": ok,
        "level": "proven" if ok else "draft",
        "target": target,
        "attacker": attacker,
        "claimed": want,
        "query_verdict": outcome.get("query_verdict"),
        "position_status": outcome.get("position_status"),
        "certificate_verified": verified,
        "certificate_hash": (certificate or {}).get("hash") if ok else None,
        "search": outcome,
        "content_hash": sha256_text(sgf_text),
    }
    if outcome.get("error"):
        result["error"] = outcome["error"]
    return result


# --------------------------------------------------------------- 台账 ---

class EvidenceLedger:
    """证据台账 + 复核队列。"""

    def __init__(self, store):
        self.store = store

    # -- 登记 --------------------------------------------------------
    def record(self, material_id, level, kind=None, ref="", content_hash="",
               verification=None):
        level = normalize_level(level)
        evidence_id = f"ev-{material_id}-{level}"
        payload = dict(verification or {})
        payload["level"] = level
        row = self.store.save_evidence(evidence_id, kind or _EVIDENCE_KIND.get(level, level),
                                       ref or material_id, content_hash, payload)
        return row

    def entries(self, material_id=None):
        rows = self.store.evidences()
        if material_id is None:
            return rows
        return [row for row in rows if row.get("resource_ref") == material_id]

    def level_of(self, material_id):
        """台账记录的有效最高等级 (没有登记就是 draft);
        无证书的旧 proven / 无可信来源的旧 canonical 降为 draft (§7)。"""
        best = "draft"
        for row in self.entries(material_id):
            verification = row.get("verification") or {}
            if not isinstance(verification, dict):
                continue
            level = effective_level(verification.get("level"), verification)
            if level_rank(level) > level_rank(best):
                best = level
        return best

    def attach(self, material_id, material, level, kind=None, ref="", verification=None,
               content_hash=""):
        """登记一条证据, 并把等级写回素材。"""
        attach_evidence(material, level)
        self.record(material_id, level, kind=kind, ref=ref, content_hash=content_hash,
                    verification=verification)
        return material

    # -- 复核队列 ----------------------------------------------------
    def enqueue(self, material_id, title="", detail=None, level=None, item_id=None):
        level = normalize_level(level or self.level_of(material_id))
        item_id = item_id or f"rv-{material_id}"
        return self.store.add_review_item(item_id, kind="evidence", ref=material_id,
                                          level=level, title=title or material_id,
                                          detail=detail or {})

    def queue(self, status="pending", kind=None):
        return self.store.review_items(status=status, kind=kind)

    def decide(self, item_id, decision, decided_by="", note=""):
        """通过: 补一条 canonical 证据, 素材就能发布; 驳回: 保持原等级。"""
        item = self.store.review_item(item_id)
        if item is None:
            raise CoachError("resource_missing", f"复核项不存在: {item_id}")
        updated = self.store.decide_review_item(item_id, decision, decided_by)
        if decision == "approve":
            material_id = item.get("ref") or ""
            self.record(material_id, "canonical", kind="review",
                        ref=material_id,
                        verification={"level": "canonical", "source": "人工复核",
                                      "review_item": item_id, "reviewer": decided_by,
                                      "note": note})
        return updated
