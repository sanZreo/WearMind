"""穿搭记录的请求 / 响应模型。

三个刻意的设计：

1. `extra="forbid"`：请求体里出现 `user_id` / `id` / `created_at` 直接 422 ——
   归属只能来自 `UserContext`，客户端连"试图指定"的入口都没有。
2. `worn_on` 是**穿搭日期**，与响应里的 `created_at`（系统写入时间）分开存在。
3. 详情返回的是**快照**（`name / category / color`），不是当前衣物状态。
   衣物删除后 `item_id` 为 `null`、`item_available` 为 `false`，其余字段照常可读。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import ItemCategory, OutfitOccasion
from app.models.outfit import (
    MAX_ITEMS_PER_OUTFIT,
    MAX_NOTE_LENGTH,
    MIN_ITEMS_PER_OUTFIT,
    MIN_WORN_ON,
)

#: 时区宽容：服务器可能还在 UTC 的"昨天"，用户已经在本地填了"今天"。
#: 因此允许到"今天 + 1 天"，多出来的这一天不影响任何业务判断（不做未来预测）。
_FUTURE_TOLERANCE = timedelta(days=1)


class OutfitItemSnapshot(BaseModel):
    """一条快照。字段名与衣物不同（`name` 而非 `item_name`），对前端更自然。"""

    item_id: int | None = Field(description="原衣物 id；衣物已删除时为 null")
    name: str
    category: ItemCategory
    color: str | None
    position: int
    item_available: bool = Field(description="`item_id != null`，即这件衣物是否还在衣柜里")


class OutfitCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    worn_on: date = Field(description="穿搭日期（不是创建时间）")
    occasion: OutfitOccasion = Field(description="场合，取值见 OutfitOccasion")
    note: str | None = Field(default=None, max_length=MAX_NOTE_LENGTH, description="备注，可空")
    item_ids: list[Annotated[int, Field(ge=1)]] = Field(
        min_length=MIN_ITEMS_PER_OUTFIT,
        max_length=MAX_ITEMS_PER_OUTFIT,
        description="从自己衣柜里选的衣物 id，顺序即展示顺序",
    )

    @field_validator("worn_on")
    @classmethod
    def _within_range(cls, value: date) -> date:
        if value < MIN_WORN_ON:
            raise ValueError(f"穿搭日期不能早于 {MIN_WORN_ON.isoformat()}")
        if value > date.today() + _FUTURE_TOLERANCE:
            raise ValueError("穿搭日期不能晚于今天")
        return value

    @field_validator("note")
    @classmethod
    def _blank_note_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("item_ids")
    @classmethod
    def _dedupe_preserving_order(cls, values: list[int]) -> list[int]:
        # 同一件选两次没有意义；去重后仍要满足"至少一件"
        deduped = list(dict.fromkeys(values))
        if not deduped:
            raise ValueError("至少要选择一件衣物")
        return deduped


class InspirationItem(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=120)
    category: ItemCategory


class InspirationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    worn_on: date
    occasion: OutfitOccasion
    note: str | None = Field(default=None, max_length=MAX_NOTE_LENGTH)
    items: list[InspirationItem] = Field(min_length=1, max_length=MAX_ITEMS_PER_OUTFIT)

    _within_range = field_validator("worn_on")(OutfitCreate._within_range.__func__)


class OutfitSummary(BaseModel):
    id: int
    worn_on: date
    occasion: OutfitOccasion
    note: str | None
    item_count: int
    preview: list[str] = Field(description="前几件衣物的名称快照，用于列表展示")
    created_at: datetime
    source: Literal["wardrobe", "inspiration"] = "wardrobe"


class OutfitRead(BaseModel):
    id: int
    worn_on: date
    occasion: OutfitOccasion
    note: str | None
    items: list[OutfitItemSnapshot]
    created_at: datetime
    updated_at: datetime
    source: Literal["wardrobe", "inspiration"] = "wardrobe"


class OutfitListResponse(BaseModel):
    items: list[OutfitSummary]
    total: int
    limit: int
    offset: int
