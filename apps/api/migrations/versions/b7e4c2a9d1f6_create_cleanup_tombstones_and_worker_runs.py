"""create cleanup tombstones and worker runs

Revision ID: b7e4c2a9d1f6
Revises: f2b90c4d7a15
Create Date: 2026-10-30 18:00:00.000000

Phase 12：定时清理 Worker。**纯增量**：只新建两张表，不改任何既有列，
既有数据原样保留。

两张表各解决一件事：

1. `cleanup_tombstones` —— "哪个文件该删"的**持久线索**。删行与写墓碑必须
   在同一个事务里（由 `DraftImageRepository` 保证），所以任何中断都只留下
   "文件还在、线索还在"，下一轮继续；不会出现"行删了、文件没人知道要删"。
   状态只有 `pending` / `dead`：删成功就直接删行，没有 `done` 这种只增不减的态。
2. `worker_runs` —— 一轮清理的结果（任务、状态、耗时、计数、错误**类名**）。
   写它只是观测，不参与业务判断；写失败不会让清理失败。

两项结构性决定：

- `storage_key` 上带正则 CHECK（32 位十六进制 + `.jpg`/`.png`），和
  `draft_images` / `item_images` 同源。清理任务只按队列删文件，队列里写不进
  路径，于是"路径穿越"在数据库层就被挡住。
- `(kind, storage_key)` 唯一：重放或并发入队时用 `ON CONFLICT DO NOTHING` 收敛，
  不需要"先查后写"。

回滚只删这两张表；不影响既有数据（墓碑丢失意味着已删行的文件可能残留成孤儿，
但不会造成数据损坏）。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "b7e4c2a9d1f6"
down_revision: str | Sequence[str] | None = "f2b90c4d7a15"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS_IN = "('draft_image')"
_STATES_IN = "('pending', 'dead')"
_TASKS_IN = "('draft_images', 'receipts')"
_STATUSES_IN = "('ok', 'partial', 'stopped', 'failed')"
_STORAGE_KEY_PATTERN = r"^[0-9a-f]{32}\.(jpg|png)$"
_RUN_ID_PATTERN = r"^[0-9a-f]{32}$"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "cleanup_tombstones",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column(
            "kind", sa.String(length=24), server_default="draft_image", nullable=False
        ),
        sa.Column("storage_key", sa.String(length=64), nullable=False),
        sa.Column("state", sa.String(length=12), server_default="pending", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_error_class", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            f"kind IN {_KINDS_IN}", name=op.f("ck_cleanup_tombstones_kind_valid")
        ),
        sa.CheckConstraint(
            f"storage_key ~ '{_STORAGE_KEY_PATTERN}'",
            name=op.f("ck_cleanup_tombstones_storage_key_pattern"),
        ),
        sa.CheckConstraint(
            f"state IN {_STATES_IN}", name=op.f("ck_cleanup_tombstones_state_valid")
        ),
        sa.CheckConstraint(
            "attempts >= 0", name=op.f("ck_cleanup_tombstones_attempts_non_negative")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cleanup_tombstones")),
        sa.UniqueConstraint(
            "kind", "storage_key", name=op.f("uq_cleanup_tombstones_kind_storage_key")
        ),
    )
    op.create_index(
        "ix_cleanup_tombstones_state_next_attempt_at",
        "cleanup_tombstones",
        ["state", "next_attempt_at"],
        unique=False,
    )

    op.create_table(
        "worker_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("run_id", sa.String(length=32), nullable=False),
        sa.Column("task", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("counts", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("error_class", sa.String(length=64), nullable=True),
        sa.CheckConstraint(f"task IN {_TASKS_IN}", name=op.f("ck_worker_runs_task_valid")),
        sa.CheckConstraint(f"status IN {_STATUSES_IN}", name=op.f("ck_worker_runs_status_valid")),
        sa.CheckConstraint(
            f"run_id ~ '{_RUN_ID_PATTERN}'", name=op.f("ck_worker_runs_run_id_pattern")
        ),
        sa.CheckConstraint("duration_ms >= 0", name=op.f("ck_worker_runs_duration_non_negative")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_runs")),
    )
    op.create_index("ix_worker_runs_started_at", "worker_runs", ["started_at"], unique=False)
    op.create_index(
        "ix_worker_runs_task_started_at", "worker_runs", ["task", "started_at"], unique=False
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_worker_runs_task_started_at", table_name="worker_runs")
    op.drop_index("ix_worker_runs_started_at", table_name="worker_runs")
    op.drop_table("worker_runs")
    op.drop_index(
        "ix_cleanup_tombstones_state_next_attempt_at", table_name="cleanup_tombstones"
    )
    op.drop_table("cleanup_tombstones")
