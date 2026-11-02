"""推荐反馈仓储（Phase 11）。

## 覆盖语义靠数据库，不靠"先查再写"

`(user_id, receipt_id, candidate_id)` 唯一，写入走 PostgreSQL 的
`INSERT ... ON CONFLICT DO UPDATE`。两个并发的"改成不喜欢"最终只会留下一条，
且不会有一个请求报 500 —— "先 SELECT 再决定 INSERT/UPDATE"在并发下必然打架，
输了的那一方拿到的是 IntegrityError，而它其实什么都没做错。

## 读取只查自己的

列表、单条、以及给规则用的"最近签名"，WHERE 里都带 `user_id`。没有接收
`user_id` 参数的公开方法 —— 归属只能来自构造时的 `UserContext`。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.user_context import UserContext
from app.db.session import CommitOutcomeUnknown
from app.models.enums import FeedbackVerdict
from app.models.recommendation import RecommendationFeedback, RecommendationReceipt


class FeedbackRepository:
    __slots__ = ("_ctx", "_session")

    def __init__(self, session: Session, ctx: UserContext) -> None:
        if not isinstance(ctx, UserContext):
            raise TypeError("FeedbackRepository 必须接收 UserContext 实例")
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
    def upsert(
        self,
        *,
        receipt_id: str,
        candidate_id: int,
        verdict: str,
        reason: str | None,
        signature: str,
        snapshot: list[dict[str, Any]],
        rules_version: str,
        source: str,
    ) -> RecommendationFeedback:
        """建或改一条反馈。同一目标只留一条：改主意就是覆盖。"""
        stmt = (
            pg_insert(RecommendationFeedback)
            .values(
                user_id=self._user_id,
                receipt_id=receipt_id,
                candidate_id=candidate_id,
                verdict=verdict,
                reason=reason,
                signature=signature,
                candidate_snapshot=snapshot,
                rules_version=rules_version,
                source=source,
            )
            .on_conflict_do_update(
                index_elements=["user_id", "receipt_id", "candidate_id"],
                set_={
                    "verdict": verdict,
                    "reason": reason,
                    # 快照与签名以**这次**提交时服务端手里的为准，不沿用旧值
                    "signature": signature,
                    "candidate_snapshot": snapshot,
                    "rules_version": rules_version,
                    "source": source,
                    # core 语句不会触发 ORM 的 onupdate，只能显式写
                    "updated_at": func.now(),
                },
            )
        )
        try:
            self._session.execute(stmt)
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        self._commit()
        return self._select_one(receipt_id=receipt_id, candidate_id=candidate_id)

    def delete(self, *, receipt_id: str, candidate_id: int) -> bool:
        """撤销。返回是否真的删掉了一条（调用方对"没删到"保持沉默，避免成为探针）。"""
        try:
            result = self._session.execute(
                delete(RecommendationFeedback).where(
                    RecommendationFeedback.user_id == self._user_id,
                    RecommendationFeedback.receipt_id == receipt_id,
                    RecommendationFeedback.candidate_id == candidate_id,
                )
            )
            deleted = int(result.rowcount or 0) > 0
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        if deleted:
            self._commit()
        return deleted

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------
    def _select_one(self, *, receipt_id: str, candidate_id: int) -> RecommendationFeedback:
        stmt = select(RecommendationFeedback).where(
            RecommendationFeedback.user_id == self._user_id,
            RecommendationFeedback.receipt_id == receipt_id,
            RecommendationFeedback.candidate_id == candidate_id,
        )
        return self._session.execute(stmt).scalar_one()

    def get(self, *, receipt_id: str, candidate_id: int) -> RecommendationFeedback | None:
        stmt = select(RecommendationFeedback).where(
            RecommendationFeedback.user_id == self._user_id,
            RecommendationFeedback.receipt_id == receipt_id,
            RecommendationFeedback.candidate_id == candidate_id,
        )
        return self._session.execute(stmt).scalar_one_or_none()

    def list(self, *, limit: int, offset: int, receipt_id: str | None = None) -> list[RecommendationFeedback]:
        """按最近修改倒序。同一凭据的反馈一起看时传 `receipt_id`。"""
        stmt = select(RecommendationFeedback).where(
            RecommendationFeedback.user_id == self._user_id
        )
        if receipt_id is not None:
            stmt = stmt.where(RecommendationFeedback.receipt_id == receipt_id)
        stmt = (
            stmt.order_by(RecommendationFeedback.updated_at.desc(), RecommendationFeedback.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(self._session.execute(stmt).scalars())

    def list_detailed(
        self, *, limit: int, offset: int, receipt_id: str | None = None
    ) -> list[tuple[RecommendationFeedback, RecommendationReceipt]]:
        """连同凭据一起取：界面要显示"哪天的、什么场合的第几套"。

        用 INNER JOIN 而不是 LEFT：凭据被删时反馈会跟着 CASCADE 消失，
        所以"有反馈却没有凭据"这个状态在库里不存在。
        """
        stmt = (
            select(RecommendationFeedback, RecommendationReceipt)
            .join(
                RecommendationReceipt,
                RecommendationReceipt.id == RecommendationFeedback.receipt_id,
            )
            .where(RecommendationFeedback.user_id == self._user_id)
        )
        if receipt_id is not None:
            stmt = stmt.where(RecommendationFeedback.receipt_id == receipt_id)
        stmt = (
            stmt.order_by(
                RecommendationFeedback.updated_at.desc(), RecommendationFeedback.id.desc()
            )
            .limit(limit)
            .offset(offset)
        )
        return [(row[0], row[1]) for row in self._session.execute(stmt).all()]

    def count(self, *, receipt_id: str | None = None) -> int:
        stmt = select(func.count()).select_from(RecommendationFeedback).where(
            RecommendationFeedback.user_id == self._user_id
        )
        if receipt_id is not None:
            stmt = stmt.where(RecommendationFeedback.receipt_id == receipt_id)
        return int(self._session.execute(stmt).scalar_one())

    def recent_signals(
        self, *, days: int, limit: int
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """最近一段时间的组合签名，按态度分组：`(disliked, liked)`。

        两个上限都是硬约束：
        - `days` 是**窗口**，避免一条去年的"不喜欢"永远压着同一套组合；
        - `limit` 是**条数**，避免反复请求把权重堆到无穷（同一组合只有一条反馈，
          所以真正的上界是"这个人最近动过多少次反馈"）。

        返回的是去重后的签名列表，顺序按最近修改优先 —— 规则层只需要"在不在这组里"。
        """
        cutoff = datetime.now(UTC) - timedelta(days=days)
        rows = self._session.execute(
            select(RecommendationFeedback.verdict, RecommendationFeedback.signature)
            .where(
                RecommendationFeedback.user_id == self._user_id,
                RecommendationFeedback.updated_at >= cutoff,
            )
            .order_by(RecommendationFeedback.updated_at.desc())
            .limit(limit)
        ).all()

        disliked: list[str] = []
        liked: list[str] = []
        for verdict, signature in rows:
            bucket = disliked if verdict == FeedbackVerdict.dislike.value else liked
            if signature not in bucket:
                bucket.append(signature)
        return tuple(disliked), tuple(liked)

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


def signatures_of(rows: Sequence[RecommendationFeedback]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """把一批反馈行折成 `(disliked, liked)`。测试与将来的批量路径共用一份实现。"""
    disliked: list[str] = []
    liked: list[str] = []
    for row in rows:
        bucket = disliked if row.verdict == FeedbackVerdict.dislike.value else liked
        if row.signature not in bucket:
            bucket.append(row.signature)
    return tuple(disliked), tuple(liked)


__all__ = ["FeedbackRepository", "signatures_of"]
