"""OpenAI 兼容的 Chat Completions 适配器（Phase 7 唯一真实适配器）。

## 为什么选它

项目里已经有"在线模型"的配置位（`online_model_*`），而绝大多数可自建/可切换的
服务都提供 OpenAI 兼容的 `/chat/completions`。只实现这一种协议，等于用最少的
代码覆盖"换供应商只需改 base_url"这个目标；同时不引入任何厂商 SDK。

**Ollama 不在这里**：`LLM_PROVIDER=ollama` 会得到一个明确的"本阶段未实现"，
而不是偷偷按 OpenAI 协议去打一个本地端口 —— 那会让"看起来能用"掩盖真实缺口。

## 安全边界

- `base_url` / `api_key` / `model` 全部来自服务端配置，**构造参数**注入，
  适配器不读环境变量，也没有任何"由调用方指定地址"的入口；
- 只允许 http/https，且拒绝带 userinfo 的 URL（`http://user:pass@host`）；
- **不跟随重定向**（`follow_redirects=False`）：3xx 一律按拒绝处理，
  Authorization 只发到配置里的那一个地址，一次都不会转发；
- `trust_env=False`：代理类环境变量不影响出站目标；
- 响应体上限在**读取过程中**生效（`iter_bytes` 累加），不是先读进内存再量；
- 401/403 的原始 body 不进入异常消息 —— 某些网关会在错误体里回显请求头。

## 超时（2026-10-30 修正）

`httpx2.Timeout` 的 connect / read / pool 全部由 `TimeBudget` 给出，因此"单次阻塞"
不会超过整体预算。但**单次读取超时不是整次调用的 deadline**：服务器只要在超时前
吐一点数据，计时器就重置，"慢滴"响应可以一直拖下去。

所以这里额外做两件事：

1. 发请求前先看预算，已经耗尽就不再发；
2. 读取循环在**每个块边界**检查 `budget.exhausted()`，超了立刻抛 `LlmTimeout`。
   异常在 `with client.stream(...)` 内部抛出，因此响应被关闭、连接归还/断开，
   client 的 `finally` 随后释放并发槽位 —— 不是"超时返回、后台继续读"。

实际保证（不夸大）：分块响应在块边界上截止；单次阻塞读取最坏多等一次
`min(read_s, 起始剩余预算)`。client 在拿到结果后还会复核一次预算，超过即按超时处理。
"""

from __future__ import annotations

import base64
import json
from typing import Any
from urllib.parse import urlparse

import httpx2

from app.llm.errors import (
    LlmAuthError,
    LlmEmptyOutput,
    LlmInvalidOutput,
    LlmRateLimited,
    LlmRejected,
    LlmTimeout,
    LlmTruncated,
    LlmUnavailable,
)
from app.llm.types import (
    Capability,
    ModelInfo,
    ProviderResponse,
    TextRequest,
    TimeBudget,
    TokenUsage,
    VisionRequest,
)

PROVIDER_NAME = "openai_compatible"

#: 失败消息里只允许出现这些元信息；供应商的原始 body 一律丢弃。
_TIMEOUT_MESSAGE = "model provider timed out"


def _validate_base_url(base_url: str) -> str:
    """校验并规范化 base_url。失败时抛 `ValueError`（配置错误，不是运行时错误）。"""
    value = (base_url or "").strip().rstrip("/")
    if not value:
        raise ValueError("在线模型缺少 base_url")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("在线模型 base_url 只允许 http/https")
    if parsed.username or parsed.password:
        # userinfo 会把凭据写进 URL，进而可能出现在日志/异常/DNS 查询里
        raise ValueError("在线模型 base_url 不允许携带用户名或密码")
    if not parsed.hostname:
        raise ValueError("在线模型 base_url 缺少主机名")
    return value


class OpenAiCompatibleProvider:
    __slots__ = (
        "_api_key",
        "_base_url",
        "_client",
        "_info",
        "_max_response_bytes",
        "_owns_client",
        "_thinking_disabled",
    )

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        max_response_bytes: int,
        vision: bool = False,
        thinking_disabled: bool = False,
        provider_label: str | None = None,
        billing: str = "none",
        client: httpx2.Client | None = None,
    ) -> None:
        self._base_url = _validate_base_url(base_url)
        if not api_key:
            raise ValueError("在线模型缺少 api_key")
        if not model:
            raise ValueError("在线模型缺少模型名")
        self._api_key = api_key
        self._max_response_bytes = max_response_bytes
        # DeepSeek 扩展：`{"thinking":{"type":"disabled"}}` 关闭思考模式。
        # **默认 False**：其它 OpenAI 兼容供应商不认识这个字段，多带一个键
        # 可能直接 400。只有调用方明确知道目标是 DeepSeek 时才置 True。
        self._thinking_disabled = thinking_disabled
        capabilities = {Capability.text, Capability.structured_output}
        if vision:
            # **只在运维显式声明时才加上 vision。** OpenAI 兼容协议只规定形状，
            # 不保证某个具体部署能看图；按模型名猜"应该能看图"是本末倒置。
            capabilities.add(Capability.vision)
        self._info = ModelInfo(
            provider=PROVIDER_NAME,
            model=model,
            # 只声明真的实现了的能力：工具调用没有代码路径，就不出现在这里。
            capabilities=frozenset(capabilities),
            fake=False,
            label=provider_label,
            billing=billing,
        )
        self._owns_client = client is None
        # follow_redirects=False：30x 直接按"拒绝"返回，**绝不**把 Authorization
        # 转发到 Location 指向的第二个地址 —— 一次重定向就能把 Key 送出站。
        # trust_env=False：环境里的 HTTP(S)_PROXY 等变量不得把这个请求
        # （连同 Key）引去客户端配置之外的地方。
        self._client = client or httpx2.Client(follow_redirects=False, trust_env=False)

    @property
    def info(self) -> ModelInfo:
        return self._info

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    # ------------------------------------------------------------------
    def complete(self, request: TextRequest, budget: TimeBudget) -> ProviderResponse:
        return self._post(self._build_payload(request), budget)

    def complete_vision(self, request: VisionRequest, budget: TimeBudget) -> ProviderResponse:
        """把图片作为 `data:` URI 放进 content 数组。**不下载、不跟随任何 URL。**"""
        if request.media_type not in {"image/jpeg", "image/png"}:
            raise LlmInvalidOutput("unsupported image media type")
        encoded = base64.b64encode(request.image).decode("ascii")
        content: list[dict[str, Any]] = [{"type": "text", "text": request.prompt}]
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{request.media_type};base64,{encoded}"},
            }
        )
        messages: list[dict[str, Any]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        messages.append({"role": "user", "content": content})
        return self._post(
            self._with_thinking_policy(
                {
                    "model": self._info.model,
                    "messages": messages,
                    "max_tokens": request.max_output_tokens,
                    "temperature": 0.0,
                    "stream": False,
                }
            ),
            budget,
        )

    def _post(self, payload: dict[str, Any], budget: TimeBudget) -> ProviderResponse:
        # 预算已经耗尽就不要再发一个注定要丢的请求：省的是一次出站连接和一段
        # 供应商侧的生成成本。
        if budget.exhausted():
            raise LlmTimeout("model call exceeded the total time budget before sending")

        timeout = httpx2.Timeout(
            connect=budget.connect_timeout_s(),
            read=budget.read_timeout_s(),
            write=budget.read_timeout_s(),
            pool=budget.connect_timeout_s(),
        )

        try:
            with self._client.stream(
                "POST",
                f"{self._base_url}/chat/completions",
                json=payload,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "WearMind/0.1 (+server-side)",
                },
                timeout=timeout,
            ) as response:
                if response.status_code >= 400:
                    self._raise_for_status(response)
                body = self._read_limited(response, budget)
        except httpx2.TimeoutException as exc:
            raise LlmTimeout(_TIMEOUT_MESSAGE) from exc
        except httpx2.HTTPError as exc:
            # 连接被拒 / DNS / TLS：都归"不可用"，可有限重试
            raise LlmUnavailable("model provider is unreachable") from exc

        return self._parse_body(body)

    # ------------------------------------------------------------------
    def _with_thinking_policy(self, payload: dict[str, Any]) -> dict[str, Any]:
        """只在调用方明确开启时附加 DeepSeek 的关闭思考参数。

        通用 OpenAI 兼容请求**不**包含这个键：不是所有供应商都接受未知字段。
        """
        if self._thinking_disabled:
            payload["thinking"] = {"type": "disabled"}
        return payload

    def _build_payload(self, request: TextRequest) -> dict[str, Any]:
        messages: list[dict[str, str]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        messages.append({"role": "user", "content": request.prompt})
        return self._with_thinking_policy(
            {
                "model": self._info.model,
                "messages": messages,
                "max_tokens": request.max_output_tokens,
                "temperature": request.temperature,
                "stream": False,
            }
        )

    def _read_limited(self, response: httpx2.Response, budget: TimeBudget) -> bytes:
        """边读边计数、边读边看**总预算**。

        三个上限各管一件事：
        - `iter_bytes()` 的单次等待由 `read` 超时管（见 `TimeBudget.read_timeout_s`）；
        - 响应体大小由 `_max_response_bytes` 管，超了立即中断，不读进内存；
        - **总耗时**由块边界上的 `budget.exhausted()` 管。

        第三条是 2026-10-30 补的关键一条：慢滴响应里每一次读取都没超时，
        只有"整体已经花了多久"能识别出它。抛出后由 `with` 关闭响应 → 断开连接。
        """
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > self._max_response_bytes:
                raise LlmInvalidOutput("model response exceeded the configured size limit")
            chunks.append(chunk)
            if budget.exhausted():
                raise LlmTimeout(
                    "model call exceeded the total time budget while reading the response"
                )
        return b"".join(chunks)

    def _raise_for_status(self, response: httpx2.Response) -> None:
        status = response.status_code
        if status in (401, 403):
            raise LlmAuthError(f"model provider rejected the credentials (status={status})")
        if status == 429:
            raise LlmRateLimited(
                "model provider rate limited the request",
                retry_after_s=_parse_retry_after(response.headers.get("retry-after")),
            )
        if status >= 500:
            raise LlmUnavailable(f"model provider returned status={status}")
        raise LlmRejected(f"model provider rejected the request (status={status})")

    def _parse_body(self, body: bytes) -> ProviderResponse:
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError) as exc:
            raise LlmInvalidOutput("model response is not valid JSON") from exc

        if not isinstance(data, dict):
            raise LlmInvalidOutput("model response is not a JSON object")

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LlmInvalidOutput("model response has no choices")
        first = choices[0]
        if not isinstance(first, dict):
            raise LlmInvalidOutput("model response choice is malformed")
        message = first.get("message")
        if not isinstance(message, dict):
            raise LlmInvalidOutput("model response has no message")
        content = message.get("content")
        finish_reason = first.get("finish_reason")
        if finish_reason == "length":
            # 预算不够是"截断"，不是"凭据失败"：两者要能一眼分开。
            raise LlmTruncated("model response was truncated at the max_tokens limit")
        if content is None:
            raise LlmEmptyOutput("model response contained no text")
        if not isinstance(content, str):
            raise LlmInvalidOutput("model response has no text content")
        if not content.strip():
            raise LlmEmptyOutput("model response contained only whitespace")

        model = data.get("model")
        return ProviderResponse(
            text=content,
            model=model if isinstance(model, str) and model else self._info.model,
            usage=_parse_usage(data.get("usage")),
        )


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if 0 <= seconds <= 300 else None


def _parse_usage(value: object) -> TokenUsage | None:
    if not isinstance(value, dict):
        return None
    return TokenUsage(
        prompt_tokens=_as_int(value.get("prompt_tokens")),
        completion_tokens=_as_int(value.get("completion_tokens")),
        total_tokens=_as_int(value.get("total_tokens")),
    )


def _as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None
