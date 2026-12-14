"""Local referee rollback: SGF is the commit record, audit and backup precede it."""
import json
import uuid

from . import sgf
from .catalog import finished, position_epoch
from .game import Game, GameError, vertex_to_human
from .util import now_str, write_text_atomic


def rollback(session, moves, if_version, reason=""):
    """Caller must verify local operator access. Lock serializes with player writes."""
    with session.cond:
        if session.check_external():
            session._bump()
        if session.closed or finished(session.game):
            raise GameError("本盘已结束；裁判撤回适用于正在进行的对局")
        if type(if_version) is not int or if_version != session.version:
            return {"ok": False, "conflict": True, "error": "盘面已变化，请重新查看最新手数再撤回；未执行"}
        before = session.game
        path = [node for node in before.path() if before._move_of(node)]
        if type(moves) is not int or not 1 <= moves <= len(path):
            raise GameError(f"撤回手数须为 1 至 {len(path)} 的整数")
        if not isinstance(reason, str) or len(reason) > 500:
            raise GameError("撤回说明须为不超过 500 字的文本")
        event_id = uuid.uuid4().hex
        epoch = position_epoch(before) + 1
        backup = session.root / "games" / "_backup" / "referee" / f"{event_id}.sgf"
        audit = session.root / ".llmboard" / "referee-actions" / f"{event_id}.json"
        event = {"id": event_id, "type": "rollback", "at": now_str(), "game_id": session.id,
                 "from_move": len(path), "to_move": len(path)-moves, "moves": moves,
                 "from_version": session.version, "to_version": session.version+1,
                 "position_epoch": epoch, "reason": reason, "backup": str(backup),
                 "withdrawn": [{"color": before._move_of(node)[0], "node_id": node.id,
                                "coord": vertex_to_human(before._move_of(node)[1], before.size)} for node in path[-moves:]],
                 "status": "prepared"}
        # All fallible preparation happens before replacing the authoritative SGF.
        write_text_atomic(backup, before.to_sgf())
        write_text_atomic(audit, json.dumps(event, ensure_ascii=False, indent=2)+"\n")
        # The official live SGF retains one effective line. All original branches
        # are in the full backup; none can revive via restart or goto_end.
        target = path[-moves-1] if len(path) > moves else before.root
        active = before.path()
        retained = active[:active.index(target)+1]
        game = Game(before.size)
        game.root.props = {key:list(value) for key,value in retained[0].props.items()}
        parent = game.root
        for i, original in enumerate(retained[1:], 1):
            node = sgf.Node(i, {key:list(value) for key,value in original.props.items()})
            node.parent = parent
            parent.children = [node]
            parent = node
        game.current = parent
        game.root.set("XRV", str(epoch))
        game.root.set("XRI", event_id)
        # Re-index after truncation, matching from_sgf/current_copy on restart.
        game = Game.from_sgf(game.to_sgf())
        game.goto_end()
        if session.referee:
            old_events = session.referee.data.get("events", [])
            session.referee.store(dict(session.referee.empty(), events=old_events+[
                {key: event[key] for key in ("type", "at", "from_move", "to_move", "position_epoch")}]))
            session.referee.pending = None
        session.game = game
        try:
            session._persist()
        except Exception:
            session.game = before
            raise
        session.evaluation = {}
        session._evaluation_attempt = 0
        session._bump()
        event["status"] = "committed"
        try:
            write_text_atomic(audit, json.dumps(event, ensure_ascii=False, indent=2)+"\n")
        except OSError:
            # The prepared audit + SGF XRI/XRV still prove which event committed.
            event["status"] = "committed_audit_pending"
        # Do not publish operator reason, backup path or private annotations.
        public = {key: event[key] for key in ("id", "type", "at", "from_move", "to_move", "moves", "position_epoch")}
        return {"ok": True, "intervention": public, "backup": str(backup), "audit": str(audit)}
