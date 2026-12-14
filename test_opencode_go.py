"""OpenCode Go 官方接口与按模型声明的思考强度。"""

import json
import os
import unittest
from io import BytesIO
from unittest.mock import Mock, patch

from llmboard.ai import ModelClient, highest_effort, opencode_go_key


class OpenCodeGoTests(unittest.TestCase):
    def client(self, **kw):
        return ModelClient("opencode-go", key="test-key", model="muse-ember-1.1-free", **kw)

    def test_official_endpoint_reasoning_and_honest_client_identity(self):
        client = self.client(effort="medium", session_id="thread-1")
        self.assertEqual(client.base_url, "https://opencode.ai/inference/go/openai/v1")
        headers = client._headers()
        self.assertEqual(headers["User-Agent"], "GoStudio/1.0")
        self.assertEqual(headers["x-opencode-session"], "thread-1")
        self.assertEqual(client._headers()["x-opencode-session"], "thread-1")
        payload = client._payload([{"role": "user", "content": "test"}], 10000)
        self.assertEqual(payload["reasoning_effort"], "medium")
        self.assertNotIn("thinking", payload)

    def test_opencode_go_key_from_environment(self):
        # 与 DeepSeek 对齐: 环境变量直填或 *_FILE 指向只含 key 的文本文件, 文件优先。
        import tempfile
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as fh:
            fh.write("file-key\n")
            key_path = fh.name
        try:
            with patch.dict(os.environ, {"OPENCODE_GO_API_KEY": "env-key"}):
                os.environ.pop("OPENCODE_GO_API_KEY_FILE", None)
                self.assertEqual(opencode_go_key(), "env-key")
            with patch.dict(os.environ, {"OPENCODE_GO_API_KEY": "env-key",
                                         "OPENCODE_GO_API_KEY_FILE": key_path}):
                self.assertEqual(opencode_go_key(), "file-key")
            with patch.dict(os.environ, {"OPENCODE_GO_API_KEY": "env-key",
                                         "OPENCODE_GO_API_KEY_FILE": key_path + ".missing"}):
                self.assertEqual(opencode_go_key(), "")
        finally:
            os.unlink(key_path)

    def test_highest_effort_uses_rank_not_list_position(self):
        self.assertEqual(highest_effort(["max", "low", "xhigh"]), "max")
        self.assertEqual(highest_effort(["xhigh", "low"]), "xhigh")
        self.assertEqual(highest_effort(["none", "high"]), "high")
        self.assertEqual(highest_effort(["none"]), "none")
        self.assertEqual(highest_effort([]), "none")

    def test_separate_conversations_do_not_share_a_process_global_session(self):
        self.assertNotEqual(self.client().session_id, self.client().session_id)

    def test_catalog_uses_models_endpoint_and_actual_model_efforts(self):
        client = self.client()
        packet = {"data": [
            {"id": "muse-ember-1.1-free", "name": "Muse Ember 1.1 Free", "type": "chat",
             "capabilities": {"reasoning": {"supported": True,
                 "effort": ["minimal", "low", "medium", "high", "xhigh", "max"]}}},
            {"id": "embedding-only", "type": "embedding"}
        ]}
        client._opener = Mock()
        client._opener.open.return_value = BytesIO(json.dumps(packet).encode())
        rows = client.list_models()
        request = client._opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://opencode.ai/inference/go/v1/models")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["efforts"], ["minimal", "low", "medium", "high", "xhigh", "max"])
        self.assertNotIn("none", rows[0]["efforts"])

    def test_chat_returns_usage_for_this_call(self):
        client = self.client(effort="low")
        packet = {"choices": [{"message": {"role": "assistant", "content": "test"},
                               "finish_reason": "stop"}],
                  "usage": {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}}
        client._request = lambda path, body: BytesIO(json.dumps(packet).encode())
        first = client.chat([], 10000)
        second = client.chat([], 10000)
        self.assertEqual(first["usage"],
                         {"input": 5, "output": 7, "cached_input": 0, "total_tokens": 12})
        self.assertEqual(first["usage"], second["usage"])
        self.assertEqual(client.total_tokens, 24)

    def test_thinking_budget_floor_applies_to_every_provider_kind(self):
        # 落子只给小预算时, 推理强度开启的各家都应抬到下限, 不再只有 DeepSeek 受益。
        from llmboard.ai import THINKING_MIN_TOKENS
        for kind, kw in (("opencode-go", {}),
                         ("openai", {"base_url": "https://example.com/v1"}),
                         ("deepseek", {})):
            client = ModelClient(kind, key="test-key", model="m",
                                 effort="high", **kw)
            payload = client._payload([{"role": "user", "content": "x"}], 96)
            self.assertGreaterEqual(payload["max_tokens"], THINKING_MIN_TOKENS, kind)
            self.assertEqual(payload["reasoning_effort"], "high", kind)
        quiet = ModelClient("openai", key="test-key", model="m",
                            base_url="https://example.com/v1")
        payload = quiet._payload([{"role": "user", "content": "x"}], 96)
        self.assertEqual(payload["max_tokens"], 96)
        self.assertNotIn("reasoning_effort", payload)

    def test_generic_gateway_learns_efforts_context_and_output(self):
        client = ModelClient("openai", key="test-key", model="m",
                             base_url="https://example.com/v1")
        packet = {"data": [
            {"id": "reasoning-model", "name": "R", "type": "chat",
             "capabilities": {"reasoning": {"supported": True, "effort": ["low", "high"]}},
             "limit": {"context": 128000, "output": 8192}},
            {"id": "plain-model", "type": "chat"},
        ]}
        client._opener = Mock()
        client._opener.open.return_value = BytesIO(json.dumps(packet).encode())
        rows = client.list_models()
        self.assertEqual(rows[0]["efforts"], ["low", "high"])
        self.assertEqual(rows[0]["context"], 128000)
        self.assertEqual(rows[0]["output"], 8192)
        self.assertEqual(rows[1]["efforts"], ["none"])
        # 学到的强度能直接建客户端 (不再被 kind 的默认 none 列表挡掉)。
        learned = ModelClient("openai", key="test-key", model="reasoning-model",
                              base_url="https://example.com/v1", effort="high")
        self.assertEqual(learned.effort, "high")

    def test_deepseek_catalog_includes_models_outside_the_builtin_list(self):
        client = ModelClient("deepseek", key="test-key", model="deepseek-flash")
        packet = {"data": [
            {"id": "deepseek-new-model", "type": "chat",
             "effort": {"supported_levels": ["high", "max"]}},
            {"id": "deepseek-flash", "type": "chat"},
        ]}
        client._opener = Mock()
        client._opener.open.return_value = BytesIO(json.dumps(packet).encode())
        rows = client.list_models()
        self.assertEqual([row["id"] for row in rows], ["deepseek-new-model", "deepseek-flash"])
        self.assertEqual(rows[0]["efforts"], ["none", "high", "max"])
        self.assertEqual(rows[1]["efforts"], ["none", "low", "high", "max"])

    def test_chat_parses_cached_tokens_from_usage_details(self):
        client = self.client(effort="low")
        packet = {"choices": [{"message": {"role": "assistant", "content": "test"},
                                "finish_reason": "stop"}],
                  "usage": {"prompt_tokens": 100, "completion_tokens": 7,
                            "total_tokens": 107,
                            "prompt_tokens_details": {"cached_tokens": 80}}}
        client._request = lambda path, body: BytesIO(json.dumps(packet).encode())
        result = client.chat([], 10000)
        self.assertEqual(result["usage"]["cached_input"], 80)
        self.assertEqual(result["usage"]["input"], 100)


if __name__ == "__main__":
    unittest.main()
