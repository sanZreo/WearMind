"""确定性 Fake 适配器（测试与默认开发用）。

## 三条约束

1. **确定性**：同样的输入永远给同样的输出（`fake:` + prompt 的 sha256 前 8 位）。
   取值不用随机数，也不用时间 —— 否则"同样的测试第二次跑挂了"会变成常态。
2. **可脚本化**：`responses=[...]` 按顺序消费，用于测试重试、非法 JSON、超长响应
   等分支；`responder=` 用于需要看请求内容或模拟慢请求的场景。
3. **不伪装**：`info.fake = True`、`provider = "fake"`、`model = "fake-text-1"`。
   任何拿到结果的人都能一眼看出这不是真实模型输出。

Fake 不做任何 I/O，也不读环境变量 —— 它连"网络"这个概念都不存在。

## 视觉（Phase 9）

`complete_vision()` 同样只吐**写死的** JSON，默认值里带「（测试）」字样，
并且 `info.fake=True` 会让上层把结果标成 `source=fake`，界面上显示"测试数据"。
它存在的唯一目的是让"识别 → 草稿 → 确认保存"这条链路在没有任何视觉供应商时
也能被端到端测出来。
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence

from app.llm.errors import LlmTimeout
from app.llm.types import (
    Capability,
    ModelInfo,
    ProviderResponse,
    TextRequest,
    TimeBudget,
    VisionRequest,
)

FAKE_PROVIDER_NAME = "fake"
FAKE_MODEL_NAME = "fake-text-1"

#: 默认的"看图"结果。刻意写得**一眼就是假的**（带「（测试）」），
#: 并且把 `color` 标成 uncertain，让"不确定性展示"在开发环境也能被看到。
#:
#: 这里知道草稿 Schema 的形状，是 Fake 的固有耦合：它就是为了跑通本仓库的
#: 那条链路而存在的。换 Schema 时同步改这里，比让 Fake 返回一段随机的
#: 通用 JSON（然后每次都解析失败）更有用。
FAKE_VISION_RESPONSE = (
    "{\"name\": \"（测试）白色衬衫\", \"category\": \"top\", \"color\": \"白色\", "
    "\"uncertain\": [\"color\"], \"notes\": [\"Fake 适配器输出，仅用于测试\"]}"
)


class FakeProvider:
    __slots__ = (
        "_calls",
        "_delay_s",
        "_info",
        "_lock",
        "_responder",
        "_responses",
        "_vision_calls",
        "_vision_responses",
    )

    def __init__(
        self,
        *,
        responses: Sequence[str] | None = None,
        responder: Callable[[TextRequest], str] | None = None,
        vision_responses: Sequence[str] | None = None,
        delay_s: float = 0.0,
        model: str = FAKE_MODEL_NAME,
    ) -> None:
        self._info = ModelInfo(
            provider=FAKE_PROVIDER_NAME,
            model=model,
            # Fake 确实能吐"看图结果"，所以它声明 vision —— 但 `fake=True`
            # 保证上层不会把这份结果当成真实识别。
            capabilities=frozenset(
                {Capability.text, Capability.structured_output, Capability.vision}
            ),
            fake=True,
        )
        self._responses: deque[str] = deque(responses or ())
        self._vision_responses: deque[str] = deque(vision_responses or ())
        self._vision_calls: list[VisionRequest] = []
        self._responder = responder
        #: 模拟耗时。用真实 sleep 而不是假时钟，是为了让"并发/超时"的测试
        #: 走真实的线程与信号量路径，而不是测一个被 mock 掉的世界。
        self._delay_s = delay_s
        self._lock = threading.Lock()
        self._calls: list[TextRequest] = []

    @property
    def info(self) -> ModelInfo:
        return self._info

    @property
    def calls(self) -> list[TextRequest]:
        """已收到的请求（副本）。测试据此断言"重试了几次""输入被截断没有"。"""
        with self._lock:
            return list(self._calls)

    @property
    def vision_calls(self) -> list[VisionRequest]:
        with self._lock:
            return list(self._vision_calls)

    def complete(self, request: TextRequest, budget: TimeBudget) -> ProviderResponse:
        with self._lock:
            self._calls.append(request)
            scripted = self._responses.popleft() if self._responses else None

        delay = self._delay_s
        if delay > 0:
            if delay > budget.remaining_s():
                raise LlmTimeout("fake provider exceeded the time budget")
            time.sleep(delay)
            if budget.exhausted():
                raise LlmTimeout("fake provider exhausted the time budget")

        if self._responder is not None:
            text = self._responder(request)
        elif scripted is not None:
            text = scripted
        else:
            text = f"fake:{hashlib.sha256(request.prompt.encode('utf-8')).hexdigest()[:8]}"

        return ProviderResponse(text=text, model=self._info.model, usage=None)

    def complete_vision(self, request: VisionRequest, budget: TimeBudget) -> ProviderResponse:
        with self._lock:
            self._vision_calls.append(request)
            scripted = self._vision_responses.popleft() if self._vision_responses else None

        delay = self._delay_s
        if delay > 0:
            if delay > budget.remaining_s():
                raise LlmTimeout("fake provider exceeded the time budget")
            time.sleep(delay)
            if budget.exhausted():
                raise LlmTimeout("fake provider exhausted the time budget")

        return ProviderResponse(
            text=scripted if scripted is not None else FAKE_VISION_RESPONSE,
            model=self._info.model,
            usage=None,
        )
