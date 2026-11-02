"""Worker 执行记录的写入与查询（Phase 12）。

写入**绝不能**让一次成功的清理变成失败：记录是观测手段，不是业务结果。
因此 `record_run()` 吞掉自己的异常（只打一行 warning），而清理本身照常结束。

查询只给 CLI 的 `status` 子命令用：**没有** HTTP 端点。Worker 的执行历史属于
运维面，不需要对任何用户暴露。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from app.models.cleanup_tombstone import CleanupTombstone
from app.models.enums import CleanupState
from app.models.worker_run import WorkerRun
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from wearmind_worker.cleanup import SessionFactory

logger = logging.getLogger("wearmind.worker")


def record_run(
    sessions: SessionFactory,
    *,
    run_id: str,
    task: str,
    status: str,
    started_at: datetime,
    finished_at: datetime,
    counts: dict[str, int],
    error_class: str | None,
) -> None:
    """写一行执行记录。失败只记 warning —— 清理结果不因"记不下来"而改变。"""
    duration_ms = max(0, int((finished_at - started_at).total_seconds() * 1000))
    try:
        with sessions() as session:
            session.add(
                WorkerRun(
                    run_id=run_id,
                    task=task,
                    status=status,
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_ms=duration_ms,
                    # 只放整数计数：绝不放用户内容、文件名或路径
                    counts={str(key): int(value) for key, value in counts.items()},
                    error_class=(str(error_class)[:64] if error_class else None),
                )
            )
            session.commit()
    except SQLAlchemyError as exc:
        logger.warning("worker run record failed error_class=%s", type(exc).__name__)


def recent_runs(sessions: SessionFactory, *, limit: int = 10) -> list[dict[str, Any]]:
    """最近几次执行（按开始时间倒序）。查询失败向上抛 —— `status` 命令该如实报错。"""
    with sessions() as session:
        rows = session.execute(
            select(
                WorkerRun.run_id,
                WorkerRun.task,
                WorkerRun.status,
                WorkerRun.started_at,
                WorkerRun.duration_ms,
                WorkerRun.counts,
                WorkerRun.error_class,
            )
            .order_by(WorkerRun.started_at.desc(), WorkerRun.id.desc())
            .limit(limit)
        ).all()
    return [
        {
            "run_id": row[0],
            "task": row[1],
            "status": row[2],
            "started_at": row[3],
            "duration_ms": row[4],
            "counts": row[5],
            "error_class": row[6],
        }
        for row in rows
    ]


def health_snapshot(sessions: SessionFactory) -> dict[str, Any]:
    """`status --check` 需要的最小健康视图。

    只有三样东西：

    - **`dead` 墓碑数**：文件删不掉且重试用完。它们是"磁盘上还有该删的东西"的
      唯一线索，值为 0 才是正常。
    - **待办墓碑数**：还有多少文件在队列里（含退避中）。它高不一定是故障
      （积压本来就要多轮），但持续不降说明删除一直失败。
    - **每个任务最近一次的状态**：`failed` 说明那一轮出过错。

    刻意不返回计数明细与错误消息：这是给告警用的，不是给人翻日志用的。
    """
    with sessions() as session:
        dead = int(
            session.execute(
                select(func.count())
                .select_from(CleanupTombstone)
                .where(CleanupTombstone.state == CleanupState.dead.value)
            ).scalar_one()
        )
        pending = int(
            session.execute(
                select(func.count())
                .select_from(CleanupTombstone)
                .where(CleanupTombstone.state == CleanupState.pending.value)
            ).scalar_one()
        )
        # DISTINCT ON (task)：每个任务取最近一行。PG 要求 ORDER BY 首项与 DISTINCT ON 一致
        latest = session.execute(
            select(
                WorkerRun.task,
                WorkerRun.status,
                WorkerRun.started_at,
                WorkerRun.error_class,
            )
            .distinct(WorkerRun.task)
            .order_by(WorkerRun.task, WorkerRun.started_at.desc(), WorkerRun.id.desc())
        ).all()

    return {
        "dead": dead,
        "pending": pending,
        "latest": [
            {
                "task": row[0],
                "status": row[1],
                "started_at": row[2],
                "error_class": row[3],
            }
            for row in latest
        ],
    }


__all__ = ["health_snapshot", "recent_runs", "record_run"]
