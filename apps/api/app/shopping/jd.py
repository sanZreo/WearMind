"""京东联盟（宙斯 JOS）适配器。

## 用的接口

`jd.union.open.goods.query`（查询商品及优惠券信息），业务参数放在 `goodsReqDTO`
（一个 JSON 字符串）里，网关默认 `https://router.jd.com/api`，签名 MD5 大写。

## 两个必须说清楚的边界

1. **需要 `access_token`**：京东联盟接口走 JOS 授权，没有令牌只有 app_key 是调不通的。
   令牌由运维从京东联盟/宙斯后台取得后写进 `JD_UNION_ACCESS_TOKEN`；它会过期，
   过期后本适配器的调用会失败并如实出现在 `notes` 里，而不是假装没有商品。
2. **链接是商品页，不是推广链接**：搜索接口返回的 `materialUrl` 是京东商品落地页。
   要带联盟归因需要再调 `jd.union.open.promotion.common.get` 转链 —— 本轮**没有**实现，
   因此这里生成的链接不带推广参数。免责声明里写明了这一点，不含糊。

## 网关与版本号

`router.jd.com/api` + `v=1.0` 是 JOS 联盟接口的常见组合，但不同接入方式（联盟后台
直调 / 宙斯 SDK）给的入口可能不同，所以网关与版本号都做成配置项：接不上时改配置，
不需要改代码。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from app.core.config import Settings
from app.shopping.affiliate import (
    STYLE_OPTIONS,
    build_keyword,
    cents_to_yuan,
    make_offer,
    parse_price_cents,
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

logger = logging.getLogger("app.shopping.jd")

METHOD = "jd.union.open.goods.query"
DEFAULT_GATEWAY = "https://router.jd.com/api"
PROVIDER_NAME = "jd-union"
DATA_SOURCE = "jd_union_api"

PAGE_SIZE = 20

_BEIJING = timezone(timedelta(hours=8))

_DISCLAIMER = (
    "商品来自京东联盟商品查询接口的实时返回：标题、价格、店铺与链接均由京东提供。"
    "价格为接口返回的京东价，可能随优惠与库存变化，下单前请以平台页面为准。"
    "风格与颜色只作为检索词参与搜索，平台未返回结构化的风格/颜色字段。"
    "点击将跳转到京东商品页（当前未接入联盟转链，链接不带推广参数）。"
)


class JdUnionProvider:
    """京东的真实商品搜索。"""

    __slots__ = (
        "_access_token",
        "_app_key",
        "_cache_ttl_s",
        "_gateway",
        "_meta",
        "_pid",
        "_secret",
        "_timeout_s",
        "_version",
    )

    def __init__(self, settings: Settings) -> None:
        self._app_key = settings.jd_union_app_key.strip()
        self._secret = settings.jd_union_app_secret.strip()
        self._access_token = settings.jd_union_access_token.strip()
        self._pid = settings.jd_union_pid.strip()
        self._gateway = settings.jd_union_gateway.strip() or DEFAULT_GATEWAY
        self._version = settings.jd_union_version.strip() or "1.0"
        self._timeout_s = settings.shopping_affiliate_timeout_s
        self._cache_ttl_s = float(settings.shopping_affiliate_cache_ttl_s)
        self._meta = ProviderMeta(
            provider=PROVIDER_NAME,
            data_source=DATA_SOURCE,
            disclaimer=_DISCLAIMER,
            styles=STYLE_OPTIONS,
            platforms=(PlatformOption(id="jd", name="京东"),),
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
                notes=("请至少输入关键词或选择一个类别，京东联盟不支持无条件浏览。",),
            )

        offset = max(0, int(query.offset))
        page_index = offset // PAGE_SIZE + 1

        goods_req: dict[str, object] = {
            "keyword": keyword,
            "pageIndex": page_index,
            "pageSize": PAGE_SIZE,
        }
        if query.min_price_cents is not None:
            goods_req["pricefrom"] = cents_to_yuan(query.min_price_cents)
        if query.max_price_cents is not None:
            goods_req["priceto"] = cents_to_yuan(query.max_price_cents)
        if query.sort is ShoppingSort.price_asc:
            goods_req["sortName"] = "price"
            goods_req["sort"] = "asc"
        elif query.sort is ShoppingSort.price_desc:
            goods_req["sortName"] = "price"
            goods_req["sort"] = "desc"
        if self._pid:
            goods_req["pid"] = self._pid

        params: dict[str, str] = {
            "method": METHOD,
            "app_key": self._app_key,
            "access_token": self._access_token,
            "timestamp": datetime.now(_BEIJING).strftime("%Y-%m-%d %H:%M:%S"),
            "format": "json",
            "v": self._version,
            "sign_method": "md5",
            # 业务参数整体是一个 JSON 字符串：签名时按**原字符串**参与，
            # 不解析、不重排（京东侧按收到的字符串验签）。
            "goodsReqDTO": json.dumps(goods_req, ensure_ascii=False, separators=(",", ":")),
        }
        params["sign"] = sign_md5(self._secret, params)

        try:
            payload = get_json(
                self._gateway,
                params,
                timeout_s=self._timeout_s,
                cache_ttl_s=self._cache_ttl_s,
                label="jd",
            )
            result = _result(payload)
        except UpstreamError as exc:
            return ShoppingPage(items=(), total=0, notes=(f"京东联盟查询未完成：{exc}。",))

        raw_items = result.get("data")
        raw_items = [item for item in raw_items if isinstance(item, dict)] if isinstance(raw_items, list) else []

        offers = []
        skipped = 0
        for item in raw_items:
            offer = _to_offer(item, requested_category=query.category)
            if offer is None:
                skipped += 1
                continue
            offers.append(offer)

        notes: list[str] = []
        if skipped:
            notes.append(f"京东联盟有 {skipped} 条商品缺少价格或商品链接，已跳过。")

        total = _as_int(result.get("totalCount"))
        if total is None:
            total = len(offers)

        start = offset % PAGE_SIZE
        limit = max(1, min(int(query.limit), MAX_LIMIT))
        return ShoppingPage(items=tuple(offers[start : start + limit]), total=total, notes=tuple(notes))


def _result(payload: dict[str, object]) -> dict[str, object]:
    error = payload.get("error_response")
    if isinstance(error, dict):
        code = error.get("code") or "unknown"
        message = str(error.get("zh_desc") or error.get("msg") or "").strip()[:60]
        suffix = f"：{message}" if message else ""
        raise UpstreamError(f"接口返回错误（{code}）{suffix}")

    root = payload.get("jd_union_open_goods_query_response")
    if not isinstance(root, dict):
        raise UpstreamError("响应缺少结果字段")

    result = root.get("result")
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except json.JSONDecodeError as exc:
            raise UpstreamError("结果字段不是合法 JSON") from exc
    if not isinstance(result, dict):
        raise UpstreamError("结果字段形状不符")

    code = result.get("code")
    if code not in (None, "0", 0):
        message = str(result.get("message") or "").strip()[:60]
        suffix = f"：{message}" if message else ""
        raise UpstreamError(f"接口返回错误（{code}）{suffix}")
    return result


def _to_offer(item: dict[str, object], *, requested_category: str | None):
    sku_id = item.get("skuId") or item.get("skuid")
    price_info = item.get("priceInfo")
    price_info = price_info if isinstance(price_info, dict) else {}
    shop_info = item.get("shopInfo")
    shop_info = shop_info if isinstance(shop_info, dict) else {}
    category_info = item.get("categoryInfo")
    category_info = category_info if isinstance(category_info, dict) else {}

    # 展示价与筛选口径保持一致：都用 `priceInfo.price`（京东价）。
    # `lowestCouponPrice` 更便宜，但它不是 `pricefrom/priceto` 过滤的那个字段 ——
    # 用它展示会出现"明明设了最低价 100，结果列表里有 80"的矛盾。
    price_raw = price_info.get("price")
    if price_raw in (None, "", 0):
        price_raw = price_info.get("lowestPrice")

    url = _product_url(item.get("materialUrl"), sku_id)
    platform_category = (
        category_info.get("cid3Name") or category_info.get("cid2Name") or category_info.get("cid1Name")
    )

    image_info = item.get("imageInfo")
    image_url: object = None
    if isinstance(image_info, dict):
        image_list = image_info.get("imageList")
        if isinstance(image_list, list):
            for entry in image_list:
                if isinstance(entry, dict) and isinstance(entry.get("url"), str) and entry["url"].strip():
                    image_url = entry["url"]
                    break

    return make_offer(
        platform_id="jd",
        platform_name="京东",
        raw_id=sku_id,
        title=item.get("skuName"),
        requested_category=requested_category,
        platform_category=platform_category,
        price_cents=parse_price_cents(price_raw),
        shop=shop_info.get("shopName"),
        url=url,
        image_url=image_url,
    )


def _product_url(material_url: object, sku_id: object) -> str | None:
    """优先用接口给的落地页；它常写成 `item.jd.com/xxx.html`（无协议）。"""
    if isinstance(material_url, str) and material_url.strip():
        text = material_url.strip()
        if text.startswith("//"):
            return f"https:{text}"
        if text.startswith(("item.jd.com", "npcitem.jd.hk")):
            return f"https://{text}"
        return text
    if sku_id is not None and str(sku_id).strip():
        return f"https://item.jd.com/{str(sku_id).strip()}.html"
    return None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


__all__ = ["DATA_SOURCE", "DEFAULT_GATEWAY", "METHOD", "PROVIDER_NAME", "JdUnionProvider"]
