"""购物好物收藏仓储（Phase 24）。

与其他仓储同一条边界：构造时绑定 `UserContext`，没有任何接收 `user_id` 的公开
方法；查询/写入都只能落在当前用户。删除他人或不存在的 `offer_id` 命中 0 行，
对外行为与"没收藏过"一致（不泄露存在性）。
"""

from __future__ import annotations

from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.user_context import UserContext
from app.db.session import CommitOutcomeUnknown
from app.models.shopping_favorite import ShoppingFavorite

#: 每个用户最多收藏多少件。收藏夹是"回头再看"的清单，不是无限书签仓库；
#: 上限同时让列表与比价查询的规模可控。
MAX_FAVORITES = 100


class ShoppingFavoriteRepository:
    __slots__ = ("_ctx", "_session")

    def __init__(self, session: Session, ctx: UserContext) -> None:
        if not isinstance(ctx, UserContext):
            raise TypeError("ShoppingFavoriteRepository 必须接收 UserContext 实例")
        self._ctx = ctx
        self._session = session

    @property
    def ctx(self) -> UserContext:
        return self._ctx

    @property
    def _user_id(self) -> int:
        return self._ctx.user_id

    def list_all(self) -> list[ShoppingFavorite]:
        """当前用户的全部收藏，最近收藏在前（时间相同按 offer_id 稳定排序）。"""
        stmt = (
            select(ShoppingFavorite)
            .where(ShoppingFavorite.user_id == self._user_id)
            .order_by(ShoppingFavorite.created_at.desc(), ShoppingFavorite.offer_id.asc())
        )
        return list(self._session.execute(stmt).scalars().all())

    def count(self) -> int:
        stmt = (
            select(func.count())
            .select_from(ShoppingFavorite)
            .where(ShoppingFavorite.user_id == self._user_id)
        )
        return int(self._session.execute(stmt).scalar_one())

    def get(self, offer_id: str) -> ShoppingFavorite | None:
        return self._session.get(ShoppingFavorite, (self._user_id, offer_id))

    def save(
        self,
        *,
        offer_id: str,
        title: str,
        category: str,
        color: str | None,
        price_cents: int,
        currency: str,
        platform: str,
        platform_name: str,
        shop: str,
        url: str,
    ) -> ShoppingFavorite:
        """按 (user_id, offer_id) 幂等保存快照并提交；已存在则更新快照。"""
        try:
            row = self.get(offer_id)
            if row is None:
                row = ShoppingFavorite(user_id=self._user_id, offer_id=offer_id)
                self._session.add(row)
            row.title = title
            row.category = category
            row.color = color
            row.price_cents = price_cents
            row.currency = currency
            row.platform = platform
            row.platform_name = platform_name
            row.shop = shop
            row.url = url
            self._session.flush()
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        self._commit()
        return row

    def delete(self, offer_id: str) -> bool:
        """删除当前用户的一条收藏；返回是否真的删掉了一行。"""
        try:
            result = self._session.execute(
                delete(ShoppingFavorite).where(
                    ShoppingFavorite.user_id == self._user_id,
                    ShoppingFavorite.offer_id == offer_id,
                )
            )
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        self._commit()
        return result.rowcount > 0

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
