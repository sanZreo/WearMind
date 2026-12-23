"""一次 run 的编排（Phase 12）。

## 三个模式，一条实现

- **单次**（默认）：跑一遍就退出。适合 cron / 手工排查。
- **常驻**：跑一遍、等一轮、再跑。**同一份代码**，只是外面多一层循环。
  刻意不引入 APScheduler / Celery：这里的需求是"每 5 分钟做一点清理"，
  一个 `Event.wait(interval)` 就够，而任何调度框架都会带来配置、注册表和
  "为什么它没触发"的另一套排障方式。
- **dry-run**：只读计数，一个字节都不写（连 `worker_runs` 也不写）。

## 优雅停止

停止信号只在一件事上起作用：**不再开始新的工作**。已经取到的一批会做完、
已删除的文件会记账，然后返回 `stopped`。这样"临停"不会产生"删了一半"的状态 ——
而且即使产生了，下一次 run 也能接着做完（幂等）。

## 失败不带走另一个任务

每个任务独立记账；一个任务抛异常不会让另一个不跑。异常只记**类名**：
消息里可能有 SQL、参数或路径。
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from app.core.config import Settings
from app.db.retention import utcnow
from app.models.enums import WorkerRunStatus, WorkerTaskName
from app.services.export_storage import ExportStorage
from app.services.image_storage import LocalImageStorage

from wearmind_worker.cleanup import (
    Budget,
    LockGuard,
    SessionFactory,
    TaskOutcome,
    run_account_deletions,
    run_draft_images,
    run_exports,
    run_maintenance,
    run_receipts,
    run_worker_runs,
)
from wearmind_worker.runs import record_run

logger = logging.getLogger("wearmind.worker")

DEFAULT_TASKS: tuple[str, ...] = (
    # 先处理删号：它会为正式衣物图片/草稿/导出写墓碑，后面的任务能在同一轮删文件
    WorkerTaskName.account_deletions.value,
    WorkerTaskName.exports.value,
    WorkerTaskName.draft_images.value,
    WorkerTaskName.receipts.value,
    # Phase 20：两张"只增不减"的表（会话、一次性令牌）。放在记账任务之前，
    # 这样它删掉的行数也体现在同一轮的 counts 里。
    WorkerTaskName.maintenance.value,
    # 最后跑：它清的是"这轮刚写不进去"的那张表，顺序无依赖，放最后便于读日志
    WorkerTaskName.worker_runs.value,
)


@dataclass
class RunReport:
    run_id: str
    started_at: datetime
    outcomes: list[TaskOutcome] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return any(outcome.status == WorkerRunStatus.failed.value for outcome in self.outcomes)


def _run_task(
    task: str,
    *,
    settings: Settings,
    sessions: SessionFactory,
    storage: LocalImageStorage,
    export_storage: ExportStorage,
    budget: Budget,
    dry_run: bool,
    guard: LockGuard | None,
) -> TaskOutcome:
    if task == WorkerTaskName.draft_images.value:
        return run_draft_images(
            sessions=sessions,
            storage=storage,
            settings=settings,
            budget=budget,
            dry_run=dry_run,
            guard=guard,
        )
    if task == WorkerTaskName.receipts.value:
        return run_receipts(
            sessions=sessions, settings=settings, budget=budget, dry_run=dry_run, guard=guard
        )
    if task == WorkerTaskName.exports.value:
        return run_exports(
            sessions=sessions,
            export_storage=export_storage,
            settings=settings,
            budget=budget,
            dry_run=dry_run,
            guard=guard,
        )
    if task == WorkerTaskName.account_deletions.value:
        return run_account_deletions(
            sessions=sessions,
            image_storage=storage,
            export_storage=export_storage,
            settings=settings,
            budget=budget,
            dry_run=dry_run,
            guard=guard,
        )
    if task == WorkerTaskName.worker_runs.value:
        return run_worker_runs(
            sessions=sessions, settings=settings, budget=budget, dry_run=dry_run, guard=guard
        )
    if task == WorkerTaskName.maintenance.value:
        return run_maintenance(
            sessions=sessions, settings=settings, budget=budget, dry_run=dry_run, guard=guard
        )
    # CLI 已校验过；走到这里说明有人绕过 CLI 调本函数
    raise ValueError(f"未知任务：{task}")


def execute_run(
    *,
    settings: Settings,
    sessions: SessionFactory,
    storage: LocalImageStorage,
    export_storage: ExportStorage,
    tasks: tuple[str, ...] = DEFAULT_TASKS,
    dry_run: bool = False,
    stop: threading.Event | None = None,
    lock_guard: LockGuard | None = None,
) -> RunReport:
    """跑一轮（每个任务一次）。返回各任务的计数与状态。"""
    run_id = uuid.uuid4().hex
    report = RunReport(run_id=run_id, started_at=utcnow())

    # 删除受理被运维关闭时，**这一类任务整体不跑**：不取行、不加锁、不写墓碑。
    # 已受理的任务原样留在表里（不取消、不改写），账号也仍然锁定 —— 这是
    # "回退时先把删除停下来评估"的那一步，不是"取消删除"。
    if not settings.account_deletion_enabled:
        paused = WorkerTaskName.account_deletions.value
        if paused in tasks:
            tasks = tuple(task for task in tasks if task != paused)
            logger.warning("task=%s skipped reason=deletion_paused run_id=%s", paused, run_id)

    # 一次 run 共享一条总耗时线：慢任务不会把整个 run 拖成"两倍预算"
    deadline = time.monotonic() + settings.worker_run_deadline_s
    logger.info(
        "run start run_id=%s tasks=%d dry_run=%s deadline_s=%.0f",
        run_id,
        len(tasks),
        dry_run,
        settings.worker_run_deadline_s,
    )

    for task in tasks:
        task_started_at = utcnow()
        started = time.monotonic()
        budget = Budget.start(settings, stop, deadline=deadline)
        try:
            outcome = _run_task(
                task,
                settings=settings,
                sessions=sessions,
                storage=storage,
                export_storage=export_storage,
                budget=budget,
                dry_run=dry_run,
                guard=lock_guard,
            )
        except Exception as exc:  # noqa: BLE001 - 一个任务崩了不该带走另一个
            outcome = TaskOutcome(
                task=task,
                status=WorkerRunStatus.failed.value,
                counts={},
                error_class=type(exc).__name__,
            )

        finished_at = utcnow()
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        logger.info(
            "task=%s status=%s duration_ms=%d counts=%s error_class=%s run_id=%s",
            outcome.task,
            outcome.status,
            duration_ms,
            _format_counts(outcome.counts),
            outcome.error_class or "-",
            run_id,
        )
        if not dry_run:
            record_run(
                sessions,
                run_id=run_id,
                task=outcome.task,
                status=outcome.status,
                started_at=task_started_at,
                finished_at=finished_at,
                counts=outcome.counts,
                error_class=outcome.error_class,
            )
        report.outcomes.append(outcome)

    logger.info(
        "run done run_id=%s status=%s",
        run_id,
        "failed" if report.failed else "ok",
    )
    return report


def run_forever(
    *,
    settings: Settings,
    sessions: SessionFactory,
    storage: LocalImageStorage,
    export_storage: ExportStorage,
    tasks: tuple[str, ...] = DEFAULT_TASKS,
    stop: threading.Event,
    interval_s: int | None = None,
    lock_guard: LockGuard | None = None,
) -> int:
    """常驻模式：每轮间隔 `interval_s`，失败按指数退避。

    间隔用 `stop.wait()` 等待：收到停止信号时**立刻**醒来，不必等到时间用完。
    """
    interval = interval_s if interval_s is not None else settings.worker_interval_s
    failures = 0
    logger.info("daemon start interval_s=%d tasks=%d", interval, len(tasks))

    while not stop.is_set():
        report = execute_run(
            settings=settings,
            sessions=sessions,
            storage=storage,
            export_storage=export_storage,
            tasks=tasks,
            stop=stop,
            lock_guard=lock_guard,
        )
        if report.failed:
            failures += 1
            wait = min(interval * (2**failures), settings.worker_file_backoff_max_s)
            logger.warning("run failed; backing off %ds (consecutive=%d)", wait, failures)
        else:
            failures = 0
            wait = interval
        if stop.wait(wait):
            break

    logger.info("daemon stopped")
    return 0


def _format_counts(counts: dict[str, int]) -> str:
    """日志里的计数按下标排序 —— 两次 run 的日志行可以直接 diff。"""
    return ",".join(f"{key}={counts[key]}" for key in sorted(counts))


__all__ = ["DEFAULT_TASKS", "RunReport", "execute_run", "run_forever"]
