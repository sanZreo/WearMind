"""购物平台好物推荐的测试（Phase 21）。

覆盖四层：
1. Provider（内置示例目录）：筛选、关键词 AND、排序、分页、目录校验；
2. 服务层：筛选值校验、外链协议校验、穿搭同款分组/去重/放宽规则；
3. API：meta / search / outfit / preferences 的形状、权限（Origin）、校验与开关；
4. 数据边界：偏好按用户隔离、写入幂等（一人一行）、导出包含购物偏好。
"""

from __future__ import annotations

import json

import pytest
from app.api.v1.schemas.shopping import ShoppingOutfitRequest, ShoppingSearchRequest
from app.core.errors import AppError, ConfigurationError
from app.services import shopping_service
from app.services.shopping_service import OutfitPiece
from app.shopping.base import ShoppingQuery, ShoppingSort
from app.shopping.catalog import DEFAULT_CATALOG_PATH, CatalogShoppingProvider
from pydantic import ValidationError
from sqlalchemy import func, select

from tests.factories import make_context, make_user

BASE = "/api/v1/shopping"
ORIGIN = {"Origin": "http://localhost:3000"}


@pytest.fixture(autouse=True)
def _default_origin(request):
    """只在使用 `api_client` 的用例里补 Origin 头。

    本文件同时包含纯函数测试（不碰数据库）与 API 测试：若无条件依赖 `api_client`，
    没有数据库时纯函数测试也会被连带 skip。
    """
    if "api_client" not in request.fixturenames:
        yield
        return
    client = request.getfixturevalue("api_client")
    client.headers.update(ORIGIN)
    yield
    client.headers.pop("Origin", None)


def _provider() -> CatalogShoppingProvider:
    return CatalogShoppingProvider.from_file(DEFAULT_CATALOG_PATH)


# ---------------------------------------------------------------------------
# Provider：筛选 / 排序 / 分页
# ---------------------------------------------------------------------------


def test_catalog_provider_meta_declares_demo_source():
    meta = _provider().meta
    assert meta.provider == "builtin-catalog"
    assert meta.data_source == "demo_catalog"
    assert "演示" in meta.disclaimer
    assert {style.id for style in meta.styles} >= {"minimal", "commute", "japanese"}
    assert {platform.id for platform in meta.platforms} == {"taobao", "jd", "pdd"}
    assert meta.price_presets, "价格预设不能为空"


def test_catalog_filters_by_category_style_platform_and_price():
    page = _provider().search(
        ShoppingQuery(
            category="top",
            style="minimal",
            platform="taobao",
            min_price_cents=5000,
            max_price_cents=20000,
            limit=20,
        )
    )
    assert page.total == len(page.items) > 0
    for offer in page.items:
        assert offer.category == "top"
        assert "minimal" in offer.style_ids
        assert offer.platform == "taobao"
        assert 5000 <= offer.price_cents <= 20000
        assert offer.url.startswith("https://")
        assert "taobao.com" in offer.url


def test_catalog_keyword_requires_all_terms_and_keeps_deterministic_order():
    provider = _provider()
    first = provider.search(ShoppingQuery(keyword="白色 衬衫", limit=20))
    assert first.total >= 1
    assert all("白色" in offer.title and "衬衫" in offer.title for offer in first.items)

    none = provider.search(ShoppingQuery(keyword="白色 跑鞋", limit=20))
    assert none.total == 0 and none.items == ()

    # 风格标签也参与关键词匹配：白色 + 运动 → 复古白色板鞋（运动标签）可命中，
    # 但标题不含"运动"的同色商品不会被误召回的判断交给 AND 规则。
    sporty = provider.search(ShoppingQuery(keyword="白色 运动", limit=20))
    assert [offer.offer_id for offer in sporty.items] == ["s-005"]

    again = provider.search(ShoppingQuery(keyword="白色 衬衫", limit=20))
    assert [offer.offer_id for offer in again.items] == [offer.offer_id for offer in first.items]


def test_catalog_price_sort_and_pagination():
    provider = _provider()
    asc = provider.search(ShoppingQuery(sort=ShoppingSort.price_asc, limit=20))
    prices = [offer.price_cents for offer in asc.items]
    assert prices == sorted(prices)

    desc = provider.search(ShoppingQuery(sort=ShoppingSort.price_desc, limit=20))
    desc_prices = [offer.price_cents for offer in desc.items]
    assert desc_prices == sorted(desc_prices, reverse=True)

    page1 = provider.search(ShoppingQuery(sort=ShoppingSort.price_asc, limit=5, offset=0))
    page2 = provider.search(ShoppingQuery(sort=ShoppingSort.price_asc, limit=5, offset=5))
    assert len(page1.items) == 5 and len(page2.items) == 5
    assert page1.total == page2.total > 10
    overlap = {o.offer_id for o in page1.items} & {o.offer_id for o in page2.items}
    assert overlap == set()


def test_catalog_invalid_document_is_rejected(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    with pytest.raises(ConfigurationError):
        CatalogShoppingProvider.from_file(bad)

    missing = tmp_path / "missing.json"
    with pytest.raises(ConfigurationError):
        CatalogShoppingProvider.from_file(missing)


# ---------------------------------------------------------------------------
# 服务层：校验与同款推荐
# ---------------------------------------------------------------------------


def test_validate_filters_rejects_unknown_values():
    provider = _provider()
    with pytest.raises(AppError) as exc_info:
        shopping_service.validate_filters(provider, style="no-such-style", platform=None)
    assert exc_info.value.status_code == 422
    assert exc_info.value.details == {"reason": "unknown_style"}

    with pytest.raises(AppError) as exc_info:
        shopping_service.validate_filters(provider, style=None, platform="no-such-platform")
    assert exc_info.value.status_code == 422
    assert exc_info.value.details == {"reason": "unknown_platform"}


def test_outfit_recommendation_groups_dedupes_and_builds_reasons():
    provider = _provider()
    result = shopping_service.recommend_for_outfit(
        provider,
        [
            OutfitPiece(name="白色衬衫", category="top", color="白色"),
            OutfitPiece(name="黑色西裤", category="bottom", color="黑色"),
        ],
        style="minimal",
        platform="jd",
        min_price_cents=None,
        max_price_cents=None,
        per_category=2,
    )
    assert len(result.groups) == 2
    seen: set[str] = set()
    for group in result.groups:
        assert 1 <= len(group.offers) <= 2
        assert group.note is None
        for offer in group.offers:
            assert offer.platform == "jd"
            assert offer.offer_id not in seen
            seen.add(offer.offer_id)
            assert offer.reason is not None and offer.reason.startswith("匹配：")
            assert offer.reason.endswith("简约风格")


def test_outfit_recommendation_relaxes_color_but_keeps_price_and_platform():
    provider = _provider()
    result = shopping_service.recommend_for_outfit(
        provider,
        [OutfitPiece(name="紫色上衣", category="top", color="紫色")],
        style="minimal",
        platform="taobao",
        min_price_cents=5000,
        max_price_cents=20000,
        per_category=3,
    )
    (group,) = result.groups
    assert group.offers, "颜色没有命中时应放宽颜色而不是直接返回空"
    assert group.note is not None and "颜色" in group.note
    for offer in group.offers:
        assert offer.platform == "taobao"
        assert 5000 <= offer.price_cents <= 20000
        assert offer.reason is not None and "紫色" not in offer.reason


def test_outfit_recommendation_never_violates_price_or_platform():
    provider = _provider()
    result = shopping_service.recommend_for_outfit(
        provider,
        [OutfitPiece(name="白色衬衫", category="top", color="白色")],
        style="minimal",
        platform="jd",
        min_price_cents=0,
        max_price_cents=100,
        per_category=3,
    )
    (group,) = result.groups
    assert group.offers == ()
    assert group.note is not None and "暂无符合条件" in group.note


def test_outfit_request_schema_bounds():
    with pytest.raises(ValidationError):
        ShoppingOutfitRequest(items=[])
    with pytest.raises(ValidationError):
        ShoppingOutfitRequest(
            items=[{"name": f"衣物{i}", "category": "top"} for i in range(11)]
        )
    with pytest.raises(ValidationError):
        ShoppingSearchRequest(min_price_cents=2000, max_price_cents=1000)
    with pytest.raises(ValidationError):
        ShoppingSearchRequest(user_id=1)  # extra="forbid"


# ---------------------------------------------------------------------------
# API：meta / search / outfit
# ---------------------------------------------------------------------------


def test_meta_endpoint_describes_options_and_demo_source(api_client):
    resp = api_client.get(f"{BASE}/meta")
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["enabled"] is True
    assert body["data_source"] == "demo_catalog"
    assert "演示" in body["disclaimer"]
    assert {"minimal", "commute"} <= {entry["id"] for entry in body["styles"]}
    assert {"taobao", "jd", "pdd"} == {entry["id"] for entry in body["platforms"]}
    assert [entry["value"] for entry in body["sorts"]] == [
        "relevance",
        "price_asc",
        "price_desc",
    ]
    assert body["max_limit"] == 20
    assert body["price_presets"]


def test_search_endpoint_filters_and_returns_https_links(api_client):
    resp = api_client.post(
        f"{BASE}/search",
        json={
            "category": "top",
            "style": "minimal",
            "platform": "taobao",
            "max_price_cents": 16000,
            "sort": "price_asc",
            "limit": 10,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == len(body["items"]) > 0
    assert body["data_source"] == "demo_catalog"
    assert "演示" in body["disclaimer"]
    prices = [item["price_cents"] for item in body["items"]]
    assert prices == sorted(prices)
    for item in body["items"]:
        assert item["category"] == "top"
        assert item["platform"] == "taobao"
        assert item["platform_name"] == "淘宝"
        assert item["price_cents"] <= 16000
        assert "minimal" in {style["id"] for style in item["styles"]}
        assert item["url"].startswith("https://")
        assert item["reason"] is None


def test_search_endpoint_paginates(api_client):
    first = api_client.post(f"{BASE}/search", json={"limit": 3, "offset": 0}).json()
    second = api_client.post(f"{BASE}/search", json={"limit": 3, "offset": 3}).json()
    assert first["total"] == second["total"] > 6
    assert len(first["items"]) == len(second["items"]) == 3
    assert {i["offer_id"] for i in first["items"]}.isdisjoint(
        {i["offer_id"] for i in second["items"]}
    )


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"style": "no-such-style"}, "unknown_style"),
        ({"platform": "no-such-platform"}, "unknown_platform"),
    ],
)
def test_search_endpoint_rejects_unknown_filters(api_client, payload, reason):
    resp = api_client.post(f"{BASE}/search", json=payload)
    assert resp.status_code == 422, resp.text
    error = resp.json()["error"]
    assert error["code"] == "validation_error"
    assert error["details"] == {"reason": reason}


def test_search_endpoint_rejects_inverted_price_range(api_client):
    resp = api_client.post(
        f"{BASE}/search", json={"min_price_cents": 5000, "max_price_cents": 1000}
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "validation_error"


def test_search_endpoint_requires_origin(api_client):
    api_client.headers.pop("Origin")
    resp = api_client.post(f"{BASE}/search", json={})
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "origin_not_allowed"


def test_outfit_endpoint_groups_offers(api_client):
    resp = api_client.post(
        f"{BASE}/outfit",
        json={
            "items": [
                {"name": "白色衬衫", "category": "top", "color": "白色"},
                {"name": "紫色半身裙", "category": "bottom", "color": "紫色"},
            ],
            "style": "minimal",
            "platform": "taobao",
            "per_category": 2,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [group["source_item_name"] for group in body["groups"]] == [
        "白色衬衫",
        "紫色半身裙",
    ]
    first, second = body["groups"]
    assert 1 <= len(first["offers"]) <= 2
    assert second["offers"], "紫色没有命中时应放宽颜色"
    assert "颜色" in second["note"]
    assert first["offers"][0]["reason"].startswith("匹配：")
    all_ids = [offer["offer_id"] for group in body["groups"] for offer in group["offers"]]
    assert len(all_ids) == len(set(all_ids))
    for group in body["groups"]:
        for offer in group["offers"]:
            assert offer["platform"] == "taobao"
            assert offer["url"].startswith("https://")


# ---------------------------------------------------------------------------
# API：购物偏好
# ---------------------------------------------------------------------------


def test_preferences_default_empty_then_roundtrip_and_reset(api_client):
    initial = api_client.get(f"{BASE}/preferences")
    assert initial.status_code == 200
    assert initial.json() == {
        "min_price_cents": None,
        "max_price_cents": None,
        "style": None,
        "platform": None,
        "updated_at": None,
    }

    saved = api_client.put(
        f"{BASE}/preferences",
        json={
            "min_price_cents": 10000,
            "max_price_cents": 30000,
            "style": "japanese",
            "platform": "jd",
        },
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["min_price_cents"] == 10000
    assert body["max_price_cents"] == 30000
    assert body["style"] == "japanese"
    assert body["platform"] == "jd"
    assert body["updated_at"] is not None

    assert api_client.get(f"{BASE}/preferences").json() == body

    cleared = api_client.put(
        f"{BASE}/preferences",
        json={
            "min_price_cents": None,
            "max_price_cents": None,
            "style": None,
            "platform": None,
        },
    )
    assert cleared.status_code == 200
    assert cleared.json()["min_price_cents"] is None
    assert cleared.json()["style"] is None
    assert cleared.json()["platform"] is None


def test_preferences_are_single_row_per_user(api_client, db_session, dev_user):
    from app.models import ShoppingPreference

    for style in ("minimal", "commute"):
        resp = api_client.put(f"{BASE}/preferences", json={"style": style})
        assert resp.status_code == 200, resp.text

    count = db_session.execute(
        select(func.count())
        .select_from(ShoppingPreference)
        .where(ShoppingPreference.user_id == dev_user.id)
    ).scalar_one()
    assert count == 1
    assert db_session.get(ShoppingPreference, dev_user.id).style == "commute"


def test_preferences_reject_unknown_style_or_platform(api_client):
    bad_style = api_client.put(f"{BASE}/preferences", json={"style": "no-such-style"})
    assert bad_style.status_code == 422
    assert bad_style.json()["error"]["details"] == {"reason": "unknown_style"}

    bad_platform = api_client.put(f"{BASE}/preferences", json={"platform": "amazon"})
    assert bad_platform.status_code == 422
    assert bad_platform.json()["error"]["details"] == {"reason": "unknown_platform"}

    inverted = api_client.put(
        f"{BASE}/preferences",
        json={"min_price_cents": 30000, "max_price_cents": 10000},
    )
    assert inverted.status_code == 422
    assert inverted.json()["error"]["code"] == "validation_error"


def test_preferences_require_origin(api_client):
    api_client.headers.pop("Origin")
    resp = api_client.put(f"{BASE}/preferences", json={"style": "minimal"})
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "origin_not_allowed"


def test_preferences_are_isolated_between_users(api_client, db_session, dev_user):
    from app.repositories.shopping_preference_repository import ShoppingPreferenceRepository

    bob = make_user(db_session, "Bob")
    ShoppingPreferenceRepository(db_session, make_context(bob)).save(
        min_price_cents=50000,
        max_price_cents=None,
        style="retro",
        platform="pdd",
    )

    body = api_client.get(f"{BASE}/preferences").json()
    assert body["style"] is None and body["platform"] is None

    api_client.put(f"{BASE}/preferences", json={"style": "minimal"})
    bob_row = ShoppingPreferenceRepository(db_session, make_context(bob)).get()
    assert bob_row is not None
    assert bob_row.style == "retro"
    assert bob_row.platform == "pdd"
    assert bob_row.min_price_cents == 50000


# ---------------------------------------------------------------------------
# 总开关与导出
# ---------------------------------------------------------------------------


def test_shopping_switch_disables_endpoints_but_meta_stays_readable(
    api_client, monkeypatch
):
    monkeypatch.setenv("SHOPPING_ENABLED", "false")

    meta = api_client.get(f"{BASE}/meta")
    assert meta.status_code == 200
    assert meta.json()["enabled"] is False
    assert meta.json()["styles"] == []

    search = api_client.post(f"{BASE}/search", json={})
    assert search.status_code == 503
    assert search.json()["error"]["code"] == "shopping_disabled"

    outfit = api_client.post(
        f"{BASE}/outfit", json={"items": [{"name": "衬衫", "category": "top"}]}
    )
    assert outfit.status_code == 503

    prefs = api_client.put(f"{BASE}/preferences", json={"style": "minimal"})
    assert prefs.status_code == 503


def test_personal_export_includes_shopping_preferences(api_client, db_session, dev_user):
    from app.core.config import get_settings
    from app.services.data_export_service import build_bundle

    saved = api_client.put(
        f"{BASE}/preferences",
        json={"min_price_cents": 10000, "max_price_cents": 30000, "style": "minimal"},
    )
    assert saved.status_code == 200, saved.text

    bundle = build_bundle(db_session, user=dev_user, settings=get_settings())
    payload = json.loads(bundle.payload)
    assert payload["shopping_preferences"]["style"] == "minimal"
    assert payload["shopping_preferences"]["min_price_cents"] == 10000
    assert payload["shopping_preferences"]["platform"] is None
    assert bundle.counts["shopping_preferences"] == 1
