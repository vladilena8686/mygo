"""教练持久运行时 (coach_runtime) 的测试: 状态机、幂等工具、取消、恢复与预算。"""

import json
import tempfile
import unittest
from pathlib import Path

from llmboard.coach_runtime import CoachRuntime, RunConfig, ToolRegistry
from llmboard.coach_store import CoachError, CoachStore
from llmboard.game import GameError


def tool_call(name, args=None, call_id="call-1"):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args or {})}}


class FakeResponder:
    """按剧本回放的模型: 记录每次收到的消息与工具声明。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, messages, max_tokens, tools):
        self.calls.append({"messages": list(messages), "max_tokens": max_tokens,
                           "tools": [item["function"]["name"] for item in tools]})
        if not self.script:
            return {"message": {"content": "收尾结论"}, "usage": {"input": 5, "output": 5}}
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return {"message": item, "usage": {"input": 11, "output": 7}}


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = CoachStore(Path(self.temp.name))
        self.addCleanup(self.store.close)
        self.thread = self.store.create_thread("local", "general", "general", title="测试")
        self.registry = ToolRegistry()
        self.calls = []
        self.registry.register(
            "echo", "回显一个字符串。",
            {"type": "object", "properties": {"text": {"type": "string"}}},
            self._echo)
        self.runtime = CoachRuntime(self.store, self.registry)

    def _echo(self, args, allow):
        self.calls.append(args.get("text"))
        return {"echo": args.get("text"), "disclosure": allow.get("mode")}

    def _new_run(self, config=None, role="coach"):
        return self.runtime.create_run(self.thread["thread_id"], role=role,
                                        config=config or RunConfig(max_steps=4))

    def _messages(self, checkpoint=None):
        return [{"role": "user", "content": "这口气还剩几个?"}]

    def test_factory_uses_run_model_and_thread_session_without_caching_old_client(self):
        created = []

        class Client:
            def __init__(self, config):
                self.config = dict(config)

            def chat(self, messages, max_tokens, tools=None):
                return {"message": {"content": self.config["model"]},
                        "usage": {"input": 4, "output": 2}}

        def factory(config, session_id=None):
            created.append((dict(config), session_id))
            return Client(config)

        runtime = CoachRuntime(self.store, self.registry, client_factory=factory)
        for config in [{"model": "go:muse", "effort": "low"},
                       {"model": "deepseek:flash", "effort": "high"}]:
            run = runtime.create_run(self.thread["thread_id"], model_config=config)
            result = runtime.execute(run["run_id"], self._messages)
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(result["steps"][-1]["content"], config["model"])
        self.assertEqual([row[0]["model"] for row in created], ["go:muse", "deepseek:flash"])
        self.assertEqual([row[1] for row in created], [self.thread["thread_id"]] * 2)
        self.assertIsNone(runtime.client)

    def test_client_retry_emits_model_retry_event_and_recovers_in_same_run(self):
        # 504 只在传输层重试: 同一 Run 内恢复成功, 时间线留一条 model.retry。
        from io import BytesIO
        from unittest.mock import Mock, patch
        from urllib.error import HTTPError

        from llmboard.ai import ModelClient

        client = ModelClient(kind="opencode-go", key="test-key",
                             model="muse-ember-1.1-free")
        packet = {"choices": [{"message": {"role": "assistant", "content": "恢复成功"},
                               "finish_reason": "stop"}],
                  "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                            "total_tokens": 12}}
        client._opener = Mock()
        client._opener.open.side_effect = [
            HTTPError("", 504, "Gateway Timeout", {}, None),
            BytesIO(json.dumps(packet).encode())]
        runtime = CoachRuntime(self.store, self.registry, client=client)
        run = runtime.create_run(self.thread["thread_id"], role="coach",
                                 config=RunConfig(max_steps=4))
        with patch("llmboard.ai.time.sleep"):
            result = runtime.execute(run["run_id"], self._messages)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["steps"][-1]["content"], "恢复成功")
        self.assertEqual(client.calls, 2)
        retries = [e for e in runtime.events(run["run_id"]) if e["type"] == "model.retry"]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0]["payload"]["reason"], "http_504")
        self.assertEqual(retries[0]["payload"]["attempt"], 1)

    def test_tool_batch_over_four_is_truncated_before_saving(self):
        # 每轮最多执行 4 个工具调用; 落盘的助手消息必须同步截断, 否则下一轮
        # 请求带着悬空 tool_calls 被提供商以 HTTP 400 拒绝 (真实链路回归)。
        run = self._new_run(RunConfig(max_steps=4, max_tool_calls=20))
        batch = {"content": "", "tool_calls": [
            tool_call("echo", {"text": "t%d" % i}, call_id="c%d" % i) for i in range(6)]}
        responder = FakeResponder([batch, {"content": "收尾结论"}])
        result = self.runtime.execute(run["run_id"], self._messages, responder=responder)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(self.calls, ["t0", "t1", "t2", "t3"])
        # 第二轮发给模型的历史不含悬空 tool_calls。
        second_history = responder.calls[1]["messages"]
        assistant_rows = [m for m in second_history if m.get("role") == "assistant" and m.get("tool_calls")]
        tool_rows = [m for m in second_history if m.get("role") == "tool"]
        self.assertEqual(len(assistant_rows), 1)
        self.assertEqual(len(assistant_rows[0]["tool_calls"]), 4)
        self.assertEqual(len(tool_rows), 4)

    def test_delegated_tool_receives_parent_model_snapshot(self):
        seen = []
        self.registry.register("delegate", "delegate", {"type": "object"},
                               lambda args, allow: seen.append(allow) or {})
        config = {"model": "go:muse", "effort": "medium"}
        run = self.runtime.create_run(self.thread["thread_id"], model_config=config)
        responder = FakeResponder([{"tool_calls": [tool_call("delegate")]}, {"content": "done"}])
        self.runtime.execute(run["run_id"], self._messages, responder=responder)
        self.assertEqual(seen[0]["model_config"], config)
        self.assertEqual(seen[0]["run_id"], run["run_id"])

    # ------------------------------------------------------------ 基本流程
    def test_run_succeeds_and_records_the_answer(self):
        run = self._new_run()
        responder = FakeResponder([{"content": "只剩一口气。"}])
        result = self.runtime.execute(run["run_id"], self._messages, responder=responder)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["steps"][0]["content"], "只剩一口气。")
        self.assertEqual(result["usage"]["output"], 7)

    def test_cache_hit_rate_is_computed_from_reported_usage(self):
        run = self._new_run()

        def responder(messages, max_tokens, tools):
            return {"message": {"content": "结论"},
                    "usage": {"input": 100, "output": 10, "cached_input": 75}}

        result = self.runtime.execute(run["run_id"], self._messages, responder=responder)
        self.assertEqual(result["usage"]["cached_input"], 75)
        self.assertEqual(result["usage"]["cache_hit_rate"], 0.75)

    def test_context_overflow_compacts_once_and_retries(self):
        seen = []

        def responder(messages, max_tokens, tools):
            seen.append([m.get("content") or "" for m in messages])
            if len(seen) == 1:
                raise GameError("maximum context length is 128000 tokens")
            return {"message": {"content": "压缩后答完"},
                    "usage": {"input": 10, "output": 3}}

        def builder(checkpoint=None):
            return [{"role": "system", "content": "固定系统"},
                    {"role": "user", "content": "旧轮次内容" + "旧" * 20000},
                    {"role": "assistant", "content": "旧回答"},
                    {"role": "user", "content": "最新问题"}]

        run = self._new_run()
        result = self.runtime.execute(run["run_id"], builder, responder=responder)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(seen[1][0], "固定系统")
        self.assertTrue(all("旧轮次" not in text for text in seen[1]))
        self.assertIn("最新问题", seen[1][-1])
        events = self.runtime.events(run["run_id"])
        self.assertTrue(any(event["type"] == "context.bound"
                            and (event.get("payload") or {}).get("reason") == "overflow"
                            for event in events))

    def test_oversized_tool_result_is_truncated_before_the_next_call(self):
        self.registry.register("big", "回一个大结果。", {"type": "object", "properties": {}},
                               lambda args, allow: {"data": "x" * 30000})
        responder = FakeResponder([{"tool_calls": [tool_call("big")]}, {"content": "看完"}])
        run = self._new_run()
        result = self.runtime.execute(run["run_id"], self._messages, responder=responder)
        self.assertEqual(result["status"], "succeeded")
        tool_messages = [m for m in responder.calls[1]["messages"] if m.get("role") == "tool"]
        self.assertTrue(tool_messages)
        self.assertLess(len(tool_messages[-1]["content"]), 13000)
        self.assertIn("截断", tool_messages[-1]["content"])
        messages = self.store.messages(self.thread["thread_id"])
        self.assertEqual(messages[-1]["role"], "assistant")

    def test_events_are_appended_in_order(self):
        run = self._new_run()
        self.runtime.execute(run["run_id"], self._messages,
                             responder=FakeResponder([{"content": "好"}]))
        types = [event["type"] for event in self.runtime.events(run["run_id"])]
        self.assertEqual(types[0], "run.started")
        self.assertEqual(types[-1], "run.finished")
        self.assertIn("model.delta", types)

    def test_readable_reasoning_is_emitted_and_encrypted_is_not(self):
        run = self._new_run()
        self.runtime.execute(run["run_id"], self._messages, responder=FakeResponder([
            {"content": "结论", "reasoning_content": "先数气再下结论。"}]))
        events = self.runtime.events(run["run_id"])
        deltas = [e for e in events if e["type"] == "reasoning.delta"]
        self.assertEqual(len(deltas), 1)
        self.assertEqual(deltas[0]["payload"]["content"], "先数气再下结论。")

        run2 = self._new_run()
        self.runtime.execute(run2["run_id"], self._messages, responder=FakeResponder([
            {"content": "结论",
             "reasoning_details": [{"type": "reasoning.encrypted", "data": "密文"}]}]))
        # 加密推理原文不可见: 不再假装没有思考, 而是发一条 note 说明 (前端淡化显示),
        # 不把密文当推理正文。
        notes = [e for e in self.runtime.events(run2["run_id"])
                 if e["type"] == "reasoning.delta"]
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0]["payload"]["note"])
        self.assertNotIn("密文", notes[0]["payload"]["content"])

    def test_deepseek_reasoning_is_replayed_in_tool_history(self):
        # DeepSeek 思考模式带 tools 时, 历史 assistant 的 reasoning_content
        # 必须原样回传; 只回 content/tool_calls 会被 HTTP 400 拒绝。
        run = self.runtime.create_run(
            self.thread["thread_id"], role="coach",
            model_config={"model": "deepseek:deepseek-flash", "effort": "max"},
            config=RunConfig(max_steps=4, max_tool_calls=20))
        responder = FakeResponder([
            {"content": "", "reasoning_content": "先回显再收尾。",
             "tool_calls": [tool_call("echo", {"text": "一"}, call_id="c1")]},
            {"content": "收尾", "reasoning_content": "工具结果够了。"},
        ])
        result = self.runtime.execute(run["run_id"], self._messages, responder=responder)
        self.assertEqual(result["status"], "succeeded")
        assistant_rows = [m for m in responder.calls[1]["messages"]
                          if m.get("role") == "assistant"]
        self.assertEqual(assistant_rows[0]["reasoning_content"], "先回显再收尾。")
        saved = [m for m in self.store.messages(self.thread["thread_id"])
                 if m.get("role") == "assistant"]
        self.assertEqual([m.get("reasoning") for m in saved],
                         ["先回显再收尾。", "工具结果够了。"])

    def test_legacy_deepseek_checkpoint_gets_empty_reasoning_backfilled(self):
        # 旧检查点没有存推理: 恢复时补空串, 让已经 400 的任务能继续跑。
        call = tool_call("echo", {"text": "一"}, call_id="c1")
        run = self.runtime.create_run(
            self.thread["thread_id"], role="coach",
            model_config={"model": "deepseek:deepseek-flash", "effort": "max"},
            config=RunConfig(max_steps=4, max_tool_calls=20))
        self.store.update_run(run["run_id"], status="failed", checkpoint={
            "steps": 1, "tool_calls": 1, "usage": {"input": 0, "output": 0},
            "messages": self._messages() + [
                {"role": "assistant", "content": "", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "c1",
                 "content": json.dumps({"echo": "一"}, ensure_ascii=False)}]})
        successor = self.runtime.resume(run["run_id"])
        responder = FakeResponder([{"content": "收尾"}])
        result = self.runtime.execute(successor["run_id"], responder=responder)
        self.assertEqual(result["status"], "succeeded")
        assistant_rows = [m for m in responder.calls[0]["messages"]
                          if m.get("role") == "assistant"]
        self.assertEqual(assistant_rows[0]["reasoning_content"], "")

    def test_unknown_event_type_is_rejected(self):
        run = self._new_run()
        with self.assertRaises(CoachError) as bad:
            self.runtime.emit(run["run_id"], "not.an.event")
        self.assertEqual(bad.exception.code, "provider_error")

    # ------------------------------------------------------------ 工具
    def test_tool_call_runs_and_is_recorded(self):
        run = self._new_run()
        responder = FakeResponder([
            {"content": "", "tool_calls": [tool_call("echo", {"text": "A4"})]},
            {"content": "这块棋的气在 D4 一侧。"},
        ])
        result = self.runtime.execute(run["run_id"], self._messages, responder=responder)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(self.calls, ["A4"])
        operations = self.store.operations(run["run_id"])
        self.assertEqual(len(operations), 1)
        self.assertEqual(operations[0]["status"], "done")
        self.assertEqual(operations[0]["result"]["echo"], "A4")
        # 工具结果落盘为 tool 消息 (带 tool_call_id), 下一轮重建历史靠它对齐前缀。
        saved = self.store.messages(self.thread["thread_id"])
        tool_rows = [m for m in saved if m["role"] == "tool"]
        self.assertEqual(len(tool_rows), 1)
        self.assertEqual(tool_rows[0]["tool_call_id"], "call-1")
        self.assertIn("A4", tool_rows[0]["content"])
        completed = [e for e in self.runtime.events(run["run_id"])
                     if e["type"] == "model.completed"]
        self.assertEqual(len(completed), 2)
        self.assertEqual(completed[0]["payload"]["input"], 11)

    def test_the_same_tool_call_is_not_executed_twice(self):
        run = self._new_run()
        call = tool_call("echo", {"text": "B2"}, call_id="same-call")
        responder = FakeResponder([
            {"content": "", "tool_calls": [call]},
            {"content": "", "tool_calls": [call]},
            {"content": "结论"},
        ])
        result = self.runtime.execute(run["run_id"], self._messages, responder=responder)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(self.calls, ["B2"])
        operations = self.store.operations(run["run_id"])
        self.assertEqual(len(operations), 1)
        self.assertEqual(result["steps"][1]["replayed"], True)

    def test_tool_error_is_kept_as_a_result_not_a_crash(self):
        self.registry.register(
            "boom", "总是失败。", {"type": "object", "properties": {}},
            lambda args, allow: (_ for _ in ()).throw(RuntimeError("炸了")))
        run = self._new_run()
        responder = FakeResponder([
            {"content": "", "tool_calls": [tool_call("boom", call_id="c-boom")]},
            {"content": "工具出错但我还能回答。"},
        ])
        result = self.runtime.execute(run["run_id"], self._messages, responder=responder)
        self.assertEqual(result["status"], "succeeded")
        self.assertFalse(result["steps"][0]["ok"])
        self.assertIn("炸了", result["steps"][0]["result"]["error"])

    # ------------------------------------------------------------ 预算
    def test_tool_budget_ends_as_partial(self):
        run = self._new_run(RunConfig(max_steps=4, max_tool_calls=1))
        responder = FakeResponder([
            {"content": "", "tool_calls": [tool_call("echo", {"text": "一"}, call_id="c1")]},
            {"content": "", "tool_calls": [tool_call("echo", {"text": "二"}, call_id="c2")]},
        ])
        result = self.runtime.execute(run["run_id"], self._messages, responder=responder)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["error"], "达到最大工具调用次数")
        self.assertEqual(self.calls, ["一"])

    def test_step_budget_ends_as_partial(self):
        run = self._new_run(RunConfig(max_steps=2))
        responder = FakeResponder([
            {"content": "", "tool_calls": [tool_call("echo", {"text": "一"}, call_id="c1")]},
            {"content": "", "tool_calls": [tool_call("echo", {"text": "二"}, call_id="c2")]},
        ])
        result = self.runtime.execute(run["run_id"], self._messages, responder=responder)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["error"], "达到最大步数")

    def _agent_task(self, budget=None):
        from llmboard.agent_tasks import (default_allowed_effects,
                                          default_completion_checks)
        return self.store.create_agent_task(
            "local", self.thread["thread_id"], intent="author_course",
            goal="生成课程", deliverables=[],
            completion_checks=default_completion_checks("author_course", []),
            allowed_effects=default_allowed_effects("author_course", []),
            budget=budget or {})

    def test_cached_input_does_not_burn_token_budget(self):
        # 计费口径只计新增输入+输出: 缓存 99995/100000 时两轮共 12 计费 token,
        # 名义上限 10 在第二轮后才触顶 (旧口径第一轮就会耗尽)。
        class CachedResponder(FakeResponder):
            def __call__(self, messages, max_tokens, tools):
                self.calls.append({"messages": list(messages)})
                item = self.script.pop(0) if self.script else {"content": "收尾"}
                return {"message": item,
                        "usage": {"input": 100000, "cached_input": 99995,
                                  "output": 1, "total_tokens": 100001}}

        task = self._agent_task(budget={"max_total_tokens": 10})
        run = self.runtime.create_run(
            self.thread["thread_id"], role="author", task_id=task["task_id"],
            config=RunConfig(max_steps=16, max_tool_calls=40,
                             max_output_tokens=32000))
        responder = CachedResponder([
            {"content": "", "tool_calls": [tool_call("echo", {"text": "一"}, call_id="c1")]},
            {"content": "", "tool_calls": [tool_call("echo", {"text": "二"}, call_id="c2")]},
            {"content": "收尾"},
        ])
        result = self.runtime.execute(
            run["run_id"], self._messages, responder=responder,
            agent_task_id=task["task_id"])
        self.assertEqual(len(responder.calls), 2)
        self.assertEqual(result["status"], "partial")
        self.assertIn("预算耗尽", result["error"])

    def test_issue_loop_guard_stops_repeated_validation_failure(self):
        # 同一诊断码连续 6 轮验证不过: 停在 partial 并保留草稿, 不无限绕圈。
        def failing_validate(args, allow):
            return {"status": "needs_review",
                    "issues": [{"code": "target_color", "severity": "error",
                                "evidence_ref": "目标颜色写错",
                                "suggested_fix": "按棋盘改"}]}

        self.registry.register(
            "course_validate", "验证(测试替身)。", {"type": "object"}, failing_validate,
            roles=("author", "coach"))
        task = self._agent_task(budget={"max_total_tokens": 10 ** 9})
        run = self.runtime.create_run(
            self.thread["thread_id"], role="author", task_id=task["task_id"],
            config=RunConfig(max_steps=16, max_tool_calls=40,
                             max_output_tokens=32000))
        script = [{"content": "",
                   "tool_calls": [tool_call("course_validate", {"round": i},
                                            call_id=f"v{i}")]}
                  for i in range(10)]
        responder = FakeResponder(script)
        result = self.runtime.execute(
            run["run_id"], self._messages, responder=responder,
            agent_task_id=task["task_id"])
        self.assertEqual(result["status"], "partial")
        self.assertIn("验证循环不收敛", result["error"])
        self.assertEqual(len(responder.calls), 6)

    def test_budget_remaining_is_written_into_the_checkpoint(self):
        run = self._new_run(RunConfig(max_steps=4, max_tool_calls=2))
        self.runtime.execute(run["run_id"], self._messages, responder=FakeResponder([
            {"content": "", "tool_calls": [tool_call("echo", {"text": "一"}, call_id="c1")]},
            {"content": "好了"},
        ]))
        checkpoint = self.store.run(run["run_id"])["checkpoint"]
        self.assertEqual(checkpoint["budget_remaining"]["max_steps"], 2)
        self.assertEqual(checkpoint["budget_remaining"]["max_tool_calls"], 1)
        self.assertEqual(checkpoint["steps"], 2)
        self.assertEqual(checkpoint["goal"], "")

    # ------------------------------------------------------------ 失败
    def test_model_error_becomes_failed(self):
        run = self._new_run()
        responder = FakeResponder([RuntimeError("网络断了")])
        result = self.runtime.execute(run["run_id"], self._messages, responder=responder)
        self.assertEqual(result["status"], "failed")
        self.assertIn("网络断了", result["error"])

    def test_empty_answer_becomes_failed(self):
        run = self._new_run()
        result = self.runtime.execute(run["run_id"], self._messages,
                                      responder=FakeResponder([{"content": "   "}]))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "模型没有给出结论")

    # ------------------------------------------------------------ 取消
    def test_cancel_stops_the_run(self):
        run = self._new_run()

        def responder(messages, max_tokens, tools):
            self.runtime.cancel(run["run_id"])
            return {"message": {"content": "这句话不该被采纳"}, "usage": {}}

        result = self.runtime.execute(run["run_id"], self._messages, responder=responder)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.store.run(run["run_id"])["status"], "cancelled")

    # ------------------------------------------------------------ 恢复
    def _interrupted_run(self):
        """跑到一半断掉的运行: 工具已经执行过, 随后模型调用报错。"""
        run = self._new_run()
        self.runtime.execute(run["run_id"], self._messages, responder=FakeResponder([
            {"content": "", "tool_calls": [tool_call("echo", {"text": "一"}, call_id="c1")]},
            RuntimeError("网络断了"),
        ]))
        return run

    def test_resume_creates_a_successor_from_the_checkpoint(self):
        run = self._interrupted_run()
        self.assertEqual(self.store.run(run["run_id"])["status"], "failed")
        successor = self.runtime.resume(run["run_id"])
        self.assertEqual(successor["parent_run_id"], run["run_id"])
        self.assertEqual(successor["checkpoint"]["steps"], 1)
        self.assertEqual(successor["checkpoint"]["tool_calls"], 1)
        self.assertTrue(successor["checkpoint"]["messages"])

    def test_resumed_run_continues_from_the_saved_messages(self):
        run = self._interrupted_run()
        successor = self.runtime.resume(run["run_id"])
        responder = FakeResponder([{"content": "接着说"}])
        result = self.runtime.execute(successor["run_id"], responder=responder)
        self.assertEqual(result["status"], "succeeded")
        sent = responder.calls[0]["messages"]
        self.assertTrue(any(item.get("role") == "tool" for item in sent))

    def test_resumed_run_reuses_the_finished_tool_operation(self):
        run = self._interrupted_run()
        call = tool_call("echo", {"text": "一"}, call_id="c1")
        successor = self.runtime.resume(run["run_id"])
        self.runtime.execute(successor["run_id"], responder=FakeResponder([
            {"content": "", "tool_calls": [call]},
            {"content": "收尾"},
        ]))
        self.assertEqual(self.calls, ["一"])
        self.assertEqual(len(self.store.operations(run["run_id"])), 1)

    def test_interrupted_runs_become_recoverable(self):
        run = self._new_run()
        self.store.update_run(run["run_id"], status="running")
        count = self.runtime.recover_interrupted()
        self.assertEqual(count, 1)
        self.assertEqual(self.store.run(run["run_id"])["status"], "recoverable")

    def test_running_run_cannot_be_resumed(self):
        run = self._new_run()
        self.store.update_run(run["run_id"], status="running")
        with self.assertRaises(CoachError) as bad:
            self.runtime.resume(run["run_id"])
        self.assertEqual(bad.exception.code, "provider_error")

    # ------------------------------------------------------------ 工具注册表
    def test_registry_gates_by_role(self):
        registry = ToolRegistry()
        registry.register("only_teacher", "只给老师。", {"type": "object"}, lambda a, l: {},
                          roles=("teacher",))
        with self.assertRaises(CoachError) as bad:
            registry.allows("only_teacher", "coach", {"mode": "teacher"})
        self.assertEqual(bad.exception.code, "provider_error")

    def test_registry_gates_by_disclosure_level(self):
        registry = ToolRegistry()
        registry.register("teacher_only", "只给老师。", {"type": "object"}, lambda a, l: {},
                          roles=("coach", "teacher"), min_disclosure="teacher")
        registry.allows("teacher_only", "coach", {"mode": "teacher"})
        with self.assertRaises(CoachError) as bad:
            registry.allows("teacher_only", "coach", {"mode": "student"})
        self.assertEqual(bad.exception.code, "provider_error")

    def test_schemas_only_contain_allowed_tools(self):
        registry = ToolRegistry()
        registry.register("a", "A", {"type": "object"}, lambda a, l: {}, roles=("coach",))
        registry.register("b", "B", {"type": "object"}, lambda a, l: {}, roles=("teacher",))
        names = [item["function"]["name"] for item in registry.schemas("coach")]
        self.assertEqual(names, ["a"])


if __name__ == "__main__":
    unittest.main()
