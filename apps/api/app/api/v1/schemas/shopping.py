"""购物平台好物推荐的请求 / 响应模型（Phase 21）。

与推荐接口同一套约束：
- `extra="forbid"`：客户端不能塞 `user_id` 或任何未声明字段；
- 请求体里没有用户身份、没有衣柜 id —— 同款推荐只接收"类别 + 名称 + 颜色"
  三样界面已经展示的信息；
- 金额一律整数分（`*_price_cents`），不合法的价格区间（min > max）在 schema
  层就 422，不进入 Provider；
- Provider 的 `data_source` 与 `disclaimer` 原样下发，前端必须展示 ——
  演示目录不能被包装成真实平台库存。
"""

from __future__ import annotations

from datetime import datetime
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.enums import ItemCategory
from app.services.shopping_service import MAX_OUTFIT_PIECES
from app.shopping.base import SORT_LABELS, ShoppingSort
from app.shopping.catalog import MAX_LIMIT

#: 单件衣物换算出的人民币上限（1000 万元），防"输入一个 0 变成天文数字"。
_MAX_PRICE_CENTS = 100_000_000_000
#: 收藏快照存入 INTEGER 列，上限受 int4 约束（约 2147 万元）；超过必须 422 而不是 500。
_MAX_FAVORITE_PRICE_CENTS = 2_147_483_647

#: 默认每页条数（普通搜索）。
DEFAULT_LIMIT = 8
#: 同款推荐每个单品默认条数。
DEFAULT_PER_CATEGORY = 3


def _strip_to_none(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


class ProductStyleOut(BaseModel):
    id: str
    label: str


class ProductOut(BaseModel):
    offer_id: str
    title: str
    category: ItemCategory
    color: str | None
    styles: list[ProductStyleOut]
    price_cents: int = Field(ge=0)
    currency: str
    platform: str
    platform_name: str
    shop: str
    url: str = Field(description="外部购物平台地址（仅 https）；前端打开时须带 noopener noreferrer")
    image_url: str | None = Field(
        default=None,
        description="商品主图（仅 https）。为 null 表示平台没给图，前端应显示品类图标而不是占位图",
    )
    reason: str | None = Field(
        default=None,
        description="同款推荐里说明这条为什么被选出（匹配了哪些条件）",
    )


class StyleOptionOut(BaseModel):
    id: str
    label: str


class PlatformOptionOut(BaseModel):
    id: str
    name: str


class PricePresetOut(BaseModel):
    id: str
    label: str
    min_price_cents: int | None
    max_price_cents: int | None


class SortOptionOut(BaseModel):
    value: ShoppingSort
    label: str


class ShoppingMetaOut(BaseModel):
    enabled: bool
    provider: str | None = None
    data_source: str | None = None
    disclaimer: str
    styles: list[StyleOptionOut] = Field(default_factory=list)
    platforms: list[PlatformOptionOut] = Field(default_factory=list)
    price_presets: list[PricePresetOut] = Field(default_factory=list)
    sorts: list[SortOptionOut] = Field(default_factory=list)
    max_limit: int = MAX_LIMIT
    default_limit: int = DEFAULT_LIMIT


class _FilterMixin(BaseModel):
    """搜索与穿搭同款共用的筛选字段与校验。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    style: str | None = Field(default=None, max_length=32, description="风格 id（见 `/shopping/meta`）")
    platform: str | None = Field(
        default=None, max_length=24, description="购物平台 id（见 `/shopping/meta`）"
    )
    min_price_cents: int | None = Field(default=None, ge=0, le=_MAX_PRICE_CENTS)
    max_price_cents: int | None = Field(default=None, ge=0, le=_MAX_PRICE_CENTS)

    @field_validator("style", "platform", mode="before")
    @classmethod
    def _blank_to_none(cls, value: object) -> object:
        if isinstance(value, str):
            return _strip_to_none(value)
        return value

    @model_validator(mode="after")
    def _price_range_ordered(self) -> _FilterMixin:
        if (
            self.min_price_cents is not None
            and self.max_price_cents is not None
            and self.min_price_cents > self.max_price_cents
        ):
            raise ValueError("最低价不能高于最高价")
        return self


class ShoppingSearchRequest(_FilterMixin):
    keyword: str | None = Field(default=None, max_length=60)
    category: ItemCategory | None = None
    color: str | None = Field(default=None, max_length=32)
    sort: ShoppingSort = ShoppingSort.relevance
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    offset: int = Field(default=0, ge=0, le=200)

    @field_validator("keyword", "color", mode="before")
    @classmethod
    def _blank_search_fields(cls, value: object) -> object:
        if isinstance(value, str):
            return _strip_to_none(value)
        return value


class ShoppingSearchOut(BaseModel):
    items: list[ProductOut]
    total: int = Field(ge=0, description="过滤后、分页前的总条数")
    limit: int
    offset: int
    provider: str
    data_source: str
    disclaimer: str
    notes: list[str] = Field(
        default_factory=list,
        description=(
            "如实说明：某个平台本轮没查成（超时/限流/密钥失效）、或部分商品因缺少"
            "可验证的链接/价格被跳过。**必须展示给用户** —— 静默少给结果会让人以为"
            "“这个平台没有货”。"
        ),
    )


class OutfitPieceIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=120)
    category: ItemCategory
    color: str | None = Field(default=None, max_length=32)

    @field_validator("color", mode="before")
    @classmethod
    def _blank_color(cls, value: object) -> object:
        if isinstance(value, str):
            return _strip_to_none(value)
        return value


class ShoppingOutfitRequest(_FilterMixin):
    items: list[OutfitPieceIn] = Field(min_length=1, max_length=MAX_OUTFIT_PIECES)
    sort: ShoppingSort = ShoppingSort.relevance
    per_category: int = Field(default=DEFAULT_PER_CATEGORY, ge=1, le=6)


class ShoppingGroupOut(BaseModel):
    category: ItemCategory
    source_item_name: str
    color: str | None
    offers: list[ProductOut]
    note: str | None = Field(default=None, description="放宽或空结果时的说明")


class ShoppingOutfitOut(BaseModel):
    groups: list[ShoppingGroupOut]
    style: str | None
    platform: str | None
    min_price_cents: int | None
    max_price_cents: int | None
    per_category: int
    provider: str
    data_source: str
    disclaimer: str
    notes: list[str] = Field(
        default_factory=list,
        description="本次同款推荐过程中收集到的平台说明（去重）；含义同搜索接口的 `notes`。",
    )


class ShoppingPreferencesUpdate(_FilterMixin):
    """整体替换默认购物筛选；`null` 表示"不限"。"""


class ShoppingPreferencesOut(BaseModel):
    min_price_cents: int | None
    max_price_cents: int | None
    style: str | None
    platform: str | None
    updated_at: datetime | None = Field(
        default=None, description="最近一次保存时间；从未保存过为 null"
    )


class ShoppingFavoriteCreate(BaseModel):
    """收藏一件好物：保存商品快照（客户端从搜索结果带过来，服务端逐字段校验）。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    offer_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=120)
    category: ItemCategory
    color: str | None = Field(default=None, max_length=32)
    price_cents: int = Field(ge=0, le=_MAX_FAVORITE_PRICE_CENTS)
    currency: str = Field(default="CNY", min_length=1, max_length=8)
    platform: str = Field(min_length=1, max_length=24)
    platform_name: str = Field(min_length=1, max_length=32)
    shop: str = Field(min_length=1, max_length=64)
    url: str = Field(min_length=1, max_length=512)

    @field_validator("color", mode="before")
    @classmethod
    def _blank_color_to_none(cls, value: object) -> object:
        if isinstance(value, str):
            return _strip_to_none(value)
        return value

    @field_validator("url")
    @classmethod
    def _https_only(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("商品链接必须为 https:// 开头")
        return value


class PriceAlertOut(BaseModel):
    """同类更低价的提示：不改变收藏快照本身，只是"现在能更便宜买到类似的"。"""

    cheaper_count: int = Field(ge=1)
    best_price_cents: int = Field(ge=0)
    best_platform_name: str


class ShoppingFavoriteOut(BaseModel):
    offer_id: str
    title: str
    category: ItemCategory
    color: str | None
    price_cents: int
    currency: str
    platform: str
    platform_name: str
    shop: str
    url: str
    created_at: datetime
    price_alert: PriceAlertOut | None = None


class ShoppingFavoritesOut(BaseModel):
    items: list[ShoppingFavoriteOut]
    total: int = Field(ge=0)


class ShoppingErrorOut(BaseModel):
    """仅用于 OpenAPI 文档占位；实际错误响应形状由全局异常处理统一给出。"""

    code: str
    message: str


SORT_OPTIONS: list[SortOptionOut] = [
    SortOptionOut(value=ShoppingSort(value), label=label) for value, label in SORT_LABELS.items()
]

__all__ = [
    "SORT_OPTIONS",
    "OutfitPieceIn",
    "PlatformOptionOut",
    "PriceAlertOut",
    "PricePresetOut",
    "ProductOut",
    "ProductStyleOut",
    "ShoppingErrorOut",
    "ShoppingFavoriteCreate",
    "ShoppingFavoriteOut",
    "ShoppingFavoritesOut",
    "ShoppingGroupOut",
    "ShoppingMetaOut",
    "ShoppingOutfitOut",
    "ShoppingOutfitRequest",
    "ShoppingPreferencesOut",
    "ShoppingPreferencesUpdate",
    "ShoppingSearchOut",
    "ShoppingSearchRequest",
    "SortOptionOut",
    "StyleOptionOut",
]
