"""内置目录型购物 Provider。

从一份 JSON 目录（打包的示例数据，或运维通过 `SHOPPING_CATALOG_PATH` 指定的目录）
读取商品并做筛选/排序/分页。完全离线、结果确定 —— 同一组条件永远得到同一份顺序。

## 诚实性

示例目录的 `data_source` 固定为 `demo_catalog`，`disclaimer` 明确写出"演示数据、
价格与店铺不代表真实在售商品"。服务层与前端都会原样展示这两项，**不允许**把
内置目录包装成真实平台库存。真实平台应新增独立的 `ShoppingProvider` 适配器，
并返回自己的 `data_source` 与免责声明。

## 校验

JSON 在加载时用 Pydantic 校验形状：类别必须落在 `ItemCategory` 内、风格/平台引用
必须存在、价格非负、ID 不重复、跳转模板必须是 `https://` 且包含 `{q}` 占位符。
目录写错时在**第一次使用**就报配置错误，而不是把坏数据原样发给前端。
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.errors import ConfigurationError
from app.models.enums import ItemCategory
from app.shopping.base import (
    PlatformOption,
    PricePreset,
    ProductOffer,
    ProviderMeta,
    ShoppingPage,
    ShoppingProvider,
    ShoppingQuery,
    ShoppingSort,
    StyleOption,
)

#: 单次查询允许返回的最大条数。服务层与 schema 都引用它，避免三处各写一个数字。
MAX_LIMIT = 20

#: 目录默认所在位置（与 `catalog.py` 同目录）。
DEFAULT_CATALOG_PATH = Path(__file__).resolve().parent / "data" / "catalog.json"

#: 内置价格区间预设。边界为 0 或 `None` 时前端按"不限"展示。
DEFAULT_PRICE_PRESETS: tuple[PricePreset, ...] = (
    PricePreset(id="under_100", label="¥100 以下", min_price_cents=None, max_price_cents=10000),
    PricePreset(
        id="100_300", label="¥100–300", min_price_cents=10000, max_price_cents=30000
    ),
    PricePreset(
        id="300_600", label="¥300–600", min_price_cents=30000, max_price_cents=60000
    ),
    PricePreset(id="over_600", label="¥600 以上", min_price_cents=60000, max_price_cents=None),
)


class _CatalogStyle(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=24, pattern=r"^[a-z0-9_]+$")
    label: str = Field(min_length=1, max_length=16)


class _CatalogPlatform(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=24, pattern=r"^[a-z0-9_]+$")
    name: str = Field(min_length=1, max_length=24)
    search_url: str = Field(min_length=1, max_length=300)

    @field_validator("search_url")
    @classmethod
    def _validate_template(cls, value: str) -> str:
        if not value.startswith("https://"):
            raise ValueError("search_url 必须是 https:// 地址")
        if "{q}" not in value:
            raise ValueError("search_url 必须包含 {q} 占位符")
        return value


class _CatalogProduct(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=48, pattern=r"^[a-z0-9-]+$")
    title: str = Field(min_length=1, max_length=120)
    category: str
    color: str | None = Field(default=None, max_length=16)
    styles: list[str] = Field(default_factory=list, max_length=8)
    price_cents: int = Field(ge=0, le=100_000_000)
    platform: str
    shop: str = Field(min_length=1, max_length=32)
    search_keyword: str | None = Field(default=None, max_length=120)
    #: 可选商品图。留空 = 没有图（前端显示品类图标），**不**要求目录必须配图。
    image_url: str | None = Field(default=None, max_length=500)

    @field_validator("image_url", mode="before")
    @classmethod
    def _blank_image_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("image_url")
    @classmethod
    def _validate_image_url(cls, value: str | None) -> str | None:
        # 目录是运维自己写的，写错就在**加载时**报出来，而不是让前端显示裂图。
        if value is None:
            return None
        if not value.startswith("https://"):
            raise ValueError("image_url 必须是 https:// 地址")
        return value

    @field_validator("category")
    @classmethod
    def _validate_category(cls, value: str) -> str:
        if value not in ItemCategory.values():
            raise ValueError("类别不在允许范围内")
        return value

    @field_validator("color", mode="before")
    @classmethod
    def _blank_color_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value


class _CatalogDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    schema_version: int = Field(ge=1, le=1)
    provider: str = Field(min_length=1, max_length=48)
    data_source: str = Field(min_length=1, max_length=48)
    disclaimer: str = Field(min_length=1, max_length=500)
    styles: list[_CatalogStyle] = Field(min_length=1, max_length=24)
    platforms: list[_CatalogPlatform] = Field(min_length=1, max_length=12)
    products: list[_CatalogProduct] = Field(max_length=500)

    @model_validator(mode="after")
    def _validate_references(self) -> _CatalogDocument:
        style_ids = [style.id for style in self.styles]
        if len(set(style_ids)) != len(style_ids):
            raise ValueError("风格 id 重复")

        platform_ids = [platform.id for platform in self.platforms]
        if len(set(platform_ids)) != len(platform_ids):
            raise ValueError("平台 id 重复")

        product_ids = [product.id for product in self.products]
        if len(set(product_ids)) != len(product_ids):
            raise ValueError("商品 id 重复")

        known_styles = set(style_ids)
        known_platforms = set(platform_ids)
        for product in self.products:
            if product.platform not in known_platforms:
                raise ValueError(f"商品 {product.id} 引用了未定义的平台")
            if len(set(product.styles)) != len(product.styles):
                raise ValueError(f"商品 {product.id} 的风格重复")
            unknown = set(product.styles) - known_styles
            if unknown:
                raise ValueError(f"商品 {product.id} 引用了未定义的风格")
        return self


class CatalogShoppingProvider:
    """目录 JSON 驱动的 `ShoppingProvider` 实现。"""

    __slots__ = (
        "_data_source",
        "_disclaimer",
        "_meta",
        "_platform_templates",
        "_products",
        "_styles_by_id",
    )

    def __init__(self, document: _CatalogDocument) -> None:
        self._styles_by_id = {style.id: style.label for style in document.styles}
        self._platform_templates = {
            platform.id: platform.search_url for platform in document.platforms
        }
        self._disclaimer = document.disclaimer
        self._data_source = document.data_source
        #: 保留目录顺序：它既是"相关度"打平时的确定性次序，也是运营手动排序的入口。
        self._products = tuple(document.products)
        self._meta = ProviderMeta(
            provider=document.provider,
            data_source=document.data_source,
            disclaimer=document.disclaimer,
            styles=tuple(StyleOption(id=s.id, label=s.label) for s in document.styles),
            platforms=tuple(
                PlatformOption(id=p.id, name=p.name) for p in document.platforms
            ),
            price_presets=DEFAULT_PRICE_PRESETS,
        )

    @classmethod
    def from_file(cls, path: Path) -> CatalogShoppingProvider:
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigurationError("购物目录文件无法读取（SHOPPING_CATALOG_PATH）") from exc
        try:
            document = _CatalogDocument.model_validate(json.loads(raw))
        except (ValueError, json.JSONDecodeError) as exc:
            # 不把目录内容或底层异常文本带给客户端；只说明"目录配置无效"。
            raise ConfigurationError("购物目录配置无效（SHOPPING_CATALOG_PATH）") from exc
        return cls(document)

    @property
    def meta(self) -> ProviderMeta:
        return self._meta

    def search(self, query: ShoppingQuery) -> ShoppingPage:
        terms = _keyword_terms(query.keyword)
        style_filter = (query.style or "").strip() or None
        color_filter = (query.color or "").strip() or None
        platform_filter = (query.platform or "").strip() or None
        category_filter = (query.category or "").strip() or None

        matched: list[tuple[int, int]] = []
        for index, product in enumerate(self._products):
            if category_filter is not None and product.category != category_filter:
                continue
            if style_filter is not None and style_filter not in product.styles:
                continue
            if platform_filter is not None and product.platform != platform_filter:
                continue
            if color_filter is not None and product.color != color_filter:
                continue
            if query.min_price_cents is not None and product.price_cents < query.min_price_cents:
                continue
            if query.max_price_cents is not None and product.price_cents > query.max_price_cents:
                continue
            score = _score(product, terms, self._styles_by_id)
            if terms and score <= 0:
                continue
            matched.append((score, index))

        if terms:
            # 有检索词时"相关度"降序；同分保持目录顺序（index 升序）
            matched.sort(key=lambda pair: (-pair[0], pair[1]))
        if query.sort is ShoppingSort.price_asc:
            matched.sort(key=lambda pair: (self._products[pair[1]].price_cents, pair[1]))
        elif query.sort is ShoppingSort.price_desc:
            matched.sort(key=lambda pair: (-self._products[pair[1]].price_cents, pair[1]))

        total = len(matched)
        limit = max(1, min(int(query.limit), MAX_LIMIT))
        offset = max(0, int(query.offset))
        page = matched[offset : offset + limit]
        items = tuple(self._offer(self._products[index]) for _, index in page)
        return ShoppingPage(items=items, total=total)

    def _offer(self, product: _CatalogProduct) -> ProductOffer:
        template = self._platform_templates[product.platform]
        platform_name = next(
            platform.name for platform in self._meta.platforms if platform.id == product.platform
        )
        keyword = product.search_keyword or product.title
        url = template.replace("{q}", quote(keyword, safe=""))
        return ProductOffer(
            offer_id=product.id,
            title=product.title,
            category=product.category,
            color=product.color,
            style_ids=tuple(product.styles),
            style_labels=tuple(self._styles_by_id[style_id] for style_id in product.styles),
            price_cents=product.price_cents,
            currency="CNY",
            platform=product.platform,
            platform_name=platform_name,
            shop=product.shop,
            url=url,
            image_url=product.image_url,
        )


def _keyword_terms(keyword: str | None) -> tuple[str, ...]:
    if keyword is None:
        return ()
    return tuple(term.casefold() for term in keyword.split() if term)


def _score(product: _CatalogProduct, terms: tuple[str, ...], styles: dict[str, str]) -> int:
    """相关度打分：所有检索词都必须命中（AND），分数只用于排序。

    - 标题命中权重最高（3 分），其次颜色/店铺/风格标签（各 1 分）；
    - 没有检索词时返回 0 且不参与过滤（由调用方判断 `if terms`）。
    """
    if not terms:
        return 0
    title = product.title.casefold()
    color = (product.color or "").casefold()
    shop = product.shop.casefold()
    style_text = " ".join(styles[style_id] for style_id in product.styles).casefold()
    score = 0
    for term in terms:
        hit = False
        if term in title:
            score += 3
            hit = True
        if term in color or term in shop or term in style_text:
            score += 1
            hit = True
        if not hit:
            return 0
    return score


__all__ = ["DEFAULT_CATALOG_PATH", "MAX_LIMIT", "CatalogShoppingProvider", "ShoppingProvider"]
