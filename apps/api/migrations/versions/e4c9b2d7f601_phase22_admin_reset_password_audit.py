"""phase22 admin reset password audit action

Revision ID: e4c9b2d7f601
Revises: b7d2e4f6a810
Create Date: 2026-12-17 16:30:00.000000

Phase 22：管理员离线重置口令（`scripts/admin_cli.py reset-password`）。

只放宽 `admin_audit_log.action` 的 CHECK 约束，增加一个动作
`user.reset_password`。**纯增量**：不建表、不改列、不动既有数据。

为什么需要迁移：枚举加值而 CHECK 不放开时，重置口令的审计写入会以
`CheckViolation` 失败并整体回滚 —— 属于"必须先迁移才能用"的功能。

回滚会把动作从 CHECK 里移除；若已有 `user.reset_password` 审计行，
回滚会失败（这正是想要的：审计不可被悄悄丢弃）。需要回滚时先确认没有这类行。
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e4c9b2d7f601"
down_revision: str | Sequence[str] | None = "b7d2e4f6a810"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_ACTIONS = (
    "'user.create', 'user.disable', 'user.enable', 'user.revoke_sessions', "
    "'registration.close', 'registration.open', 'role.grant', 'role.revoke', "
    "'model_provider.create', 'model_provider.update', 'account.delete'"
)
_NEW_ACTIONS = _OLD_ACTIONS + ", 'user.reset_password'"


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("ALTER TABLE admin_audit_log DROP CONSTRAINT IF EXISTS ck_admin_audit_log_action_valid")
    op.execute(
        "ALTER TABLE admin_audit_log ADD CONSTRAINT ck_admin_audit_log_action_valid "
        f"CHECK (action IN ({_NEW_ACTIONS}))"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("ALTER TABLE admin_audit_log DROP CONSTRAINT IF EXISTS ck_admin_audit_log_action_valid")
    op.execute(
        "ALTER TABLE admin_audit_log ADD CONSTRAINT ck_admin_audit_log_action_valid "
        f"CHECK (action IN ({_OLD_ACTIONS}))"
    )
