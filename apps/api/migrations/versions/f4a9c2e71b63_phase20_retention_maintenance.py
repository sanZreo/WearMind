"""phase20 retention maintenance for sessions and auth tokens

Revision ID: f4a9c2e71b63
Revises: da2b37f95c04
Create Date: 2026-11-19 21:05:00.000000

Phase 20：把两张"只增不减"的表接入 Worker。

## 为什么需要一条迁移

1. `worker_runs.task` 的 CHECK 不认识 `maintenance`。新任务第一次记账时会撞约束，
   而 `record_run` 对这类失败只记 warning —— 表现是"清理在跑，但 status 里永远
   看不到它"。必须先把取值集合放开。
2. 两个清理条件都按时间列过滤，而这两列此前没有索引：
   `sessions.absolute_expires_at`、`auth_tokens.expires_at`。
   没有索引时第一次清理就是全表扫；表越大、越扫不动，最后没人敢开这个任务。

## 有没有数据风险

没有。只加索引 + 放宽一条 CHECK；既有行的取值本来就在新集合里。

## 回滚

`downgrade()` 先删掉 `task = 'maintenance'` 的**观测**行再收回约束 —— 否则旧约束
会被这些行顶住。删的是执行记录，不是业务数据，也不会让已清理的会话"复活"
（物理删除不可逆，这正是回滚说明要写清的事）。
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f4a9c2e71b63"
down_revision: str | Sequence[str] | None = "da2b37f95c04"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEW_TASKS_IN = (
    "('draft_images', 'receipts', 'worker_runs', "
    "'exports', 'account_deletions', 'maintenance')"
)
_OLD_TASKS_IN = (
    "('draft_images', 'receipts', 'worker_runs', 'exports', 'account_deletions')"
)
_CONSTRAINT = "ck_worker_runs_task_valid"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index(
        "ix_sessions_absolute_expires_at", "sessions", ["absolute_expires_at"], unique=False
    )
    op.create_index("ix_auth_tokens_expires_at", "auth_tokens", ["expires_at"], unique=False)

    op.execute(f"ALTER TABLE worker_runs DROP CONSTRAINT IF EXISTS {_CONSTRAINT}")
    op.execute(
        f"ALTER TABLE worker_runs ADD CONSTRAINT {_CONSTRAINT} CHECK (task IN {_NEW_TASKS_IN})"
    )


def downgrade() -> None:
    """Downgrade schema."""
    # 旧约束不认识 'maintenance'：先清掉这类观测行（不动业务数据）
    op.execute("DELETE FROM worker_runs WHERE task = 'maintenance'")
    op.execute(f"ALTER TABLE worker_runs DROP CONSTRAINT IF EXISTS {_CONSTRAINT}")
    op.execute(
        f"ALTER TABLE worker_runs ADD CONSTRAINT {_CONSTRAINT} CHECK (task IN {_OLD_TASKS_IN})"
    )

    op.drop_index("ix_auth_tokens_expires_at", table_name="auth_tokens")
    op.drop_index("ix_sessions_absolute_expires_at", table_name="sessions")
