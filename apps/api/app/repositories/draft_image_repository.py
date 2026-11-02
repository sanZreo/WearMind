"""识别用临时图片资产的仓储（Phase 9）。

与其他仓储同一条边界：构造时必须给 `UserContext`，所有查询都带 `user_id`，
**没有任何接收 user_id 的公开方法**。别人的 `asset_id` 与不存在的 `asset_id`
在 SQL 层就是同一个结果（查不到），因此不存在"先查出来再判断归属"的时间窗。

三条与业务有关的约定：

1. `get_live()` 只在**未过期**时返回：过期资产既不能识别，也不该被读到字节。
2. `purge_expired()` / `trim_to()` 返回**被删掉的存储键**，由调用方在提交成功后
   删文件。这是本模块唯一"返回文件位置语义"的地方 —— 它不给路由自己拼路径的机会，
   仍然只交出 `storage_key`，由存储层负责校验与拼接。
3. 清理是**尽力而为**：删行失败只记 warning、不打断上传。临时资产多占一点磁盘，
   远好过让用户因为清理失败而无法上传。

## Phase 12：删行时同时写墓碑

删行成功、删文件前进程没了，那个文件就再也没人知道该删。因此 `_delete_returning`
在**同一个事务**里删行 + 写墓碑（`cleanup_tombstones`）：

- 提交成功 → 墓碑就是"待删文件"的持久线索，Worker 会接着删；
- 提交失败 → 行和墓碑一起回滚，文件仍被引用，什么都没发生；
- **提交结果未知** → 原样上抛，调用方不删文件；有墓碑则下轮删，没墓碑则行还在。

`clear_tombstones()` 只在文件**确实删掉之后**调用（`DraftService` 负责），
顺序反过来就等于"先丢线索再删文件"。
"""

from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.user_context import UserContext
from app.db.cleanup_queue import clear_tombstones as _clear_tombstones
from app.db.cleanup_queue import record_tombstones as _record_tombstones
from app.db.retention import expired_draft_ids, utcnow
from app.db.session import CommitOutcomeUnknown
from app.models.draft_image import DraftImage

logger = logging.getLogger(__name__)


class DraftImageRepository:
    __slots__ = ("_ctx", "_session")

    def __init__(self, session: Session, ctx: UserContext) -> None:
        if not isinstance(ctx, UserContext):
            raise TypeError("DraftImageRepository 必须接收 UserContext 实例")
        self._ctx = ctx
        self._session = session

    @property
    def _user_id(self) -> int:
        return self._ctx.user_id

    # ------------------------------------------------------------------
    def create(
        self,
        *,
        storage_key: str,
        content_type: str,
        byte_size: int,
        width: int,
        height: int,
        ttl_hours: int,
    ) -> DraftImage:
        """写入一条资产行并提交。

        `expires_at` 用**应用时钟**算，查询时用**数据库时钟**比较（`func.now()`）。
        两者之间只要没有大到小时级的漂移就没有影响 —— 有效期是 24 小时，
        而不是 24 秒。刻意不写触发器：多一个数据库对象就多一处部署依赖。
        """
        asset = DraftImage(
            user_id=self._user_id,
            storage_key=storage_key,
            content_type=content_type,
            byte_size=byte_size,
            width=width,
            height=height,
            expires_at=utcnow() + timedelta(hours=ttl_hours),
        )
        try:
            self._session.add(asset)
            self._session.flush()
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        self._commit()
        return asset

    def get_live(self, asset_id: int) -> DraftImage | None:
        """取当前用户**未过期**的资产；他人的 / 不存在的 / 过期的都是 `None`。"""
        stmt = select(DraftImage).where(
            DraftImage.id == asset_id,
            DraftImage.user_id == self._user_id,
            DraftImage.expires_at > func.now(),
        )
        return self._session.execute(stmt).scalar_one_or_none()

    def count_live(self) -> int:
        stmt = (
            select(func.count())
            .select_from(DraftImage)
            .where(DraftImage.user_id == self._user_id)
        )
        return int(self._session.execute(stmt).scalar_one())

    # ------------------------------------------------------------------
    def purge_expired(self) -> list[str]:
        """删掉当前用户已过期的资产行，返回需要从磁盘删除的键。

        只清**自己**的：跨用户清理属于运维任务，不该由一个普通请求顺手做掉 ——
        那会让"什么时候清理"取决于"谁碰巧上传了图片"。
        """
        stmt = (
            delete(DraftImage)
            .where(DraftImage.id.in_(expired_draft_ids(now=utcnow(), user_id=self._user_id)))
            .returning(DraftImage.storage_key)
        )
        return self._delete_returning(stmt, what="expired")

    def trim_to(self, max_live: int) -> list[str]:
        """把当前用户的资产压到 `max_live` 条以内，删最早创建的那些。"""
        overflow = self.count_live() - max_live
        if overflow <= 0:
            return []

        oldest = (
            select(DraftImage.storage_key)
            .where(DraftImage.user_id == self._user_id)
            .order_by(DraftImage.created_at.asc(), DraftImage.id.asc())
            .limit(overflow)
            .scalar_subquery()
        )
        stmt = (
            delete(DraftImage)
            .where(
                DraftImage.user_id == self._user_id,
                DraftImage.storage_key.in_(oldest),
            )
            .returning(DraftImage.storage_key)
        )
        return self._delete_returning(stmt, what="overflow")

    # ------------------------------------------------------------------
    def _delete_returning(self, stmt, *, what: str) -> list[str]:
        """执行 DELETE ... RETURNING、**同事务写墓碑**、再提交。

        清理失败**不抛**：它发生在上传主流程里，失败不该让用户上传不了图片。
        但提交结果未知（`CommitOutcomeUnknown`）必须原样上抛 —— 那一刻行可能已经
        删了、也可能没有，调用方据此决定"文件能不能删"。
        """
        try:
            keys = [str(key) for key in self._session.execute(stmt).scalars().all()]
            if keys:
                # 与上面的 DELETE 同一个事务：要么"行删了、墓碑也在"，要么两者都没有
                _record_tombstones(self._session, keys)
        except SQLAlchemyError:
            self._rollback_quietly()
            logger.warning("draft asset cleanup failed (%s); continuing", what)
            return []
        if not keys:
            return []
        self._commit()
        return keys

    def clear_cleanup_tombstones(self, keys: list[str]) -> int:
        """文件删除成功后清掉对应墓碑。返回清理条数。

        **不抛**：清墓碑失败只意味着下轮 Worker 会再检查一次那个文件（已不存在，
        删除是幂等的），不影响上传，也不影响"文件该被删"这件事。
        """
        if not keys:
            return 0
        try:
            removed = _clear_tombstones(self._session, keys)
        except SQLAlchemyError:
            self._rollback_quietly()
            logger.warning("cleanup tombstone clear failed; worker will retry")
            return 0
        try:
            self._session.commit()
        except SQLAlchemyError:
            self._rollback_quietly()
            logger.warning("cleanup tombstone clear commit failed; worker will retry")
            return 0
        return removed

    def _commit(self) -> None:
        try:
            self._session.commit()
        except SQLAlchemyError as exc:
            self._rollback_quietly()
            raise CommitOutcomeUnknown() from exc

    def _rollback_quietly(self) -> None:
        """尽力回滚；回滚自身失败不得覆盖原始异常（同 `ItemRepository`）。"""
        try:
            self._session.rollback()
        except SQLAlchemyError:
            logger.warning("draft asset repository rollback failed; original exception preserved")
