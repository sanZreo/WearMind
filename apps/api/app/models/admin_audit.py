"""管理操作审计（Phase 16）。

## 为什么单独一张表，而不是只写日志

日志能回答"发生过什么"，但回答不了"谁对谁做了什么、结果如何"，而且会被轮转、
会被采集端按级别丢弃。管理员操作是**低频、高影响**的一类事件：一次误停用要能
追溯到最后一次改它的人。因此它落库、可查询（`GET /admin/audit`）、有明确保留期。

## 记什么、绝不记什么

记：操作者、目标（均为 `public_id` 快照）、动作、结果、异常**类名**、请求 ID、时间。
不记：邮箱、密码、`secret_hash`、会话令牌、Cookie、User-Agent、IP，
也不记被操作对象的任何业务内容（衣物名、图片、偏好、穿搭）。

`actor_public_id` / `target_public_id` 与对应的 `*_user_id` **并列存储**：
外键在将来删号时会置空或级联，而审计必须能独立读得懂，不能依赖另一张表的存活。

## 只追加

没有 UPDATE 路径，也没有"删除单条"的接口。清理只有一种方式：按保留期删除整批
（`admin_service.purge_audit`）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    String,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import AdminAction, AdminAuditResult

_ACTIONS_IN = ", ".join(f"'{value}'" for value in AdminAction.values())
_RESULTS_IN = ", ".join(f"'{value}'" for value in AdminAuditResult.values())


class AdminAuditLog(Base):
    __tablename__ = "admin_audit_log"

    __table_args__ = (
        CheckConstraint(f"action IN ({_ACTIONS_IN})", name="action_valid"),
        CheckConstraint(f"result IN ({_RESULTS_IN})", name="result_valid"),
        # "最近发生了什么"与"这个人被谁动过"是最常见的两种问法
        Index("ix_admin_audit_log_created_at", "created_at"),
        Index("ix_admin_audit_log_target_user_id", "target_user_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)

    #: 操作者。允许为空：CLI 之外的将来场景（例如系统自动收尾）没有"人"。
    actor_user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: 快照，保证删号后仍能读懂这行是谁做的。CLI 记为 `cli`。
    actor_public_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    action: Mapped[str] = mapped_column(String(32), nullable=False)

    target_user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    target_public_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    result: Mapped[str] = mapped_column(String(16), nullable=False)
    #: 只记异常**类名**：消息里常带 DSN、邮箱或路径。
    error_class: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: HTTP 请求 ID；CLI 写固定值 `cli`。用于和访问日志对上同一次操作。
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    #: 数据库时钟。不用 `TimestampMixin`：审计不需要 `updated_at`（只追加）。
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<AdminAuditLog id={self.id} action={self.action!r} result={self.result!r}>"


__all__ = ["AdminAuditLog"]
