"""个人数据生命周期（Phase 19）：导出任务、删号任务、一次性令牌。

## 为什么三张表都不存"用户内容"

- `data_export_jobs` 只记"谁、什么时候、生成到哪个随机文件、多大、什么时候过期"，
  文件内容在磁盘上，且只有授权下载接口能读。
- `account_deletion_jobs` 只记"谁要求删除、进行到哪一步、失败了几次"。
  **故意不对 `users` 建外键**：任务完成时用户行已经不存在，外键级联会把
  唯一能证明"这次删除做过"的记录一起删掉。
- `auth_tokens` 只存令牌的 SHA-256 摘要。令牌原文只出现在发给用户的那封信里，
  数据库被拿走也不能直接用来重置密码。

## 导出文件为什么单独一个存储根

导出是 JSON、文件名后缀 `.json`，与图片的 jpg/png 不是同一类内容；
分开根目录 + 分开的键正则，让"图片接口读到导出文件"在路径层面就不可能。
两个根都不在任何静态挂载点之下，下载必须经过认证接口。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.models.enums import AuthTokenPurpose, DeletionState, ExportState

_EXPORT_STATES_IN = ", ".join(f"'{value}'" for value in ExportState.values())
_DELETION_STATES_IN = ", ".join(f"'{value}'" for value in DeletionState.values())
_TOKEN_PURPOSES_IN = ", ".join(f"'{value}'" for value in AuthTokenPurpose.values())

#: 导出文件的键：32 位小写十六进制 + `.json`。与图片键同一个随机源，
#: 但后缀不同 —— 数据库这一层就能挡住"把图片键塞进导出表"。
EXPORT_KEY_PATTERN = r"^[0-9a-f]{32}\.json$"


class DataExportJob(Base, TimestampMixin):
    __tablename__ = "data_export_jobs"

    __table_args__ = (
        CheckConstraint(f"state IN ({_EXPORT_STATES_IN})", name="state_valid"),
        CheckConstraint(
            f"storage_key IS NULL OR storage_key ~ '{EXPORT_KEY_PATTERN}'",
            name="storage_key_pattern",
        ),
        CheckConstraint("size_bytes IS NULL OR size_bytes >= 0", name="size_non_negative"),
        # "我的最近一次导出"是唯一的高频查询
        Index("ix_data_export_jobs_user_id_created_at", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    state: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=ExportState.ready.value
    )
    #: 磁盘上的随机文件名（**不是路径**）。失败的行没有文件。
    storage_key: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: 每类数据的条数，供界面如实说明"导出了多少"；不含任何内容。
    counts: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    #: 只记异常**类名**（如 ValueError / ExportTooLarge）。
    error_class: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AccountDeletionJob(Base, TimestampMixin):
    """一次已受理的自助删号。

    `user_id` **不是外键**：任务完成后用户行被删，这条记录要留下来回答
    "这个 public_id 的账号确实按本人要求清理过"。因此这里只放快照字段。
    """

    __tablename__ = "account_deletion_jobs"

    __table_args__ = (
        CheckConstraint(f"state IN ({_DELETION_STATES_IN})", name="state_valid"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        # 同一用户只受理一次：账号被锁定后无法再次发起，重复插入只能是重放
        UniqueConstraint("user_id"),
        Index("ix_account_deletion_jobs_state_next_attempt_at", "state", "next_attempt_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    user_public_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    state: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=DeletionState.pending.value
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_error_class: Mapped[str | None] = mapped_column(String(64), nullable=True)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuthToken(Base, TimestampMixin):
    """一次性令牌（找回密码 / 验证邮箱）。

    `token_hash` 是 32 字节 SHA-256 摘要并且**唯一**：消费时用
    `UPDATE ... WHERE token_hash = ... AND consumed_at IS NULL RETURNING`
    一条语句完成"校验 + 标记"，并发下也只有一个人能成功。
    """

    __tablename__ = "auth_tokens"

    __table_args__ = (
        CheckConstraint(f"purpose IN ({_TOKEN_PURPOSES_IN})", name="purpose_valid"),
        CheckConstraint("octet_length(token_hash) = 32", name="token_hash_length"),
        Index("ix_auth_tokens_user_id_purpose", "user_id", "purpose"),
        # Phase 20：`maintenance` 任务按到期时刻批量清理
        Index("ix_auth_tokens_expires_at", "expires_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    purpose: Mapped[str] = mapped_column(String(24), nullable=False)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: 非 NULL = 已用过（或邮件发送失败被主动作废）。**不删除**：保留"用过了"
    #: 这一事实，重放才会得到"无效"而不是"查不到"。
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


__all__ = ["EXPORT_KEY_PATTERN", "AccountDeletionJob", "AuthToken", "DataExportJob"]
