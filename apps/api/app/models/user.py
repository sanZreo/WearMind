"""用户模型。

Phase 1 时本表只承担"数据归属"（`items` 的外键）；Phase 3 起它与 `auth_identities`、
`sessions` 共同构成认证主体；Phase 16 增加了最小角色（`role`）与账号状态（`status`）。

⚠️ 本表**不含**密码：口令哈希在 `auth_identities.secret_hash`，与"这个用户是谁"
分离，这样将来接入第二种登录方式时不必改 `users`。

真实 API 接入后，当前用户必须从**可信认证上下文**（如签名会话 / JWT 校验结果）中获取，
**绝不能接受客户端传入的 user_id**。详见 `docs/design/phase1-users-items.md`。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Identity, String, text
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.models.enums import UserRole, UserStatus

if TYPE_CHECKING:
    from app.models.item import Item

_ROLES_IN = ", ".join(f"'{value}'" for value in UserRole.values())
_STATUSES_IN = ", ".join(f"'{value}'" for value in UserStatus.values())


class User(Base, TimestampMixin):
    __tablename__ = "users"

    __table_args__ = (
        # Phase 16：角色与状态都靠 CHECK 收口。取值集合的单一事实来源是 Python 枚举，
        # 数据库这一层只负责"写不进非法值"。
        CheckConstraint(f"role IN ({_ROLES_IN})", name="role_valid"),
        CheckConstraint(f"status IN ({_STATUSES_IN})", name="status_valid"),
    )

    # 内部主键：BIGINT 自增。用整数而非 UUID 做 PK，
    # 是为了让外键体积更小、B-tree 更紧凑（items 可能很快到万级）。
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)

    # 对外标识：UUID。API 层只暴露 public_id，避免暴露自增 ID
    # （自增 ID 会泄露用户总量与注册顺序，且便于枚举）。
    public_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        nullable=False,
        server_default=text("gen_random_uuid()"),
        unique=True,
        index=True,
    )

    # 展示名。允许为空 —— 认证尚未实现，注册流程会补上；
    # 现在留空比编造一个假字段更诚实。
    display_name: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # ---- Phase 16：最小角色与账号状态 ----------------------------------------
    #: `server_default='user'`：迁移后的**既有用户全部是普通用户**，不自动提权。
    #: 默认值放在数据库而不是只在模型里，是为了让"绕过 ORM 的写入"也落进同一个口径。
    role: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=UserRole.user.value
    )
    #: 同上：默认 `active`，迁移不会让任何人突然登不进来。
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=UserStatus.active.value
    )
    #: 角色最后一次变更时刻（CLI 授予/撤销）。仅作排查线索，不参与授权判定。
    role_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: 停用时刻；恢复时置回 `NULL`。与 `status` 的一致性由服务层维护
    #: （没有加 CHECK：两条都是布尔形态的联合约束，写反了只影响排查，不影响授权）。
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: 本人发起删除的时刻（Phase 19）。与 `deletion_pending` 配套，只用于排查与展示；
    #: 真正的清理进度在 `account_deletion_jobs`。
    deletion_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    items: Mapped[list[Item]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        passive_deletes=True,  # 依赖数据库 ON DELETE CASCADE，不先 SELECT 再逐条删
    )

    @property
    def is_admin(self) -> bool:
        """是否是管理员。**只反映库里读出来的值**，不接受调用方覆盖。

        用作授权的唯一判据（`deps.require_admin`），因此不要在任何地方写
        `role == "admin" or <别的条件>` —— 那会让"授权"变成可协商的东西。
        """
        return self.role == UserRole.admin.value

    @property
    def is_active(self) -> bool:
        return self.status == UserStatus.active.value

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<User id={self.id} public_id={self.public_id} role={self.role}>"
