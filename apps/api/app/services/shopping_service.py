"""购物平台好物推荐服务（Phase 21）。

服务层只做三件事，全部与具体平台无关：

1. **校验与过滤**：把风格/平台取值对照 Provider 元信息校验，未知取值返回 422；
2. **结果整形**：把 `ProductOffer` 转成前端展示所需的形状，并校验跳转地址协议
   （只允许 https，避免目录里混进 `javascript:` 等危险链接）；
3. **穿搭同款推荐**：为搭配里的每件衣物（类别 + 颜色）在购物平台找同类商品；
   严格条件下没有结果时**只放宽颜色/风格**，绝不放宽用户明确设置的价格与平台。

## 为什么不调用在线模型

购物推荐是"按条件检索"而不是"审美判断"：类别、颜色、风格、价格、平台都是结构化
条件，确定性筛选已经足够，且可复现、可解释、不把用户数据发给任何外部模型。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from app.core.errors import AppError, ConfigurationError
from app.shopping.base import (
    ProductOffer,
    ProviderMeta,
    ShoppingPage,
    ShoppingProvider,
    ShoppingQuery,
    ShoppingSort,
)
from app.shopping.catalog import MAX_LIMIT

if TYPE_CHECKING:
    from app.models.shopping_favorite import ShoppingFavorite

#: 衣物品类的中文标签。与前端 `ITEM_CATEGORIES` 展示保持一致；
#: 只用于拼接理由文案，不参与任何判断。
_CATEGORY_LABELS: dict[str, str] = {
    "top": "上装",
    "bottom": "下装",
    "outerwear": "外套",
    "dress": "连衣裙",
    "shoes": "鞋",
    "accessory": "配饰",
    "other": "其他",
}

#: 单次穿搭同款推荐最多接受的单品数（与一次穿搭最多件数一致）。
MAX_OUTFIT_PIECES = 10


@dataclass(frozen=True)
class OutfitPiece:
    name: str
    category: str
    color: str | None


@dataclass(frozen=True)
class ProductStyleView:
    id: str
    label: str


@dataclass(frozen=True)
class ProductView:
    offer_id: str
    title: str
    category: str
    color: str | None
    styles: tuple[ProductStyleView, ...]
    price_cents: int
    currency: str
    platform: str
    platform_name: str
    shop: str
    url: str
    reason: str | None = None
    #: 商品主图（仅 https）；平台没给图时为 None，前端显示品类图标。
    image_url: str | None = None


@dataclass(frozen=True)
class SearchView:
    items: tuple[ProductView, ...]
    total: int
    limit: int
    offset: int
    meta: ProviderMeta
    #: Provider 如实交代的说明（某个平台没查成、某些商品因缺链接被跳过……）。
    #: 必须**原样**交给前端展示：静默少给结果，用户只会以为"这个平台没有货"。
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class OutfitGroupView:
    category: str
    source_item_name: str
    color: str | None
    offers: tuple[ProductView, ...]
    note: str | None


@dataclass(frozen=True)
class OutfitRecommendationView:
    groups: tuple[OutfitGroupView, ...]
    meta: ProviderMeta
    style: str | None
    platform: str | None
    min_price_cents: int | None
    max_price_cents: int | None
    per_category: int
    #: 本次同款推荐过程中所有分组收集到的 Provider 说明（去重、保持出现顺序）。
    notes: tuple[str, ...] = ()


def _invalid_filter(reason: str, message: str) -> AppError:
    return AppError(
        message,
        code="validation_error",
        status_code=422,
        details={"reason": reason},
    )


def validate_filters(
    provider: ShoppingProvider,
    *,
    style: str | None,
    platform: str | None,
) -> None:
    """校验风格/平台是否在 Provider 元信息内。未知取值直接 422，不静默返回空结果。

    静默返回空列表会让用户以为"没有商品"，而真实原因是筛选值拼错或已下线 ——
    两者的处置完全不同。
    """
    meta = provider.meta
    if style is not None and style not in {entry.id for entry in meta.styles}:
        raise _invalid_filter("unknown_style", "所选风格暂不支持")
    if platform is not None and platform not in {entry.id for entry in meta.platforms}:
        raise _invalid_filter("unknown_platform", "所选购物平台暂不支持")


def _validate_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ConfigurationError("购物目录返回了无效的商品链接（仅允许 https://）")
    return url


def _safe_image_url(url: str | None) -> str | None:
    """图片地址只放行 `https://`；不合规就当作"没有图"。

    与商品链接不同，这里**不**抛错：图片是加分项，为一张图让整次搜索 500 是本末倒置；
    而把 `http://` 或 `javascript:` 原样下发到页面则是把风险留给了浏览器。
    """
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    return url


def _to_view(offer: ProductOffer, *, reason: str | None = None) -> ProductView:
    if len(offer.style_ids) != len(offer.style_labels):  # pragma: no cover - 适配器契约
        raise ConfigurationError("购物目录的风格映射不一致")
    styles = tuple(
        ProductStyleView(id=style_id, label=label)
        for style_id, label in zip(offer.style_ids, offer.style_labels, strict=True)
    )
    return ProductView(
        offer_id=offer.offer_id,
        title=offer.title,
        category=offer.category,
        color=offer.color,
        styles=styles,
        price_cents=offer.price_cents,
        currency=offer.currency,
        platform=offer.platform,
        platform_name=offer.platform_name,
        shop=offer.shop,
        url=_validate_url(offer.url),
        reason=reason,
        image_url=_safe_image_url(offer.image_url),
    )


def search(provider: ShoppingProvider, query: ShoppingQuery) -> SearchView:
    page = provider.search(query)
    return SearchView(
        items=tuple(_to_view(offer) for offer in page.items),
        total=page.total,
        limit=query.limit,
        offset=query.offset,
        meta=provider.meta,
        notes=page.notes,
    )


def recommend_for_outfit(
    provider: ShoppingProvider,
    pieces: list[OutfitPiece],
    *,
    style: str | None,
    platform: str | None,
    min_price_cents: int | None,
    max_price_cents: int | None,
    per_category: int,
    sort: ShoppingSort = ShoppingSort.relevance,
) -> OutfitRecommendationView:
    """为搭配中的每件衣物推荐购物平台商品。

    每个单品最多返回 `per_category` 条；跨单品按 `offer_id` 去重（同一件商品不重复
    占两个位置）。严格条件无结果时按"去颜色 → 去风格 → 两者都去"的顺序放宽，
    并在分组 `note` 里如实说明放宽了什么；**价格区间与平台始终是硬条件**。
    """
    seen: set[str] = set()
    groups: list[OutfitGroupView] = []
    collected_notes: list[str] = []

    for piece in pieces:
        attempts = _relaxation_attempts(piece.color, style)
        chosen: list[ProductOffer] = []
        used_color: str | None = None
        used_style: str | None = None
        note: str | None = None
        upstream_failed = False

        for attempt_color, attempt_style in attempts:
            query = ShoppingQuery(
                category=piece.category,
                color=attempt_color,
                style=attempt_style,
                platform=platform,
                min_price_cents=min_price_cents,
                max_price_cents=max_price_cents,
                sort=sort,
                # 去重会吃掉一部分结果：多取几条补偿，但不超过上限
                limit=min(MAX_LIMIT, per_category + len(seen)),
                offset=0,
            )
            page = provider.search(query)
            collected_notes.extend(page.notes)
            if not page.items and page.notes:
                # 上游这一轮没查成（超时 / 限流 / 密钥失效）：放宽条件再查一遍只会把
                # 同一次失败重复四遍，而"暂无符合条件的商品"这句话就成了假话。
                upstream_failed = True
                break
            fresh = [offer for offer in page.items if offer.offer_id not in seen]
            if fresh:
                chosen = fresh[:per_category]
                used_color = attempt_color
                used_style = attempt_style
                dropped: list[str] = []
                if piece.color and attempt_color is None:
                    dropped.append("颜色")
                if style and attempt_style is None:
                    dropped.append("风格")
                if dropped:
                    note = f"严格条件下没有结果，已放宽{'与'.join(dropped)}筛选。"
                break

        if not chosen:
            note = (
                "购物平台查询未完成，详见页面下方的说明。"
                if upstream_failed
                else "暂无符合条件的商品，可放宽价格区间或切换购物平台。"
            )
            groups.append(
                OutfitGroupView(
                    category=piece.category,
                    source_item_name=piece.name,
                    color=piece.color,
                    offers=(),
                    note=note,
                )
            )
            continue

        reason = _match_reason(piece.category, used_color, used_style, provider.meta)
        offers = []
        for offer in chosen:
            seen.add(offer.offer_id)
            offers.append(_to_view(offer, reason=reason))
        groups.append(
            OutfitGroupView(
                category=piece.category,
                source_item_name=piece.name,
                color=piece.color,
                offers=tuple(offers),
                note=note,
            )
        )

    return OutfitRecommendationView(
        groups=tuple(groups),
        meta=provider.meta,
        style=style,
        platform=platform,
        min_price_cents=min_price_cents,
        max_price_cents=max_price_cents,
        per_category=per_category,
        notes=tuple(dict.fromkeys(collected_notes)),
    )


def _relaxation_attempts(color: str | None, style: str | None) -> list[tuple[str | None, str | None]]:
    """严格 → 放宽的尝试顺序（去重，保持确定性）。"""
    attempts: list[tuple[str | None, str | None]] = [(color, style)]
    candidates = [
        (None, style) if color else None,
        (color, None) if style else None,
        (None, None) if (color and style) else None,
    ]
    for candidate in candidates:
        if candidate is not None and candidate not in attempts:
            attempts.append(candidate)
    return attempts


def _match_reason(
    category: str,
    color: str | None,
    style: str | None,
    meta: ProviderMeta,
) -> str:
    parts = [_CATEGORY_LABELS.get(category, category)]
    if color:
        parts.append(color)
    if style:
        label = next((entry.label for entry in meta.styles if entry.id == style), style)
        parts.append(f"{label}风格")
    return "匹配：" + " · ".join(parts)


# ---------------------------------------------------------------------------
# Phase 24：收藏与比价
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PriceAlertView:
    cheaper_count: int
    best_price_cents: int
    best_platform_name: str


@dataclass(frozen=True)
class FavoriteView:
    offer_id: str
    title: str
    category: str
    color: str | None
    price_cents: int
    currency: str
    platform: str
    platform_name: str
    shop: str
    url: str
    created_at: datetime
    price_alert: PriceAlertView | None = None


def price_alerts(
    provider: ShoppingProvider, favorites: list[ShoppingFavorite]
) -> dict[str, PriceAlertView]:
    """对照当前商品目录，为每条收藏找出"同类且严格更便宜"的商品。

    "同类"= 相同类别，且收藏时有颜色时相同颜色；跨平台比较，不限于收藏时的平台。
    只取严格更低价（`max_price_cents = 收藏价 - 1`），所以收藏价本身不会被当成
    更低价报出来。同一组条件在本次调用里只查一次 Provider；查询失败时由调用方
    决定如何降级（本函数让异常上抛，不静默编一个"更低价"）。
    """
    cache: dict[tuple[str, str | None, int], ShoppingPage] = {}
    alerts: dict[str, PriceAlertView] = {}
    for row in favorites:
        price = int(row.price_cents)
        if price <= 0:
            continue
        key = (row.category, row.color, price - 1)
        page = cache.get(key)
        if page is None:
            page = provider.search(
                ShoppingQuery(
                    category=row.category,
                    color=row.color,
                    max_price_cents=price - 1,
                    sort=ShoppingSort.price_asc,
                    limit=1,
                    offset=0,
                )
            )
            cache[key] = page
        if page.total > 0 and page.items:
            best = page.items[0]
            alerts[row.offer_id] = PriceAlertView(
                cheaper_count=page.total,
                best_price_cents=best.price_cents,
                best_platform_name=best.platform_name,
            )
    return alerts
