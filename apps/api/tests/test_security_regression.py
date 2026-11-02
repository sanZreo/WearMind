"""Phase 13 的核心安全回归（只补**真实缺口**，不重复既有矩阵）。

已有的覆盖（不再重复写一遍）：

| 主题 | 已有文件 |
|---|---|
| CSRF / Origin / CORS 矩阵 | `test_csrf_api.py`、`test_error_headers.py` |
| Cookie 属性（HttpOnly / SameSite / Secure） | `test_auth_api.py`、`test_config.py` |
| 跨用户读写与 404 同形 | `test_data_isolation.py`、`test_item_images_api.py` |
| 反馈凭据：伪造 / 过期 / 跨用户 / 路径穿越 | `test_feedback_api.py` |
| 提交结果未知 | `test_item_image_transaction.py`、`test_draft_service.py` |
| Worker 额度、锁、并发清理 | `test_worker_cleanup.py`、`test_cleanup_race.py` |

这里补的是三处**没有别的测试能覆盖**的地方：

1. 限流在**并发**下会不会被绕过（单线程的 `hit()` 测试证明不了这一点）；
2. 过期边界是"到点即失效"还是"过了才失效"（差一秒的策略差异）；
3. 在线模型**未配置**时是否真的一个请求都不发（Fake / Unconfigured 不得冒充真实服务）。
"""

from __future__ import annotations

import threading
import uuid
from datetime import timedelta

import pytest
from app.api.deps import get_llm_client_dep
from app.core.config import Settings
from app.core.user_context import UserContext, UserOrigin
from app.db.retention import utcnow
from app.llm import LlmClient
from app.llm.providers import UnconfiguredProvider
from app.models.draft_image import DraftImage
from app.models.recommendation import RecommendationReceipt
from app.repositories.draft_image_repository import DraftImageRepository
from app.repositories.receipt_repository import ReceiptRepository
from app.services.rate_limit import MemoryRateLimiter

from tests.factories import make_user

# ---------------------------------------------------------------------------
# 1. 并发配额：不能被线程绕过
# ---------------------------------------------------------------------------


def test_rate_limiter_has_no_concurrency_bypass():
    """20 个线程同时打同一个 key、上限 5 → **恰好** 5 个通过。

    `MemoryRateLimiter` 用 `threading.Lock` 而不是 asyncio 锁，正是因为它跑在线程池里。
    这条用例是那把锁的守卫：去掉它，"先读后写"的窗口会让通过的次数超过上限，
    而且只在负载高时出现 —— 单线程用例永远测不出来。
    """
    limiter = MemoryRateLimiter()
    allowed: list[int] = []
    lock = threading.Lock()
    start = threading.Barrier(20)

    def _attempt() -> None:
        start.wait(timeout=10)
        decision = limiter.hit("login_ip:127.0.0.1", limit=5, window=timedelta(minutes=1))
        if decision.allowed:
            with lock:
                allowed.append(1)

    threads = [threading.Thread(target=_attempt) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
        assert not thread.is_alive()

    assert len(allowed) == 5, f"并发下限额被绕过：{len(allowed)} 次通过"


# ---------------------------------------------------------------------------
# 2. 过期边界：到点即失效
# ---------------------------------------------------------------------------


@pytest.fixture
def committed_ctx(db_engine):
    """真实提交的用户与上下文。

    边界用例**不能**跑在 `db_session` 的外层事务里：PostgreSQL 的 `now()` 是
    **事务开始时刻**，而外层事务比插入更早开始 —— 于是"此刻过期"的行在同一个事务里
    看起来仍然有效。真实请求里每个请求一个事务，所以这种写法反而会把一个不存在的
    宽容期测出来。这里改用独立事务：先提交、再新开一个事务去查。
    """
    from app.models import User
    from sqlalchemy import delete
    from sqlalchemy.orm import Session

    with Session(bind=db_engine) as session:
        user = make_user(session, f"p13-boundary-{uuid.uuid4().hex[:8]}")
        session.commit()
        user_id, public_id = user.id, user.public_id

    try:
        yield UserContext(
            user_id=user_id, public_id=public_id, origin=UserOrigin.development_identity
        )
    finally:
        with Session(bind=db_engine) as session:
            session.execute(delete(User).where(User.id == user_id))
            session.commit()


def test_draft_asset_expires_exactly_at_the_boundary(db_engine, committed_ctx):
    """`expires_at <= now` 判过期：写到"此刻"就等于已经过期。"""
    from sqlalchemy.orm import Session

    keys = {"expired": f"{uuid.uuid4().hex}.jpg", "live": f"{uuid.uuid4().hex}.jpg"}
    with Session(bind=db_engine) as session:
        just_expired = DraftImage(
            user_id=committed_ctx.user_id,
            storage_key=keys["expired"],
            content_type="image/jpeg",
            byte_size=1,
            width=1,
            height=1,
            expires_at=utcnow(),
        )
        still_live = DraftImage(
            user_id=committed_ctx.user_id,
            storage_key=keys["live"],
            content_type="image/jpeg",
            byte_size=1,
            width=1,
            height=1,
            expires_at=utcnow() + timedelta(hours=1),
        )
        session.add_all([just_expired, still_live])
        session.commit()
        expired_id, live_id = just_expired.id, still_live.id

    # 新事务（= 一次新请求）里再看：此刻过期的那条必须已经不可读
    with Session(bind=db_engine) as session:
        repo = DraftImageRepository(session, committed_ctx)
        assert repo.get_live(expired_id) is None, "到点就该失效，不能多给一秒"
        assert repo.get_live(live_id) is not None


def test_receipt_expires_exactly_at_the_boundary(db_engine, committed_ctx):
    from sqlalchemy.orm import Session

    ids = []
    with Session(bind=db_engine) as session:
        for expires_at in (utcnow(), utcnow() + timedelta(hours=1)):
            receipt = RecommendationReceipt(
                id=uuid.uuid4().hex,
                user_id=committed_ctx.user_id,
                worn_on=utcnow().date(),
                occasion="work",
                variant=0,
                source="rules",
                rules_version="rules-2",
                candidates=[
                    {
                        "candidate_id": 1,
                        "signature": "1",
                        "items": [{"item_id": 1, "name": "x", "category": "top", "color": None}],
                    }
                ],
                expires_at=expires_at,
            )
            session.add(receipt)
            ids.append(receipt.id)
        session.commit()

    with Session(bind=db_engine) as session:
        repo = ReceiptRepository(session, committed_ctx)
        assert repo.get(ids[0]) is None, "过期凭据不能再打分"
        assert repo.get(ids[1]) is not None


# ---------------------------------------------------------------------------
# 3. 未配置的在线模型：不发请求、不假装成功
# ---------------------------------------------------------------------------


def test_unconfigured_online_model_never_touches_the_network(monkeypatch):
    """缺 Key 时必须构造出 `UnconfiguredProvider`，而且**一次网络调用都不发**。"""
    calls: list[object] = []

    import httpx2

    def _forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("未配置的模型不允许发起网络请求")

    monkeypatch.setattr(httpx2.Client, "request", _forbidden, raising=False)
    monkeypatch.setattr(httpx2.Client, "send", _forbidden, raising=False)

    settings = Settings(
        _env_file=None,
        llm_provider="online",
        online_model_base_url="https://api.invalid/v1",
        online_model_name="some-model",
        online_model_api_key="",  # 关键：没有 Key
        llm_max_retries=0,
    )
    client = LlmClient(settings, sleep=lambda _s: None)

    assert isinstance(client._provider, UnconfiguredProvider)
    assert client.info.unavailable_reason is not None
    assert calls == [], "构造与能力查询阶段就不该有任何出站调用"


def test_unconfigured_model_falls_back_to_rules(api_client, db_session, monkeypatch):
    """推荐接口在模型未配置时给**规则结果**，不编造模型解释。"""
    api_client.headers.update({"Origin": "http://localhost:3000"})
    for name, category in (("白衬衫", "top"), ("灰针织衫", "top"), ("牛仔裤", "bottom")):
        assert (
            api_client.post(
                "/api/v1/items", json={"name": name, "category": category}
            ).status_code
            == 201
        )

    settings = Settings(
        _env_file=None,
        llm_provider="online",
        online_model_base_url="https://api.invalid/v1",
        online_model_name="some-model",
        online_model_api_key="",
        llm_max_retries=0,
    )
    client = LlmClient(settings, sleep=lambda _s: None)
    api_client.app.dependency_overrides[get_llm_client_dep] = lambda: client
    try:
        resp = api_client.post("/api/v1/recommendations", json={})
    finally:
        api_client.app.dependency_overrides.pop(get_llm_client_dep, None)

    assert resp.status_code == 200
    body = resp.json()
    assert body["source"] == "rules"
    assert body["model"] is None, "没调用模型就不能报出一个模型身份"


def test_production_refuses_development_identity():
    """生产环境开着开发身份 = 任何人都能以固定用户身份操作，必须启动即失败。"""
    with pytest.raises(ValueError):
        Settings(
            _env_file=None,
            app_env="production",
            cookie_secure=True,
            dev_user_enabled=True,
            dev_user_public_id="8f3a1c2e-0b7d-4e5f-9a61-2c4d8e7b1f30",
        )
