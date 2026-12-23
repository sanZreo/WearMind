"""模型服务抽象（Phase 7）。

对外只有这一层：

```python
from app.llm import get_llm_client, TextRequest

client = get_llm_client()
result = client.generate_text(TextRequest(prompt="..."))
```

- 默认配置（`LLM_PROVIDER=fake`）不需要网络，输出确定性且标记 `fake=True`；
- 配好 `LLM_PROVIDER=online` + base_url / 模型名 / Key 后走 OpenAI 兼容端点；
- 没配齐时抛 `LlmNotConfigured`，**绝不**用 Fake 结果顶替。

本包不提供任何 HTTP 端点，也不接收来自客户端的地址、密钥或模型配置。
"""

from __future__ import annotations

from app.llm.client import LlmClient, build_provider, get_llm_client, reset_llm_client
from app.llm.errors import (
    LlmAuthError,
    LlmBudgetExceeded,
    LlmEmptyOutput,
    LlmError,
    LlmErrorCategory,
    LlmInputTooLong,
    LlmInvalidOutput,
    LlmNotConfigured,
    LlmRateLimited,
    LlmRejected,
    LlmTimeout,
    LlmTruncated,
    LlmUnavailable,
    LlmUnsupportedCapability,
)
from app.llm.types import (
    Capability,
    ModelInfo,
    StructuredResult,
    TextRequest,
    TextResult,
    TimeBudget,
    TokenUsage,
    VisionRequest,
)

__all__ = [
    "Capability",
    "LlmAuthError",
    "LlmBudgetExceeded",
    "LlmClient",
    "LlmEmptyOutput",
    "LlmError",
    "LlmErrorCategory",
    "LlmInputTooLong",
    "LlmInvalidOutput",
    "LlmNotConfigured",
    "LlmRateLimited",
    "LlmRejected",
    "LlmTimeout",
    "LlmTruncated",
    "LlmUnavailable",
    "LlmUnsupportedCapability",
    "ModelInfo",
    "StructuredResult",
    "TextRequest",
    "TextResult",
    "TimeBudget",
    "TokenUsage",
    "VisionRequest",
    "build_provider",
    "get_llm_client",
    "reset_llm_client",
]
