"""显式偏好的请求 / 响应模型。

校验分工：
- **本文件**负责"形状"：字段集合固定（`extra="forbid"`）、数量上限、标签长度、
  去空白、去重；
- **数据库**负责兜底：唯一约束、长度、取值 CHECK（绕过应用直接写也进不去脏数据）。

数量上限用 `max_length` 而不是在路由里 `if len(...) > 8`：Pydantic 会一次性返回
422 与具体字段位置，前端不必自己实现一套规则。
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import PreferenceSource
from app.models.preference import MAX_TAG_LENGTH, MAX_TAGS_PER_KIND

TagLabel = Annotated[str, Field(min_length=1, max_length=MAX_TAG_LENGTH)]


class PreferenceLimitOut(BaseModel):
    """把上限一起返回，前端不必抄常量（抄了迟早与后端不一致）。"""

    max_per_kind: int
    max_tag_length: int


class PreferenceTagOut(BaseModel):
    label: str
    source: PreferenceSource


class PreferencesOut(BaseModel):
    style: list[PreferenceTagOut]
    avoid: list[PreferenceTagOut]
    updated_at: datetime | None = Field(
        default=None,
        description="最近一次写入显式偏好的时间；从未设置过为 null",
    )
    limits: PreferenceLimitOut


class PreferencesUpdate(BaseModel):
    """整体替换显式偏好。缺省的类别视为"清空该类"。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    style: list[TagLabel] = Field(default_factory=list, max_length=MAX_TAGS_PER_KIND)
    avoid: list[TagLabel] = Field(default_factory=list, max_length=MAX_TAGS_PER_KIND)

    @field_validator("style", "avoid")
    @classmethod
    def _dedupe_preserving_order(cls, values: list[str]) -> list[str]:
        # 重复标签是输入噪声，不是错误：去掉即可。顺序保留，因为用户填写的先后
        # 通常就是他的优先级。
        seen: set[str] = set()
        result: list[str] = []
        for value in values:
            label = value.strip()
            if not label or label in seen:
                continue
            seen.add(label)
            result.append(label)
        return result
