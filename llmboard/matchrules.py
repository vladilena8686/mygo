"""The single policy shared by the referee, player packets and handouts."""
RULES_VERSION = "2.1"
JUDGE_RULES_VERSION = "2.0"  # Annotation-only changes do not invalidate referee evidence.
ANNOTATION_MAX_LENGTH = 1000
AUTO_JUDGE = {"after_move": 150, "consecutive": 30, "winrate_gt": 0.995,
              "score_lead_gt": 30.0, "visits_gt": 2000, "requested_visits": 3000}


def policy_text():
    p = AUTO_JUDGE
    return (f"比赛规则 v{RULES_VERSION}：第 {p['after_move']+1} 手起逐手评估；"
            f"同一方连续 {p['consecutive']} 手同时满足胜率严格大于 {p['winrate_gt']*100:g}%、"
            f"领先严格大于 {p['score_lead_gt']:g} 目、实际访问数严格大于 {p['visits_gt']}，自动判该方获胜，"
            f"最早第 {p['after_move']+p['consecutive']} 手。裁判请求 {p['requested_visits']} visits；等待评估时暂停下一手。"
            "评估不达标、领先方切换、漏手或修改盘面会中断连续计数。"
            "棋手只能使用现有棋块数气，禁止引擎、推荐着法、模拟落子与搜索。"
            "裁判有权撤回指定手数；撤回后以新盘面和轮次为准，旧版本决策作废，棋手不得擅自恢复被撤回的手。")
