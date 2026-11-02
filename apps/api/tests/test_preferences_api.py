"""显式偏好 API 的测试（Phase 6）。

覆盖四类边界：

1. 读写清除的正常语义（含"替换而非追加"、幂等清除）；
2. 有界：数量、长度、空白标签；
3. 来源隔离：替换/清除只动 `user_explicit`，不碰未来的 `model_inferred`；
4. 跨用户：A 的偏好不出现在 B 的视图里，B 的写入不影响 A。
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from tests.factories import make_context, make_user

BASE = "/api/v1/preferences"
ORIGIN = {"Origin": "http://localhost:3000"}


@pytest.fixture(autouse=True)
def _default_origin(api_client):
    api_client.headers.update(ORIGIN)
    yield
    api_client.headers.pop("Origin", None)


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------


def test_get_without_any_preference_returns_empty(api_client):
    resp = api_client.get(BASE)
    assert resp.status_code == 200

    body = resp.json()
    assert body["style"] == []
    assert body["avoid"] == []
    assert body["updated_at"] is None
    # 上限随响应返回，客户端不必抄常量
    assert body["limits"]["max_per_kind"] == 8
    assert body["limits"]["max_tag_length"] == 32


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------


def test_put_then_get_roundtrip(api_client):
    resp = api_client.put(BASE, json={"style": ["简约", "通勤"], "avoid": ["荧光色"]})
    assert resp.status_code == 200

    body = resp.json()
    assert [tag["label"] for tag in body["style"]] == ["简约", "通勤"]
    assert [tag["label"] for tag in body["avoid"]] == ["荧光色"]
    assert all(tag["source"] == "user_explicit" for tag in body["style"] + body["avoid"])
    assert body["updated_at"] is not None

    again = api_client.get(BASE).json()
    assert [tag["label"] for tag in again["style"]] == ["简约", "通勤"]


def test_put_replaces_instead_of_appending(api_client):
    api_client.put(BASE, json={"style": ["简约"], "avoid": ["荧光色"]})
    resp = api_client.put(BASE, json={"style": ["复古"], "avoid": []})
    assert resp.status_code == 200

    body = resp.json()
    assert [tag["label"] for tag in body["style"]] == ["复古"]
    assert body["avoid"] == []


def test_put_dedupes_and_trims(api_client):
    resp = api_client.put(BASE, json={"style": ["  简约 ", "简约", "通勤"], "avoid": []})
    assert resp.status_code == 200
    assert [tag["label"] for tag in resp.json()["style"]] == ["简约", "通勤"]


def test_put_accepts_empty_lists_as_clear(api_client):
    api_client.put(BASE, json={"style": ["简约"], "avoid": ["荧光色"]})
    resp = api_client.put(BASE, json={"style": [], "avoid": []})
    assert resp.status_code == 200
    body = resp.json()
    assert body["style"] == [] and body["avoid"] == []
    assert body["updated_at"] is None


# ---------------------------------------------------------------------------
# 有界
# ---------------------------------------------------------------------------


def test_put_rejects_more_than_eight_style_tags(api_client):
    resp = api_client.put(BASE, json={"style": [f"风格{i}" for i in range(9)], "avoid": []})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "validation_error"


def test_put_rejects_label_longer_than_32(api_client):
    resp = api_client.put(BASE, json={"style": ["很" * 33], "avoid": []})
    assert resp.status_code == 422


def test_put_rejects_blank_label(api_client):
    resp = api_client.put(BASE, json={"style": ["   "], "avoid": []})
    assert resp.status_code == 422


def test_put_rejects_unknown_field(api_client):
    """客户端不能顺手塞 `user_id` 或任何未声明字段。"""
    resp = api_client.put(BASE, json={"style": [], "avoid": [], "user_id": 1})
    assert resp.status_code == 422


def test_put_requires_origin(api_client):
    api_client.headers.pop("Origin")
    resp = api_client.put(BASE, json={"style": ["简约"], "avoid": []})
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "origin_not_allowed"


# ---------------------------------------------------------------------------
# 清除
# ---------------------------------------------------------------------------


def test_delete_clears_explicit_preferences(api_client):
    api_client.put(BASE, json={"style": ["简约"], "avoid": ["荧光色"]})

    resp = api_client.delete(BASE)
    assert resp.status_code == 204
    assert resp.content == b""

    body = api_client.get(BASE).json()
    assert body["style"] == [] and body["avoid"] == []


def test_delete_is_idempotent(api_client):
    assert api_client.delete(BASE).status_code == 204
    assert api_client.delete(BASE).status_code == 204


def test_delete_requires_origin(api_client):
    api_client.headers.pop("Origin")
    assert api_client.delete(BASE).status_code == 403


# ---------------------------------------------------------------------------
# 来源隔离（显式 vs 推断）
# ---------------------------------------------------------------------------


def test_replace_does_not_touch_model_inferred_tags(api_client, db_session, dev_user):
    """将来模型写入的推断条目，不能被用户的一次保存抹掉。"""
    from app.models import PreferenceTag

    db_session.add(
        PreferenceTag(
            user_id=dev_user.id,
            kind="style",
            label="推断：偏冷色",
            source="model_inferred",
        )
    )
    db_session.flush()

    api_client.put(BASE, json={"style": ["简约"], "avoid": []})
    api_client.delete(BASE)

    remaining = (
        db_session.execute(
            select(PreferenceTag).where(PreferenceTag.user_id == dev_user.id)
        )
        .scalars()
        .all()
    )
    assert [tag.label for tag in remaining] == ["推断：偏冷色"]
    assert remaining[0].source == "model_inferred"


def test_get_returns_inferred_together_with_explicit(api_client, db_session, dev_user):
    from app.models import PreferenceTag

    api_client.put(BASE, json={"style": ["简约"], "avoid": []})
    db_session.add(
        PreferenceTag(
            user_id=dev_user.id, kind="style", label="推断：冷色", source="model_inferred"
        )
    )
    db_session.flush()

    body = api_client.get(BASE).json()
    labels = {tag["label"]: tag["source"] for tag in body["style"]}
    assert labels == {"简约": "user_explicit", "推断：冷色": "model_inferred"}


# ---------------------------------------------------------------------------
# 跨用户
# ---------------------------------------------------------------------------


def test_other_users_preferences_are_invisible(api_client, db_session, dev_user):
    """API 只能看到 dev 用户自己的条目（另一个用户的写入不串进来）。"""
    from app.repositories.preference_repository import PreferenceRepository

    bob = make_user(db_session, "Bob")
    PreferenceRepository(db_session, make_context(bob)).replace_explicit(
        style=["Bob 的风格"], avoid=[]
    )

    body = api_client.get(BASE).json()
    assert body["style"] == []

    api_client.put(BASE, json={"style": ["我的风格"], "avoid": []})

    bob_tags = PreferenceRepository(db_session, make_context(bob)).list_tags()
    assert [tag.label for tag in bob_tags] == ["Bob 的风格"]
