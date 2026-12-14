"""我的棋谱: 已结束的对局 + 上传的 SGF, 附本地平台标签与 KataGo 复盘缓存。

棋谱来源:
- hub:    服务内已结束的对局 (自动纳入, 随对局列表变化)
- upload: 上传到 records/ 的 SGF

平台关联只做本地标签 (platform / platform_id / 黑白账号 / 我执哪一方), 不联网校验。
复盘结果缓存在 .llmboard/reviews/<id>.json, 供列表、详情与教练 agent 复用。
"""

import json
import re
import secrets
import threading

from .game import Game, GameError, normalize_komi
from .review import analyze_game
from .util import now_str, read_text, safe_stem, write_text_atomic

__all__ = ["META_FIELDS", "RecordLibrary"]

META_FIELDS = ("platform", "platform_id", "black_id", "white_id", "my_color", "note", "mine")

# SGF 的 AP 属性说明棋谱出自哪个客户端; 常见值映射成平台名。
PLATFORM_APPS = {
    "foxwq": "野狐", "fox": "野狐", "qqweiqi": "野狐",
    "golaxy": "星阵", "19x19": "星阵",
    "yike": "弈客", "yikeweiqi": "弈客",
    "tygem": "Tygem", "wbaduk": "WBaduk", "ogs": "OGS", "igs": "IGS",
    "sina": "新浪围棋", "cgos": "CGOS",
}
_TEXT_LIMITS = {"platform": 40, "platform_id": 80, "black_id": 80, "white_id": 80, "note": 500}
_MAX_SGF_BYTES = 2 * 1024 * 1024


class RecordLibrary:
    def __init__(self, root, hub=None, actors=None, names=None):
        self.root = root
        self.hub = hub
        # actors(gid) -> {"b": "human"|"katago"|模型, "w": ...} 或 None; names() -> 本人的棋手名集合
        self.actors = actors or (lambda gid: None)
        self.names = names or (lambda: set())
        self.lock = threading.RLock()
        self.dir = self.root / "records"
        self.meta_path = self.root / ".llmboard" / "records.json"
        self.review_dir = self.root / ".llmboard" / "reviews"
        self.meta = self._read()

    # ------------------------------------------------------------ 存储
    def _read(self):
        try:
            data = json.loads(read_text(self.meta_path))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            raise GameError("棋谱标签文件格式无效")
        return {rid: row for rid, row in data.items() if isinstance(row, dict)}

    def _save(self):
        write_text_atomic(self.meta_path, json.dumps(self.meta, ensure_ascii=False, indent=2))

    def _review_path(self, rid):
        return self.review_dir / f"{rid}.json"

    def _labels(self, rid):
        row = self.meta.get(rid) or {}
        return {field: row.get(field) or "" for field in META_FIELDS}

    def _ownership(self, row):
        """只按证据判断归属, 不用 id 前缀之类的猜测。

        mine    : 工作台记录里有 human 一方 / 棋手名命中本人身份 / 手动标记
        other   : 双方都是模型或引擎 (工作台 actors 无 human, 或对局本身带 agent token)
        unknown : 没有任何证据 (既看不出真人, 也看不出全是机器)

        上传不等于本人下棋: 导入别人的棋谱很常见, 归属一律等证据或手动确认。
        """
        gid = str(row.get("game_id") or "")
        actors = self.actors(gid) or {}
        sides = [str(actors.get(side) or "") for side in ("b", "w")]
        if "human" in sides:
            return "mine"
        if any(sides):
            return "other"
        if row.get("tokens"):
            return "other"
        names = self.names()
        if names:
            for field in ("black", "white"):
                if str(row.get(field) or "").strip().lower() in names:
                    return "mine"
        return "unknown"

    # ------------------------------------------------------------ 读取
    def _hub_rows(self):
        if self.hub is None:
            return []
        rows = []
        for summary in self.hub.games_list()["games"]:
            if not summary.get("game_over"):
                continue
            rows.append({
                "id": "g-" + str(summary["id"]),
                "source": "hub",
                "game_id": summary["id"],
                "title": summary.get("title") or "",
                "file": summary.get("file") or "",
                "date": summary.get("date") or "",
                "event": summary.get("event") or "",
                "black": summary.get("black") or "",
                "white": summary.get("white") or "",
                "result": summary.get("result") or "",
                "moves": summary.get("move_number") or 0,
                "size": summary.get("size") or 19,
                "komi": normalize_komi(summary.get("komi")),
                "rules": summary.get("rules") or "",
                "created": summary.get("created") or "",
                "tokens": bool(summary.get("tokens")),
            })
        return rows

    def _upload_rows(self):
        rows = []
        for rid, row in self.meta.items():
            if row.get("source") != "upload":
                continue
            path = self.dir / str(row.get("file") or "")
            if not path.is_file():
                continue
            info = row.get("info") or {}
            rows.append({
                "id": rid,
                "source": "upload",
                "game_id": None,
                "title": row.get("title") or path.stem,
                "file": str(path),
                "date": info.get("date") or "",
                "event": info.get("event") or "",
                "black": info.get("black") or "",
                "white": info.get("white") or "",
                "result": info.get("result") or "",
                "moves": info.get("moves") or 0,
                "size": info.get("size") or 19,
                # 旧记录的缓存 info 里可能还存着 KM[375] 之类的野狐原始值, 读出时归一。
                "komi": normalize_komi(info.get("komi")),
                "rules": info.get("rules") or "",
                "created": row.get("created") or "",
            })
        return rows

    def _rows(self):
        rows = self._hub_rows() + self._upload_rows()
        rows.sort(key=lambda row: (row["date"] or row["created"], row["id"]), reverse=True)
        return rows

    def _cached_review(self, rid):
        try:
            data = json.loads(read_text(self._review_path(rid)))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("ok") else None

    def _view(self, row, with_review=False):
        rid = row["id"]
        cached = self._cached_review(rid)
        stale = bool(cached) and cached.get("move_number") != row["moves"]
        labels = self._labels(rid)
        override = labels.get("mine") or ""
        owner = self._ownership(row)
        if override == "1":
            owner = "mine"
        elif override == "0":
            owner = "other"
        # 平台取用户标注优先, 其次 SGF 的 AP 属性 (platform_of); 列表页与
        # 「关联平台 ID」弹窗共用同一口径, 不再一个显示未关联、一个列出账号。
        labelled_platform = (labels.get("platform") or "").strip()
        view = {
            **row,
            **labels,
            "platform": labelled_platform or self.platform_of(row),
            "owner": owner,
            "mine": owner == "mine",
            "mine_override": override,
            "analyzed": bool(cached) and not stale,
            "stale": stale,
            "analyzed_at": (cached or {}).get("analyzed_at") or "",
            "engine": (cached or {}).get("engine") or "",
            "visits": (cached or {}).get("visits") or 0,
            "sides": (cached or {}).get("sides") or None,
            "summary": (cached or {}).get("summary") or None,
        }
        if with_review:
            view["review"] = cached
        return view

    def _find(self, rid):
        row = next((item for item in self._rows() if item["id"] == rid), None)
        if row is None:
            raise GameError("找不到这份棋谱")
        return row

    def list(self, filters=None):
        filters = filters or {}
        rows = self._rows()
        views = [self._view(row) for row in rows]
        platform = filters.get("platform") or ""
        account = (filters.get("account") or "").strip().lower()
        query = (filters.get("q") or "").strip().lower()
        my_color = filters.get("my_color") or ""
        source = filters.get("source") or ""
        analyzed = filters.get("analyzed") or ""
        scope = filters.get("scope") or "mine"
        selected = []
        for view in views:
            if scope != "all" and view["owner"] != "mine":
                continue
            if platform and view["platform"] != platform:
                continue
            if source and view["source"] != source:
                continue
            if my_color and view["my_color"] != my_color:
                continue
            if analyzed == "1" and not view["analyzed"]:
                continue
            if analyzed == "0" and view["analyzed"]:
                continue
            if account and account not in " ".join(
                    (view["black_id"], view["white_id"], view["black"], view["white"])).lower():
                continue
            if query and query not in " ".join(
                    (view["title"], view["event"], view["black"], view["white"],
                     view["platform"], view["platform_id"], view["note"])).lower():
                continue
            selected.append(view)
        platforms = sorted({view["platform"] for view in views if view["platform"]})
        accounts = sorted({value for view in views
                           for value in (view["black_id"], view["white_id"]) if value})
        return {"records": selected, "total": len(selected),
                "platforms": platforms, "accounts": accounts}

    def get(self, rid):
        return self._view(self._find(str(rid)), with_review=True)

    # ------------------------------------------------------------ 平台账号
    def platform_of(self, row):
        """棋谱属于哪个平台: 优先用用户标的, 其次读 SGF 的 AP 属性。"""
        labelled = (row.get("platform") or "").strip()
        if labelled:
            return labelled
        app = str((row.get("info") or {}).get("app") or "").strip().lower()
        if not app:
            try:
                head = read_text(row["file"])[:600]
            except OSError:
                return ""
            found = re.findall(r"AP\[([^\]]*)\]", head)
            app = found[-1].strip().lower() if found else ""
        if not app:
            return ""
        key = app.split(":")[0].strip()
        if key == "llmboard":
            return ""   # 本工作台自己产生的对局不是平台棋谱
        return PLATFORM_APPS.get(key, key)

    def platform_accounts(self):
        """汇总所有棋谱里出现过的平台账号, 供「关联平台 ID」弹窗勾选。"""
        groups = {}
        for row in self.list({"scope": "all"})["records"]:
            platform = self.platform_of(row)
            if not platform:
                continue
            for color, key, name_key in (("b", "black_id", "black"), ("w", "white_id", "white")):
                # 没填账号时用棋谱署名顶上, 上传的 SGF 里 PB/PW 就是平台昵称。
                account = (row.get(key) or row.get(name_key) or "").strip()
                if not account:
                    continue
                bucket = groups.setdefault(platform, {})
                item = bucket.setdefault(account, {"id": account, "records": 0,
                                                   "colors": set(), "mine": False})
                item["records"] += 1
                item["colors"].add(color)
                if row.get("mine"):
                    # 只认领「我执的那一方」的账号: 一盘棋标为我的时不能把
                    # 对手的账号也预勾为我的 (弹窗双勾的来源)。
                    my_color = str(row.get("my_color") or "")
                    if my_color:
                        is_mine = my_color == color
                    else:
                        names = {str(n).strip().lower() for n in self.names()
                                 if str(n).strip()}
                        is_mine = account.strip().lower() in names or \
                            str(row.get(name_key) or "").strip().lower() in names
                    if is_mine:
                        item["mine"] = True
        platforms = []
        for name in sorted(groups):
            accounts = sorted(groups[name].values(), key=lambda item: (-item["records"], item["id"]))
            platforms.append({"name": name, "accounts": [
                {"id": item["id"], "records": item["records"], "colors": sorted(item["colors"]),
                 "mine": item["mine"]} for item in accounts]})
        return {"platforms": platforms,
                "total": sum(len(row["accounts"]) for row in platforms)}

    def claim_accounts(self, items, mine=True):
        """把选中的平台账号标成「我的」: 这些账号参与的对局一并认领, 并记录我执哪一方。"""
        if not isinstance(items, list) or len(items) > 200:
            raise GameError("账号列表格式无效")
        wanted = set()
        for item in items:
            if not isinstance(item, dict):
                raise GameError("账号列表格式无效")
            platform = str(item.get("platform") or "").strip()
            account = str(item.get("id") or "").strip()
            if not platform or not account:
                raise GameError("账号需要同时给出平台与 ID")
            wanted.add((platform, account))
        if not wanted:
            return {"claimed": 0}
        claimed = 0
        for row in self.list({"scope": "all"})["records"]:
            platform = self.platform_of(row)
            if not platform:
                continue
            for color, key, name_key in (("b", "black_id", "black"), ("w", "white_id", "white")):
                account = (row.get(key) or row.get(name_key) or "").strip()
                if (platform, account) not in wanted:
                    continue
                with self.lock:
                    entry = self.meta.setdefault(row["id"], {})
                    entry["mine"] = "1" if mine else "0"
                    if mine and not entry.get("my_color"):
                        entry["my_color"] = color
                    # 用署名认领时把账号固定下来, 以后重新导入也认得。
                    if mine and not entry.get(key):
                        entry[key] = account
                    self._save()
                claimed += 1
                break
        return {"claimed": claimed}

    # ------------------------------------------------------------ 写入
    def save_meta(self, rid, body):
        row = self._find(str(rid))
        updates = {}
        for field in META_FIELDS:
            if field not in body:
                continue
            value = body[field]
            if field == "mine":
                value = str(value or "")
                if value not in ("", "0", "1"):
                    raise GameError("对局归属只能是自动、我的或不是我的")
                updates[field] = value
                continue
            if field == "my_color":
                value = str(value or "").lower()
                if value not in ("", "b", "w"):
                    raise GameError("我执哪一方请选择黑、白或不指定")
                updates[field] = value
                continue
            if value is None:
                value = ""
            if not isinstance(value, str) or len(value) > _TEXT_LIMITS[field]:
                raise GameError(f"{field} 限 {_TEXT_LIMITS[field]} 字")
            updates[field] = value.strip()
        with self.lock:
            entry = self.meta.setdefault(row["id"], {})
            entry.update(updates)
            self._save()
        return self._view(row)

    def add_upload(self, text, filename="", title=""):
        if not isinstance(text, str) or not text.strip():
            raise GameError("请上传 SGF 棋谱内容")
        if len(text.encode("utf-8")) > _MAX_SGF_BYTES:
            raise GameError("棋谱文件超过 2MB")
        game = self._parse(text)
        state = game.state_dict()
        if state["move_number"] < 1:
            raise GameError("棋谱里没有着法")
        name = str(title or filename or "棋谱").strip()
        if len(name) > 80:
            raise GameError("棋谱名称限 80 字")
        if name.lower().endswith(".sgf"):
            name = name[:-4].strip() or "棋谱"
        rid = "u-" + secrets.token_hex(6)
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"{safe_stem(name)}-{rid[2:]}.sgf"
        info = state["game_info"]
        entry = {
            "source": "upload",
            "file": path.name,
            "title": name,
            "created": now_str(),
            "info": {
                "date": info.get("DT") or now_str()[:10],
                "event": info.get("EV") or "",
                "black": info.get("PB") or "",
                "white": info.get("PW") or "",
                "result": info.get("RE") or "",
                "moves": state["move_number"],
                "size": state["size"],
                "komi": normalize_komi(info.get("KM")),
                "rules": info.get("RU") or "",
            },
        }
        write_text_atomic(path, text)
        with self.lock:
            self.meta[rid] = entry
            self._save()
        return self._view(self._find(rid))

    def remove(self, rid):
        row = self._find(str(rid))
        if row["source"] != "upload":
            raise GameError("对局请在「对局」页删除")
        with self.lock:
            entry = self.meta.pop(row["id"], None) or {}
            self._save()
        try:
            (self.dir / str(entry.get("file") or "")).unlink()
        except OSError:
            pass
        try:
            self._review_path(row["id"]).unlink()
        except OSError:
            pass
        return {"removed": row["id"]}

    # ------------------------------------------------------------ 复盘
    @staticmethod
    def _parse(text):
        try:
            game = Game.from_sgf(text)
        except Exception as exc:  # noqa: BLE001 - sgf 解析器的异常类型不统一
            raise GameError(f"SGF 解析失败: {exc}") from exc
        game.goto_end()
        return game

    def sgf_text(self, rid):
        row = self._find(str(rid))
        if row["source"] == "hub":
            return self.hub.session(row["game_id"]).sgf_text()
        return read_text(row["file"])

    def game(self, rid):
        return self._parse(self.sgf_text(rid))

    def analyze(self, rid, engine, visits=200, thresholds=None, progress=None):
        row = self._find(str(rid))
        result = analyze_game(self.game(row["id"]), engine, visits=visits,
                              thresholds=thresholds, progress=progress)
        if not result.get("ok"):
            return result
        result["analyzed_at"] = now_str()
        result["record_id"] = row["id"]
        write_text_atomic(self._review_path(row["id"]),
                          json.dumps(result, ensure_ascii=False, indent=2))
        return result

    # ------------------------------------------------------------ 汇总
    def stats(self, filters=None, worst=12):
        """跨棋谱汇总, 供教练 agent 与列表页使用。"""
        listing = self.list(filters)["records"]
        analyzed = [row for row in listing if row["analyzed"]]
        totals = {"moves": 0, "perfect": 0, "great": 0, "good": 0, "bad": 0}
        top3 = score_drop = winrate_drop = 0.0
        worst_moves = []
        for row in analyzed:
            for color in ("b", "w"):
                if row["my_color"] and row["my_color"] != color:
                    continue
                side = (row["sides"] or {}).get(color) or {}
                moves = side.get("moves") or 0
                if not moves:
                    continue
                totals["moves"] += moves
                for grade in ("perfect", "great", "good", "bad"):
                    totals[grade] += side.get(grade) or 0
                top3 += (side.get("top3_rate") or 0) * moves
                score_drop += (side.get("avg_score_drop") or 0) * moves
                winrate_drop += (side.get("avg_winrate_drop") or 0) * moves
            review = self._cached_review(row["id"]) or {}
            for move in review.get("moves") or []:
                if not move.get("grade") or not (move.get("score_drop") or 0) > 0:
                    continue
                if row["my_color"] and move.get("color") != row["my_color"]:
                    continue
                worst_moves.append({
                    "record_id": row["id"], "title": row["title"], "n": move.get("n"),
                    "color": move.get("color"), "coord": move.get("coord"),
                    "grade": move.get("grade"), "rank": move.get("rank"),
                    "score_drop": move.get("score_drop"), "winrate_drop": move.get("winrate_drop"),
                    "best_move": move.get("best_move"),
                })
        worst_moves.sort(key=lambda item: -(item["score_drop"] or 0))
        moves = totals["moves"]
        graded = sum(totals[grade] for grade in ("perfect", "great", "good", "bad"))
        return {
            "records": len(listing), "analyzed": len(analyzed),
            "moves": moves, "graded": graded,
            "grades": {grade: totals[grade] for grade in ("perfect", "great", "good", "bad")},
            "top1_rate": (totals["perfect"] / graded) if graded else None,
            "top3_rate": (top3 / moves) if moves else None,
            "avg_score_drop": (score_drop / moves) if moves else None,
            "avg_winrate_drop": (winrate_drop / moves) if moves else None,
            "worst": worst_moves[:max(1, int(worst or 12))],
        }
