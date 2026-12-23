"""add user role/status, system settings and admin audit log

Revision ID: c4b8f2a91d37
Revises: a7c9e4f1b2d8
Create Date: 2026-11-02 12:50:00.000000

Phase 16（最小管理员后台）的增量迁移。三件事：

1. `users` 增加 `role` / `status` 两列 + 两条 CHECK，另加 `role_changed_at` /
   `disabled_at` 两个时间列。
2. 新建 `system_settings`（注册开关，key/value）。
3. 新建 `admin_audit_log`（管理操作审计）。

## 数据安全

`role` / `status` 都带 `server_default`，因此**既有行被回填为 `user` / `active`**：
迁移不会提权、也不会让任何人登不进来。这与路线图"既有用户迁移后全部保持普通用户"
是同一件事，而且是由数据库默认值保证的，不依赖某个脚本"记得跑一次"。

`server_default` 刻意**不撤销**：将来若有绕过 ORM 的 INSERT（脚本、psql），
它也必须落进同一个口径，而不是因为漏写 `role` 而失败或写进空值。

## 回滚

`downgrade()` 删列、删表。审计与设置随之消失（它们是本阶段新增的观测/配置数据），
**业务数据一行都不动** —— 用户、衣物、图片、穿搭都还在。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4b8f2a91d37"
down_revision: str | Sequence[str] | None = "a7c9e4f1b2d8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # ---- users：角色与状态 ---------------------------------------------------
    op.add_column(
        "users",
        sa.Column("role", sa.String(length=16), nullable=False, server_default="user"),
    )
    op.add_column(
        "users",
        sa.Column("status", sa.String(length=16), nullable=False, server_default="active"),
    )
    op.add_column("users", sa.Column("role_changed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True))

    # 约束名用 `op.f()`：命名约定会再前缀一次，直接传 ck_users_... 会变成 ck_users_ck_users_...
    op.create_check_constraint(op.f("ck_users_role_valid"), "users", "role IN ('user', 'admin')")
    op.create_check_constraint(
        op.f("ck_users_status_valid"), "users", "status IN ('active', 'disabled')"
    )

    # ---- system_settings ----------------------------------------------------
    op.create_table(
        "system_settings",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", sa.String(length=64), nullable=False),
        sa.Column("updated_by_user_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["updated_by_user_id"],
            ["users.id"],
            name=op.f("fk_system_settings_updated_by_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_system_settings")),
    )
    # 刻意**不写入**初始行：缺行 = 注册开着，与升级前行为一致。

    # ---- admin_audit_log ---------------------------------------------------
    op.create_table(
        "admin_audit_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("actor_user_id", sa.BigInteger(), nullable=True),
        sa.Column("actor_public_id", sa.String(length=64), nullable=True),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("target_user_id", sa.BigInteger(), nullable=True),
        sa.Column("target_public_id", sa.String(length=64), nullable=True),
        sa.Column("result", sa.String(length=16), nullable=False),
        sa.Column("error_class", sa.String(length=64), nullable=True),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            "action IN ('user.create', 'user.disable', 'user.enable', 'user.revoke_sessions', "
            "'registration.close', 'registration.open', 'role.grant', 'role.revoke')",
            name=op.f("ck_admin_audit_log_action_valid"),
        ),
        sa.CheckConstraint(
            "result IN ('ok', 'denied', 'failed')", name=op.f("ck_admin_audit_log_result_valid")
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            name=op.f("fk_admin_audit_log_actor_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["target_user_id"],
            ["users.id"],
            name=op.f("fk_admin_audit_log_target_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_admin_audit_log")),
    )
    op.create_index(
        op.f("ix_admin_audit_log_created_at"), "admin_audit_log", ["created_at"], unique=False
    )
    op.create_index(
        op.f("ix_admin_audit_log_target_user_id"), "admin_audit_log", ["target_user_id"], unique=False
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_admin_audit_log_target_user_id"), table_name="admin_audit_log")
    op.drop_index(op.f("ix_admin_audit_log_created_at"), table_name="admin_audit_log")
    op.drop_table("admin_audit_log")

    op.drop_table("system_settings")

    op.drop_constraint(op.f("ck_users_status_valid"), "users", type_="check")
    op.drop_constraint(op.f("ck_users_role_valid"), "users", type_="check")
    op.drop_column("users", "disabled_at")
    op.drop_column("users", "role_changed_at")
    op.drop_column("users", "status")
    op.drop_column("users", "role")
