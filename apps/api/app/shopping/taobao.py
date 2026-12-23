"""淘宝联盟（淘宝客）适配器。

## 用的接口

`taobao.tbk.dg.material.optional.upgrade`（淘宝客-推广者-物料搜索升级版），
网关 `https://eco.taobao.com/router/rest`，签名 MD5。

选"升级版"而不是老版 `taobao.tbk.dg.material.optional` 的原因：升级版的请求参数表
里明确有 `start_price` / `end_price`（预估到手价范围）与 `is_tmall`，而价格区间是
本项目承诺的**硬条件**，必须由平台侧过滤。

## 必须如实交代的三件事

1. **价格口径**：筛选与展示都用"预估到手价"（`final_promotion_price`，缺失时退回
   `zk_final_price`）。平台随时可能改价，界面上的免责声明已经写明这一点。
2. **推广链接可能缺失**：官方文档写明——按标题搜索且**只搜出一条**结果时，需要
   "消费者比价场景 ID2 权限"，否则不返回推广链接与商品 ID。拿不到链接的商品
   **直接丢弃**并在 `notes` 里说明数量，绝不拿一个"搜索页链接"冒充商品链接。
3. **天猫不是独立平台**：淘宝与天猫共用一个适配器，`is_tmall=true` 只在用户明确选
   "天猫"时下发；选"淘宝"时不限制，接口仍可能返回天猫商品 —— 那时商品会被如实
   标成"天猫"，而不是假装它是淘宝店铺。

## 字段映射

新商品 ID 升级后响应是**嵌套**结构（`item_basic_info` / `price_promotion_info` /
`publish_info`），老结构是**扁平**的。两种都解析：平台升级字段时不需要我们跟着改。
"""

from __future__ import annotations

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

logger = logging.getLogger("app.shopping.taobao")

METHOD = "taobao.tbk.dg.material.optional.upgrade"
DEFAULT_GATEWAY = "https://eco.taobao.com/router/rest"
PROVIDER_NAME = "taobao-union"
DATA_SOURCE = "taobao_union_api"

#: 单页条数。接口上限 100，我们只需要一页 20 条（与全局 MAX_LIMIT 一致）。
PAGE_SIZE = 20

#: 淘宝要求 timestamp 为 GMT+8 的 `yyyy-MM-dd HH:mm:ss`，且与服务端误差 ≤ 10 分钟。
_GMT8 = timezone(timedelta(hours=8))

#: 排序映射。`relevance` 不下发 `sort` —— 用平台默认的综合排序，
#: 免得我们自造一个"匹配分"当相关度。
_SORT_VALUES: dict[ShoppingSort, str] = {
    ShoppingSort.price_asc: "final_promotion_price_asc",
    ShoppingSort.price_desc: "final_promotion_price_des",
}

_DISCLAIMER = (
    "商品来自淘宝联盟（淘宝客）物料搜索接口的实时返回：标题、价格、店铺与链接均由"
    "淘宝/天猫提供。价格为接口返回的预估到手价，可能随优惠与库存变化，下单前请以"
    "平台页面为准。风格与颜色只作为检索词参与搜索，平台未返回结构化的风格/颜色字段，"
    "因此商品不会显示风格或颜色标签。点击将跳转到淘宝/天猫商品页。"
)


class TaobaoUnionProvider:
    """淘宝 + 天猫的真实商品搜索。"""

    __slots__ = ("_adzone_id", "_app_key", "_cache_ttl_s", "_gateway", "_material_id", "_meta", "_secret", "_timeout_s")

    def __init__(self, settings: Settings) -> None:
        self._app_key = settings.taobao_union_app_key.strip()
        self._secret = settings.taobao_union_app_secret.strip()
        self._adzone_id = settings.taobao_union_adzone_id.strip()
        self._gateway = settings.taobao_union_gateway.strip() or DEFAULT_GATEWAY
        self._material_id = settings.taobao_union_material_id
        self._timeout_s = settings.shopping_affiliate_timeout_s
        self._cache_ttl_s = float(settings.shopping_affiliate_cache_ttl_s)
        self._meta = ProviderMeta(
            provider=PROVIDER_NAME,
            data_source=DATA_SOURCE,
            disclaimer=_DISCLAIMER,
            styles=STYLE_OPTIONS,
            platforms=(
                PlatformOption(id="taobao", name="淘宝"),
                PlatformOption(id="tmall", name="天猫"),
            ),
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
                notes=("请至少输入关键词或选择一个类别，淘宝联盟不支持无条件浏览。",),
            )

        offset = max(0, int(query.offset))
        page_no = offset // PAGE_SIZE + 1
        params: dict[str, str] = {
            "method": METHOD,
            "app_key": self._app_key,
            "timestamp": datetime.now(_GMT8).strftime("%Y-%m-%d %H:%M:%S"),
            "v": "2.0",
            "sign_method": "md5",
            "format": "json",
            "adzone_id": self._adzone_id,
            "q": keyword,
            "page_no": str(page_no),
            "page_size": str(PAGE_SIZE),
        }
        if self._material_id:
            params["material_id"] = str(self._material_id)
        if query.platform == "tmall":
            params["is_tmall"] = "true"
        if query.min_price_cents is not None:
            params["start_price"] = cents_to_yuan(query.min_price_cents)
        if query.max_price_cents is not None:
            params["end_price"] = cents_to_yuan(query.max_price_cents)
        sort_value = _SORT_VALUES.get(query.sort)
        if sort_value:
            params["sort"] = sort_value

        params["sign"] = sign_md5(self._secret, params)

        try:
            payload = get_json(
                self._gateway,
                params,
                timeout_s=self._timeout_s,
                cache_ttl_s=self._cache_ttl_s,
                label="taobao",
            )
            root = _response_root(payload)
        except UpstreamError as exc:
            return ShoppingPage(items=(), total=0, notes=(f"淘宝联盟查询未完成：{exc}。",))

        raw_items = _result_items(root)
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
            notes.append(
                f"淘宝联盟有 {skipped} 条商品未返回推广链接或价格（多为消费者比价场景权限限制），已跳过。"
            )

        total = _as_int(root.get("total_results"))
        if total is None:
            total = len(offers)

        start = offset % PAGE_SIZE
        limit = max(1, min(int(query.limit), MAX_LIMIT))
        return ShoppingPage(items=tuple(offers[start : start + limit]), total=total, notes=tuple(notes))


def _response_root(payload: dict[str, object]) -> dict[str, object]:
    error = payload.get("error_response")
    if isinstance(error, dict):
        code = error.get("code") or error.get("sub_code") or "unknown"
        message = str(error.get("sub_msg") or error.get("msg") or "").strip()[:60]
        suffix = f"：{message}" if message else ""
        raise UpstreamError(f"接口返回错误（{code}）{suffix}")
    for key in (
        "tbk_dg_material_optional_upgrade_response",
        "tbk_dg_material_optional_response",
    ):
        root = payload.get(key)
        if isinstance(root, dict):
            return root
    raise UpstreamError("响应缺少结果字段")


def _result_items(root: dict[str, object]) -> list[dict[str, object]]:
    result_list = root.get("result_list")
    if isinstance(result_list, dict):
        map_data = result_list.get("map_data")
        return [item for item in map_data if isinstance(item, dict)] if isinstance(map_data, list) else []
    if isinstance(result_list, list):
        return [item for item in result_list if isinstance(item, dict)]
    return []


def _to_offer(item: dict[str, object], *, requested_category: str | None):
    basic = item.get("item_basic_info")
    basic = basic if isinstance(basic, dict) else {}
    price_info = item.get("price_promotion_info")
    price_info = price_info if isinstance(price_info, dict) else {}
    publish = item.get("publish_info")
    publish = publish if isinstance(publish, dict) else {}

    title = basic.get("title") or item.get("title") or basic.get("short_title")
    price_raw = (
        price_info.get("final_promotion_price")
        or price_info.get("zk_final_price")
        or item.get("final_promotion_price")
        or item.get("zk_final_price")
        or price_info.get("reserve_price")
        or item.get("reserve_price")
    )
    url = (
        publish.get("click_url")
        or publish.get("coupon_click_url")
        or item.get("click_url")
        or item.get("coupon_click_url")
    )
    # `user_type`：1 = 天猫，0 = 淘宝，3 = 特价版。不认识的值按淘宝处理，
    # 反正平台名只是展示，不影响价格与链接。
    is_tmall = basic.get("user_type") == 1 or item.get("user_type") == 1
    platform_id = "tmall" if is_tmall else "taobao"
    platform_name = "天猫" if is_tmall else "淘宝"

    return make_offer(
        platform_id=platform_id,
        platform_name=platform_name,
        raw_id=item.get("item_id") or item.get("num_iid"),
        title=title,
        requested_category=requested_category,
        platform_category=basic.get("category_name") or item.get("category_name"),
        price_cents=parse_price_cents(price_raw),
        shop=basic.get("shop_title") or item.get("shop_title"),
        url=url,
        # 主图常写成无协议的 `//img.alicdn.com/...`，由 `normalize_https` 补协议；
        # `white_image` 是白底图，优先用它做列表展示更干净。
        image_url=basic.get("white_image") or basic.get("pict_url") or item.get("pict_url"),
    )


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


__all__ = ["DATA_SOURCE", "DEFAULT_GATEWAY", "METHOD", "PROVIDER_NAME", "TaobaoUnionProvider"]
