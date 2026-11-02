"""适配器接口与"未配置"占位实现。

适配器只负责"把一次请求发出去、把文本拿回来"：
- 不做重试（client 统一做，才能共享同一个时间预算）；
- 不解析结构化结果（那是 client 的职责，所有适配器共用一套校验）；
- 不读配置（构造时由工厂注入，适配器不知道环境变量的存在）。

这样 Fake 与真实适配器在 client 眼里完全同构，测试也就不需要"只测 Fake 分支"。
"""

from __future__ import annotations

from typing import Protocol

from app.llm.errors import LlmNotConfigured
from app.llm.types import ModelInfo, ProviderResponse, TextRequest, TimeBudget, VisionRequest


class LlmProvider(Protocol):
    """一个模型适配器。实现方必须如实声明 `info.capabilities`。"""

    @property
    def info(self) -> ModelInfo: ...

    def complete(self, request: TextRequest, budget: TimeBudget) -> ProviderResponse:
        """发一次文本请求。失败时抛 `LlmError` 子类，**不要**在这里重试。"""
        ...

    def complete_vision(self, request: VisionRequest, budget: TimeBudget) -> ProviderResponse:
        """发一次带图片的请求。

        声明了 `Capability.vision` 的适配器才需要真正实现它；没声明的适配器
        会在 client 的能力检查处被拦下，永远走不到这里。
        """
        ...


class UnconfiguredProvider:
    """没有可用配置时的占位实现。

    存在的意义是让"未配置"成为一个**明确的运行时状态**，而不是：
    - 启动时崩溃（运维只想知道服务活着，模型没配好不该拖垮整个 API）；
    - 或者更糟：悄悄换成 Fake 继续返回编造的内容。

    它的 `capabilities` 是空集合，因此任何调用都会先在能力检查处失败，
    错误类别同样是 `not_configured`（`capabilities` 为空时 client 会直接给出
    更准确的 `LlmNotConfigured`，不会说成"能力不支持"）。
    """

    __slots__ = ("_info", "_reason")

    def __init__(self, *, provider: str, model: str, reason: str) -> None:
        self._info = ModelInfo(
            provider=provider,
            model=model or "-",
            capabilities=frozenset(),
            fake=False,
            unavailable_reason=reason,
        )
        #: 只允许写"缺哪一项配置"这类元信息，不能带任何密钥片段
        self._reason = reason

    @property
    def info(self) -> ModelInfo:
        return self._info

    def complete(self, request: TextRequest, budget: TimeBudget) -> ProviderResponse:
        raise LlmNotConfigured(self._reason)

    def complete_vision(self, request: VisionRequest, budget: TimeBudget) -> ProviderResponse:
        # 未配置时"能不能看图"的答案同样是"未配置"，而不是"不支持" ——
        # 后者会让人以为配好了就有视觉能力。
        raise LlmNotConfigured(self._reason)
