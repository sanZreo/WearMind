"""多平台聚合适配器。

单个平台适配器只回答"我这家有什么"。用户要的是"符合条件的**所有**已接入平台
里有什么"，于是这里做三件事：

1. **扇出**：把同一组条件同时发给已接入的平台（平台筛选指定了某一家时只发那家）；
2. **合并**：按 offer_id 去重，按用户选的排序规则合成一个列表；
3. **如实记账**：任何一个平台没查成，都写进 `notes`，**不**用"其它平台的结果"
   悄悄掩盖它 —— 用户看到"京东没有商品"和"京东接口超时"需要做出的决定完全不同。

## 相关度怎么合并

平台各自的相关度不可比（淘宝的综合排序和拼多多的综合排序不是一回事），所以
`relevance` 采用**轮转合并**：各家按自己的顺序逐条交替出现。这样做的好处是
确定且可解释 —— 既不让某个平台因为"排第一"就刷屏，也不会假装我们算出了跨平台
相关度。价格排序则是确定的全局排序（价格相同按平台接入顺序）。

## 分页

每家只取第一页（`MAX_LIMIT` 条），合并后在本地按 `offset` / `limit` 切。
`total` 是各家接口回报的总数之和 —— 它是"各平台说它们有多少"，不是"我们抓到多少"，
前端把它当作上限参考而不是精确计数。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from app.shopping.base import (
    PlatformOption,
    ProductOffer,
    ProviderMeta,
    ShoppingPage,
    ShoppingProvider,
    ShoppingQuery,
    ShoppingSort,
    StyleOption,
)
from app.shopping.catalog import DEFAULT_PRICE_PRESETS, MAX_LIMIT

PROVIDER_NAME = "affiliate-union"
DATA_SOURCE = "affiliate_api"

_UNCONFIGURED_DISCLAIMER = (
    "尚未配置任何购物平台联盟密钥，因此这里不会展示任何商品 —— "
    "没有真实数据时宁可空着，也不拿示例商品冒充真实库存。"
)


class CompositeShoppingProvider:
    """把若干个平台适配器聚合成一个 `ShoppingProvider`。"""

    __slots__ = ("_by_platform", "_meta", "_providers")

    def __init__(self, providers: Sequence[ShoppingProvider]) -> None:
        if not providers:
            raise ValueError("聚合适配器至少需要一个平台适配器")
        self._providers = tuple(providers)

        by_platform: dict[str, ShoppingProvider] = {}
        for provider in self._providers:
            for platform in provider.meta.platforms:
                by_platform.setdefault(platform.id, provider)
        self._by_platform = by_platform

        platforms: list[PlatformOption] = []
        styles: list[StyleOption] = []
        seen_platforms: set[str] = set()
        seen_styles: set[str] = set()
        for provider in self._providers:
            for platform in provider.meta.platforms:
                if platform.id not in seen_platforms:
                    seen_platforms.add(platform.id)
                    platforms.append(platform)
            for style in provider.meta.styles:
                if style.id not in seen_styles:
                    seen_styles.add(style.id)
                    styles.append(style)

        names = "、".join(platform.name for platform in platforms)
        disclaimer = " ".join(
            dict.fromkeys(
                [f"当前已接入的真实购物平台：{names}。"]
                + [provider.meta.disclaimer for provider in self._providers]
            )
        )
        self._meta = ProviderMeta(
            provider=PROVIDER_NAME,
            data_source=DATA_SOURCE,
            disclaimer=disclaimer,
            styles=tuple(styles),
            platforms=tuple(platforms),
            price_presets=DEFAULT_PRICE_PRESETS,
        )

    @property
    def meta(self) -> ProviderMeta:
        return self._meta

    def search(self, query: ShoppingQuery) -> ShoppingPage:
        if query.platform:
            provider = self._by_platform.get(query.platform)
            targets: tuple[ShoppingProvider, ...] = (provider,) if provider is not None else ()
        else:
            targets = self._providers

        if not targets:
            return ShoppingPage(items=(), total=0, notes=("所选平台当前没有接入。",))

        # 每家都只取第一页：平台筛选条件已经下发，分页在本地合并后统一处理。
        sub_query = replace(query, platform=None, limit=MAX_LIMIT, offset=0)

        pages: list[ShoppingPage] = []
        notes: list[str] = []
        for provider in targets:
            page = provider.search(sub_query)
            pages.append(page)
            notes.extend(page.notes)

        merged = _merge([list(page.items) for page in pages], sort=query.sort)
        total = sum(max(0, page.total) for page in pages)

        offset = max(0, int(query.offset))
        limit = max(1, min(int(query.limit), MAX_LIMIT))
        return ShoppingPage(
            items=tuple(merged[offset : offset + limit]),
            total=total,
            notes=tuple(dict.fromkeys(notes)),
        )


def _merge(lists: Sequence[Sequence[ProductOffer]], *, sort: ShoppingSort) -> list[ProductOffer]:
    seen: set[str] = set()
    unique_lists: list[list[ProductOffer]] = []
    for offers in lists:
        kept: list[ProductOffer] = []
        for offer in offers:
            if offer.offer_id in seen:
                continue
            seen.add(offer.offer_id)
            kept.append(offer)
        unique_lists.append(kept)

    if sort is ShoppingSort.price_asc:
        merged = [offer for offers in unique_lists for offer in offers]
        merged.sort(key=lambda offer: offer.price_cents)  # 稳定排序：同价保持平台接入顺序
        return merged
    if sort is ShoppingSort.price_desc:
        merged = [offer for offers in unique_lists for offer in offers]
        merged.sort(key=lambda offer: -offer.price_cents)
        return merged

    return _round_robin(unique_lists)


def _round_robin(lists: Sequence[Sequence[ProductOffer]]) -> list[ProductOffer]:
    merged: list[ProductOffer] = []
    index = 0
    while True:
        added = False
        for offers in lists:
            if index < len(offers):
                merged.append(offers[index])
                added = True
        if not added:
            return merged
        index += 1


class UnconfiguredShoppingProvider:
    """一个平台都没配时的占位：如实说"没有数据"，而不是退回示例目录。

    只有 `SHOPPING_DEMO_FALLBACK=false` 时才会用到。空态的代价是页面没有任何结果，
    好处是任何人看到空列表时都知道"该去配密钥了"，而不是"今天没有好货"。
    """

    __slots__ = ("_meta",)

    def __init__(self) -> None:
        self._meta = ProviderMeta(
            provider=PROVIDER_NAME,
            data_source="not_configured",
            disclaimer=_UNCONFIGURED_DISCLAIMER,
            styles=(),
            platforms=(),
            price_presets=DEFAULT_PRICE_PRESETS,
        )

    @property
    def meta(self) -> ProviderMeta:
        return self._meta

    def search(self, query: ShoppingQuery) -> ShoppingPage:
        return ShoppingPage(
            items=(),
            total=0,
            notes=("尚未配置任何购物平台联盟密钥，无法搜索真实商品。",),
        )


__all__ = [
    "DATA_SOURCE",
    "PROVIDER_NAME",
    "CompositeShoppingProvider",
    "UnconfiguredShoppingProvider",
]
