"""Phase 16 管理后台的端点级验收。

## 用例与它们各自防的回归

| 用例 | 防的回归 |
|---|---|
| `test_unauthenticated_admin_endpoints_are_401` | 把"没登录"报成 403 —— 前端会跳错页面 |
| `test_normal_user_gets_403_on_every_admin_endpoint` | 某个端点漏挂 `require_admin`（**逐个端点**断言，不是抽查） |
| `test_register_cannot_smuggle_role` | 注册体里塞 `role=admin` 被静默忽略甚至生效 |
| `test_disable_kills_existing_sessions_and_login` | 停用只改一列、旧 Cookie 还能用 |
| `test_enable_does_not_revive_revoked_sessions` | 恢复时把 `revoked_at` 抹掉（等于把旧令牌复活） |
| `test_disable_keeps_user_data` | 停用被实现成"删除数据" |
| `test_admin_cannot_read_other_users_items` | 管理员角色被当成"能看所有人衣柜" |
| `test_disable_self_is_rejected` | 手一抖把自己锁在外面 |
| `test_last_active_admin_cannot_be_demoted` | 把最后一个有效管理员撤掉，后台再也进不去 |
| `test_role_revocation_takes_effect_on_next_request` | 撤权要等会话过期才生效 |
| `test_wrong_confirm_password_changes_nothing` | 密码确认形同虚设 |
| `test_registration_switch_blocks_register_api` | 只隐藏前端入口、后端仍放行 |
| `test_audit_records_success_and_denial_without_secrets` | 审计缺失，或把邮箱/口令写进审计 |
| `test_admin_write_is_serialised_by_advisory_lock` | 并发停用时"数一遍再改"被交错执行 |
| `test_state_change_rolls_back_when_audit_fails` | 审计写失败但状态已提交 |

## 为什么几乎每个用例都同时断言"状态没变"

管理面最贵的错误不是"操作失败"，而是"操作成功了但没人知道"。所以失败路径的断言
一律包含两件事：响应码 + 库里/下一次请求里的实际状态。
"""

from __future__ import annotations

import json
import uuid

import pytest
from app.models import AuthIdentity, Item, User
from app.services import admin_service
from sqlalchemy import text
from sqlalchemy.orm import Session as DbSession

ADMIN = "/api/v1/admin"
AUTH = "/api/v1/auth"
ITEMS = "/api/v1/items"
ORIGIN = {"Origin": "http://localhost:3000"}
PASSWORD = "correct horse battery"
COOKIE = "wm_session"


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _email(prefix: str = "p16") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}@example.com"


def _register(client, email: str | None = None):
    return client.post(
        f"{AUTH}/register",
        json={"email": email or _email(), "password": PASSWORD},
        headers=ORIGIN,
    )


def _login(client, email: str, password: str = PASSWORD):
    return client.post(f"{AUTH}/login", json={"email": email, "password": password}, headers=ORIGIN)


def _csrf(client) -> str:
    resp = client.get(f"{AUTH}/csrf")
    assert resp.status_code == 200, resp.text
    return resp.json()["csrf_token"]


def _headers(client) -> dict[str, str]:
    return {**ORIGIN, "X-CSRF-Token": _csrf(client)}


def _error(resp) -> dict:
    return resp.json()["error"]


def _promote(db_session: DbSession, email: str) -> User:
    """把已注册用户改成管理员（模拟 CLI 的 grant，避免在测试里造第二套写路径）。"""
    identity = (
        db_session.query(AuthIdentity).filter(AuthIdentity.subject == email).one_or_none()
    )
    assert identity is not None, "先注册再提权"
    user = db_session.get(User, identity.user_id)
    user.role = "admin"
    db_session.flush()
    return user


@pytest.fixture
def clients(db_session, monkeypatch):
    """两个共享同一 DB 事务的独立客户端（各自一份 Cookie 罐）。

    刻意关掉 `DEV_USER_ENABLED`：开着它，**任何**没有 Cookie 的请求都会变成一个
    开发身份，"未登录 401" 这类断言就永远测不出来。
    """
    from app.api.deps import get_db_session
    from app.main import create_app
    from fastapi.testclient import TestClient

    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DEV_USER_ENABLED", "false")

    app = create_app()
    app.dependency_overrides[get_db_session] = lambda: db_session
    with TestClient(app) as first, TestClient(app) as second:
        yield first, second
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 授权形状
# ---------------------------------------------------------------------------


def test_unauthenticated_admin_endpoints_are_401(clients):
    """没有会话一律 401 —— 不是 403，也不是"开发身份兜底"。"""
    guest, _ = clients

    for method, path in (
        ("get", "/overview"),
        ("get", "/users"),
        ("get", "/registration"),
        ("get", "/audit"),
    ):
        resp = getattr(guest, method)(f"{ADMIN}{path}")
        assert resp.status_code == 401, (path, resp.status_code)
        assert _error(resp)["code"] == "authentication_required"

    # 写端点：没有会话时 Origin 之后就是 401（不能因为缺 CSRF 先给 403）
    payload = {"confirm_password": PASSWORD}
    resp = guest.put(f"{ADMIN}/registration", json={"open": False, **payload}, headers=ORIGIN)
    assert resp.status_code == 401, resp.text


def test_normal_user_gets_403_on_every_admin_endpoint(clients, db_session):
    """普通用户逐个端点都是 403 `admin_required`（**不是** 404、不是 200）。"""
    user, _ = clients
    email = _email()
    assert _register(user, email).status_code == 201
    public_id = user.get(f"{AUTH}/me").json()["public_id"]
    headers = _headers(user)
    payload = {"confirm_password": PASSWORD}

    reads = ["/overview", "/users", "/registration", "/audit"]
    for path in reads:
        resp = user.get(f"{ADMIN}{path}")
        assert resp.status_code == 403, (path, resp.status_code)
        assert _error(resp)["code"] == "admin_required"

    writes = [
        ("post", f"/users/{public_id}/disable", payload),
        ("post", f"/users/{public_id}/enable", payload),
        ("post", f"/users/{public_id}/revoke-sessions", payload),
        ("put", "/registration", {"open": False, **payload}),
    ]
    for method, path, body in writes:
        resp = getattr(user, method)(f"{ADMIN}{path}", json=body, headers=headers)
        assert resp.status_code == 403, (path, resp.status_code)
        assert _error(resp)["code"] == "admin_required"

    # 普通用户的越权尝试不能留下"操作成功"的痕迹
    me = user.get(f"{AUTH}/me").json()
    assert me["role"] == "user"


def test_register_cannot_smuggle_role(clients, db_session):
    """注册体里塞 `role` 直接 422（`extra="forbid"`），且没有任何提权路径。"""
    guest, _ = clients
    resp = guest.post(
        f"{AUTH}/register",
        json={"email": _email(), "password": PASSWORD, "role": "admin"},
        headers=ORIGIN,
    )
    assert resp.status_code == 422, resp.text

    # 也不存在"公开提权"端点
    assert guest.post(f"{ADMIN}/users/anything/role", json={}, headers=ORIGIN).status_code in (
        404,
        405,
    )


# ---------------------------------------------------------------------------
# 停用 / 恢复 / 撤销会话
# ---------------------------------------------------------------------------


def test_disable_kills_existing_sessions_and_login(clients, db_session):
    admin, target = clients
    admin_email, target_email = _email("adm"), _email("tgt")
    assert _register(admin, admin_email).status_code == 201
    assert _register(target, target_email).status_code == 201
    admin_user = _promote(db_session, admin_email)
    target_public_id = target.get(f"{AUTH}/me").json()["public_id"]

    # 停用前：目标用户的会话是活的
    assert target.get(f"{AUTH}/me").status_code == 200

    resp = admin.post(
        f"{ADMIN}/users/{target_public_id}/disable",
        json={"confirm_password": PASSWORD},
        headers=_headers(admin),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "disabled"
    assert body["revoked_sessions"] >= 1, body

    # 旧会话：下一个请求就 401
    assert target.get(f"{AUTH}/me").status_code == 401
    # 后续登录：被拒，且与"密码错"同形（同一个 code，不暴露"被停用"）
    relogin = _login(target, target_email)
    assert relogin.status_code == 401
    assert _error(relogin)["code"] == "invalid_credentials"

    # 管理员视角：状态可见
    listing = admin.get(f"{ADMIN}/users", params={"q": target_public_id})
    assert listing.status_code == 200, listing.text
    row = next(item for item in listing.json()["items"] if item["public_id"] == target_public_id)
    assert row["status"] == "disabled"
    assert row["role"] == "user"

    assert admin_user.role == "admin"


def test_enable_does_not_revive_revoked_sessions(clients, db_session):
    admin, target = clients
    admin_email, target_email = _email("adm"), _email("tgt")
    _register(admin, admin_email)
    _register(target, target_email)
    _promote(db_session, admin_email)
    public_id = target.get(f"{AUTH}/me").json()["public_id"]

    admin.post(
        f"{ADMIN}/users/{public_id}/disable",
        json={"confirm_password": PASSWORD},
        headers=_headers(admin),
    )
    resp = admin.post(
        f"{ADMIN}/users/{public_id}/enable",
        json={"confirm_password": PASSWORD},
        headers=_headers(admin),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "active"

    # 旧 Cookie（已撤销）**不能**复活
    assert target.get(f"{AUTH}/me").status_code == 401
    # 但可以重新登录
    assert _login(target, target_email).status_code == 200
    assert target.get(f"{AUTH}/me").status_code == 200


def test_disable_keeps_user_data(clients, db_session):
    """停用是"拒绝访问"，不是删除：衣物、图片引用、身份行都还在。"""
    admin, target = clients
    admin_email, target_email = _email("adm"), _email("tgt")
    _register(admin, admin_email)
    _register(target, target_email)
    _promote(db_session, admin_email)
    public_id = target.get(f"{AUTH}/me").json()["public_id"]

    created = target.post(
        f"{ITEMS}",
        json={"name": "停用前的外套", "category": "outerwear"},
        headers=_headers(target),
    )
    assert created.status_code == 201, created.text

    admin.post(
        f"{ADMIN}/users/{public_id}/disable",
        json={"confirm_password": PASSWORD},
        headers=_headers(admin),
    )

    target_user = admin_service.get_user_by_public_id(
        db_session, uuid.UUID(public_id)
    )
    items = db_session.query(Item).filter(Item.user_id == target_user.id).all()
    assert [item.name for item in items] == ["停用前的外套"]
    identity = (
        db_session.query(AuthIdentity).filter(AuthIdentity.user_id == target_user.id).one()
    )
    assert identity.secret_hash is not None


def test_revoke_sessions_kicks_devices_without_disabling(clients, db_session):
    admin, target = clients
    admin_email, target_email = _email("adm"), _email("tgt")
    _register(admin, admin_email)
    _register(target, target_email)
    _promote(db_session, admin_email)
    public_id = target.get(f"{AUTH}/me").json()["public_id"]

    resp = admin.post(
        f"{ADMIN}/users/{public_id}/revoke-sessions",
        json={"confirm_password": PASSWORD},
        headers=_headers(admin),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["revoked_sessions"] >= 1

    assert target.get(f"{AUTH}/me").status_code == 401
    # 账号仍是 active：能立刻重新登录
    assert _login(target, target_email).status_code == 200
    assert admin.get(f"{ADMIN}/users", params={"q": public_id}).json()["items"][0]["status"] == (
        "active"
    )


def test_disable_self_is_rejected(clients, db_session):
    admin, _ = clients
    admin_email = _email("adm")
    _register(admin, admin_email)
    me = _promote(db_session, admin_email)
    public_id = admin.get(f"{AUTH}/me").json()["public_id"]

    resp = admin.post(
        f"{ADMIN}/users/{public_id}/disable",
        json={"confirm_password": PASSWORD},
        headers=_headers(admin),
    )
    assert resp.status_code == 409, resp.text
    assert _error(resp)["code"] == "admin_operation_conflict"
    # 自己还能继续用（说明真的没被停用）
    assert admin.get(f"{ADMIN}/overview").status_code == 200
    db_session.refresh(me)
    assert me.status == "active"


def test_wrong_confirm_password_changes_nothing(clients, db_session):
    admin, target = clients
    admin_email, target_email = _email("adm"), _email("tgt")
    _register(admin, admin_email)
    _register(target, target_email)
    _promote(db_session, admin_email)
    target_user = admin_service.get_user_by_public_id(
        db_session, uuid.UUID(target.get(f"{AUTH}/me").json()["public_id"])
    )
    public_id = str(target_user.public_id)

    resp = admin.post(
        f"{ADMIN}/users/{public_id}/disable",
        json={"confirm_password": "definitely not the password"},
        headers=_headers(admin),
    )
    assert resp.status_code == 403, resp.text
    assert _error(resp)["code"] == "password_confirmation_failed"

    db_session.refresh(target_user)
    assert target_user.status == "active"
    assert target.get(f"{AUTH}/me").status_code == 200

    # 密码确认失败也要留痕：它是"拿着已登录的管理员会话反复试密码"的唯一信号。
    row = db_session.execute(
        text(
            "SELECT action, result, error_class FROM admin_audit_log "
            "WHERE target_public_id = :p ORDER BY id DESC LIMIT 1"
        ),
        {"p": public_id},
    ).one()
    assert row.action == "user.disable"
    assert row.result == "denied"
    assert row.error_class == "PasswordConfirmationFailed"


def test_last_active_admin_cannot_be_demoted(clients, db_session):
    """`revoke_role`（CLI 走的同一条函数）不允许撤掉最后一个有效管理员。"""
    admin, _ = clients
    admin_email = _email("adm")
    _register(admin, admin_email)
    me = _promote(db_session, admin_email)

    with pytest.raises(Exception) as caught:
        admin_service.revoke_role(
            db_session, actor_public_id="cli", target_public_id=me.public_id
        )
    assert getattr(caught.value, "code", "") == "admin_operation_conflict"

    db_session.refresh(me)
    assert me.role == "admin"


def test_role_revocation_takes_effect_on_next_request(clients, db_session):
    """撤权在**下一次请求**生效，不需要等会话过期。

    这里需要第二个管理员：只剩一个有效管理员时撤权会被守卫拒绝（那是另一条用例），
    而本用例要证明的是"角色从库里读、不是会话里的快照"。
    """
    admin, second = clients
    admin_email, second_email = _email("adm"), _email("adm2")
    _register(admin, admin_email)
    _register(second, second_email)
    me = _promote(db_session, admin_email)
    _promote(db_session, second_email)
    assert admin.get(f"{ADMIN}/overview").status_code == 200

    # 模拟 CLI 撤权（同一个会话不作废，但下一次请求就该 403）
    admin_service.revoke_role(db_session, actor_public_id="cli", target_public_id=me.public_id)

    resp = admin.get(f"{ADMIN}/overview")
    assert resp.status_code == 403, resp.text
    assert _error(resp)["code"] == "admin_required"


# ---------------------------------------------------------------------------
# 隔离：管理员不能读别人的内容
# ---------------------------------------------------------------------------


def test_admin_cannot_read_other_users_items(clients, db_session):
    """管理员用自己的会话读 `/items`，看到的仍然只有他自己的衣柜。"""
    admin, target = clients
    admin_email, target_email = _email("adm"), _email("tgt")
    _register(admin, admin_email)
    _register(target, target_email)
    _promote(db_session, admin_email)

    created = target.post(
        f"{ITEMS}", json={"name": "别人家的衬衫", "category": "top"}, headers=_headers(target)
    )
    assert created.status_code == 201, created.text
    other_item_id = created.json()["id"]

    listing = admin.get(f"{ITEMS}")
    assert listing.status_code == 200
    assert all(item["id"] != other_item_id for item in listing.json()["items"])

    # 连按 id 直接读也不行（不属于当前用户 → 404）
    assert admin.get(f"{ITEMS}/{other_item_id}").status_code == 404
    assert admin.get(f"{ITEMS}/{other_item_id}/image").status_code == 404

    # 管理接口里也没有"看别人内容"的入口
    assert admin.get(f"{ADMIN}/users/{target.get(f'{AUTH}/me').json()['public_id']}/items").status_code in (
        404,
        405,
    )


# ---------------------------------------------------------------------------
# 注册开关
# ---------------------------------------------------------------------------


def test_registration_switch_blocks_register_api(clients, db_session):
    admin, guest = clients
    admin_email = _email("adm")
    _register(admin, admin_email)
    _promote(db_session, admin_email)

    resp = admin.put(
        f"{ADMIN}/registration", json={"open": False, "confirm_password": PASSWORD},
        headers=_headers(admin),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["open"] is False

    # 关闭后：直接打注册 API 也失败（不是"前端藏了按钮"）
    blocked = guest.post(
        f"{AUTH}/register", json={"email": _email(), "password": PASSWORD}, headers=ORIGIN
    )
    assert blocked.status_code == 403, blocked.text
    assert _error(blocked)["code"] == "registration_closed"

    # 打开后恢复
    reopened = admin.put(
        f"{ADMIN}/registration", json={"open": True, "confirm_password": PASSWORD},
        headers=_headers(admin),
    )
    assert reopened.status_code == 200
    assert guest.post(
        f"{AUTH}/register", json={"email": _email(), "password": PASSWORD}, headers=ORIGIN
    ).status_code == 201


def test_registration_switch_requires_password_confirmation(clients, db_session):
    admin, guest = clients
    admin_email = _email("adm")
    _register(admin, admin_email)
    _promote(db_session, admin_email)

    resp = admin.put(
        f"{ADMIN}/registration", json={"open": False, "confirm_password": "nope"},
        headers=_headers(admin),
    )
    assert resp.status_code == 403
    assert _error(resp)["code"] == "password_confirmation_failed"
    # 仍然是开的
    assert guest.post(
        f"{AUTH}/register", json={"email": _email(), "password": PASSWORD}, headers=ORIGIN
    ).status_code == 201


# ---------------------------------------------------------------------------
# 概览与审计
# ---------------------------------------------------------------------------


def test_overview_is_read_only_and_secret_free(clients, db_session):
    admin, _ = clients
    admin_email = _email("adm")
    _register(admin, admin_email)
    _promote(db_session, admin_email)

    resp = admin.get(f"{ADMIN}/overview")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"database", "users", "cleanup", "recent_runs"}
    assert body["cleanup"]["pending"] >= 0
    assert body["users"]["admins"] >= 1

    raw = json.dumps(body)
    for forbidden in ("postgresql://", "password", "secret", "token", "C:\\", "/app"):
        assert forbidden not in raw, forbidden


def test_audit_records_success_and_denial_without_secrets(clients, db_session):
    admin, target = clients
    admin_email, target_email = _email("adm"), _email("tgt")
    _register(admin, admin_email)
    _register(target, target_email)
    _promote(db_session, admin_email)
    target_public_id = target.get(f"{AUTH}/me").json()["public_id"]

    # 一次成功
    admin.post(
        f"{ADMIN}/users/{target_public_id}/revoke-sessions",
        json={"confirm_password": PASSWORD},
        headers=_headers(admin),
    )
    # 一次被守卫拒绝（停用自己）
    me_public_id = admin.get(f"{AUTH}/me").json()["public_id"]
    admin.post(
        f"{ADMIN}/users/{me_public_id}/disable",
        json={"confirm_password": PASSWORD},
        headers=_headers(admin),
    )

    resp = admin.get(f"{ADMIN}/audit")
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    actions = {(item["action"], item["result"]) for item in items}
    assert ("user.revoke_sessions", "ok") in actions
    assert ("user.disable", "denied") in actions

    raw = json.dumps(items)
    assert admin_email not in raw
    assert target_email not in raw
    assert PASSWORD not in raw
    # 审计只记 public_id 快照与请求 ID，不记 IP / UA
    assert "127.0.0.1" not in raw
    assert "python-httpx" not in raw


# ---------------------------------------------------------------------------
# 并发与回滚
# ---------------------------------------------------------------------------


def test_admin_write_is_serialised_by_advisory_lock(db_engine):
    """管理写的全局锁：一个事务持锁时另一个连接**拿不到**。

    这条用例证明"数一遍管理员再改一行"不会被两个事务交错执行 ——
    也就是"最后一个管理员"保护在并发下仍然成立。用 `pg_try_advisory_xact_lock`
    而不是真的起两个 HTTP 请求：后者需要两个真实提交，会把测试数据留在库里。
    """
    holder = db_engine.connect()
    other = db_engine.connect()
    try:
        holder_transaction = holder.begin()
        holder.execute(
            text("SELECT pg_advisory_xact_lock(:k)"), {"k": admin_service.ADMIN_LOCK_KEY}
        )
        blocked = other.execute(
            text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": admin_service.ADMIN_LOCK_KEY}
        ).scalar_one()
        assert blocked is False

        holder_transaction.rollback()
        acquired = other.execute(
            text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": admin_service.ADMIN_LOCK_KEY}
        ).scalar_one()
        assert acquired is True
        other.rollback()
    finally:
        holder.close()
        other.close()


def test_state_change_rolls_back_when_audit_write_fails(db_engine, monkeypatch):
    """审计写不进去 → 状态变更也不落库（同一个事务）。

    这里必须用**真实提交**的会话：外层事务夹具里的 `commit()` 会退化成 SAVEPOINT，
    "没提交"与"提交了又回滚"两种情形无法区分。因此建两个真用户（操作者 + 目标）、
    真提交，结束时删掉。

    操作者与目标必须是**两个人**：同一个人会先撞上"不能停用自己"那道守卫，
    根本走不到审计那一步 —— 那样这条用例就变成了在测另一件事。
    """
    from app.core.security import hash_password
    from app.core.user_context import UserContext, UserOrigin
    from sqlalchemy.orm import Session as RawSession

    conn = db_engine.connect()
    db = RawSession(bind=conn, join_transaction_mode="control_fully", expire_on_commit=False)
    actor_public_id, target_public_id = uuid.uuid4(), uuid.uuid4()
    try:
        actor = User(display_name="回滚测试-操作者", public_id=actor_public_id, role="admin")
        target = User(display_name="回滚测试-目标", public_id=target_public_id)
        db.add_all([actor, target])
        db.flush()
        db.add(
            AuthIdentity(
                user_id=target.id,
                provider="password",
                subject=f"rollback-{uuid.uuid4().hex[:8]}@example.com",
                secret_hash=hash_password(PASSWORD),
            )
        )
        db.commit()

        ctx = UserContext(
            user_id=actor.id,
            public_id=actor_public_id,
            origin=UserOrigin.development_identity,
            role="admin",
        )

        def _boom(*args, **kwargs):
            raise RuntimeError("audit insert failed")

        monkeypatch.setattr(admin_service, "_write_audit", _boom)
        with pytest.raises(RuntimeError):
            admin_service.disable_user(
                db, actor=ctx, target_public_id=target_public_id, request_id="test"
            )
        db.rollback()

        state = db.execute(
            text("SELECT status FROM users WHERE public_id = :p"), {"p": target_public_id}
        ).scalar_one()
        assert state == "active"
    finally:
        db.rollback()
        db.execute(
            text("DELETE FROM users WHERE public_id IN (:a, :t)"),
            {"a": actor_public_id, "t": target_public_id},
        )
        db.commit()
        db.close()
        conn.close()


# ---------------------------------------------------------------------------
# 权限竞态：依赖层的角色快照不能作为"执行时"的授权依据
#
# 这两条是本次修正的核心。它们**必须**用真实提交（`control_fully`）+ 独立连接：
# 外层事务夹具里所有会话共用一条连接与一个事务，两个"并发"不过是顺序调用，
# 根本不存在"A 在等锁时 B 已经提交"这种中间态。
# ---------------------------------------------------------------------------


def _real_session(db_engine):
    """一条**会真提交**的会话（用于并发/回滚类用例）。

    `join_transaction_mode="control_fully"`：不把工作嫁接到连接上已有的隐式事务里，
    否则 `commit()` 会退化成 SAVEPOINT 释放，"有没有真的提交"就分不出来了。
    """
    from sqlalchemy.orm import Session as RawSession

    conn = db_engine.connect()
    return conn, RawSession(bind=conn, join_transaction_mode="control_fully", expire_on_commit=False)


def _make_actor_and_target(db, *, actor_admin: bool = True):
    from app.core.user_context import UserContext, UserOrigin

    actor_public_id, target_public_id = uuid.uuid4(), uuid.uuid4()
    actor = User(
        display_name="竞态-操作者",
        public_id=actor_public_id,
        role="admin" if actor_admin else "user",
    )
    target = User(display_name="竞态-目标", public_id=target_public_id)
    db.add_all([actor, target])
    db.commit()
    ctx = UserContext(
        user_id=actor.id,
        public_id=actor_public_id,
        origin=UserOrigin.development_identity,
        role="admin",
    )
    return actor, target, ctx


def _cleanup_users(db, *public_ids):
    db.rollback()
    db.execute(
        text("DELETE FROM users WHERE public_id::text = ANY(:ids)"),
        {"ids": [str(pid) for pid in public_ids]},
    )
    db.commit()


def test_actor_revoked_while_waiting_for_lock_is_refused(db_engine):
    """A 通过依赖后等锁，B 先撤权；A 拿到锁后**不得**执行原管理操作。

    时间线（由两个事件精确编排，不靠 sleep 猜顺序）：

        B：取咨询锁 → 把 A 降为普通用户（未提交，持锁）
        A：进入 disable_user，卡在 `pg_advisory_xact_lock`
        B：提交（角色变更落库，锁释放）
        A：拿到锁 → `_require_actor` 重新读库 → 403，目标未被停用

    这正是"撤权在最需要生效的那个动作上没有生效"的复现场景。
    """
    import threading

    from app.core.user_context import UserContext, UserOrigin

    admin_required_code = "admin_required"
    conn_a, db_a = _real_session(db_engine)
    conn_b, db_b = _real_session(db_engine)
    locked = threading.Event()
    release = threading.Event()
    failures: list[str] = []
    actor_public_id = target_public_id = None

    def revoker() -> None:
        """B：先拿锁、改库，再等 A 排队，最后提交。"""
        nonlocal actor_public_id
        try:
            db_b.execute(
                text("SELECT pg_advisory_xact_lock(:k)"), {"k": admin_service.ADMIN_LOCK_KEY}
            )
            db_b.execute(
                text("UPDATE users SET role = 'user' WHERE public_id = :p"),
                {"p": actor_public_id},
            )
            db_b.flush()
            locked.set()
            release.wait(timeout=20)
            db_b.commit()
        except Exception as exc:  # noqa: BLE001 - 线程里的失败要带回主线程
            failures.append(f"B: {type(exc).__name__}")
            locked.set()

    actor, target, stale_ctx = _make_actor_and_target(db_a)
    actor_public_id = actor.public_id
    target_public_id = target.public_id
    # 同一会话里先读一遍目标，确保身份映射里确实存在"旧对象" —— 这正是
    # `populate_existing` 要覆盖的东西，否则这条用例会因为缓存而假绿。
    assert admin_service.get_user_by_public_id(db_a, target_public_id) is not None
    db_a.commit()

    result: dict[str, object] = {}

    def requester() -> None:
        try:
            admin_service.disable_user(
                db_a, actor=stale_ctx, target_public_id=target_public_id, request_id="race"
            )
            result["status"] = "executed"
        except Exception as exc:  # noqa: BLE001
            result["status"] = getattr(exc, "code", type(exc).__name__)
            db_a.rollback()

    thread_b = threading.Thread(target=revoker, daemon=True)
    thread_b.start()
    assert locked.wait(timeout=10), "B 未能取到咨询锁"

    thread_a = threading.Thread(target=requester, daemon=True)
    thread_a.start()
    thread_a.join(timeout=1.0)
    blocked = thread_a.is_alive()
    release.set()
    thread_b.join(timeout=10)
    thread_a.join(timeout=20)

    assert blocked, "A 没有被咨询锁挡住：说明锁或时序没有生效，用例失去意义"
    assert not failures, failures
    assert result.get("status") == admin_required_code, result

    # 目标没有被停用，且留下了一条 denied 审计（只含 public_id，不含任何凭据）
    fresh_target = db_a.execute(
        text("SELECT status FROM users WHERE public_id = :p"), {"p": target_public_id}
    ).scalar_one()
    assert fresh_target == "active"

    audit_row = db_a.execute(
        text(
            "SELECT action, result, actor_public_id, target_public_id "
            "FROM admin_audit_log WHERE request_id = 'race' ORDER BY id DESC LIMIT 1"
        )
    ).one()
    assert audit_row.action == "user.disable"
    assert audit_row.result == "denied"
    assert audit_row.actor_public_id == str(actor_public_id)

    # 撤权后的 A 连"再次尝试"也是 403（新事务，读到的就是库里的事实）
    db_a.rollback()
    ctx_again = UserContext(
        user_id=actor.id,
        public_id=actor.public_id,
        origin=UserOrigin.development_identity,
        role="admin",
    )
    with pytest.raises(Exception) as caught:
        admin_service.disable_user(
            db_a, actor=ctx_again, target_public_id=target_public_id, request_id="race-2"
        )
    assert getattr(caught.value, "code", "") == admin_required_code
    db_a.rollback()

    _cleanup_users(db_a, actor_public_id, target_public_id)
    db_b.close()
    conn_b.close()
    db_a.close()
    conn_a.close()


def test_disabled_actor_cannot_write(db_session):
    """操作者被停用时，写用例给 401（不是 403）：他的会话已不该再访问任何受保护资源。"""
    actor, target, stale_ctx = _make_actor_and_target(db_session)
    actor.status = "disabled"
    db_session.flush()

    with pytest.raises(Exception) as caught:
        admin_service.revoke_user_sessions(
            db_session, actor=stale_ctx, target_public_id=target.public_id, request_id="disabled"
        )
    assert getattr(caught.value, "status_code", None) == 401

    db_session.refresh(target)
    assert target.status == "active"
    row = db_session.execute(
        text(
            "SELECT result FROM admin_audit_log WHERE request_id = 'disabled' "
            "ORDER BY id DESC LIMIT 1"
        )
    ).scalar_one()
    assert row == "denied"
