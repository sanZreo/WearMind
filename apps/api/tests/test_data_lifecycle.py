"""Phase 19：导出、删号与账号恢复的 API/服务测试。

全部跑在 `db_session` 的外层事务里（最终 rollback），文件写在 `tmp_path`。
**不碰真实上传目录、不读真实秘密、不发真实邮件**。
"""

from __future__ import annotations

import contextlib
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app.core.config import AppEnv, MailBackend, Settings
from app.models.auth_identity import AuthIdentity
from app.models.data_lifecycle import AccountDeletionJob, AuthToken, DataExportJob
from app.models.draft_image import DraftImage
from app.models.enums import UserRole, UserStatus, WorkerTaskName
from app.models.item import Item
from app.models.item_image import ItemImage
from app.models.model_catalog import ModelCatalogEntry, ModelProvider
from app.models.preference import PreferenceTag
from app.models.user import User
from app.models.user_model import UserModelConfig
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession
from sqlalchemy.orm import sessionmaker
from wearmind_worker.cleanup import Budget, run_account_deletions, run_exports

PASSWORD = "correct horse battery"
ORIGIN = {"Origin": "http://localhost:3000"}
BASE = "/api/v1"


def _csrf(c) -> str:
    return c.get(f"{BASE}/auth/csrf").json()["csrf_token"]


def _headers(c, *, csrf: bool = True) -> dict[str, str]:
    headers = dict(ORIGIN)
    if csrf:
        headers["X-CSRF-Token"] = _csrf(c)
    return headers


def _register(c, *, email: str | None = None) -> str:
    email = email or f"p19-{uuid.uuid4().hex[:10]}@example.test"
    resp = c.post(
        f"{BASE}/auth/register",
        json={"email": email, "password": PASSWORD},
        headers=ORIGIN,
    )
    assert resp.status_code == 201, resp.text
    return email


def _user_id(db: DbSession, email: str) -> int:
    identity = db.execute(
        select(AuthIdentity).where(AuthIdentity.subject == email)
    ).scalar_one()
    return identity.user_id


@contextlib.contextmanager
def _world(db_session: DbSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, mail: str):
    """按指定邮件后端搭一套隔离 API。

    邮件是否启用必须由**部署配置**决定（`Settings` 在请求期重新读取），
    所以这里改环境变量再建 app，而不是替换 `get_mailer` —— 后者会绕过
    `mail_delivery_enabled` 这道判断，测的就不是真实接线了。
    """
    from app.api.deps import get_db_session
    from app.main import create_app
    from fastapi.testclient import TestClient

    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DEV_USER_ENABLED", "false")
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "exports"))
    monkeypatch.setenv("MAIL_BACKEND", mail)
    monkeypatch.setenv("MAIL_FAKE_OUTBOX_DIR", str(tmp_path / "outbox"))

    app = create_app()
    app.dependency_overrides[get_db_session] = lambda: db_session
    try:
        with TestClient(app) as alice_client, TestClient(app) as bob_client:
            yield alice_client, bob_client, db_session, tmp_path
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def world(db_session: DbSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    with _world(db_session, monkeypatch, tmp_path, mail="fake") as value:
        yield value


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------


def test_export_requires_password_confirmation(world):
    alice, _bob, _db, _tmp = world
    _register(alice)

    denied = alice.post(
        f"{BASE}/me/export",
        json={"confirm_password": "wrong-password"},
        headers=_headers(alice),
    )
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "password_confirmation_failed"


def test_export_contains_own_data_and_no_secrets(world):
    alice, _bob, db, _tmp = world
    email = _register(alice)
    user = db.get(User, _user_id(db, email))

    db.add_all(
        [
            Item(user_id=user.id, name="白衬衫", category="top", color="白色"),
            PreferenceTag(user_id=user.id, kind="style", label="简约"),
        ]
    )
    provider = ModelProvider(
        slug="p19-deepseek",
        display_name="DeepSeek",
        base_url="https://api.deepseek.com/v1",
        enabled=True,
        allow_personal_key=True,
    )
    db.add(provider)
    db.flush()
    db.add(
        ModelCatalogEntry(
            provider_id=provider.id,
            model_key="deepseek-flash",
            display_name="DeepSeek Flash",
            supports_vision=True,
            enabled=True,
        )
    )
    db.add(
        UserModelConfig(
            user_id=user.id,
            provider_id=provider.id,
            model_key="deepseek-flash",
            display_name="我的 Key",
            secret_ciphertext=b"v1-SUPER-SECRET-CIPHERTEXT",
            enabled=True,
        )
    )
    db.flush()

    created = alice.post(
        f"{BASE}/me/export",
        json={"confirm_password": PASSWORD},
        headers=_headers(alice),
    )
    assert created.status_code == 201, created.text
    job = created.json()
    assert job["state"] == "ready"
    assert job["counts"]["items"] == 1
    assert job["download_filename"].startswith("wearmind-export-")
    assert "/" not in job["download_filename"]

    download = alice.get(f"{BASE}/me/export/{job['id']}/download")
    assert download.status_code == 200
    assert download.headers["cache-control"] == "no-store"
    assert "attachment" in download.headers["content-disposition"]

    payload = download.json()
    assert payload["scope"]["images_included"] is False
    assert "image_files" in payload["scope"]["excluded"]
    assert payload["items"][0]["name"] == "白衬衫"
    assert payload["items"][0]["has_image"] is False
    assert payload["preferences"][0]["label"] == "简约"
    assert payload["account"]["email"] == email
    assert payload["personal_models"][0]["display_name"] == "我的 Key"

    # `scope.excluded` 会**写出**这些字段名（告诉用户排除了什么），
    # 因此扫描秘密时先把 scope 摘掉，只看真正的数据区。
    body = {key: value for key, value in payload.items() if key != "scope"}
    raw = json.dumps(body, ensure_ascii=False)
    for forbidden in (
        "SUPER-SECRET-CIPHERTEXT",
        "secret_ciphertext",
        "password_hash",
        "secret_hash",
        "token_hash",
    ):
        assert forbidden not in raw, f"导出里不该出现 {forbidden}"


def test_export_is_not_readable_by_another_user(world):
    alice, bob, _db, _tmp = world
    _register(alice)
    _register(bob)

    created = alice.post(
        f"{BASE}/me/export",
        json={"confirm_password": PASSWORD},
        headers=_headers(alice),
    )
    export_id = created.json()["id"]

    denied = bob.get(f"{BASE}/me/export/{export_id}/download")
    assert denied.status_code == 404, denied.text


def test_expired_export_returns_410(world):
    alice, _bob, db, _tmp = world
    _register(alice)
    created = alice.post(
        f"{BASE}/me/export",
        json={"confirm_password": PASSWORD},
        headers=_headers(alice),
    )
    job = db.get(DataExportJob, created.json()["id"])
    job.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    db.flush()

    denied = alice.get(f"{BASE}/me/export/{job.id}/download")
    assert denied.status_code == 410
    assert denied.json()["error"]["code"] == "export_unavailable"


def test_export_over_budget_fails_without_partial_file(world, monkeypatch):
    alice, _bob, db, tmp = world
    email = _register(alice)
    user = db.get(User, _user_id(db, email))
    db.add_all(
        [
            Item(user_id=user.id, name=f"衣物-{index}", category="top")
            for index in range(2)
        ]
    )
    db.flush()
    monkeypatch.setenv("EXPORT_MAX_ITEMS", "1")

    resp = alice.post(
        f"{BASE}/me/export",
        json={"confirm_password": PASSWORD},
        headers=_headers(alice),
    )
    assert resp.status_code == 413, resp.text
    assert resp.json()["error"]["details"]["reason"] == "items"

    jobs = list(db.execute(select(DataExportJob)).scalars())
    assert len(jobs) == 1
    assert jobs[0].state == "failed"
    assert jobs[0].storage_key is None
    assert not list((tmp / "exports").glob("*.json"))


# ---------------------------------------------------------------------------
# 删号
# ---------------------------------------------------------------------------


def test_last_admin_cannot_delete_self(world):
    alice, _bob, db, _tmp = world
    email = _register(alice)
    user = db.get(User, _user_id(db, email))
    user.role = UserRole.admin.value
    db.flush()

    resp = alice.post(
        f"{BASE}/me/deletion",
        json={"confirm_password": PASSWORD, "confirm": "delete_my_account"},
        headers=_headers(alice),
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["error"]["code"] == "account_deletion_conflict"

    db.expire_all()
    assert db.get(User, user.id).status == UserStatus.active.value

    from app.models.admin_audit import AdminAuditLog

    audit = db.execute(
        select(AdminAuditLog).where(AdminAuditLog.action == "account.delete")
    ).scalar_one()
    assert audit.result == "denied"
    assert audit.target_public_id == str(user.public_id)


def test_deletion_locks_account_and_revokes_sessions(world):
    alice, _bob, db, _tmp = world
    email = _register(alice)
    user = db.get(User, _user_id(db, email))

    resp = alice.post(
        f"{BASE}/me/deletion",
        json={"confirm_password": PASSWORD, "confirm": "delete_my_account"},
        headers=_headers(alice),
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["state"] == "pending"

    db.expire_all()
    assert db.get(User, user.id).status == UserStatus.deletion_pending.value
    job = db.execute(
        select(AccountDeletionJob).where(AccountDeletionJob.user_id == user.id)
    ).scalar_one()
    assert job.state == "pending"

    # 旧 Cookie 立刻失效
    me = alice.get(f"{BASE}/auth/me")
    assert me.status_code == 401


def test_deletion_requires_exact_confirmation_phrase(world):
    alice, _bob, _db, _tmp = world
    _register(alice)

    resp = alice.post(
        f"{BASE}/me/deletion",
        json={"confirm_password": PASSWORD, "confirm": "yes"},
        headers=_headers(alice),
    )
    assert resp.status_code == 422


def _worker_boxes(db: DbSession, tmp: Path):
    """Worker 用同一个连接（看得见测试里未提交的数据），文件放临时目录。"""
    connection = db.connection()
    factory = sessionmaker(bind=connection, autoflush=False, expire_on_commit=False)
    settings = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://worker:worker@127.0.0.1:5432/never_used",
        upload_dir=str(tmp / "uploads"),
        export_dir=str(tmp / "exports"),
        worker_batch_size=10,
        worker_max_items_per_run=50,
    )
    return connection, factory, settings


def test_worker_deletes_user_rows_files_and_writes_audit(world):
    from app.services.export_storage import ExportStorage
    from app.services.image_storage import LocalImageStorage

    alice, _bob, db, tmp = world
    email = _register(alice)
    user = db.get(User, _user_id(db, email))
    user_id = user.id
    public_id = str(user.public_id)

    uploads = tmp / "uploads"
    uploads.mkdir(exist_ok=True)
    image_key = f"{uuid.uuid4().hex}.jpg"
    (uploads / image_key).write_bytes(b"image")
    draft_key = f"{uuid.uuid4().hex}.jpg"
    (uploads / draft_key).write_bytes(b"draft")

    item = Item(user_id=user.id, name="待删衣物", category="top")
    db.add(item)
    db.flush()
    db.add(
        ItemImage(
            user_id=user.id,
            item_id=item.id,
            storage_key=image_key,
            content_type="image/jpeg",
            byte_size=5,
            width=1,
            height=1,
        )
    )
    db.add(
        DraftImage(
            user_id=user.id,
            storage_key=draft_key,
            content_type="image/jpeg",
            byte_size=5,
            width=1,
            height=1,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    db.flush()

    accepted = alice.post(
        f"{BASE}/me/deletion",
        json={"confirm_password": PASSWORD, "confirm": "delete_my_account"},
        headers=_headers(alice),
    )
    assert accepted.status_code == 202, accepted.text

    _conn, factory, settings = _worker_boxes(db, tmp)
    outcome = run_account_deletions(
        sessions=factory,
        image_storage=LocalImageStorage(uploads),
        export_storage=ExportStorage(tmp / "exports"),
        settings=settings,
        budget=Budget(deadline=time.monotonic() + 30, max_items=10),
    )
    assert outcome.counts["jobs_completed"] == 1
    assert not (uploads / image_key).exists()
    assert not (uploads / draft_key).exists()

    db.expire_all()
    assert db.get(User, user_id) is None
    job = db.execute(
        select(AccountDeletionJob).where(AccountDeletionJob.user_id == user_id)
    ).scalar_one()
    assert job.state == "completed"

    from app.models.admin_audit import AdminAuditLog

    audit = db.execute(
        select(AdminAuditLog).where(AdminAuditLog.action == "account.delete")
    ).scalar_one()
    assert audit.target_public_id == public_id
    assert audit.result == "ok"
    assert audit.actor_user_id is None, "用户行删除后外键置空，快照仍在"


def test_worker_does_not_delete_files_when_commit_is_unknown(world, monkeypatch):
    from app.services.export_storage import ExportStorage
    from app.services.image_storage import LocalImageStorage
    from wearmind_worker import cleanup as cleanup_module

    alice, _bob, db, tmp = world
    email = _register(alice)
    user = db.get(User, _user_id(db, email))
    uploads = tmp / "uploads"
    uploads.mkdir(exist_ok=True)
    key = f"{uuid.uuid4().hex}.jpg"
    (uploads / key).write_bytes(b"image")
    item = Item(user_id=user.id, name="保留", category="top")
    db.add(item)
    db.flush()
    db.add(
        ItemImage(
            user_id=user.id,
            item_id=item.id,
            storage_key=key,
            content_type="image/jpeg",
            byte_size=5,
            width=1,
            height=1,
        )
    )
    db.flush()
    alice.post(
        f"{BASE}/me/deletion",
        json={"confirm_password": PASSWORD, "confirm": "delete_my_account"},
        headers=_headers(alice),
    )

    calls = {"commit": 0}

    def _boom(session):
        calls["commit"] += 1
        raise cleanup_module.CommitOutcomeUnknown()

    monkeypatch.setattr(cleanup_module, "_commit", _boom)
    _conn, factory, settings = _worker_boxes(db, tmp)
    outcome = run_account_deletions(
        sessions=factory,
        image_storage=LocalImageStorage(uploads),
        export_storage=ExportStorage(tmp / "exports"),
        settings=settings,
        budget=Budget(deadline=time.monotonic() + 30, max_items=10),
    )
    assert outcome.status == "partial"
    assert calls["commit"] >= 1
    assert (uploads / key).exists(), "提交结果未知时一个文件都不能删"
    # 不在这里"清理"事务：外层夹具最后统一 rollback；失败的尝试本来就没提交


def test_expired_export_files_are_removed_by_worker(world):
    from app.services.export_storage import ExportStorage

    alice, _bob, db, tmp = world
    _register(alice)
    created = alice.post(
        f"{BASE}/me/export",
        json={"confirm_password": PASSWORD},
        headers=_headers(alice),
    )
    job = db.get(DataExportJob, created.json()["id"])
    key = job.storage_key
    path = tmp / "exports" / key
    assert path.exists()
    job.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    db.flush()

    _conn, factory, settings = _worker_boxes(db, tmp)
    outcome = run_exports(
        sessions=factory,
        export_storage=ExportStorage(tmp / "exports"),
        settings=settings,
        budget=Budget(deadline=time.monotonic() + 30, max_items=10),
    )
    assert outcome.counts["rows_deleted"] == 1
    assert outcome.counts["files_deleted"] == 1
    assert not path.exists()


# ---------------------------------------------------------------------------
# 找回密码 / 邮箱验证（Fake 邮件）
# ---------------------------------------------------------------------------


def _outbox_token(tmp: Path, *, purpose: str) -> str:
    files = sorted((tmp / "outbox").glob("*.json"))
    for path in reversed(files):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload["purpose"] == purpose:
            return payload["token"]
    raise AssertionError(f"outbox 里没有 {purpose} 邮件")


def test_password_reset_is_uniform_and_stores_only_digest(world):
    alice, _bob, db, tmp = world
    email = _register(alice)
    user_id = _user_id(db, email)

    unknown = alice.post(
        f"{BASE}/auth/password-reset/request",
        json={"email": "nobody-p19@example.test"},
        headers=ORIGIN,
    )
    known = alice.post(
        f"{BASE}/auth/password-reset/request",
        json={"email": email},
        headers=ORIGIN,
    )
    assert unknown.status_code == known.status_code == 202
    assert unknown.json() == known.json() == {"status": "accepted"}

    token = _outbox_token(tmp, purpose="password_reset")
    stored = db.execute(select(AuthToken).where(AuthToken.user_id == user_id)).scalar_one()
    assert len(stored.token_hash) == 32
    assert token.encode() not in stored.token_hash
    assert stored.consumed_at is None


def test_password_reset_is_single_use_and_revokes_all_sessions(world):
    alice, bob, _db, tmp = world
    email = _register(alice)
    _register(bob)
    old_cookie_me = alice.get(f"{BASE}/auth/me")
    assert old_cookie_me.status_code == 200

    alice.post(
        f"{BASE}/auth/password-reset/request",
        json={"email": email},
        headers=ORIGIN,
    )
    token = _outbox_token(tmp, purpose="password_reset")

    confirmed = alice.post(
        f"{BASE}/auth/password-reset/confirm",
        json={"token": token, "new_password": "new horse battery staple"},
        headers=ORIGIN,
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["revoked_sessions"] >= 1

    # 旧会话被撤销
    assert alice.get(f"{BASE}/auth/me").status_code == 401

    # 重放同一个令牌
    replay = alice.post(
        f"{BASE}/auth/password-reset/confirm",
        json={"token": token, "new_password": "another horse battery"},
        headers=ORIGIN,
    )
    assert replay.status_code == 400
    assert replay.json()["error"]["code"] == "invalid_token"

    # 新口令可以登录，旧口令不行
    fresh = alice.post(
        f"{BASE}/auth/login",
        json={"email": email, "password": "new horse battery staple"},
        headers=ORIGIN,
    )
    assert fresh.status_code == 200, fresh.text
    stale = bob.post(
        f"{BASE}/auth/login",
        json={"email": email, "password": PASSWORD},
        headers=ORIGIN,
    )
    assert stale.status_code == 401


def test_expired_reset_token_is_rejected(world):
    alice, _bob, db, tmp = world
    email = _register(alice)
    alice.post(
        f"{BASE}/auth/password-reset/request",
        json={"email": email},
        headers=ORIGIN,
    )
    token = _outbox_token(tmp, purpose="password_reset")
    row = db.execute(select(AuthToken)).scalar_one()
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db.flush()

    resp = alice.post(
        f"{BASE}/auth/password-reset/confirm",
        json={"token": token, "new_password": "new horse battery staple"},
        headers=ORIGIN,
    )
    assert resp.status_code == 400


def test_reset_token_is_bound_to_its_user(world):
    alice, bob, db, tmp = world
    alice_email = _register(alice)
    bob_email = _register(bob)
    bob_hash_before = db.execute(
        select(AuthIdentity.secret_hash).where(AuthIdentity.subject == bob_email)
    ).scalar_one()

    alice.post(
        f"{BASE}/auth/password-reset/request",
        json={"email": alice_email},
        headers=ORIGIN,
    )
    token = _outbox_token(tmp, purpose="password_reset")
    # 没有"目标用户"参数可传：令牌只认它自己那一行
    resp = alice.post(
        f"{BASE}/auth/password-reset/confirm",
        json={"token": token, "new_password": "a new horse battery"},
        headers=ORIGIN,
    )
    assert resp.status_code == 200

    db.expire_all()
    bob_hash_after = db.execute(
        select(AuthIdentity.secret_hash).where(AuthIdentity.subject == bob_email)
    ).scalar_one()
    assert bob_hash_after == bob_hash_before


def test_mail_failure_still_returns_accepted_and_voids_token(world, monkeypatch):
    alice, _bob, db, tmp = world
    email = _register(alice)
    user_id = _user_id(db, email)

    def _fail(_message):
        raise RuntimeError("smtp down")

    # 路由用的是依赖注入的 mailer；这里直接把依赖换成坏实现
    from app.api.deps import get_mailer

    world_app = alice.app
    world_app.dependency_overrides[get_mailer] = lambda: type(
        "Broken", (), {"send_token": staticmethod(_fail)}
    )()

    resp = alice.post(
        f"{BASE}/auth/password-reset/request",
        json={"email": email},
        headers=ORIGIN,
    )
    assert resp.status_code == 202
    stored = db.execute(select(AuthToken).where(AuthToken.user_id == user_id)).scalar_one()
    assert stored.consumed_at is not None, "发不出去的信不能留下可用令牌"
    assert not list((tmp / "outbox").glob("*.json"))


def test_email_verification_marks_identity_once(world):
    alice, _bob, db, tmp = world
    email = _register(alice)

    requested = alice.post(
        f"{BASE}/auth/email/verify/request", headers=_headers(alice)
    )
    assert requested.status_code == 202, requested.text
    token = _outbox_token(tmp, purpose="email_verify")

    confirmed = alice.post(
        f"{BASE}/auth/email/verify/confirm",
        json={"token": token},
        headers=ORIGIN,
    )
    assert confirmed.status_code == 200, confirmed.text
    db.expire_all()
    identity = db.execute(
        select(AuthIdentity).where(AuthIdentity.subject == email)
    ).scalar_one()
    assert identity.email_verified is True

    replay = alice.post(
        f"{BASE}/auth/email/verify/confirm",
        json={"token": token},
        headers=ORIGIN,
    )
    assert replay.status_code == 400


def test_capabilities_report_mail_disabled_and_create_no_tokens(
    db_session: DbSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """`MAIL_BACKEND=disabled`：能力字段说"不可用"，且**一行令牌都不写**。

    这是"界面不能显示已发送"的服务端依据：申请端点仍然统一 202（防枚举），
    所以界面只能靠这个字段决定文案。
    """
    with _world(db_session, monkeypatch, tmp_path, mail="disabled") as (alice, _bob, db, tmp):
        caps = alice.get(f"{BASE}/auth/capabilities")
        assert caps.status_code == 200
        assert caps.json() == {"password_reset": False, "email_verification": False}
        # 配置可能随时被改回可用，不能进共享缓存
        assert caps.headers["cache-control"] == "no-store"

        email = _register(alice)
        user_id = _user_id(db, email)

        for target in (email, "nobody-p19@example.test"):
            resp = alice.post(
                f"{BASE}/auth/password-reset/request",
                json={"email": target},
                headers=ORIGIN,
            )
            assert resp.status_code == 202
            # 存在与不存在**逐字段相同**：关掉通道不能变成新的枚举判据
            assert resp.json() == {"status": "accepted"}

        # 已登录的"验证邮箱"是明确失败（不是统一受理），同样不留令牌
        verify = alice.post(f"{BASE}/auth/email/verify/request", headers=_headers(alice))
        assert verify.status_code == 503
        assert verify.json()["error"]["code"] == "mail_unavailable"

        tokens = list(
            db.execute(select(AuthToken).where(AuthToken.user_id == user_id)).scalars()
        )
        assert tokens == [], "通道没开时不该生成注定发不出去的令牌"
        assert not list((tmp / "outbox").glob("*.json"))


def test_capabilities_report_mail_available_under_fake(world):
    """Fake 只用于隔离演练：它可用时能力字段才是 true。"""
    alice, _bob, _db, _tmp = world
    caps = alice.get(f"{BASE}/auth/capabilities")
    assert caps.json() == {"password_reset": True, "email_verification": True}


def test_production_never_reports_mail_available_even_if_fake_is_forced():
    """第二道保险：绕过配置校验塞进 fake，生产也必须报"不可用"。

    `Settings` 会拒绝 production + fake，但"配置校验被绕过"正是第二道保险
    存在的理由 —— `build_mailer` 与 `mail_delivery_enabled` 必须同时兜住。
    """
    from app.services.mailer import DisabledMailer, build_mailer

    forced = Settings.model_construct(
        app_env=AppEnv.production, mail_backend=MailBackend.fake
    )
    assert forced.mail_delivery_enabled is False
    assert isinstance(build_mailer(forced), DisabledMailer)


def test_deletion_switch_stops_new_requests_and_leaves_existing_intact(world, monkeypatch):
    """关闭受理开关：新请求 503，**已受理的任务与账号状态一行不改**。"""
    alice, bob, db, _tmp = world
    email = _register(alice)
    user_id = _user_id(db, email)

    # 先受理一个（模拟"回退前已经有人在删号"）
    accepted = alice.post(
        f"{BASE}/me/deletion",
        json={"confirm_password": PASSWORD, "confirm": "delete_my_account"},
        headers=_headers(alice),
    )
    assert accepted.status_code == 202, accepted.text
    job_id = accepted.json()["id"]

    monkeypatch.setenv("ACCOUNT_DELETION_ENABLED", "false")
    # 已受理的账号已被锁定、会话已撤销，这里用**另一个**账号验证"新请求被拒"
    bob_email = _register(bob)
    blocked = bob.post(
        f"{BASE}/me/deletion",
        json={"confirm_password": PASSWORD, "confirm": "delete_my_account"},
        headers=_headers(bob),
    )
    assert blocked.status_code == 503
    assert blocked.json()["error"]["code"] == "deletion_paused"

    db.expire_all()
    bob_id = _user_id(db, bob_email)
    bob_user = db.get(User, bob_id)
    assert bob_user is not None and bob_user.status == UserStatus.active.value, (
        "关闭开关不该锁账号"
    )
    assert (
        db.execute(
            select(AccountDeletionJob).where(AccountDeletionJob.user_id == bob_id)
        ).scalar_one_or_none()
        is None
    ), "关闭开关不该创建任务"

    # 已受理的那一份保持原状
    existing = db.get(AccountDeletionJob, job_id)
    assert existing is not None and existing.state == "pending"
    assert db.get(User, user_id).status == UserStatus.deletion_pending.value

    # 开关恢复后，同一个请求正常受理
    monkeypatch.setenv("ACCOUNT_DELETION_ENABLED", "true")
    resumed = bob.post(
        f"{BASE}/me/deletion",
        json={"confirm_password": PASSWORD, "confirm": "delete_my_account"},
        headers=_headers(bob),
    )
    assert resumed.status_code == 202, resumed.text


def test_worker_skips_deletions_when_switch_is_off(world):
    """Worker 侧：开关关闭时**不取行、不删文件**，已受理任务原样留到恢复后。"""
    from app.services.export_storage import ExportStorage
    from app.services.image_storage import LocalImageStorage
    from wearmind_worker.cleanup import run_account_deletions
    from wearmind_worker.runner import execute_run

    alice, _bob, db, tmp = world
    email = _register(alice)
    user_id = _user_id(db, email)

    accepted = alice.post(
        f"{BASE}/me/deletion",
        json={"confirm_password": PASSWORD, "confirm": "delete_my_account"},
        headers=_headers(alice),
    )
    assert accepted.status_code == 202, accepted.text

    _conn, factory, settings = _worker_boxes(db, tmp)
    paused = settings.model_copy(update={"account_deletion_enabled": False})
    report = execute_run(
        settings=paused,
        sessions=factory,
        storage=LocalImageStorage(tmp / "uploads"),
        export_storage=ExportStorage(tmp / "exports"),
        tasks=(WorkerTaskName.account_deletions.value,),
    )
    assert report.outcomes == [], "关闭时这一类任务整体不跑"

    db.expire_all()
    assert db.get(User, user_id) is not None, "账号不能被删"
    job = db.execute(
        select(AccountDeletionJob).where(AccountDeletionJob.user_id == user_id)
    ).scalar_one()
    assert job.state == "pending"

    # 恢复后同一份任务照常执行（受理不是"取消"）
    outcome = run_account_deletions(
        sessions=factory,
        image_storage=LocalImageStorage(tmp / "uploads"),
        export_storage=ExportStorage(tmp / "exports"),
        settings=settings,
        budget=Budget(deadline=time.monotonic() + 30, max_items=10),
    )
    assert outcome.counts["jobs_completed"] == 1
    db.expire_all()
    assert db.get(User, user_id) is None


def test_production_rejects_fake_mail_backend():
    with pytest.raises(ValueError):
        Settings(
            _env_file=None,
            app_env=AppEnv.production,
            mail_backend=MailBackend.fake,
        )


def test_export_rate_limit_is_per_user(world):
    alice, _bob, _db, _tmp = world
    _register(alice)
    for _ in range(3):
        resp = alice.post(
            f"{BASE}/me/export",
            json={"confirm_password": PASSWORD},
            headers=_headers(alice),
        )
        assert resp.status_code == 201, resp.text

    denied = alice.post(
        f"{BASE}/me/export",
        json={"confirm_password": PASSWORD},
        headers=_headers(alice),
    )
    assert denied.status_code == 429


def test_export_file_failure_is_retried_with_backoff(world, monkeypatch):
    """文件删不掉时墓碑保留、attempts+1、下次时间前移 —— 不是静默丢弃。"""
    from app.services.export_storage import ExportStorage
    from wearmind_worker import cleanup as cleanup_module

    alice, _bob, db, tmp = world
    _register(alice)
    created = alice.post(
        f"{BASE}/me/export",
        json={"confirm_password": PASSWORD},
        headers=_headers(alice),
    )
    job = db.get(DataExportJob, created.json()["id"])
    path = tmp / "exports" / job.storage_key
    assert path.exists()
    job.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    db.flush()

    monkeypatch.setattr(
        cleanup_module, "_delete_file", lambda _storage, _key: (False, "OSError", False)
    )
    _conn, factory, settings = _worker_boxes(db, tmp)
    outcome = run_exports(
        sessions=factory,
        export_storage=ExportStorage(tmp / "exports"),
        settings=settings,
        budget=Budget(deadline=time.monotonic() + 30, max_items=10),
    )
    assert outcome.counts["files_retry"] == 1
    assert path.exists()

    from app.models.cleanup_tombstone import CleanupTombstone

    tomb = db.execute(select(CleanupTombstone)).scalar_one()
    assert tomb.kind == "export_file"
    assert tomb.attempts == 1
    assert tomb.last_error_class == "OSError"
    assert tomb.next_attempt_at > datetime.now(UTC)
