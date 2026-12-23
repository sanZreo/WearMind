"""管理员离线重置口令（Phase 22）的验收。

| 用例 | 防的回归 |
| --- | --- |
| `test_reset_password_changes_login_revokes_sessions_and_audits` | 改了哈希但旧会话没踢、新口令登不上、审计缺失或泄漏口令 |
| `test_reset_password_enforces_policy_without_side_effects` | 弱口令写入一半、或校验失败把旧口令弄坏 |
| `test_reset_password_denies_account_without_password_identity` | 为开发身份凭空造一条本地登录路径 |
| `test_reset_password_unknown_target_is_not_found` | 目标不存在时抛未预期异常 |
| `test_cli_reset_password_requires_confirmation_and_hides_password` | 非交互误操作、口令回显进日志 |
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import uuid
from pathlib import Path

import pytest
from app.core.errors import AdminOperationConflict, NotFoundError
from app.core.security import PasswordPolicyError
from app.models import AdminAuditLog, AuthIdentity, User
from app.models import Session as SessionRow
from app.services import admin_service
from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from tests.factories import make_user

AUTH = "/api/v1/auth"
ORIGIN = {"Origin": "http://localhost:3000"}
PASSWORD = "correct horse battery"
NEW_PASSWORD = "battery staple correct"


@pytest.fixture
def app_client(db_session, monkeypatch):
    from app.api.deps import get_db_session
    from app.main import create_app
    from fastapi.testclient import TestClient

    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DEV_USER_ENABLED", "false")
    app = create_app()
    app.dependency_overrides[get_db_session] = lambda: db_session
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def _register(client, email: str) -> uuid.UUID:
    resp = client.post(
        f"{AUTH}/register", json={"email": email, "password": PASSWORD}, headers=ORIGIN
    )
    assert resp.status_code == 201, resp.text
    me = client.get(f"{AUTH}/me")
    assert me.status_code == 200
    return uuid.UUID(me.json()["public_id"])


def _sessions_of(db: DbSession, user_id: int):
    return db.execute(
        select(SessionRow)
        .where(SessionRow.user_id == user_id)
        .execution_options(populate_existing=True)
    ).scalars().all()


def test_reset_password_changes_login_revokes_sessions_and_audits(app_client, db_session):
    email = f"reset-{uuid.uuid4().hex[:10]}@example.com"
    public_id = _register(app_client, email)
    user = db_session.execute(select(User).where(User.public_id == public_id)).scalar_one()
    before_ids = {row.id for row in _sessions_of(db_session, user.id)}
    assert before_ids, "注册应签发一条会话"

    revoked = admin_service.reset_password(
        db_session,
        actor_public_id="cli",
        target_public_id=public_id,
        new_password=NEW_PASSWORD,
    )
    assert revoked == len(before_ids)

    # 旧 Cookie：下一个请求就 401
    assert app_client.get(f"{AUTH}/me").status_code == 401

    # 旧会话全部标记为 password_reset 撤销
    rows = [row for row in _sessions_of(db_session, user.id) if row.id in before_ids]
    assert all(row.revoked_at is not None and row.revoked_reason == "password_reset" for row in rows)

    # 旧口令失效（与"密码错"同形），新口令可登录
    old = app_client.post(
        f"{AUTH}/login", json={"email": email, "password": PASSWORD}, headers=ORIGIN
    )
    assert old.status_code == 401
    assert old.json()["error"]["code"] == "invalid_credentials"
    new = app_client.post(
        f"{AUTH}/login", json={"email": email, "password": NEW_PASSWORD}, headers=ORIGIN
    )
    assert new.status_code == 200
    assert app_client.get(f"{AUTH}/me").status_code == 200

    # 审计：action/actor/result/target 齐全，且不含口令或邮箱
    audit_rows = db_session.execute(
        select(AdminAuditLog).where(
            AdminAuditLog.action == "user.reset_password",
            AdminAuditLog.target_public_id == str(public_id),
        )
    ).scalars().all()
    assert len(audit_rows) == 1
    row = audit_rows[0]
    assert row.actor_public_id == "cli"
    assert row.result == "ok"
    assert row.request_id == "cli"
    assert row.error_class is None
    raw = json.dumps(
        {c.name: getattr(row, c.name) for c in AdminAuditLog.__table__.columns}, default=str
    )
    assert NEW_PASSWORD not in raw
    assert PASSWORD not in raw
    assert email not in raw


def test_reset_password_enforces_policy_without_side_effects(app_client, db_session):
    email = f"reset-{uuid.uuid4().hex[:10]}@example.com"
    public_id = _register(app_client, email)

    with pytest.raises(PasswordPolicyError):
        admin_service.reset_password(
            db_session,
            actor_public_id="cli",
            target_public_id=public_id,
            new_password="short",
        )

    # 旧口令仍然可用，也没有留下"重置成功"的审计
    resp = app_client.post(
        f"{AUTH}/login", json={"email": email, "password": PASSWORD}, headers=ORIGIN
    )
    assert resp.status_code == 200
    count = db_session.execute(
        select(func.count())
        .select_from(AdminAuditLog)
        .where(
            AdminAuditLog.action == "user.reset_password",
            AdminAuditLog.target_public_id == str(public_id),
        )
    ).scalar_one()
    assert count == 0


def test_reset_password_denies_account_without_password_identity(db_session):
    user = make_user(db_session, "开发身份")
    with pytest.raises(AdminOperationConflict):
        admin_service.reset_password(
            db_session,
            actor_public_id="cli",
            target_public_id=user.public_id,
            new_password=NEW_PASSWORD,
        )

    rows = db_session.execute(
        select(AdminAuditLog).where(
            AdminAuditLog.action == "user.reset_password",
            AdminAuditLog.target_public_id == str(user.public_id),
        )
    ).scalars().all()
    assert [row.result for row in rows] == ["denied"]
    assert rows[0].actor_public_id == "cli"

    # 没有凭空造出一条本地口令身份
    identities = db_session.execute(
        select(func.count())
        .select_from(AuthIdentity)
        .where(AuthIdentity.user_id == user.id, AuthIdentity.provider == "password")
    ).scalar_one()
    assert identities == 0


def test_reset_password_unknown_target_is_not_found(db_session):
    with pytest.raises(NotFoundError):
        admin_service.reset_password(
            db_session,
            actor_public_id="cli",
            target_public_id=uuid.uuid4(),
            new_password=NEW_PASSWORD,
        )


def _load_cli():
    path = Path(__file__).resolve().parents[3] / "scripts" / "admin_cli.py"
    spec = importlib.util.spec_from_file_location("admin_cli_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_reset_password_requires_confirmation_and_hides_password(
    app_client, db_session, monkeypatch, capsys
):
    email = f"reset-{uuid.uuid4().hex[:10]}@example.com"
    _register(app_client, email)

    cli = _load_cli()

    class _Factory:
        def __call__(self):
            return self

        def __enter__(self):
            return db_session

        def __exit__(self, *exc):
            return False

    factory = _Factory()

    args = cli.build_parser().parse_args(["reset-password", "--email", email])
    assert isinstance(args, argparse.Namespace)
    assert args.command == "reset-password" and args.yes is False
    assert cli.COMMANDS["reset-password"] is cli.cmd_reset_password

    # 非交互终端且没有 --yes：拒绝继续
    with pytest.raises(SystemExit) as exc:
        cli.cmd_reset_password(factory, args)
    assert "非交互终端" in str(exc.value)

    args = cli.build_parser().parse_args(["reset-password", "--email", email, "--yes"])
    monkeypatch.setattr(cli, "_read_password_twice", lambda min_length=8: NEW_PASSWORD)
    assert cli.cmd_reset_password(factory, args) == 0
    out = capsys.readouterr().out
    assert "[OK]" in out
    assert "user.reset_password" in out
    assert NEW_PASSWORD not in out

    assert app_client.get(f"{AUTH}/me").status_code == 401
    assert (
        app_client.post(
            f"{AUTH}/login", json={"email": email, "password": NEW_PASSWORD}, headers=ORIGIN
        ).status_code
        == 200
    )
