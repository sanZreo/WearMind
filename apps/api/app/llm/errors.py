"""模型调用的错误分类（Phase 7）。

## 为什么用一组异常而不是一个带 code 的异常

调用方（Phase 8 的推荐流程）对不同失败的反应完全不同：

| 类别 | 调用方该做什么 |
|---|---|
| `not_configured` | 走"模型未启用"的降级文案，而不是重试 |
| `unsupported_capability` | 说明这是配置/实现缺口，不是运行时故障 |
| `input_too_long` | 缩短输入（重试一次也不会变短） |
| `timeout` | 走规则兜底；重试只会把时间再花一遍 |
| `rate_limited` | 可以稍后重试（受总预算约束） |
| `unavailable` | 可以有限重试 |
| `auth_failed` | 配置/凭据问题，重试无意义 |
| `invalid_output` | 模型"答了但不可用"，属于内容问题 |
| `budget_exceeded` | 本进程调用配额用尽，稍后再来 |

把它们压成一个 `LlmError(code=...)` 会迫使每个调用点自己查表，而查表一旦
漏掉分支就变成"把 401 当成可重试"这类事故。类型本身就是分支条件。

## 消息里能写什么

**不能**写 prompt、模型响应正文、API Key、供应商返回的原始 body。
`message` 只允许"类别 + 状态码 + 供应商名"这类元信息 —— 它会进日志，
而日志的留存周期远长于一次请求。
"""

from __future__ import annotations

from enum import StrEnum


class LlmErrorCategory(StrEnum):
    not_configured = "not_configured"
    unsupported_capability = "unsupported_capability"
    input_too_long = "input_too_long"
    timeout = "timeout"
    rate_limited = "rate_limited"
    unavailable = "unavailable"
    auth_failed = "auth_failed"
    invalid_output = "invalid_output"
    #: 模型因 `max_tokens` 被截断（finish_reason=length）。
    #: 与 `invalid_output` 分开：它说明"Key 与连接是好的，只是预算不够"。
    truncated = "truncated"
    #: 模型正常结束但没有任何文本（content 为空）。
    #: 与 `invalid_output` 分开：不是格式不对，是"什么都没答"。
    empty_output = "empty_output"
    budget_exceeded = "budget_exceeded"


class LlmError(RuntimeError):
    """所有模型层失败的基类。

    `retryable` 由**异常类型**决定，而不是由调用方猜 —— 这是"只对适合重试的
    临时错误重试"能成立的前提。
    """

    category: LlmErrorCategory = LlmErrorCategory.unavailable
    retryable: bool = False

    def __init__(self, message: str, *, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        #: 供应商给出的建议等待时间（秒）。只有 429 通常会有。
        self.retry_after_s = retry_after_s


class LlmNotConfigured(LlmError):
    """没有配置，或该供应商在本阶段尚未实现。**不是**运行时故障。"""

    category = LlmErrorCategory.not_configured


class LlmUnsupportedCapability(LlmError):
    """要求的能力不在 `ModelInfo.capabilities` 里。

    能力来自**适配器声明**，不来自模型名 —— 名字里带 "vision" 不等于能看图。
    """

    category = LlmErrorCategory.unsupported_capability


class LlmInputTooLong(LlmError):
    category = LlmErrorCategory.input_too_long


class LlmTimeout(LlmError):
    """连接超时、读取超时或总预算耗尽。

    刻意 `retryable = False`：超时意味着时间已经被花掉，重试会与"总耗时预算"
    直接冲突，也会让一次用户请求变成长尾。
    """

    category = LlmErrorCategory.timeout


class LlmRateLimited(LlmError):
    category = LlmErrorCategory.rate_limited
    retryable = True


class LlmUnavailable(LlmError):
    """供应商不可用（5xx、连接被拒、DNS 失败等）。可有限重试。"""

    category = LlmErrorCategory.unavailable
    retryable = True


class LlmRejected(LlmError):
    """请求本身被拒绝（4xx，除 401/403/429）。

    重试同样的请求只会得到同样的结果，因此不可重试。
    """

    category = LlmErrorCategory.unavailable
    retryable = False


class LlmAuthError(LlmError):
    """401 / 403。凭据问题，重试无意义，也不该把供应商的错误原文抛给用户。"""

    category = LlmErrorCategory.auth_failed


class LlmInvalidOutput(LlmError):
    """模型返回了内容，但不是一个可用的结构化结果（非 JSON / 不符合 Schema）。"""

    category = LlmErrorCategory.invalid_output


class LlmTruncated(LlmError):
    """模型输出被 `max_tokens` 截断（`finish_reason=length`）。

    不可重试：同样的预算再来一次还是同样的长度。用于把"预算不够"与
    "Key 不对/端点不通"区分开，避免一次连接测试被误判成凭据失败。
    """

    category = LlmErrorCategory.truncated


class LlmEmptyOutput(LlmError):
    """模型正常结束但 `content` 为空（思考 token 可能占满了预算，或供应商空回）。

    不可重试：重发同样的请求不保证有内容，先把事实如实交出去。
    """

    category = LlmErrorCategory.empty_output


class LlmBudgetExceeded(LlmError):
    """本进程的调用配额已用尽（每分钟上限）。"""

    category = LlmErrorCategory.budget_exceeded
