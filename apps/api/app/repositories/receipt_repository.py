"""推荐凭据仓储（Phase 11）。

一张表，两种操作：**写入**（生成推荐时落一条）与**读取**（提交反馈时校验目标）。

## 为什么读取也带 `expires_at > now()`

凭据过期之后不能再用来提交反馈。这个判断放在查询里而不是服务层"先取再比时间"：
两处判断迟早会出现"服务层说没过期、清理逻辑说过了期"的分歧，而这里只写一次。

## 清理责任

Phase 12 之前没有后台任务，所以清理发生在**每次写入**之前。现在两处都在：
接口侧"顺手清自己的一小批"（写入前，最多 `limit` 条），Worker 跨用户批量清。
判定条件只有一份（`app.db.retention.due_receipt_ids`），两边不会各说各话。

"有反馈就多留一会儿"是刻意的：用户第二天看到推荐变了，得能找回"为什么这套被降权"。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.user_context import UserContext
from app.db.retention import due_receipt_ids
from app.db.session import CommitOutcomeUnknown
from app.models.recommendation import RecommendationReceipt


class ReceiptRepository:
    __slots__ = ("_ctx", "_session")

    def __init__(self, session: Session, ctx: UserContext) -> None:
        if not isinstance(ctx, UserContext):
            raise TypeError("ReceiptRepository 必须接收 UserContext 实例")
        self._ctx = ctx
        self._session = session

    @property
    def ctx(self) -> UserContext:
        return self._ctx

    @property
    def _user_id(self) -> int:
        return self._ctx.user_id

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def create(
        self,
        *,
        receipt_id: str,
        worn_on: date,
        occasion: str,
        variant: int,
        source: str,
        rules_version: str,
        candidates: list[dict[str, Any]],
        ttl_hours: int,
        retention_days: int,
        purge_limit: int = 20,
    ) -> RecommendationReceipt:
        """落一条凭据（并顺手清理旧的）。提交由本方法负责。"""
        now = datetime.now(UTC)
        receipt = RecommendationReceipt(
            id=receipt_id,
            user_id=self._user_id,
            worn_on=worn_on,
            occasion=occasion,
            variant=variant,
            source=source,
            rules_version=rules_version,
            candidates=candidates,
            expires_at=now + timedelta(hours=ttl_hours),
        )
        try:
            self._purge(retention_days=retention_days, limit=purge_limit, now=now)
            self._session.add(receipt)
            self._session.flush()
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        self._commit()
        return receipt

    def _purge(self, *, retention_days: int, limit: int, now: datetime) -> None:
        """删掉"该走"的凭据。被删的凭据上的反馈一起走（CASCADE）。

        判定条件来自 `app.db.retention.due_receipt_ids` —— 与 Worker 的批量清理
        **同一份** SQL。两处各写一遍的话，"接口认为不该删、Worker 认为该删"这种
        分歧只会以"用户的凭据突然不能打分"的形式出现。
        """
        ids = list(
            self._session.execute(
                due_receipt_ids(
                    now=now, retention_days=retention_days, limit=limit, user_id=self._user_id
                )
            ).scalars()
        )
        if not ids:
            return
        self._session.execute(
            delete(RecommendationReceipt).where(
                RecommendationReceipt.user_id == self._user_id,
                RecommendationReceipt.id.in_(ids),
            )
        )

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------
    def get(self, receipt_id: str) -> RecommendationReceipt | None:
        """取一条**自己的、未过期**的凭据。他人的/不存在的/过期的一律 `None`。"""
        stmt = select(RecommendationReceipt).where(
            RecommendationReceipt.user_id == self._user_id,
            RecommendationReceipt.id == receipt_id,
            RecommendationReceipt.expires_at > func.now(),
        )
        return self._session.execute(stmt).scalar_one_or_none()

    # ------------------------------------------------------------------
    def _commit(self) -> None:
        try:
            self._session.commit()
        except SQLAlchemyError as exc:
            self._rollback_quietly()
            raise CommitOutcomeUnknown() from exc

    def _rollback_quietly(self) -> None:
        try:
            self._session.rollback()
        except SQLAlchemyError:  # 回滚失败不得覆盖原始异常
            pass


__all__ = ["ReceiptRepository"]
