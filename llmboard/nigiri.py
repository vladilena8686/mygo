"""Resolve nigiri once, before names, credentials and invitations are assigned."""
import secrets

from .game import GameError
from .util import now_str


def draw_nigiri(player_a, player_b, guess):
    if guess not in ("odd", "even"):
        raise GameError("猜先须选择 odd（单）或 even（双）")
    # Ten odd and ten even outcomes: each guess has exactly a 1/2 chance.
    stones = secrets.randbelow(20) + 1
    parity = "odd" if stones % 2 else "even"
    return {"method": "nigiri", "player_a": player_a, "player_b": player_b,
            "guess": guess, "stones": stones, "parity": parity,
            "player_a_color": "b" if guess == parity else "w",
            "decided_at": now_str()}


def describe_nigiri(result):
    a, b = result["player_a"], result["player_b"]
    a_black = result["player_a_color"] == "b"
    guess = "单" if result["guess"] == "odd" else "双"
    parity = "单" if result["parity"] == "odd" else "双"
    return (f"猜先：{a} 猜{guess}，抓得 {result['stones']} 子（{parity}），"
            f"{'猜中' if a_black else '未猜中'}。"
            f"黑方：{a if a_black else b}；白方：{b if a_black else a}。")
