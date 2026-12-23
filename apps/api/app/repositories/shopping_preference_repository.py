"""购物偏好仓储（Phase 21）。

与其他仓储同一条边界：构造时绑定 `UserContext`，没有任何接收 `user_id` 的公开
方法；主键就是 `user_id`，查询/写入都只能落在当前用户那一行。

写入是**整体替换**（PUT 语义）：提交 `null` 就清空对应筛选，"没有这条记录"与"所有
字段都为 null"对外表现一致。读取永不创建空行，写入才 upsert。
"""

from __future__ import annotations

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.user_context import UserContext
from app.db.session import CommitOutcomeUnknown
from app.models.shopping_preference import ShoppingPreference


class ShoppingPreferenceRepository:
    __slots__ = ("_ctx", "_session")

    def __init__(self, session: Session, ctx: UserContext) -> None:
        if not isinstance(ctx, UserContext):
            raise TypeError("ShoppingPreferenceRepository 必须接收 UserContext 实例")
        self._ctx = ctx
        self._session = session

    @property
    def ctx(self) -> UserContext:
        return self._ctx

    @property
    def _user_id(self) -> int:
        return self._ctx.user_id

    def get(self) -> ShoppingPreference | None:
        """当前用户的购物偏好；从未保存过时返回 `None`。"""
        return self._session.get(ShoppingPreference, self._user_id)

    def save(
        self,
        *,
        min_price_cents: int | None,
        max_price_cents: int | None,
        style: str | None,
        platform: str | None,
    ) -> ShoppingPreference:
        """整体替换当前用户的购物偏好并提交，返回落库后的行。"""
        try:
            row = self._session.get(ShoppingPreference, self._user_id)
            if row is None:
                row = ShoppingPreference(user_id=self._user_id)
                self._session.add(row)
            row.min_price_cents = min_price_cents
            row.max_price_cents = max_price_cents
            row.style = style
            row.platform = platform
            self._session.flush()
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        self._commit()
        return row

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
