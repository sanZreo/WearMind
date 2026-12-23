"""手动穿搭记录 API 的测试（Phase 6）。

重点在四条容易被"看起来能用"掩盖的边界：

1. **快照**：创建后改衣物或删衣物，历史记录仍能解释当时穿了什么；
2. **越权**：别人的衣物 id 不能进我的记录；别人的记录读/删都是同一个 404；
3. **不做部分写入**：只要有一件不属于我，整条记录都不落库；
4. **日期语义**：`worn_on`（穿搭日期）与 `created_at`（系统时间）是两件事。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import select

from tests.factories import make_context, make_user

BASE = "/api/v1/outfits"
ORIGIN = {"Origin": "http://localhost:3000"}


@pytest.fixture(autouse=True)
def _default_origin(api_client):
    api_client.headers.update(ORIGIN)
    yield
    api_client.headers.pop("Origin", None)


@pytest.fixture
def items(db_session, dev_user):
    """当前用户的 12 件衣物（足够测"最多 10 件"的上界）。"""
    from app.models import Item

    names = [
        ("白衬衫", "top", "白色"),
        ("牛仔裤", "bottom", "蓝色"),
        ("风衣", "outerwear", "卡其"),
        ("针织衫", "top", "灰色"),
        ("半身裙", "bottom", "黑色"),
        ("小白鞋", "shoes", "白色"),
        ("皮带", "accessory", "棕色"),
        ("连衣裙", "dress", "藏青"),
        ("羽绒服", "outerwear", "墨绿"),
        ("运动裤", "bottom", "深灰"),
        ("卫衣", "top", "米白"),
        ("帆布鞋", "shoes", "黑色"),
    ]
    rows = [
        Item(user_id=dev_user.id, name=name, category=category, color=color)
        for name, category, color in names
    ]
    db_session.add_all(rows)
    db_session.flush()
    return rows


def _create(api_client, item_ids, *, worn_on=None, occasion="work", note=None):
    payload = {
        "worn_on": (worn_on or date.today()).isoformat(),
        "occasion": occasion,
        "item_ids": item_ids,
    }
    if note is not None:
        payload["note"] = note
    return api_client.post(BASE, json=payload)


# ---------------------------------------------------------------------------
# 创建与读取
# ---------------------------------------------------------------------------


def test_inspiration_is_saved_as_owned_snapshot_not_wardrobe_item(api_client, db_session, dev_user):
    from app.models import Item

    before = len(list(db_session.execute(select(Item).where(Item.user_id == dev_user.id)).scalars()))
    payload = {
        "worn_on": date.today().isoformat(),
        "occasion": "casual",
        "note": "雨天灵感",
        "items": [
            {"name": "蓝色风衣", "category": "outerwear"},
            {"name": "防水短靴", "category": "shoes"},
        ],
    }
    response = api_client.post(f"{BASE}/inspiration", json=payload)
    assert response.status_code == 201
    record = response.json()
    assert record["source"] == "inspiration"
    assert [item["name"] for item in record["items"]] == ["蓝色风衣", "防水短靴"]
    assert all(item["item_id"] is None for item in record["items"])
    assert api_client.get(f"{BASE}/{record['id']}").json()["source"] == "inspiration"
    assert any(item["id"] == record["id"] and item["source"] == "inspiration"
               for item in api_client.get(BASE).json()["items"])
    after = len(list(db_session.execute(select(Item).where(Item.user_id == dev_user.id)).scalars()))
    assert after == before
    assert api_client.delete(f"{BASE}/{record['id']}").status_code == 204


def test_inspiration_rejects_invalid_items_and_extra_fields(api_client):
    payload = {
        "worn_on": date.today().isoformat(), "occasion": "casual",
        "items": [{"name": "  ", "category": "top"}],
    }
    assert api_client.post(f"{BASE}/inspiration", json=payload).status_code == 422
    payload["items"] = [{"name": "外套", "category": "outerwear", "item_id": 1}]
    assert api_client.post(f"{BASE}/inspiration", json=payload).status_code == 422


def test_create_returns_snapshot_in_selection_order(api_client, items):
    resp = _create(api_client, [items[1].id, items[0].id], note="  面试  ")
    assert resp.status_code == 201

    body = resp.json()
    assert body["occasion"] == "work"
    assert body["note"] == "面试"
    assert [entry["name"] for entry in body["items"]] == ["牛仔裤", "白衬衫"]
    assert [entry["position"] for entry in body["items"]] == [0, 1]
    assert [entry["category"] for entry in body["items"]] == ["bottom", "top"]
    assert [entry["color"] for entry in body["items"]] == ["蓝色", "白色"]
    assert all(entry["item_available"] is True for entry in body["items"])
    assert "user_id" not in body


def test_worn_on_is_separate_from_created_at(api_client, items):
    """补记上周的穿搭：`worn_on` 是上周，`created_at` 是今天。"""
    last_week = date.today() - timedelta(days=7)
    body = _create(api_client, [items[0].id], worn_on=last_week).json()

    assert body["worn_on"] == last_week.isoformat()
    assert body["created_at"][:10] == date.today().isoformat()


def test_snapshot_survives_item_rename(api_client, db_session, items):
    outfit_id = _create(api_client, [items[0].id]).json()["id"]

    items[0].name = "改过名的衬衫"
    items[0].color = "红色"
    db_session.flush()

    entry = api_client.get(f"{BASE}/{outfit_id}").json()["items"][0]
    assert entry["name"] == "白衬衫"
    assert entry["color"] == "白色"


def test_snapshot_survives_item_deletion(api_client, db_session, items):
    outfit_id = _create(api_client, [items[0].id, items[1].id]).json()["id"]

    db_session.delete(items[0])
    db_session.flush()
    db_session.expire_all()

    resp = api_client.get(f"{BASE}/{outfit_id}")
    assert resp.status_code == 200

    entries = resp.json()["items"]
    # 顺序与快照都在；只有"跳回衣柜"的链接断了
    assert [entry["name"] for entry in entries] == ["白衬衫", "牛仔裤"]
    assert entries[0]["item_id"] is None
    assert entries[0]["item_available"] is False
    assert entries[1]["item_id"] == items[1].id
    assert entries[1]["item_available"] is True


def test_deleting_item_keeps_item_itself_untouched(api_client, db_session, items):
    """删记录不影响衣物；这条用例守住反方向。"""
    from app.models import Item

    outfit_id = _create(api_client, [items[0].id]).json()["id"]
    assert api_client.delete(f"{BASE}/{outfit_id}").status_code == 204

    remaining = db_session.execute(select(Item).where(Item.id == items[0].id))
    assert remaining.scalar_one_or_none() is not None


# ---------------------------------------------------------------------------
# 列表
# ---------------------------------------------------------------------------


def test_list_returns_summary_and_total(api_client, items):
    _create(api_client, [items[0].id, items[1].id, items[2].id, items[3].id], occasion="work")
    _create(api_client, [items[4].id], occasion="casual", worn_on=date.today() - timedelta(days=1))

    body = api_client.get(BASE).json()
    assert body["total"] == 2
    assert body["limit"] == 20 and body["offset"] == 0

    first, second = body["items"]
    # 按穿搭日期倒序：今天在昨天之前
    assert first["worn_on"] == date.today().isoformat()
    assert first["item_count"] == 4
    assert first["preview"] == ["白衬衫", "牛仔裤", "风衣"]
    assert second["occasion"] == "casual"
    assert "items" not in first  # 列表只给摘要


def test_list_pagination(api_client, items):
    for index in range(3):
        _create(
            api_client,
            [items[index].id],
            worn_on=date.today() - timedelta(days=index),
        )

    first_page = api_client.get(f"{BASE}?limit=2&offset=0").json()
    second_page = api_client.get(f"{BASE}?limit=2&offset=2").json()

    assert len(first_page["items"]) == 2
    assert len(second_page["items"]) == 1
    assert first_page["total"] == second_page["total"] == 3
    ids = {entry["id"] for entry in first_page["items"]} | {
        entry["id"] for entry in second_page["items"]
    }
    assert len(ids) == 3


def test_list_is_empty_initially(api_client):
    body = api_client.get(BASE).json()
    assert body["items"] == [] and body["total"] == 0


# ---------------------------------------------------------------------------
# 删除
# ---------------------------------------------------------------------------


def test_delete_outfit(api_client, items):
    outfit_id = _create(api_client, [items[0].id]).json()["id"]

    resp = api_client.delete(f"{BASE}/{outfit_id}")
    assert resp.status_code == 204
    assert resp.content == b""

    assert api_client.get(f"{BASE}/{outfit_id}").status_code == 404
    assert api_client.get(BASE).json()["total"] == 0


def test_delete_unknown_outfit_is_404(api_client):
    resp = api_client.delete(f"{BASE}/999999")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "outfit_not_found"


def test_delete_requires_origin(api_client, items):
    outfit_id = _create(api_client, [items[0].id]).json()["id"]
    api_client.headers.pop("Origin")
    assert api_client.delete(f"{BASE}/{outfit_id}").status_code == 403


# ---------------------------------------------------------------------------
# 越权
# ---------------------------------------------------------------------------


@pytest.fixture
def bob_item(db_session):
    """另一个用户的衣物 + 它的 user 行（越权用例两样都要）。"""
    from app.models import Item

    bob = make_user(db_session, "Bob")
    item = Item(user_id=bob.id, name="Bob 的夹克", category="outerwear", color="黑色")
    db_session.add(item)
    db_session.flush()
    return bob, item


def test_cannot_reference_another_users_item(api_client, items, bob_item):
    """混入一件别人的衣物 → 整条记录都不保存，且返回与"不存在"同形的 404。"""
    _bob, bob_item = bob_item
    resp = _create(api_client, [items[0].id, bob_item.id])
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "item_not_found"

    assert api_client.get(BASE).json()["total"] == 0


def test_other_users_outfit_is_invisible(api_client, db_session, bob_item):
    from app.models import Outfit, OutfitItem

    bob, bob_item = bob_item
    bob_ctx = make_context(bob)
    outfit = Outfit(user_id=bob_ctx.user_id, worn_on=date.today(), occasion="casual")
    outfit.items.append(
        OutfitItem(
            item_id=bob_item.id,
            item_name="Bob 的夹克",
            item_category="outerwear",
            item_color="黑色",
            position=0,
        )
    )
    db_session.add(outfit)
    db_session.flush()

    assert api_client.get(f"{BASE}/{outfit.id}").status_code == 404
    assert api_client.delete(f"{BASE}/{outfit.id}").status_code == 404
    assert api_client.get(BASE).json()["total"] == 0


# ---------------------------------------------------------------------------
# 非法输入
# ---------------------------------------------------------------------------


def test_rejects_empty_item_list(api_client):
    resp = _create(api_client, [])
    assert resp.status_code == 422


def test_rejects_more_than_ten_items(api_client, items):
    resp = _create(api_client, [item.id for item in items[:11]])
    assert resp.status_code == 422


def test_dedupes_item_ids(api_client, items):
    body = _create(api_client, [items[0].id, items[0].id, items[1].id]).json()
    assert [entry["name"] for entry in body["items"]] == ["白衬衫", "牛仔裤"]


def test_rejects_future_date(api_client, items):
    resp = _create(api_client, [items[0].id], worn_on=date.today() + timedelta(days=3))
    assert resp.status_code == 422


def test_rejects_date_before_year_2000(api_client, items):
    resp = _create(api_client, [items[0].id], worn_on=date(1999, 12, 31))
    assert resp.status_code == 422


def test_rejects_unknown_occasion(api_client, items):
    resp = _create(api_client, [items[0].id], occasion="funeral")
    assert resp.status_code == 422


def test_rejects_too_long_note(api_client, items):
    resp = _create(api_client, [items[0].id], note="很" * 201)
    assert resp.status_code == 422


def test_rejects_unknown_field(api_client, items):
    resp = api_client.post(
        BASE,
        json={
            "worn_on": date.today().isoformat(),
            "occasion": "work",
            "item_ids": [items[0].id],
            "user_id": 1,
        },
    )
    assert resp.status_code == 422


def test_create_requires_origin(api_client, items):
    api_client.headers.pop("Origin")
    resp = _create(api_client, [items[0].id])
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "origin_not_allowed"
