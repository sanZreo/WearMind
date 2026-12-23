"""穿搭记录仓储（Phase 6）。

两条硬约束：

1. **写入时校验归属**：`item_ids` 必须全部命中"当前用户的衣物"，命中数量不符
   就整体拒绝（路由给 404，与"衣物不存在"同形）。不区分"不存在"与"不是你的"。
2. **读取时不碰 `items`**：列表与详情只查 `outfits` / `outfit_items`，
   展示用的是快照列。因此即使 `item_id` 因某种原因指向别人的衣物，
   这里也没有任何路径能读到那件衣物的内容。

删除衣物由数据库的 `ON DELETE SET NULL` 处理，本仓储不需要（也不应该）
在删除衣物时同步改快照 —— 那是 `ItemRepository` 的事务，跨仓储写会破坏"一次操作
一个工作单元"的边界。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.user_context import UserContext
from app.db.session import CommitOutcomeUnknown
from app.models.item import Item
from app.models.outfit import Outfit, OutfitItem


class OutfitRepository:
    __slots__ = ("_ctx", "_session")

    def __init__(self, session: Session, ctx: UserContext) -> None:
        if not isinstance(ctx, UserContext):
            raise TypeError("OutfitRepository 必须接收 UserContext 实例")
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
        worn_on: date,
        occasion: str,
        note: str | None,
        item_ids: Sequence[int],
    ) -> Outfit | None:
        """建一条穿搭记录；有衣物不属于当前用户时返回 `None`（不写入任何行）。

        快照在这里一次性复制：之后衣物改名/改色/删除都不影响这条记录。
        """
        wanted = list(dict.fromkeys(item_ids))  # 去重且保留选择顺序
        stmt = select(Item).where(Item.user_id == self._user_id, Item.id.in_(wanted))
        found = {item.id: item for item in self._session.execute(stmt).scalars().all()}
        if len(found) != len(wanted):
            # 有一件不属于我（或不存在）：整条记录都不写。部分写入会让用户以为
            # "保存成功"，实际少了一件 —— 那比直接报错更难发现。
            return None

        outfit = Outfit(
            user_id=self._user_id,
            worn_on=worn_on,
            occasion=occasion,
            note=note,
        )
        for position, item_id in enumerate(wanted):
            item = found[item_id]
            outfit.items.append(
                OutfitItem(
                    item_id=item.id,
                    item_name=item.name,
                    item_category=item.category,
                    item_color=item.color,
                    position=position,
                )
            )

        try:
            self._session.add(outfit)
            self._session.flush()
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        self._commit()
        return outfit

    def delete(self, outfit_id: int) -> bool:
        """删除自己的一条记录。他人的/不存在的返回 `False`（调用方统一 404）。"""
        try:
            result = self._session.execute(
                delete(Outfit).where(Outfit.user_id == self._user_id, Outfit.id == outfit_id)
            )
            deleted = int(result.rowcount or 0) > 0
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        if deleted:
            self._commit()
        return deleted

    def create_inspiration(
        self, *, worn_on: date, occasion: str, note: str | None, items: Sequence[tuple[str, str]]
    ) -> Outfit:
        outfit = Outfit(user_id=self._user_id, worn_on=worn_on, occasion=occasion,
                        note=note, source="inspiration")
        for position, (name, category) in enumerate(items):
            outfit.items.append(OutfitItem(item_id=None, item_name=name, item_category=category,
                                           item_color=None, position=position))
        try:
            self._session.add(outfit)
            self._session.flush()
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        self._commit()
        return outfit

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_outfits(self, *, limit: int = 20, offset: int = 0) -> list[Outfit]:
        """按穿搭日期倒序，同日按 id 倒序（与索引顺序一致，翻页稳定）。"""
        stmt = (
            select(Outfit)
            .where(Outfit.user_id == self._user_id)
            .order_by(Outfit.worn_on.desc(), Outfit.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(self._session.execute(stmt).scalars().all())

    def count_outfits(self) -> int:
        stmt = select(func.count()).select_from(Outfit).where(Outfit.user_id == self._user_id)
        return int(self._session.execute(stmt).scalar_one())

    def get_outfit(self, outfit_id: int) -> Outfit | None:
        stmt = select(Outfit).where(Outfit.user_id == self._user_id, Outfit.id == outfit_id)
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
