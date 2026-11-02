"""widen worker_runs task check for the runs-retention task

Revision ID: a7c9e4f1b2d8
Revises: b7e4c2a9d1f6
Create Date: 2026-11-01 10:00:00.000000

Phase 14：Worker 增加第三个任务 `worker_runs`（清自己的执行记录）。

## 为什么需要一条迁移

`worker_runs.task` 上有一条 CHECK（Phase 12 只允许 `draft_images` / `receipts`）。
新增任务写入第一行时就会撞上它 —— 而且是在**清理跑完、准备记账**的那一刻失败，
错误还只会出现在日志里。所以必须先把约束放宽。

## 有没有数据风险

没有。只改一条 CHECK 约束的取值集合：既有行的取值本来就在新集合里，
约束检查对它们必然通过；表结构与索引不动。

## 回滚

`downgrade()` 会先删掉 `task = 'worker_runs'` 的行，再收回约束 —— 否则旧约束
会被这些行直接顶住。删的是**观测**记录，不是业务数据；这里刻意写明，
避免有人以为回滚会动用户的东西。
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c9e4f1b2d8"
down_revision: str | Sequence[str] | None = "b7e4c2a9d1f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEW_TASKS_IN = "('draft_images', 'receipts', 'worker_runs')"
_OLD_TASKS_IN = "('draft_images', 'receipts')"
_CONSTRAINT = "ck_worker_runs_task_valid"


def upgrade() -> None:
    """Upgrade schema."""
    # `op.f()` 标成"最终名字"：命名约定是 `ck_<table>_<name>`，直接传
    # `ck_worker_runs_task_valid` 会被再前缀一次，变成 `ck_worker_runs_ck_worker_runs_task_valid`
    op.drop_constraint(op.f(_CONSTRAINT), "worker_runs", type_="check")
    op.create_check_constraint(op.f(_CONSTRAINT), "worker_runs", f"task IN {_NEW_TASKS_IN}")


def downgrade() -> None:
    """Downgrade schema."""
    # 旧约束不允许 'worker_runs'，所以先清掉这类**观测**行（不动业务数据）
    op.execute("DELETE FROM worker_runs WHERE task = 'worker_runs'")
    op.drop_constraint(op.f(_CONSTRAINT), "worker_runs", type_="check")
    op.create_check_constraint(op.f(_CONSTRAINT), "worker_runs", f"task IN {_OLD_TASKS_IN}")
