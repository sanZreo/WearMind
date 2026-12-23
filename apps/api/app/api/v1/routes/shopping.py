"""购物平台好物推荐路由（Phase 21）。

端点与语义：

| 端点 | 语义 | 是否写状态 |
|---|---|---|
| `GET /shopping/meta` | 筛选器元信息（风格/平台/价格预设/免责声明/开关） | 否 |
| `POST /shopping/search` | 按关键词/类别/颜色/风格/平台/价格筛选好物 | 否（仅消耗限流配额） |
| `POST /shopping/outfit` | 为一套搭配里的每件衣物找同款好物 | 否（仅消耗限流配额） |
| `GET /shopping/preferences` | 读取我的默认购物筛选 | 否 |
| `PUT /shopping/preferences` | 整体替换我的默认购物筛选 | 是 |
| `GET /shopping/favorites` | 我的收藏（含同类更低价提示） | 否 |
| `POST /shopping/favorites` | 收藏/更新一件好物的快照 | 是 |
| `DELETE /shopping/favorites/{offer_id}` | 取消收藏（幂等） | 是 |

## 安全与边界

- 身份来自 `UserContext`；请求体里没有 user_id / 衣柜 id（`extra="forbid"`）；
- `POST /search` 与 `POST /outfit` 虽然不写库，但会消耗配额、接入真实平台后会产生
  出站请求，因此与 `/recommendations` 一样施加 `Origin` + CSRF 校验与每用户限流；
- 返回的 `url` 由服务层校验为 `https://`；前端外链必须带 `noopener noreferrer`；
- `data_source` / `disclaimer` 随每次响应下发，演示目录不被包装成真实平台库存；
- 总开关关闭时除 `/meta` 外一律 503 `shopping_disabled`（`/meta` 返回 enabled=false
  让前端安静地隐藏入口，而不是报错）。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Response, status

from app.api.deps import (
    RateLimiterDep,
    ShoppingFavoriteRepositoryDep,
    ShoppingPreferenceRepositoryDep,
    ShoppingProviderDep,
    UserContextDep,
    require_csrf,
    require_origin,
)
from app.api.v1.schemas.shopping import (
    SORT_OPTIONS,
    PlatformOptionOut,
    PriceAlertOut,
    PricePresetOut,
    ProductOut,
    ProductStyleOut,
    ShoppingFavoriteCreate,
    ShoppingFavoriteOut,
    ShoppingFavoritesOut,
    ShoppingGroupOut,
    ShoppingMetaOut,
    ShoppingOutfitOut,
    ShoppingOutfitRequest,
    ShoppingPreferencesOut,
    ShoppingPreferencesUpdate,
    ShoppingSearchOut,
    ShoppingSearchRequest,
    StyleOptionOut,
)
from app.core.config import get_settings
from app.core.errors import AppError, ShoppingUnavailable
from app.models.shopping_favorite import ShoppingFavorite
from app.models.shopping_preference import ShoppingPreference
from app.repositories.shopping_favorite_repository import MAX_FAVORITES
from app.services import shopping_service
from app.services.rate_limit import KeyKind, enforce, rate_limit_key
from app.shopping.base import ShoppingQuery
from app.shopping.catalog import MAX_LIMIT

router = APIRouter(prefix="/shopping", tags=["shopping"])

#: 写操作（PUT /preferences）统一要求的依赖：先 Origin，再 CSRF。
_WRITE_DEPENDENCIES = [Depends(require_origin), Depends(require_csrf)]

#: 无状态但会消耗配额的 POST 端点同样要求 Origin + CSRF（与 POST /recommendations 一致）。
_POST_DEPENDENCIES = [Depends(require_origin), Depends(require_csrf)]

_DISABLED_DISCLAIMER = "购物平台好物推荐暂未开放。"


def _ensure_enabled() -> None:
    if not get_settings().shopping_enabled:
        raise ShoppingUnavailable()


def _enforce_user_limit(ctx: UserContextDep, limiter: RateLimiterDep) -> None:
    enforce(limiter.allow(rate_limit_key(KeyKind.shopping_user, user_id=ctx.user_id)))


def _product(view: shopping_service.ProductView) -> ProductOut:
    return ProductOut(
        offer_id=view.offer_id,
        title=view.title,
        category=view.category,
        color=view.color,
        styles=[ProductStyleOut(id=style.id, label=style.label) for style in view.styles],
        price_cents=view.price_cents,
        currency=view.currency,
        platform=view.platform,
        platform_name=view.platform_name,
        shop=view.shop,
        url=view.url,
        reason=view.reason,
        image_url=view.image_url,
    )


def _preferences_out(row: ShoppingPreference | None) -> ShoppingPreferencesOut:
    if row is None:
        return ShoppingPreferencesOut(
            min_price_cents=None,
            max_price_cents=None,
            style=None,
            platform=None,
            updated_at=None,
        )
    return ShoppingPreferencesOut(
        min_price_cents=row.min_price_cents,
        max_price_cents=row.max_price_cents,
        style=row.style,
        platform=row.platform,
        updated_at=row.updated_at,
    )


@router.get(
    "/meta",
    response_model=ShoppingMetaOut,
    summary="购物推荐筛选元信息",
    description=(
        "返回可选风格、购物平台、价格预设、排序方式、条数上限与数据来源免责声明。\n\n"
        "`enabled=false` 表示购物推荐总开关已关闭：前端应隐藏相关入口，而不是把它当成错误。"
    ),
)
def read_meta(response: Response, provider: ShoppingProviderDep) -> ShoppingMetaOut:
    response.headers["Cache-Control"] = "no-store"
    if not get_settings().shopping_enabled:
        return ShoppingMetaOut(
            enabled=False,
            disclaimer=_DISABLED_DISCLAIMER,
            sorts=SORT_OPTIONS,
            max_limit=MAX_LIMIT,
        )
    meta = provider.meta
    return ShoppingMetaOut(
        enabled=True,
        provider=meta.provider,
        data_source=meta.data_source,
        disclaimer=meta.disclaimer,
        styles=[StyleOptionOut(id=entry.id, label=entry.label) for entry in meta.styles],
        platforms=[PlatformOptionOut(id=entry.id, name=entry.name) for entry in meta.platforms],
        price_presets=[
            PricePresetOut(
                id=preset.id,
                label=preset.label,
                min_price_cents=preset.min_price_cents,
                max_price_cents=preset.max_price_cents,
            )
            for preset in meta.price_presets
        ],
        sorts=SORT_OPTIONS,
        max_limit=MAX_LIMIT,
    )


@router.post(
    "/search",
    response_model=ShoppingSearchOut,
    summary="搜索购物平台好物",
    description=(
        "按关键词、类别、颜色、风格、购物平台、价格区间筛选好物，并按指定顺序分页返回。\n\n"
        "- 所有筛选条件都可以省略（不限）；金额单位为**分**；\n"
        "- `style` / `platform` 必须在 `/shopping/meta` 返回的选项内，否则 422；\n"
        "- 当前内置演示目录的 `data_source=demo_catalog`，响应里的 `disclaimer` 必须展示给用户。"
    ),
    responses={
        403: {"description": "Origin 缺失/不在白名单，或 CSRF 令牌无效"},
        422: {"description": "筛选值不合法（例如最低价高于最高价、未知风格/平台）"},
        503: {"description": "购物推荐总开关已关闭"},
    },
    dependencies=_POST_DEPENDENCIES,
)
def search_products(
    payload: ShoppingSearchRequest,
    response: Response,
    ctx: UserContextDep,
    limiter: RateLimiterDep,
    provider: ShoppingProviderDep,
) -> ShoppingSearchOut:
    response.headers["Cache-Control"] = "no-store"
    _ensure_enabled()
    _enforce_user_limit(ctx, limiter)
    shopping_service.validate_filters(provider, style=payload.style, platform=payload.platform)

    query = ShoppingQuery(
        keyword=payload.keyword,
        category=payload.category.value if payload.category else None,
        color=payload.color,
        style=payload.style,
        platform=payload.platform,
        min_price_cents=payload.min_price_cents,
        max_price_cents=payload.max_price_cents,
        sort=payload.sort,
        limit=payload.limit,
        offset=payload.offset,
    )
    result = shopping_service.search(provider, query)
    return ShoppingSearchOut(
        items=[_product(view) for view in result.items],
        total=result.total,
        limit=result.limit,
        offset=result.offset,
        provider=result.meta.provider,
        data_source=result.meta.data_source,
        disclaimer=result.meta.disclaimer,
        notes=list(result.notes),
    )


@router.post(
    "/outfit",
    response_model=ShoppingOutfitOut,
    summary="为搭配中的衣物推荐购物平台好物",
    description=(
        "为搭配里的每件衣物（类别 + 名称 + 可选颜色）在购物平台找同款或同类商品。\n\n"
        "- 每个单品最多返回 `per_category` 条（1–6），跨单品按商品去重；\n"
        "- 严格条件（类别 + 颜色 + 风格 + 平台 + 价格）没有结果时，只放宽**颜色/风格**，\n"
        "  并在该分组 `note` 说明；价格区间与平台始终是硬条件；\n"
        "- 返回内容的 `data_source` / `disclaimer` 与 `/shopping/search` 一致。"
    ),
    responses={
        403: {"description": "Origin 缺失/不在白名单，或 CSRF 令牌无效"},
        422: {"description": "单品为空/超过 10 件，或筛选值不合法"},
        503: {"description": "购物推荐总开关已关闭"},
    },
    dependencies=_POST_DEPENDENCIES,
)
def recommend_for_outfit(
    payload: ShoppingOutfitRequest,
    response: Response,
    ctx: UserContextDep,
    limiter: RateLimiterDep,
    provider: ShoppingProviderDep,
) -> ShoppingOutfitOut:
    response.headers["Cache-Control"] = "no-store"
    _ensure_enabled()
    _enforce_user_limit(ctx, limiter)
    shopping_service.validate_filters(provider, style=payload.style, platform=payload.platform)

    pieces = [
        shopping_service.OutfitPiece(name=item.name, category=item.category.value, color=item.color)
        for item in payload.items
    ]
    result = shopping_service.recommend_for_outfit(
        provider,
        pieces,
        style=payload.style,
        platform=payload.platform,
        min_price_cents=payload.min_price_cents,
        max_price_cents=payload.max_price_cents,
        per_category=payload.per_category,
        sort=payload.sort,
    )
    return ShoppingOutfitOut(
        groups=[
            ShoppingGroupOut(
                category=group.category,
                source_item_name=group.source_item_name,
                color=group.color,
                offers=[_product(view) for view in group.offers],
                note=group.note,
            )
            for group in result.groups
        ],
        style=result.style,
        platform=result.platform,
        min_price_cents=result.min_price_cents,
        max_price_cents=result.max_price_cents,
        per_category=result.per_category,
        provider=result.meta.provider,
        data_source=result.meta.data_source,
        disclaimer=result.meta.disclaimer,
        notes=list(result.notes),
    )


@router.get(
    "/preferences",
    response_model=ShoppingPreferencesOut,
    summary="读取我的购物偏好",
    description="返回默认的价格区间（分）、风格与购物平台。从未保存过时所有字段为 null。",
)
def read_shopping_preferences(
    response: Response, repo: ShoppingPreferenceRepositoryDep
) -> ShoppingPreferencesOut:
    response.headers["Cache-Control"] = "no-store"
    return _preferences_out(repo.get())


@router.put(
    "/preferences",
    response_model=ShoppingPreferencesOut,
    summary="保存/替换我的购物偏好",
    description=(
        "整体替换默认筛选：提交的字段按值覆盖，`null` 表示不限（等于清空该项）。\n\n"
        "`style` / `platform` 必须存在于当前 Provider 元信息内，否则 422；"
        "`min_price_cents` 不得超过 `max_price_cents`。"
    ),
    responses={
        403: {"description": "Origin 缺失/不在白名单，或 CSRF 令牌无效"},
        422: {"description": "价格区间不合法，或风格/平台不在可选范围内"},
        503: {"description": "购物推荐总开关已关闭"},
    },
    dependencies=_WRITE_DEPENDENCIES,
)
def save_shopping_preferences(
    payload: ShoppingPreferencesUpdate,
    response: Response,
    repo: ShoppingPreferenceRepositoryDep,
    provider: ShoppingProviderDep,
) -> ShoppingPreferencesOut:
    response.headers["Cache-Control"] = "no-store"
    _ensure_enabled()
    shopping_service.validate_filters(provider, style=payload.style, platform=payload.platform)
    row = repo.save(
        min_price_cents=payload.min_price_cents,
        max_price_cents=payload.max_price_cents,
        style=payload.style,
        platform=payload.platform,
    )
    return _preferences_out(row)


def _favorite_out(
    row: ShoppingFavorite, alert: shopping_service.PriceAlertView | None
) -> ShoppingFavoriteOut:
    return ShoppingFavoriteOut(
        offer_id=row.offer_id,
        title=row.title,
        category=row.category,
        color=row.color,
        price_cents=row.price_cents,
        currency=row.currency,
        platform=row.platform,
        platform_name=row.platform_name,
        shop=row.shop,
        url=row.url,
        created_at=row.created_at,
        price_alert=(
            PriceAlertOut(
                cheaper_count=alert.cheaper_count,
                best_price_cents=alert.best_price_cents,
                best_platform_name=alert.best_platform_name,
            )
            if alert is not None
            else None
        ),
    )


@router.get(
    "/favorites",
    response_model=ShoppingFavoritesOut,
    summary="我的收藏好物",
    description=(
        "按收藏时间倒序返回收藏的商品快照；每条同时对照当前商品目录给出"
        "**同类且严格更低价**的提示（`price_alert`，没有则为 null）。\n\n"
        "提示只是参考：同类 = 相同类别 + 相同颜色（若收藏时有颜色），"
        "不是同一件商品的实时报价。"
    ),
    responses={503: {"description": "购物推荐总开关已关闭"}},
)
def list_shopping_favorites(
    response: Response,
    repo: ShoppingFavoriteRepositoryDep,
    provider: ShoppingProviderDep,
) -> ShoppingFavoritesOut:
    response.headers["Cache-Control"] = "no-store"
    _ensure_enabled()
    rows = repo.list_all()
    alerts = shopping_service.price_alerts(provider, rows)
    items = [_favorite_out(row, alerts.get(row.offer_id)) for row in rows]
    return ShoppingFavoritesOut(items=items, total=len(items))


@router.post(
    "/favorites",
    response_model=ShoppingFavoriteOut,
    summary="收藏一件好物",
    description=(
        "按 `offer_id` 幂等保存商品快照：重复提交同一件商品会更新快照，不会新增第二条。\n\n"
        "每个用户最多收藏 100 件；超过时返回 409 `favorites_limit_reached`。"
    ),
    responses={
        403: {"description": "Origin 缺失/不在白名单，或 CSRF 令牌无效"},
        409: {"description": "收藏夹已满（最多 100 件）"},
        422: {"description": "快照字段不合法（如链接不是 https）"},
        503: {"description": "购物推荐总开关已关闭"},
    },
    dependencies=_WRITE_DEPENDENCIES,
)
def save_shopping_favorite(
    payload: ShoppingFavoriteCreate,
    response: Response,
    repo: ShoppingFavoriteRepositoryDep,
) -> ShoppingFavoriteOut:
    response.headers["Cache-Control"] = "no-store"
    _ensure_enabled()
    if repo.get(payload.offer_id) is None and repo.count() >= MAX_FAVORITES:
        raise AppError(
            f"收藏夹已满（最多 {MAX_FAVORITES} 件），请先移除一些",
            code="favorites_limit_reached",
            status_code=409,
        )
    row = repo.save(
        offer_id=payload.offer_id,
        title=payload.title,
        category=payload.category.value,
        color=payload.color,
        price_cents=payload.price_cents,
        currency=payload.currency,
        platform=payload.platform,
        platform_name=payload.platform_name,
        shop=payload.shop,
        url=payload.url,
    )
    return _favorite_out(row, None)


@router.delete(
    "/favorites/{offer_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="取消收藏",
    description="幂等：无论此前是否收藏过都返回 204 —— 不泄露「别人是否收藏了它」。",
    responses={
        403: {"description": "Origin 缺失/不在白名单，或 CSRF 令牌无效"},
        503: {"description": "购物推荐总开关已关闭"},
    },
    dependencies=_WRITE_DEPENDENCIES,
)
def remove_shopping_favorite(
    offer_id: Annotated[str, Path(min_length=1, max_length=64)],
    repo: ShoppingFavoriteRepositoryDep,
) -> Response:
    _ensure_enabled()
    repo.delete(offer_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


__all__ = ["router"]
