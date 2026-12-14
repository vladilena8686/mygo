# OpenCode Go 模型接入

2026-12-10，按 OpenCode Go 官方文档与实际 API 返回完成接入。

## 官方接口与模型发现

- 文档：[OpenCode Go](https://opencode.ai/docs/console/go/)、[第三方 Harness 接入](https://opencode.ai/docs/console/harnesses)。
- Chat Completions：`https://opencode.ai/inference/go/openai/v1/chat/completions`。
- 模型列表：`https://opencode.ai/inference/go/v1/models`，与推理接口的路径分别处理。
- 使用 Bearer key、自有 User-Agent `GoStudio/1.0` 与会话级 `x-opencode-session`。不冒充 OpenCode 或其他客户端。
- 从模型列表读取可用思考强度，过滤非聊天模型。当前 Muse Ember 1.1 Free 的 ID 为 `muse-ember-1.1-free`，声明支持 minimal、low、medium、high、xhigh、max。

## 当前配置与使用

用户提供的 key 已通过现有提供商存储保存于本地运行配置。原始密钥文件已加入 `.gitignore`，密钥不写入本文或测试报告。

当前启用 Muse Ember 1.1 Free，默认选择 low。DeepSeek 官方的 Flash 与 V4 Pro 继续可选；OpenCode Go 的其他聊天模型可在“设置 → 模型”中按需启用。

教练主页面和课内侧栏均提供模型与思考强度选择，沿用工作台的默认模型设置。切换后，下一条请求使用新选择，已有会话继续保留。运行中的请求固定自己的模型配置，不随随后切换而变化。

持久 Coach Runtime 每次按 Run 的模型快照创建独立客户端，不再缓存第一次使用的客户端。相同 Thread 使用稳定会话 ID。课程生成使用作者 Thread 的会话 ID；由 Coach 委派生成课程时，继承父 Run 的模型配置并保留 parent_run_id。

本轮同时修复了持久 Coach 的客户端工厂未被实际使用、消息构建列表误作回调，以及跨工具调用累计 token 重复计数的问题。主教练单次输出上限调整为 10,000 token，适配需要推理空间的模型。

桌面版继续暂缓。本轮未打包或调试桌面程序。已运行的旧服务需要重新加载源码与模型配置后，页面才会显示新入口。

## 实际测试

测试摘要位于 `.llmboard/opencode-go-coach-test.json`，不含 key。

| 测试 | 结果 |
| --- | --- |
| Go 官方模型发现与简短提子解释 | 成功，Muse Ember 返回 stop；358 token |
| 内置持久 Coach 工具调用 | run-3b30e5e7ec，Muse Ember / low，调用 inspect_groups；4,619 token |
| 同一会话切换到 DeepSeek Flash | run-7b247e5954，成功延续上一轮，正确回答目标 D6、唯一气点 D5；1,985 token |
| 主教练页面所用接口 | Muse Ember / low，通过真实 CoachAgent 返回概念解释；2,094 token |

工具调用测试使用一颗 D6 黑子、C6/E6/D7 白子包围的 9 路局面。规则工具确认唯一气点为 D5，Muse 根据工具结果解释白在 D5 提子。测试没有生成新课程，也没有代替模型编写答案。

首次持久 Coach 试跑暴露了消息回调接线错误（run-13f1f05ba7），随后修复并完成上述成功试跑；失败记录保留在运行历史。

相关 191 项 Python 回归与 14 项前端检查通过，覆盖 Go 请求与模型目录、模型切换、会话 ID、父任务配置继承、Coach API 和现有课程生成回归。另补跑原有模型适配器和对弈会话 27 项检查，通过；合计 218 项 Python 检查通过。
