"""模型失败 → 对用户可见的降级原因（Phase 8 引入，Phase 9 复用）。

## 为什么单独一个模块

Phase 8 的推荐与 Phase 9 的识别都要回答同一个问题："这次为什么没用上模型？"
两处各写一份枚举，结局一定是"推荐有 `timeout`，识别写成了 `timed_out`"，
前端就得为同一个概念写两套文案。所以枚举放在这里，两边都指过来。

## 三个不是错误类别的值

- `privacy_local_only`：配置禁止外发，压根没调用 —— 不是失败。
- `fake_provider`：适配器自报 `fake=True`，结果不能当真实输出用。
- `unexpected_error`：兜底。**不代表可以吞掉异常**，调用方仍要保证业务结果照常返回。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.llm import LlmErrorCategory


@dataclass(frozen=True)
class ModelUsage:
    """一次模型调用的元信息。推荐与识别共用同一个形状，前端因此只有一套 `model` 字段。

    `fake=True` 是一条**必须一路带到界面**的信息：它决定这份结果能不能被叫作
    "识别结果"或"模型排序"。

    `label` / `billing` 回答"这是谁在替我做这次调用、花的是谁的钱"：
    个人配置 = 用户自己的 Key（费用由该 Key 所属账号承担），公共模型 = 服务端额度。
    `prompt_tokens` / `completion_tokens` 只在供应商真的返回 usage 时有值 ——
    拿不到就写 null，不估算、不编数字。
    """

    provider: str
    model: str
    fake: bool
    latency_ms: int | None
    label: str | None = None
    billing: str = "none"
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


class FallbackReason(StrEnum):
    not_configured = "not_configured"
    fake_provider = "fake_provider"
    privacy_local_only = "privacy_local_only"
    unsupported_capability = "unsupported_capability"
    input_too_long = "input_too_long"
    timeout = "timeout"
    rate_limited = "rate_limited"
    unavailable = "unavailable"
    auth_failed = "auth_failed"
    invalid_output = "invalid_output"
    budget_exceeded = "budget_exceeded"
    unexpected_error = "unexpected_error"


_BY_CATEGORY: dict[LlmErrorCategory, FallbackReason] = {
    LlmErrorCategory.not_configured: FallbackReason.not_configured,
    LlmErrorCategory.unsupported_capability: FallbackReason.unsupported_capability,
    LlmErrorCategory.input_too_long: FallbackReason.input_too_long,
    LlmErrorCategory.timeout: FallbackReason.timeout,
    LlmErrorCategory.rate_limited: FallbackReason.rate_limited,
    LlmErrorCategory.unavailable: FallbackReason.unavailable,
    LlmErrorCategory.auth_failed: FallbackReason.auth_failed,
    LlmErrorCategory.invalid_output: FallbackReason.invalid_output,
    # 截断/空内容都是"模型答了但不可用"，对推荐流程与 invalid_output 同义
    LlmErrorCategory.truncated: FallbackReason.invalid_output,
    LlmErrorCategory.empty_output: FallbackReason.invalid_output,
    LlmErrorCategory.budget_exceeded: FallbackReason.budget_exceeded,
}


def fallback_for(category: LlmErrorCategory) -> FallbackReason:
    """未知类别归 `unavailable`：宁可说"暂时不可用"，也不假装成功。"""
    return _BY_CATEGORY.get(category, FallbackReason.unavailable)


__all__ = ["FallbackReason", "ModelUsage", "fallback_for"]
