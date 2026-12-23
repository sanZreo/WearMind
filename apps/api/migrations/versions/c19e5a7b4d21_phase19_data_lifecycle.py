"""Phase 19：个人数据管理（导出、删号、找回密码/邮箱验证令牌）

Revision ID: c19e5a7b4d21
Revises: d6a2c9f4e813
Create Date: 2026-11-13 10:00:00.000000

## 变更

1. `users.status` 允许 `deletion_pending`，并加 `deletion_requested_at`：
   自助删号在受理瞬间就要锁定账号（不能登录、旧会话全部失效），但数据由
   Worker 异步清理。把它与 `disabled`（管理员停用）分开，排查时两者不该混。
2. `cleanup_tombstones.kind` 增加 `item_image` / `export_file`，键形态放宽到 `.json`：
   删号要清正式衣物图片，过期导出也要清文件；清理路径仍是同一张墓碑表。
3. `admin_audit_log.action` 增加 `account.delete`：只记目标 public_id 快照与结果。
4. 新表：
   - `data_export_jobs`：导出任务（随机文件键、大小、有效期）；
   - `account_deletion_jobs`：删号任务（**不对 users 建外键**，用户行删掉后
     这条记录仍要能回答"做过这次删除"）；
   - `auth_tokens`：一次性令牌（只存 SHA-256 摘要）。

## 回滚

downgrade 删三张新表并恢复旧 CHECK / 删列。若已产生新状态或新动作的审计行，
约束重建会失败 —— 与之前几次枚举迁移同一约定：回滚前先确认功能未启用。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c19e5a7b4d21"
down_revision: str | Sequence[str] | None = "d6a2c9f4e813"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_KINDS = "'draft_image'"
_NEW_KINDS = "'draft_image', 'item_image', 'export_file'"
_OLD_KEY_PATTERN = r"^[0-9a-f]{32}\.(jpg|png)$"
_NEW_KEY_PATTERN = r"^[0-9a-f]{32}\.(jpg|png|json)$"
_EXPORT_KEY_PATTERN = r"^[0-9a-f]{32}\.json$"
_OLD_ACTIONS = (
    "'user.create', 'user.disable', 'user.enable', 'user.revoke_sessions', "
    "'registration.close', 'registration.open', 'role.grant', 'role.revoke', "
    "'model_provider.create', 'model_provider.update'"
)
_NEW_ACTIONS = _OLD_ACTIONS + ", 'account.delete'"


def upgrade() -> None:
    """Upgrade schema."""
    # ---- users -------------------------------------------------------------
    # 约束名用**裸 SQL**写死：`op.drop_constraint("ck_users_status_valid")`
    # 会被命名约定再前缀一次，变成 `ck_users_ck_users_status_valid`（并不存在）。
    op.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS ck_users_status_valid")
    op.execute(
        "ALTER TABLE users ADD CONSTRAINT ck_users_status_valid "
        "CHECK (status IN ('active', 'disabled', 'deletion_pending'))"
    )
    op.add_column(
        "users",
        sa.Column("deletion_requested_at", sa.DateTime(timezone=True), nullable=True),
    )

    # ---- cleanup_tombstones ------------------------------------------------
    op.execute(
        "ALTER TABLE cleanup_tombstones DROP CONSTRAINT IF EXISTS "
        "ck_cleanup_tombstones_kind_valid"
    )
    op.execute(
        "ALTER TABLE cleanup_tombstones ADD CONSTRAINT ck_cleanup_tombstones_kind_valid "
        f"CHECK (kind IN ({_NEW_KINDS}))"
    )
    op.execute(
        "ALTER TABLE cleanup_tombstones DROP CONSTRAINT IF EXISTS "
        "ck_cleanup_tombstones_storage_key_pattern"
    )
    op.execute(
        "ALTER TABLE cleanup_tombstones ADD CONSTRAINT "
        "ck_cleanup_tombstones_storage_key_pattern "
        f"CHECK (storage_key ~ '{_NEW_KEY_PATTERN}')"
    )

    # ---- admin_audit_log ---------------------------------------------------
    # 历史遗留：b8d4e6f2a913 用 `create_check_constraint` 生成的名字被命名约定
    # 前缀了两次（`ck_admin_audit_log_ck_admin_audit_log_action_valid`）。这里把
    # 两种可能都清掉，再建一个与模型一致的名字。
    op.execute(
        "ALTER TABLE admin_audit_log DROP CONSTRAINT IF EXISTS "
        "ck_admin_audit_log_ck_admin_audit_log_action_valid"
    )
    op.execute(
        "ALTER TABLE admin_audit_log DROP CONSTRAINT IF EXISTS ck_admin_audit_log_action_valid"
    )
    op.execute(
        "ALTER TABLE admin_audit_log ADD CONSTRAINT ck_admin_audit_log_action_valid "
        f"CHECK (action IN ({_NEW_ACTIONS}))"
    )

    # ---- sessions.revoked_reason ------------------------------------------
    op.execute(
        "ALTER TABLE sessions DROP CONSTRAINT IF EXISTS ck_sessions_revoked_reason_valid"
    )
    op.execute(
        "ALTER TABLE sessions ADD CONSTRAINT ck_sessions_revoked_reason_valid "
        "CHECK (revoked_reason IN ('logout', 'password_change', 'admin', "
        "'superseded', 'idle_expired', 'absolute_expired', "
        "'password_reset', 'account_deletion'))"
    )

    # ---- worker_runs.task --------------------------------------------------
    #: Phase 19 新增两个清理任务；CHECK 不放开的话，执行记录会静默写不进去
    #: （`record_run` 只记 warning），`status` 里永远看不到它们。
    op.execute("ALTER TABLE worker_runs DROP CONSTRAINT IF EXISTS ck_worker_runs_task_valid")
    op.execute(
        "ALTER TABLE worker_runs ADD CONSTRAINT ck_worker_runs_task_valid "
        "CHECK (task IN ('draft_images', 'receipts', 'worker_runs', "
        "'exports', 'account_deletions'))"
    )

    # ---- data_export_jobs --------------------------------------------------
    op.create_table(
        "data_export_jobs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), primary_key=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "state",
            sa.String(length=16),
            nullable=False,
            server_default="ready",
            comment="ready / failed / expired（expired 为读时展示态）",
        ),
        sa.Column("storage_key", sa.String(length=64), nullable=True, unique=True),
        sa.Column("size_bytes", sa.Integer(), nullable=True),
        sa.Column(
            "counts",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("error_class", sa.String(length=64), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "state IN ('ready', 'failed', 'expired')",
            name=op.f("ck_data_export_jobs_state_valid"),
        ),
        sa.CheckConstraint(
            f"storage_key IS NULL OR storage_key ~ '{_EXPORT_KEY_PATTERN}'",
            name=op.f("ck_data_export_jobs_storage_key_pattern"),
        ),
        sa.CheckConstraint(
            "size_bytes IS NULL OR size_bytes >= 0",
            name=op.f("ck_data_export_jobs_size_non_negative"),
        ),
    )
    op.create_index(
        "ix_data_export_jobs_user_id_created_at",
        "data_export_jobs",
        ["user_id", "created_at"],
    )

    # ---- account_deletion_jobs --------------------------------------------
    op.create_table(
        "account_deletion_jobs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("user_public_id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "state",
            sa.String(length=16),
            nullable=False,
            server_default="pending",
            comment="pending / completed；失败回到 pending 并退避重试",
        ),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("last_error_class", sa.String(length=64), nullable=True),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'completed')",
            name=op.f("ck_account_deletion_jobs_state_valid"),
        ),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_account_deletion_jobs_attempts_non_negative")),
        sa.UniqueConstraint("user_id", name=op.f("uq_account_deletion_jobs_user_id")),
    )
    op.create_index(
        "ix_account_deletion_jobs_state_next_attempt_at",
        "account_deletion_jobs",
        ["state", "next_attempt_at"],
    )

    # ---- auth_tokens -------------------------------------------------------
    op.create_table(
        "auth_tokens",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), primary_key=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("purpose", sa.String(length=24), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(length=32), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "purpose IN ('password_reset', 'email_verify')",
            name=op.f("ck_auth_tokens_purpose_valid"),
        ),
        sa.CheckConstraint("octet_length(token_hash) = 32", name=op.f("ck_auth_tokens_token_hash_length")),
    )
    op.create_index("ix_auth_tokens_user_id_purpose", "auth_tokens", ["user_id", "purpose"])


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(
        "ALTER TABLE sessions DROP CONSTRAINT IF EXISTS ck_sessions_revoked_reason_valid"
    )
    op.execute(
        "ALTER TABLE sessions ADD CONSTRAINT ck_sessions_revoked_reason_valid "
        "CHECK (revoked_reason IN ('logout', 'password_change', 'admin', "
        "'superseded', 'idle_expired', 'absolute_expired'))"
    )
    op.execute("ALTER TABLE worker_runs DROP CONSTRAINT IF EXISTS ck_worker_runs_task_valid")
    op.execute(
        "ALTER TABLE worker_runs ADD CONSTRAINT ck_worker_runs_task_valid "
        "CHECK (task IN ('draft_images', 'receipts', 'worker_runs'))"
    )
    op.drop_index("ix_auth_tokens_user_id_purpose", table_name="auth_tokens")
    op.drop_table("auth_tokens")
    op.drop_index(
        "ix_account_deletion_jobs_state_next_attempt_at",
        table_name="account_deletion_jobs",
    )
    op.drop_table("account_deletion_jobs")
    op.drop_index("ix_data_export_jobs_user_id_created_at", table_name="data_export_jobs")
    op.drop_table("data_export_jobs")

    op.execute(
        "ALTER TABLE admin_audit_log DROP CONSTRAINT IF EXISTS ck_admin_audit_log_action_valid"
    )
    op.execute(
        "ALTER TABLE admin_audit_log ADD CONSTRAINT ck_admin_audit_log_action_valid "
        f"CHECK (action IN ({_OLD_ACTIONS}))"
    )

    op.execute(
        "ALTER TABLE cleanup_tombstones DROP CONSTRAINT IF EXISTS "
        "ck_cleanup_tombstones_storage_key_pattern"
    )
    op.execute(
        "ALTER TABLE cleanup_tombstones ADD CONSTRAINT "
        "ck_cleanup_tombstones_storage_key_pattern "
        f"CHECK (storage_key ~ '{_OLD_KEY_PATTERN}')"
    )
    op.execute(
        "ALTER TABLE cleanup_tombstones DROP CONSTRAINT IF EXISTS "
        "ck_cleanup_tombstones_kind_valid"
    )
    op.execute(
        "ALTER TABLE cleanup_tombstones ADD CONSTRAINT ck_cleanup_tombstones_kind_valid "
        f"CHECK (kind IN ({_OLD_KINDS}))"
    )

    op.drop_column("users", "deletion_requested_at")
    op.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS ck_users_status_valid")
    op.execute(
        "ALTER TABLE users ADD CONSTRAINT ck_users_status_valid "
        "CHECK (status IN ('active', 'disabled'))"
    )
