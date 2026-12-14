# QA 编排与证据

对应 `docs/full-test-and-repair-plan.md` 第 5 节。所有命令在仓库根目录执行。

## 分层运行

```powershell
python -X utf8 qa/run.py --scope agents      # 多智能体后端回归 (含权限/并发/恢复/范围)
python -X utf8 qa/run.py --scope backend     # 后端全量 discover + KataGo 集成
python -X utf8 qa/run.py --scope frontend    # web/*.js 语法 + 全部 Node 测试
python -X utf8 qa/run.py --scope browser     # Playwright (Edge) 烟测 qa/e2e
python -X utf8 qa/run.py --scope all         # 以上全部
```

每次运行写入 `qa/reports/<run-id>/summary.json`、`summary.md` 与 `logs/`。
`BLOCKED` 表示环境或模型阻塞，不是通过；任一分组失败时退出码非零。

## 真实模型

```powershell
# 发送前拦截 + 一条极小真实请求；不打印 key
python -X utf8 qa/real_model_smoke.py
python -X utf8 qa/real_model_smoke.py --live

# L2: 空课程库 → 主教练委派作者 → 作者发布 → 主教练接续
python -X utf8 qa/real/real_l2.py --timeout 2400
```

真实链路固定 `opencode-go` / `deepseek-v4.1-flash` / `effort=max`：
`qa/model_guard.py` 在 HTTP 发出前核对提供商、地址、请求体 model 与强度，
不匹配直接阻断。证据写入 `qa/reports/*`，不含凭据。

## 任务树与发布账本

```powershell
python -X utf8 qa/agent_trace.py --root <隔离工作区> --require-model
```

输出 `task-tree.json`、`timeline.jsonl`、`checks.json`，检查父子任务、
重复工具写入、未释放预留、模型与 max、提交版本一致性与终态树中的活跃后代。

## 用例登记

`qa/cases.json` 登记功能编号、适用层、样本、优先级、失败条件。状态值：
`PASS`、`FAIL`、`BLOCKED`、`SKIP`、`FLAKY`、`NOT RUN`、`N/A`。
