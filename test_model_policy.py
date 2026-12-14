"""模型与强度固定策略 (计划 §2.1): 发送前拦截最小回归。"""

import unittest
from types import SimpleNamespace

from llmboard.ai import ModelClient
from qa.agent_trace import check_model
from qa.model_guard import (EXPECTED_BASE_URL, EXPECTED_MODEL,
                            ModelPolicyError, enforce_model_policy, guard_client)


def client(effort="max", model=EXPECTED_MODEL):
    return ModelClient("opencode-go", key="test-key", model=model, effort=effort)


class ModelPolicyTests(unittest.TestCase):
    def test_expected_payload_passes_and_is_used_by_chat(self):
        target = client()
        payload = target._payload([{"role": "user", "content": "x"}], 1000)
        self.assertEqual(payload["model"], EXPECTED_MODEL)
        self.assertEqual(payload["reasoning_effort"], "max")
        self.assertEqual(target.base_url.rstrip("/"), EXPECTED_BASE_URL)
        self.assertTrue(enforce_model_policy(target, payload))

    def test_wrong_model_effort_or_provider_is_blocked_before_send(self):
        calls = []
        target = client(effort="low")
        target._request = lambda path, body: calls.append((path, body))
        guarded = guard_client(target)
        with self.assertRaises(ModelPolicyError):
            guarded._request("/chat/completions",
                             {"model": EXPECTED_MODEL, "reasoning_effort": "low"})
        self.assertEqual(calls, [])
        with self.assertRaises(ModelPolicyError):
            enforce_model_policy(target, {"model": "deepseek-v4-pro",
                                          "reasoning_effort": "max"})
        with self.assertRaises(ModelPolicyError):
            enforce_model_policy(SimpleNamespace(kind="deepseek",
                                                 base_url=EXPECTED_BASE_URL),
                                 {"model": EXPECTED_MODEL, "reasoning_effort": "max"})
        with self.assertRaises(ModelPolicyError):
            enforce_model_policy(target, {"model": EXPECTED_MODEL})

    def test_responses_payload_uses_reasoning_effort_max(self):
        target = client()
        enforce_model_policy(target, {"model": EXPECTED_MODEL,
                                      "reasoning": {"effort": "max", "summary": "auto"}})
        with self.assertRaises(ModelPolicyError):
            enforce_model_policy(target, {"model": EXPECTED_MODEL,
                                          "reasoning": {"effort": "high"}})

    def test_trace_model_check_requires_same_model_and_max(self):
        good = {"model_config": {"model": "opencode-go:deepseek-v4.1-flash",
                                 "effort": "max"}}
        bad_effort = {"model_config": {"model": "opencode-go:deepseek-v4.1-flash",
                                       "effort": "low"}}
        bad_model = {"model_config": {"model": "deepseek:deepseek-flash",
                                      "effort": "max"}}
        self.assertTrue(check_model(good, True))
        self.assertTrue(check_model(
            {"model_config": {"model": "656bf636:deepseek-v4.1-flash",
                              "effort": "max"}},
            True, {"656bf636": "opencode-go"}))
        self.assertFalse(check_model(bad_effort, True))
        self.assertFalse(check_model(bad_model, True))
        # 离线兼容检查不因历史常量阻断。
        self.assertTrue(check_model(bad_model, False))


if __name__ == "__main__":
    unittest.main()
