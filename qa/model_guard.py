"""真实模型调用的发送前拦截。

默认只允许项目 OpenCode Go 推理地址、`deepseek-v4.1-flash` 与 `effort=max`；
验收脚本可显式传入其他官方提供商（例如 DeepSeek 官方 `deepseek-flash`），
但必须同样核对提供商类型、地址、model 与思考强度，不匹配立即阻断。
"""

from __future__ import annotations

from llmboard.game import GameError

EXPECTED_PROVIDER_KIND = "opencode-go"
EXPECTED_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
EXPECTED_MODEL = "deepseek-v4.1-flash"
EXPECTED_EFFORT = "max"


class ModelPolicyError(GameError):
    """请求即将发给非验收模型时抛出。"""


def enforce_model_policy(client, payload, provider_kind=EXPECTED_PROVIDER_KIND,
                         base_url=EXPECTED_BASE_URL, model=EXPECTED_MODEL,
                         effort=EXPECTED_EFFORT):
    """核对客户端与请求体; 通过返回 True, 否则抛 ModelPolicyError。"""
    payload = payload or {}
    kind = str(getattr(client, "kind", "") or "")
    actual_base = str(getattr(client, "base_url", "") or "").rstrip("/")
    if kind != provider_kind:
        raise ModelPolicyError(f"提供商类型必须是 {provider_kind}, 实际 {kind or '(空)'}")
    if actual_base != str(base_url or "").rstrip("/"):
        raise ModelPolicyError(
            f"目标地址必须是 {base_url}, 实际 {actual_base or '(空)'}")
    actual_model = str(payload.get("model") or "")
    if actual_model != model:
        raise ModelPolicyError(f"请求 model 必须是 {model}, 实际 {actual_model or '(空)'}")
    chat_effort = payload.get("reasoning_effort")
    responses = payload.get("reasoning")
    responses_effort = responses.get("effort") if isinstance(responses, dict) else None
    if chat_effort is not None and str(chat_effort) != effort:
        raise ModelPolicyError(
            f"reasoning_effort 必须是 {effort}, 实际 {chat_effort!r}")
    if responses_effort is not None and str(responses_effort) != effort:
        raise ModelPolicyError(
            f"reasoning.effort 必须是 {effort}, 实际 {responses_effort!r}")
    if chat_effort is None and responses_effort is None:
        raise ModelPolicyError("请求体没有携带思考强度 (reasoning_effort/reasoning.effort)")
    return True


def guard_client(client, **policy):
    """包一层 `_request`: 发送前统一拦截, 返回原客户端便于链式使用。"""
    original = client._request

    def guarded(path, payload):
        enforce_model_policy(client, payload, **policy)
        return original(path, payload)

    client._request = guarded
    return client
