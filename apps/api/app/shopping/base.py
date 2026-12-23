"""购物平台接入协议（Phase 21）。

## 为什么先定义协议，而不是直接写死一个"示例商城"

购物平台是**外部依赖**：不同平台的接口、鉴权、字段、限流完全不同，而且随时会变。
如果把某个平台的调用直接写进路由或服务，后续接第二个平台就要改推荐逻辑、改 schema、
改前端 —— 这正是一个"接口"应该挡住的事。

因此这里只规定三件事：

1. `ShoppingQuery`：一次查询的**形状**（筛选条件、排序、分页）—— 与平台无关；
2. `ProductOffer`：一条商品报名的**最小字段集**（平台、标题、价格、跳转地址等）——
   平台适配器负责把自家字段映射成它；
3. `ShoppingProvider`：适配器需要实现的能力（元信息 + 搜索）。

## 内置实现与真实平台的关系

内置 `CatalogShoppingProvider` 读取一份打包好的 JSON 目录（默认是示例商品），
完全离线、结果确定，用于演示与测试；**它如实标注 `data_source="demo_catalog"`**，
不会冒充真实平台数据。接入真实平台时，新增一个实现 `ShoppingProvider` 的适配器，
在 `factory.py` 里按配置选择即可，服务层、路由、前端都不用改。

## 边界约定

- Provider **不**读用户身份、**不**写库、**不**修改查询 —— 它只是"给定条件，返回列表"；
- Provider 返回的 `url` 只能是 `http://` 或 `https://` 的外部地址，由服务层校验；
- Provider 不返回用户数据给任何外部平台：搜索词只由目录/穿搭类别等非身份信息构成。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class ShoppingSort(StrEnum):
    """搜索结果排序。只有三种确定性的顺序，没有"综合推荐"这种不可解释的排序。"""

    relevance = "relevance"
    price_asc = "price_asc"
    price_desc = "price_desc"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


SORT_LABELS: dict[str, str] = {
    ShoppingSort.relevance.value: "综合相关度",
    ShoppingSort.price_asc.value: "价格从低到高",
    ShoppingSort.price_desc.value: "价格从高到低",
}


@dataclass(frozen=True)
class StyleOption:
    id: str
    label: str


@dataclass(frozen=True)
class PlatformOption:
    id: str
    name: str


@dataclass(frozen=True)
class PricePreset:
    """价格区间预设（金额单位为分，`None` 表示该端不设限）。"""

    id: str
    label: str
    min_price_cents: int | None
    max_price_cents: int | None


@dataclass(frozen=True)
class ShoppingQuery:
    """一次商品查询。所有字段都是可选的"收窄条件"，缺省表示不限。"""

    keyword: str | None = None
    category: str | None = None
    color: str | None = None
    style: str | None = None
    platform: str | None = None
    min_price_cents: int | None = None
    max_price_cents: int | None = None
    sort: ShoppingSort = ShoppingSort.relevance
    limit: int = 8
    offset: int = 0


@dataclass(frozen=True)
class ProductOffer:
    """平台适配器返回的一条商品信息。

    金额一律用**整数分**，不用浮点数：`199.00` 在二进制浮点里无法精确表示，
    聚合/比较时会出现"199.00 比 199.00 大"之外的更多意外。展示层再换算成元。
    """

    offer_id: str
    title: str
    category: str
    color: str | None
    style_ids: tuple[str, ...]
    style_labels: tuple[str, ...]
    price_cents: int
    currency: str
    platform: str
    platform_name: str
    shop: str
    url: str
    #: 商品主图地址（仅 https，或平台给的无协议 `//host/...` 补成 https）。
    #: 平台没给图时为 `None` —— **不**用占位图冒充商品图。前端据此决定显示图片还是品类图标。
    image_url: str | None = None


@dataclass(frozen=True)
class ShoppingPage:
    """一页搜索结果。

    `total` 是**过滤后、分页前**的总条数；`items` 只包含当前页。

    `notes` 是**如实说明**：某个平台这一轮没查成（超时、限流、密钥失效）、
    或某些商品因为拿不到可验证的链接而被跳过，都要写在这里。静默返回更少的
    结果会让用户以为"这个平台没有货"，而真实原因可能是接口挂了 —— 两者处置
    完全不同。内置目录永远返回空元组。
    """

    items: tuple[ProductOffer, ...]
    total: int
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProviderMeta:
    """前端筛选器需要的全部选项，一次返回，前端不抄常量。"""

    provider: str
    data_source: str
    disclaimer: str
    styles: tuple[StyleOption, ...]
    platforms: tuple[PlatformOption, ...]
    price_presets: tuple[PricePreset, ...]


class ShoppingProvider(Protocol):
    """购物平台适配器接口。"""

    @property
    def meta(self) -> ProviderMeta:
        """目录元信息（风格/平台/价格预设/免责声明）。"""
        ...

    def search(self, query: ShoppingQuery) -> ShoppingPage:
        """按条件筛选、排序、分页。不得访问网络以外的副作用，不得修改查询。"""
        ...
