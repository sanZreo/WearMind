"""推荐反馈接口的测试（Phase 11）。

这里关心的不是"能不能存下来"，而是**目标是否可验证**：

| 场景 | 期望 |
|---|---|
| 正常打分 | 200，快照来自服务端的凭据（不是客户端提交的） |
| 同一目标再提交 | 只有一条，verdict 被覆盖（不叠加） |
| 编造 candidate_id / recommendation_id | 404，与"不是你的"同形 |
| 用别人的凭据 | 404 |
| 凭据过期 | 404 |
| 撤销 | 204 且幂等；撤销别人的没有任何效果 |
| 反馈会不会改偏好 | 不会（`GET /preferences` 一行不变） |

所有请求都带 `Origin`；开发身份下不需要 CSRF 令牌（`require_csrf` 只在解出会话时生效）。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

BASE = "/api/v1/recommendations"
FEEDBACK = "/api/v1/feedback"
ORIGIN = {"Origin": "http://localhost:3000"}

WARDROBE = [
    ("白色衬衫", "top", "白色"),
    ("灰色针织衫", "top", "灰色"),
    ("牛仔裤", "bottom", "蓝色"),
    ("小白鞋", "shoes", "白色"),
]


@pytest.fixture(autouse=True)
def _default_origin(api_client):
    api_client.headers.update(ORIGIN)
    yield
    api_client.headers.pop("Origin", None)


@pytest.fixture
def items(api_client):
    created = [
        api_client.post("/api/v1/items", json={"name": name, "category": category, "color": color})
        for name, category, color in WARDROBE
    ]
    assert all(response.status_code == 201 for response in created)
    return [response.json() for response in created]


@pytest.fixture
def recommendation(api_client, items):
    """跑一次真实推荐，返回 (凭据 id, 响应体)。"""
    body = api_client.post(BASE, json={}).json()
    assert body["recommendation_id"], "没有凭据就无法反馈"
    return body["recommendation_id"], body


def _put(api_client, recommendation_id, candidate_id, **payload):
    return api_client.put(f"{FEEDBACK}/{recommendation_id}/{candidate_id}", json=payload)


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------


def test_like_is_recorded_with_a_server_side_snapshot(api_client, recommendation):
    recommendation_id, body = recommendation
    candidate = body["candidates"][0]

    resp = _put(api_client, recommendation_id, candidate["candidate_id"], verdict="like")

    assert resp.status_code == 200
    saved = resp.json()
    assert saved["verdict"] == "like"
    assert saved["reason"] is None
    assert saved["recommendation_id"] == recommendation_id
    assert saved["candidate_id"] == candidate["candidate_id"]
    # 快照来自服务端的凭据，字段与这次候选一致
    assert [item["item_id"] for item in saved["items"]] == [
        item["item_id"] for item in candidate["items"]
    ]
    assert saved["items"][0]["name"] == candidate["items"][0]["name"]
    # 版本与来源跟着凭据走
    assert saved["rules_version"] == "rules-2"
    assert saved["source"] == "rules"
    assert saved["worn_on"] == body["worn_on"]
    assert saved["occasion"] == body["occasion"]


def test_reason_is_an_enum_and_is_returned(api_client, recommendation):
    recommendation_id, body = recommendation

    resp = _put(
        api_client,
        recommendation_id,
        body["candidates"][0]["candidate_id"],
        verdict="dislike",
        reason="wrong_occasion",
    )

    assert resp.status_code == 200
    assert resp.json()["reason"] == "wrong_occasion"


def test_submitting_again_overwrites_instead_of_stacking(api_client, recommendation):
    recommendation_id, body = recommendation
    candidate_id = body["candidates"][0]["candidate_id"]

    _put(api_client, recommendation_id, candidate_id, verdict="like")
    second = _put(
        api_client, recommendation_id, candidate_id, verdict="dislike", reason="not_my_style"
    )

    assert second.status_code == 200
    assert second.json()["verdict"] == "dislike"
    # 同一个 id（覆盖，不是新增）
    listing = api_client.get(FEEDBACK).json()
    assert listing["total"] == 1
    assert listing["items"][0]["id"] == second.json()["id"]


def test_each_candidate_can_carry_its_own_feedback(api_client, recommendation):
    recommendation_id, body = recommendation
    assert len(body["candidates"]) >= 2

    _put(api_client, recommendation_id, body["candidates"][0]["candidate_id"], verdict="like")
    _put(api_client, recommendation_id, body["candidates"][1]["candidate_id"], verdict="dislike")

    listing = api_client.get(FEEDBACK).json()
    assert listing["total"] == 2
    assert {item["candidate_id"] for item in listing["items"]} == {
        body["candidates"][0]["candidate_id"],
        body["candidates"][1]["candidate_id"],
    }


# ---------------------------------------------------------------------------
# 目标验证
# ---------------------------------------------------------------------------


def test_unknown_candidate_id_is_a_404(api_client, recommendation):
    recommendation_id, _body = recommendation

    resp = _put(api_client, recommendation_id, 99, verdict="like")

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "feedback_target_not_found"


@pytest.mark.parametrize(
    "receipt_id",
    [
        "0" * 32,  # 格式对但不存在
        "not-a-receipt",  # 格式就不对
        "A" * 32,  # 大写不是我们的形态
        "0" * 31,  # 长度不对
    ],
)
def test_forged_recommendation_id_is_a_404(api_client, items, receipt_id):
    resp = _put(api_client, receipt_id, 1, verdict="like")

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "feedback_target_not_found"


def test_path_traversal_in_the_receipt_id_goes_nowhere(api_client, items):
    """路径片段不会被当成文件系统路径 —— 它要么不匹配路由，要么就是个 404。"""
    resp = api_client.put(f"{FEEDBACK}/..%2F..%2Fetc%2Fpasswd/1", json={"verdict": "like"})

    assert resp.status_code in (404, 422)
    assert resp.status_code != 500


def test_another_users_receipt_is_a_404(api_client, db_session, recommendation):
    """别人的凭据：同形 404，不区分"不存在"与"不是你的"。"""
    from tests.factories import make_user

    recommendation_id, _body = recommendation
    eve = make_user(db_session, "Eve")

    # 把凭据改挂到另一个**真实存在**的用户名下 —— 模拟"你拿到了别人的 id"
    from app.models import RecommendationReceipt
    from sqlalchemy import select

    other = db_session.execute(select(RecommendationReceipt)).scalar_one()
    other.user_id = eve.id
    db_session.flush()

    resp = _put(api_client, recommendation_id, 1, verdict="like")

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "feedback_target_not_found"


def test_expired_receipt_cannot_be_scored(api_client, db_session, recommendation):
    from app.models import RecommendationReceipt
    from sqlalchemy import select

    recommendation_id, _body = recommendation
    row = db_session.execute(select(RecommendationReceipt)).scalar_one()
    row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    db_session.flush()

    resp = _put(api_client, recommendation_id, 1, verdict="like")

    assert resp.status_code == 404


def test_receipt_is_issued_with_the_configured_ttl(api_client, db_session, recommendation):
    from app.core.config import get_settings
    from app.models import RecommendationReceipt
    from sqlalchemy import select

    _recommendation_id, _body = recommendation
    row = db_session.execute(select(RecommendationReceipt)).scalar_one()

    ttl = row.expires_at - row.created_at
    expected = timedelta(hours=get_settings().feedback_receipt_ttl_hours)
    assert abs(ttl - expected) < timedelta(seconds=5)


# ---------------------------------------------------------------------------
# 撤销
# ---------------------------------------------------------------------------


def test_revoke_deletes_and_is_idempotent(api_client, recommendation):
    recommendation_id, body = recommendation
    candidate_id = body["candidates"][0]["candidate_id"]
    _put(api_client, recommendation_id, candidate_id, verdict="like")

    first = api_client.delete(f"{FEEDBACK}/{recommendation_id}/{candidate_id}")
    second = api_client.delete(f"{FEEDBACK}/{recommendation_id}/{candidate_id}")

    assert first.status_code == 204
    assert second.status_code == 204
    assert api_client.get(FEEDBACK).json()["total"] == 0


def test_revoke_does_not_touch_someone_elses_feedback(api_client, db_session, recommendation):
    from app.models import RecommendationFeedback
    from sqlalchemy import select

    from tests.factories import make_user

    recommendation_id, body = recommendation
    candidate_id = body["candidates"][0]["candidate_id"]
    _put(api_client, recommendation_id, candidate_id, verdict="like")

    # 换一个用户来删同一条（模拟另一个账号拿到同一个凭据 id）
    eve = make_user(db_session, "Eve")
    row = db_session.execute(select(RecommendationFeedback)).scalar_one()
    row.user_id = eve.id
    db_session.flush()

    resp = api_client.delete(f"{FEEDBACK}/{recommendation_id}/{candidate_id}")

    assert resp.status_code == 204
    remaining = db_session.execute(select(RecommendationFeedback)).scalars().all()
    assert len(remaining) == 1


# ---------------------------------------------------------------------------
# 列表
# ---------------------------------------------------------------------------


def test_list_is_scoped_and_filterable(api_client, items):
    first = api_client.post(BASE, json={}).json()
    second = api_client.post(BASE, json={}).json()

    _put(api_client, first["recommendation_id"], 1, verdict="like")
    _put(api_client, second["recommendation_id"], 1, verdict="dislike", reason="fit")

    everything = api_client.get(FEEDBACK).json()
    assert everything["total"] == 2

    only_first = api_client.get(
        FEEDBACK, params={"recommendation_id": first["recommendation_id"]}
    ).json()
    assert only_first["total"] == 1
    assert only_first["items"][0]["recommendation_id"] == first["recommendation_id"]


def test_list_rejects_absurd_pagination(api_client):
    assert api_client.get(FEEDBACK, params={"limit": 0}).status_code == 422
    assert api_client.get(FEEDBACK, params={"limit": 51}).status_code == 422
    assert api_client.get(FEEDBACK, params={"offset": -1}).status_code == 422


# ---------------------------------------------------------------------------
# 输入校验与安全
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"verdict": "meh"},
        {"verdict": "like", "reason": "too_expensive"},
        {"verdict": "like", "reason": "x" * 100},
        {"verdict": "like", "item_id": 1},
        {"verdict": "like", "signature": "1-2-3"},
        {"verdict": "like", "user_id": 2},
        {},
    ],
)
def test_invalid_payload_is_rejected(api_client, recommendation, payload):
    recommendation_id, body = recommendation

    resp = api_client.put(
        f"{FEEDBACK}/{recommendation_id}/{body['candidates'][0]['candidate_id']}", json=payload
    )

    assert resp.status_code == 422


def test_missing_origin_is_rejected(api_client, recommendation):
    recommendation_id, body = recommendation

    resp = api_client.put(
        f"{FEEDBACK}/{recommendation_id}/{body['candidates'][0]['candidate_id']}",
        json={"verdict": "like"},
        headers={"Origin": ""},
    )

    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "origin_not_allowed"


def test_missing_identity_is_401(api_client, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DEV_USER_ENABLED", "false")
    monkeypatch.setenv("COOKIE_SECURE", "true")
    # Phase 14：生产环境还要求有数据库、CORS 是 https 公网地址，否则 Settings 构造期失败
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://wearmind:synthetic@localhost:5432/wm")
    monkeypatch.setenv("CORS_ORIGINS", "https://wearmind.example.com")

    prod_headers = {"Origin": "https://wearmind.example.com"}
    assert (
        api_client.put(
            f"{FEEDBACK}/{'0' * 32}/1", json={"verdict": "like"}, headers=prod_headers
        ).status_code
        == 401
    )
    assert api_client.get(FEEDBACK).status_code == 401


def test_feedback_never_touches_explicit_preferences(api_client, recommendation):
    """点"喜欢"不是"把某件衣物写进偏好"——偏好表必须一行不变。"""
    before = api_client.get("/api/v1/preferences").json()
    recommendation_id, body = recommendation

    _put(
        api_client,
        recommendation_id,
        body["candidates"][0]["candidate_id"],
        verdict="like",
        reason="fit",
    )

    after = api_client.get("/api/v1/preferences").json()
    assert after["style"] == before["style"]
    assert after["avoid"] == before["avoid"]
    assert after["updated_at"] == before["updated_at"]


def test_recommendation_can_still_be_saved_as_an_outfit(api_client, recommendation):
    """反馈与"保存为穿搭记录"是两件事，互不影响。"""
    recommendation_id, body = recommendation
    _put(api_client, recommendation_id, body["candidates"][0]["candidate_id"], verdict="dislike")

    saved = api_client.post(
        "/api/v1/outfits",
        json={
            "worn_on": body["worn_on"],
            "occasion": body["occasion"],
            "item_ids": [item["item_id"] for item in body["candidates"][0]["items"]],
        },
    )

    assert saved.status_code == 201


# ---------------------------------------------------------------------------
# 凭据：内容与生命周期
# ---------------------------------------------------------------------------


def test_receipt_records_exactly_the_candidates_that_were_served(api_client, db_session, recommendation):
    from app.models import RecommendationReceipt
    from app.services.recommendation_rules import combination_signature
    from sqlalchemy import select

    recommendation_id, body = recommendation
    row = db_session.execute(select(RecommendationReceipt)).scalar_one()

    assert row.id == recommendation_id
    assert len(row.candidates) == len(body["candidates"])
    for stored, served in zip(row.candidates, body["candidates"], strict=True):
        assert stored["candidate_id"] == served["candidate_id"]
        assert [item["item_id"] for item in stored["items"]] == [
            item["item_id"] for item in served["items"]
        ]
        assert stored["signature"] == combination_signature(
            item["item_id"] for item in served["items"]
        )
    # 只存展示需要的东西：没有图片、没有模型输出、没有提示词
    assert all(set(item) == {"item_id", "name", "category", "color"} for c in row.candidates for item in c["items"])


def test_empty_wardrobe_issues_no_receipt(api_client):
    """没有候选就没有可反馈的目标 —— 不制造一个"空的凭据"。"""
    body = api_client.post(BASE, json={}).json()

    assert body["status"] == "empty_wardrobe"
    assert body["recommendation_id"] is None


def test_expired_receipt_without_feedback_is_purged_on_the_next_generation(
    api_client, db_session, recommendation
):
    from app.models import RecommendationReceipt
    from sqlalchemy import select

    _recommendation_id, _body = recommendation
    expired = db_session.execute(select(RecommendationReceipt)).scalar_one()
    expired.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    expired_id = expired.id
    db_session.flush()

    api_client.post(BASE, json={})

    remaining = set(db_session.execute(select(RecommendationReceipt.id)).scalars())
    assert expired_id not in remaining


def test_expired_receipt_with_feedback_is_kept(api_client, db_session, recommendation):
    """有反馈的凭据要留着 —— 否则用户看到推荐变了却找不到原因。"""
    from app.models import RecommendationReceipt
    from sqlalchemy import select

    recommendation_id, body = recommendation
    _put(api_client, recommendation_id, body["candidates"][0]["candidate_id"], verdict="like")
    expired = db_session.execute(select(RecommendationReceipt)).scalar_one()
    expired.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    db_session.flush()

    api_client.post(BASE, json={})

    remaining = set(db_session.execute(select(RecommendationReceipt.id)).scalars())
    assert recommendation_id in remaining
    # 但已经不能再提交新的反馈（过期就是过期）
    assert _put(api_client, recommendation_id, body["candidates"][-1]["candidate_id"], verdict="like").status_code == 404


def test_receipt_beyond_the_retention_window_is_purged_with_its_feedback(
    api_client, db_session, recommendation
):
    from app.core.config import get_settings
    from app.models import RecommendationFeedback, RecommendationReceipt
    from sqlalchemy import select

    recommendation_id, body = recommendation
    _put(api_client, recommendation_id, body["candidates"][0]["candidate_id"], verdict="like")

    row = db_session.execute(select(RecommendationReceipt)).scalar_one()
    row.created_at = datetime.now(UTC) - timedelta(
        days=get_settings().feedback_retention_days + 1
    )
    db_session.flush()

    api_client.post(BASE, json={})

    # 旧凭据（以及挂在它上面的反馈）一起被清掉；刚刚这次生成的那条不算
    remaining = set(db_session.execute(select(RecommendationReceipt.id)).scalars())
    assert recommendation_id not in remaining
    assert db_session.execute(select(RecommendationFeedback.id)).scalars().all() == []
    assert api_client.get(FEEDBACK).json()["total"] == 0


# ---------------------------------------------------------------------------
# 闭环：反馈真的改变了下一次候选
# ---------------------------------------------------------------------------


def test_disliking_a_combination_removes_it_from_the_next_run(api_client, items):
    first = api_client.post(BASE, json={}).json()
    rejected = frozenset(item["item_id"] for item in first["candidates"][0]["items"])

    _put(
        api_client,
        first["recommendation_id"],
        first["candidates"][0]["candidate_id"],
        verdict="dislike",
    )

    second = api_client.post(BASE, json={}).json()
    combinations = [
        frozenset(item["item_id"] for item in candidate["items"])
        for candidate in second["candidates"]
    ]

    assert rejected not in combinations


def test_revoking_the_feedback_restores_the_original_result(api_client, items):
    baseline = api_client.post(BASE, json={}).json()
    candidate_id = baseline["candidates"][0]["candidate_id"]
    first = frozenset(item["item_id"] for item in baseline["candidates"][0]["items"])

    _put(api_client, baseline["recommendation_id"], candidate_id, verdict="dislike")
    api_client.delete(f"{FEEDBACK}/{baseline['recommendation_id']}/{candidate_id}")

    again = api_client.post(BASE, json={}).json()
    assert frozenset(item["item_id"] for item in again["candidates"][0]["items"]) == first


def test_only_the_disliked_combination_is_affected(api_client, items):
    """不把"不喜欢这套"解释成"不喜欢其中每件衣物"。"""
    first = api_client.post(BASE, json={}).json()
    rejected = first["candidates"][0]
    _put(
        api_client,
        first["recommendation_id"],
        rejected["candidate_id"],
        verdict="dislike",
        reason="not_my_style",
    )

    second = api_client.post(BASE, json={}).json()
    served = {item["item_id"] for candidate in second["candidates"] for item in candidate["items"]}

    # 那套里的每件衣物都还在别的组合里出现（不是被拉黑）
    assert {item["item_id"] for item in rejected["items"]} & served
