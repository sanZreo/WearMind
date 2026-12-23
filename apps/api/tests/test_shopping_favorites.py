"""购物好物收藏与比价（Phase 24）的验收。

| 用例 | 防的回归 |
| --- | --- |
| `test_add_list_and_remove_favorite` | 收藏后列表读不到、删除不生效、比价提示缺失 |
| `test_favorite_is_idempotent_and_updates_snapshot` | 重复收藏变成两条，或快照不更新 |
| `test_favorite_rejects_non_https_url_and_bad_fields` | 把 `http://`/`javascript:` 链接收藏进来 |
| `test_favorite_limit_returns_409` | 收藏数无上限 |
| `test_price_alert_absent_when_no_cheaper` | 没有更低价时编出提示（价格 0） |
| `test_favorites_are_scoped_to_user` | 看到/删掉别人的收藏 |
"""

from __future__ import annotations

import pytest
from app.models import ShoppingFavorite
from app.shopping.catalog import DEFAULT_CATALOG_PATH, CatalogShoppingProvider
from sqlalchemy import select

from tests.factories import make_user

BASE = "/api/v1/shopping/favorites"
ORIGIN = {"Origin": "http://localhost:3000"}


@pytest.fixture(autouse=True)
def _default_origin(api_client):
    api_client.headers.update(ORIGIN)
    yield
    api_client.headers.pop("Origin", None)


def _favorite(**overrides) -> dict:
    body = {
        "offer_id": "taobao-demo-top-001",
        "title": "示例白衬衫",
        "category": "top",
        "color": "白色",
        "price_cents": 19900,
        "currency": "CNY",
        "platform": "taobao",
        "platform_name": "淘宝",
        "shop": "示例店铺",
        "url": "https://s.taobao.com/search?q=%E7%99%BD%E8%A1%AC%E8%A1%AB",
    }
    body.update(overrides)
    return body


def test_add_list_and_remove_favorite(api_client):
    # 价格足够高，确保同类里一定有更便宜的（演示目录里上装有多个价位）
    expensive = _favorite(offer_id="fav-expensive", price_cents=2_000_000_000)
    added = api_client.post(BASE, json=expensive)
    assert added.status_code == 200, added.text
    body = added.json()
    assert body["offer_id"] == "fav-expensive"
    assert body["price_cents"] == 2_000_000_000

    listing = api_client.get(BASE)
    assert listing.status_code == 200
    payload = listing.json()
    assert payload["total"] == 1
    row = payload["items"][0]
    assert row["title"] == "示例白衬衫"
    alert = row["price_alert"]
    assert alert is not None
    assert alert["cheaper_count"] >= 1
    assert alert["best_price_cents"] < expensive["price_cents"]
    assert alert["best_platform_name"]

    removed = api_client.delete(f"{BASE}/{expensive['offer_id']}")
    assert removed.status_code == 204
    assert api_client.get(BASE).json()["total"] == 0
    # 幂等：再删一次仍然 204
    assert api_client.delete(f"{BASE}/{expensive['offer_id']}").status_code == 204


def test_favorite_is_idempotent_and_updates_snapshot(api_client):
    first = _favorite(offer_id="fav-upsert", price_cents=19900)
    assert api_client.post(BASE, json=first).status_code == 200
    second = _favorite(offer_id="fav-upsert", price_cents=15900, title="降价后的白衬衫")
    resp = api_client.post(BASE, json=second)
    assert resp.status_code == 200
    assert resp.json()["price_cents"] == 15900

    payload = api_client.get(BASE).json()
    assert payload["total"] == 1
    assert payload["items"][0]["price_cents"] == 15900
    assert payload["items"][0]["title"] == "降价后的白衬衫"


@pytest.mark.parametrize(
    "override",
    [
        {"url": "http://example.com/p/1"},
        {"url": "javascript:alert(1)"},
        {"category": "spacesuit"},
        {"price_cents": -1},
        {"offer_id": "x" * 65},
    ],
)
def test_favorite_rejects_non_https_url_and_bad_fields(api_client, override):
    resp = api_client.post(BASE, json=_favorite(**override))
    assert resp.status_code == 422, resp.text


def test_favorite_rejects_unknown_fields(api_client):
    resp = api_client.post(BASE, json={**_favorite(), "user_id": 1})
    assert resp.status_code == 422


def test_favorite_limit_returns_409(api_client, monkeypatch):
    from app.api.v1.routes import shopping as shopping_routes

    monkeypatch.setattr(shopping_routes, "MAX_FAVORITES", 1)
    assert api_client.post(BASE, json=_favorite(offer_id="fav-limit-1")).status_code == 200
    # 同一件重复收藏 = 更新快照，不占新名额
    assert api_client.post(BASE, json=_favorite(offer_id="fav-limit-1")).status_code == 200
    over = api_client.post(BASE, json=_favorite(offer_id="fav-limit-2"))
    assert over.status_code == 409
    assert over.json()["error"]["code"] == "favorites_limit_reached"


def test_price_alert_absent_when_no_cheaper(api_client):
    assert api_client.post(BASE, json=_favorite(offer_id="fav-zero", price_cents=0)).status_code == 200
    payload = api_client.get(BASE).json()
    row = next(item for item in payload["items"] if item["offer_id"] == "fav-zero")
    assert row["price_alert"] is None


def test_favorites_are_scoped_to_user(api_client, db_session):
    bob = make_user(db_session, "Bob")
    db_session.add(
        ShoppingFavorite(
            user_id=bob.id,
            offer_id="bob-favorite",
            title="Bob 的收藏",
            category="top",
            color=None,
            price_cents=1000,
            currency="CNY",
            platform="taobao",
            platform_name="淘宝",
            shop="示例店铺",
            url="https://example.com/bob",
        )
    )
    db_session.flush()

    # 当前（开发身份）用户看不到 Bob 的收藏
    payload = api_client.get(BASE).json()
    assert all(item["offer_id"] != "bob-favorite" for item in payload["items"])

    # 删 Bob 的收藏：对外 204（不泄露存在性），但库里那条仍在
    assert api_client.delete(f"{BASE}/bob-favorite").status_code == 204
    remaining = db_session.execute(
        select(ShoppingFavorite).where(ShoppingFavorite.user_id == bob.id)
    ).scalars().all()
    assert [row.offer_id for row in remaining] == ["bob-favorite"]


def test_provider_has_demo_catalog_for_alert():
    # 比价提示依赖的目录存在且能读出元信息（防止目录文件被误删）
    meta = CatalogShoppingProvider.from_file(DEFAULT_CATALOG_PATH).meta
    assert meta.data_source == "demo_catalog"
