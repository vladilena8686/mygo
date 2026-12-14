"""Bounded Go contexts and provider model adapters (DeepSeek / OpenCode Go / OpenAI-compatible)."""

import json
import os
import re
import time
from contextlib import contextmanager
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from .game import GameError, parse_coord, vertex_to_human
from .conversation import board_from_state, legal_points, move_prompt
from .observation import liberties, observe
from .util import local_path


MODEL = "deepseek-flash"
MODEL_OPTIONS = [
    {"id": MODEL, "name": "DeepSeek Flash", "efforts": ["none", "low", "high", "max"]},
    {"id": "deepseek-v4-pro", "name": "DeepSeek V4 Pro", "efforts": ["none", "low", "high", "max"]},
]
PROVIDER_KINDS = {
    "deepseek": {"label": "DeepSeek 官方", "base_url": "https://api.deepseek.com",
                 "efforts": ["none", "low", "high", "max"], "catalog": MODEL_OPTIONS},
    "opencode-go": {"label": "OpenCode Go", "base_url": "https://opencode.ai/inference/go/openai/v1",
                    "efforts": ["none", "minimal", "low", "medium", "high", "xhigh", "max"], "catalog": []},
    "openai": {"label": "OpenAI 兼容", "base_url": "", "efforts": ["none"], "catalog": []},
}
# 思考强度从低到高 ("none"=关闭思考排最低)。各家返回的 efforts 顺序不保证,
# 取默认/最高强度必须按此序比较, 不能取列表最后一位。
EFFORT_ORDER = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
# 开启推理时各家都先花推理 token 再吐正文: 调用方给的 max_tokens 若太小, 推理会
# 吃光额度导致正文截断 (落子旧值 96 就是这样全灭的)。DeepSeek 旧逻辑只抬了它
# 自己一家, 这里把思考预算下限统一到所有提供商: 思考开启时至少给这么多输出。
# 下限直接放到 32768: max 强度的长推理实测可达数万字符, 首问就给足额度,
# 不靠失败后重试加预算 (重试只留给选错着点这类内容错误)。
THINKING_MIN_TOKENS = 32_768
# 一手落子正文 (move + memory) 的预算下限: 不开思考的模型也要装得下这段 JSON。
TURN_MAX_TOKENS = 2048
# 瞬态故障重试次数: 首次失败后最多再试 5 次 (连首试共 6 次), 指数退避
# 1s → 16s (Retry-After 更大时取它, 一律封顶 60s)。只覆盖「打开请求」这一步:
# 网关 504/限流/连接中断都发生在响应回来之前, 原样重发同一份请求体即可,
# 前缀缓存与检查点都不受影响; 已开始的流式响应中途断开不在此列 (正文读到
# 一半重发只会重复收到已发过的推理增量)。不可重试的 4xx (参数/鉴权/上下文
# 超限等) 照旧一次抛出, 不白跑五次。
MAX_RETRIES = 5
RETRYABLE_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
RETRY_BASE_DELAY_SECONDS = 1.0
RETRY_MAX_DELAY_SECONDS = 60.0


def highest_effort(efforts):
    """一组可选强度里最高的那个; 全未知时取最后一个, 空时为 "none"。"""
    known = [value for value in (efforts or []) if value in EFFORT_ORDER]
    if known:
        return max(known, key=EFFORT_ORDER.index)
    values = list(efforts or [])
    return values[-1] if values else "none"
BOARD_GUIDE = (
    "盘面 X 是黑、O 是白、. 是空点。列从左向右且跳过 I，行号从上往下递减。"
    "b 是黑，w 是白。请用 D4 这样的棋盘坐标。"
)


class ModelOutputError(GameError):
    """The provider answered, but the requested JSON could not be used."""


class MoveFormatError(GameError):
    """The answer does not contain a single coordinate or pass."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _error_detail(exc, limit=400):
    """HTTP 错误响应里的可读原因 (读取后调用方负责关闭响应)。

    各家格式不一, 依次尝试 error.message / message / detail, 取不到就退回正文片段。
    只截前若干字符: 要的是“为什么被拒”, 不是整份调试转储。
    """
    try:
        raw = exc.read() or b""
    except Exception:                            # noqa: BLE001 - 读不到就算了
        return ""
    text = raw.decode("utf-8", "ignore").strip()
    if not text:
        return ""
    try:
        packet = json.loads(text)
    except ValueError:
        return text[:limit]
    error = packet.get("error") if isinstance(packet, dict) else None
    if isinstance(error, dict):
        message = error.get("message") or error.get("code") or ""
    else:
        message = error if isinstance(error, str) else ""
    if not message and isinstance(packet, dict):
        message = packet.get("message") or packet.get("detail") or ""
    if isinstance(message, (dict, list)):
        message = json.dumps(message, ensure_ascii=False)
    return str(message)[:limit] or text[:limit]


def _reasoning_text(*values):
    """从各家流式/非流式响应里提取可读推理文本。

    DeepSeek 用 reasoning_content, OpenAI 系用 delta.reasoning, 经网关的模型
    (如 Muse) 用 reasoning_details 列表: reasoning.text 给增量文本,
    reasoning.summary 给摘要文本, reasoning.encrypted 是加密项 (无明文, 跳过)。
    """
    parts = []
    encrypted = False
    for value in values:
        if isinstance(value, str) and value:
            parts.append(value)
        elif isinstance(value, list):
            for entry in value:
                if not isinstance(entry, dict):
                    continue
                if entry.get("type") == "reasoning.encrypted":
                    encrypted = True
                    continue
                text = entry.get("text") or ""
                if entry.get("type") == "reasoning.summary":
                    text = "".join(part.get("text", "") for part in entry.get("summary") or []
                                   if isinstance(part, dict)) or text
                if isinstance(text, str) and text:
                    parts.append(text)
    return "".join(parts), encrypted


def _retry_delay(attempt, exc=None):
    """第 attempt 次重试 (从 0 起) 前的等待秒数: 指数退避, Retry-After 更大时取它, 一律封顶。"""
    delay = min(RETRY_BASE_DELAY_SECONDS * (2 ** attempt), RETRY_MAX_DELAY_SECONDS)
    retry_after = _retry_after_seconds(exc)
    if retry_after is not None:
        delay = max(delay, min(retry_after, RETRY_MAX_DELAY_SECONDS))
    return delay


def _retry_after_seconds(exc):
    """从 HTTPError 头里读 Retry-After (秒数形式); HTTP-date 形式不解析, 走退避。"""
    headers = getattr(exc, "headers", None) or getattr(exc, "hdrs", None)
    if headers is None:
        return None
    try:
        value = headers.get("Retry-After")
    except AttributeError:
        return None
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


class ModelClient:
    """OpenAI-compatible chat client, shaped per provider kind."""

    def __init__(self, kind, *, key, model, effort="none", base_url=None, label=None,
                 timeout=45, session_id=None, thinking_min_tokens=None,
                 max_retries=MAX_RETRIES):
        spec = PROVIDER_KINDS.get(kind)
        if spec is None:
            raise GameError("不支持的模型提供商类型")
        # 强度词表只认 EFFORT_ORDER; 某个模型具体支持哪些强度由目录层按模型校验
        # (_config), 不能按提供商类型一刀切——否则通用网关从模型列表学到的
        # 强度会被 kind 的默认列表挡掉, 只能永远 none。
        if effort not in EFFORT_ORDER:
            raise GameError("思考强度无效")
        base = (base_url or spec["base_url"]).strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise GameError("请填写以 http:// 或 https:// 开头的接口地址")
        if not isinstance(model, str):
            raise GameError("请选择模型")
        key = key.strip() if isinstance(key, str) else ""
        if not key or not key.isascii() or not key.isprintable() or " " in key:
            raise GameError("请提供单行有效的 API key")
        self.kind = kind
        # 思考下限可由设置页覆盖 (Studio._client 传入); 缺省仍用模块常量。
        try:
            override = int(thinking_min_tokens) if thinking_min_tokens is not None else 0
        except (TypeError, ValueError):
            override = 0
        self.thinking_min_tokens = override if override > 0 else THINKING_MIN_TOKENS
        try:
            retries = int(max_retries)
        except (TypeError, ValueError):
            retries = MAX_RETRIES
        self.max_retries = max(0, retries)
        self.label = label or spec["label"]
        self.timeout = max(5, int(timeout or 45))
        self.base_url = base
        self.model = model
        self.effort = effort
        self.session_id = session_id or uuid4().hex
        self._key = key
        self._opener = build_opener(_NoRedirect())
        self.calls = 0
        self.total_tokens = 0
        self.on_retry = None    # 可选回调: 每次重试前收到 {attempt, reason, delay_seconds}

    def _headers(self):
        headers = {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"}
        if self.kind == "opencode-go":
            headers["User-Agent"] = "GoStudio/1.0"
            headers["x-opencode-session"] = self.session_id
        return headers

    @contextmanager
    def _request(self, path, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        response = self._open_with_retries(
            lambda: Request(self.base_url + path, data=data, headers=self._headers()))
        try:
            yield response
        finally:
            response.close()

    def _open_with_retries(self, make_request):
        """打开一次请求: 瞬态故障按指数退避重试最多 max_retries 次。

        每次尝试都新建 Request (opener 会往请求对象上加头, 复用同一对象
        重发可能带上上一尝试的残留状态), 且每次尝试都计入 self.calls。
        不可重试的 HTTP 状态与耗尽后的错误照旧抛 GameError、文案不变,
        只在真正重试过之后注明已重试次数。
        """
        attempt = 0
        while True:
            self.calls += 1
            try:
                return self._opener.open(make_request(), timeout=self.timeout)
            except HTTPError as exc:
                detail = _error_detail(exc)
                exc.close()
                if exc.code not in RETRYABLE_HTTP_STATUSES or attempt >= self.max_retries:
                    suffix = f"（已重试 {attempt} 次）" if attempt else ""
                    # 带上服务端返回的原因: 只说“HTTP 400”用户无从修配置, 也没法判断能不能重试。
                    reason_text = f": {detail}" if detail else ""
                    raise GameError(f"{self.label} 接口返回 HTTP {exc.code}{suffix}{reason_text}") from exc
                delay = _retry_delay(attempt, exc)
                reason = f"http_{exc.code}"
            except (URLError, OSError) as exc:
                if attempt >= self.max_retries:
                    suffix = f"（已重试 {attempt} 次）" if attempt else ""
                    raise GameError(f"无法连接 {self.label} 接口或请求超时{suffix}") from exc
                delay = _retry_delay(attempt, None)
                reason = "connection"
            attempt += 1
            if self.on_retry is not None:
                try:
                    self.on_retry({"attempt": attempt, "reason": reason,
                                   "delay_seconds": delay})
                except Exception:                # noqa: BLE001 - 回调失败不影响重试
                    pass
            time.sleep(delay)

    def _budget(self, max_tokens):
        """本次请求的输出预算: 思考开启时抬到下限, 不让推理吃光正文额度。

        所有提供商一致 (DeepSeek/OpenCode Go/通用 OpenAI 兼容), 不再只照顾一家。
        """
        budget = int(max_tokens or 0)
        if self.effort != "none":
            budget = max(budget, getattr(self, "thinking_min_tokens", THINKING_MIN_TOKENS))
        return max(budget, 1)

    def _payload(self, messages, max_tokens, stream=False):
        payload = {"model": self.model, "messages": messages,
                   "max_tokens": self._budget(max_tokens)}
        if self.kind == "deepseek":
            payload["response_format"] = {"type": "json_object"}
            payload["thinking"] = {"type": "disabled" if self.effort == "none" else "enabled"}
            if self.effort != "none":
                payload["reasoning_effort"] = self.effort
        elif self.effort != "none":
            # OpenCode Go 与通用 OpenAI 兼容网关同走 reasoning_effort;
            # 通用类里没声明推理的模型目录层只会给 none, 不会走到这里。
            payload["reasoning_effort"] = self.effort
        if stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        return payload

    @staticmethod
    def _object(text):
        try:
            obj = json.loads(text)
        except (TypeError, ValueError):
            start, end = (text or "").find("{"), (text or "").rfind("}")
            if start < 0 or end <= start:
                raise ValueError("no JSON object") from None
            obj = json.loads(text[start:end + 1])
        if not isinstance(obj, dict):
            raise ValueError("not a JSON object")
        return obj

    def ask(self, messages, max_tokens):
        try:
            with self._request("/chat/completions", self._payload(messages, max_tokens)) as response:
                packet = json.load(response)
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise ModelOutputError(f"{self.label} 接口响应不是有效 JSON") from exc
        try:
            self.total_tokens += (packet.get("usage") or {}).get("total_tokens") or 0
            choice = packet["choices"][0]
            obj = self._object(choice["message"]["content"])
            if choice.get("finish_reason") != "stop":
                raise ValueError("incomplete JSON object")
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise ModelOutputError(f"{self.label} 未返回完整的 JSON 对象") from exc
        return obj

    def chat(self, messages, max_tokens, tools=None, tool_choice="auto", plain=False):
        """一次非流式对话, 允许模型请求调用工具。返回 {"message", "finish_reason"}。"""
        payload = self._payload(messages, max_tokens)
        if plain:
            # 摘要这类纯文本输出不能带 json_object, 否则模型会被迫返回 JSON。
            payload.pop("response_format", None)
        if tools:
            # 工具调用与 json_object 输出格式互斥, 交给模型自己决定何时收尾。
            payload.pop("response_format", None)
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice
        try:
            with self._request("/chat/completions", payload) as response:
                packet = json.load(response)
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise ModelOutputError(f"{self.label} 接口响应不是有效 JSON") from exc
        try:
            self.total_tokens += (packet.get("usage") or {}).get("total_tokens") or 0
            choice = packet["choices"][0]
            message = choice["message"]
            if not isinstance(message, dict):
                raise ValueError("no assistant message")
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise ModelOutputError(f"{self.label} 未返回可用的回复") from exc
        usage = packet.get("usage") or {}
        return {"message": message, "finish_reason": choice.get("finish_reason"),
                "usage": {"input": usage.get("prompt_tokens") or 0,
                          "output": usage.get("completion_tokens") or 0,
                          "cached_input": _cached_tokens(usage),
                          "total_tokens": usage.get("total_tokens") or 0}}

    def ask_turn(self, messages, max_tokens, on_reasoning=None):
        """一次落子请求, 返回原始回复以便写入会话历史。

        返回 {"answer", "content", "reasoning", "error"}; answer 是解析后的 JSON 对象,
        content/reasoning 是模型原样文本, 用于历史回放。
        """
        if on_reasoning is None:
            return self._ask_plain(messages, max_tokens)
        if self.kind == "opencode-go":
            # 该网关的 chat 流只回加密推理项; 可读推理摘要走 Responses 接口 (与官方客户端一致)。
            return self._ask_responses_stream(messages, max_tokens, on_reasoning)
        return self._ask_stream(messages, max_tokens, on_reasoning)

    def _ask_plain(self, messages, max_tokens):
        try:
            with self._request("/chat/completions", self._payload(messages, max_tokens)) as response:
                packet = json.load(response)
        except (json.JSONDecodeError, UnicodeError):
            return {"answer": None, "content": "", "reasoning": "",
                    "error": f"{self.label} 接口响应不是有效 JSON"}
        try:
            self.total_tokens += (packet.get("usage") or {}).get("total_tokens") or 0
            choice = packet["choices"][0]
            message = choice["message"]
            content = message.get("content") or ""
            reasoning, _encrypted = _reasoning_text(
                message.get("reasoning_content"), message.get("reasoning"),
                message.get("reasoning_details"))
            finish = choice.get("finish_reason")
        except (AttributeError, IndexError, KeyError, TypeError) as exc:
            return {"answer": None, "content": "", "reasoning": "",
                    "error": f"{self.label} 未返回可用的回复"}
        if finish == "length":
            return {"answer": None, "content": content, "reasoning": reasoning,
                    "error": f"{self.label} 达到输出上限，未完成作答"}
        try:
            answer = self._object(content)
        except ValueError:
            return {"answer": None, "content": content, "reasoning": reasoning,
                    "error": f"{self.label} 未返回完整的 JSON 答案"}
        return {"answer": answer, "content": content, "reasoning": reasoning, "error": None}

    def _ask_stream(self, messages, max_tokens, on_reasoning):
        payload = self._payload(messages, max_tokens, stream=True)
        if self.kind == "deepseek":
            payload["thinking"] = {"type": "enabled"}
            # 流式推理被要求打开时, 未选强度就用该模型支持的最高强度。
            payload["reasoning_effort"] = self.effort if self.effort != "none" else \
                highest_effort([v for v in PROVIDER_KINDS[self.kind]["efforts"] if v != "none"])
        content = []
        reasoning = []
        saw_encrypted = False
        finish = None
        try:
            with self._request("/chat/completions", payload) as response:
                for line in response:
                    if not line.startswith(b"data:"):
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        break
                    packet = json.loads(data)
                    self.total_tokens += (packet.get("usage") or {}).get("total_tokens") or 0
                    choices = packet.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0]
                    delta = choice.get("delta") or {}
                    thought, encrypted = _reasoning_text(
                        delta.get("reasoning_content"), delta.get("reasoning"),
                        delta.get("reasoning_details"))
                    saw_encrypted = saw_encrypted or encrypted
                    if thought:
                        reasoning.append(thought)
                        on_reasoning(thought)
                    answer = delta.get("content")
                    if isinstance(answer, str):
                        content.append(answer)
                    finish = choice.get("finish_reason") or finish
        except (json.JSONDecodeError, UnicodeError):
            return {"answer": None, "content": "".join(content), "reasoning": "".join(reasoning),
                    "error": f"{self.label} 推理流包含无法解析的响应"}
        if not reasoning:
            # 明示原因而不是让界面一直停在等待: 加密推理原文不可见, 或该模型压根不回推理。
            if saw_encrypted:
                on_reasoning("（该模型仅返回加密推理项，推理原文不可见）")
            elif content:
                on_reasoning("（未返回推理过程）")
        if finish == "length":
            return {"answer": None, "content": "".join(content), "reasoning": "".join(reasoning),
                    "error": f"{self.label} 达到输出上限，未完成作答"}
        try:
            answer = self._object("".join(content))
            # 有的网关收尾包不带 finish_reason (None): 正文已能解析成完整
            # JSON 对象就认, 只因缺标记判死会白白浪费一手。
            if finish not in (None, "stop"):
                raise ValueError("incomplete JSON object")
        except ValueError:
            return {"answer": None, "content": "".join(content), "reasoning": "".join(reasoning),
                    "error": f"{self.label} 未返回完整的 JSON 答案"}
        return {"answer": answer, "content": "".join(content),
                "reasoning": "".join(reasoning), "error": None}

    def _ask_responses_stream(self, messages, max_tokens, on_reasoning):
        """opencode-go 模型经 Responses 接口取可读推理摘要 (与官方客户端思考面板一致)。

        chat 流对 Muse 只回 reasoning.encrypted 加密项; Responses 在 summary=auto 时
        逐块回 response.reasoning_summary_text.delta (DeepSeek 系还会回 reasoning_text)。
        报文形态不合 (带工具调用历史等) 或接口不可用时回退 chat 流。
        """
        converted = []
        for message in messages:
            if not isinstance(message, dict) or "role" not in message:
                return self._ask_stream(messages, max_tokens, on_reasoning)
            content = message.get("content")
            if isinstance(content, str):
                converted.append({"role": message["role"], "content": content})
            elif isinstance(content, list) and all(
                    isinstance(part, dict) and part.get("type") == "text"
                    and isinstance(part.get("text"), str) for part in content):
                converted.append({"role": message["role"],
                                  "content": "".join(part["text"] for part in content)})
            else:
                return self._ask_stream(messages, max_tokens, on_reasoning)
        payload = {"model": self.model, "input": converted, "stream": True,
                   "max_output_tokens": self._budget(max_tokens)}
        if self.effort != "none":
            payload["reasoning"] = {"effort": self.effort, "summary": "auto"}
        content = []
        reasoning = []
        # 某些网关仅在 done 事件回传可读摘要。整段和增量是同一份内容，
        # 用作兜底，不能把 text.done、part.done、item.done 重复拼进历史。
        done_parts = {}
        done_items = []
        status = None
        final = None
        try:
            with self._request("/responses", payload) as response:
                for line in response:
                    if not line.startswith(b"data:"):
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        break
                    packet = json.loads(data)
                    etype = packet.get("type") or ""
                    if etype in ("response.reasoning_summary_text.delta",
                                 "response.reasoning_text.delta"):
                        delta = packet.get("delta")
                        if isinstance(delta, str) and delta:
                            reasoning.append(delta)
                            on_reasoning(delta)
                    elif etype in ("response.reasoning_summary_text.done",
                                   "response.reasoning_summary_part.done",
                                   "response.reasoning_text.done"):
                        text = packet.get("text") or (packet.get("part") or {}).get("text")
                        if isinstance(text, str) and text.strip():
                            key = (packet.get("output_index", packet.get("item_id", 0)),
                                   packet.get("summary_index", packet.get("content_index", 0)))
                            done_parts[key] = text
                    elif etype == "response.output_item.done":
                        item = packet.get("item") or {}
                        if item.get("type") == "reasoning":
                            done_items.append(item)
                    elif etype == "response.output_text.delta":
                        delta = packet.get("delta")
                        if isinstance(delta, str):
                            content.append(delta)
                    elif etype in ("response.completed", "response.incomplete"):
                        final = packet.get("response") or {}
                        status = final.get("status") or status
                    elif etype in ("response.failed", "error"):
                        detail = (packet.get("response") or {}).get("error") or packet.get("error") or {}
                        return {"answer": None, "content": "".join(content),
                                "reasoning": "".join(reasoning),
                                "error": f"{self.label} 接口返回错误: "
                                         f"{(detail or {}).get('message') or 'unknown'}"}
        except GameError:
            return self._ask_stream(messages, max_tokens, on_reasoning)
        except (json.JSONDecodeError, UnicodeError):
            return {"answer": None, "content": "".join(content), "reasoning": "".join(reasoning),
                    "error": f"{self.label} 推理流包含无法解析的响应"}
        if final:
            self.total_tokens += (final.get("usage") or {}).get("total_tokens") or 0
            if not content:
                for item in final.get("output") or []:
                    if item.get("type") != "message":
                        continue
                    for part in item.get("content") or []:
                        if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                            content.append(part["text"])
        if not "".join(reasoning).strip():
            reasoning.clear()
            for items in ((final or {}).get("output") or [], done_items):
                for item in items:
                    if item.get("type") == "reasoning":
                        text, _ = _reasoning_text(item.get("summary") or item.get("content"))
                        if text.strip():
                            reasoning.append(text)
                if reasoning:
                    break
            if not reasoning:
                reasoning.extend(done_parts.values())
            for text in reasoning:
                on_reasoning(text)
        if not reasoning and (content or status == "incomplete"):
            on_reasoning("（未返回推理过程）")
        # 状态口径以正文为准: completed 是正常收尾; 网关没发收尾事件时
        # status 为 None, 只要正文已是闭合的 JSON 对象就采信。
        # incomplete 且正文解析不出来才是真截断 (上面输出上限那类)。
        try:
            answer = self._object("".join(content))
        except ValueError:
            error = (f"{self.label} 达到输出上限，未完成作答" if status == "incomplete"
                     else f"{self.label} 未返回完整的 JSON 答案")
            return {"answer": None, "content": "".join(content),
                    "reasoning": "".join(reasoning), "error": error}
        if status == "failed":
            return {"answer": None, "content": "".join(content),
                    "reasoning": "".join(reasoning),
                    "error": f"{self.label} 未返回完整的 JSON 答案"}
        return {"answer": answer, "content": "".join(content),
                "reasoning": "".join(reasoning), "error": None}

    def ask_with_reasoning(self, messages, max_tokens, on_reasoning):
        result = self.ask_turn(messages, max_tokens, on_reasoning)
        return result["answer"], result["reasoning"], result["error"]

    def list_models(self):
        base = self.base_url
        if self.kind == "opencode-go" and base.endswith("/openai/v1"):
            base = base[:-len("/openai/v1")] + "/v1"
        request = Request(base + "/models", headers=self._headers())
        try:
            with self._opener.open(request, timeout=15) as response:
                packet = json.load(response)
            available = []
            for entry in packet["data"][:400]:
                mid = entry["id"]
                if not isinstance(mid, str) or not mid:
                    continue
                if entry.get("type", "chat") != "chat":
                    continue
                capabilities = entry.get("capabilities") or {}
                reasoning = capabilities.get("reasoning") or {}
                limit = entry.get("limit") if isinstance(entry.get("limit"), dict) else {}
                if self.kind == "deepseek":
                    # 官方目录之外的新模型也要能被选到 (旧逻辑按写死的两款过滤会漏)。
                    levels = [value for value in
                              (entry.get("effort", {}) or {}).get("supported_levels", [])
                              if value in EFFORT_ORDER]
                    item = {"id": mid, "name": entry.get("name", mid), "efforts": [
                        "none", *(levels or ["low", "high", "max"])]}
                elif self.kind == "opencode-go":
                    efforts = [value for value in reasoning.get("effort", [])
                               if value in PROVIDER_KINDS["opencode-go"]["efforts"]]
                    item = {"id": mid, "name": entry.get("name") or mid,
                            "efforts": efforts or ["none"]}
                else:
                    # 通用 OpenAI 兼容网关: 能从元数据学到推理强度就学 (capabilities
                    # 或 effort.supported_levels 两种写法都认), 学不到才回退 none。
                    declared = reasoning.get("effort") or reasoning.get("supported_levels") \
                        or (entry.get("effort") or {}).get("supported_levels") or []
                    efforts = [value for value in declared if value in EFFORT_ORDER]
                    item = {"id": mid, "name": entry.get("name") or mid,
                            "efforts": efforts or ["none"]}
                # 上下文/输出上限: 官方 harness 按模型 limit 触发压缩与预算裁剪,
                # 元数据里有就采下来 (各家写法不同, 统一认这几种), 没有则上层回退默认。
                context = entry.get("context_length") or limit.get("context") \
                    or capabilities.get("context_length")
                if isinstance(context, int) and context > 0:
                    item["context"] = context
                output = limit.get("output") or entry.get("max_output_tokens")
                if isinstance(output, int) and output > 0:
                    item["output"] = output
                available.append(item)
            if not available:
                raise ValueError("no usable models")
            return available
        except (HTTPError, URLError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            raise GameError(f"无法获取 {self.label} 模型列表，请检查连接与 key") from exc

    def usage(self):
        return {"api_calls": self.calls, "reported_total_tokens": self.total_tokens}


def _cached_tokens(usage):
    """从不同提供商的 usage 里提取缓存命中的输入 token 数 (各家字段名不同)。

    DeepSeek: prompt_cache_hit_tokens; OpenAI/OpenCode Go 兼容: prompt_tokens_details.cached_tokens;
    Anthropic 风格: cache_read_input_tokens。取不到记 0, 不臆造命中率。
    """
    usage = usage or {}
    for key in ("prompt_cache_hit_tokens", "cache_read_input_tokens", "cached_tokens"):
        value = usage.get(key)
        if isinstance(value, (int, float)) and value:
            return int(value)
    details = usage.get("prompt_tokens_details") or {}
    value = details.get("cached_tokens") if isinstance(details, dict) else None
    return int(value) if isinstance(value, (int, float)) else 0


class DeepSeek(ModelClient):
    def __init__(self, key_file=None, *, key=None, model=MODEL, effort="none"):
        # 目录里没有的新模型同样放行 (与网页端模型列表一致), 只要求模型名非空。
        if not isinstance(model, str) or not model.strip():
            raise GameError("请选择可用模型和思考强度")
        if key is None:
            key = read_key_file(key_file) if key_file else environment_key()
        key = key.strip() if isinstance(key, str) else ""
        if not key or not key.isascii() or not key.isprintable() or " " in key:
            raise GameError("请通过 --key-file、DEEPSEEK_API_KEY_FILE 或 DEEPSEEK_API_KEY 提供单行 API key")
        super().__init__("deepseek", key=key, model=model, effort=effort, label="DeepSeek")


def read_key_file(path):
    try:
        return local_path(path).read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError) as exc:
        raise GameError("无法读取 DeepSeek API key 文件") from exc


def environment_key():
    """The DeepSeek official key configured for the service process."""
    key_file = os.environ.get("DEEPSEEK_API_KEY_FILE")
    if key_file:
        try:
            return read_key_file(key_file)
        except GameError:
            return ""
    return (os.environ.get("DEEPSEEK_API_KEY") or "").strip()


def opencode_go_key():
    """The OpenCode Go key configured for the service process (file takes precedence)."""
    key_file = os.environ.get("OPENCODE_GO_API_KEY_FILE")
    if key_file:
        try:
            return read_key_file(key_file)
        except GameError:
            return ""
    return (os.environ.get("OPENCODE_GO_API_KEY") or "").strip()


def messages(instructions, data):
    return [{"role": "system", "content": instructions},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False, separators=(",", ":"))}]


def position_context(state):
    packet = observe(state)
    context = {key: packet[key] for key in ("size", "turn", "rules", "board", "move_number",
                                           "captures", "ko", "game_over", "result")}
    context["recent_moves"] = [{key: move[key] for key in ("n", "color", "coord")}
                               for move in state.get("path", [])[-12:]]
    context["groups_in_atari"] = [group for group in liberties(state)["groups"] if group["in_atari"]][:16]
    return context


def normalize_move(value, size):
    if not isinstance(value, str):
        raise MoveFormatError("没有收到单个坐标或 pass")
    move = value.strip().upper()
    if move == "PASS":
        return "pass"
    if not re.fullmatch(r"[A-Z][1-9][0-9]?", move):
        raise MoveFormatError("坐标格式应为 D4 或 pass")
    return vertex_to_human(parse_coord(move, size), size)


def play_turn(api, client, color, token, state, on_reasoning=None, conversation=None,
              turn_max_tokens=None):
    """Submit one verified turn, with at most one correction on the same version.

    给了 conversation 时走「一局一方的会话历史」: 每回合发完整盘面, 历史里保留
    此前的落子与推理; 没给时仍是单轮 JSON 上下文 (CLI 与老调用方)。
    """
    if state["turn"] != color or not state["can_play"]:
        raise GameError("当前轮次或对局状态不允许该棋手落子")
    if state["game"]["kind"] == "katago" and state["game"]["human_color"] != color:
        raise GameError("请选择人机对局中由外部棋手使用的颜色")
    version = state["version"]
    failures = []
    if conversation is None:
        context = position_context(state)
        prompt = (BOARD_GUIDE + "你是对局棋手，请按盘面给当前行棋方选一手。"
                  "JSON 格式为 {\"move\":\"D4\"}，允许 pass。")
        prompt_text = prompt
        legal_set = None
        build = lambda: messages(prompt, context)
    else:
        legal = legal_points(board_from_state(state), color)
        text = move_prompt(state, color, legal, conversation.memory)
        prompt_text = text
        # 提示词里那份 Legal moves 是权威清单: 落子校验直接对它比,
        # 别再只查占用/劫禁 (自杀手要到服务端才被拒, 白跑一轮)。
        legal_set = set(legal) | {"pass"}
        context = None
        build = lambda: conversation.prepare(prompt_text)

    def correction_prompt(reason):
        """第二次提问带上具体作废原因: 原样重发同一提示词只会让模型复读。"""
        return (f"{text}\n\nCorrection: your previous answer was rejected ({reason}). "
                "Answer again with exactly one JSON object and nothing else, "
                "choosing the move value copied exactly from Legal moves above. "
                "Keep the answer short.")

    def reject(reason, content, reasoning, used, memory=None):
        """记下一次无效提交: 会话模式写进历史并换上带纠正的提示词。"""
        failures.append(reason)
        if conversation is None:
            context["correction"] = reason
        else:
            conversation.accept(prompt_text, content, reasoning, used)
            conversation.update_memory(memory)
            return correction_prompt(reason)
        return prompt_text

    for attempt in range(2):
        spent = getattr(client, "total_tokens", 0)
        before = spent if isinstance(spent, int) else 0
        answer, content, reasoning = None, "", ""
        output_error = None
        # 预算不分首问/重试: 思考模型的下限已在 _budget 里抬到
        # THINKING_MIN_TOKENS, 两次同额; 重试只纠正内容错误。
        # turn_max_tokens 由设置页覆盖 (缺省仍是 TURN_MAX_TOKENS)。
        try:
            override = int(turn_max_tokens) if turn_max_tokens is not None else 0
        except (TypeError, ValueError):
            override = 0
        max_tokens = override if override > 0 else TURN_MAX_TOKENS
        try:
            if conversation is None and on_reasoning is None:
                answer = client.ask(build(), max_tokens)
            else:
                result = client.ask_turn(build(), max_tokens, on_reasoning)
                answer = result["answer"]
                content, reasoning = result["content"], result["reasoning"]
                if result["error"] and not isinstance(answer, dict):
                    # 原样保留正文/推理 (可能是截断的半截 JSON): 抹掉只剩
                    # 「没有坐标」这类假原因, 排查时什么都看不到。
                    output_error = result["error"]
        except ModelOutputError as exc:
            output_error = str(exc)
        spent = getattr(client, "total_tokens", 0)
        used = max(0, spent - before) if isinstance(spent, int) and isinstance(before, int) else 0
        if output_error and not isinstance(answer, dict):
            prompt_text = reject(output_error, content, reasoning, used)
        else:
            if not isinstance(answer, dict):
                answer = {}
            try:
                move = normalize_move(answer.get("move"), state["size"])
                point = parse_coord(move, state["size"])
                if point is not None:
                    if legal_set is not None:
                        if move not in legal_set:
                            raise GameError(f"{move} 不在当前合法着点中（已被占用、劫禁或禁着）")
                    else:
                        x, y = point
                        if state["board"][y][x] or move == state.get("ko"):
                            raise GameError(f"{move} 已被占用或为劫禁点")
            except GameError as exc:
                prompt_text = reject(str(exc), content, reasoning, used,
                                     answer.get("memory"))
            else:
                if conversation is not None:
                    conversation.accept(prompt_text, content, reasoning, used)
                    conversation.update_memory(answer.get("memory"))
                try:
                    return api.play(move, color=color, token=token, if_version=version)
                except HTTPError as exc:
                    if exc.code != 400:
                        raise
                    exc.close()
                    if conversation is None:
                        prompt_text = reject(f"{move} 被棋盘规则拒绝，请重新选点。",
                                             content, reasoning, used)
                    else:
                        # 上面已把本轮写进历史, 这里只换纠正提示词, 别重复记账。
                        failures.append(f"{move} 被棋盘规则拒绝，请重新选点。")
                        prompt_text = correction_prompt(failures[-1])
        if not attempt and api.observe()["version"] != version:
            raise GameError("盘面版本已变化，请重新决策")
    detail = "；".join(f"第{index + 1}次：{reason}" for index, reason in enumerate(failures))
    raise GameError(f"模型两次提交均无效，本轮未落子（{detail}）" if detail
                    else "模型两次提交均无效，本轮未落子")
