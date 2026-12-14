# mygo 棋盘、对弈与接口参考

[返回教学首页](../README.md) · [当前工作台](#ai-围棋工作台) · [命令行](#给-llm--agent-的命令) · [HTTP API](#http-api备用--进阶)

本文保留了项目早期的棋盘使用说明和历史接口。当前学习入口是 `/ai#coach`。

给围棋社做的「**LLM 可操作的围棋盘**」：本地 Web GUI + SGF 棋谱引擎 + 命令行 / HTTP 接口。
任意 LLM（Codex / DeepSeek / Claude / GPT…）用**一条命令**就能读写棋盘现状；GUI 与 LLM
操作同一个棋盘，实时双向同步。**一个服务可同时托管多盘棋**（含多场 LLM 对 LLM），
复盘分析在棋谱页完成，不影响任何对局。

```
┌────────────┐  一条命令 (--game <id>)  ┌───────────────────────────────┐
│  多个 LLM   │ ───────────────────────▶ │  board.py (CLI)               │
│ (各执一色)  │ ◀─────────────────────── │  HTTP API (:8765) · 多盘 Hub  │ ──▶ KataGo 引擎 (可选)
└────────────┘  矩阵/现状/战况            └──────────┬────────────────────┘
                                                    │ 每盘独立事实源 (原子写盘)
      GUI (浏览器 :8765) ◀── 各盘独立轮询同步 ──▶ games/*.sgf + *.state.txt
      棋谱复盘 / AI 选点 ◀── 只读分析, 不写盘 ───┘
```

### 棋局大厅（已停用）

> 2026-12 起旧页面全部停用：`/` 302 跳到 `/ai`，`/lobby`、`/g/<id>/`、`/study`、`/tournament` 一律返回 410。对局只在 AI 工作台创建与管理；HTTP API 仍然保留，供 CLI 与脚本使用。以下内容仅作历史说明。

原大厅入口（`http://127.0.0.1:8765/lobby`，已停用）：

| 入口 | 行为 |
| --- | --- |
| 新建对局 | 创建独立的自由打谱棋盘，可落子、回退、开分支、注释 |
| 人机对局 | 选择执黑/执白、路数、让子与思考量，KataGo 在自己的回合自动应手；未配置引擎时不能创建 |
| 历史对局 | 导入外部 SGF、查看保存的打谱/人机/LLM 棋谱，可按模式筛选并搜索棋手或标题 |
| 直播对局 | 查看正在进行的 LLM 对局，卡片显示双方、手数、黑方胜率和领先目数，点击卡片进入观战 |

- 「发起直播」自动创建独立对局 ID 和黑白双方 token，并打开「棋手接入」面板。
  分别选择黑、白 agent 的 Windows/WSL 环境，再点「复制黑方完整提示词」和
  「复制白方完整提示词」发给对应棋手即可；每条命令均带本盘 ID，每份提示词只含本方 token。
  在棋盘顶部也能重新打开面板，切换环境或重新打开不会轮换凭证。
  本方棋手名称包含 `GPT`（不区分大小写）时，自动生成 App Server 后台控制程序的专用提示词，
  包含完整启动块、对局 ID、本方棋色和凭证；不再让模型逐手执行长时间 wait。
  其他模型保留通用 CLI 流程。刷新页面后重新打开接入面板即可取得新提示词。
- 导入 SGF 会创建新记录，原有对局不被覆盖；已有 `games/` 中的普通 SGF 会自动登记到历史。
  `_backup/` 和下划线开头的备份文件不进入大厅；移出列表的棋谱不会在重启后自动回来。
- 落子后的对局自动出现在历史中，空盘可点「保存到历史」。进行中的 LLM 棋局可以同时出现在
  直播和历史列表；「结束直播」、写入结果或连续两次 pass 后不再显示为直播。
- 直播、人机和已结束棋谱的浏览位置独立于棋手的当前位置，前进/后退不写 SGF；
  人机回看时需点「回到对局」后继续落子。自由打谱仍可回退后创建变化。
- 每盘进行中的棋局都有独立的「裁判撤回」，适用于任意厂商的 LLM、自由打谱和人机对局。
  裁判在本机浏览器回到最新盘面后，选择撤回最近几手，可填写说明；确认后真实撤回比赛进度，
  保留完整备份和操作记录。它与「上一手」回看不同。撤回使旧版本决策作废，双方按新盘面与轮次继续；
  LLM 的优势连续计数重新开始。详见 [裁判撤回说明](referee-rollback.md)。
- 大厅每 3 秒同步；KataGo 评估在后台排队，按盘与完整局面分别缓存，统一显示黑方视角。
  新手落下后丢弃旧局面结果；等待中、引擎未启用或分析失败时不会显示虚构胜率。
- 注册表 v1 会保留原有 ID、路径和默认盘，迁移为 v2 的模式/历史/结束标记；不重写已有棋谱。

### 历史参考 · 六席棋会

「六席棋会」仅作历史参考，不属于本项目的功能实现。`/tournament` 路由已停用（410）。双击 `start_tournament.bat` 可离线打开参考页面
`web/tournament.html`。这是独立、无需依赖的单文件 GUI，不调用棋局 API 或模型。

- 预置 DeepSeek V4.1 Flash、MiMo V2.6 Pro、GLM-5.3 Flash、Qwen3.8 Flash、
  MiniMax M3.1 Flash、GPT-6.1 Sol。首次打开立即随机生成首轮三组对阵。
- 每盘手填黑胜/白胜/和棋，可补充结果说明、手数；点「保存结果」后更新积分榜。
  本轮全部结果保存后解锁下一轮；未保存的其他盘输入会保留，并阻止提前推进。
- 固定四轮瑞士赛：六人每轮各下一局，共 12 局；第四轮继续按积分配对。
  优先避免重复对手，再最小化积分差、平衡黑白；若前三轮留下的对阵结构无法完全避开重复，
  第四轮只允许最少数量的重复对阵，并在面板注明。
- 四轮成绩累计排名：胜 1 分、和 0.5 分、负 0 分；同分依次比较对手分、并列组相互成绩，
  完全相同则并列。第四轮全部录入后由裁判确认结束，不再设置决赛或决赛加赛。
- 旧版本记录自动兼容，保留前三轮抽签、结果及最近 30 次撤销记录；迁移前保存浏览器原始备份。
  旧版已生成的决赛、加赛完整保存在归档和导出 JSON 内，不计入四轮瑞士积分。
- 历史轮次只读，可撤销下一轮配对后更正旧结果。
- 第四轮尚无结果时，可通过「导入备份」导入裁判配对方案（`llm-go-cup.pairing.v1`）。
  方案必须匹配当前前三轮的选手、对阵及结果，并保持重复对阵数量最少；只替换第四轮，
  保留前三轮全部结果、备注、手数和撤销记录。第四轮已有结果或记录时拒绝替换。
  调整理由和原配对一并保存，可通过「撤销」恢复；此操作不创建或修改正式棋局。
- **结果存储在当前浏览器本地**，不会改写棋谱、凭证或棋局状态。刷新和关闭后保留。
  建议每轮导出 JSON 备份；另一浏览器或另一入口（离线文件 / HTTP）需要导入备份继续。
  多窗口同时使用时会阻止旧窗口覆盖新记录；存储失败时显示导出提醒。
- 「新赛事」可修改名称和六名选手，重新随机首轮。创建前建议导出上一届记录。

逻辑验证：`node --test test_tournament.js`（含四轮配对、最少重复对阵、积分排名、
旧记录迁移、备份校验和存储恢复）。

### AI 围棋工作台

Windows 桌面版可双击 `dist/GoStudio/GoStudio.exe` 或项目里的 `start_gui.bat` 打开。保留整个 `GoStudio` 目录，应用自带界面渲染运行时。桌面版自动使用当前项目的棋局、题库与 KataGo 配置，也可通过 `GoStudio.exe --workspace <目录>` 指定工作区。

在项目目录运行 `python build_desktop.py` 可重新生成桌面版。桌面窗口会复用同一工作区正在运行的服务，或启动自己的本机服务。退出窗口会停止随它启动的服务。

运行 `python serve.py --host 127.0.0.1 --daemon` 后，打开 [弈间 AI 围棋工作台](http://127.0.0.1:8765/ai)。

- **对弈**支持人类、API 模型、Harness 和 KataGo 棋手，提供 9、13、19 路棋盘、分批自动落子和 SGF 导出。Harness 棋手使用页面生成的 Python 指令观察、等待和落子。
- **Go Bench**使用固定公共基准。习题练习分三层进入：先选级别（37 个磁贴，入门、18 级至 1 级、准 1 段至 9 段），进入后选该级别的题型（单元卡片显示已做/总题数），再进入题目列表（每题一块缩略棋盘，标出已做对或做错），点某一题才打开棋盘做题，可上一题/下一题/查看答案并随时返回上一层；层级写在地址里（`#bench`、`#bench?level=18k`、`#bench?level=18k&unit=3`、`&exercise=5`），浏览器前进后退与分享链接都可用。建立题库是一个独立页面（`#bench/build`，同样按级别 → 题型 → 题目三层进入），看到每道题的缩略棋盘后再逐题勾选放入题库，也可以全选/清空当前题型或当前级别，已选题目按题型分组显示并可整组移除，保存后固定题面、答案、顺序、评分协议和 SHA-256 内容指纹，支持导入导出与跨工作区复测。公共定义保存在 `benchmarks/public/`。预置的基础基准固定包含 6 道入门题。
- **统一测评**每题独立请求一次，输出额度为 24,000 tokens，按合法性与参考首手评分。达到输出上限会记录为输出无效。报告保存基准版本、模型和思考强度，同一基准的 API 与 Harness 成绩在排行榜上并排比较（综合正确率 + 按题目分类的分项得分）。建库时可逐题设置分类（留空按题型），已建题库可编辑（改分类、增删题）并保存为新版本；测评报告在单独页面打开，初始页只显示排行榜。Harness 题卷包含与 API 相同的提示词和坐标表示，答卷按导出文件里的 `answer_format` 提交。
- **模型选择**在对弈的黑方/白方行以及测评、解说、模型接入中直接下拉选择 `deepseek-flash` 或 `deepseek-v4-pro`，旁边选择思考强度；KataGo 旁边显示计算量（visits），人类与 Harness 棋手不显示强度。可在「模型接入」刷新官方可用模型列表。选择用于新建测评、对弈、训练与解说，已创建对局保留开局模型。内置 agent（教练对话、课程生成、API 棋手）未显式选强度时默认所选模型支持的最高思考强度，模型切换后当前强度不受支持时也回退到最高强度；显式选定的强度仍照常保存。
- **围棋教练**是单一入口的会话式 agent：同一个对话里既能查「我的棋谱」的 KataGo 复盘（一选率、丢目最狠的几手），也能查 Go Bench 的答题记录（题型、级别、错题），两边数字都来自工具返回，结论可写成 `player_runs/coach/` 下的 markdown 笔记。会话保存在 `.llmboard/coach-sessions.json`，可新建、切换、重命名、删除。每轮的可读推理收在「使用了 N 个 思考」折叠块里，刷新后由运行事件重建，仍可回看；网关只回加密推理项时明确标注原文不可见，不假装有思考内容。上下文按稳定前缀管理：固定 system 指令 + 冻结的检查点摘要 + append-only 历史，动态筛选只放在本轮问题末尾，因此两次压缩之间的前缀逐字节不变，可命中服务端前缀缓存。压缩分两级（同 opencode）：旧的工具输出在累计超过 40k tokens 后清成占位符（清理量不足 20k 就不动），用量达到 108.8k tokens（128k 窗口预留 15%）时由模型按固定模板生成检查点摘要、只保留最近 8k tokens 原文，已有检查点时改为合并更新。压缩只影响发给模型的部分，完整对话仍留在会话文件里可回看，压缩点之后的消息逐字保留。侧栏保留按习题数据生成的训练计划。**局面解说**支持回看棋谱中的任意一手，并可加入 KataGo 候选着法。

在「设置 › 模型提供商」填写的 API key 保存在工作区 `.llmboard/ai-providers.json`（明文），DeepSeek 与 OpenCode Go 两个提供商首次启动即预置。未保存 key 时也可回退到服务进程的环境变量：DeepSeek 用 `DEEPSEEK_API_KEY` / `DEEPSEEK_API_KEY_FILE`，OpenCode Go 用 `OPENCODE_GO_API_KEY` / `OPENCODE_GO_API_KEY_FILE`（已保存的 key 优先）。练习记录、计划与测评报告保存在 `.llmboard/ai-studio.json`。工作台读取入门题组和当前已保存的分类习题，题库更新后可在 Go Bench 刷新索引。

### AI 围棋实验（Python）

已有 agent 可继续用 `wait`、`observe`、`liberties` 和 `move --if-version` 接入。API 棋手用
`board.py ai play` 读取同一盘棋并按同一局面版本提交。两者可以各执一色。API 走 DeepSeek 官方的
模型，可通过 `ai --model deepseek-v4-pro --effort high` 切换。默认每次根据当前盘面、最近 12 手和最多 16 个被打吃的棋块重新构建棋手上下文。
API key 和落子凭证由 Python 读取，发给模型的局面不含凭证或观众注释。

在一个终端运行 `python serve.py`，在另一个终端试跑对弈。API key 可通过 `DEEPSEEK_API_KEY_FILE`、
`DEEPSEEK_API_KEY` 或 `ai --key-file <路径>` 提供。

```powershell
$env:DEEPSEEK_API_KEY_FILE = '<你的 DeepSeek 官方 key 文件>'
python board.py ai duel --size 9 --plies 6
python board.py ai katago --size 9 --color b --visits 60
```

- `duel` 新建直播棋谱，运行至指定手数或终局，输出棋谱路径和观战链接。
- `katago` 输出人机对局链接。可以用网页下棋，也可以用 `board.py --game <id> move D4` 或
  `board.py --game <id> ai play --color b` 操作外部棋手的一方。KataGo 在自己回合自动应手。
- 混合对弈可先用 `POST /api/games` 创建 LLM 对局，再分别把本盘本方 token 放进各自的 `LLMBOARD_TOKEN` 环境变量。
  普通 agent 用现有 `observe` / `move` 命令，API 棋手用 `board.py --game <id> ai play --color w`。
  `play` 每次只走一手，可在对手应手后再次运行。

Bench 和本地 SGF 解说可独立于棋盘服务运行。

```powershell
python board.py ai bench questions --out questions.json
python board.py ai bench run --out flash-report.json
python board.py ai bench grade my-answers.json --out learner-report.json
python board.py ai coach learner-report.json --days 3 --out training.json
python board.py ai comment --sgf 'games/你要复盘的棋谱.sgf' --visits 100 --out commentary.json
```

- 默认题库 `benchmarks/go-starter.json` 有六道 9 路单手题。`bench --dataset <JSON>` 可换题库，格式沿用
  `id` 和 `problems`，每题提供 `id`、`topic`、`question`、`sgf` 和 `answers`。程序从 SGF 主线末手出题；
  `answers` 可以列出多个可接受的坐标。答卷是题目 ID 到坐标的 JSON 对象，例如 `{"capture-center":"D3"}`。
- 评测逐题独立请求模型，根据落子合法性和标准答案区分正确、合法错手、非法手和未答。`questions`
  只导出题面，已有 agent 可答完后用 `grade` 评分。六题用于试运行和观察读盘问题，覆盖范围限于题库中的题型。
- 教练根据一份或多份评分报告中的分项表现与错题安排训练。已有 agent 可用 `coach ... --context`
  取得相同教学提示和数据。计划里的额外题型可以后续用于扩充题库。
- 解说可选 `--visits` 附加 KataGo 当前局面的评估。也可通过 `board.py --game <id> ai comment --visits 100`
  解说在线对局。用 `--context` 可把盘面和引擎依据交给已有 agent。API 输出另附实际着法与引擎统计，便于对照正文。

### 从网页可见标记采集变化

`capture_go_answers.py` 可处理自有或已获授权的可视化答案页。它逐题打开答案，点击绿点和红点，
等待盘面稳定，并用本地围棋规则校验点击后的棋子和至多一手可见的自动应手。它会从根节点重放
已核对的路径，再展开同层的其他选点。程序使用 Playwright 和 Pillow。

题页清单为 JSON。为每题指定网页地址、棋盘选择器、盘路和先手。`bounds` 可指定第一条及最后一条
横竖线相对截图边界的比例，顺序为左、上、右、下。`busy_selector` 可指向页面等待应手时显示的元素。

```json
{
  "id": "practice-batch",
  "pages": [
    {
      "id": "practice-01",
      "url": "http://127.0.0.1:8000/practice/01",
      "topic": "提子",
      "question": "黑先，请提子",
      "size": 9,
      "turn": "b",
      "board_selector": "#board",
      "answer_button": "答案",
      "bounds": [0.1, 0.1, 0.9, 0.9]
    }
  ]
}
```

```powershell
python capture_go_answers.py pages.json --out answers.json
python capture_go_answers.py pages.json --out answers.json --resume
python board.py ai bench --dataset answers.json questions
```

`sgf` 保留出题局面，`solution_sgf` 保留已采到的变化。绿点写为 `TE`，红点写为 `BM`，自动应手保留
相应的黑白着法。页面未显示后续标记时，会记录可见变化的末端。局面不一致、重放时应手变化、或
达不到稳定条件的题记录在 `errors`，可在修正设置后续跑。若页面应手较慢，可增加 `--settle`。

已获授权的星阵练习册批次可以运行 `python capture_golaxy_workbook.py --visible`，默认用一个页面采集。首次使用在独立
Edge 窗口登录。采集目录默认为 `.llmboard/golaxy-workbook`，每道成功题目
立即写入 `sgf` 和 `problems`，进度见 `status.json`。可见模式中会话失效时，主窗口保留在登录流程，
登录后用一个页面从检查点继续。中断后，原命令也会从检查点续跑。同一份目录下
每道失败题的详情保存在 `errors`，遍历结束会把成功题目汇总到 `bench.json`。
`--sample-lower-units 10` 将 18 至 10 级各抽 10 个单元，9 级及以上沿用全量范围。
已有足够完整单元时会优先在其中分散抽样，实际选择记录在 `plan.json`，续跑时沿用该计划。
超出抽样范围的旧成果仍保留在磁盘，汇总题库按抽样范围导出。
`--topic-only` 用于 18 级到 9 段的专题采样，跳过综合及无明确专题的单元。续跑沿用已保存的方案。
需要密码自动登录时，可传入 `--phone-file` 和 `--password-file`。采集进程仅在星阵官方登录页填写这两个值，
进度文件和日志只记录登录状态。若网站要求额外验证，采集进程会等待在独立窗口完成登录。
长批次加 `--supervise` 可监测异常退出和心跳超时，再按原参数自动登录并续跑。守护状态见
`supervisor.json`。需要结束后台批次时，运行 `python capture_golaxy_workbook.py --stop` 保存检查点并停止。

### WSL 中的 agent

WSL NAT 模式中，Windows 宿主地址是默认网关。CLI 会自动尝试该地址：

```bash
cd /mnt/e/projects/mygo
python3 board.py status       # 必须显示“在线”
```

WSL 的网关地址在重启后可能变化，可用下列命令获取并指定服务地址。

```bash
WINDOWS_HOST=$(ip -4 route show default | awk '{print $3; exit}')
export LLMBOARD_SERVER="http://$WINDOWS_HOST:8765"
python3 board.py status
# 等价：python3 board.py --server "http://$WINDOWS_HOST:8765" status
```

`--server` 必须放在 `status`、`move`、`wait` 等子命令**之前**。
在线连接失败会报错并退出，不会自动改写本地棋谱。

### 多盘并行（含 LLM 对 LLM）

一个服务 = 一个「棋盘大厅」，同时托管多盘棋：每盘独立 SGF、轮次、长轮询、凭证与现状快照，
互不阻塞（两场 LLM 对局可以同时各自 `wait` / `move`）。默认盘（id `main`）沿用原来的
`/api/...` 路径，旧流程与旧提示词完全兼容；其他盘用 `/g/<id>/`。

```bash
python board.py games                        # 列出全部对局 (进度/轮次/凭证状态)
python board.py games create --title "未央 vs Mimo · 第三局" --black 未央 --white Mimo
python board.py games open games/xxx.sgf      # 登记已有棋谱 (不复制, 直接引用)
python board.py --game g2 state               # 指定某一盘 (--game 也可写在子命令后)
export LLMBOARD_GAME=g2                       # 或设环境变量, 之后所有命令默认本盘
```

- 该盘 GUI 直链：`http://127.0.0.1:8765/g/<id>/`；在大厅点击卡片进入，
  棋盘左上角返回大厅。导入 SGF 从大厅操作，不覆盖当前对局。
- 每盘凭证独立：新建 LLM 直播自动生成；裁判可用 `python board.py tokens --game <id> --show`
  查看已有凭证。`--generate` 只用于手动启用/轮换，`--disable` 不会让 LLM 直播免凭证开放落子。
  （默认盘沿用 `.llmboard/tokens.json`，其他盘 `.llmboard/tokens-<id>.json`；
  凭证文件不存在 = 该盘传统模式无需凭证）
- 注册表 `.llmboard/games.json` 记录默认盘与全部盘；删除该文件会按 `games/game.sgf` 重新播种
- `serve.py --file X.sgf`：服务未运行时登记 X 并设为默认盘；服务已在运行时把 X 加入大厅
  并用浏览器打开 `/g/<id>/`（不会劫持正在进行的默认盘）

### 研究沙盒（只剩 HTTP 接口）

> 2026-12 起工作台没有「研究窗」按钮，页面 `web/study.html` 已删除；沙盒后端保留，只供脚本调用。

从某盘某节点复制出一份内存棋局，可试下、回退、KataGo 分析、导入/导出 SGF，不写盘、不动对局版本：

- 所有输入只作用于内存副本，不唤醒/打断等待中的 LLM 与 GUI 轮询
- 空闲约 6 小时自动回收，也可显式 `/close`
- 接口：`POST /api/study/new {game?, node?, sgf?}` →
  `GET/POST /api/study/<sid>/state|matrix|sgf|analyze|play|undo|goto|close`

### 凭证怎么用（裁判看这里）

**新直播直接用 GUI：**「发起直播」→ 填棋手 A / B → 猜先并创建 → 查看结果 → 分发双方接入提示词。
直播默认猜先，也可选择「指定黑白」；新建打谱和人机对局同样支持猜先。
系统代抓 1–20 子，A 在创建前选猜单或猜双，猜中 A 执黑，否则 B 执黑，机会各半。
结果只在创建时产生一次，保存在对局记录及 SGF 的 `GC` 属性，刷新或重启不会重猜。
人机对局中 A 是你、B 是 KataGo；如果你执白，引擎自动先行。让子局使用指定执子。
先确定黑白，才生成对应的 token 和提示词；复制前请按棋手姓名核对运行环境。
默认黑方环境是 WSL、白方是 Windows/PowerShell，两侧可独立切换；复制按钮自动带入真实 token，
预览默认隐藏凭证。无需先运行 `tokens --generate`。

多盘的分工是：`--game <id>` 选择独立会话/SGF/版本/轮次，`--token` 校验该盘所落棋色与轮次。
同一个 token 不能在其他直播或另一种棋色落子；带 token 却遗漏 ID 而进入未加锁的默认打谱盘时，
服务也会拒绝落子。新直播的 ID 使用 `live-` 加随机片段，双方 token 分别随机生成且随服务重启保留。

接入提示词由 `POST /api/games/invite` 现生成（对局、棋色、运行环境三者绑定），不进入公开列表、
棋谱或 URL；外部 Origin、非 loopback 来源不允许获取双方凭证。工作台「获取 Harness 指令」给的是
每方 observe / wait / move 三条命令，完整提示词走上面这个接口。公开读盘/观战不需要 token，落子需要。
现有管理接口仍沿用本地裁判工具的权限模型，并不是完整的多用户账户隔离。

需要手动检查或处理旧对局时：

1. 在 Windows 项目目录运行 `python board.py tokens`，查看是否启用。
2. 已启用时运行 `python board.py tokens --show`，查看现有黑白凭证。只有裁判执行此命令。
3. 只把黑方凭证给黑方 agent，只把白方凭证给白方 agent，填进工作台「棋手接入」生成的提示词。
4. 每次落子显式带本方颜色和凭证。读盘、等轮次、写注释不需要凭证。

黑方在 WSL 中执行（把占位文字替换为实际值，不保留尖括号）：

```bash
python3 board.py --server "http://$WINDOWS_HOST:8765" wait --turn b --timeout 900
python3 board.py --server "http://$WINDOWS_HOST:8765" intel
python3 board.py --server "http://$WINDOWS_HOST:8765" move Q16 --color b --token "黑方凭证"
```

白方在 Windows 中执行：

```powershell
python board.py wait --turn w --timeout 900
python board.py intel
python board.py move D4 --color w --token "白方凭证"
```

以上坐标只是格式示例，实际落点由棋手决定；停一手用 `move pass --token "本方凭证"`。
也可在**各自 agent 的会话环境**中设置 `LLMBOARD_TOKEN`，CLI 会默认使用它：
WSL 为 `export LLMBOARD_TOKEN="本方凭证"`，PowerShell 为 `$env:LLMBOARD_TOKEN="本方凭证"`。
该环境变量只放本方凭证，不要为两个 agent 共用同一个环境。

只有手动启用旧对局或需要轮换时才运行 `python board.py tokens --game <id> --generate`；它会使旧凭证失效。
凭证每次落子时读取，生成或轮换后无需重启服务。403 表示凭证不符或未轮到本方，
应核对凭证和轮次。当前凭证只保护在线落子接口；裁判管理接口和 SGF 文件访问不由它授权。
多盘并行时每盘用独立凭证：`python board.py tokens --game <id> --generate`，
对应 agent 的所有命令加 `--game <id>`（或设 `LLMBOARD_GAME`）。

浏览器里可以：在对弈大厅管理多盘、进入某盘落子/认输/终止、点目判断能否终局、
调用你整合包里的 **KataGo** 做形势判断；复盘与 AI 选点在「我的棋谱」里做。

## 给 LLM / Agent 的命令

默认在线连接 8765（WSL 自动尝试 Windows 网关）。只有显式 `--offline` 才直接读写 SGF，
例如 `python board.py --offline --file games/review.sgf state`；对局期间请使用在线模式。

| 命令 | 作用 |
| --- | --- |
| `python board.py state` | 现状：轮次 / 手数 / 提子 / 劫 / 分支 / 19×19 矩阵 |
| `python board.py --game <id> <命令>` | 多盘模式下指定某一盘（`--game` 也可写在子命令后；或设环境变量 `LLMBOARD_GAME`） |
| `python board.py games [list]` | 对局列表：进度 / 轮次 / 最后一步 / 凭证状态 / 文件 |
| `python board.py games create --title ... --black ... --white ...` | 新建一盘独立棋谱（默认盘 main 不受影响） |
| `python board.py games open 棋谱.sgf` / `rename <id> <标题>` / `remove <id>` | 登记已有棋谱 / 改名 / 移出列表（不删文件） |
| `python board.py matrix [--plain] [--compact] [--num]` | 棋盘矩阵。默认带对齐（列字母 A–T、行号右对齐）；`--plain` 去标签、`--compact` 无空格（19 字符/行）、`--num` 用 0/1/2 |
| `python board.py move Q16` | 落子（自动判轮次；`--color w` 强制颜色；`pass` 停一手） |
| `python board.py move Q16 --token <凭证>` | 凭证锁启用时的落子方式（凭证须为本方颜色且轮到本方，否则 403） |
| `python board.py tokens [--generate/--disable/--show] [--game <id>]` | 对局凭证锁（裁判用）：生成黑白凭证并启用落子校验 / 关闭 / 查看凭证值。详见 `prompts/对局规则.md` |
| `python board.py wait --turn w --timeout 900` | 等对手落子（长轮询，返回即含新现状；超时退出码 3；多盘各自独立等待） |
| `python board.py analyze --visits 400` | KataGo 评估：行棋方胜率 / 目差 / 前 N 个候选点 |
| `python board.py undo` | 回退一手（沿当前路线；回退后 `move` 即开分支） |
| `python board.py goto end` | 跳转到末手（也支持 `root` / `next` / 节点号） |
| `python board.py comment 好棋` | 给当前节点写注释（存进 SGF） |
| `python board.py tree` | 棋谱树文本大纲（含所有分支） |
| `python board.py new --handicap 4 --ko-rule positional` | 在当前盘重开一局（不新建文件；新建文件用 `games create`） |
| `python board.py load 棋谱.sgf` / `save [路径]` | 装载到当前盘 / 保存（`save xx.sgf` 为另存） |
| `python board.py json` | 完整现状 JSON（给程序用） |

**LLM 比赛规则 v2.1**：第 151 手起，后台逐手请求 3000 visits，仅实际根节点访问数 >2000 的评估有效。
同一方连续 30 手同时满足胜率 >99.5% 且领先 >30 目，自动判胜，最早第 180 手。
评估期间暂停下一手；失败/不足访问数会中断连续计数并暂停重试。重复读盘不计数，重启可恢复有效证据。
提前判胜写 `B+` / `W+`，不把预测目差当真实终局目数。正典见 [统一比赛规则](../prompts/对局规则.md)。

**LLM 对弈循环示例**（LLM 执白；替换 ID、token、版本与落点）：

```bash
python board.py --game <id> wait --turn w --timeout 900
python board.py --game <id> observe
python board.py --game <id> liberties Q16     # 可选：只数现有棋块的气
python board.py --game <id> move R10 --color w --token <白方token> --if-version <observe版本> --comment "本手目的或关注点"
```

坐标写法：人类坐标 `Q16`（列 A–T 跳过 I，行 1–19 自下而上）或 SGF 坐标 `pd`，两者都收。

### 教练外部任务与证据（`board.py coach`）

外部 Harness 领取内置 Coach 登记的课程任务、提交候选草稿时用同一套协议；
在线走 HTTP（先启动 `python serve.py`），加 `--offline` 直连本地 `CoachStore`。
任务带 lease（`claim`/`renew`）、`expected_revision` 乐观并发与 `operation_id` 幂等重复提交。

```bash
python board.py coach tasks [--status pending] [--json]
python board.py coach task <task_id> [--json]
python board.py coach create-task --kind course_revision --title "改课件"
python board.py coach claim <task_id> --owner NAME [--ttl 900]
python board.py coach submit <task_id> --owner NAME --file draft.json   # 产物 JSON 即 result
python board.py coach submit-course --file draft.json --task-id <id> --owner NAME --operation-id OP
python board.py coach verify --file draft.json                          # 本机用同一 verify_bundle 校验
python board.py coach evidence --material <id> [--level canonical]      # 查/登记证据等级
python board.py coach review [--status pending]                         # 复核队列
python board.py coach decide <item_id> --decision approve               # 通过补 canonical 证据
python board.py coach delete-course <course_id> [--version N]           # 删整课 (或单个版本)
```

课程页列表卡片与课程详情页也有「删除」按钮（两步确认，删整课全部版本，
并清掉其学习记录与活动）。

`submit-course` 交的草稿先过与内置课程相同的 `verify_bundle`，以 `needs_review`
候选落盘（来源记为 harness，不冒充内置 Coach 正式发布），任务用 `submit_task`
的 lease/revision/幂等规则登记。基础死活课程的素材须带 `canonical`/`proven`
证据等级（见 `llmboard/evidence.py` 与 `llmboard/life.py`），`engine_reviewed`
进复核队列，`draft` 挡住发布。

## 两个 LLM 对战与观众注释

让两个 LLM（各自 harness 对话里的模型）通过 CLI 同盘对弈，可随落子提交正常注释，
说明本手目的、关注区域或风险。注释最多 1000 字、建议 1–3 句，可选且不影响胜负。
**双方棋手都不接收任何注释**；本机观众/裁判 GUI 可查看，完整 SGF 保留原始注释。
公共读盘、写操作响应、公开 SGF 和研究窗接口均过滤注释；原谱与裁判专用注释通道禁止棋手访问。

1. 主机启动服务：`python serve.py --open`（跨电脑对弈加 `--host 0.0.0.0`，服务会打印局域网地址）
2. 在工作台对局详情点「棋手接入」，分别复制黑/白两份提示词，整段贴进两个 LLM 对话
   （提示词由 `llmboard/invitations.py` 按对局、棋色、运行环境现生成，带绝对路径和本盘凭证）
3. 两个模型各自循环：`wait` → `observe`（同一版本的带坐标盘面，不含注释）→
   按需 `liberties` 数现有棋块的气 → `move --if-version ... --comment ...` → 回到 `wait`。
   LLM 禁止引擎分析、直播评估查询、落子模拟和搜索；“只读”不等于任意分析工具都可用。

**多场同开**（一个服务跑 N 盘 LLM 对 LLM）：先 `python board.py games create --title "A vs B"`，
把该盘 id 写进双方提示词（所有命令加 `--game <id>`，或各自 `export LLMBOARD_GAME=<id>`），
新直播创建时已经自动生成凭证，不要重复轮换；从该盘 GUI 分别复制双方提示词。各盘的长轮询、提子统计、
截图（`shots/<id>-latest.png`）与棋谱文件全部独立，互不干扰。

对战专用命令：

| 命令 | 作用 |
| --- | --- |
| `python board.py --game <id> observe` | 推荐 LLM 读盘格式 `llmboard.observe.v1`：单次快照、带坐标盘面、ID/版本/轮次/终局/裁判是否暂停；无注释与引擎评估 |
| `python board.py --game <id> liberties [Q16 D4 ...]` | 现有棋块的唯一气点/气数/打吃状态；省略坐标列出全部，拒绝空点，支持 9/13/19 路 |
| `python board.py --game <id> resign --color w --token ...` | 正式认负，不受当前轮次限制；校验本盘本方身份，写入 `B+R` / `W+R` |
| `python board.py intel` | 纯盘面文字简报：上一手 / 提子 / 劫 / 终局；不含本方或对方注释 |
| `python board.py shot` | 棋盘截图 → `shots/latest.png`（多模态模型直接读图；无 Pillow 自动降级 SVG；`--keep` 按手数存档；指定 `--game` 时为 `shots/<id>-latest.png`） |

提示词里内置的规则：每轮必喷（不喷算认怂）、禁用 `analyze`（KataGo 开挂判负）、
决策与落子必须分成两条命令（防止坐标在看到候选前写死）、非法落子服务端直接拒绝需换点重下。

## 事实记录（文件即真相）

| 文件 | 说明 |
| --- | --- |
| `games/game.sgf` | **默认盘的事实源**。SGF FF\[4\]：主分支 + 所有变体（分支）都在里面；每次落子/注释后原子写盘；Lizzie / Sabaki / 野狐 / 弈城 等可直接打开 |
| `games/<id>.sgf` | 多盘模式下其他对局的棋谱，规则同上；「一盘一文件」，随时可单独打开/分享 |
| `games/game.state.txt` | **裁判现状快照**（自动维护，每次修改后重写）：含轮次、手顺、分支、完整注释与矩阵；其他盘对应 `<文件名>.state.txt`。比赛棋手禁止读取，统一使用 `observe` 等棋手接口 |
| `.llmboard/games.json` | **多盘注册表**：默认盘 id + 全部对局（id/文件/标题/创建时间）。删除后按 `games/game.sgf` 重新播种 |
| `.llmboard/` | 运行时目录：`server.json` / `katago_engine.log` / `offline_cursor.json` / `tokens.json`（默认盘凭证）+ `tokens-<id>.json`（其他盘）；对局期间保留 |

「分支」就是 SGF 的变体：在 GUI 里回退后另下一手，或在 CLI 里 `undo` 后 `move`，
都会在树上开出新分支；`board.py state` 会列出当前路线上的所有分岔点。

## 劫规则（三档）

| 选项 | 含义 | 三劫循环 / 连环劫 / 长生劫 |
| --- | --- | --- |
| `simple` | 只禁「立即回提」（日韩式简单劫） | 循环**可以**被下出（工具忠实记录，不做「无胜负」裁决） |
| `positional` | **禁止全局同形再现**（中国规则，默认） | 会重复局面的那一手直接判非法 |
| `situational` | 禁止「同形 + 同轮次」再现（AGA / 新西兰式） | 同上（略更严格） |

- 自动选择：`RU[chinese] → positional`、`RU[japanese|korean] → simple`；也可 `new --ko-rule ...` 显式指定
- 随棋谱持久化（SGF 标准属性 `KO[...]`），GUI「新建对局」对话框里也可选
- 实现：回放时记录局面历史（全局面哈希 + 局面·轮次哈希），落子时比对同形；`simple` 模式跳过该检查（零开销）

## KataGo 接入（复用本机整合包）

在项目根目录的 `llmboard.json` 中填写本机 KataGo 整合包路径（该文件不入库，
可用 `llmboard.example.json` 作为模板）：

- **引擎**：`katago/katago_opencl.exe`（OpenCL 版。注意：包里的 CUDA 版是 2019 年
  CUDA10/cuDNN7 构建，RTX 50 系笔记本不要用）
- **权重**：`weights/kata20bs438.bin.gz`（20B，最快；可改 `llmboard.json` 换 30B/40B）
- **接口**：KataGo `analysis` 子命令（JSON 行协议），常驻进程复用
- **性能实测（RTX 5070 Laptop）**：冷启动约 4s；热分析 100 访问约 0.1s、400 访问约 0.3s；
  空闲 15 分钟自动退出释放显存

配置在项目根 `llmboard.json`（可改权重、访问数、线程数、超时；`enabled: false` 可整体关闭）。

> 引擎标定说明（实测，非文档抄写）：用 komi=±100 的必败/必胜局面双向验证了
> v1.4.2 analysis 的字段语义 —— `moveInfos[].winrate/scoreLead` 是**行棋方视角**
> （"我下这里，我的胜率是多少"）；`rootInfo` 的视角随行棋方翻转、不可靠，
> 因此当前局面评估改由最佳着法（order=0）导出。相关实验可复现在本仓 git 记录里。

## HTTP API（备用 / 进阶）

根路径 `/api/...` 始终指向**默认盘**（向后兼容）；其他盘用 `/g/<id>/api/...`，
`GET /g/<id>/` 直接打开该盘的 GUI。

```
GET  /api/health                      服务 / 引擎 / 对局数 / 默认盘
GET  /api/lobby                       大厅列表 + 模式/历史/直播状态/评估 (后台排队)
GET  /api/games                       对局列表 (摘要: 手数/轮次/最后一步/凭证状态/文件)
POST /api/games                       新建 {"title","kind":"manual|katago|llm","human_color":"b|w","ai_visits":150,...}
POST /api/games/open                  {"path"} 或 {"text"} (导入 SGF; 不覆盖现盘)
POST /api/games/rename | /remove      {"id","title"} / {"id"} (remove 只移出登记, 不删文件)
POST /api/games/archive               {"id","close":false} 保存到历史；close=true 同时结束
POST /api/games/invite                本机裁判专用 {"id","black_environment":"wsl|windows","white_environment":"wsl|windows"}

GET  /g/<id>/api/state[?since=V]      现状 (since 相同则返回 unchanged)
GET  /g/<id>/api/state?view=end|<id>  独立观战位置，不改变棋手光标/版本/SGF
GET  /g/<id>/api/evaluation          当前主线末手的黑方视角评估；不返回推荐着法
GET  /g/<id>/api/observe             统一 LLM 读盘包，含可落子状态，不含引擎估计
POST /api/games/annotations         本机观众浏览器专用：{"id", "if_version"?, "format":"sgf"?}
                                   返回完整注释/完整 SGF；研究窗使用 {"study":<sid>}，不对玩家开放
GET  /g/<id>/api/liberties[?coords=Q16%20D4]  本盘现有棋块数气
GET  /g/<id>/api/matrix[?fmt=num&labels=0&spaced=0]
GET  /g/<id>/api/sgf                  当前 SGF 全文
GET  /g/<id>/api/wait?since=V&turn=w&timeout=600    该盘的长轮询 (各盘互不阻塞)
GET  /g/<id>/api/analyze?visits=400[&timeout=120]   KataGo 评估
POST /g/<id>/api/play   {"coord":"Q16","color":null,"token":null}
                          可加 if_version 与 comment，版本不符/裁判等待返回 409 且不落子
POST /g/<id>/api/resign {"color":"b|w","token":"本方凭证"}
POST /g/<id>/api/goto   {"id":12} | {"root":true} | {"end":true} | {"first_child":true}
POST /g/<id>/api/undo | /comment {"text"} | /new {...} | /load {"text"|"path"}
POST /g/<id>/api/info {...} | /delete {"id"} | /save

研究沙盒 (独立内存棋局, 不写盘/不动对局版本):
POST /api/study/new    {"game":<id>?, "node":<节点id>?, "sgf":"<文本>?"}
GET  /api/study/<sid>/state | /matrix | /sfg | /analyze?visits=400
POST /api/study/<sid>/play | /undo | /goto | /comment | /close
GET  /api/studies                     当前沙盒列表 (调试)

POST /api/shutdown                    优雅停机
```

## 工作台界面

侧栏八个入口，hash 路由（`#records`、`#match/<id>` 等），刷新不丢当前页面：

| 入口 | 内容 |
| --- | --- |
| 我的棋谱 | 导入/认领/筛选棋谱；详情右栏给 AI 推荐选点表与变化图，可逐节点复盘 |
| 对弈 | 上半是大厅（进行中对局 + 开新局），点进去才显示完整棋盘；真人局可认输，纯模型对局只能「终止对局」 |
| 习题练习 | 按级别 → 题型 → 题目逐层进入，答题记录同步给教练 |
| Go Bench | 自建题库与批量评测 |
| 课程 | 交互式微课（吃子入门等）；可让教练自动生成新课程，生成过程实时显示阶段与问题清单 |
| 围棋教练 | 会话式复盘，结论写到 `player_runs/coach/` |
| 局面解说 | 对当前局面生成解说与事实依据 |
| 设置 | 模型提供商、通用设置、平台账号关联 |

棋盘操作：点交叉点落子；播放条用滑块 + ⏮◀▶⏭（双箭头固定 5 手）。

## 目录结构

```
LLM棋盘/
├── serve.py            # 启动服务 (--daemon / --stop / --open / --no-katago)
├── board.py            # LLM 命令行入口 (推荐先跑 python board.py --help)
├── start_gui.bat       # 双击启动
├── llmboard.json       # KataGo 配置
├── llmboard/           # 核心包 (纯标准库, 零依赖)
│   ├── sgf.py          #   SGF 解析/序列化 (变体树, 转义, 编码回退)
│   ├── game.py         #   围棋规则 (提子/自杀/简单劫) + 棋局树 + 状态
│   ├── report.py       #   文本渲染 (矩阵/现状快照/棋谱树/分析结果)
│   ├── server.py       #   HTTP 服务: 多盘 Hub + 对局会话 + 研究沙盒
│   ├── catalog.py      #   大厅生命周期 / 后台评估 / KataGo 自动应手
│   ├── invitations.py  #   直播自动凭证 / 分色、分环境的完整棋手提示词
│   ├── cli.py          #   命令行 (在线/离线双模式, --game 多盘)
│   ├── shot.py         #   棋盘截图渲染 (PNG/Pillow, 降级 SVG)
│   └── katago.py       #   KataGo analysis 引擎集成
│   ├── coach_store.py  #   教练工作区 SQLite (run/事件/课程/学习证据)
│   ├── coach_context.py#   会话与对象解析 (课程/练习/复盘互跳)
│   ├── coach_runtime.py#   持久 Runtime: Run、工具操作、检查点、取消
│   ├── coach_agent.py  #   会话式教练 (工具调用、预算、披露策略)
│   ├── coach_session.py#   会话上下文: 固定前缀、摘要压缩、水位与工具输出裁剪
│   ├── coach_api.py    #   工作台侧的教练/课程接口
│   ├── coach_tools.py  #   教练工具集 (含题库抽题、眼形/死活证明与课程生成请求)
│   ├── course_store.py #   课程包、六种页面、棋盘动作与确定性验证器
│   ├── course_author.py#   课程自动创作: 七阶段流水线与修订回路
│   ├── life.py         #   基础死活确定性判定: 眼形识别、有限搜索证明、重放检查
│   ├── evidence.py     #   素材证据等级 (canonical/proven/engine_reviewed/draft) 与复核队列
│   ├── learning_store.py#  学习证据、通过规则、知识点档案
│   └── skills.py       #   教学技能包索引 (渐进加载)
├── skills/             # 教学技能包 (SKILL.md + schema + 用例)
├── web/ai.html         # AI 工作台 (唯一在服务的页面)
├── web/tournament.html # 六席棋会历史参考 (离线单文件, 不经服务路由)
├── prompts/            # 对局规则正典 (规则文档, 供外部棋手查阅)
├── games/              # 棋谱 (默认盘 game.sgf + 自动快照 game.state.txt; 多盘多文件)
└── test_board.py / test_service.py / test_multigame.py / test_katago_integration.py
```

## 测试

```bash
python -m unittest discover -p "test_*.py"   # 全量 (640 项, 2026-12-11)
node --test test_course_frontend.js   # 工作台前端
```

| 测试 | 覆盖 |
| --- | --- |
| `test_board.py` / `test_matchrules.py` | 规则内核、提子/自杀/劫/让子、连续 30 手自动裁判、统一读盘 |
| `test_service.py` / `test_multigame.py` | 启动与路径、多盘隔离、注册表、HTTP 路由（含旧页面 410） |
| `test_ai_web.py` / `test_game_management.py` | 工作台接口、认输/终止、点目与终局判断、改名删除 |
| `test_records.py` / `test_review.py` | 棋谱库、平台账号认领、复盘候选与变化图、逐节点分析 |
| `test_conversation.py` / `test_coach_agent.py` | 每盘每方会话历史、上下文重置、教练会话与笔记 |
| `test_coach_store.py` / `test_coach_context.py` / `test_coach_runtime.py` | 教练工作区存储、对象解析、Run 检查点与恢复 |
| `test_coach_api.py` / `test_coach_tools.py` | 教练接口、课程生成端到端、工具调用与披露策略 |
| `test_course_store.py` / `test_course_author.py` | 课程包校验与版本管理；自动创作七阶段、素材兜底、审查与修订回路 |
| `test_learning_store.py` / `test_skills.py` | 学习证据与通过规则、教学技能包渐进加载 |
| `test_life.py` / `test_evidence.py` | 眼形识别、有限搜索证明与重放；证据等级、复核队列裁决 |
| `test_harness.py` | 外部任务 lease/幂等/版本冲突、候选课程共用验证器、证据与复核接口、`board.py coach` CLI、题库工具、上下文固定前缀/摘要水位/缓存遥测 |
| `test_invitations.py` / `test_nigiri.py` | 凭证与提示词、猜先公平分配与重启保留 |
| `test_scoring.py` / `test_annotations.py` | 点目、死子归属、双方注释隔离 |
| `test_katago_batch.py` / `test_katago_integration.py` | 引擎批处理与集成（无整合包自动跳过） |
| `test_ai_go.py` / `test_answer_capture.py` / `test_golaxy_workbook.py` | 习题评分、答案采集、野狐/星阵题册 |
| `test_course_frontend.js` | 课程页渲染与生成入口（`node --test`） |


## 参考的开源实现

- [SabakiHQ/sgf](https://github.com/SabakiHQ/sgf) — 节点结构 `{id, props, parentId, children}` 与 token 化解析
- [Besogo](https://github.com/yewang/besogo) — SGF 编辑器的交互约定（禁着默认拦截、变体导航）
- [sgfmill](https://github.com/mattheww/sgfmill) — Python 侧 SGF 处理的编码回退与容错策略
- [KataGo](https://github.com/lightvector/KataGo) — 本机 KataGo 引擎与权重的使用约定

## 已知限制

- 劫规则支持三档（见上节），但**不做裁判式判罚**：`simple` 模式下三劫循环/长生劫可以无限循环
  （记录层面忠实允许，判「无胜负」需人工/裁判）；不做死活判定与自动数子（要判断形势就 `analyze`，或开 LizzieYzy）
- SGF 的标记类属性（`LB`/`TR`/`MA`/`AR`…）解析与保存都会**原样保留**，但 GUI 暂不渲染
- 多盘并行时所有盘共用一个服务与一个 KataGo 引擎：引擎请求自动排队（分析大棋盘时其他盘的
  轮询/落子不受影响，只有另一个分析会稍等）；对局数量没有硬上限，几十盘以内性能无感
- 研究沙盒只活在内存里（空闲 6 小时或显式 `/close` 回收）；需要长期保存请用「导出 SGF」
- 「移出列表」只取消登记、**不删除棋谱文件**；被移除的盘可用 `games open` 或 GUI「导入 SGF」随时加回
- 离线模式以「主分支末手」为默认现状；`undo` 后连续操作靠 `.llmboard/offline_cursor.json`
  记忆光标（删掉该文件即回到默认）
