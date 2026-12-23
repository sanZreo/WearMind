"""拼多多（多多进宝）适配器。

## 用的接口

- 搜索：`pdd.ddk.goods.search`，网关 `https://gw-api.pinduoduo.com/api/router`，
  签名 MD5 大写（官方文档明确**只支持 MD5**）。
- 推广链接（可选）：`pdd.ddk.goods.promotion.url.generate`，按 `goods_sign_list`
  批量生成。配置了 `PDD_DDK_PID` 才调用。

## 商品链接为什么这么绕

多多进宝已经**下线数字 `goods_id`**（改用加密的 `goods_sign`），而商品详情页的
稳定地址是 `mobile.yangkeduo.com/goods.html?goods_id=<数字>`。于是：

| 情况 | 链接来源 |
|---|---|
| 配了 `PDD_DDK_PID` | 调转链接口拿官方推广链接（唯一"一定指向该商品"的来源） |
| 没配 pid，但响应里带数字 `goods_id` | 拼 `goods.html?goods_id=…` |
| 只有 `goods_sign` | **丢弃该商品**，并在 `notes` 说明 |

最后一行是刻意的：`goods_sign` 拼出来的地址我们无法验证它真能打开该商品，
一个点进去 404 的链接比少一条结果糟糕得多。

## 价格口径

筛选与展示都用"最小成团价"（`min_group_price`，单位已是分）。券后价更便宜，
但 `range_list` 的 `range_id=0`（成团价）才是与展示价一致的那个过滤维度 ——
展示一个价、按另一个价过滤，会出现"设了最低价却看到更便宜的商品"。
"""

from __future__ import annotations

import json
import logging
import time

from app.core.config import Settings
from app.shopping.affiliate import (
    STYLE_OPTIONS,
    build_keyword,
    make_offer,
)
from app.shopping.base import (
    PlatformOption,
    ProviderMeta,
    ShoppingPage,
    ShoppingQuery,
    ShoppingSort,
)
from app.shopping.catalog import DEFAULT_PRICE_PRESETS, MAX_LIMIT
from app.shopping.http import UpstreamError, get_json, sign_md5

logger = logging.getLogger("app.shopping.pdd")

SEARCH_METHOD = "pdd.ddk.goods.search"
PROMOTION_METHOD = "pdd.ddk.goods.promotion.url.generate"
DEFAULT_GATEWAY = "https://gw-api.pinduoduo.com/api/router"
PROVIDER_NAME = "pdd-ddk"
DATA_SOURCE = "pdd_ddk_api"

PAGE_SIZE = 20

#: `sort_type`：0 综合、3 价格升序、4 价格降序。
_SORT_TYPES: dict[ShoppingSort, int] = {
    ShoppingSort.relevance: 0,
    ShoppingSort.price_asc: 3,
    ShoppingSort.price_desc: 4,
}

#: `range_list` 的 `range_id=0` = 最小成团价（单位：分）。
_RANGE_ID_GROUP_PRICE = 0

_DISCLAIMER = (
    "商品来自多多进宝商品查询接口的实时返回：标题、价格、店铺与链接均由拼多多提供。"
    "价格为接口返回的最小成团价（不含额外优惠券），可能随活动与库存变化，下单前请以"
    "平台页面为准。风格与颜色只作为检索词参与搜索，平台未返回结构化的风格/颜色字段。"
    "点击将跳转到拼多多商品页。"
)


class PddDdkProvider:
    """拼多多的真实商品搜索。"""

    __slots__ = ("_cache_ttl_s", "_client_id", "_gateway", "_meta", "_pid", "_secret", "_timeout_s")

    def __init__(self, settings: Settings) -> None:
        self._client_id = settings.pdd_ddk_client_id.strip()
        self._secret = settings.pdd_ddk_client_secret.strip()
        self._pid = settings.pdd_ddk_pid.strip()
        self._gateway = settings.pdd_ddk_gateway.strip() or DEFAULT_GATEWAY
        self._timeout_s = settings.shopping_affiliate_timeout_s
        self._cache_ttl_s = float(settings.shopping_affiliate_cache_ttl_s)
        self._meta = ProviderMeta(
            provider=PROVIDER_NAME,
            data_source=DATA_SOURCE,
            disclaimer=_DISCLAIMER,
            styles=STYLE_OPTIONS,
            platforms=(PlatformOption(id="pdd", name="拼多多"),),
            price_presets=DEFAULT_PRICE_PRESETS,
        )

    @property
    def meta(self) -> ProviderMeta:
        return self._meta

    def search(self, query: ShoppingQuery) -> ShoppingPage:
        keyword = build_keyword(query)
        if not keyword:
            return ShoppingPage(
                items=(),
                total=0,
                notes=("请至少输入关键词或选择一个类别，多多进宝不支持无条件浏览。",),
            )

        offset = max(0, int(query.offset))
        page = offset // PAGE_SIZE + 1

        params: dict[str, str] = {
            "type": SEARCH_METHOD,
            "client_id": self._client_id,
            "timestamp": str(int(time.time())),
            "data_type": "JSON",
            "keyword": keyword,
            "page": str(page),
            "page_size": str(PAGE_SIZE),
            "sort_type": str(_SORT_TYPES.get(query.sort, 0)),
        }
        if self._pid:
            params["pid"] = self._pid
        range_item: dict[str, int] = {"range_id": _RANGE_ID_GROUP_PRICE}
        if query.min_price_cents is not None:
            range_item["range_from"] = int(query.min_price_cents)
        if query.max_price_cents is not None:
            range_item["range_to"] = int(query.max_price_cents)
        if len(range_item) > 1:
            params["range_list"] = json.dumps([range_item], separators=(",", ":"))

        params["sign"] = sign_md5(self._secret, params)

        try:
            payload = get_json(
                self._gateway,
                params,
                timeout_s=self._timeout_s,
                cache_ttl_s=self._cache_ttl_s,
                label="pdd",
            )
            root = _response_root(payload, "goods_search_response")
        except UpstreamError as exc:
            return ShoppingPage(items=(), total=0, notes=(f"多多进宝查询未完成：{exc}。",))

        raw_items = root.get("goods_list")
        raw_items = [item for item in raw_items if isinstance(item, dict)] if isinstance(raw_items, list) else []

        notes: list[str] = []
        promotion_urls = self._promotion_urls(raw_items, notes)

        offers = []
        skipped = 0
        for item in raw_items:
            offer = _to_offer(item, requested_category=query.category, promotion_urls=promotion_urls)
            if offer is None:
                skipped += 1
                continue
            offers.append(offer)

        if skipped:
            notes.append(
                f"拼多多有 {skipped} 条商品缺少可验证的商品链接或价格，已跳过"
                "（配置 PDD_DDK_PID 后可通过转链接口补齐链接）。"
            )

        total = _as_int(root.get("total"))
        if total is None:
            total = len(offers)

        start = offset % PAGE_SIZE
        limit = max(1, min(int(query.limit), MAX_LIMIT))
        return ShoppingPage(items=tuple(offers[start : start + limit]), total=total, notes=tuple(notes))

    def _promotion_urls(
        self, items: list[dict[str, object]], notes: list[str]
    ) -> dict[str, str]:
        """批量转链：`goods_sign → 推广链接`。没配 pid 或调用失败时返回空表。"""
        if not self._pid:
            return {}
        signs = [str(item.get("goods_sign")).strip() for item in items if item.get("goods_sign")]
        signs = [sign for sign in signs if sign]
        if not signs:
            return {}

        params: dict[str, str] = {
            "type": PROMOTION_METHOD,
            "client_id": self._client_id,
            "timestamp": str(int(time.time())),
            "data_type": "JSON",
            "pid": self._pid,
            "goods_sign_list": json.dumps(signs, separators=(",", ":")),
        }
        params["sign"] = sign_md5(self._secret, params)

        try:
            payload = get_json(
                self._gateway,
                params,
                timeout_s=self._timeout_s,
                cache_ttl_s=self._cache_ttl_s,
                label="pdd-link",
            )
            root = _response_root(payload, "goods_promotion_url_generate_response")
        except UpstreamError as exc:
            notes.append(f"多多进宝推广链接生成失败（{exc}），已退回商品页链接。")
            return {}

        url_list = root.get("goods_promotion_url_list")
        if not isinstance(url_list, list):
            return {}
        mapping: dict[str, str] = {}
        for entry in url_list:
            if not isinstance(entry, dict):
                continue
            sign = entry.get("goods_sign")
            if not isinstance(sign, str) or not sign.strip():
                continue
            for key in ("mobile_url", "url", "mobile_short_url", "short_url"):
                value = entry.get(key)
                if isinstance(value, str) and value.strip():
                    mapping[sign.strip()] = value.strip()
                    break
        return mapping


def _response_root(payload: dict[str, object], key: str) -> dict[str, object]:
    error = payload.get("error_response")
    if isinstance(error, dict):
        code = error.get("error_code") or error.get("code") or "unknown"
        message = str(error.get("error_msg") or error.get("msg") or "").strip()[:60]
        suffix = f"：{message}" if message else ""
        raise UpstreamError(f"接口返回错误（{code}）{suffix}")
    root = payload.get(key)
    if isinstance(root, dict):
        return root
    raise UpstreamError("响应缺少结果字段")


def _to_offer(
    item: dict[str, object],
    *,
    requested_category: str | None,
    promotion_urls: dict[str, str],
):
    goods_sign = item.get("goods_sign")
    sign = goods_sign.strip() if isinstance(goods_sign, str) else ""
    goods_id = item.get("goods_id")
    numeric_id = str(goods_id).strip() if goods_id not in (None, "") else ""

    url: str | None = None
    if sign and sign in promotion_urls:
        url = promotion_urls[sign]
    elif numeric_id.isdigit():
        url = f"https://mobile.yangkeduo.com/goods.html?goods_id={numeric_id}"
    # 只有 goods_sign 且没有转链结果：不拼链接（见模块 docstring）。

    price_raw = item.get("min_group_price")
    if price_raw in (None, "", 0):
        price_raw = item.get("min_normal_price")

    return make_offer(
        platform_id="pdd",
        platform_name="拼多多",
        raw_id=sign or numeric_id or None,
        title=item.get("goods_name"),
        requested_category=requested_category,
        platform_category=item.get("category_name") or item.get("opt_name"),
        price_cents=_as_cents(price_raw),
        shop=item.get("mall_name"),
        url=url,
        image_url=item.get("goods_thumbnail_url") or item.get("goods_image_url"),
    )


def _as_cents(value: object) -> int | None:
    """多多进宝的金额已经是**分**，不需要再乘 100。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _as_int(value: object) -> int | None:
    return _as_cents(value)


__all__ = ["DATA_SOURCE", "DEFAULT_GATEWAY", "PROVIDER_NAME", "SEARCH_METHOD", "PddDdkProvider"]
