"""测试用的脚本化模型适配器。

**不是** `FakeProvider`：那个类的 `info.fake=True`，而推荐服务会明确拒绝 Fake 适配器
（不允许把假数据当成模型结果）。要测"模型返回了什么"就必须用一个**声明为真实**、
但完全不联网的适配器 —— 就是这里这个。

它只做四件事：按顺序吐出预先写好的文本、记录收到的请求、按需抛出指定异常、
以及（可选）声明并响应视觉能力。

`vision=False` 时它**不声明**视觉能力 —— 用来测"没有视觉能力时应当拒绝"，
而不是让所有测试都能莫名其妙地"识别成功"。
"""

from __future__ import annotations

from app.llm import Capability, ModelInfo, TextRequest, TimeBudget, VisionRequest
from app.llm.types import ProviderResponse, TokenUsage


class ScriptedProvider:
    def __init__(
        self,
        responses: list[str] | None = None,
        error: Exception | None = None,
        *,
        vision_responses: list[str] | None = None,
        vision: bool = False,
        provider: str = "stub",
        model: str = "stub-1",
        label: str | None = None,
        billing: str = "none",
        usage: TokenUsage | None = None,
    ) -> None:
        self._responses = list(responses or [])
        self._vision_responses = list(vision_responses or [])
        self._error = error
        self._usage = usage
        self.calls: list[TextRequest] = []
        self.vision_calls: list[VisionRequest] = []
        capabilities = {Capability.text, Capability.structured_output}
        if vision:
            capabilities.add(Capability.vision)
        self._info = ModelInfo(
            provider=provider,
            model=model,
            capabilities=frozenset(capabilities),
            fake=False,
            label=label,
            billing=billing,
        )

    @property
    def info(self) -> ModelInfo:
        return self._info

    @property
    def prompts(self) -> list[str]:
        return [request.prompt for request in self.calls]

    def complete(self, request: TextRequest, budget: TimeBudget) -> ProviderResponse:
        self.calls.append(request)
        if self._error is not None:
            raise self._error
        text = self._responses.pop(0) if self._responses else "{}"
        return ProviderResponse(text=text, model=self._info.model, usage=self._usage)

    def complete_vision(self, request: VisionRequest, budget: TimeBudget) -> ProviderResponse:
        self.vision_calls.append(request)
        if self._error is not None:
            raise self._error
        text = self._vision_responses.pop(0) if self._vision_responses else "{}"
        return ProviderResponse(text=text, model=self._info.model, usage=self._usage)
