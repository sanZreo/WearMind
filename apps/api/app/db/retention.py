"""保留期限的**唯一**定义（Phase 12 抽取）。

## 为什么单独一个模块

"什么算过期 / 什么算该删"原本散在两处：`DraftImageRepository.purge_expired`
与 `ReceiptRepository._purge`。清理一旦搬进 Worker，就变成**第三个**调用方。
三份各写一遍条件，迟早出现"接口说没过期、Worker 说该删"的分歧 —— 而这种分歧
只会以"用户的凭据突然不能打分"的形式暴露，属于最难定位的一类。

因此这里只放**纯 SQL 条件**（不碰 Session、不提交），由调用方决定事务边界：

| 调用方 | 用途 |
|---|---|
| `DraftImageRepository` | 上传时顺手清自己的过期草稿 |
| `ReceiptRepository` | 生成推荐时顺手清自己的旧凭据 |
| Worker | 跨用户批量清理（唯一的"全库"调用方） |

## 保留期限只有配置一处

草稿的过期时刻 already 写在行里（`draft_images.expires_at`，由
`DRAFT_IMAGE_TTL_HOURS` 算出）；凭据的保留期来自 `FEEDBACK_RETENTION_DAYS`。
本模块只提供**条件**，不引入新的期限常量 —— 否则"配置里 30 天、代码里 90 天"
这种事迟早发生。

## 时间基准

条件里的 `now` 由调用方传入（UTC）。刻意不在 SQL 里写 `now()`：那样"现在是几点"
取决于数据库时钟，而 `expires_at` / `created_at` 是应用时钟写的，两者混用会让
边界测试变得不可复现。传一个 `datetime.now(UTC)` 进来，"同一轮里所有判断
用同一个时刻"就是显然的。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import CompoundSelect, Select, exists, select

from app.models.draft_image import DraftImage
from app.models.recommendation import RecommendationFeedback, RecommendationReceipt
from app.models.worker_run import WorkerRun


def utcnow() -> datetime:
    """Worker 与仓储共用的"现在"。集中一处，避免有人写出 `datetime.now()`（本地时钟）。"""
    return datetime.now(UTC)


def expired_draft_ids(
    *, now: datetime, limit: int | None = None, user_id: int | None = None
) -> Select[tuple[int]]:
    """已过期的草稿资产 id。`expires_at <= now` 是**闭区间**（到点即失效）。

    `user_id=None` 表示"全库" —— 只有 Worker 会这么用。接口侧必须传自己的 id：
    一个普通请求顺手清别人的数据，等于让"什么时候清理"取决于"谁碰巧上传了图片"。

    `limit=None` 表示不限量（接口侧上传时的顺手清理，量本来就只有几条）。
    Worker 一定传 limit：它是"每次做一点"的任务，不能因为某天积压了几万条
    就把一次运行拖成一场大扫除。
    """
    stmt = select(DraftImage.id).where(DraftImage.expires_at <= now)
    if user_id is not None:
        stmt = stmt.where(DraftImage.user_id == user_id)
    stmt = stmt.order_by(DraftImage.expires_at.asc(), DraftImage.id.asc())
    if limit is not None:
        stmt = stmt.limit(limit)
    return stmt


def due_receipt_ids(
    *, now: datetime, retention_days: int, limit: int, user_id: int | None = None
) -> CompoundSelect:
    """该删的凭据 id（Phase 11 的保留策略，逐条不变）。

    两条并列的判定：

    1. `created_at < now - retention_days`：超过保留期，**无论有没有反馈**都删。
    2. `expires_at <= now` 且**没有**任何反馈：过期即删。

    "有反馈就多留一会儿"是刻意的：用户第二天看到推荐变了，得能找回"为什么这套
    被降权"。因此判定 2 带 `NOT EXISTS`，而判定 1 不带 —— 保留期是最终上限。

    删凭据会 CASCADE 删掉它的反馈；这一点由外键保证，本函数不单独删反馈。
    """
    cutoff = now - timedelta(days=retention_days)

    too_old = select(RecommendationReceipt.id).where(RecommendationReceipt.created_at < cutoff)
    expired_without_feedback = select(RecommendationReceipt.id).where(
        RecommendationReceipt.expires_at <= now,
        ~exists().where(RecommendationFeedback.receipt_id == RecommendationReceipt.id),
    )
    if user_id is not None:
        # 两个分支各加一次而不是在外层加：`UNION ALL` 之后不能再简单套 WHERE
        too_old = too_old.where(RecommendationReceipt.user_id == user_id)
        expired_without_feedback = expired_without_feedback.where(
            RecommendationReceipt.user_id == user_id
        )
    return too_old.union_all(expired_without_feedback).limit(limit)


def stale_worker_run_ids(*, now: datetime, retention_days: int, limit: int) -> Select[tuple[int]]:
    """该删的 Worker 执行记录 id（Phase 14）。

    **只**作用于 `worker_runs` —— 这是观测数据，不是业务数据。清理它不会影响
    任何用户可见的内容，最坏结果是"历史执行记录少了几条"。

    条件是 `started_at < now - retention_days`（严格小于）：保留期设成 N 天时，
    第 N 天那一轮不该在它还没过完的时候被删掉。
    """
    cutoff = now - timedelta(days=retention_days)
    return (
        select(WorkerRun.id)
        .where(WorkerRun.started_at < cutoff)
        .order_by(WorkerRun.started_at.asc(), WorkerRun.id.asc())
        .limit(limit)
    )


__all__ = ["due_receipt_ids", "expired_draft_ids", "stale_worker_run_ids", "utcnow"]
