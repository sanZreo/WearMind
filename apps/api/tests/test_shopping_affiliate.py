"""购物平台联盟适配器测试。

**全部离线**：平台网关一律用 monkeypatch 替身，不发任何真实请求。
这既让测试可复现，也意味着它们验证的是"我们发出的参数与对响应的解析"，
而不是"平台今天是否还认这套协议" —— 后者只能在拿到真实密钥后联调确认。

签名算法用淘宝开放平台官方文档给出的样例向量钉死
（`secret=helloworld` 的那组参数 → `66987CB115214E59E6EC978214934FB8`）：
如果哪天有人把拼接规则改成 HMAC 或改成小写，这个测试会立刻红。
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Self

import pytest
from app.core.config import Settings
from app.core.errors import ConfigurationError
from app.services import shopping_service
from app.shopping import http as http_module
from app.shopping import jd as jd_module
from app.shopping import pdd as pdd_module
from app.shopping import taobao as taobao_module
from app.shopping.affiliate import (
    build_keyword,
    cents_to_yuan,
    make_offer,
    normalize_https,
    parse_price_cents,
)
from app.shopping.base import (
    PlatformOption,
    ProductOffer,
    ProviderMeta,
    ShoppingPage,
    ShoppingQuery,
    ShoppingSort,
    StyleOption,
)
from app.shopping.catalog import CatalogShoppingProvider
from app.shopping.composite import CompositeShoppingProvider, UnconfiguredShoppingProvider
from app.shopping.factory import build_provider
from app.shopping.http import UpstreamError, clear_cache, sign_md5
from pydantic import ValidationError

# ---------------------------------------------------------------------------
# 夹具与替身
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_cache() -> Iterator[None]:
    clear_cache()
    yield
    clear_cache()


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "taobao_union_app_key": "tb-key",
        "taobao_union_app_secret": "tb-secret",
        "taobao_union_adzone_id": "123456",
        "jd_union_app_key": "jd-key",
        "jd_union_app_secret": "jd-secret",
        "jd_union_access_token": "jd-token",
        "pdd_ddk_client_id": "pdd-id",
        "pdd_ddk_client_secret": "pdd-secret",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


class _Recorder:
    """记录每次出站调用的 (url, params, kwargs)，并按标签返回预设响应。"""

    def __init__(self, responses: dict[str, object] | None = None, default: object | None = None) -> None:
        self.calls: list[tuple[str, dict[str, str], dict[str, object]]] = []
        self._responses = responses or {}
        self._default = default

    def __call__(self, url: str, params: dict[str, str], **kwargs: object) -> object:
        self.calls.append((url, dict(params), kwargs))
        label = str(kwargs.get("label", ""))
        if label in self._responses:
            return self._responses[label]
        if self._default is None:
            raise AssertionError(f"未预设 label={label} 的响应")
        return self._default

    @property
    def last_params(self) -> dict[str, str]:
        return self.calls[-1][1]


def _taobao_payload() -> dict[str, object]:
    """新商品 ID 升级后的**嵌套**结构；第 2 条故意没有推广链接。"""
    return {
        "tbk_dg_material_optional_upgrade_response": {
            "result_list": {
                "map_data": [
                    {
                        "item_id": "item-1",
                        "item_basic_info": {
                            "title": "白色衬衫女 通勤",
                            "shop_title": "某某旗舰店",
                            "category_name": "女装-衬衫",
                            "user_type": 1,
                            "white_image": "//img.alicdn.com/white-1.jpg",
                            "pict_url": "//img.alicdn.com/pict-1.jpg",
                        },
                        "price_promotion_info": {
                            "final_promotion_price": "199.90",
                            "zk_final_price": "299.00",
                        },
                        "publish_info": {"click_url": "https://s.click.taobao.com/e=abc"},
                    },
                    {
                        "item_id": "item-2",
                        "item_basic_info": {"title": "黑色长裤", "shop_title": "某某店", "user_type": 0},
                        "price_promotion_info": {"zk_final_price": "129"},
                        "publish_info": {},
                    },
                ]
            },
            "total_results": "2",
        }
    }


def _jd_payload() -> dict[str, object]:
    """京东把 `result` 再包成一层 JSON 字符串；第 2 条故意没有价格。"""
    return {
        "jd_union_open_goods_query_response": {
            "result": json.dumps(
                {
                    "code": "0",
                    "message": "success",
                    "totalCount": 2,
                    "data": [
                        {
                            "skuId": 1001,
                            "skuName": "京东衬衫",
                            "priceInfo": {"price": 199.0, "lowestCouponPrice": 180.0},
                            "shopInfo": {"shopName": "京东自营"},
                            "materialUrl": "item.jd.com/1001.html",
                            "imageInfo": {"imageList": [{"url": "https://img14.360buyimg.com/n1/jfs/1001.jpg"}]},
                            "categoryInfo": {"cid1Name": "服饰内衣", "cid3Name": "衬衫"},
                        },
                        {
                            "skuId": 1002,
                            "skuName": "缺价格",
                            "priceInfo": {},
                            "shopInfo": {},
                            "materialUrl": "item.jd.com/1002.html",
                        },
                    ],
                },
                ensure_ascii=False,
            )
        }
    }


def _pdd_payload() -> dict[str, object]:
    """第 1 条带数字 goods_id，第 2 条只有 goods_sign（无 pid 时拿不到链接）。"""
    return {
        "goods_search_response": {
            "goods_list": [
                {
                    "goods_sign": "sign-1",
                    "goods_id": 123456,
                    "goods_name": "拼多多T恤",
                    "min_group_price": 3990,
                    "mall_name": "某店",
                    "category_name": "女装",
                    "goods_thumbnail_url": "https://t00img.yangkeduo.com/goods-1.jpg",
                },
                {
                    "goods_sign": "sign-2",
                    "goods_name": "只有签名",
                    "min_group_price": 2990,
                    "mall_name": "另一家",
                },
            ],
            "total": 2,
        }
    }


# ---------------------------------------------------------------------------
# 签名与 HTTP 底座
# ---------------------------------------------------------------------------


def test_sign_md5_matches_taobao_official_vector() -> None:
    params = {
        "app_key": "12345678",
        "fields": "num_iid,title,nick,price,num",
        "format": "json",
        "method": "taobao.item.seller.get",
        "num_iid": "11223344",
        "session": "test",
        "sign_method": "md5",
        "timestamp": "2016-01-01 12:00:00",
        "v": "2.0",
    }
    assert sign_md5("helloworld", params) == "66987CB115214E59E6EC978214934FB8"


def test_sign_md5_ignores_sign_and_is_order_independent() -> None:
    a = {"b": "2", "a": "1", "sign": "whatever"}
    b = {"a": "1", "b": "2"}
    assert sign_md5("s", a) == sign_md5("s", b)


class _StubResponse:
    def __init__(self, status_code: int = 200, body: bytes = b'{"ok": 1}') -> None:
        self.status_code = status_code
        self.content = body


class _StubClient:
    calls = 0
    status = 200
    body = b'{"ok": 1}'

    def __init__(self, **_: object) -> None:
        pass

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> bool:
        return False

    def get(self, url: str, params: object = None, timeout: object = None, headers: object = None):
        type(self).calls += 1
        return _StubResponse(type(self).status, type(self).body)


@pytest.fixture
def stub_client(monkeypatch: pytest.MonkeyPatch) -> type[_StubClient]:
    _StubClient.calls = 0
    _StubClient.status = 200
    _StubClient.body = b'{"ok": 1}'
    monkeypatch.setattr(http_module.httpx2, "Client", _StubClient)
    return _StubClient


def test_get_json_caches_identical_requests(stub_client: type[_StubClient]) -> None:
    params = {"a": "1"}
    first = http_module.get_json("https://example.test/api", params, timeout_s=5, cache_ttl_s=30)
    second = http_module.get_json("https://example.test/api", params, timeout_s=5, cache_ttl_s=30)
    assert first == second == {"ok": 1}
    assert stub_client.calls == 1

    http_module.get_json("https://example.test/api", {"a": "2"}, timeout_s=5, cache_ttl_s=30)
    assert stub_client.calls == 2


def test_get_json_without_cache_always_calls_upstream(stub_client: type[_StubClient]) -> None:
    http_module.get_json("https://example.test/api", {"a": "1"}, timeout_s=5, cache_ttl_s=0)
    http_module.get_json("https://example.test/api", {"a": "1"}, timeout_s=5, cache_ttl_s=0)
    assert stub_client.calls == 2


def test_get_json_rejects_http_error_and_bad_json(stub_client: type[_StubClient]) -> None:
    stub_client.status = 500
    with pytest.raises(UpstreamError):
        http_module.get_json("https://example.test/api", {"a": "1"}, timeout_s=5)

    stub_client.status = 200
    stub_client.body = b"<html>not json</html>"
    with pytest.raises(UpstreamError):
        http_module.get_json("https://example.test/api", {"a": "2"}, timeout_s=5)


def test_get_json_rejects_oversized_body(stub_client: type[_StubClient]) -> None:
    stub_client.body = b'{"padding": "' + b"x" * 4096 + b'"}'
    with pytest.raises(UpstreamError):
        http_module.get_json("https://example.test/api", {"a": "1"}, timeout_s=5, max_bytes=1024)


# ---------------------------------------------------------------------------
# 共用映射
# ---------------------------------------------------------------------------


def test_build_keyword_is_deterministic_and_ordered() -> None:
    query = ShoppingQuery(keyword="衬衫", category="top", color="白色", style="commute")
    assert build_keyword(query) == "白色 上衣 通勤 衬衫"
    assert build_keyword(ShoppingQuery()) == ""


def test_cents_to_yuan_is_exact() -> None:
    assert cents_to_yuan(1990) == "19.90"
    assert cents_to_yuan(0) == "0.00"
    assert cents_to_yuan(1) == "0.01"


@pytest.mark.parametrize(
    ("value", "expected"),
    [("199.90", 19990), (199.9, 19990), ("0", 0), ("abc", None), (-1, None), (None, None), (True, None)],
)
def test_parse_price_cents(value: object, expected: int | None) -> None:
    assert parse_price_cents(value) == expected


def test_normalize_https_only_accepts_https() -> None:
    assert normalize_https("https://item.jd.com/1.html") == "https://item.jd.com/1.html"
    assert normalize_https("//img.alicdn.com/x.jpg") == "https://img.alicdn.com/x.jpg"
    assert normalize_https("javascript:alert(1)") is None
    assert normalize_https("http://item.jd.com/1.html") is None
    assert normalize_https("") is None


def test_make_offer_drops_incomplete_items_and_never_fakes_style() -> None:
    offer = make_offer(
        platform_id="jd",
        platform_name="京东",
        raw_id="1",
        title="  标题  ",
        requested_category=None,
        platform_category="衬衫",
        price_cents=100,
        shop=" 店铺 ",
        url="https://item.jd.com/1.html",
    )
    assert offer is not None
    assert offer.title == "标题"
    assert offer.category == "top"  # 从平台类目名推断
    assert offer.style_ids == () and offer.style_labels == ()
    assert offer.color is None
    assert offer.url == "https://item.jd.com/1.html"

    assert (
        make_offer(
            platform_id="jd",
            platform_name="京东",
            raw_id="1",
            title="没有价格",
            requested_category=None,
            platform_category=None,
            price_cents=None,
            shop=None,
            url="https://item.jd.com/1.html",
        )
        is None
    )


# ---------------------------------------------------------------------------
# 淘宝联盟
# ---------------------------------------------------------------------------


def test_taobao_builds_signed_request_and_parses_nested_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _Recorder(default=_taobao_payload())
    monkeypatch.setattr(taobao_module, "get_json", recorder)
    provider = taobao_module.TaobaoUnionProvider(_settings())

    page = provider.search(
        ShoppingQuery(
            keyword="衬衫",
            category="top",
            color="白色",
            style="commute",
            platform="tmall",
            min_price_cents=10000,
            max_price_cents=30000,
            sort=ShoppingSort.price_asc,
            limit=8,
        )
    )

    url, params, _ = recorder.calls[0]
    assert url == taobao_module.DEFAULT_GATEWAY
    assert params["method"] == taobao_module.METHOD
    assert params["q"] == "白色 上衣 通勤 衬衫"
    assert params["adzone_id"] == "123456"
    assert params["start_price"] == "100.00"
    assert params["end_price"] == "300.00"
    assert params["is_tmall"] == "true"
    assert params["sort"] == "final_promotion_price_asc"
    assert params["page_size"] == "20"
    # 签名必须等于"按当前参数重算"的结果
    assert params["sign"] == sign_md5("tb-secret", {k: v for k, v in params.items() if k != "sign"})

    assert page.total == 2
    assert len(page.items) == 1
    offer = page.items[0]
    assert offer.offer_id == "tmall:item-1"
    assert offer.price_cents == 19990  # 用预估到手价，而不是原价
    assert offer.platform == "tmall" and offer.platform_name == "天猫"
    assert offer.category == "top"
    assert offer.url == "https://s.click.taobao.com/e=abc"
    # 白底图优先；无协议地址补成 https
    assert offer.image_url == "https://img.alicdn.com/white-1.jpg"
    assert any("未返回推广链接" in note for note in page.notes)


def test_taobao_parses_legacy_flat_response(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "tbk_dg_material_optional_response": {
            "result_list": [
                {
                    "num_iid": "555",
                    "title": "老结构商品",
                    "zk_final_price": "88.5",
                    "click_url": "https://s.click.taobao.com/legacy",
                    "shop_title": "老店",
                    "user_type": 0,
                }
            ],
            "total_results": 1,
        }
    }
    monkeypatch.setattr(taobao_module, "get_json", _Recorder(default=payload))
    provider = taobao_module.TaobaoUnionProvider(_settings())

    page = provider.search(ShoppingQuery(keyword="裤子", category="bottom"))
    assert page.total == 1
    offer = page.items[0]
    assert offer.offer_id == "taobao:555"
    assert offer.price_cents == 8850
    assert offer.platform == "taobao"
    assert page.notes == ()


def test_taobao_error_envelope_becomes_note_not_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "error_response": {
            "code": 15,
            "msg": "Remote service error",
            "sub_code": "isp.top-remote-connection-limit",
            "sub_msg": "连接超时",
        }
    }
    monkeypatch.setattr(taobao_module, "get_json", _Recorder(default=payload))
    provider = taobao_module.TaobaoUnionProvider(_settings())

    page = provider.search(ShoppingQuery(keyword="衬衫"))
    assert page.items == ()
    assert page.total == 0
    assert page.notes and "淘宝联盟查询未完成" in page.notes[0]


def test_taobao_requires_keyword_or_category(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _Recorder(default=_taobao_payload())
    monkeypatch.setattr(taobao_module, "get_json", recorder)
    provider = taobao_module.TaobaoUnionProvider(_settings())

    page = provider.search(ShoppingQuery())
    assert page.items == ()
    assert recorder.calls == []  # 没有关键词就不该出站
    assert page.notes


# ---------------------------------------------------------------------------
# 京东联盟
# ---------------------------------------------------------------------------


def test_jd_builds_goods_req_and_parses_result_string(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _Recorder(default=_jd_payload())
    monkeypatch.setattr(jd_module, "get_json", recorder)
    provider = jd_module.JdUnionProvider(_settings())

    page = provider.search(
        ShoppingQuery(
            keyword="衬衫",
            category="top",
            min_price_cents=5000,
            max_price_cents=20000,
            sort=ShoppingSort.price_desc,
            limit=8,
            offset=20,
        )
    )

    _, params, _ = recorder.calls[0]
    assert params["method"] == jd_module.METHOD
    assert params["access_token"] == "jd-token"
    goods_req = json.loads(params["goodsReqDTO"])
    assert goods_req["keyword"] == "上衣 衬衫"
    assert goods_req["pricefrom"] == "50.00"
    assert goods_req["priceto"] == "200.00"
    assert goods_req["sortName"] == "price" and goods_req["sort"] == "desc"
    assert goods_req["pageIndex"] == 2  # offset=20 → 第 2 页
    assert params["sign"] == sign_md5("jd-secret", {k: v for k, v in params.items() if k != "sign"})

    assert page.total == 2
    assert len(page.items) == 1
    offer = page.items[0]
    assert offer.offer_id == "jd:1001"
    assert offer.price_cents == 19900  # 展示价与筛选口径一致（京东价）
    assert offer.url == "https://item.jd.com/1001.html"
    assert offer.image_url == "https://img14.360buyimg.com/n1/jfs/1001.jpg"
    assert offer.category == "top"
    assert any("缺少价格" in note for note in page.notes)


def test_jd_business_error_becomes_note(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "jd_union_open_goods_query_response": {
            "result": json.dumps({"code": "2001", "message": "参数错误", "data": []})
        }
    }
    monkeypatch.setattr(jd_module, "get_json", _Recorder(default=payload))
    provider = jd_module.JdUnionProvider(_settings())

    page = provider.search(ShoppingQuery(keyword="衬衫"))
    assert page.items == ()
    assert page.notes and "京东联盟查询未完成" in page.notes[0]


# ---------------------------------------------------------------------------
# 多多进宝
# ---------------------------------------------------------------------------


def test_pdd_without_pid_keeps_only_items_with_numeric_id(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _Recorder(default=_pdd_payload())
    monkeypatch.setattr(pdd_module, "get_json", recorder)
    provider = pdd_module.PddDdkProvider(_settings())

    page = provider.search(
        ShoppingQuery(keyword="T恤", min_price_cents=1000, max_price_cents=5000, sort=ShoppingSort.price_asc)
    )

    _, params, _ = recorder.calls[0]
    assert params["type"] == pdd_module.SEARCH_METHOD
    assert params["sort_type"] == "3"
    assert json.loads(params["range_list"]) == [{"range_id": 0, "range_from": 1000, "range_to": 5000}]
    assert params["sign"] == sign_md5("pdd-secret", {k: v for k, v in params.items() if k != "sign"})
    # 没配 pid 就不该调用转链
    assert len(recorder.calls) == 1

    assert page.total == 2
    assert len(page.items) == 1
    offer = page.items[0]
    assert offer.offer_id == "pdd:sign-1"
    assert offer.price_cents == 3990
    assert offer.url == "https://mobile.yangkeduo.com/goods.html?goods_id=123456"
    assert offer.image_url == "https://t00img.yangkeduo.com/goods-1.jpg"
    assert any("缺少可验证的商品链接" in note for note in page.notes)


def test_pdd_with_pid_uses_promotion_links(monkeypatch: pytest.MonkeyPatch) -> None:
    promotion = {
        "goods_promotion_url_generate_response": {
            "goods_promotion_url_list": [
                {"goods_sign": "sign-1", "mobile_url": "https://mobile.yangkeduo.com/promo-1.html"},
                {"goods_sign": "sign-2", "url": "https://yangkeduo.com/promo-2.html"},
            ]
        }
    }
    recorder = _Recorder(responses={"pdd": _pdd_payload(), "pdd-link": promotion})
    monkeypatch.setattr(pdd_module, "get_json", recorder)
    provider = pdd_module.PddDdkProvider(_settings(pdd_ddk_pid="pid-1"))

    page = provider.search(ShoppingQuery(keyword="T恤"))

    assert [call[2]["label"] for call in recorder.calls] == ["pdd", "pdd-link"]
    link_params = recorder.calls[1][1]
    assert json.loads(link_params["goods_sign_list"]) == ["sign-1", "sign-2"]
    assert link_params["pid"] == "pid-1"

    urls = {offer.offer_id: offer.url for offer in page.items}
    assert urls == {
        "pdd:sign-1": "https://mobile.yangkeduo.com/promo-1.html",
        "pdd:sign-2": "https://yangkeduo.com/promo-2.html",
    }
    assert page.notes == ()


def test_pdd_falls_back_when_promotion_call_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get_json(url: str, params: dict[str, str], **kwargs: object) -> object:
        if kwargs.get("label") == "pdd-link":
            raise UpstreamError("请求超时")
        return _pdd_payload()

    monkeypatch.setattr(pdd_module, "get_json", fake_get_json)
    provider = pdd_module.PddDdkProvider(_settings(pdd_ddk_pid="pid-1"))

    page = provider.search(ShoppingQuery(keyword="T恤"))
    assert len(page.items) == 1
    assert page.items[0].url.endswith("goods_id=123456")
    assert any("推广链接生成失败" in note for note in page.notes)


# ---------------------------------------------------------------------------
# 聚合
# ---------------------------------------------------------------------------


class _StubProvider:
    def __init__(self, platform_id: str, offers: list[ProductOffer], *, notes: tuple[str, ...] = (), total: int | None = None) -> None:
        self._meta = ProviderMeta(
            provider=f"stub-{platform_id}",
            data_source="stub",
            disclaimer=f"{platform_id} 免责声明",
            styles=(StyleOption(id="commute", label="通勤"),),
            platforms=(PlatformOption(id=platform_id, name=platform_id.upper()),),
            price_presets=(),
        )
        self._offers = offers
        self._notes = notes
        self._total = total if total is not None else len(offers)
        self.calls: list[ShoppingQuery] = []

    @property
    def meta(self) -> ProviderMeta:
        return self._meta

    def search(self, query: ShoppingQuery) -> ShoppingPage:
        self.calls.append(query)
        return ShoppingPage(items=tuple(self._offers), total=self._total, notes=self._notes)


def _offer(platform: str, index: int, price_cents: int) -> ProductOffer:
    return ProductOffer(
        offer_id=f"{platform}:{index}",
        title=f"{platform}-{index}",
        category="top",
        color=None,
        style_ids=(),
        style_labels=(),
        price_cents=price_cents,
        currency="CNY",
        platform=platform,
        platform_name=platform.upper(),
        shop="shop",
        url=f"https://example.test/{platform}/{index}",
    )


def test_composite_interleaves_by_relevance_and_merges_notes() -> None:
    taobao = _StubProvider("taobao", [_offer("taobao", 1, 300), _offer("taobao", 2, 100)], notes=("淘宝说明",), total=50)
    jd = _StubProvider("jd", [_offer("jd", 1, 200)], notes=("京东说明",), total=20)
    composite = CompositeShoppingProvider([taobao, jd])

    page = composite.search(ShoppingQuery(keyword="衬衫", limit=8))

    assert [offer.offer_id for offer in page.items] == ["taobao:1", "jd:1", "taobao:2"]
    assert page.total == 70  # 各家回报的总数之和
    assert page.notes == ("淘宝说明", "京东说明")
    # 子查询不带平台筛选、只取第一页
    assert taobao.calls[0].platform is None
    assert taobao.calls[0].limit == 20
    assert taobao.calls[0].offset == 0


def test_composite_sorts_globally_by_price() -> None:
    taobao = _StubProvider("taobao", [_offer("taobao", 1, 300), _offer("taobao", 2, 100)])
    jd = _StubProvider("jd", [_offer("jd", 1, 200)])
    composite = CompositeShoppingProvider([taobao, jd])

    asc = composite.search(ShoppingQuery(keyword="衬衫", sort=ShoppingSort.price_asc))
    assert [offer.price_cents for offer in asc.items] == [100, 200, 300]

    desc = composite.search(ShoppingQuery(keyword="衬衫", sort=ShoppingSort.price_desc))
    assert [offer.price_cents for offer in desc.items] == [300, 200, 100]


def test_composite_platform_filter_hits_one_provider_only() -> None:
    taobao = _StubProvider("taobao", [_offer("taobao", 1, 300)])
    jd = _StubProvider("jd", [_offer("jd", 1, 200)])
    composite = CompositeShoppingProvider([taobao, jd])

    page = composite.search(ShoppingQuery(keyword="衬衫", platform="jd"))
    assert [offer.offer_id for offer in page.items] == ["jd:1"]
    assert taobao.calls == []

    unknown = composite.search(ShoppingQuery(keyword="衬衫", platform="pdd"))
    assert unknown.items == () and unknown.notes


def test_composite_meta_lists_all_platforms_and_deduplicates() -> None:
    composite = CompositeShoppingProvider(
        [_StubProvider("taobao", []), _StubProvider("jd", []), _StubProvider("jd", [])]
    )
    assert [platform.id for platform in composite.meta.platforms] == ["taobao", "jd"]
    assert [style.id for style in composite.meta.styles] == ["commute"]
    assert composite.meta.data_source == "affiliate_api"
    assert "京东" in composite.meta.disclaimer or "JD" in composite.meta.disclaimer


# ---------------------------------------------------------------------------
# 工厂与配置
# ---------------------------------------------------------------------------


def test_factory_falls_back_to_demo_catalog_without_credentials() -> None:
    provider = build_provider(Settings())
    assert provider.meta.data_source == "demo_catalog"


def test_factory_can_disable_demo_fallback() -> None:
    provider = build_provider(Settings(shopping_demo_fallback=False))
    assert isinstance(provider, UnconfiguredShoppingProvider)
    assert provider.meta.data_source == "not_configured"
    page = provider.search(ShoppingQuery(keyword="衬衫"))
    assert page.items == () and page.notes


def test_factory_builds_only_configured_platforms() -> None:
    settings = _settings(
        jd_union_app_key="",
        jd_union_app_secret="",
        jd_union_access_token="",
        pdd_ddk_client_id="",
        pdd_ddk_client_secret="",
    )
    provider = build_provider(settings)
    assert isinstance(provider, CompositeShoppingProvider)
    assert [platform.id for platform in provider.meta.platforms] == ["taobao", "tmall"]
    assert provider.meta.data_source == "affiliate_api"


def test_partial_affiliate_credentials_fail_fast() -> None:
    with pytest.raises(ValidationError):
        Settings(taobao_union_app_key="only-key")


def test_non_https_gateway_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _settings(taobao_union_gateway="http://eco.taobao.com/router/rest")


def test_safe_summary_reports_platforms_but_no_secrets() -> None:
    summary = _settings().safe_summary()
    assert summary["shopping_affiliate_platforms"] == ["taobao", "tmall", "jd", "pdd"]
    dumped = json.dumps(summary, ensure_ascii=False)
    for secret in ("tb-secret", "jd-secret", "jd-token", "pdd-secret"):
        assert secret not in dumped


# ---------------------------------------------------------------------------
# 服务层
# ---------------------------------------------------------------------------


def test_search_view_passes_notes_through() -> None:
    provider = _StubProvider("taobao", [_offer("taobao", 1, 100)], notes=("平台说明",))
    view = shopping_service.search(provider, ShoppingQuery(keyword="衬衫", limit=8))
    assert view.notes == ("平台说明",)
    assert len(view.items) == 1


def test_outfit_does_not_relax_when_upstream_failed() -> None:
    provider = _StubProvider("taobao", [], notes=("淘宝联盟查询未完成：请求超时。",))
    view = shopping_service.recommend_for_outfit(
        provider,
        [shopping_service.OutfitPiece(name="白衬衫", category="top", color="白色")],
        style="commute",
        platform=None,
        min_price_cents=None,
        max_price_cents=None,
        per_category=3,
    )
    # 上游没查成时再"放宽条件"重试只会把同一次失败重复四遍
    assert len(provider.calls) == 1
    assert view.groups[0].offers == ()
    assert "查询未完成" in (view.groups[0].note or "")
    assert view.notes == ("淘宝联盟查询未完成：请求超时。",)


def test_outfit_still_relaxes_for_genuinely_empty_results() -> None:
    provider = _StubProvider("taobao", [])
    view = shopping_service.recommend_for_outfit(
        provider,
        [shopping_service.OutfitPiece(name="白衬衫", category="top", color="白色")],
        style="commute",
        platform=None,
        min_price_cents=None,
        max_price_cents=None,
        per_category=3,
    )
    assert len(provider.calls) > 1  # 条件被逐级放宽
    assert "暂无符合条件的商品" in (view.groups[0].note or "")
    assert view.notes == ()


# ---------------------------------------------------------------------------
# 商品图片
# ---------------------------------------------------------------------------


def test_make_offer_keeps_item_when_image_is_missing_or_insecure() -> None:
    offer = make_offer(
        platform_id="jd",
        platform_name="京东",
        raw_id="1",
        title="没有可用图片",
        requested_category="top",
        platform_category=None,
        price_cents=100,
        shop="店",
        url="https://item.jd.com/1.html",
        image_url="http://img.example.com/a.jpg",
    )
    # 非 https 的图直接不要，但商品本身必须保留
    assert offer is not None
    assert offer.image_url is None


def test_service_drops_insecure_image_but_keeps_product() -> None:
    insecure = replace(_offer("taobao", 1, 100), image_url="http://img.example.com/a.jpg")
    view = shopping_service.search(_StubProvider("taobao", [insecure]), ShoppingQuery(keyword="衬衫"))
    assert len(view.items) == 1
    assert view.items[0].image_url is None

    secure = replace(_offer("taobao", 1, 100), image_url="https://img.example.com/a.jpg")
    view = shopping_service.search(_StubProvider("taobao", [secure]), ShoppingQuery(keyword="衬衫"))
    assert view.items[0].image_url == "https://img.example.com/a.jpg"


def _catalog_document(image_url: str | None) -> dict[str, object]:
    product: dict[str, object] = {
        "id": "p-1",
        "title": "测试商品",
        "category": "top",
        "price_cents": 19900,
        "platform": "jd",
        "shop": "测试店",
    }
    if image_url is not None:
        product["image_url"] = image_url
    return {
        "schema_version": 1,
        "provider": "custom-catalog",
        "data_source": "custom_catalog",
        "disclaimer": "自定义目录",
        "styles": [{"id": "commute", "label": "通勤"}],
        "platforms": [{"id": "jd", "name": "京东", "search_url": "https://search.jd.com/Search?keyword={q}"}],
        "products": [product],
    }


def test_catalog_passes_image_url_through(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    path.write_text(
        json.dumps(_catalog_document("https://img.example.com/a.jpg"), ensure_ascii=False),
        encoding="utf-8",
    )
    provider = CatalogShoppingProvider.from_file(path)
    page = provider.search(ShoppingQuery(keyword="测试商品"))
    assert page.items[0].image_url == "https://img.example.com/a.jpg"


def test_catalog_rejects_non_https_image(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text(
        json.dumps(_catalog_document("http://img.example.com/a.jpg"), ensure_ascii=False),
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError):
        CatalogShoppingProvider.from_file(path)
