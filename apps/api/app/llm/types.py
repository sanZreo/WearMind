"""模型服务的输入 / 输出契约（Phase 7）。

## 能力是**声明**出来的，不是从模型名猜的

`ModelInfo.capabilities` 由适配器作者填写：`{"text", "structured_output"}` 就是只
支持这两样。调用方在发请求前检查它，缺能力直接 `LlmUnsupportedCapability`，
而不是发出去再让供应商回一个 400。

本阶段只声明并实现 `text` 与 `structured_output`；`vision` / `tool_calling`
枚举值存在，是为了让"不支持"可以被**明确表达**（并测出来），而不是让未来的
适配器不得不用一个布尔字段去凑。

## 视觉输入（Phase 9）

`VisionRequest` 是**图片**输入的契约：字节 + 声明的 MIME + 提示词。三条约束：

1. 图片字节由服务端从"当前用户有权访问的资产"里读出，**没有任何路径或 URL 入口**；
2. MIME 只允许 JPEG / PNG（与 `image_pipeline` 解码结果同源），不接受客户端声明；
3. 大小在进模型前按 `LLM_MAX_IMAGE_BYTES` 再卡一次。

能力同样来自 `ModelInfo.capabilities` 里的 `vision`，不看模型名。

## 时间预算是贯穿对象

`TimeBudget` 从 client 传到 provider：provider 只能用 `read_timeout_s()` 给出的
剩余额度，因此"每次尝试"都不可能突破整体预算。重试共享同一个 deadline，
不存在"重试 3 次 × 30 秒 = 90 秒"这种把预算放大三倍的写法。

## connect / read 超时**不是**整次调用的截止时间

`httpx` 的 `read` 超时按**单次读取**计：服务器只要在超时前吐出哪怕一个字节，
计时器就重置。于是"每 0.9×read 秒吐 1 字节"的慢滴响应可以无限期拖住调用，
而每一次读取都不算超时 —— 这正是 2026-10-30 修掉的那个 bug。

因此本模块的约定是：**总预算由调用方（provider 的读取循环 + client 的返回点）
在块边界上主动检查**，`read/connect` 只负责"单次阻塞的上限"。实际保证写在
`read_timeout_s()` 的 docstring 里，`openai_compat._read_limited` 负责兑现。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import BaseModel


class Capability(StrEnum):
    text = "text"
    structured_output = "structured_output"
    tool_calling = "tool_calling"
    vision = "vision"


@dataclass(frozen=True)
class ModelInfo:
    """一个已构造适配器的自述。`provider` 是适配器名，不是厂商标识。"""

    provider: str
    model: str
    capabilities: frozenset[Capability]
    #: 是否为确定性 Fake。**必须**如实标记：业务层与日志据此区分"真模型输出"。
    fake: bool = False
    #: 不可用的原因（仅 `UnconfiguredProvider` 填写）。只写"缺哪项配置"这类元信息。
    unavailable_reason: str | None = None
    #: 面向用户展示的供应商名（如「DeepSeek」）。None = 用适配器名。
    #: 适配器名（`openai_compat`）是给日志看的，不该出现在界面上的"模型来源"里。
    label: str | None = None
    #: 这次调用花的是谁的钱：`personal`（用户自己的 Key）/ `public`（服务端额度）
    #: / `none`（没有真正调用）。界面据此写明费用归属，而不是猜。
    billing: str = "none"

    def supports(self, capability: Capability) -> bool:
        return capability in self.capabilities


@dataclass(frozen=True)
class TextRequest:
    prompt: str
    system: str | None = None
    #: 期望的输出上限。client 会再按配置的硬上限截断（取两者较小值）。
    max_output_tokens: int = 512
    temperature: float = 0.0


@dataclass(frozen=True)
class VisionRequest:
    """一次"看图"请求。图片是**字节**，不是路径、不是 URL。

    这个类型里没有"文件在哪"这个概念是刻意的：只要调用方拿不到路径语义，
    就没有"传一个 ../.. 进去"的入口。
    """

    image: bytes
    #: 只允许 image/jpeg / image/png（来自解码结果，不是客户端声明）
    media_type: str
    prompt: str
    system: str | None = None
    max_output_tokens: int = 512


@dataclass(frozen=True)
class TokenUsage:
    """供应商报告的消耗量。**可能为 None** —— 不是所有兼容端点都返回 usage。"""

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


@dataclass(frozen=True)
class TextResult:
    text: str
    info: ModelInfo
    latency_ms: int
    attempts: int
    usage: TokenUsage | None


@dataclass(frozen=True)
class StructuredResult[TModel: BaseModel]:
    value: TModel
    text: str
    info: ModelInfo
    latency_ms: int
    attempts: int
    usage: TokenUsage | None


@dataclass(frozen=True)
class TimeBudget:
    """一次调用的时间额度（所有尝试共享）。

    `clock` 可注入，测试里就能用假时钟验证"预算耗尽"而不真的等待。
    """

    connect_s: float
    read_s: float
    deadline: float
    clock: Callable[[], float] = field(default=time.monotonic)

    @classmethod
    def starting(
        cls,
        *,
        total_s: float,
        connect_s: float,
        read_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> TimeBudget:
        return cls(connect_s=connect_s, read_s=read_s, deadline=clock() + total_s, clock=clock)

    def remaining_s(self) -> float:
        return max(0.0, self.deadline - self.clock())

    def exhausted(self) -> bool:
        return self.remaining_s() <= 0.0

    def read_timeout_s(self) -> float:
        """单次阻塞读取的上限（**不是**整次调用的截止时间）。

        只保证两件事：
        1. 任何一次 socket 读取的等待不超过配置的 `read_s`；
        2. 任何一次读取都不会超过调用**开始时**的剩余预算。

        注意第 2 条的时态：`httpx` 的超时对象在请求发出后就固定了，无法在读取
        过程中按"此刻还剩多少"逐次收紧。因此早先开始的一次读取，最长仍可能等到
        `min(read_s, 起始剩余)` —— 也就是说**单次阻塞**的极端情况下，返回时间可以
        比 deadline 晚至多这么长。

        "慢滴响应"（每块都在超时前到达）不靠这里兜，靠读取循环在**块边界**上检查
        `exhausted()`（见 `openai_compat._read_limited`）。两者合起来才是我方实际
        提供的时间保证，不夸大。

        下限 0.1s 是为了给底层 socket 一个正数；预算真的耗尽时 client 会先抛
        `LlmTimeout`，不会走到这里。
        """
        return max(0.1, min(self.read_s, self.remaining_s()))

    def connect_timeout_s(self) -> float:
        return max(0.1, min(self.connect_s, self.remaining_s()))


@dataclass(frozen=True)
class ProviderResponse:
    """适配器的原始产出。结构化解析由 client 负责，适配器不碰 Pydantic。"""

    text: str
    model: str
    usage: TokenUsage | None = None
