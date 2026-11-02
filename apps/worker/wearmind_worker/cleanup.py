"""两类实际清理任务（Phase 12）。

只有两个，没有第三个：

1. **过期识别草稿**：删行（同事务写墓碑）→ 删文件（按墓碑，带引用检查与退避重试）。
2. **过期推荐凭据**：按 Phase 11 的保留策略删行，反馈随外键 CASCADE 一起走。

## 三条不许越过的线

- **不删正式衣物图片**：`item_images` 只被**读**（作为"这个文件仍被引用"的证据），
  从不被删。
- **不扫目录**：删除只针对墓碑里记着的键。目录里的未知文件（包括历史上的孤儿、
  写到一半的 `.tmp-*`）一律不动 —— "清理"不是"清空"。
- **键必须合法**：路径由 `LocalImageStorage.path_for()` 拼，它按正则校验键的形状
  并把解析结果与存储根比对。本模块连"自己拼路径"的能力都没有。

## 为什么先删行、后删文件

反过来（先删文件再删行）会造出"行在、文件没了"——那是数据损坏，不是孤儿。
先删行 + 同事务写墓碑，则任何中断都只留下"文件还在、线索还在"，下一轮继续。

## 提交结果未知时怎么办

**不删文件。** 那一刻 COMMIT 可能已经生效（行已删、墓碑已写），也可能没有
（行还在、文件仍被引用）。此时删文件，就是在赌"哪一半成功了"。正确的做法是
什么都不做，交给下一轮：它读的是**已提交**的状态。

## 时间基准

每批取一次 `utcnow()`，同一批内的所有判断共用它。不写 SQL 的 `now()`：
那会让"现在几点"取决于数据库时钟，而 `expires_at` 是应用时钟写的。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final

from app.core.config import Settings
from app.db.cleanup_queue import record_tombstones
from app.db.retention import due_receipt_ids, expired_draft_ids, stale_worker_run_ids, utcnow
from app.db.session import CommitOutcomeUnknown
from app.models.cleanup_tombstone import CleanupTombstone
from app.models.draft_image import DraftImage
from app.models.enums import CleanupKind, CleanupState, WorkerRunStatus, WorkerTaskName
from app.models.item_image import ItemImage
from app.models.recommendation import RecommendationFeedback, RecommendationReceipt
from app.models.worker_run import WorkerRun
from app.services.image_storage import LocalImageStorage
from sqlalchemy import delete, func, literal, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from wearmind_worker.db import LockLost

logger = logging.getLogger("wearmind.worker")

SessionFactory = Callable[[], Session]
#: 互斥守卫：每批之前调用一次。锁没了就抛 `LockLost`（见 `wearmind_worker.db`）。
LockGuard = Callable[[], None]

KIND: Final = CleanupKind.draft_image

#: 键非法时的错误类别。它不来自异常（`path_for` 抛 `ValueError`），而是一个
#: **永久**错误：再试一百次也不会变合法，直接置 `dead`。
INVALID_KEY: Final = "InvalidStorageKey"

#: 单条墓碑的处理结果
OUTCOME_DELETED: Final = "deleted"
OUTCOME_SKIPPED: Final = "skipped"
OUTCOME_FAILED: Final = "failed"
OUTCOME_DEAD: Final = "dead"


@dataclass
class TaskOutcome:
    """一个任务的结果。`counts` 只放整数 —— 它会被写进 `worker_runs.counts`。"""

    task: str
    status: str = WorkerRunStatus.ok.value
    counts: dict[str, int] = field(default_factory=dict)
    error_class: str | None = None


@dataclass
class Budget:
    """单轮的三道边界：总耗时、处理条数、停止信号。

    三者任一命中就收尾 —— 已完成的批次保留，剩下的下一轮继续。这不是"失败"，
    而是"每次做一点"这个设计本身的形状。
    """

    deadline: float
    max_items: int
    stop: threading.Event | None = None

    @classmethod
    def start(
        cls, settings: Settings, stop: threading.Event | None, *, deadline: float | None = None
    ) -> Budget:
        """`deadline` 传入时用调用方的（一次 run 内多个任务共享同一条总耗时线）。"""
        cutoff = (
            deadline
            if deadline is not None
            else time.monotonic() + settings.worker_run_deadline_s
        )
        return cls(deadline=cutoff, max_items=settings.worker_max_items_per_run, stop=stop)

    def stopped(self) -> bool:
        return self.stop is not None and self.stop.is_set()

    def expired(self) -> bool:
        return time.monotonic() >= self.deadline

    def allows(self, processed: int) -> bool:
        return processed < self.max_items and not self.stopped() and not self.expired()

    def batch_limit(self, batch_size: int, processed: int) -> int:
        """这一批最多取多少条：**不超过配置批量，也不超过剩余额度**。

        只按 `batch_size` 取会超发：`MAX_ITEMS=5` + `BATCH_SIZE=100` 时，
        第一批就会拿走 100 条 —— 配置里写的上限根本没生效，而"上限"正是本任务
        能被安全叫停的前提。
        """
        return max(1, min(batch_size, self.max_items - processed))


# ---------------------------------------------------------------------------
# 事务小工具
# ---------------------------------------------------------------------------


def _commit(session: Session) -> None:
    """提交；失败统一转成 `CommitOutcomeUnknown`。

    **不吞异常。** 调用方必须知道"这次提交不知道成没成"，才能决定不删文件。
    """
    try:
        session.commit()
    except SQLAlchemyError as exc:
        _rollback_quietly(session)
        raise CommitOutcomeUnknown() from exc


def _rollback_quietly(session: Session) -> None:
    try:
        session.rollback()
    except SQLAlchemyError:  # 回滚失败不得覆盖原始异常
        logger.warning("worker rollback failed; original exception preserved")


# ---------------------------------------------------------------------------
# 文件删除
# ---------------------------------------------------------------------------


def _delete_file(storage: LocalImageStorage, key: str) -> tuple[bool, str | None, bool]:
    """删一个文件。返回 `(是否已不存在, 错误类别, 是否永久错误)`。

    - 文件本就不存在 → `(True, None, False)`：删除是幂等的，可以清墓碑了。
    - 键不合法 / 逃出存储根 → `(False, "InvalidStorageKey", True)`：不再重试。
    - 其它 `OSError` → `(False, 异常类名, False)`：可退避重试。

    只记异常**类名**：`OSError` 的消息里常带完整路径，而路径不该进日志或数据库。
    """
    try:
        path = storage.path_for(key)
    except ValueError:
        return False, INVALID_KEY, True
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        return False, type(exc).__name__, False
    return True, None, False


def _referenced(session: Session, key: str) -> bool:
    """这个键是否仍被**有效行**引用（草稿或正式衣物图片）。

    正常路径下不会命中：墓碑与"删行"同事务提交，所以看到墓碑时行已经没了。
    但它挡住两种真实场景：手工改过库、以及某次提交"看起来失败其实成功"之后的
    重放。**有效引用优先于清理** —— 宁可留一个文件，也不删一个还被指向的文件。
    """
    stmt = select(
        or_(
            select(literal(1)).where(DraftImage.storage_key == key).exists(),
            select(literal(1)).where(ItemImage.storage_key == key).exists(),
        )
    )
    return bool(session.execute(stmt).scalar())


def _guard_error(guard: LockGuard | None) -> str | None:
    """锁还安全吗？返回错误类别表示"已经不互斥了"，必须立刻收尾。

    为什么要在**每批之前**查：咨询锁挂在一条专用连接上，那条连接断了，锁就被
    数据库释放了 —— 此刻可能已有第二个 Worker 在跑。继续删文件不再是"有人保证
    互斥"，而是"两个进程同时改同一批数据"。
    """
    if guard is None:
        return None
    try:
        guard()
    except LockLost as exc:
        logger.warning("advisory lock lost; aborting task error_class=%s", type(exc).__name__)
        return type(exc).__name__
    return None


def _backoff_seconds(settings: Settings, attempts: int) -> int:
    """指数退避，封顶。`attempts` 是**已经失败的次数**。"""
    exponent = max(0, attempts - 1)
    # 2**exponent 在 attempts 很大时会爆掉，先按上限截断再乘
    if exponent >= 20:
        return settings.worker_file_backoff_max_s
    return min(
        settings.worker_file_backoff_base_s * (2**exponent),
        settings.worker_file_backoff_max_s,
    )


# ---------------------------------------------------------------------------
# 任务一：过期识别草稿（行 + 文件）
# ---------------------------------------------------------------------------


def run_draft_images(
    *,
    sessions: SessionFactory,
    storage: LocalImageStorage,
    settings: Settings,
    budget: Budget,
    dry_run: bool = False,
    guard: LockGuard | None = None,
) -> TaskOutcome:
    counts: dict[str, int] = {
        "rows_deleted": 0,
        "files_deleted": 0,
        "files_skipped": 0,
        "files_retry": 0,
        "files_dead": 0,
    }
    outcome = TaskOutcome(task=WorkerTaskName.draft_images.value, counts=counts)

    if dry_run:
        counts.update(_draft_images_preview(sessions, settings))
        return outcome

    # 1) 过期行 → 墓碑（同一事务）
    while budget.allows(counts["rows_deleted"]):
        lost = _guard_error(guard)
        if lost is not None:
            outcome.status = WorkerRunStatus.failed.value
            outcome.error_class = lost
            return outcome
        now = utcnow()
        try:
            keys = _claim_expired_drafts(
                sessions,
                batch=budget.batch_limit(settings.worker_batch_size, counts["rows_deleted"]),
                now=now,
            )
        except CommitOutcomeUnknown:
            # **这一轮到此为止，一个文件都不删。** 这一刻"行删了没有"是未知的：
            # 真实数据库里墓碑只会在提交成功时可见，但"未知"就该按未知处理 ——
            # 让下一轮去看已提交的状态，比在这里推理更可靠。
            outcome.status = WorkerRunStatus.partial.value
            outcome.error_class = CommitOutcomeUnknown.__name__
            return outcome
        except SQLAlchemyError as exc:
            outcome.status = WorkerRunStatus.failed.value
            outcome.error_class = type(exc).__name__
            return outcome
        if not keys:
            break
        counts["rows_deleted"] += len(keys)

    # 2) 墓碑 → 文件。读的是**已提交**状态，所以这里不会误删"还没提交成功"的文件
    drain_status, drain_error = _drain_tombstones(
        sessions=sessions,
        storage=storage,
        settings=settings,
        budget=budget,
        counts=counts,
        already_processed=counts["rows_deleted"],
        guard=guard,
    )
    if drain_error is not None and outcome.error_class is None:
        outcome.error_class = drain_error
    if drain_status == WorkerRunStatus.failed.value:
        outcome.status = WorkerRunStatus.failed.value
        return outcome
    if outcome.error_class is not None:
        # 墓碑处理过程中遇到"提交未知"：状态与错误类别已经由上面写好，不再猜
        outcome.status = WorkerRunStatus.partial.value
        return outcome

    # 3) 状态以"还剩不剩"为准，而不是以"循环怎么退出"为准
    outcome.status = _draft_status(sessions, budget)
    return outcome


def _draft_images_preview(sessions: SessionFactory, settings: Settings) -> dict[str, int]:
    """dry-run 的只读计数（**不写任何东西**，连 `worker_runs` 也不写）。

    计数本身有上限（= 单轮上限）：dry-run 也要有界，不能让一次"看一眼"
    变成一次全表扫描。因此这里的数字是"本轮最多会处理多少"。
    """
    now = utcnow()
    cap = settings.worker_max_items_per_run
    with sessions() as session:
        rows = session.execute(
            select(func.count()).select_from(expired_draft_ids(now=now, limit=cap).subquery())
        ).scalar_one()
        due_files = (
            select(CleanupTombstone.id)
            .where(
                CleanupTombstone.kind == KIND.value,
                CleanupTombstone.state == CleanupState.pending.value,
                CleanupTombstone.next_attempt_at <= now,
            )
            .limit(cap)
            .subquery()
        )
        files = session.execute(select(func.count()).select_from(due_files)).scalar_one()
    return {"rows_expired": int(rows), "files_due": int(files)}


def _claim_expired_drafts(sessions: SessionFactory, *, batch: int, now: datetime) -> list[str]:
    """删一批过期草稿行并写墓碑（同一事务），返回被删的存储键。"""
    with sessions() as session:
        ids = list(session.execute(expired_draft_ids(now=now, limit=batch)).scalars())
        if not ids:
            return []
        keys = [
            str(key)
            for key in session.execute(
                delete(DraftImage).where(DraftImage.id.in_(ids)).returning(DraftImage.storage_key)
            ).scalars()
        ]
        if keys:
            record_tombstones(session, keys)
        _commit(session)
        return keys


def _drain_tombstones(
    *,
    sessions: SessionFactory,
    storage: LocalImageStorage,
    settings: Settings,
    budget: Budget,
    counts: dict[str, int],
    already_processed: int = 0,
    guard: LockGuard | None = None,
) -> tuple[str, str | None]:
    """按墓碑删文件。返回 `(状态, 错误类别)`。

    一条一条提交，而不是攒一批：文件删除的失败要能**精确**落到某一条上
    （`attempts`、`next_attempt_at`、`last_error_class`），攒批会让"谁失败了"
    在提交失败时变得不可知。

    `already_processed` 是本任务在这一轮**已经删掉的行数**：条数上限按"整个任务"
    算，而不是每删一批文件就重新发一份预算 —— 否则 `MAX_ITEMS=100` 的实际工作量
    会变成 200 条（100 行 + 100 文件），配置就不再是配置了。
    """
    processed = already_processed
    while True:
        if budget.stopped():
            return WorkerRunStatus.stopped.value, None
        if budget.expired() or processed >= budget.max_items:
            return WorkerRunStatus.partial.value, None
        lost = _guard_error(guard)
        if lost is not None:
            return WorkerRunStatus.failed.value, lost

        now = utcnow()
        try:
            batch = _pick_tombstones(
                sessions,
                batch=budget.batch_limit(settings.worker_batch_size, processed),
                now=now,
            )
        except SQLAlchemyError as exc:
            return WorkerRunStatus.failed.value, type(exc).__name__
        if not batch:
            return WorkerRunStatus.ok.value, None

        for tomb_id, key, attempts in batch:
            if budget.stopped():
                return WorkerRunStatus.stopped.value, None
            if budget.expired() or processed >= budget.max_items:
                return WorkerRunStatus.partial.value, None
            lost = _guard_error(guard)
            if lost is not None:
                return WorkerRunStatus.failed.value, lost
            processed += 1
            try:
                result = _handle_tombstone(
                    sessions,
                    storage,
                    settings,
                    tomb_id=tomb_id,
                    key=key,
                    attempts=attempts,
                    now=now,
                )
            except CommitOutcomeUnknown:
                # 这一条的结果未知；不重试、不猜，交给下一轮（删除是幂等的）
                return WorkerRunStatus.partial.value, CommitOutcomeUnknown.__name__
            except SQLAlchemyError as exc:
                return WorkerRunStatus.failed.value, type(exc).__name__
            _count(counts, result)


def _pick_tombstones(
    sessions: SessionFactory, *, batch: int, now: datetime
) -> list[tuple[int, str, int]]:
    with sessions() as session:
        rows = session.execute(
            select(CleanupTombstone.id, CleanupTombstone.storage_key, CleanupTombstone.attempts)
            .where(
                CleanupTombstone.kind == KIND.value,
                CleanupTombstone.state == CleanupState.pending.value,
                CleanupTombstone.next_attempt_at <= now,
            )
            .order_by(CleanupTombstone.next_attempt_at.asc(), CleanupTombstone.id.asc())
            .limit(batch)
        ).all()
    return [(int(row[0]), str(row[1]), int(row[2])) for row in rows]


def _handle_tombstone(
    sessions: SessionFactory,
    storage: LocalImageStorage,
    settings: Settings,
    *,
    tomb_id: int,
    key: str,
    attempts: int,
    now: datetime,
) -> str:
    """处理一条墓碑；返回 `deleted` / `skipped` / `failed` / `dead`。"""
    with sessions() as session:
        if _referenced(session, key):
            # 有效引用优先：直接丢掉这条墓碑（文件本来就该留着）
            session.execute(delete(CleanupTombstone).where(CleanupTombstone.id == tomb_id))
            _commit(session)
            return OUTCOME_SKIPPED

    # 文件 IO 刻意放在事务之外：不要在持有事务时做可能很慢的系统调用
    gone, error_class, permanent = _delete_file(storage, key)

    with sessions() as session:
        if gone:
            session.execute(delete(CleanupTombstone).where(CleanupTombstone.id == tomb_id))
            _commit(session)
            return OUTCOME_DELETED

        new_attempts = attempts + 1
        dead = permanent or new_attempts >= settings.worker_file_max_attempts
        session.execute(
            update(CleanupTombstone)
            .where(CleanupTombstone.id == tomb_id)
            .values(
                attempts=new_attempts,
                last_error_class=error_class,
                state=CleanupState.dead.value if dead else CleanupState.pending.value,
                next_attempt_at=now + timedelta(seconds=_backoff_seconds(settings, new_attempts)),
            )
        )
        _commit(session)
        return OUTCOME_DEAD if dead else OUTCOME_FAILED


def _count(counts: dict[str, int], result: str) -> None:
    mapping = {
        OUTCOME_DELETED: "files_deleted",
        OUTCOME_SKIPPED: "files_skipped",
        OUTCOME_FAILED: "files_retry",
        OUTCOME_DEAD: "files_dead",
    }
    counts[mapping[result]] = counts.get(mapping[result], 0) + 1


def _draft_status(sessions: SessionFactory, budget: Budget) -> str:
    """还剩不剩活儿？剩 → `partial`（下轮继续），不剩 → `ok`。

    不用"循环怎么退出的"来推断状态：达到批量上限退出时，可能刚好做完，
    也可能还剩一大堆。差一次 EXISTS 查询，换来一个不会撒谎的状态。
    """
    if budget.stopped():
        return WorkerRunStatus.stopped.value
    now = utcnow()
    with sessions() as session:
        more_rows = (
            session.execute(
                select(literal(1)).select_from(expired_draft_ids(now=now, limit=1).subquery())
            ).first()
            is not None
        )
        more_files = (
            session.execute(
                select(literal(1))
                .select_from(CleanupTombstone)
                .where(
                    CleanupTombstone.kind == KIND.value,
                    CleanupTombstone.state == CleanupState.pending.value,
                    CleanupTombstone.next_attempt_at <= now,
                )
                .limit(1)
            ).first()
            is not None
        )
    return WorkerRunStatus.partial.value if (more_rows or more_files) else WorkerRunStatus.ok.value


# ---------------------------------------------------------------------------
# 任务二：过期推荐凭据（连同到期反馈）
# ---------------------------------------------------------------------------


def run_receipts(
    *,
    sessions: SessionFactory,
    settings: Settings,
    budget: Budget,
    dry_run: bool = False,
    guard: LockGuard | None = None,
) -> TaskOutcome:
    counts: dict[str, int] = {"receipts_deleted": 0, "feedback_deleted": 0}
    outcome = TaskOutcome(task=WorkerTaskName.receipts.value, counts=counts)

    if dry_run:
        with sessions() as session:
            due = due_receipt_ids(
                now=utcnow(),
                retention_days=settings.feedback_retention_days,
                limit=settings.worker_max_items_per_run,
            )
            counts["receipts_due"] = int(
                session.execute(select(func.count()).select_from(due.subquery())).scalar_one()
            )
        return outcome

    while budget.allows(counts["receipts_deleted"]):
        lost = _guard_error(guard)
        if lost is not None:
            outcome.status = WorkerRunStatus.failed.value
            outcome.error_class = lost
            return outcome
        now = utcnow()
        try:
            batch = _delete_due_receipts(
                sessions,
                settings=settings,
                now=now,
                limit=budget.batch_limit(settings.worker_batch_size, counts["receipts_deleted"]),
            )
        except CommitOutcomeUnknown:
            outcome.status = WorkerRunStatus.partial.value
            outcome.error_class = CommitOutcomeUnknown.__name__
            break
        except SQLAlchemyError as exc:
            outcome.status = WorkerRunStatus.failed.value
            outcome.error_class = type(exc).__name__
            return outcome
        if batch is None:
            break
        receipts, feedback = batch
        counts["receipts_deleted"] += receipts
        counts["feedback_deleted"] += feedback

    if outcome.status == WorkerRunStatus.failed.value:
        return outcome
    if outcome.error_class is not None:
        # 提交结果未知：不再猜"删完了没有"，交给下一轮（删除是幂等的）
        return outcome
    outcome.status = _receipts_status(sessions, settings, budget)
    return outcome


def _delete_due_receipts(
    sessions: SessionFactory, *, settings: Settings, now: datetime, limit: int
) -> tuple[int, int] | None:
    """删一批到期的凭据。返回 `(删掉的凭据数, 连带删掉的反馈数)`；没有则 `None`。

    反馈靠外键 `ON DELETE CASCADE` 走，这里只**数**一下会删掉多少条 ——
    它是"到期反馈"这件事唯一可观察的量，不该只留在数据库里。
    """
    with sessions() as session:
        ids = [
            str(receipt_id)
            for receipt_id in session.execute(
                due_receipt_ids(
                    now=now,
                    retention_days=settings.feedback_retention_days,
                    limit=limit,
                )
            ).scalars()
        ]
        if not ids:
            return None
        feedback = int(
            session.execute(
                select(func.count())
                .select_from(RecommendationFeedback)
                .where(RecommendationFeedback.receipt_id.in_(ids))
            ).scalar_one()
        )
        deleted = session.execute(
            delete(RecommendationReceipt).where(RecommendationReceipt.id.in_(ids))
        ).rowcount
        _commit(session)
        return int(deleted or 0), feedback


def _receipts_status(sessions: SessionFactory, settings: Settings, budget: Budget) -> str:
    if budget.stopped():
        return WorkerRunStatus.stopped.value
    with sessions() as session:
        due = due_receipt_ids(
            now=utcnow(), retention_days=settings.feedback_retention_days, limit=1
        )
        more = session.execute(select(literal(1)).select_from(due.subquery()).limit(1)).first()

    if more is not None:
        return WorkerRunStatus.partial.value
    return WorkerRunStatus.ok.value


# ---------------------------------------------------------------------------
# 任务三：Worker 自己的执行记录（Phase 14）
# ---------------------------------------------------------------------------


def run_worker_runs(
    *,
    sessions: SessionFactory,
    settings: Settings,
    budget: Budget,
    dry_run: bool = False,
    guard: LockGuard | None = None,
) -> TaskOutcome:
    """清理超过保留期的 `worker_runs` 行。

    ## 为什么值得单独一个任务

    执行记录是"每任务每轮一行"。常驻模式 5 分钟一轮、两个任务，一天就是
    **576 行**，一年 21 万行 —— 而 `status` 只看最近 10 条。不清理的话，
    这张纯观测表会慢慢变成库里最大的表，备份也跟着变大。

    ## 只碰这一张表

    这里**不删**任何业务数据（草稿、凭据、衣物、图片），也不碰墓碑 ——
    墓碑代表"还有文件没删掉"，删掉它就是丢失线索。清理范围只有
    `worker_runs` 中 `started_at` 早于保留期的行，且有批量上限。

    本次 run 自己的记录在任务结束后才写入（`runner.execute_run`），
    而保留期至少 1 天，因此不可能删到"正在跑的这轮"。
    """
    counts: dict[str, int] = {"runs_deleted": 0}
    outcome = TaskOutcome(task=WorkerTaskName.worker_runs.value, counts=counts)

    if dry_run:
        with sessions() as session:
            due = stale_worker_run_ids(
                now=utcnow(),
                retention_days=settings.worker_run_retention_days,
                limit=settings.worker_max_items_per_run,
            )
            counts["runs_due"] = int(
                session.execute(select(func.count()).select_from(due.subquery())).scalar_one()
            )
        return outcome

    while budget.allows(counts["runs_deleted"]):
        lost = _guard_error(guard)
        if lost is not None:
            outcome.status = WorkerRunStatus.failed.value
            outcome.error_class = lost
            return outcome
        try:
            deleted = _delete_stale_runs(
                sessions,
                settings=settings,
                now=utcnow(),
                limit=budget.batch_limit(settings.worker_batch_size, counts["runs_deleted"]),
            )
        except CommitOutcomeUnknown:
            # 提交结果未知：删除是幂等的，下一轮按已提交状态继续，不猜
            outcome.status = WorkerRunStatus.partial.value
            outcome.error_class = CommitOutcomeUnknown.__name__
            return outcome
        except SQLAlchemyError as exc:
            outcome.status = WorkerRunStatus.failed.value
            outcome.error_class = type(exc).__name__
            return outcome
        if not deleted:
            break
        counts["runs_deleted"] += deleted

    if budget.stopped():
        outcome.status = WorkerRunStatus.stopped.value
        return outcome
    outcome.status = _runs_status(sessions, settings, budget)
    return outcome


def _delete_stale_runs(
    sessions: SessionFactory, *, settings: Settings, now: datetime, limit: int
) -> int:
    """删一批过期执行记录，返回删除行数。"""
    with sessions() as session:
        ids = stale_worker_run_ids(
            now=now,
            retention_days=settings.worker_run_retention_days,
            limit=limit,
        )
        deleted = session.execute(delete(WorkerRun).where(WorkerRun.id.in_(ids))).rowcount
        if not deleted:
            return 0
        _commit(session)
        return int(deleted)


def _runs_status(sessions: SessionFactory, settings: Settings, budget: Budget) -> str:
    """剩下还有没有过期的执行记录。"""
    now = utcnow()
    with sessions() as session:
        more = session.execute(
            select(literal(1))
            .select_from(
                stale_worker_run_ids(
                    now=now,
                    retention_days=settings.worker_run_retention_days,
                    limit=1,
                ).subquery()
            )
            .limit(1)
        ).first()
    return WorkerRunStatus.partial.value if more is not None else WorkerRunStatus.ok.value


__all__ = [
    "Budget",
    "SessionFactory",
    "TaskOutcome",
    "run_draft_images",
    "run_receipts",
    "run_worker_runs",
]
