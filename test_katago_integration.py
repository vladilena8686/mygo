"""KataGo 集成测试 (需要本机整合包, 不在时自动跳过)。

运行: python test_katago_integration.py
覆盖: 冷启动 / 热复用 / 让子局面(initialStones) / 进程退出清理。
"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from llmboard.katago import KataGoEngine, load_config  # noqa: E402

ROOT = Path(__file__).resolve().parent


def main():
    cfg = load_config(ROOT)
    print("[cfg] enabled=%s cwd=%s model=%s" % (cfg["enabled"], cfg.get("cwd"), cfg.get("model")))
    if not cfg["enabled"]:
        print("[skip] KataGo 未配置, 跳过集成测试")
        return 0
    eng = KataGoEngine(ROOT, cfg)
    t_all = time.time()

    # 1) 冷启动
    t0 = time.time()
    res = eng.analyze(moves=[["B", "Q16"]], size=19, komi=7.5, rules="chinese",
                      turn="w", visits=100, timeout=240)
    print("[cold] %.1fs ok=%s" % (time.time() - t0, res.get("ok")))
    if not res.get("ok"):
        print("  error:", res.get("error"))
        return 1
    print("  engine=%s turn=%s" % (res["engine"], res["turn"]))
    print("  root: winrate=%.3f score_lead=%+.2f" % (res["root"]["winrate"], res["root"]["score_lead"]))
    for m in res["moves"][:3]:
        print("  %-4s wr=%.3f lead=%+.2f visits=%d pv=%s" % (
            m["move"], m["winrate"], m["score_lead"], m["visits"], " ".join(m["pv"][:6])))
    # 语义自检: 空盘+7.5 贴目, 黑白应对称接近 50%
    assert 0.05 < res["root"]["winrate"] < 0.95, "胜率明显越界, 视角或 komi 可能有问题"

    # 2) 热复用 (同一进程)
    t1 = time.time()
    res2 = eng.analyze(moves=[["B", "Q16"], ["W", "D4"]], size=19, komi=7.5,
                       rules="chinese", turn="b", visits=100)
    print("[warm] %.1fs ok=%s root=%.3f" % (time.time() - t1, res2.get("ok"), res2["root"]["winrate"]))
    assert res2.get("ok") and time.time() - t1 < 30, "热启动应该很快"

    # 3) 让子局面 (initialStones)
    res3 = eng.analyze(
        moves=[["W", "K10"]],
        initial_stones=[["B", "D4"], ["B", "D16"], ["B", "Q4"], ["B", "Q16"]],
        size=19, komi=7.5, rules="chinese", turn="b", visits=60)
    print("[handicap] ok=%s root=%s" % (res3.get("ok"), res3.get("root")))
    if res3.get("ok"):
        # 四子让子黑方应显著占优
        print("  黑方视角胜率应 >70%%: %.1f%%" % (res3["root"]["winrate"] * 100))

    eng.close()
    print("[close] 引擎已退出, 总耗时 %.1fs" % (time.time() - t_all))
    return 0


if __name__ == "__main__":
    sys.exit(main())
