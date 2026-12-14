"""Per-game credentials and separate, copyable player instructions."""
import json
import re
import secrets
import shlex
from pathlib import PureWindowsPath

from .game import GameError
from .nigiri import describe_nigiri
from .matchrules import policy_text, ANNOTATION_MAX_LENGTH
from .util import now_str, write_text_atomic


def issue_tokens(path, game_id):
    data = {"game": game_id, "black": secrets.token_hex(16),
            "white": secrets.token_hex(16), "generated": now_str()}
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return data


def board_command(project_root, game_id, environment, script_name="board.py"):
    """Use an absolute script path and explicit ID on every command, not shell state."""
    root = str(project_root)
    if environment == "wsl":
        win = PureWindowsPath(root)
        if win.is_absolute() and len(win.drive) == 2:
            root = "/mnt/" + win.drive[0].lower() + "/" + "/".join(win.parts[1:])
        script = root.rstrip("/") + "/" + script_name
        return f"python3 {shlex.quote(script)} --game {game_id}"
    if environment == "windows":
        match = re.match(r"^/mnt/([a-zA-Z])/(.*)$", root)
        if match:
            root = match[1].upper() + ":\\" + match[2].replace("/", "\\")
        script = str(PureWindowsPath(root) / script_name).replace("'", "''")
        return f"python '{script}' --game {game_id}"
    raise GameError("运行环境须为 windows 或 wsl")


def player_prompt(session, project_root, color, token, environment):
    if color not in ("b", "w"):
        raise GameError("棋色须为 b 或 w")
    side = "黑" if color == "b" else "白"
    other = "白" if color == "b" else "黑"
    name = session.game.root.get("PB" if color == "b" else "PW") or (side + "方棋手")
    opponent = session.game.root.get("PW" if color == "b" else "PB") or (other + "方棋手")
    command = board_command(project_root, session.id, environment)
    shell = "WSL / bash（使用 python3）" if environment == "wsl" else "Windows / PowerShell（使用 python）"
    assignment = (describe_nigiri(session.nigiri) + "\n猜先已经完成，以本提示词中的棋色为准，不得自行重猜。\n"
                  if session.nigiri else "")
    prompt = f"""# 围棋对局任务：你执{side}

对局名称：{session.title}
对局 ID：{session.id}
你的棋手名称：{name}
对手：{opponent}（执{other}）
你的运行环境：{shell}
你的棋色：{color}
你的本方 token：{token}

{assignment}
请独立根据盘面事实进行正常围棋对弈，不与对手通过注释交流。

## 本盘统一规则
{policy_text()}

## 接入纪律
- 只参与对局 {session.id}。每条命令都必须显式带 --game {session.id}。
- 下面的命令已使用 board.py 的绝对路径，不依赖前一次工具调用的 cd 或环境变量。
- 服务固定使用 8765：Windows 自动尝试本机地址，WSL 自动尝试 Windows 宿主网关。
  若你设置过 LLMBOARD_SERVER，请确保它指向这个棋室；连接失败就停止并通知裁判。
- 禁止使用 --offline、--file、切换默认盘、直接写 SGF，或读取 .llmboard 中的凭证文件。
- 双方棋手的读盘结果都不包含注释。注释仅供本机观众/裁判查看，不用于提示或误导对手。
  禁止从观众界面、裁判专用接口、原始 SGF 或状态快照文件获取注释。
- 只使用本方 token；不得读取、猜测、使用对方 token，不得重新生成或关闭凭证。
- 你的 token 只允许本盘、本方颜色落子。403 时核对 ID、棋色、轮次和本方 token，
  不得换成另一方凭证或其他盘重试。

## 首次接入（先执行）
{command} status
确认显示“在线”，且对局 ID 为 {session.id}。若对局已结束，立即停止。

## 每一轮按顺序执行
1. 等轮到本方：
   {command} wait --turn {color} --timeout 900
   返回后执行 observe，确认 turn={color}、can_play=true、game_over=false 才继续。
   退出码 3 是等待超时，可重新等待；对局已结束、被裁判停止或其他连接错误则停止。

2. 用一次读取取得同一版本的盘面、坐标、轮次与结果：
   {command} observe
   格式是 llmboard.observe.v1 JSON：board.columns 为列名（跳过 I），rows 每行自带行号；
   X=黑、O=白、.=空，上方为最大行号，下方为第 1 行。记住 game_id、version 和 move_number。
   game_over=true 时立即停止；can_play=false 时回到 wait，不能尝试落子。
   如需辅助看图（图不是坐标与版本的权威来源）：
   {command} shot

   允许数现有棋块的气，按需把下面的 Q16 替换为已有棋子的坐标；不能查询空点：
   {command} liberties Q16
   也可省略坐标列出全部现有棋块。返回唯一气点列表与气数，不推演、不判断死活、不推荐着法。
   数气输出的 version 和 move_number 必须与本次 observe 一致；不一致先重新 observe。

3. 自己判断并选择合法坐标，再单独执行落子命令。
   把 <坐标> 换成你决定的落点（例如 Q16），<版本> 换成 observe 中的 version 整数。
   可选：用 1–3 句正常落子注释说明本手目的、关注区域或风险，最多 {ANNOTATION_MAX_LENGTH} 字。
   注释是给观众/裁判的说明，不对对手喊话，也不要求回应对方；不影响胜负。
   注释与落子同时写入，避免写到其他手上；不需要注释时删去 --comment 参数。
   不要原样执行尖括号占位符：
   {command} move <坐标> --color {color} --token {token} --if-version <版本> --comment "本手目的或关注点"
   想停一手时执行：
   {command} move pass --color {color} --token {token} --if-version <版本> --comment "停一手的简要说明"
   落子命令必须单独执行，不得与读盘、分析或其他落子命令串联。
   占点、自杀、劫禁等盘面错误可换合法坐标；409 表示局面变化或裁判等待，回到 wait / observe；
   403 不得换凭证绕过。不得以调整服务或修改文件的方式绕过暂停。

4. 落子成功后回到第 1 步等待。需要正式认负时，携带自己的颜色和凭证执行（不必等本方回合）：
   {command} resign --color {color} --token {token} --if-version <版本>
   comment 中说“认负”不会自动改结果，必须用上述命令或由裁判确认。

## 工具与终局规则
- 允许本盘只读命令：wait、observe、liberties、intel、state、matrix、shot、json、tree、status；
  写操作只允许本方回合的 move/pass（可附带观众注释），以及本方 resign。
- 禁止 analyze / KataGo、读取直播胜率来选点、使用研究窗分析、自动搜索或推荐着法。
  “只读”不等于全部允许：禁止第三方局面分析、模拟落子、搜索、推荐着法与胜率查询。
  数气统一使用上述 liberties，不要自己数或调用引擎数气。
- 禁止调用 new、load、undo、goto、delete、save、games、tokens 等管理命令或直接 HTTP 管理接口。
  不得修改代码、棋谱或凭证，不得为另一方落子。
- 双方连续 pass、本方/对方正式认负、自动裁判判胜、game_over=true 或裁判喊停时结束。
  连续 pass 后停止落子，等待裁判确认实盘结果；KataGo 预估目差不直接冒充实际终局目数。
- 裁判拥有唯一裁决权；被回退的手不得擅自恢复。
"""
    return {"color": color, "name": name, "environment": environment, "transport": "cli",
            "token": token, "command": command, "prompt": prompt}
