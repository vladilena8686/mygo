"""Player-facing exports never contain annotations. Full notes use the local viewer channel."""
from . import sgf


ANNOTATION_PROPERTIES = frozenset({"C", "GC", "N", "DM", "GB", "GW", "HO", "UC", "V",
                                   "BM", "DO", "IT", "TE", "LB", "AR", "CR", "DD", "MA",
                                   "SL", "SQ", "TR"})


def public_sgf(text):
    root = sgf.parse_one(text)
    for node in root.walk():
        for key in ANNOTATION_PROPERTIES:
            node.props.pop(key, None)
    return sgf.stringify(root) + "\n"


def player_packet(value):
    """Copy, never redact the live session or the on-disk SGF in place."""
    if isinstance(value, list):
        return [player_packet(item) for item in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, item in value.items():
        if key in ("comment", "current_comment"):
            out[key] = ""
        elif key in ("recent_comments", "comments", "annotations"):
            continue
        elif key == "hasComment":
            out[key] = False
        elif key in ANNOTATION_PROPERTIES:
            continue
        elif key == "sgf" and isinstance(item, str):
            out[key] = public_sgf(item)
        else:
            out[key] = player_packet(item)
    return out


def viewer_annotations(game, version=None, include_sgf=False):
    packet = {"ok": True, "version": version,
              "comments": {str(node.id): node.get("C") for node in game.root.walk() if node.get("C")},
              "visibility": "local_viewer_only"}
    if include_sgf:
        packet["sgf"] = game.to_sgf()
    return packet
