"""找回密码与邮箱验证（Phase 19）。

## 令牌的四条纪律

1. **随机**：`secrets.token_urlsafe(32)`（256 位熵）；
2. **短期**：重置 30 分钟、验证 24 小时（可配，构造期校验区间）；
3. **单次**：消费用一条 `UPDATE ... WHERE consumed_at IS NULL AND expires_at > now
   RETURNING user_id`，并发下只有一个请求能拿到行；
4. **只存摘要**：库里是 SHA-256 的 32 字节，**不是**令牌原文。

## 统一响应防枚举

`request_password_reset` 对"邮箱存在"与"不存在"返回完全相同的 202；
存在时也不在响应里回显任何令牌。邮件发送失败同样返回 202 —— 否则
"发信失败"会变成"这个地址存在"的判据。失败时把刚生成的令牌**主动作废**，
避免它成为一条永远没人用、却仍然有效的凭据。

## 通道没开时不生成令牌

`MAIL_BACKEND=disabled`（当前生产的唯一配置）时，申请接口**直接受理并返回**：
不查身份、不写 `auth_tokens`、不做一次 Argon2。生成一个注定发不出去的令牌
再作废，既无用，也会在库里留下"这个邮箱存在"的痕迹（行数/时间差）。
界面靠 `GET /auth/capabilities` 得知"暂未开放"，而不是靠端点行为。

## 重置成功撤销全部会话

密码被重置意味着"旧密码可能已经泄漏"。此时保留任何旧会话都等于让攻击者
继续留在账号里；所以撤销**全部**会话，而不只是"其他设备"。
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import select, update
from sqlalchemy.orm import Session as DbSession

from app.core import audit
from app.core.config import Settings
from app.core.errors import InvalidOneTimeToken, MailDeliveryUnavailable, NotFoundError
from app.core.security import (
    dummy_verify,
    hash_password,
    normalize_email,
    validate_password,
)
from app.core.user_context import UserContext
from app.models.auth_identity import AuthIdentity
from app.models.data_lifecycle import AuthToken
from app.models.enums import AuthTokenPurpose
from app.models.user import User
from app.services import session_service
from app.services.mailer import Mailer, MailMessage

TOKEN_BYTES: Final = 32


def _digest(raw_token: str) -> bytes:
    return hashlib.sha256(raw_token.encode("utf-8")).digest()


def _new_token() -> tuple[str, bytes]:
    raw = secrets.token_urlsafe(TOKEN_BYTES)
    return raw, _digest(raw)


def _password_identity(db: DbSession, *, user_id: int) -> AuthIdentity | None:
    return db.execute(
        select(AuthIdentity)
        .where(AuthIdentity.user_id == user_id, AuthIdentity.provider == "password")
        .order_by(AuthIdentity.id)
        .limit(1)
    ).scalar_one_or_none()


def request_password_reset(
    db: DbSession,
    *,
    email: str,
    mailer: Mailer,
    settings: Settings,
) -> None:
    """受理一次找回密码。**无论邮箱是否存在都静默返回**。"""
    normalized = normalize_email(email)

    # 通道没开：直接受理，不生成任何令牌。`mail_delivery_enabled` 已经把
    # "生产 + fake" 这种绕过也算成不可用，所以这里不需要再看 `app_env`。
    if not settings.mail_delivery_enabled:
        return

    # 等时：邮箱不存在时也做一次真实 Argon2 运算，避免"快 = 不存在"。
    # 这不是多余的：重置接口是未认证的，响应时间是最容易被忽略的枚举面。
    dummy_verify()

    identity = db.execute(
        select(AuthIdentity).where(
            AuthIdentity.provider == "password",
            AuthIdentity.subject == normalized,
        )
    ).scalar_one_or_none()
    if identity is None:
        return

    # 停用 / 待删账号不发送重置信：即使拿到令牌，登录也会被拒绝；
    # 发出去只会制造"重置成功但进不去"的困惑。
    user = db.get(User, identity.user_id)
    if user is None or not user.is_active:
        return

    raw, digest = _new_token()
    expires_at = datetime.now(UTC) + timedelta(minutes=settings.password_reset_token_ttl_minutes)
    token = AuthToken(
        user_id=identity.user_id,
        purpose=AuthTokenPurpose.password_reset.value,
        token_hash=digest,
        expires_at=expires_at,
    )
    db.add(token)
    db.commit()

    try:
        mailer.send_token(
            MailMessage(
                to=normalized,
                purpose=AuthTokenPurpose.password_reset.value,
                token=raw,
                expires_at=expires_at,
            )
        )
    except Exception as error:  # noqa: BLE001 - 发信失败不能变成枚举判据
        # 作废刚生成的令牌：发不出去的信不该留下一条可用凭据。
        db.execute(
            update(AuthToken)
            .where(AuthToken.id == token.id, AuthToken.consumed_at.is_(None))
            .values(consumed_at=datetime.now(UTC))
        )
        db.commit()
        audit.log_event(
            "auth.password_reset.mail_failed",
            level=logging.WARNING,
            error_class=type(error).__name__,
        )


def confirm_password_reset(
    db: DbSession,
    *,
    raw_token: str,
    new_password: str,
    settings: Settings,
) -> int:
    """消费令牌并改密；返回撤销的会话数。**会 commit**。"""
    validate_password(new_password)
    now = datetime.now(UTC)

    # 一条语句完成"校验 + 标记"：并发请求里只有一个能 RETURNING 出行。
    user_id = db.execute(
        update(AuthToken)
        .where(
            AuthToken.token_hash == _digest(raw_token),
            AuthToken.purpose == AuthTokenPurpose.password_reset.value,
            AuthToken.consumed_at.is_(None),
            AuthToken.expires_at > now,
        )
        .values(consumed_at=now)
        .returning(AuthToken.user_id)
    ).scalar_one_or_none()
    if user_id is None:
        raise InvalidOneTimeToken()

    identity = _password_identity(db, user_id=int(user_id))
    if identity is None:  # pragma: no cover - 令牌只能由有口令身份的行产生
        db.rollback()
        raise InvalidOneTimeToken()

    identity.secret_hash = hash_password(new_password)
    public_id = db.execute(
        select(User.public_id).where(User.id == int(user_id))
    ).scalar_one_or_none()
    revoked = session_service.revoke_all_sessions(
        db, user_id=int(user_id), reason="password_reset"
    )
    db.commit()
    if public_id is not None:
        audit.password_changed(user_public_id=public_id, revoked_sessions=revoked)
    return revoked


def request_email_verification(
    db: DbSession,
    *,
    ctx: UserContext,
    mailer: Mailer,
    settings: Settings,
) -> None:
    """给当前账号的邮箱发一封验证信。已登录，因此可以明确报错。"""
    # 先判能力、再查身份、再建令牌：通道没开时不该产生一行注定要作废的令牌。
    if not settings.mail_delivery_enabled:
        raise MailDeliveryUnavailable()

    identity = _password_identity(db, user_id=ctx.user_id)
    if identity is None:
        raise NotFoundError("这个账号没有可验证的邮箱")

    raw, digest = _new_token()
    expires_at = datetime.now(UTC) + timedelta(hours=settings.email_verify_token_ttl_hours)
    token = AuthToken(
        user_id=identity.user_id,
        purpose=AuthTokenPurpose.email_verify.value,
        token_hash=digest,
        expires_at=expires_at,
    )
    db.add(token)
    db.commit()

    try:
        mailer.send_token(
            MailMessage(
                to=identity.subject,
                purpose=AuthTokenPurpose.email_verify.value,
                token=raw,
                expires_at=expires_at,
            )
        )
    except Exception as error:
        db.execute(
            update(AuthToken)
            .where(AuthToken.id == token.id, AuthToken.consumed_at.is_(None))
            .values(consumed_at=datetime.now(UTC))
        )
        db.commit()
        audit.log_event(
            "auth.email_verify.mail_failed",
            level=logging.WARNING,
            error_class=type(error).__name__,
        )
        raise MailDeliveryUnavailable() from error


def confirm_email_verification(db: DbSession, *, raw_token: str) -> None:
    """消费验证令牌并置 `email_verified = true`。"""
    now = datetime.now(UTC)
    user_id = db.execute(
        update(AuthToken)
        .where(
            AuthToken.token_hash == _digest(raw_token),
            AuthToken.purpose == AuthTokenPurpose.email_verify.value,
            AuthToken.consumed_at.is_(None),
            AuthToken.expires_at > now,
        )
        .values(consumed_at=now)
        .returning(AuthToken.user_id)
    ).scalar_one_or_none()
    if user_id is None:
        raise InvalidOneTimeToken()

    identity = _password_identity(db, user_id=int(user_id))
    if identity is None:  # pragma: no cover
        db.rollback()
        raise InvalidOneTimeToken()
    identity.email_verified = True
    db.commit()


__all__ = [
    "confirm_email_verification",
    "confirm_password_reset",
    "request_email_verification",
    "request_password_reset",
]
