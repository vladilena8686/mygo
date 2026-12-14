# MyGO 三类教学 Agent：工具权限与缓存技术说明

版本 1.0 · 2026-12-14 · 基于当前代码与真实 L2 运行证据

本文说明主教练、课程作者、习题教练三类教学 Agent 的工具集合、运行时权限、
数据边界，以及本轮真实课程生成链路的缓存命中率。工具清单以
`llmboard/agent_permissions.py` 为唯一真相；运行证据见
`qa/reports/20261214-real-l2-deepseek/`。

## 1. 角色与运行框架

三类 Agent 共用现有 `CoachRuntime` 与 `ToolRegistry`，不新增独立审查角色。

| 教学 Agent | 运行时 `role` | 会话/任务来源 | 工具上限 | 核心职责 |
| --- | --- | --- | ---: | --- |
| 主教练 `head_coach` | `coach` | `general` 主教练会话、训练计划任务 | 35 | 定目标、选课、委派、组题、制定/调整方案 |
| 课程作者 `author` | `author` | 作者 generation/revision 线程、`author_course` / `revise_course` 任务 | 36 | 选例、摆棋、核验棋理、编排互动、修订并发布课程 |
| 习题教练 `practice_coach` | `coach` | `practice-session:` / `enrollment:` 会话、课内与习题活动 | 15 | 围绕当前题核实选点、分级提示、交卷后解释 |

`mode=teacher` 只是答案披露等级，**不用于识别习题教练**。主教练与习题教练可以
共用 `role=coach`，由服务端按会话资源、活动绑定和任务意图选择权限列；客户端不能
自行提升权限。

## 2. 权限如何生效

同一份 51 项矩阵在四个位置同时生效：

1. **构建期**：`build_registry` 完成后调用 `assert_complete`，任何已注册但未分配列的
   工具会直接报错，默认拒绝。
2. **声明期**：`CoachRuntime.execute` 每轮解析一次 `agent_role`，只把该列允许的工具
   schema 发给模型。
3. **发现期**：`list_tools` / `describe_tool` 按当前 `agent_role` 过滤，模型看不到
   本列未授权的工具。
4. **执行期**：`_run_tool` 再调 `registry.allows(name, role, disclosure, agent_role)`，
   角色、披露阶段、教学列三者同时满足才执行；恢复、切题和工具结果分页都会重新核对。

教学列解析优先级：

```text
run.role == "author"                     -> author
allow.agent_role 显式且合法              -> 该列
thread.resource_key 以 practice-session:/enrollment: 开头 -> practice_coach
run.activity_id 对应活动存在              -> practice_coach
其余                                     -> head_coach
```

## 3. 工具矩阵（51 × 3）

记号：✓ 可授权；— 不下发且服务端拒绝。每个工具只列一次，共享工具分别计入各列上限。

| 能力 | 工具 | 主教练 | 作者 | 习题教练 | 生效条件与数据范围 |
| --- | --- | :---: | :---: | :---: | --- |
| 工具目录与结果 | `list_tools`、`describe_tool`、`get_operation_result` | ✓ | ✓ | ✓ | 只列本轮可用项；结果按任务/会话/资源/披露阶段复核，禁止跨任务凭 operation_id 读取 |
| 当前对象 | `get_learning_context` | ✓ | ✓ | ✓ | 主教练取当前讨论对象；作者只取备课简报与授权引用；习题教练只取本题或本课页 |
| 教学技能 | `load_teaching_skill` | ✓ | ✓ | ✓ | 先匹配目录再读正文；技能文档不授予额外工具或数据权限 |
| 知识图谱 | `query_knowledge_graph` | ✓ | ✓ | ✓ | 默认关闭，开启后才提供；习题辅导不得通过相似例题泄露当前答案 |
| 棋盘事实 | `get_position`、`inspect_groups`、`inspect_eyes` | ✓ | ✓ | ✓ | 分别绑定讨论局面、作者素材、本题棋盘；交卷前若结论直接揭示答案，只返回允许的提示依据 |
| 死活与变化 | `prove_life`、`replay_variation` | ✓ | ✓ | ✓ | 仅分析授权局面，保留未证明状态；习题教练交卷前只能复核学员已试变化 |
| 题面与参考解 | `get_problem` | — | ✓ | ✓ | 作者限备课候选题；习题教练限当前题并核实披露阶段；主教练选题用检索结果 |
| 课程与题库检索 | `search_courses`、`find_problems` | ✓ | ✓ | — | 主教练复用已发布课与组题；作者比选素材、核对先修与重复 |
| 任务工作区 | `task_get`、`task_update_plan`、`task_record_finding`、`task_request_user`、`task_complete` | ✓ | ✓ | — | 只对当前绑定任务生效；`task_update_plan` 不改学员长期方案 |
| 任务草稿 | `draft_create`、`draft_read`、`draft_patch`、`draft_list` | ✓ | ✓ | — | 主教练只操作本任务训练方案草稿；作者只操作本任务课程草稿；教师材料不得透传学生侧 |
| 档案与表现 | `get_learner_summary`、`learning_snapshot`、`get_attempts`、`get_training_stats` | ✓ | — | — | 限定当前学员；作者所需难度与误区由备课简报传入 |
| 学习进度 | `get_course_progress` | ✓ | — | ✓ | 主教练读本人进度；习题教练仅在关联课程活动中读该次学习记录 |
| 实战复盘 | `list_records`、`get_review`、`get_stats` | ✓ | — | — | 限学员授权棋谱与筛选范围；作者只看指定局面及必要依据 |
| 委派备课 | `request_course_generation` | ✓ | — | — | 缺课且已检索课程库时委派作者；同目标只提交一次，回收课程 ID 与版本 |
| 方案定稿 | `training_validate`、`training_publish` | ✓ | — | — | 仅在制定训练计划时启用；定稿前核对证据、课件版本、题目 ID 与方案版本 |
| 调整与笔记 | `revise_study_plan`、`write_note` | ✓ | — | — | 调整须有可修改的当前方案与基线版本；笔记按用户意图保存，不替代学习事实 |
| 选材与证据 | `adopt_bank_problem`、`get_evidence` | — | ✓ | — | 采用备课题目、查看本课素材证据；标准答案只写教师材料 |
| 制作与验证素材 | `material_create`、`material_verify`、`blueprint_check` | — | ✓ | — | 创建素材、核对棋形、检查教学步骤与先修关系 |
| 草稿试验 | `experiment_position`、`experiment_replay` | — | ✓ | — | 按草稿素材 ID 或棋盘引用读盘、试走，与通用工具共用规则程序 |
| 课页与修订 | `list_interactions`、`load_course_draft` | — | ✓ | — | 查互动类型；仅修订任务能载入指定基线，按指定页面修改 |
| 课程交付 | `course_validate`、`course_preview`、`course_publish` | — | ✓ | — | 仅作者可发起提交；系统独立核验同一版草稿、回执、权限与发布条件 |
| 拆分备课 | `delegate_course_generation` | — | ✓ | — | 默认关闭；仅明确授权拆分独立子课时启用，沿用深度、并发与预算上限 |
| 判题与学习事件 | `grade_problem`、`submit_learning_event` | — | — | ✓ | 只处理学员真实操作；明确提交才判题，提示等事件按请求 ID 去重 |

## 4. 三列完整工具清单

### 4.1 主教练（35）

```text
list_tools, describe_tool, get_operation_result,
get_learning_context, load_teaching_skill, query_knowledge_graph,
get_position, inspect_groups, inspect_eyes, prove_life, replay_variation,
search_courses, find_problems,
task_get, task_update_plan, task_record_finding, task_request_user, task_complete,
draft_create, draft_read, draft_patch, draft_list,
get_learner_summary, learning_snapshot, get_attempts, get_training_stats,
get_course_progress, list_records, get_review, get_stats,
request_course_generation, training_validate, training_publish,
revise_study_plan, write_note
```

不允许：制作/发布正式课件、代学员作答、读取其他学员资料。

### 4.2 课程作者（36）

```text
list_tools, describe_tool, get_operation_result,
get_learning_context, load_teaching_skill, query_knowledge_graph,
get_position, inspect_groups, inspect_eyes, prove_life, replay_variation,
get_problem, search_courses, find_problems,
task_get, task_update_plan, task_record_finding, task_request_user, task_complete,
draft_create, draft_read, draft_patch, draft_list,
adopt_bank_problem, get_evidence,
material_create, material_verify, blueprint_check,
experiment_position, experiment_replay,
list_interactions, load_course_draft,
course_validate, course_preview, course_publish,
delegate_course_generation
```

不允许：改学员方案、代学员作答、写入学习成绩、读学员档案/复盘库。

### 4.3 习题教练（15）

```text
list_tools, describe_tool, get_operation_result,
get_learning_context, load_teaching_skill, query_knowledge_graph,
get_position, inspect_groups, inspect_eyes, prove_life, replay_variation,
get_problem, get_course_progress, grade_problem, submit_learning_event
```

不允许：搜索其他学员资料、跨题取答案、改计划、发布课程、在交卷前泄露参考首手或完整变化。

## 5. 教学技能可见范围

| 技能 ID | 主教练 | 作者 | 习题教练 | 用途 |
| --- | :---: | :---: | :---: | --- |
| `beginner-course-authoring` | — | ✓ | — | 编排入门课程 |
| `life-and-death-course-authoring` | — | ✓ | — | 死活主题选材与核验 |
| `graduated-hints` | ✓ | ✓ | ✓ | 分级提示与提示依赖识别 |
| `guided-questioning` | ✓ | ✓ | ✓ | 引导提问与互动设计 |
| `misconception-diagnosis` | ✓ | ✓ | ✓ | 误区识别与错因反馈 |
| `transfer-and-review` | ✓ | ✓ | ✓ | 迁移练习、复习与讲评 |

技能只提供正文，不改变工具或数据权限。

## 6. 披露阶段与防泄题

披露级别顺序为 `student < teaching < teacher`，工具还有各自的 `min_disclosure`。

- 交卷或查看解答前，习题教练只给一层提示，不返回参考首手、完整变化、可推导答案的
  证书或教师草稿。
- 无法可靠裁剪的泄题调用暂不开放；交卷或已查看解答后才可结合参考变化讲解。
- 作者任务默认 `teacher` 披露，但教师材料只在作者任务与教师视图内可见，不进入学生
  课件或主教练回答。
- 主教练收到待答题引用时遵守同样限制，不在计划回答里直接给答案。

## 7. 本轮真实链路的缓存命中率

运行：`qa/reports/20261214-real-l2-deepseek/real-l2.json`

- 模型：DeepSeek 官方 `deepseek-flash`，`effort=max`
- 链路：空课程库 → 主教练委派 → 作者发布 `atari-escape-beginner` v1 → 主教练接续方案
- 结果：PASS，端到端 6 分 18 秒

| 范围 | 调用次数 | 输入 | 缓存输入 | 新增输入 | 输出 | 总 token | 缓存命中率 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 主教练父任务 | 10 | 68,196 | 58,880 | 9,316 | 4,018 | 72,214 | **86.34%** |
| 课程作者子任务 | 112 | 9,190,401 | 9,112,832 | 77,569 | 90,470 | 9,280,871 | **99.16%** |
| 整棵任务树 | 122 | 9,258,597 | 9,171,712 | 86,885 | 94,488 | 9,353,085 | **99.06%** |

口径：

```text
缓存命中率 = cached_input / input
计费 token = (input - cached_input) + output
```

整棵树：

```text
cached / total = 9,171,712 / 9,353,085 = 98.06%
billable       = 86,885 + 94,488 = 181,373
billable / total = 1.94%
```

解读：

- 作者是长链路、多轮工具调用，系统提示、固定摘要、工具 schema 和历史前缀高度稳定，
  缓存命中率升到 **99.16%**；主教练只有 10 次调用且首轮冷启动，命中率 **86.34%**。
- 总 token 9.35M 看起来很大，但真正按新增输入 + 输出计费的只有 **181,373**，约占
  总量的 **1.94%**。这也是预算必须按 billable 口径计算、不能用 total_tokens 判断
  “预算耗尽”的原因。
- 本轮 token 上限已按原值 4 倍放宽（作者 20M、训练计划 8M、旧作者流水线 8M / 320 次
  调用），实际用量远低于上限。

## 8. 与缓存相关的实现约束

- 固定前缀：系统提示、技能目录、工具 schema 顺序稳定；冻结摘要插在系统提示之后，
  尾部历史按预算保留。
- 工具结果裁剪：过长的旧工具输出可清理，最近两轮受保护，避免无谓破坏前缀缓存。
- 逐调用记账：`model.completed` 记录 `input / output / cached_input / total_tokens`；
  调用账本按稳定 `call_id` 去重，`subtree_usage` 同时给出 total 与 billable。
- 预算判定：根任务、子任务预留、运行时派发统一使用 billable；恢复、重试和委派不重置
  累计用量。

## 9. 回归与证据

- `test_agent_permissions.py`：51 个工具 × 3 列声明/执行一致性，列间边界、发现过滤、
  默认拒绝、运行时 schema 集合。
- `test_agent_scope.py`：委派深度、活跃子任务上限、目标幂等、缓存高命中不误报预算耗尽。
- `test_agent_concurrency.py`：并发轮询恰好接续一次、取消后代、分页、取消后不复活。
- `test_agent_recovery.py`：重启恢复、等待对象丢失诊断、预算释放、操作幂等。
- 真实链路证据：`qa/reports/20261214-real-l2-deepseek/real-l2.json`、`task-tree.json`、
  `timeline.jsonl`。

> 说明：本轮按用户指令使用 DeepSeek 官方 `deepseek-flash/max` 验证发布链路；计划文档
> 原先指定的 OpenCode Go `deepseek-v4.1-flash/max` 链路另见
> `qa/reports/20261214-real-l2-run3/`。两者都走同一套权限矩阵、工具注册表和发布事务。
