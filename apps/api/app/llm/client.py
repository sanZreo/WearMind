"""模型调用门面（Phase 7）。

调用方只依赖本模块，不直接碰适配器。它承担四件"每个适配器都该一样"的事：

1. **能力检查**：按 `ModelInfo.capabilities` 判断，不按模型名猜；
2. **预算**：输入长度、输出 token、每分钟调用次数、总耗时；
3. **并发**：同一进程内同时在跑的调用数有上限；
4. **重试**：只对 `retryable` 的错误重试，且**共享同一个 deadline**，
   不会出现"重试 3 次 × 30 秒"。

总预算不是"建议"：provider 在读取循环里按块检查，client 在拿到结果后再复核一次。
两次都越过就算超时 —— 见 `providers/openai_compat.py` 关于"单次读取超时 ≠ 整次
调用 deadline"的说明。

## 日志里能写什么

只写：provider、model、是否 fake、结果、错误类别、尝试次数、延迟、token 用量。
**不写** prompt、system、模型输出、偏好、衣物数据、API Key。
`test_llm_client.py::test_logs_never_contain_the_prompt` 会把这条钉住。

## 为什么重试要看预算

重试的等待时间若超过剩余预算，重试本身就会让请求超时。这里在 sleep 之前先比，
不够就直接抛最后一次的错误 —— 少一次注定失败的网络往返。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable
from datetime import timedelta

from pydantic import BaseModel, ValidationError

from app.core.config import LLMProviderName, Settings, get_settings
from app.llm.errors import (
    LlmBudgetExceeded,
    LlmError,
    LlmInputTooLong,
    LlmInvalidOutput,
    LlmNotConfigured,
    LlmTimeout,
    LlmUnsupportedCapability,
)
from app.llm.providers.base import LlmProvider, UnconfiguredProvider
from app.llm.providers.fake import FakeProvider
from app.llm.providers.openai_compat import OpenAiCompatibleProvider
from app.llm.types import (
    Capability,
    ModelInfo,
    ProviderResponse,
    StructuredResult,
    TextRequest,
    TextResult,
    TimeBudget,
    TokenUsage,
    VisionRequest,
)
from app.services.rate_limit import MemoryRateLimiter, RateLimiter

logger = logging.getLogger("app.llm")

#: 重试退避的起点与上限（秒）。不引入指数级长退避：总预算通常只有几十秒。
_BACKOFF_BASE_S = 0.25
_BACKOFF_MAX_S = 1.0

#: 单次调用允许的最短总预算。再小就只会得到"连连接都没机会建立"的超时。
_MIN_TOTAL_S = 0.1

#: 进程内预算的 key。只有一个维度（全进程），所以是常量而不是拼出来的。
_BUDGET_KEY = "llm:global"

#: **整条**回复是一个围栏代码块时，取出里面的内容。
#:
#: 提示词已经写了"不要输出代码块"，但 OpenAI 兼容端点上的模型经常仍然包一层
#: ```json … ```。这让首轮真实接入的失败看起来像"模型不支持结构化输出"，而实际上
#: 只是外壳问题 —— 一次降级到规则结果，排查成本却不低。
#:
#: 只认"整条就是围栏"这一种形状：前后还有解释性文字的不动。理由是确定性 ——
#: "从一段散文里猜哪段是 JSON"会引入新的歧义，而歧义最终会变成把模型的话
#: 当成数据。
_FENCED_JSON = re.compile(r"^\s*```(?:json|JSON)?\s*(?P<body>.*?)\s*```\s*$", re.DOTALL)


def build_provider(settings: Settings) -> LlmProvider:
    """按配置装配适配器。**任何"缺配置"都返回 UnconfiguredProvider，不抛异常。**

    构造期抛异常会让整个 API 起不来 —— 模型没配好不该拖垮衣物与历史功能。
    真正调用时再给出明确的 `LlmNotConfigured`，业务层据此走降级文案。
    """
    if settings.llm_provider is LLMProviderName.fake:
        return FakeProvider()

    if settings.llm_provider is LLMProviderName.online:
        if not settings.online_model_configured:
            return UnconfiguredProvider(
                provider="online",
                model=settings.online_model_name,
                reason="在线模型未配置（需要同时设置 ONLINE_MODEL_BASE_URL / 模型名 / API Key）",
            )
        try:
            return OpenAiCompatibleProvider(
                base_url=settings.online_model_base_url,
                api_key=settings.online_model_api_key,
                model=settings.online_model_name,
                max_response_bytes=settings.llm_max_response_bytes,
                # 视觉是**显式声明**的：配置里写 true 才声明，绝不按模型名推断
                vision=settings.online_model_vision,
                # 界面上要能分清"这次是服务端公共额度"，而不是只看到一个适配器名
                provider_label="服务端公共模型",
                billing="public",
            )
        except ValueError as exc:
            # 配置本身不合法（协议不是 http/https、URL 带凭据等）。
            # 消息只说明原因，不回显配置值。
            return UnconfiguredProvider(
                provider="online",
                model=settings.online_model_name,
                reason=f"在线模型配置无效：{exc}",
            )

    # ollama：本阶段不实现适配器。明确说出来，而不是按 OpenAI 协议去打本地端口。
    return UnconfiguredProvider(
        provider="ollama",
        model=settings.ollama_model,
        reason="本阶段未实现 ollama 适配器（Phase 7 只提供 OpenAI 兼容适配器）",
    )


class LlmClient:
    __slots__ = ("_clock", "_closed", "_limiter", "_provider", "_semaphore", "_settings", "_sleep")

    def __init__(
        self,
        settings: Settings,
        *,
        provider: LlmProvider | None = None,
        limiter: RateLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._provider = provider if provider is not None else build_provider(settings)
        self._limiter = limiter if limiter is not None else MemoryRateLimiter()
        self._semaphore = threading.BoundedSemaphore(max(1, settings.llm_max_concurrency))
        #: 注入点只为测试：真实运行时就是 time.sleep / time.monotonic
        self._sleep = sleep
        self._clock = clock
        self._closed = False

        if self._provider.info.fake and settings.app_env.value == "production":
            logger.warning(
                "llm.provider=fake in production: outputs are simulated and must not be "
                "presented as model results"
            )

    # ------------------------------------------------------------------
    @property
    def info(self) -> ModelInfo:
        return self._provider.info

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        close = getattr(self._provider, "close", None)
        if callable(close):
            close()

    # ------------------------------------------------------------------
    # 公开调用
    # ------------------------------------------------------------------
    def generate_text(
        self,
        request: TextRequest,
        *,
        total_timeout_s: float | None = None,
    ) -> TextResult:
        """生成一段文本。

        `total_timeout_s` 是**这一次调用**的总预算（含重试），只能比配置值更小 ——
        业务侧（例如"在线增强"）不该有把全局预算放大的能力。
        """
        self._check_request(request)
        self._check_capability(Capability.text)
        return self._invoke(request, total_timeout_s=total_timeout_s)

    def generate_structured[TModel: BaseModel](
        self,
        request: TextRequest,
        schema: type[TModel],
        *,
        total_timeout_s: float | None = None,
    ) -> StructuredResult[TModel]:
        """要求模型输出一个符合 `schema` 的 JSON 对象。

        解析与校验在 client 侧完成 —— 适配器只回文本。JSON 用 `json.loads`，
        **不**用 `eval`、不执行任何模型生成的代码。
        """
        self._check_request(request)
        self._check_capability(Capability.structured_output)

        result = self._invoke(request, total_timeout_s=total_timeout_s)
        return self._parse_structured(result, schema)

    def generate_structured_vision[TModel: BaseModel](
        self,
        request: VisionRequest,
        schema: type[TModel],
        *,
        total_timeout_s: float | None = None,
    ) -> StructuredResult[TModel]:
        """看图并返回一个符合 `schema` 的结构化结果。

        与文本路径共用同一套预算、并发、重试与 JSON 校验；唯一的区别是发出去的
        是一个 `VisionRequest`。**能力检查走 `vision`**：没有声明的适配器在发请求
        前就被拦下，而不是把图片发过去再收一个 400。
        """
        self._check_capability(Capability.vision)
        result = self._invoke_vision(request, total_timeout_s=total_timeout_s)
        return self._parse_structured(result, schema)

    @staticmethod
    def _strip_whole_fence(text: str) -> str:
        match = _FENCED_JSON.match(text)
        return match.group("body") if match else text

    @staticmethod
    def _parse_structured[TModel: BaseModel](
        result: TextResult, schema: type[TModel]
    ) -> StructuredResult[TModel]:
        try:
            parsed = json.loads(LlmClient._strip_whole_fence(result.text))
        except (ValueError, UnicodeDecodeError) as exc:
            raise LlmInvalidOutput("model output is not valid JSON") from exc

        try:
            value = schema.model_validate(parsed)
        except ValidationError as exc:
            # 只报 schema 名与错误数量：字段值属于模型输出，不进异常消息
            raise LlmInvalidOutput(
                f"model output does not match {schema.__name__} "
                f"({exc.error_count()} validation error(s))"
            ) from exc

        return StructuredResult(
            value=value,
            text=result.text,
            info=result.info,
            latency_ms=result.latency_ms,
            attempts=result.attempts,
            usage=result.usage,
        )

    # ------------------------------------------------------------------
    # 前置检查
    # ------------------------------------------------------------------
    @staticmethod
    def _check_request(request: TextRequest) -> None:
        if not request.prompt.strip():
            raise ValueError("prompt must not be empty")

    def _check_capability(self, capability: Capability) -> None:
        info = self._provider.info
        if info.unavailable_reason is not None or not info.capabilities:
            raise LlmNotConfigured(info.unavailable_reason or "model provider is not configured")
        if not info.supports(capability):
            raise LlmUnsupportedCapability(
                f"provider={info.provider} model={info.model} does not support {capability.value}"
            )

    def _check_input_limits(self, request: TextRequest) -> TextRequest:
        """把输入约束到配置范围内：超长直接拒绝，输出上限取较小值。"""
        total = len(request.prompt) + len(request.system or "")
        if total > self._settings.llm_max_input_chars:
            raise LlmInputTooLong(
                f"input is {total} characters, limit is {self._settings.llm_max_input_chars}"
            )
        max_tokens = min(request.max_output_tokens, self._settings.llm_max_output_tokens)
        if max_tokens != request.max_output_tokens:
            return TextRequest(
                prompt=request.prompt,
                system=request.system,
                max_output_tokens=max_tokens,
                temperature=request.temperature,
            )
        return request

    # ------------------------------------------------------------------
    # 实际执行：预算 → 并发 → 重试
    # ------------------------------------------------------------------
    def _invoke(self, request: TextRequest, *, total_timeout_s: float | None = None) -> TextResult:
        request = self._check_input_limits(request)
        return self._run(
            lambda budget: self._provider.complete(request, budget),
            total_timeout_s=total_timeout_s,
        )

    def _invoke_vision(
        self, request: VisionRequest, *, total_timeout_s: float | None = None
    ) -> TextResult:
        """视觉调用的预算/并发/重试入口。

        图片大小在**发请求前**再卡一次：适配器拿到的永远是一张已知大小的图，
        而不是"先编码成 base64 再说"。
        """
        if not request.prompt.strip():
            raise ValueError("prompt must not be empty")
        if request.media_type not in {"image/jpeg", "image/png"}:
            raise LlmInputTooLong(f"unsupported image media type: {request.media_type}")
        limit = self._settings.llm_max_image_bytes
        if len(request.image) > limit:
            raise LlmInputTooLong(f"image is {len(request.image)} bytes, limit is {limit}")
        return self._run(
            lambda budget: self._provider.complete_vision(request, budget),
            total_timeout_s=total_timeout_s,
        )

    def _run(
        self,
        send: Callable[[TimeBudget], ProviderResponse],
        *,
        total_timeout_s: float | None = None,
    ) -> TextResult:
        decision = self._limiter.hit(
            _BUDGET_KEY,
            limit=self._settings.llm_calls_per_minute,
            window=timedelta(minutes=1),
        )
        if not decision.allowed:
            raise LlmBudgetExceeded(
                "model call budget for this process is exhausted",
                retry_after_s=decision.retry_after,
            )

        # 调用方只能在配置值之内**收紧**预算，不能放大（否则"配置的 30 秒上限"
        # 就变成了建议值）。
        total_s = self._settings.llm_total_timeout_s
        if total_timeout_s is not None:
            total_s = max(_MIN_TOTAL_S, min(total_s, total_timeout_s))

        budget = TimeBudget.starting(
            total_s=total_s,
            connect_s=min(self._settings.llm_connect_timeout_s, total_s),
            read_s=min(self._settings.llm_read_timeout_s, total_s),
            clock=self._clock,
        )
        info = self._provider.info
        started = self._clock()

        if not self._semaphore.acquire(timeout=max(0.0, budget.remaining_s())):
            raise LlmTimeout("timed out waiting for a free model slot")

        try:
            max_attempts = 1 + max(0, self._settings.llm_max_retries)
            last_error: LlmError | None = None
            attempts_made = 0
            for attempt in range(1, max_attempts + 1):
                if budget.exhausted():
                    break
                attempts_made = attempt
                try:
                    response = send(budget)
                    if budget.exhausted():
                        # 结果拿到了，但它已经越过本次调用的截止时间。预算是对调用方
                        # 的承诺：越过就按超时处理，而不是"既然拿到了就用"。留这个
                        # 检查是因为 provider 的单次阻塞读取可能跨过 deadline。
                        raise LlmTimeout(
                            "model call returned after the total time budget was exhausted"
                        )
                except LlmError as exc:
                    last_error = exc
                    if not exc.retryable or attempt == max_attempts:
                        break
                    delay = self._backoff_delay(attempt, exc)
                    if delay >= budget.remaining_s():
                        # 等待就会超预算：不如立刻把真实错误抛出去
                        break
                    self._sleep(delay)
                    continue

                latency_ms = int((self._clock() - started) * 1000)
                self._log_success(info, attempt, latency_ms, response.usage)
                return TextResult(
                    text=response.text,
                    info=ModelInfo(
                        provider=info.provider,
                        model=response.model,
                        capabilities=info.capabilities,
                        fake=info.fake,
                        # 来源标签与费用归属必须跟着结果一起交出去，
                        # 否则业务层只能说"openai_compat 回的"，说不清是谁的额度。
                        label=info.label,
                        billing=info.billing,
                    ),
                    latency_ms=latency_ms,
                    attempts=attempt,
                    usage=response.usage,
                )
        finally:
            self._semaphore.release()

        latency_ms = int((self._clock() - started) * 1000)
        error = last_error or LlmTimeout("model call exceeded the total time budget")
        logger.warning(
            "llm.call provider=%s model=%s fake=%s outcome=error category=%s attempts=%d latency_ms=%d",
            info.provider,
            info.model,
            info.fake,
            error.category.value,
            max(1, attempts_made),
            latency_ms,
        )
        raise error

    def _backoff_delay(self, attempt: int, error: LlmError) -> float:
        if error.retry_after_s is not None:
            return min(error.retry_after_s, _BACKOFF_MAX_S)
        return min(_BACKOFF_BASE_S * (2 ** (attempt - 1)), _BACKOFF_MAX_S)

    @staticmethod
    def _log_success(
        info: ModelInfo, attempts: int, latency_ms: int, usage: TokenUsage | None
    ) -> None:
        logger.info(
            "llm.call provider=%s model=%s fake=%s outcome=ok attempts=%d latency_ms=%d "
            "prompt_tokens=%s completion_tokens=%s",
            info.provider,
            info.model,
            info.fake,
            attempts,
            latency_ms,
            usage.prompt_tokens if usage else None,
            usage.completion_tokens if usage else None,
        )


# ---------------------------------------------------------------------------
# 进程级单例
# ---------------------------------------------------------------------------

_client: LlmClient | None = None
_client_lock = threading.Lock()


def get_llm_client() -> LlmClient:
    """取进程内单例。第一次调用时按当前配置装配。"""
    global _client
    with _client_lock:
        if _client is None:
            _client = LlmClient(get_settings())
        return _client


def reset_llm_client() -> None:
    """丢弃单例（测试与配置热更新用）。"""
    global _client
    with _client_lock:
        if _client is not None:
            _client.close()
        _client = None
