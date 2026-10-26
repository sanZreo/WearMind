"""Phase 3 / T2：`auth_identities` 与 `sessions` 的数据库行为测试。

本文件验证的是**数据库层面真的能保证什么**，而不是"模型写得对不对"。
模型元数据（列、约束名、索引名）的断言在 `test_model_registry.py` 里；
这里每一条都必须打到真实的 PostgreSQL 约束上，靠 `IntegrityError` 证明，
因为"应用层先查一遍"正是设计文档 §6.4 第 4 行明确拒绝的做法。

## 关于 `Session` 这个名字

`app.models.Session` 是**会话模型**（表 `sessions`），不是 `sqlalchemy.orm.Session`。
本文件因此不 import `sqlalchemy.orm.Session`，`db_session` 夹具的类型注解也省略，
避免"两个 Session"在这里混起来。

## 关于并发（Q4 裁决，2026-10-26）

**本文件没有、也无法证明"并发安全"。** 它证明的是"唯一约束存在且真的会拒绝重复"。
真实的双连接并发竞争需要在独立测试库上跑（当前隔离策略是外层事务 + 统一 rollback，
真开两个连接就会往开发库写数据）。把单连接约束测试说成并发证明是错的，
所以这里明确写下来：并发结论留给 T10 或专门的并发测试方案。
"""

from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from app.models import AuthIdentity, Session
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from tests.factories import make_user

# 一条足够长的假 PHC 串：本文件不验证哈希强度（那是 test_security.py 的事），
# 只验证"password 身份必须有哈希"这条数据库约束。
_FAKE_PHC = "$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHQ$aGFzaGhhc2hoYXNo"


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------


def _make_identity(
    session,
    user_id: int,
    *,
    provider: str = "password",
    subject: str = "alice@example.com",
    secret_hash: str | None = _FAKE_PHC,
) -> AuthIdentity:
    identity = AuthIdentity(
        user_id=user_id, provider=provider, subject=subject, secret_hash=secret_hash
    )
    session.add(identity)
    session.flush()
    return identity


def _digest(raw_token: str) -> bytes:
    """§7.1 的精确定义：对**传输形态的字符串**取其 ASCII 字节做 SHA-256。"""
    return hashlib.sha256(raw_token.encode("ascii")).digest()


def _make_session(
    session,
    user_id: int,
    *,
    raw_token: str = "A" * 43,
    issued_at: datetime | None = None,
    revoked_at: datetime | None = None,
    revoked_reason: str | None = None,
) -> Session:
    now = issued_at or datetime.now(UTC)
    row = Session(
        user_id=user_id,
        token_hash=_digest(raw_token),
        issued_at=now,
        last_seen_at=now,
        absolute_expires_at=now + timedelta(days=30),
        revoked_at=revoked_at,
        revoked_reason=revoked_reason,
        user_agent="pytest/1.0",
    )
    session.add(row)
    session.flush()
    return row


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------


def test_identity_is_created_and_read_back(db_session) -> None:
    user = make_user(db_session, "Alice")

    identity = _make_identity(db_session, user.id, subject="alice@example.com")
    db_session.expire_all()

    loaded = db_session.execute(
        select(AuthIdentity).where(AuthIdentity.id == identity.id)
    ).scalar_one()

    assert loaded.user_id == user.id
    assert loaded.provider == "password"
    assert loaded.subject == "alice@example.com"
    assert loaded.secret_hash == _FAKE_PHC
    # 设计文档 §6.2：BOOLEAN NOT NULL DEFAULT false，未显式赋值时由数据库补 false
    assert loaded.email_verified is False
    assert loaded.created_at is not None
    assert loaded.updated_at is not None


def test_session_is_created_and_read_back(db_session) -> None:
    user = make_user(db_session, "Alice")

    row = _make_session(db_session, user.id)
    db_session.expire_all()

    loaded = db_session.execute(select(Session).where(Session.id == row.id)).scalar_one()

    assert loaded.user_id == user.id
    assert loaded.token_hash == _digest("A" * 43)
    assert loaded.revoked_at is None
    assert loaded.revoked_reason is None
    assert loaded.absolute_expires_at > loaded.issued_at


def test_same_subject_under_different_provider_is_allowed(db_session) -> None:
    """唯一性作用在 `(provider, subject)` 这一对，不是单独的 `subject`。

    Phase 3 只有 `password` 在写数据，但约束若被误建成 `UNIQUE(subject)`，
    将来接 OAuth 就会出现"同邮箱只能用一种方式登录"的莫名冲突。
    """
    user = make_user(db_session, "Alice")

    _make_identity(db_session, user.id, provider="password", subject="alice@example.com")
    # github 身份没有密码哈希（CHECK 允许 secret_hash 为 NULL）
    _make_identity(
        db_session, user.id, provider="github", subject="alice@example.com", secret_hash=None
    )

    count = db_session.execute(select(func.count()).select_from(AuthIdentity)).scalar_one()
    assert count == 2


def test_subject_is_stored_verbatim_without_hidden_normalization(db_session) -> None:
    """数据库层不做任何规范化（§6.4 第 2 行：唯一入口是应用层的 `normalize_email`）。

    这条测试是**故意**让大小写不同的两行同时存在，用来钉住"约束只认字面值"这一事实：
    如果哪天有人给模型加了 `before_insert` 钩子或写了个 `lower(subject)` 的函数索引，
    这里会红。真正的防重复靠调用方先规范化 —— 那是 T5 的责任，不是模型的。
    """
    user = make_user(db_session, "Alice")

    _make_identity(db_session, user.id, subject="alice@example.com")
    _make_identity(db_session, user.id, subject="Alice@Example.com")

    stored = set(db_session.execute(select(AuthIdentity.subject)).scalars().all())
    assert stored == {"alice@example.com", "Alice@Example.com"}


# ---------------------------------------------------------------------------
# 唯一约束
# ---------------------------------------------------------------------------


def test_duplicate_provider_subject_is_rejected(db_session) -> None:
    user = make_user(db_session, "Alice")
    _make_identity(db_session, user.id, subject="alice@example.com")

    with pytest.raises(IntegrityError), db_session.begin_nested():
        _make_identity(db_session, user.id, subject="alice@example.com")


def test_duplicate_provider_subject_across_users_is_rejected(db_session) -> None:
    """邮箱唯一性是**全局**的，不是"每个用户内部唯一"。

    否则两个人可以用同一个邮箱各自注册，登录时无法确定该给谁发会话。
    """
    alice = make_user(db_session, "Alice")
    bob = make_user(db_session, "Bob")
    _make_identity(db_session, alice.id, subject="shared@example.com")

    with pytest.raises(IntegrityError), db_session.begin_nested():
        _make_identity(db_session, bob.id, subject="shared@example.com")


def test_duplicate_token_hash_is_rejected(db_session) -> None:
    user = make_user(db_session, "Alice")
    _make_session(db_session, user.id, raw_token="B" * 43)

    with pytest.raises(IntegrityError), db_session.begin_nested():
        _make_session(db_session, user.id, raw_token="B" * 43)


# ---------------------------------------------------------------------------
# CHECK 约束
# ---------------------------------------------------------------------------


def test_password_identity_without_secret_hash_is_rejected(db_session) -> None:
    """`ck_auth_identities_secret_required`：防"有账号没密码"的不可登录孤儿行。"""
    user = make_user(db_session, "Alice")

    with pytest.raises(IntegrityError), db_session.begin_nested():
        _make_identity(db_session, user.id, provider="password", secret_hash=None)


def test_unknown_provider_is_rejected(db_session) -> None:
    user = make_user(db_session, "Alice")

    with pytest.raises(IntegrityError), db_session.begin_nested():
        _make_identity(db_session, user.id, provider="pasword", secret_hash=None)


def test_unknown_revoked_reason_is_rejected(db_session) -> None:
    user = make_user(db_session, "Alice")

    with pytest.raises(IntegrityError), db_session.begin_nested():
        _make_session(
            db_session,
            user.id,
            revoked_at=datetime.now(UTC),
            revoked_reason="signout",  # 设计里只有 logout
        )


def test_revocation_fields_both_null_is_allowed(db_session) -> None:
    """活跃会话：`revoked_at` 与 `revoked_reason` 都为空。"""
    user = make_user(db_session, "Alice")

    row = _make_session(db_session, user.id)

    assert row.revoked_at is None
    assert row.revoked_reason is None


def test_revocation_fields_both_set_is_allowed(db_session) -> None:
    """已撤销会话：两个字段同时非空，原因是六个合法值之一。"""
    user = make_user(db_session, "Alice")

    row = _make_session(db_session, user.id, revoked_at=datetime.now(UTC), revoked_reason="logout")

    assert row.revoked_at is not None
    assert row.revoked_reason == "logout"


def test_revoked_at_without_reason_is_rejected(db_session) -> None:
    """Q2 一致性 CHECK 的一半。

    没有它，`revoked_at` 有值但 `revoked_reason` 为空是允许的 —— 会话确实失效了，
    可排障时完全查不到"为什么下线"（用户报障时这是第一个要回答的问题）。
    """
    user = make_user(db_session, "Alice")

    with pytest.raises(IntegrityError), db_session.begin_nested():
        _make_session(db_session, user.id, revoked_at=datetime.now(UTC), revoked_reason=None)


def test_reason_without_revoked_at_is_rejected(db_session) -> None:
    """Q2 一致性 CHECK 的另一半，且这一半更危险。

    只写 `revoked_reason` 而不写 `revoked_at` 时，四判据里的
    `revoked_at IS NULL` 仍然成立 —— 会话**看起来还是活的**，却已经"有撤销原因"了。
    这种行会同时满足"应当失效"与"应当有效"两套判断，属于最难排查的一类数据。
    """
    user = make_user(db_session, "Alice")

    with pytest.raises(IntegrityError), db_session.begin_nested():
        _make_session(db_session, user.id, revoked_at=None, revoked_reason="logout")


# ---------------------------------------------------------------------------
# 外键与级联
# ---------------------------------------------------------------------------


def test_identity_foreign_key_rejects_unknown_user(db_session) -> None:
    with pytest.raises(IntegrityError), db_session.begin_nested():
        _make_identity(db_session, 999_999_999)


def test_session_foreign_key_rejects_unknown_user(db_session) -> None:
    with pytest.raises(IntegrityError), db_session.begin_nested():
        _make_session(db_session, 999_999_999)


def test_cascade_delete_removes_identities_sessions_and_items(db_session) -> None:
    """删号必须连带清凭据与会话，且 `items` 的既有行为不回归（§12.2）。

    这里刻意**不**通过 ORM 关系删除：数据库外键上的 `ON DELETE CASCADE` 才是保证，
    ORM 的 `cascade=` 只是可选的便利层。三条计数归零即证明级联真的在数据库侧生效。
    """
    from app.models import Item

    user = make_user(db_session, "Temp")
    user_id = user.id
    _make_identity(db_session, user_id, subject="temp@example.com")
    _make_session(db_session, user_id, raw_token="C" * 43)
    db_session.add(Item(user_id=user_id, name="白衬衫", category="top"))
    db_session.flush()

    db_session.delete(user)
    db_session.flush()
    db_session.expire_all()

    for model in (AuthIdentity, Session, Item):
        remaining = db_session.execute(
            select(func.count()).select_from(model).where(model.user_id == user_id)
        ).scalar_one()
        assert remaining == 0, f"{model.__tablename__} 未被级联删除"


# ---------------------------------------------------------------------------
# token_hash 的存储形态（§7.1 / §6.3）
# ---------------------------------------------------------------------------


def _transport_token() -> str:
    """构造 §7.1 定义的传输形态：32 字节随机源 → base64url **无填充** = 43 字符。

    不硬写字符串常量：43 这个长度是"32 字节 + base64 + 去填充"推导出来的，
    硬写一个手数过的常量最容易数错（第一版就写成 46 字符，被前置断言当场抓住）。
    """
    return base64.urlsafe_b64encode(bytes(range(32))).decode("ascii").rstrip("=")


def test_token_hash_is_32_byte_binary_in_a_bytea_column(db_session) -> None:
    raw = _transport_token()
    assert len(raw) == 43, "前置条件：传输形态固定 43 字符"
    assert "=" not in raw, "前置条件：无填充"

    user = make_user(db_session, "Alice")
    row = _make_session(db_session, user.id, raw_token=raw)
    db_session.expire_all()

    stored = db_session.execute(
        select(Session.token_hash, func.octet_length(Session.token_hash)).where(
            Session.id == row.id
        )
    ).one()

    hash_bytes, octet_length = stored
    assert isinstance(hash_bytes, bytes)
    assert octet_length == 32
    assert hash_bytes == hashlib.sha256(raw.encode("ascii")).digest()
    # 存的不是原始令牌（43 字符 vs 32 字节，长度已经不同，这里再显式钉一次）
    assert hash_bytes != raw.encode("ascii")

    column_type = db_session.execute(
        text("select pg_typeof(token_hash)::text from sessions where id = :sid"),
        {"sid": row.id},
    ).scalar_one()
    assert column_type == "bytea"


def test_expiry_fields_preserve_null_and_value_semantics(db_session) -> None:
    """撤销相关字段的 NULL 语义必须原样往返，不能被默认值悄悄填上。"""
    user = make_user(db_session, "Alice")
    active = _make_session(db_session, user.id, raw_token="D" * 43)
    revoked_at = datetime.now(UTC) - timedelta(hours=1)
    revoked = _make_session(
        db_session,
        user.id,
        raw_token="E" * 43,
        revoked_at=revoked_at,
        revoked_reason="password_change",
    )
    db_session.expire_all()

    active = db_session.execute(select(Session).where(Session.id == active.id)).scalar_one()
    revoked = db_session.execute(select(Session).where(Session.id == revoked.id)).scalar_one()

    assert active.revoked_at is None and active.revoked_reason is None
    assert revoked.revoked_at is not None
    assert revoked.revoked_at.tzinfo is not None, "必须是 TIMESTAMPTZ，不能丢时区"
    assert revoked.revoked_reason == "password_change"
    assert revoked.absolute_expires_at > revoked.issued_at


# ---------------------------------------------------------------------------
# 数据隔离（两条链都不串）
# ---------------------------------------------------------------------------


def test_two_users_data_do_not_mix(db_session) -> None:
    alice = make_user(db_session, "Alice")
    bob = make_user(db_session, "Bob")
    _make_identity(db_session, alice.id, subject="alice@example.com")
    _make_identity(db_session, bob.id, subject="bob@example.com")
    _make_session(db_session, alice.id, raw_token="F" * 43)
    _make_session(db_session, bob.id, raw_token="G" * 43)

    alice_tokens = set(
        db_session.execute(select(Session.token_hash).where(Session.user_id == alice.id)).scalars()
    )
    bob_tokens = set(
        db_session.execute(select(Session.token_hash).where(Session.user_id == bob.id)).scalars()
    )

    assert alice_tokens == {_digest("F" * 43)}
    assert bob_tokens == {_digest("G" * 43)}
    assert not alice_tokens & bob_tokens

    alice_subjects = set(
        db_session.execute(
            select(AuthIdentity.subject).where(AuthIdentity.user_id == alice.id)
        ).scalars()
    )
    assert alice_subjects == {"alice@example.com"}
