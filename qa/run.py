"""统一测试编排入口 (计划 §5.1)。

用法:
    python -X utf8 qa/run.py --scope agents
    python -X utf8 qa/run.py --scope backend
    python -X utf8 qa/run.py --scope frontend
    python -X utf8 qa/run.py --scope browser
    python -X utf8 qa/run.py --scope all

每个分组都记录退出码、实际用例数、跳过原因和完整日志, 不会用最后一条命令的
成功掩盖前面的失败。结果写到 qa/reports/<run-id>/summary.json 与 summary.md。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
QA = ROOT / "qa"
REPORTS = QA / "reports"
LOG_DIR = REPORTS / "logs"

AGENT_MODULES = [
    "test_agent_tasks",
    "test_agent_refinement",
    "test_coach_runtime",
    "test_coach_api",
    "test_coach_store",
    "test_main_coach_workspace",
    "test_coach_page_interaction",
    "test_harness",
    "test_agent_permissions",
    "test_agent_concurrency",
    "test_agent_recovery",
    "test_agent_scope",
    "test_model_policy",
]


def _run(command, cwd, log_path, timeout):
    started = time.monotonic()
    try:
        completed = subprocess.run(
            command, cwd=str(cwd), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
            env={**os.environ, "PYTHONIOENCODING": "utf-8",
                 "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"})
        output = (completed.stdout or "") + (completed.stderr or "")
        code = completed.returncode
        timeout_hit = False
    except subprocess.TimeoutExpired as exc:
        output = ((exc.stdout or "") if isinstance(exc.stdout, str) else "") \
            + ((exc.stderr or "") if isinstance(exc.stderr, str) else "")
        output += f"\n[timeout] 超过 {timeout}s\n"
        code = -9
        timeout_hit = True
    except FileNotFoundError as exc:
        output = f"[missing] {exc}\n"
        code = -2
        timeout_hit = False
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(output, encoding="utf-8")
    return {
        "command": command,
        "exit_code": code,
        "timeout": timeout_hit,
        "duration_seconds": round(time.monotonic() - started, 2),
        "log": str(log_path.relative_to(ROOT)),
        "output": output,
    }


def _unittest_counts(output):
    ran = re.search(r"Ran\s+(\d+)\s+tests?", output)
    skipped = re.search(r"skipped=(\d+)", output)
    failures = re.search(r"failures=(\d+)", output)
    errors = re.search(r"errors=(\d+)", output)
    return {
        "tests": int(ran.group(1)) if ran else None,
        "skipped": int(skipped.group(1)) if skipped else 0,
        "failures": int(failures.group(1)) if failures else 0,
        "errors": int(errors.group(1)) if errors else 0,
    }


def _node_counts(output):
    values = {}
    for key in ("tests", "pass", "fail", "skipped", "todo"):
        match = re.search(rf"^(?:#|\u2139)?\s*{key}\s+(\d+)\s*$", output,
                          re.MULTILINE)
        if match:
            values[key] = int(match.group(1))
    return {"tests": values.get("tests"), "skipped": values.get("skipped", 0),
            "failures": values.get("fail"), "errors": 0,
            "passed": values.get("pass")}


def _result(name, kinds, payload):
    return {"group": name, "kinds": kinds, **payload}


def group_agents(command_timeout):
    results = []
    result = _run([sys.executable, "-X", "utf8", "-m", "unittest", "-v",
                   *AGENT_MODULES], ROOT,
                  LOG_DIR / "agents.log", command_timeout)
    counts = _unittest_counts(result["output"])
    status = "PASS" if result["exit_code"] == 0 else "FAIL"
    results.append(_result("agents", ["backend", "frontend-contract"],
                           {**result, **counts, "status": status,
                            "note": "多智能体后端回归 (计划 §5.1 第一组)"}))
    return results


def group_backend(command_timeout):
    results = []
    discover = _run([sys.executable, "-X", "utf8", "-m", "unittest",
                     "discover", "-v", "-p", "test_*.py"], ROOT,
                    LOG_DIR / "backend-all.log", command_timeout)
    counts = _unittest_counts(discover["output"])
    results.append(_result("backend", ["backend"],
                           {**discover, **counts,
                            "status": "PASS" if discover["exit_code"] == 0 else "FAIL",
                            "note": "后端全量发现"}))
    katago = _run([sys.executable, "-X", "utf8",
                   "test_katago_integration.py"], ROOT,
                  LOG_DIR / "katago-integration.log", command_timeout)
    output = katago["output"]
    blocked = ("katago" in output.lower() and (
        "not found" in output.lower() or "missing" in output.lower()
        or "跳过" in output or "skip" in output.lower()))
    results.append(_result(
        "katago_integration", ["backend", "engine"],
        {"command": katago["command"], "exit_code": katago["exit_code"],
         "duration_seconds": katago["duration_seconds"], "log": katago["log"],
         "status": "BLOCKED" if blocked else
                   ("PASS" if katago["exit_code"] == 0 else "FAIL"),
         "note": "独立 KataGo 集成脚本; 引擎缺失时单列 BLOCKED"}))
    return results


def group_frontend(command_timeout):
    results = []
    syntax_failures = []
    for path in sorted((ROOT / "web").glob("*.js")):
        check = _run(["node", "--check", str(path)], ROOT,
                     LOG_DIR / f"syntax-{path.name}.log",
                     command_timeout)
        if check["exit_code"] != 0:
            syntax_failures.append({"file": path.name,
                                    "log": check["log"],
                                    "output": check["output"][-2000:]})
    results.append(_result("frontend_syntax", ["frontend"], {
        "status": "PASS" if not syntax_failures else "FAIL",
        "tests": len(list((ROOT / "web").glob("*.js"))),
        "failures": syntax_failures,
        "note": "web/*.js 逐文件 node --check"}))
    tests = sorted(path.name for path in ROOT.glob("test_*.js"))
    if not tests:
        results.append(_result("frontend", ["frontend"], {
            "status": "SKIP", "note": "没有 Node 测试文件"}))
        return results
    node = _run(["node", "--test", "--test-concurrency=1", *tests], ROOT,
                LOG_DIR / "frontend-all.log", command_timeout)
    counts = _node_counts(node["output"])
    results.append(_result("frontend", ["frontend"], {
        **node, **counts,
        "status": "PASS" if node["exit_code"] == 0 else "FAIL",
        "note": "全部 Node 测试 (含隔离 DOM/时钟/请求)"}))
    return results


def group_browser(command_timeout):
    directory = QA / "e2e"
    scripts = sorted(list(directory.glob("*.py")) + list(directory.glob("*.js"))) \
        if directory.exists() else []
    if not scripts:
        return [_result("browser", ["browser"], {
            "status": "BLOCKED", "tests": 0,
            "note": "qa/e2e 尚未提供 Playwright 剧本; 浏览器层不能用后端结果代替"})]
    results = []
    for script in scripts:
        if script.suffix == ".py":
            command = [sys.executable, "-X", "utf8", str(script)]
        else:
            command = ["node", str(script)]
        result = _run(command, ROOT, LOG_DIR / f"e2e-{script.name}.log",
                      command_timeout)
        results.append(_result(f"browser:{script.name}", ["browser"], {
            **result, "tests": None,
            "status": "PASS" if result["exit_code"] == 0 else "FAIL"}))
    return results


def environment_checks(scope):
    checks = []
    checks.append({
        "check": "python", "status": "PASS" if sys.version_info >= (3, 10) else "FAIL",
        "detail": sys.version.split()[0]})
    node = shutil.which("node")
    node_version = ""
    if node:
        try:
            node_version = subprocess.run(
                ["node", "--version"], capture_output=True, text=True,
                timeout=15).stdout.strip()
        except Exception:                    # noqa: BLE001
            node_version = ""
    checks.append({"check": "node",
                   "status": "PASS" if node else
                             ("FAIL" if "frontend" in scope or "all" in scope else "SKIP"),
                   "detail": node_version or "node 不在 PATH"})
    for relative in ("web/ai.html", "web/ai.js", "llmboard/server.py", "llmboard/coach_api.py"):
        path = ROOT / relative
        checks.append({"check": f"file:{relative}",
                       "status": "PASS" if path.exists() else "FAIL",
                       "detail": str(path)})
    try:
        import playwright                         # noqa: F401
        playwright_state = "PASS"
    except Exception:                             # noqa: BLE001
        playwright_state = "BLOCKED"
    checks.append({"check": "playwright", "status": playwright_state,
                   "detail": "浏览器层需要 Python Playwright + Chromium"})
    model = os.environ.get("OPENCODE_GO_API_KEY") or os.environ.get("OPENCODE_API_KEY")
    key_file = ROOT / "opencode_api-key.txt"
    checks.append({
        "check": "model-credentials", "status": "PASS" if (model or key_file.exists())
                                           else "BLOCKED",
        "detail": ("已提供本地测试密钥文件" if key_file.exists() and not model
                   else "真实模型剧本需要临时注入 OpenCode Go 凭据; 离线用例不使用")})
    return checks


def summarize(results):
    counts = {}
    for item in results:
        status = item.get("status") or "FAIL"
        counts[status] = counts.get(status, 0) + 1
    if counts.get("FAIL"):
        return "FAIL"
    if counts.get("BLOCKED"):
        return "BLOCKED"
    if counts.get("PASS"):
        return "PASS"
    return "SKIP"


def write_reports(run_id, scope, checks, results):
    directory = REPORTS / run_id
    directory.mkdir(parents=True, exist_ok=True)
    summary = {
        "run_id": run_id,
        "scope": scope,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "environment": checks,
        "results": [{key: value for key, value in item.items() if key != "output"}
                    for item in results],
        "overall": summarize(results),
        "note": "单一总百分比不替代分层统计; BLOCKED 表示环境或模型阻塞, 不是通过。",
    }
    (directory / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [f"# 测试运行 {run_id}", "",
             f"- 范围: {scope}", f"- 总体: {summary['overall']}", "",
             "## 环境", "", "| 检查 | 结果 | 详情 |", "| --- | --- | --- |"]
    for item in checks:
        lines.append(f"| {item['check']} | {item['status']} | {item['detail']} |")
    lines += ["", "## 分组", "",
              "| 分组 | 结果 | 用例数 | 失败 | 跳过 | 耗时(s) | 日志 |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
    for item in results:
        lines.append(
            f"| {item.get('group')} | {item.get('status')} | "
            f"{item.get('tests') if item.get('tests') is not None else '-'} | "
            f"{item.get('failures') if item.get('failures') is not None else '-'} | "
            f"{item.get('skipped') if item.get('skipped') is not None else '-'} | "
            f"{item.get('duration_seconds', '-')} | {item.get('log') or '-'} |")
    (directory / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return directory, summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", default="agents",
                        choices=["agents", "backend", "frontend", "browser", "all"])
    parser.add_argument("--timeout", type=int, default=3600,
                        help="每组命令的超时秒数")
    args = parser.parse_args(argv)
    scope = args.scope
    run_id = time.strftime("%Y%m%d-%H%M%S")
    global LOG_DIR
    LOG_DIR = REPORTS / run_id / "logs"
    checks = environment_checks(scope)
    results = []
    if scope in ("agents", "all"):
        results += group_agents(args.timeout)
    if scope in ("backend", "all"):
        results += group_backend(args.timeout)
    if scope in ("frontend", "all"):
        results += group_frontend(args.timeout)
    if scope in ("browser", "all"):
        results += group_browser(args.timeout)
    directory, summary = write_reports(run_id, scope, checks, results)
    print(f"report: {directory}")
    for item in summary["results"]:
        print(f"{item['status']:8} {item['group']} "
              f"tests={item.get('tests')} failures={item.get('failures')}")
    print(f"overall: {summary['overall']}")
    return 0 if summary["overall"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
