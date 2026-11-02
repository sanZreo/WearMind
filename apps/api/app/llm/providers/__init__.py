"""模型适配器实现。

新增一个供应商 = 新增一个实现 `LlmProvider` 的类，并在 `client.build_provider`
里加一个分支。适配器不读环境变量、不重试、不解析结构化结果。
"""

from __future__ import annotations

from app.llm.providers.base import LlmProvider, UnconfiguredProvider
from app.llm.providers.fake import FakeProvider
from app.llm.providers.openai_compat import OpenAiCompatibleProvider

__all__ = [
    "FakeProvider",
    "LlmProvider",
    "OpenAiCompatibleProvider",
    "UnconfiguredProvider",
]
