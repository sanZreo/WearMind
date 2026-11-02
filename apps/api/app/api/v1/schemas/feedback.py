"""推荐反馈的请求 / 响应模型（Phase 11）。

三条设计：

1. `extra="forbid"`：请求体里多一个 `item_id` / `user_id` / `signature` 就 422。
   反馈的目标只能由路径上的 `(recommendation_id, candidate_id)` 指定，签名由
   服务端从自己的凭据里取 —— 客户端**无法**影响"这条反馈指向哪套组合"。
2. `verdict` 与 `reason` 都是枚举：原因要能聚合，也要有界。
3. 响应里带**快照**（`items`）与 `worn_on` / `occasion`：衣物后来被删、凭据后来
   过期，用户回看自己的反馈时仍然读得懂。
"""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import FeedbackReason, FeedbackVerdict, ItemCategory, OutfitOccasion

#: 列表分页上限。反馈条目本身很小，但仍要有硬上限。
MAX_LIMIT = 50


class FeedbackUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    verdict: FeedbackVerdict = Field(description="`like` 或 `dislike`；重复提交即覆盖")
    reason: FeedbackReason | None = Field(
        default=None, description="可选原因，枚举（不能是自由文本）"
    )


class FeedbackSnapshotItemOut(BaseModel):
    item_id: int = Field(description="快照里的衣物 id；衣物已删也不影响展示")
    name: str
    category: ItemCategory
    color: str | None


class FeedbackOut(BaseModel):
    id: int
    recommendation_id: str = Field(description="服务端发出的推荐凭据 id")
    candidate_id: int
    verdict: FeedbackVerdict
    reason: FeedbackReason | None
    items: list[FeedbackSnapshotItemOut] = Field(description="打分时的组合快照")
    worn_on: date
    occasion: OutfitOccasion
    source: str = Field(description="这条推荐当时是 `rules` 还是 `model` 产生的")
    rules_version: str = Field(description="打分时的规则版本")
    created_at: datetime
    updated_at: datetime


class FeedbackListOut(BaseModel):
    items: list[FeedbackOut]
    total: int
    limit: int
    offset: int


__all__ = [
    "MAX_LIMIT",
    "FeedbackListOut",
    "FeedbackOut",
    "FeedbackSnapshotItemOut",
    "FeedbackUpsertRequest",
]
