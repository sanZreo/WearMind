"""会话模型（Phase 3 / T2）。表名 `sessions`，**不继承 `TimestampMixin`**。

设计依据：`docs/design/phase3-auth-design.md` §6.3（字段与索引）、
§7.1（令牌形态、四判据、撤销原因）、§7.2（滑动续期）、§12.2（删号级联）。

## 为什么没有 `created_at` / `updated_at`（Q1 裁决，2026-10-26）

设计文档 §6.3 只列了 `issued_at` / `last_seen_at` / `absolute_expires_at` 三个时间点
和 `revoked_at`，没有 `created_at` / `updated_at`。更关键的是 `updated_at` 会**骗人**：

`TimestampMixin` 的 `onupdate=func.now()` 是**由 SQLAlchemy 在 ORM UPDATE 语句里写入**
的（见 `app/db/base.py` 的说明），而滑动续期走的是原生条件 UPDATE
（`app/services/session_renewal.py::renew_last_seen`），不经过 ORM 的 onupdate 机制。
若继承该 mixin，`updated_at` 会长期停在签发时刻，而 `last_seen_at` 每天都在前进 ——
排障时看到"最后更新是 30 天前"会得出完全错误的结论。
因此本表**只用语义明确的时间列**，不为形式一致多造两个会误导人的字段。

## `token_hash` 存什么（§7.1，精确到字节）

`SHA-256(43 个 base64url 字符的 ASCII 字节)`，即 **32 字节二进制**，用 `BYTEA` 存。
不是原始令牌、不是 hex 文本、不是 base64 回编码。选 `BYTEA` 的理由：定长、比较更快、
不会出现大小写/编码不一致（§6.3）。

> 不额外加 `octet_length(token_hash) = 32` 的 CHECK：设计文档没有这条要求，
> 而"32 字节"是由 T3 的令牌生成函数与测试保证的。加一条设计里没有的约束会让
> 迁移与文档产生偏差，需要时再单独提。

## 两个 CHECK 各自防什么

| 约束 | 防的事故 |
|---|---|
| `ck_sessions_revoked_reason_valid` | 撤销原因写成设计外的值（`signout` / `exit` 之类），排障时无法按原因聚合 |
| `ck_sessions_revocation_fields_consistent` | 只写了一个字段：`revoked_at` 有值但没原因 → 查不到为什么下线；有原因但 `revoked_at` 为空 → 四判据里 `revoked_at IS NULL` 仍成立，**会话看起来还是活的** |

## 明确不做的（避免被当成遗漏）

- 不存 IP（§6.3：IP 属个人数据，IPv6 前缀即可定位到户）。
- 不建 CSRF 列（§6.3 末尾：令牌用 `HMAC(key=token_hash)` 现场算，不落库）。
- 不加 `UNIQUE(user_id, provider)` 之类的限制（Q3 裁决：不限制一个用户挂多条 password 身份）。
- 不做物理删除清理（`revoked_at` / 过期行保留作审计，`purge_expired` 属 T3，§7.4）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Final

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import BYTEA
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

#: 设计文档 §6.3 / §7.1 钉死的撤销原因。
#: 两个 `*_expired` 是 v2 补的：区分"用户主动退出"与"自然过期"是排障的硬需求。
#: Phase 19 补两个：找回密码成功、本人删除账号 —— 两者都必须能从事后日志里
#: 与"管理员踢人"区分开。
REVOKED_REASONS: Final = (
    "logout",
    "password_change",
    "admin",
    "superseded",
    "idle_expired",
    "absolute_expired",
    "password_reset",
    "account_deletion",
)

_REASON_IN = ", ".join(f"'{value}'" for value in REVOKED_REASONS)


class Session(Base):
    __tablename__ = "sessions"

    __table_args__ = (
        # 只写列、不写 name：naming_convention 生成 uq_sessions_token_hash
        UniqueConstraint("token_hash"),
        CheckConstraint(f"revoked_reason IN ({_REASON_IN})", name="revoked_reason_valid"),
        # Q2 裁决：撤销时间与撤销原因必须同时为空或同时非空。
        # 两个都是布尔表达式，用 `=` 比较即可；不用 `IS NOT DISTINCT FROM` 是为了
        # 让生成的 SQL 一眼能读懂 —— 这里两边都非 NULL，`=` 的语义完全足够。
        CheckConstraint(
            "(revoked_at IS NULL) = (revoked_reason IS NULL)",
            name="revocation_fields_consistent",
        ),
        Index("ix_sessions_user_id_revoked_at", "user_id", "revoked_at"),
        # Phase 20：`maintenance` 任务按绝对到期批量清理，没有这条索引就是全表扫
        Index("ix_sessions_absolute_expires_at", "absolute_expires_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        # 不写 name：naming_convention 生成 fk_sessions_user_id_users
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    #: `SHA-256(令牌的传输形态)`，固定 32 字节。唯一索引让每次请求的校验是 O(1)。
    token_hash: Mapped[bytes] = mapped_column(BYTEA, nullable=False)

    # 下面三列都**不给 server_default**：设计文档只写了 `NOT NULL`，没规定默认值。
    # 由 T3 的签发逻辑显式赋值（issued_at = now()、absolute_expires_at = now()+30d）。
    # 给默认值等于替设计做决定，宁可在 T3 漏赋值时被 NOT NULL 直接拦住。
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    #: 空闲超时的判据，续期时前移（§7.2 的节流条件 UPDATE 只改这一列）。
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    #: 硬上限，签发时写死，不因活跃而延长（§7.1）。
    absolute_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    #: 非空即失效。**不做物理删除**，保留作审计（§6.3）。
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    revoked_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)

    #: 截断后存储，供"我的登录设备"列表用。截断到多少、按字符还是按字节，
    #: 设计文档未明确 —— 由 T3 写入时决定，本表只保证列宽 255。
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True)

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        # 刻意不含 token_hash：§12.1 明确"连哈希都不能进日志"（可离线比对）。
        return f"<Session id={self.id} user_id={self.user_id} revoked_at={self.revoked_at}>"
