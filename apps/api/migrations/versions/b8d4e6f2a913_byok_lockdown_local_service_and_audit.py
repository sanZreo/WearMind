"""BYOK 收口：供应商本机服务标记 + 目录管理审计动作

Revision ID: b8d4e6f2a913
Revises: e5d1a7c93b42
Create Date: 2026-11-03 18:00:00.000000

两件事，都是 BYOK 启用前的安全收口：

1. `model_providers.is_local_service`：HTTP 端点必须被管理员**显式标记**为
   本地服务，才能携带个人 Key。默认 false = 普通个人 Key 只能用于 HTTPS
   远程端点。不加这一列，"本机 Ollama 例外"就只能靠地址前缀去猜 —— 猜错了
   就是把个人云 Key 发进一个明文信道。

2. `admin_audit_log.action` 的 CHECK 扩展两个目录动作（`model_provider.create`
   / `model_provider.update`）。之前目录变更没有审计，"谁把哪个端点关了"
   无从追溯。

## 回滚

downgrade 恢复旧的动作清单并删列；已有审计行若含新动作会导致约束重建失败 ——
因此 downgrade 前须确认没有新动作的审计行（正常路径：回滚时功能尚未启用）。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b8d4e6f2a913"
down_revision: str | Sequence[str] | None = "e5d1a7c93b42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_ACTIONS = (
    "'user.create', 'user.disable', 'user.enable', 'user.revoke_sessions', "
    "'registration.close', 'registration.open', 'role.grant', 'role.revoke'"
)
_NEW_ACTIONS = _OLD_ACTIONS + ", 'model_provider.create', 'model_provider.update'"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "model_providers",
        sa.Column(
            "is_local_service",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
            comment="HTTP 端点必须显式标记为本地服务，才能携带个人 Key",
        ),
    )
    op.execute(
        "ALTER TABLE admin_audit_log DROP CONSTRAINT ck_admin_audit_log_action_valid"
    )
    op.create_check_constraint(
        "ck_admin_audit_log_action_valid",
        "admin_audit_log",
        f"action IN ({_NEW_ACTIONS})",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(
        "ALTER TABLE admin_audit_log DROP CONSTRAINT ck_admin_audit_log_action_valid"
    )
    op.create_check_constraint(
        "ck_admin_audit_log_action_valid",
        "admin_audit_log",
        f"action IN ({_OLD_ACTIONS})",
    )
    op.drop_column("model_providers", "is_local_service")
