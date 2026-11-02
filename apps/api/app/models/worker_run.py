"""Worker 执行记录（Phase 12）。

## 为什么落库而不是只打日志

"最近跑过没有？删了多少？失败了吗？"是运维第一个会问的问题。日志能回答，
但需要翻文件、认格式、记得日志在哪 —— 那就等于没有。落一张小表，一条命令就能看。

**不**做公开管理端点：Worker 的执行历史属于运维面，不需要经过 HTTP 暴露给任何人。

## 记什么、不记什么

记：任务名、状态、开始/结束时间、耗时、**计数**、错误类别。
不记：用户 id、文件名、完整路径、原始异常消息、任何内容正文。

`counts` 用 JSONB 是为了"每类任务的计数项不同"（草稿有文件计数，凭据没有），
而不是为了按其中字段检索 —— 它只整读整写。

## 一行 = 一次任务，而不是一次进程

一次 run 可能跑两个任务，因此 `run_id` 把同一轮的两行串起来。这样"这一轮删了
多少"与"这个任务最近怎么样"两种问法都能回答。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Identity,
    Index,
    Integer,
    String,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import WorkerRunStatus, WorkerTaskName

_TASKS_IN = ", ".join(f"'{value}'" for value in WorkerTaskName.values())
_STATUSES_IN = ", ".join(f"'{value}'" for value in WorkerRunStatus.values())

#: 与 `recommendation_receipts.id` 同一种形态：uuid4().hex，只有小写十六进制
RUN_ID_PATTERN = r"^[0-9a-f]{32}$"


class WorkerRun(Base):
    """一次任务执行的结果。**只追加**，不更新（失败重跑是新的一行）。"""

    __tablename__ = "worker_runs"

    __table_args__ = (
        CheckConstraint(f"task IN ({_TASKS_IN})", name="task_valid"),
        CheckConstraint(f"status IN ({_STATUSES_IN})", name="status_valid"),
        CheckConstraint(f"run_id ~ '{RUN_ID_PATTERN}'", name="run_id_pattern"),
        CheckConstraint("duration_ms >= 0", name="duration_non_negative"),
        # "最近几次"与"这个任务最近几次"是最常见的两种查询
        Index("ix_worker_runs_started_at", "started_at"),
        Index("ix_worker_runs_task_started_at", "task", "started_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(32), nullable=False)
    task: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)

    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 计数项按任务而定，**只放整数**；绝不放用户内容或文件名
    counts: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: 异常的类名（例如 `OperationalError`），没有则为 NULL
    error_class: Mapped[str | None] = mapped_column(String(64), nullable=True)

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<WorkerRun id={self.id} task={self.task!r} status={self.status!r}>"


__all__ = ["RUN_ID_PATTERN", "WorkerRun"]
