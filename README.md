# mygo · 基于大语言模型的围棋教学系统

**简体中文** | [English](README.en.md)

mygo is an AI tutor for Go beginners. Go Bench and LLM matches help developers select models for teaching.

mygo 面向围棋初学者，支持学习规划、交互式课程、习题辅导与棋谱复盘。项目的核心目标是让大语言模型能够结合真实棋局和学员的作答记录，组织课程、解释着法并安排后续练习。

**模型选型是教学系统设计的第一步。** 教练需要准确识别棋盘局面，在连续变化中保持判断一致，还要根据学员的理解程度调整讲解。mygo 通过 **Go Bench** 和 **LLM 对弈** 比较候选模型的围棋能力，为选择教学模型提供依据。

[快速开始](#快速开始) · [围棋教学](#围棋教学) · [教学模型选型](#教学模型选型) · [Go Bench](#go-bench) · [LLM 对弈](#llm-对弈) · [接口文档](docs/board-and-api.md) · [MIT 许可](LICENSE)

## 围棋教学

| 模块 | 主要职责 | 实现 |
| --- | --- | --- |
| 主教练 | 结合学习目标、课程进度和练习记录，选择课程与题单。多个会话共享当前学习方案。 | [学习规划](llmboard/coach_planning.py) |
| 课程作者 | 根据教学目标和先修要求组织大纲、棋局素材与交互课页。通过校验的课程按版本发布，未通过的草稿保留供复核。 | [课程生成](llmboard/course_author.py) · [课件校验](llmboard/course_store.py) |
| 习题教练 | 结合当前局面和作答阶段提供分级提示，记录学员使用提示及重试的情况。 | [教学技能](skills/) · [学习记录](llmboard/learning_store.py) |

### 棋局核验

大语言模型负责组织教学内容和解释思路。[围棋规则引擎](llmboard/game.py)根据棋盘状态核对落子合法性、棋块、气数和提子结果，并逐手回放课程中的参考变化。可选的 KataGo 引擎用于实战复盘和候选着法分析。自动校验覆盖可计算的棋盘事实，棋理解释和教学质量仍需人工判断。

### 学习评估

系统分别记录首次独立答对、提示后完成、重试后完成和跳过。课程模块的[默认通过规则](llmboard/learning_store.py)分别检查两项条件。学员需要在至少两种不同棋形上独立答对常规检查题，还需要独立完成一道此前未见的迁移题。这项规则用于跟踪具体知识点的学习进度，不用于评定棋力段级位。

[围棋知识图谱](go-knowledge/README.md)整理术语、概念、先修关系和分阶段的学习目标。公开数据包含 119 个概念、326 条术语记录和 8 个学习阶段。

## 教学模型选型

教学任务对模型的要求各有侧重。编写课件时，局面与参考变化必须准确。随堂辅导时，模型还需要跟踪学员的操作，判断错误发生在哪一步，并控制提示的时机和程度。

| 选型环节 | 考察内容 | 建议比较的证据 |
| --- | --- | --- |
| [Go Bench](#go-bench) | 在相同题目和局面下，模型能否读懂棋盘并给出合法、正确的着法 | 分题型正确率、非法落子、格式错误与未答题目 |
| [LLM 对弈](#llm-对弈) | 局面持续变化时，模型能否跟踪棋局、处理对手的应手并保持决策连贯 | 对局结果、SGF 棋谱、关键手及后续变化，可结合 KataGo 复盘 |
| 教学任务复核 | 模型能否准确解释变化、识别学员的误解，并提供适量提示 | 在相同教学目标和学员作答记录下，人工比较候选模型的课件、讲解与反馈 |

选型时建议固定题卷版本、棋盘规格和工具权限，记录模型版本、推理设置和对局条件。对弈时交换黑白并进行多局比较。解题正确率和对局胜率只能反映部分围棋能力，最终选择还要结合具体教学任务的复核结果。

### Go Bench

[Go Bench](http://127.0.0.1:8765/ai#bench) 使用固定题卷比较不同模型的围棋解题表现。每题独立提供局面和问题，按落子合法性与参考首手评分。报告区分正确、合法错手、非法落子、格式错误和未作答，并按题型汇总。

工作台支持直接调用模型 API，也支持导出题卷供外部智能体作答。自建基准通过内容指纹标识版本，便于在同一题卷上复测。仓库附带的六道题用于验证评测流程，题量不足以推断模型的整体棋力。

```bash
# 导出不含参考答案的题卷
python board.py ai bench questions --out questions.json

# 外部答卷 answers.json 是从题目 ID 到落子坐标的 JSON 对象
python board.py ai bench grade answers.json --out report.json

# 配置模型密钥后，也可以直接运行模型评测
python board.py ai bench run --out model-report.json
```

题卷导出和离线评分均可独立于 Web 服务运行。自定义题库格式见 [go-starter.json](benchmarks/go-starter.json)，评分逻辑见 [go_bench.py](llmboard/go_bench.py)。

### LLM 对弈

在[对弈工作区](http://127.0.0.1:8765/ai#match)分别设置黑白双方的棋手和参数。支持 9、13、19 路棋盘，可让两个模型对局，或让模型与人类、KataGo、外部智能体对局。系统支持多盘并行，棋谱可导出为 SGF 并在「我的棋谱」中逐手复盘。

外部智能体通过命令行或 HTTP API 读取局面、等待轮次并提交着法。提交时可指定局面版本，防止模型在棋局更新后提交基于旧局面的决策。

启动本地服务并设置 `DEEPSEEK_API_KEY` 后，可在另一个终端运行 9 路模型自对弈，最多执行 6 手。

```bash
python board.py ai duel --size 9 --plies 6
```

## 快速开始

Web 版使用 Python 3.12 即可启动。做入门题、使用本地棋盘和查看 SGF 棋谱无需模型密钥。

```bash
git clone https://github.com/vladilena8686/mygo.git
cd mygo
python serve.py --host 127.0.0.1 --open
```

打开 [教练工作区](http://127.0.0.1:8765/ai#coach) 或直接进入 [习题练习](http://127.0.0.1:8765/ai#practice)。服务使用 8765 端口，按 Ctrl+C 停止前台服务。省略 `--host` 时会监听所有网卡，个人学习建议保留上面的本机地址。

使用 AI 教练或生成课程前，请在「设置 → 模型提供商」中配置模型。

## 开源版包含什么

- **教学材料**　仓库包含[六道 9 路入门题](benchmarks/go-starter.json)。知识图谱另含六个可回放的教学示例。第三方分级题库、个人学习记录和第三方背景图不随源码分发。
- **模型与数据**　使用云端服务时，相关对话、题目或棋局上下文会发送给所选提供商，可能产生费用。界面保存的密钥以明文存放在本机 `.llmboard/ai-providers.json`，请勿分享该目录。
- **进阶分析**　需要自备 KataGo 和模型权重。复制 `llmboard.example.json` 为 `llmboard.json`，填写路径并启用引擎。
- **Windows 桌面版**　可先运行 `python build_desktop.py` 构建，再双击 `start_gui.bat`。发布构建请使用全新克隆，避免打包本机素材。

## 开发与验证

[棋盘、对弈与接口参考](docs/board-and-api.md)收录了 SGF、命令行、HTTP API、多模型对弈与 Go Bench 的使用说明。

```bash
python -m unittest test_board test_ai_go test_go_knowledge test_knowledge_graph_agent
python go-knowledge/scripts/validate_graph.py
python go-knowledge/scripts/validate_curriculum.py
```

完整测试说明见 [QA 指南](qa/README.md)。代码采用 [MIT 许可证](LICENSE)。
