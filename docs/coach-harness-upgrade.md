# 弈间 Coach Harness 与交互式课程升级方案

版本为设计稿 v1.0，编写日期为 2026 年 12 月 10 日。

本文面向项目开发与验收，确定会话归属、跨入口上下文、运行时、课程生成、数据结构、接口和实施顺序。首版教学范围为初级围棋，完整验收链为“认识气 → 一口气 → 提子”，基础死活作为下一批课程。

## 0. 执行主体与验收前提

“主教练”是面向学员的长期教学角色，负责学习记忆、方案与后续调整。“课程作者 Agent”是产品内置的课件生成和修订角色，可由课程入口直接启动，也可接受主教练委派。“内容审查 Agent”检查产物。它们共用 CoachRuntime 的机制，各自使用任务契约与授权的数据视图。“LLM”指这些角色调用的模型。

开发 Agent 实现运行时、工具、验证器、界面与测试。课程大纲、教学讲解、页面编排、分级提示和修订内容由产品内置课程作者调用已配置模型生成。旧 `builtin-coach` 来源值表示产品内置生成。

### 0.1 课程能力的交付条件

- 用户从产品课程入口或教练对话提出目标，内置 Coach API 创建生成 Run。
- 生成 Run 使用本次任务保存的模型与思考强度，通过 ModelCourseDrafter 完成编写。
- 产物关联实际 run_id、模型配置、生成步骤、工具结果和验证记录。
- 修改学习目标后，主教练评估已有课程是否仍适用，并按需委派课程作者生成或修订。
- 模型未配置、不可用或调用失败时，生成任务明确失败或等待恢复。静态课件不能代替这次生成。
- 开发 Agent 手写的课件、种子课与离线模板只用作明确标注的测试或演示素材。

“存在一门可播放的课”与“课程自动生成能力通过验收”需要分别记录结果。真实内置 Coach 生成链路是后一项的必需证据。

### 0.2 后台角色与外部接入

后台课程编写和审查角色属于产品内置 Coach Runtime。开发当前项目的编码 Agent 不属于这些产品角色。

外部 Harness 如参与课程任务，必须由内置 Coach 创建并登记委托任务，携带 task_id、lease 和运行来源。返回内容先作为候选草稿，由内置 Coach 的验证与发布流程接收。开发阶段直接编写 CourseBundle 不能替代内置 Coach 生成验收。

### 0.3 对 P3、P4、P6 的约束

P3 的固定样例验证播放器、存储与规则检查。P4 和 P6 的课程能力以真实产品运行验收。P6 由内置课程作者使用基础死活工具完成课程生成，交付物包括工具、知识素材与运行证据。

## 1. 确定的产品与架构决策

学生面对一个统一主教练。系统为课程、复盘和训练维护独立任务会话，课程编写与内容审查由按需启动的后台 Agent 执行。

| 决策 | 首版采用的方案 |
| --- | --- |
| 教练身份 | 每个学习者一个 Coach Workspace，共享教学原则与学习档案 |
| 对话组织 | 一个综合学习 Thread，多个按任务归属的 Thread |
| 课堂连续性 | 一次课程 Enrollment 对应一个 Thread，课时和习题使用子 Activity |
| 运行方式 | 一个主教练循环，后台按需使用课程编写和内容审查角色 |
| 跨入口衔接 | 按任务 ID 恢复会话，使用 ContextRef 和 TransferPacket 传递定位与学习目标 |
| 课程产品 | 带可操作围棋盘的幻灯课件，使用版本化 JSON 和 SGF 素材 |
| 学习记忆 | 保存带来源的学习事件，再计算知识点表现和相关摘要 |
| 持久化 | SQLite 保存结构化状态，版本化文件保存课程正文、SGF 和较大素材 |
| 模型接入 | API 模型与外部 Harness 共用工具协议、课程格式和验证器 |
| 默认输出额度 | 沿用已确定的单次 10,000 output tokens，实际配置写入 Run |
| 完成判定 | 由产物验证和学习活动规则确定完成状态 |
| 首版形态 | 当前本地 Windows 桌面应用内完成课程生成与学习 |

采用任务线程、独立运行、事件流与持久状态，可以承载长任务和异步协作。官方 Managed Agents 与 LangGraph 文档分别提供了这些运行原语和会话／长期存储的参考。本文具体的教育流程与数据边界是弈间的应用设计。[Claude Managed Agents](https://platform.claude.com/docs/en/managed-agents/overview)、[LangGraph Persistence](https://docs.langchain.com/oss/python/langgraph/persistence)

## 2. 当前代码基线与改造位置

| 当前模块 | 已有能力 | 升级职责 |
| --- | --- | --- |
| llmboard/coach_agent.py | 主教练工具循环，读取棋谱、习题、统计，写笔记 | 教学策略决策，调用课堂与课程工具，返回结构化教学动作 |
| llmboard/coach_session.py | 会话持久化、摘要、工具输出清理、压缩 | 兼容旧会话，接入 Thread、Segment 与任务检查点 |
| llmboard/ai_web.py | 页面业务 API、教练入口、异步测评与复盘任务 | 路由到 Coach Runtime 与课程服务 |
| llmboard/ai.py | 多提供商模型调用、模型与思考强度 | 能力协商、配置快照、统一流式事件与用量记录 |
| llmboard/records.py | 棋谱归属、导入、复盘缓存、跨盘统计 | 提供不可变局面引用和学习证据 |
| llmboard/review.py | KataGo 逐手评价、损失与候选 | 输出可定位、可核对的复盘证据 |
| llmboard/game.py | SGF、数气、合法性、提子与重放 | 课程棋盘和候选变化的确定性验证 |
| llmboard/benchmarks.py | 固定题库、版本与评分协议 | 提供课件素材引用和固定迁移测验 |
| web/ai.html、web/ai.js | 对弈、练习、Bench、复盘与教练界面 | 接入统一教练侧栏和课程播放器 |

当前教练入口主要接收 question、session 和字符串 scope。scope 用于统计筛选。升级后增加明确的 ContextRef，使“当前这手”“这一页”“这道题”能够被准确定位。

当前 max_steps、固定上下文窗口和单轮输出参数移入运行配置。每个工具步骤保存状态，模型调用与工具操作都能关联到具体 Run。

## 3. 领域对象与 ID

| 对象 | 作用 | 关键字段 |
| --- | --- | --- |
| Learner | 学习者身份 | learner_id、display_name、preferences |
| Coach Workspace | 长期学习空间 | workspace_id、learner_id、coach_policy_version |
| Thread | 一个持续任务的对话 | thread_id、kind、resource_key、is_default、parent_thread_id、status |
| Segment | 会话内的课时或讨论阶段 | segment_id、thread_id、context_ref、summary |
| Run | 一次可追踪的 Agent 执行 | run_id、thread_id、activity_id、backend、model_config、status |
| Activity | 当前学习活动 | activity_id、parent_activity_id、kind、revision、state |
| Enrollment | 一次课程学习 | enrollment_id、learner_id、course_id、course_version、thread_id |
| Course Version | 可复用的课程版本 | course_id、version、manifest_hash、status |
| Lesson／Slide | 课时与课件页 | lesson_id、slide_id、type、material_refs |
| Learning Event | 学生的实际行为 | event_id、activity_id、kind、payload、evidence_refs |
| Evidence | 可定位的依据 | evidence_id、kind、resource_ref、content_hash、verification |
| Artifact | 草稿、课件、素材或反馈产物 | artifact_id、version、content_hash、producer_run_id |

关系固定为 Learner → Workspace → Threads，Thread → Segments／Runs／Activities。Enrollment 将课程版本、课堂 Thread 和学习进度绑定起来。

Thread 是产品中的任务会话，Agent 是可运行的角色定义。主教练角色可以在多个 Thread 上处理请求，每个请求使用所属 Thread 的历史与当前活动。

## 4. 会话路由与跨入口规则

### 4.1 路由表

| 入口 | resource_key | 恢复行为 |
| --- | --- | --- |
| 教练首页 | general | 恢复综合学习会话 |
| 某次课程学习 | enrollment:{id} | 恢复课程会话，定位最近课时和页面 |
| 课程内习题 | 继承 enrollment:{id} | 保持课程 Thread，新建子 Activity |
| 独立训练 | practice-session:{id} | 恢复本次训练会话 |
| 某盘复盘 | review:{record_id}:{sgf_hash} | 恢复对应棋谱快照的会话 |
| 某盘训练对局 | game:{game_id} | 恢复该盘训练会话 |
| Bench 报告 | report:{report_id} | 恢复该份报告的分析会话 |

同一课程的不同课时属于同一个 Thread，不同课时形成 Segment。重复学习一门课程时创建新的 Enrollment，能够独立记录本次提示和成绩。

每个学习者和 resource_key 具有一个默认恢复 Thread。用户在同一资源点击“新话题”时，事务内将原默认 Thread 的 is_default 置为 false，并创建新的默认 Thread。旧会话通过历史列表继续访问。

### 4.2 请求解析顺序

1. 校验 learner_id 与工作区归属。
2. 如携带 activity_id，先恢复该活动及其 thread_id。
3. 如携带 enrollment_id，恢复 Enrollment 绑定的 Thread。
4. 如携带受支持的资源引用，按 resource_key 查找或创建 Thread。
5. 用户明确点击“新话题”时，创建新的 Thread，并记录来源。
6. 从服务端读取 ContextRef 对应的真实对象，校验版本。
7. 构建上下文并创建 Run，返回 run_id。

scope 继续负责平台、账号、题型等查询条件。资源定位与版本使用 ContextRef 表达。

### 4.3 页面跟随与讨论对象

教练输入框顶部显示“正在讨论”的资源标签，包括课程、页码、棋谱手数或题号。

进入页面时默认恢复该页面对应的任务会话。用户点击“固定讨论对象”后，输入框保持当前 ContextRef，页面导航仍然可用。点击“跟随当前页面”后，切换到当前页面所属 Thread。跨 Thread 切换时显示任务名称与来源。

消息发送时保存 ContextRef 快照。发送后翻页或棋盘更新，回复仍引用发送时的版本。回复卡片提供“回到来源”，准确恢复对应局面。

### 4.4 关联活动的衔接

课程 → 练习 → 课程使用同一 Thread，练习 Activity 记录 parent_activity_id 和 return_context_ref。完成练习后恢复课程页、棋盘步骤和讨论对象。

复盘 → 微课使用新的课堂 Thread，携带 TransferPacket。微课结束后，来源复盘会话收到一条关联学习结果事件，主教练可以将新表现与原来的问题对应起来。

TransferPacket 由服务端构建，包含目标、知识点、证据引用、来源和允许披露的信息。

```json
{
  "source_thread_id": "thread-review-01",
  "source_context": {
    "record_id": "record-01",
    "move_number": 43,
    "position_hash": "sha256:example"
  },
  "learning_goal": "被打吃后能先数气，再判断逃子方法",
  "concept_ids": ["liberties", "atari", "escape"],
  "evidence_refs": ["evidence-record-01-move-43"],
  "disclosure": "teaching"
}
```

### 4.5 并发与版本

一个 Thread 同时只执行一个会改变任务状态的主教练 Run。新的请求进入队列或由用户取消当前 Run 后执行。不同 Thread 可以并行。

Activity、课程草稿和学习进度使用 revision 做乐观并发检查。重复提交使用 request_id 去重。旧局面的教学动作无法直接应用到新局面，返回 context_stale 并让界面展示可恢复的来源。

## 5. 上下文构建与学习记忆

### 5.1 请求布局

```text
稳定的教练职责与工具约定
当前教学 Skill
相关学生档案摘要
任务检查点与会话摘要
相关近期消息和工具结果
本次 ContextRef 解析出的页面、局面与活动状态
学生本次输入
```

稳定部分按模型能力使用前缀缓存。完整历史、整盘棋谱和大题库通过引用按需读取。工具结果按页、手数、题型和当前目标限量返回。

输入窗口、工具结果上限、输出额度和压缩阈值从模型能力与任务配置计算。默认输出额度为 10,000 tokens，实际输入输出预算写入 Run。更换模型时重新计算预算并保存配置快照。

现有两级压缩继续使用。压缩时保存未完成目标、资源引用、已披露提示和证据 ID，并保持 tool call 与 tool result 的完整配对。

### 5.2 长期学习档案

主教练按学员维护长期学习记忆。记忆包含学员确认的偏好和约束、有效目标、方案进度引用、带来源的学习观察以及待验证的教学假设。最新读取范围、写入与更正规则见[主教练上下文方案](main-coach-context-memory-plan.md)。

知识点表现首先由学习事件统计产生，保留总题数、首次正确次数、提示级别、是否已见、最近练习时间和迁移题表现。Agent 可以提出“可能没有区分棋块和单子”的教学假设，写入假设、来源与待验证问题。

学生能力更新来自实际练习和已确认属于学生的棋谱。模型 Bench 报告通过独立的 report 资源查询与展示。

### 5.3 证据与披露

课堂上下文记录已经展示的讲解、示范、提示和完整答案。新题在提交前按照教学阶段提供对应材料。

工具层根据 mode、活动状态和披露级别返回数据。写作 Agent 可以读取教师答案，学生练习阶段的主教练工具只返回允许展示的提示和判题接口。

复用过去见过的题时标记 seen_before。用来检验迁移的题优先选择未见棋形，结果附带是否获得帮助的记录。

## 6. 主教练与后台 Agent

| 角色 | 输入 | 可用能力 | 输出与完成条件 |
| --- | --- | --- | --- |
| 主教练 | 学员目标、相关长期记忆、任务历史、当前 ContextRef | 读证据、解释、制定和更新学习方案、分配练习、选课或委派备课 | 可执行学习方案、教学行动及后续安排 |
| 课程作者 Agent | 课程任务契约、先修要求、目标难度、授权素材和教学 Skill | 检索素材、生成棋盘候选、编写课件、请求验证、局部修订 | 课程版本、逐页素材引用和验证回执 |
| 内容审查 | 草稿、验证报告、教学目标 | 核对引用、目标一致性、难度、提示顺序 | 结构化问题列表与修订建议 |
| 确定性验证器 | 棋盘、规则、变化、答案、声明 | SGF 解析、合法性、数气、提子、目标验证 | 可复现的检查结果 |

主教练可以先自行完成简单任务。课程生成和独立审查通过产品内置运行时的后台任务按需运行，使用独立上下文。后台任务结果以产物和摘要回到主教练，详细轨迹保留供查看。所有角色都受 §0 的执行主体约束。

每个 Agent 角色使用同一套 ModelClient 和工具注册机制。首版角色调度由任务类型决定，按配置选择模型和强度。执行中更换配置时创建后继 Run，保留原运行配置。

### 6.1 教学 Skills

建议建立以下技能包。

```text
skills/
  beginner-course-authoring/
  guided-questioning/
  graduated-hints/
  misconception-diagnosis/
  transfer-and-review/
```

每个技能包包含 SKILL.md、输出 schema、正反例、引用规则和评估用例。运行时先加载名称与描述，匹配任务后读取完整技能。此机制遵循 Agent Skills 的渐进加载设计。[Agent Skills 规范](https://agentskills.io/home)

### 6.2 教学工具

| 工具 | 输入要点 | 输出要点 |
| --- | --- | --- |
| get_learning_context | context_ref | 当前页、局面、状态与披露级别 |
| get_learner_summary | concept_ids、时间范围 | 统计与证据引用 |
| get_position | resource_ref、revision | 规范坐标、棋块、规则 |
| inspect_groups | board_ref、目标棋块 | 棋块、气、提子相关事实 |
| compare_moves | position_ref、候选 | 规则结果与可选引擎证据 |
| find_materials | concept、level、seen_policy | 带版本和来源的素材摘要 |
| propose_board | 布局、行棋方、教学目标 | 棋盘候选 ID |
| validate_material | material_ref、目标 | 验证结果、失败坐标、反例 |
| save_course_draft | draft_id、expected_revision、patch | 新 revision 与产物引用 |
| render_teaching_action | context_ref、action | 验证后的页面动作 |
| submit_learning_event | request_id、activity_id、payload | 持久化事件与进度 |
| get_course_progress | enrollment_id | 当前课时、页码、检查结果 |

现有 list_records、get_review、get_stats、get_attempts 与 write_note 按原有用途继续接入。

## 7. Runtime、检查点与恢复

### 7.1 Run 与 Activity 的状态

Run 表示一次执行，采用 queued、running、waiting_tool、awaiting_review、succeeded、partial、failed、cancelled。

Activity 表示学习过程，采用 ready、active、awaiting_student、submitted、completed、needs_review。

主教练提出一个问题后，本轮 Run 可以完成，Activity 进入 awaiting_student。学生回答后创建新的 Run，并恢复该 Activity。课程完成由学习活动和通过条件汇总判定。

### 7.2 每个步骤的执行顺序

1. 读取 Run、任务检查点、活动版本和相关上下文。
2. 调用模型，解析回复与工具请求。
3. 校验工具 schema、角色权限、披露级别和版本。
4. 持久化工具操作意图，分配 operation_id。
5. 执行工具，保存结果、产物引用、用量和新检查点。
6. 发布事件，供界面更新进度。
7. 继续处理或进入明确结束状态。

存在副作用的操作以 operation_id 幂等执行。模型调用在传输中断时可能已经产生费用，恢复记录调用状态和重新请求原因。课程产物和学习提交依靠幂等键避免重复写入。

### 7.3 检查点内容

检查点保存任务目标、已完成步骤、待处理工具调用、产物版本、验证结果、活动引用、模型配置和剩余预算。摘要是其中一项。

服务重启后将遗留 running 任务标为 recoverable，并检查最后已提交的操作。用户选择继续时从最近完整检查点创建后继 Run。

### 7.4 预算与取消

RunConfig 包含 max_output_tokens、max_steps、max_tool_calls、deadline 和可选 token／费用预算。输出默认值为 10,000 tokens，其余值按任务配置在运行详情可见。

生成课程按大纲、素材和页面批次执行，局部修订使用独立步骤。预算结束时返回 partial，保存已经完成的课时及未解决问题。用户取消后停止派发新步骤，已返回的产物带上取消前的版本。

## 8. 交互式课程的产品形态

课程包含 Course、Lesson、Slide 三层。学生看到课程列表和可交互幻灯课件。

```text
课程标题                         第 4 / 8 页     学习进度
────────────────────────────────────────────────────────
页面缩略图       当前页标题与学习目标          教练侧栏
                可交互围棋盘                 正在讨论的对象
                图中标记、变化、讲解          引导问题
                学生操作区                   学生输入
────────────────────────────────────────────────────────
上一页             重播／提示／提交             下一页
```

桌面端使用缩略图、中央课件和可收起教练侧栏。窄屏优先显示棋盘与操作区，教练以抽屉展开。翻页、单步播放、键盘操作和返回来源均保留。

### 8.1 页面类型

| 类型 | 内容 | 学生操作与记录 |
| --- | --- | --- |
| concept | 一个知识点、棋盘和简短讲解 | 点击棋块、选择或标出气 |
| demonstration | 已验证的变化与分步讲解 | 单步、重播、暂停位置 |
| prediction | 关键一步前暂停 | 预测下一手、说明理由 |
| exercise | 独立棋题和教学目标 | 作答、分级提示、提交 |
| comparison | 两种局面或候选 | 选择差异并解释 |
| recap | 本课方法与实际表现 | 回顾、迁移练习、下一步 |

每页有可验证的完成规则。概念页可以允许直接阅读，练习页记录提交结果。学生跳过时标记 skipped，并能从进度页返回。

### 8.2 教学动作白名单

首版支持 highlight_group、mark_liberties、show_annotation、play_variation、seek_position、ask_question、show_hint、assign_exercise 和 navigate_slide。

动作引用已保存的棋盘或变化。执行时校验资源、坐标、课程版本和页面 revision。主教练回复可包含文字、证据引用和这些声明式动作。

## 9. 课程格式与版本

CourseBundle 由公开课件、教师材料和验证报告构成。服务端按角色及教学阶段组装学生视图。

| 文件 | 内容 |
| --- | --- |
| manifest.json | course_id、version、目标、先修知识、模型和 Skill 版本、素材 hash |
| deck.json | Lesson、Slide、讲解、交互结构和素材引用 |
| materials/ | 棋盘 SGF、变化、图形标记和题目引用 |
| teacher.json | 标准答案、分级提示、错因反馈与目标定义 |
| verification.json | 验证器、版本、输入 hash、结果与审查记录 |

内部页面格式示例采用以下结构，示例 ID 在实际生成时必须解析到真实素材。

```json
{
  "schema": "llmboard.lesson-slide.v1",
  "slide_id": "slide-04",
  "type": "demonstration",
  "title": "填上最后一口气",
  "concept_ids": ["liberties", "capture"],
  "board_ref": "material-board-12",
  "narration": "先找到这块棋仅剩的气，再观察落子后的变化。",
  "steps": [
    {
      "id": "step-01",
      "action": "highlight_group",
      "target_ref": "group-white-01"
    },
    {
      "id": "step-02",
      "action": "play_variation",
      "target_ref": "variation-06"
    }
  ],
  "completion": {"kind": "viewed_steps", "step_ids": ["step-01", "step-02"]},
  "verification_ref": "verification-28"
}
```

已发布课程版本不可原地改写。修订形成新版本与差异记录。Enrollment 固定 course_id 和 version，旧学习进度继续对应原来的 slide_id。切换版本使用显式迁移规则，并记录已完成内容的映射。

课程编辑支持“修改当前页”“更换示范”“添加练习”与“重新生成讲解”，每个操作只修订目标片段并触发相关验证。

## 10. 课程自动生成与发布流程

```mermaid
flowchart TD
    A[学习目标与先修知识] --> B[课程大纲]
    B --> C[寻找素材或生成棋盘候选]
    C --> D[规则与目标验证]
    D --> E[讲解、提示与交互页面]
    E --> F[内容审查与引用检查]
    F --> G{满足发布条件}
    G -->|通过| H[固定课程版本]
    G -->|需修订| I[定位问题与局部修订]
    I --> D
    H --> J[学生学习与迁移题]
    J --> K[学习证据与课程反馈]
```

### 10.1 CourseSpec

生成任务必须先形成 CourseSpec，包含目标知识点、学习者摘要引用、先修要求、页数／课时范围、素材来源策略、通过条件和生成配置。

默认吃子微课建议 6 到 8 页。该范围用于首版课件编排，实际学习时间由操作情况决定。学生可从零记录开始学习基础课。

### 10.2 生成阶段与关口

| 阶段 | 产物 | 通过条件 |
| --- | --- | --- |
| 目标解析 | CourseSpec | 目标、先修、学习者范围和评价方式明确 |
| 大纲 | Outline | 每页服务于具体目标，练习覆盖目标 |
| 素材 | Material Candidates | 来源可定位，棋盘与目标结构完整 |
| 棋理验证 | Verification Report | 规则、变化和目标检查通过 |
| 页面编写 | Deck Draft | 页面 schema 完整，素材引用存在 |
| 教学审查 | Issue List | 表述、难度、提示与答案展示阶段满足标准 |
| 发布 | CourseBundle | hash 固定，所有必需检查有结果 |

内容审查输出 issue_id、slide_id、severity、evidence_ref 和 suggested_fix。修订步骤逐个处理问题，并记录验证结果。达不到发布条件的草稿保存为 needs_review。

### 10.3 LLM 直接生成棋盘

LLM 可以提交布局、行棋方、规则、教学目标、参考变化与预期结果。生成产物先成为候选素材。

首批自动验证目标覆盖合法落子、数气、棋块识别、一步提子和明确的短变化。验证器读取实际棋盘计算事实，并核对课件声明。

基础死活使用以下证据等级。

| 等级 | 条件 | 可用于的教学状态 |
| --- | --- | --- |
| canonical | 匹配人工审定的标准棋形或题库答案，重放与引用检查通过 | 可发布 |
| proven | 在明确规则、局部边界和资源上限下，有限搜索证明题目目标 | 可发布，并保存搜索条件 |
| engine_reviewed | KataGo 复核提供支持，保存访问数和候选变化 | 进入内容复核 |
| draft | 规则检查通过，目标仍待验证 | 草稿预览 |

KataGo 结果作为复核证据保存。基础死活的发布条件需要审定来源或可说明条件的证明。内容审查 Agent 负责检查教学表达与证据引用，复杂棋形可以进入人工复核队列。

## 11. 首批课程与学习规则

### 11.1 吃子入门

| 页 | 类型 | 目标与交互 |
| --- | --- | --- |
| 1 | concept | 明确“找到棋块最后一口气”的目标 |
| 2 | concept | 选择棋块并逐个标出气 |
| 3 | comparison | 比较一口气与两口气的局面 |
| 4 | demonstration | 播放填最后一口气及提子的结果 |
| 5 | prediction | 换一个棋形，学生先选择落点 |
| 6 | exercise | 独立完成一道提子题 |
| 7 | exercise | 用边上或角上的新棋形检验迁移 |
| 8 | recap | 根据真实表现总结并安排后续 |

### 11.2 基础死活

首批主题为眼、真眼与假眼、两个独立眼、眼位破坏。素材使用审定棋形，所有页面绑定相应的答案与变化依据。需要更多先修知识的题目通过 CourseSpec 标注。

### 11.3 学习通过规则

首版采用清晰的证据统计。每个目标配置必做检查题、迁移题、提示使用和重试记录。首次正确、提示后完成、重试完成和跳过分别记录。

初始产品规则可设为“至少两道不同棋形的独立检查通过，其中包含一道未见迁移题”，作为进入下一知识点的建议条件。该规则是首版可配置的产品假设，后续结合真实学生数据校准。

反馈区展示证据，例如“本课独立完成 2 题，1 题使用过第二级提示”。知识点表现包含证据数量与最近时间。

## 12. 本地存储设计

结构化数据库采用 .llmboard/coach.db，启用 foreign_keys 与 WAL。各线程使用独立连接，通过事务和 revision 更新状态。

| 表 | 主键／约束 | 内容 |
| --- | --- | --- |
| learners | learner_id | 学习者与偏好 |
| threads | thread_id，is_default 为 true 时 learner_id＋resource_key 唯一 | 会话归属、来源、状态 |
| segments | segment_id | 会话内阶段与摘要 |
| messages | message_id，thread_id＋seq 唯一 | 对话、上下文快照与工具关联 |
| runs | run_id | 角色、配置、状态、预算、父运行 |
| run_events | run_id＋seq 唯一 | 可重连的事件流 |
| tool_operations | operation_id，幂等键唯一 | 工具意图、结果、检查点 |
| activities | activity_id、revision | 当前活动与父子关系 |
| enrollments | enrollment_id | 固定课程版本与学习线程 |
| learning_events | event_id，request_id 唯一 | 学生行为和评分证据 |
| concept_progress | learner_id＋concept_id 唯一 | 从事件重算的知识点表现 |
| course_versions | course_id＋version 唯一 | 课程状态、hash、文件引用 |
| artifacts | artifact_id＋version 唯一 | 产物来源、文件引用与校验值 |
| evidence | evidence_id | 可定位证据与验证元信息 |
| migrations | migration_id 唯一 | 导入批次、源文件 hash 和校验结果 |

课程产物保存于 .llmboard/courses/{course_id}/v{version}/。课程包完成写入与 hash 检查后，再提交数据库中的 ready 引用。启动时扫描未完成写入并恢复为可修复状态。

SQLite 保存结构化元数据。SGF、棋谱、公共基准和现有复盘缓存继续由对应模块管理，使用 ID、版本与 hash 关联。

## 13. API 与事件协议

下列接口为升级设计，落地时沿用本机工作台的访问边界。

| 方法与路径 | 用途 |
| --- | --- |
| POST /api/ai/coach/resolve | 按入口、资源与活动恢复或创建 Thread |
| GET /api/ai/coach/threads | 列出任务会话及最近活动 |
| GET /api/ai/coach/threads/{id} | 读取会话、阶段与上下文摘要 |
| POST /api/ai/coach/runs | 发送消息并创建 Run，返回 202 和 run_id |
| GET /api/ai/coach/runs/{id} | 查看状态、用量、产物和错误 |
| GET /api/ai/coach/runs/{id}/events | SSE 事件流，支持游标重连 |
| POST /api/ai/coach/runs/{id}/cancel | 请求取消 |
| POST /api/ai/coach/runs/{id}/resume | 从检查点创建后继 Run |
| POST /api/ai/courses/generations | 创建课程生成任务 |
| GET /api/ai/courses | 列出已发布课程与草稿 |
| GET /api/ai/courses/{id}/versions/{version} | 读取指定版本的学生可见课程 |
| POST /api/ai/courses/{id}/revisions | 创建局部修订任务 |
| POST /api/ai/enrollments | 开始一次课程学习 |
| GET /api/ai/enrollments/{id} | 恢复课件和学习进度 |
| POST /api/ai/activities/{id}/events | 提交选择、落子、提示请求和翻页等事件 |

发送消息的请求包含以下最小字段。

```json
{
  "request_id": "request-unique-01",
  "thread_id": "thread-course-01",
  "activity_id": "activity-lesson-02",
  "expected_activity_revision": 7,
  "message": "这里为什么不能直接提",
  "context_ref": {
    "enrollment_id": "enrollment-01",
    "course_id": "capture-beginner",
    "course_version": 3,
    "lesson_id": "lesson-02",
    "slide_id": "slide-05",
    "board_id": "board-12",
    "board_revision": 7,
    "selected_coord": "D4"
  }
}
```

Run 事件支持 run.started、context.bound、skill.loaded、model.delta、reasoning.delta、tool.started、tool.completed、artifact.saved、validation.completed、activity.awaiting_student 和 run.finished。

每个事件包含 run_id、thread_id、seq、timestamp 与必要资源引用。界面使用 seq 去重与重连，始终把流式内容投递到所属会话。

错误返回机器可读 code 与可操作说明，至少包括 context_stale、resource_missing、revision_conflict、budget_exhausted、provider_error、validation_failed 和 run_interrupted。

## 14. 两种 AI 入口与能力协商

API 模式由 Coach Runtime 运行主教练和后台任务，调用当前 ModelClient。

外部 Harness 模式通过 board.py 的教练子命令读取内置 Coach 登记的委托任务、调用领域工具、提交候选产物与验证结果。后续 MCP 暴露同一组领域工具。外部任务领取 lease，写入携带 task_id、operation_id 和 expected_revision。课程发布与能力验收按 §0 执行。

两种模式共用 Thread、Activity、CourseBundle 与验证器。外部 Harness 已管理的模型历史与本地模型历史分别保留来源，交接使用任务检查点和产物引用。

提供商能力配置记录 context_window、max_output_tokens、tool_use、structured_output、streaming、reasoning_levels 和 reasoning_stream。以官方元数据、实际接口能力及显式配置构建可用能力，选择器展示可用项。

模型与工具不兼容时，在创建 Run 前返回明确说明。教练页、课件页与任务详情展示实际模型、强度和用量。

## 15. 桌面端改造

新增“课程”入口，包含课程列表、生成任务列表和继续学习。统一教练侧栏可以从课程、习题、对局和复盘唤起。

前端建议增加 coach.js 与 course.js，分别负责会话路由、流式事件、上下文标签，以及课件渲染、棋盘动作和学习事件。现有页面逐步调用这两个模块。

课程路由采用 #courses、#courses/{course_id} 和 #learn/{enrollment_id}/{slide_id}。刷新与重新启动时根据 Enrollment 恢复进度。

模型执行过程在可展开的任务详情中显示，包括模型返回的可用推理、工具名称、验证结果和产物。课堂主区域保持讲解、棋盘和学生动作清晰可见。

## 16. 数据迁移与兼容步骤

1. 读取现有会话、练习记录和教练笔记，计算源文件 hash，创建迁移批次。
2. 将旧教练会话导入 general 类型 Thread，保留原 ID、标题、消息和摘要。
3. 只有存在明确资源引用时，建立复盘或课程关联。无法确认的来源保留原始内容与 general 归属。
4. 导入已有学生练习为 learning_events，保存 legacy_source_id。缺少提示使用数据时记录 unknown。
5. 从已确认属于学生的棋谱建立证据引用，模型 Bench 报告继续使用 report 来源。
6. 校验会话数、消息数、事件数和资源引用，保存迁移报告。
7. 迁移成功后由新服务承接写入。旧接口通过适配器映射到新 Thread 和 Run。
8. 重复执行迁移时，根据批次与来源幂等键跳过已导入对象。

迁移前保留带时间戳的源数据副本。运行时 schema 升级使用 migrations 表记录。模型 key 继续由既有提供商配置管理。

## 17. 开发阶段、交付物与完成条件

阶段按依赖推进。每阶段完成后提供可运行入口和对应验收记录。

| 阶段 | 开发任务 | 主要文件与产物 | 完成条件 |
| --- | --- | --- | --- |
| P0 数据与协议 | SQLite schema、ID、ContextRef、错误码、旧数据迁移 | coach_store.py、协议 schema、迁移报告 | 旧会话可读取，迁移重复执行不新增重复记录 |
| P1 会话与上下文 | resolve、页面绑定、任务切换、TransferPacket、披露策略 | coach_context.py、coach_session.py、coach.js | 课程／练习／复盘之间能正确恢复对象和会话 |
| P2 持久 Runtime | Run、工具操作、检查点、SSE、取消和恢复 | coach_runtime.py、tool_registry.py、运行详情 | 中断后从检查点继续，提交事件可去重 |
| P3 课件与素材 | CourseBundle、课程版本、六种页面、棋盘动作 | course_store.py、course.js、验证器 | 审定素材可组成可学习的吃子微课 |
| P4 自动创作 | CourseSpec、大纲、编写、审查、修订、发布 | course_author.py、Skills、验证报告 | 内置课程作者生成可学习的版本，主教练可按需委派 |
| P5 学习闭环 | 分级提示、作答、迁移题、档案更新、返回来源 | learning_store.py、教学工具、教练侧栏 | 实际结果回到来源复盘与学生档案 |
| P6 基础死活与外部 Harness | 证据等级、复核队列、外部任务协议 | 死活素材与验证用例、CLI 适配器 | 基础死活课程满足发布条件，两种入口产物可互用 |

先贯通一个教学链，再扩展课程主题。首版贯通验收包含生成、验证、学习、中断恢复和迁移检查。

## 18. 测试与验收清单

### 18.1 必须通过的产品场景

| 编号 | 场景 | 通过条件 |
| --- | --- | --- |
| A01 | 新学生零记录进入基础课 | 能开始学习，教练明确使用当前课程与用户目标 |
| A02 | 课程第 5 页进入练习再返回 | Thread 相同，子 Activity 正确，恢复页码与棋盘步骤 |
| A03 | 复盘第 43 手进入微课 | 来源引用、学习目标与返回入口可用 |
| A04 | 两个窗口讨论不同任务 | 回复、工具结果与上下文始终进入所属 Thread |
| A05 | 发送问题后立即翻页 | 回复绑定原页，可点击回到来源 |
| A06 | 同一练习重复提交相同 request_id | 产生一次有效学习事件 |
| A07 | 生成课程时退出并重启 | 找到检查点和已完成产物，可继续 |
| A08 | 学生先取提示再答对 | 记录提示级别，反馈正确说明完成条件 |
| A09 | 未提交练习请求读取完整答案 | 返回该阶段允许的材料 |
| A10 | 课件含不存在的坐标或非法变化 | 验证失败并定位到具体页面与素材 |
| A11 | 死活目标只有引擎支持 | 保留复核状态及证据等级 |
| A12 | 修改已发布课程 | 新建版本，旧 Enrollment 继续定位原页 |
| A13 | 工具错误或预算结束 | 保留任务进度和失败原因，返回 partial／failed |
| A14 | 外部 Harness 提交课程草稿 | 使用同一 schema 与验证规则 |
| A15 | 学生完成课内题和迁移题 | 档案可追溯到独立、提示、已见等真实证据 |
| A16 | 更换模型与思考强度 | 新 Run 记录实际配置，历史运行可回看 |

### 18.2 课程质量与学习效果

自动检查统计棋盘合法性、答案验证、素材引用、动作有效性和恢复成功率。发布课程要求必需检查全部通过。

教学审查记录目标一致性、语言难度、提示递进和练习覆盖。初期由人工抽检代表性课程，收集问题并形成固定回归用例。

学习效果记录首次独立正确率、提示使用率、未见迁移题正确率和后续复习表现。真实教学成效需要实际学生数据验证，产品中的通过规则随证据调整并保留版本。

将真实运行轨迹、用户反馈与评估用例关联起来，形成可重复的 harness 改进闭环。该做法参考官方 traces、feedback、evals 和改进流程。[OpenAI Agent Improvement Loop](https://developers.openai.com/cookbook/examples/agents_sdk/agent_improvement_loop)

## 19. 首版贯通验收脚本

学生从一盘复盘中的提子错误进入“吃子入门”。系统建立课程任务，完成大纲、素材、讲解、验证和发布。学生开始课程后生成 Enrollment 与课堂 Thread。

学生在第 5 页请求第一级提示，进入课内练习，提交作答。教练解释结果，记录提示与尝试，恢复原页。随后学生关闭应用，再次打开时恢复同一页、同一会话和学习进度。

学生完成一道未见边上棋形的迁移题。教练依据本次证据给出反馈，更新相关知识点表现，并让来源复盘会话能够查看这段补充学习的结果。

以上流程通过后，视为“Coach Everywhere＋自动课件生成”首版完成。

## 20. 落地状态（截至 2026-12-10）

本节保留此前阶段实施记录。执行主体与验收以 §0 为准，P6 接续工作以 docs/p6-handoff.md 的修正内容为准。种子课和模板测试属于播放器与流程验证，不能替代内置 Coach 的课程生成验收。

| 阶段 | 状态 | 说明 |
| --- | --- | --- |
| P0 数据与协议 | 已完成 | `coach_store.py` 全量 schema、ID 规范、ContextRef、错误码；`coach_migrate.py` 做旧会话迁移并写迁移报告 |
| P1 会话与上下文 | 已完成 | `coach_context.py` 负责 resolve 与页面绑定；课程、练习、复盘之间能恢复到同一 Thread 与对象 |
| P2 持久 Runtime | 已完成 | `coach_runtime.py` 的 Run、工具操作、检查点续跑、取消；`run_events` 已支持游标与解码 |
| P3 课件与素材 | 基础设施已实现 | CourseBundle、六种页面、九种棋盘动作与确定性验证器；手写种子课 v1/v2 已纠正为 demo |
| P4 自动创作 | 基础流程与一份真实微课验收通过 | 七阶段流水线、修订回路与教学技能已实现；真实生成验收以 run-2b84c39fcb 为准，复杂课程质量仍需持续评估 |
| P5 学习闭环 | 已完成 | `learning_store.py` 的分级提示、作答记录、迁移题判定、知识点档案与通过规则 |
| P6 基础死活与外部 Harness | 已完成 | 证据等级与发布关口、死活判定与证明工具、外部任务协议与 `board.py coach` CLI、内置 Coach 死活课真实生成验收通过（§22） |

### 20.1 P4 的实现要点

七阶段流水线在 `course_author.py` 里按 §10.2 实现：目标解析 → 大纲 → 素材 → 棋理验证 →
页面编写 → 教学审查 → 发布。每个阶段落检查点，中断后可续跑；每轮修订最多两轮。

关口全部由确定性规则把关，模型只负责写作与审查：

| 关口 | 谁来判 | 判什么 |
| --- | --- | --- |
| 目标解析 | `CourseSpec.validate()` | 目标、先修、知识点、页数范围、通过条件是否齐全 |
| 大纲 | `_check_outline()` | 每页是否有目标、知识点是否有练习页 |
| 素材 | `verify_materials()` | 读实际棋盘算气数、提子数与变化合法性 |
| 页面编写 | `normalize_deck()` + `verify_bundle()` | 页面 schema、动作白名单、素材引用是否存在、动作引用的目标是否存在 |
| 教学审查 | `review_deck()` + 模型审查员 | 讲解长度、知识点覆盖、提示递进、答案是否泄题 |

### 20.2 服务端兜底

模型写出来的事实不能直接信。棋盘相关的一切以服务端读盘算出的事实为准，模型写错的
地方由服务端按规则改正，并在素材的 `adjustments` 字段里留痕：

| 情形 | 服务端处理 |
| --- | --- |
| 目标棋块被围成 0 气 | 造局面时至少留一口气；仍不合法则拒绝发布 |
| 行棋方与被围棋块同色 | 按棋理改成提子的一方（对方） |
| 变化的首手不在气口上 | 对齐到实际气点，提子数按气数重算 |
| 模型 targets 坐标指空点 | 以按 intent 摆出的局面为准 |
| 动作引用写成 `M1:group-target` | 拆成裸 id（目标由该页 `board_ref` 决定） |
| 讲解里直接写出答案坐标 | 提示模型改写；改不掉时按棋理换成「最后一口气」这类说法，答案仍留在教师材料里 |
| 模型审查用 high/medium/low | 统一折成 error/warning，error 才挡发布并进修订回路 |

### 20.3 此前实施记录与来源核验

以下保留此前记录。历史任务缺少模型配置和可核对的模型调用记录，不能仅凭这些描述证明实际模型来源。对应存量课程已按来源与发布资格重新处理，详见 `docs/course-generation-correction.md`。

| 运行 | 结果 |
| --- | --- |
| `run-79b9d72de2` | 素材关口通过，审查拦下「讲解泄题」→ 草稿 `capture-drill v1` |
| `run-0d08abb381` | 素材变化提子数算错（行棋方与被围棋块同色）→ 暴露服务端兜底需求 |
| `run-ae6be61446` | 目标被围成 0 气、变化首手落在已有子上 → 暴露局面兜底需求 |
| `run-1384232366` | 七阶段全过，发布「吃子强化练习 v1」；讲解无泄题、提示三级递进 |
| `run-f311b1337e` | 素材 5→2→0、审查 8→2（仅 warning），发布「吃子强化练习三 v1」 |
| `run-3031155d91` | 发布「吃子强化练习四 v1」，课程状态 `ready`，学生可开课并产生学习证据 |

生成出的课程已通过学生端链路核对：开课 → 六页课件 → 分级提示 → 作答 → 知识点档案与
通过规则（至少两道不同棋形的独立检查通过，其中包含一道未见迁移题）。

上段为此前测试结果的记录。当前已核验的真实生成任务为 `run-2b84c39fcb`，内置 Coach 使用 DeepSeek Flash、low 思考强度，完成 8 次模型调用后生成《一步提子微课》v1，共 6 页，验证与教学审查通过。manifest、author Run、实际模型调用事件和数据库发布状态可相互核对。

回归：`python -m unittest discover -p "test_*.py"` 497 项通过（`test_shot` 因缺少 PIL 未跑）；
`node --test test_tournament.js test_course_frontend.js` 28 项通过。

### 20.4 下一步（P6）

- 证据等级 canonical / proven / engine_reviewed / draft 与复核队列；
- 外部任务协议（lease、task_id、operation_id、expected_revision）；
- `board.py` 的教练子命令 CLI 适配器；
- 内置 Coach 使用基础死活工具生成课程，保存实际运行与模型来源，并使课程满足发布条件。

## 21. 课程生成主体的修正记录

此次核对发现，P6 交接将手写完整基础死活课程和启动时发布列为开发任务，实际代码也存在未配置模型时退回静态模板的路径。这些行为偏离产品内置 Coach 自动生成课程的要求。

源码已作以下修正。

- CoachApi 初始化不再自动发布开发者编写的种子课。
- 正式生成工厂只创建 ModelCourseDrafter。模型不可用时返回 provider_error。
- 每次生成任务保存模型和思考强度快照，后台写作读取该配置。
- 课程 manifest 的 generation 记录 source、run_id、drafter 和模型配置。显式测试模板标为 fixture。
- 接口流程测试显式注入测试课件。新增无模型失败、空工作区不自动发布课程和模型配置传递的回归检查。

来源判定与发布资格另由 llmboard/course_provenance.py 承担：course_provenance() 比对 manifest.generation
与对应 author Run 的模型配置和实际 model.completed 调用事件，publication() 同时检查数据库状态与文件验证结果，把 fixture 降为 demo、把来源待核实的降为
needs_review，只有能对上 Run 的 builtin-coach 课程才是 ready；开课接口据此拦截，
演示样例需显式传 allow_demo。历史课程的状态纠正走根目录的 repair_course_publication.py，
默认只检查，--apply 才先备份 coach.db 再更新并写审计产物。

随后补完了存量数据纠正、来源与发布资格检查，以及真实内置 Coach 生成验收。相关 147 项后端回归通过；最后一次 API 与页面联动调整后，重跑受影响的 37 项后端检查与 14 项前端检查，通过。备份、四份存量状态更新、模型调用记录与验收边界见 `docs/course-generation-correction.md`。此前全量测试基线单独保留在 P6 交接中，不作为本轮重新执行的结果。

## 22. P6 落地状态（2026-12-10）

执行主体仍按 §0：开发侧实现工具、验证器、接口与技能，课程由产品内置 Coach
在运行时调用用户配置模型生成。本节记录基础设施落地；真实生成验收单列在文末
运行记录里，不与下面的判定层测试混记。

### 22.1 证据等级与发布关口

- `llmboard/evidence.py`：`canonical` / `proven` 可发布，`engine_reviewed` 进
  内容复核，`draft` 目标待验证；`canonical_check`（眼形/气数/重放与声明核对）
  与 `proof_check`（有限搜索与声明核对）产出 verification；`EvidenceLedger`
  登记台账并管理复核队列，批准时补一条来源为人工复核的 canonical。
- `course_store.verify_bundle` 新增 `evidence_level` 检查：仅当 manifest 打开
  `evidence_required` 的课程才强制（基础死活），被页面引用的素材无
  canonical/proven 时挡住发布，engine_reviewed 提示进内容复核。

### 22.2 基础死活判定层（`llmboard/life.py`）

- 眼形识别（真眼/假眼/独立真眼计数，贴边棋块不套"两眼即活"定理）、局部
  有限搜索、重放检查；搜索结果同时给 `line`（攻方着法）与 `variation`
  （含防守方应着的主变），`first_moves` 可限定攻方首着（教学标准线）。
- 补完阶段实测修掉三处此前判定错误：
  1. `solve` 的攻防交替曾取错颜色（攻防同色连续落子），直三"死"的旧结论
     因此不成立；现已按目标色交替，结论以修复后搜索为准；
  2. 裸盘上外侧空地曾被误判为眼位空间，现要求眼位空间每点都挨着棋块子；
  3. 局部区域收紧为"气的外扩矩形内且挨着棋块或气点"，矩形角落空点不再
     给防守方提供闲下子节奏。

### 22.3 内置 Coach 的死活生成能力

- 工具注册（`coach_tools.py`）：`inspect_eyes`、`prove_life`、
  `replay_variation`、`get_evidence`，及从题库取题的 `find_problems` /
  `get_problem`（按主题/等级抽题，只回题面；答案按披露级别控制，
  `board_ref` 可直接喂给读盘与证明工具）与判题工具 `grade_problem`
  （服务端比对答案后只回对错，并以 `request_id` 幂等记一条学习事件，
  坐标不合法不落记录）。习题页发起教练对话时把当前
  `question_id` 带进 scope。
- 技能包 `skills/life-and-death-course-authoring/`：先修关系（气 → 眼 →
  真假眼 → 独立眼 → 破眼）、四种已验算形状的作者契约与 `cases.json`；
  内置写手同时加载入门微课技能与本技能。
- 作者流水线（`course_author.py`）：死活主题（知识点或标题/目标含死活）
  自动打开 `evidence_required`；素材须写 `life` 声明（target/attacker/
  result），服务端在棋理验证阶段用有限搜索核对，一致才写 `proven`，
  不一致/未定论记 `draft` 并进修订回路；等级只由服务端写，台账以
  `课程:素材` 登记。声明写错（菱形声明活）时草稿停在素材阶段、不落盘。

### 22.4 外部 Harness 协议与 CLI

- API：任务列表/详情/创建、claim/renew/submit（lease、expected_revision、
  operation_id 幂等）、`POST /harness/courses` 候选草稿（先过同一
  `verify_bundle`，以 needs_review 落盘，来源标 harness，不冒充内置发布）、
  复核队列与裁决、证据登记与查询。
- CLI：`board.py coach tasks|task|create-task|claim|renew|submit|
  submit-course|verify|evidence|review|decide`，在线走 HTTP、
  `--offline` 直连 `CoachStore`；`verify` 始终本机用同一验证器（满足 A14）。

### 22.5 测试

新增 `test_life.py`（19 项）、`test_evidence.py`（18 项）、
`test_harness.py`（23 项，含上下文管理与缓存遥测），并在
`test_course_store.py`、`test_course_author.py`、`test_coach_api.py`
补证据关口、死活生成流水线与作者输出上限用例。
全量回归 640 项后端与 38 项前端通过（2026-12-11）。

### 22.6 内置 Coach 真实生成验收

验收课程《基础死活入门》（course_id 为标题 slug）由内置 Coach 在运行时
用用户配置模型生成，开发侧只提供工具与关口。最终成功运行：

| Run | 模型配置 | 结果 |
| --- | --- | --- |
| `run-c78d4e6e76` | `656bf636:muse-ember-1.1-free`（Muse Ember 1.1 Free），effort `max` | succeeded，10 次模型调用，token 合计 219,396（输入+输出口径） |

产物 v1 共 8 页，8 份素材全部 `proven`（6 死、2 活，声明与搜索结论逐一
相符，搜索条件随证据保存），`verify_bundle` 为 ready；`publication()` 核对
manifest.generation 与该 Run 的模型配置及 `model.completed` 事件后给出
`builtin-coach` 来源与 ready 发布状态。先行尝试的记录保留在运行库中：
`run-d1c15d797f`（low 强度运行中按指定改 max 而停止）、`run-8b2bed2e85`
（max 在 10000 输出上限下 outline 截断）、`run-99469e7b7d`（放宽上限后
素材缺 `life` 声明、变化提子数不符）。验收中落地的开发侧修复：作者单次
输出上限按强度分档（默认 10000，high/xhigh 16000，max 24000，实际值写入
Run budget 与调用事件）、截断重试追加精简指令、提示词 schema 补 `life`
字段、缺失声明按搜索结论派生（不符仍报错）、合法变化提子数由服务端
重放校正。

### 22.7 Runtime 路径的上下文管理

新 Runtime 链路此前绕开旧链路的会话层（固定 40 条滑窗、摘要只进检查点
不进 prompt）。现与旧链路统一为 opencode 式两级管理：请求布局固定为
`[system + 冻结摘要] 前缀（两次压缩间逐字不变）+ 水位之后的尾部轮次`；
摘要在 segment 上以 `compacted_seq` 水位落盘（旧库自动补列），压缩请求
复用同一前缀；组装按 token 预算（已知模型 ctx 时按模型窗口减预留算
触发线，未知回退 128k）保留尾部而非按条数；运行内每步先经
`prune_tool_outputs` 清理可清的旧工具输出；单条工具结果超过 12000 字
时截断中段再进上下文；服务端报上下文超限时保留 system 前缀与最近
`KEEP_TOKENS` 轮次压缩后重试一次（`context.bound` 事件留痕）。另补缓存遥测：
`ai.py` 从各提供商 usage 提取 cached 输入 token（DeepSeek
`prompt_cache_hit_tokens`、OpenAI/OpenCode Go 兼容
`prompt_tokens_details.cached_tokens` 等），随 `usage` 与
`model.completed` 事件落盘，命中率此后可直接核对（§22.6 本次运行在
遥测落地前启动，其事件无该字段）。

命中率已汇总计算：Runtime 与课程作者两条链路都把逐次调用的
`cached_input`/`input_tokens` 累加进 Run 的 `usage`，并算出
`cache_hit_rate = cached_tokens / input_tokens`；生成报告
（`generation_report`）与课程页生成状态行直接展示该比率。
OpenCode Go 的会话头 `x-opencode-session` 在所有 Chat 调用上必带
（`ai.py` 的 `_headers`），值取真实会话 id：Runtime 传 thread_id、
课程作者传 author Run 的 thread_id、旧教练链路传 coach session id；
未传会话的一次性客户端（Bench/对局）按实例生成随机 id 保持隔离，
不共用进程级会话。学习页教练的当前讨论对象由服务端按本轮
ContextRef 绑定后注入提示词（当前页、棋盘素材与目标棋块事实、
学生选中的交叉点），前端在切页与点选时同步 `slide_id`/
`selected_coord`；活动事件的判题、提示与知识点归属按 enrollment
的 course_id+version 作用域查教师材料（slide_id 跨课程重名不串课）。

课件删除：课程列表卡片与课程详情页可删整课（全部版本，两步确认防误点），
`POST /api/ai/courses/{id}/delete`（body 可带 `version` 只删单个版本）删除
版本文件目录，并清掉 `course_versions` 记录及绑在该版本上的 enrollments
与 activities（学习事件与会话线程保留为历史）。课程 id 做了路径校验，
不许借 `../` 跳出 courses 目录。CLI 同源：
`board.py coach delete-course <course_id> [--version N]`。

生成模型可选择：「生成新课程」表单带与其它面板一致的全局模型/强度
选择器，开始生成时把所选 `model_config` 显式随请求发送；
`start_generation` 以请求里显式选的模型为准（识别得了就规范化补强度，
识别不了原样进运行记录由作者阶段报错），没带时回退已保存的默认模型。
教练工具 `request_course_generation` 的既有行为不变（继承本轮教练模型）。

教练会话可见性与缓存：学习页侧栏恢复会话时从 thread detail 渲染历史
（用户气泡、助手中间旁白与工具步骤、最终回答按 run 分组）；运行中显示
状态行、有明文推理时显示思考步骤、工具调用逐条显示开始/完成，结束时
在步骤区脚注输入/输出与缓存命中率。Runtime 对每步模型回复提取可读
推理发 `reasoning.delta`（加密推理项跳过）。作者链路把教学技能文本
从各阶段用户指令末尾挪进系统提示（各阶段前缀逐字相同），使服务端
前缀缓存能跨阶段命中；未挪之前各阶段只有几十 token 的系统前缀，
命中基本只发生在同一阶段的截断重试上。

生成过程可见性：作者流水线每个阶段发 `stage.started/completed` 事件，
`generation_report` 给出有序 `stage_progress`（目标解析→大纲→素材→
棋理验证→页面编写→教学审查→发布，含进行中/失败态）与逐事件译好的
`timeline`（阶段起止、每次模型调用的输入/缓存 token、验证结果、产物
保存）；生成面板每秒轮询渲染阶段条与时间线（同一接口也带累计缓存命中）。

跨轮缓存命中修复（实测定位）：曾只有个位数命中，根因有二——① 上下文
注记插在最后一条用户消息*之前*，下一轮重建时卡在历史中间截断前缀；
② 历史重建丢弃 assistant 的 tool_calls 与全部工具结果消息，与上轮实际
发送序列在第一条工具调用处分叉（共同前缀只剩系统提示）。修复：注记
改为当轮问题之后并在建 Run 时落盘（system 消息带原位置，组装时同位置
不重复追加）；工具结果以 role=tool 消息落盘（新增 `messages.tool_call_id`
列迁移）；`_history_pairs` 保留 tool_calls 与工具消息、`sanitize` 保留
system 注记。网关原始字段已直查确认（重复前缀 5108/5221 cached，无少报）。
聚合命中率仍受短运行冷启动与每步增量上限约束（官方级长会话因前缀巨大、
增量相对小才有九成以上），逐调用命中看时间线/步骤里的 `model.completed`。

作者单次输出上限修正（实测定位）：原分档（默认 10000、high/xhigh 16000、
max 24000）是*单次调用*上限而非整单上限，但 max 强度下推理文本就吃掉
上限，真实运行在 24000 下于大纲阶段被截断（整单成功运行本来就要十几万
token、十次左右调用）。现改为默认 32000、high/xhigh 48000、max 64000；
截断重试时额度翻倍（封顶 128000）并附精简指令。素材与页面阶段改按每批
3 页分批生成再由服务端合并去重，单次输出只随批大小走；整单累计由 Run
预算 `max_total_tokens`（200 万）与 `max_model_calls`（80）约束，越界在
用量落盘后停机。顺带把 JSON 提取改稳健：`raw_decode` 取第一个完整对象，
模型在 JSON 后附说明文字不再让整份输出作废。修正后同请求真实复跑通过
全程（12 次调用、158,638 tokens），落盘待审查(v1，素材与页面关口均过)。
