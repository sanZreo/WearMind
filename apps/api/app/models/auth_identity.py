"""认证身份模型（Phase 3 / T2）。

设计依据：`docs/design/phase3-auth-design.md` §6.1（为什么独立成表）、
§6.2（字段与约束）、§6.4 / §6.4.1（`subject` 里存的必须是规范化邮箱）。

## 为什么不把 `email` / `password_hash` 加到 `users`（§6.1）

`users` 会变成"账号 + 凭据"混合体：将来加 OAuth 时 `password_hash` 对本就用不上
密码的用户只能为 `NULL`（语义含糊），而一个用户想绑多种登录方式时无处可放。
本表把"登录方式"抽成行，加 provider 只需改 CHECK 值，不动表结构。

## 三条约束各自防什么

| 约束 | 防的事故 |
|---|---|
| `uq_auth_identities_provider_subject` | 同一邮箱注册两次（并发下也成立） |
| `ck_auth_identities_provider_valid` | `provider` 拼写错误（如 `pasword`）造出永久无法登录的行 |
| `ck_auth_identities_secret_required` | `password` 身份没有哈希 → "有账号没密码"的不可登录孤儿行 |

## 邮箱唯一性只由数据库裁决（§6.4 第 4 行）

模型层**不做**任何"先查再插"的校验，也不装 `before_insert` 之类的规范化钩子 ——
那等于在应用层再实现一套规则，与 `app/core/security.py::normalize_email` 形成
两个事实来源。写库前必须由调用方（T5 的注册流程）先规范化再插入，
数据库只负责用唯一索引把并发者串行化。
"""

from __future__ import annotations

from typing import Final

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin

#: 设计文档 §6.2 钉死的三个 provider 取值。
#: 用 VARCHAR + CHECK（而非原生 ENUM）：加 provider 只需改 CHECK 值，
#: 理由与 `app/models/enums.py` 顶部那段一致。
PROVIDERS: Final = ("password", "github", "google")

# 从 Python 元组生成 CHECK 值列表，保持单一事实来源
_PROVIDER_IN = ", ".join(f"'{value}'" for value in PROVIDERS)


class AuthIdentity(Base, TimestampMixin):
    __tablename__ = "auth_identities"

    __table_args__ = (
        # 只写列、不写 name：交给 naming_convention 生成
        # uq_auth_identities_provider_subject（与设计文档里的名字一致）
        UniqueConstraint("provider", "subject"),
        # CHECK 必须显式命名：naming_convention 的 ck 模板是
        # `ck_%(table_name)s_%(constraint_name)s`，不给名字会直接报错
        CheckConstraint(f"provider IN ({_PROVIDER_IN})", name="provider_valid"),
        CheckConstraint(
            "provider <> 'password' OR secret_hash IS NOT NULL", name="secret_required"
        ),
        Index("ix_auth_identities_user_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        # 不写 name：naming_convention 生成 fk_auth_identities_user_id_users
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    provider: Mapped[str] = mapped_column(String(32), nullable=False)

    #: provider 内的唯一标识。`password` 时是**规范化后的邮箱**（小写、去首尾空白）。
    #: 长度 255 > 邮箱上限 254，留 1 个字符余量，不为将来放宽打补丁。
    subject: Mapped[str] = mapped_column(String(255), nullable=False)

    #: 仅 `password` 用，存 Argon2id 的 PHC 字符串（自带参数与盐）；其它 provider 为 NULL。
    #: 定参 t=3 / m=65536KiB / p=4 时 PHC 约 100 字符，255 是安全余量。
    secret_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)

    #: 预留字段。当前无邮件通道，注册后恒为 false 但**不阻塞登录**（决策 D3、§6.5）。
    email_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        # 刻意不含 subject：那是邮箱（个人数据），§12.1 禁止进日志；
        # repr 很容易被 `logger.exception` 顺手打进日志，所以从源头就不给。
        return f"<AuthIdentity id={self.id} user_id={self.user_id} provider={self.provider!r}>"
