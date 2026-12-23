"""衣物仓储层（ItemRepository）。

设计原则：**隔离由构造决定，不由每个方法自觉决定。**

`ItemRepository` 构造时必须传入 `UserContext`，并且：
- 不提供任何接收 `user_id` 参数的公开方法；
- 不暴露 `session` 供调用方自行拼 SQL；
- 所有 SELECT / UPDATE / DELETE 的 WHERE 都同时包含 `user_id = ctx.user_id`。

于是"忘了加过滤条件"这种事故在类型层面就很难发生 —— 因为根本没有可以传
别人 user_id 的入参。

关于"不要先查出别人的记录再判断"：本实现里越权与不存在在 SQL 层就合并了，
UPDATE/DELETE 的 WHERE 直接带 user_id，命中 0 行即视为不存在，
不存在"先取出来再决定是否允许"的时间窗，也就没有据此泄露资源存在性的可能。

事务语义（实测得出，勿随手改）：
- 写方法内部 `commit()`，把一次操作作为一个工作单元提交；
- 该 Session 若由调用方加入外层事务，`commit()` 只释放 SAVEPOINT，外层事务仍在；
- 但 `rollback()` 会**连带撤掉外层事务**，因此只在真正的数据库异常时才回滚 ——
  "更新命中 0 行"这种正常分支不调用 rollback。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.user_context import UserContext
from app.db.session import CommitOutcomeUnknown
from app.models.item import Item
from app.models.item_image import ItemImage

logger = logging.getLogger(__name__)

# 区分「调用方没传这个字段」与「调用方明确传了 None（要清空）」
_UNSET: Any = object()


class ItemRepository:
    """以 `UserContext` 为数据访问边界的衣物仓储。"""

    __slots__ = ("_ctx", "_session")

    def __init__(self, session: Session, ctx: UserContext) -> None:
        if not isinstance(ctx, UserContext):
            # 传 None 或随意传个 user_id 都会被挡在这里，避免"以为隔离了其实没隔离"
            raise TypeError("ItemRepository 必须接收 UserContext 实例")
        self._ctx = ctx
        self._session = session

    # -- 只读属性：便于日志与测试断言，但不能借此改写身份（UserContext 本身不可变）--
    @property
    def ctx(self) -> UserContext:
        return self._ctx

    @property
    def _user_id(self) -> int:
        return self._ctx.user_id

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_items(self, *, limit: int = 50, offset: int = 0) -> list[Item]:
        """列出当前用户的衣物，最近创建的在前。

        排序 `created_at DESC, id DESC`：`created_at` 可能同秒，
        补 `id DESC` 保证分页顺序稳定（否则翻页会重复/漏项）。
        """
        stmt = (
            select(Item)
            .where(Item.user_id == self._user_id)
            .order_by(Item.created_at.desc(), Item.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(self._session.execute(stmt).scalars().all())

    def count_items(self) -> int:
        """当前用户衣物总数（用于分页）。"""
        stmt = select(func.count()).select_from(Item).where(Item.user_id == self._user_id)
        return int(self._session.execute(stmt).scalar_one())

    def get_item(self, item_id: int) -> Item | None:
        """按 id 取当前用户的衣物；他人的或不存在的都返回 None（调用方统一 404）。"""
        stmt = select(Item).where(Item.user_id == self._user_id, Item.id == item_id)
        return self._session.execute(stmt).scalar_one_or_none()

    def list_items_with_image(self, *, limit: int) -> list[tuple[Item, bool]]:
        """列出当前用户的衣物，并标明"有没有图"（Phase 8 推荐用）。

        一次 `LEFT JOIN` 拿完，避免"每件衣物再查一次子表"的 N+1。
        `ImageContentType` 无关紧要 —— 这里只需要一个布尔。

        ON 条件里同时限定 `item_images.user_id`：`item_id` 本身是唯一键，
        单独 JOIN 也不会串到别人身上，但把归属写进条件后，"即使数据库里有一条
        归属异常的图片行，也不会被算作我的图"。
        """
        stmt = (
            select(Item, ItemImage.id.is_not(None))
            .outerjoin(
                ItemImage,
                (ItemImage.item_id == Item.id) & (ItemImage.user_id == self._user_id),
            )
            .where(Item.user_id == self._user_id)
            .order_by(Item.created_at.desc(), Item.id.desc())
            .limit(limit)
        )
        return [(row[0], bool(row[1])) for row in self._session.execute(stmt).all()]

    def lock_item(self, item_id: int) -> Item | None:
        """按归属锁定父衣物行（`SELECT ... FOR UPDATE`）。**图片变更的唯一入口**。

        ## 为什么图片的每个写操作都要先过这里

        - **并发"首次上传"**：不加锁时两个事务都读到"还没有图片"，然后一起插入；
          后到的那个撞 `UNIQUE (item_id)` —— 对外是 500，而不是"后一次替换前一次"。
        - **替换 vs 删图/删衣物**：两个事务各自读到不同的旧键，谁的文件被删掉
          取决于提交时序，可能删掉**刚刚被写入数据库引用**的那个文件。

        锁在事务提交或回滚时释放，因此"读旧键 → 写新行"必须在同一事务里完成；
        本模块的写方法正是这样组织的（先 `lock_item`，最后 `_commit`）。
        """
        stmt = (
            select(Item).where(Item.user_id == self._user_id, Item.id == item_id).with_for_update()
        )
        return self._session.execute(stmt).scalar_one_or_none()

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def create_item(
        self,
        *,
        name: str,
        category: str,
        color: str | None = None,
        image_ref: str | None = None,
        season: str | None = None,
        thickness: str | None = None,
        material: str | None = None,
        occasion: str | None = None,
        brand: str | None = None,
        size: str | None = None,
    ) -> Item:
        """创建衣物。归属固定取 `ctx.user_id`，**没有** user_id 入参。"""
        item = Item(
            user_id=self._user_id,
            name=name,
            category=category,
            color=color,
            image_ref=image_ref,
            season=season,
            thickness=thickness,
            material=material,
            occasion=occasion,
            brand=brand,
            size=size,
        )
        try:
            self._session.add(item)
            self._session.commit()
        except SQLAlchemyError:
            self._session.rollback()
            raise
        return item

    def update_item(
        self,
        item_id: int,
        *,
        name: Any = _UNSET,
        category: Any = _UNSET,
        color: Any = _UNSET,
        image_ref: Any = _UNSET,
        season: Any = _UNSET,
        thickness: Any = _UNSET,
        material: Any = _UNSET,
        occasion: Any = _UNSET,
        brand: Any = _UNSET,
        size: Any = _UNSET,
    ) -> Item | None:
        """更新当前用户指定衣物。不存在或不属于当前用户都返回 None。

        用 `_UNSET` 而非 `None` 表示"未提供"，否则无法区分
        「不修改颜色」与「把颜色清空」。
        """
        values: dict[str, Any] = {}
        if name is not _UNSET:
            values["name"] = name
        if category is not _UNSET:
            values["category"] = category
        if color is not _UNSET:
            values["color"] = color
        if image_ref is not _UNSET:
            values["image_ref"] = image_ref
        if season is not _UNSET:
            values["season"] = season
        if thickness is not _UNSET:
            values["thickness"] = thickness
        if material is not _UNSET:
            values["material"] = material
        if occasion is not _UNSET:
            values["occasion"] = occasion
        if brand is not _UNSET:
            values["brand"] = brand
        if size is not _UNSET:
            values["size"] = size

        if not values:
            # 空 patch：不写库，直接回读当前状态
            return self.get_item(item_id)

        stmt = (
            update(Item).where(Item.user_id == self._user_id, Item.id == item_id).values(**values)
        )
        try:
            result = self._session.execute(stmt)
            if result.rowcount == 0:
                # 没有匹配行。**刻意不调用 rollback()**：
                # 本方法没有写入任何东西，无需回滚；而 Session 若加入了调用方的
                # 外层事务，rollback() 会连带把外层事务一起撤掉（已实测），
                # 对调用方是意外破坏。仅在真正的数据库异常时才回滚。
                return None
            self._session.commit()
        except SQLAlchemyError:
            self._session.rollback()
            raise

        # commit 后重新读取，确保返回的是数据库真实状态（含 updated_at）
        return self.get_item(item_id)

    def delete_item(self, item_id: int) -> bool:
        """删除当前用户指定衣物。返回是否真的删掉了一行。

        DELETE 的 WHERE 同样带 user_id，因此删除他人衣物时命中 0 行，
        不会误删，也不会泄露"那条记录是否存在"。
        """
        deleted, _image_key = self.delete_item_with_image(item_id)
        return deleted

    def delete_item_with_image(self, item_id: int) -> tuple[bool, str | None]:
        """锁定父行后删除衣物（子表由 `ON DELETE CASCADE` 连带），返回被删图片的键。

        ## 为什么不能用一条 `DELETE ... WHERE`

        裸 DELETE 不会锁"父行"—— 它直接删行，和并发的 `replace_image` 之间没有
        任何共同的可等待点。结果是：替换事务可能已经把旧键读进内存，删除事务随后
        提交，替换方的 `UPDATE item.image_ref` / INSERT 撞上外键或 0 行，
        而调用方仍按"删除成功"去删文件。

        先 `SELECT ... FOR UPDATE` 就与图片的其它写操作共享同一把行锁，
        三者的时序变成全序。

        返回的键是**锁定之后**读到的那个，因此删除方清理的一定是"当时数据库
        真正引用着"的文件，不会是替换方刚写进去的新文件。
        """
        item = self.lock_item(item_id)
        if item is None:
            return (False, None)

        image = self.get_image(item_id)
        image_key = image.storage_key if image is not None else None

        try:
            self._session.delete(item)
            # flush 把"删除阶段"的失败留在确定未提交的阶段（只有这种失败才允许
            # 调用方按"什么都没发生"处理）；commit 阶段的失败是另一回事，见 `_commit`
            self._session.flush()
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        self._commit()
        return (True, image_key)

    # ------------------------------------------------------------------
    # 图片（Phase 4）
    # ------------------------------------------------------------------
    def get_image(self, item_id: int) -> ItemImage | None:
        """取当前用户某件衣物的图片行；他人的/不存在的都返回 None。"""
        stmt = select(ItemImage).where(
            ItemImage.user_id == self._user_id, ItemImage.item_id == item_id
        )
        return self._session.execute(stmt).scalar_one_or_none()

    def replace_image(
        self,
        item_id: int,
        *,
        storage_key: str,
        content_type: str,
        byte_size: int,
        width: int,
        height: int,
    ) -> tuple[ItemImage, str | None] | None:
        """写入图片行（若已有则替换），返回 `(新行, 被替换掉的旧存储键)`。

        衣物不存在或不属于当前用户 → `None`（调用方统一 404，且**不会**先写文件）。

        ## 为什么先 `lock_item` 再插

        子表有复合外键 `(user_id, item_id) → items (user_id, id)`。若直接插一条
        `user_id = 我`、`item_id = 别人的衣物`，数据库会以 `IntegrityError` 拒绝 ——
        技术上安全，但对外会变成 500。先查一次把"不属于我"翻译成 404，
        响应码才是对的。

        而 `FOR UPDATE` 解决的是另一件事：**并发的首次上传**。没有锁时两个事务
        都读不到旧行，然后一起插入，后者撞 `UNIQUE (item_id)`。

        ## 旧行先删后插、同一个事务

        `UNIQUE (item_id)` 决定了"插新行"之前必须让旧行消失。删除与插入放在同一个
        工作单元里，因此不会出现"旧的没了、新的没成"的中间态；真失败就整体回滚，
        库里仍是旧图 —— 此时**文件**由调用方按失败阶段分别处理：
        提交前失败可以删新文件，提交结果未知时必须留着（见 `CommitOutcomeUnknown`）。
        """
        item = self.lock_item(item_id)
        if item is None:
            return None

        old = self.get_image(item_id)
        old_key = old.storage_key if old is not None else None

        image = ItemImage(
            user_id=self._user_id,
            item_id=item_id,
            storage_key=storage_key,
            content_type=content_type,
            byte_size=byte_size,
            width=width,
            height=height,
        )
        try:
            if old is not None:
                self._session.delete(old)
                # 单独 flush：同一个 flush 里 SQLAlchemy 先处理 INSERT 再处理 DELETE，
                # 那会撞 `UNIQUE (item_id)`。分两次才真的等价于"先删后插"。
                self._session.flush()
            self._session.add(image)
            item.image_ref = storage_key
            self._session.flush()
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        self._commit()
        return image, old_key

    def remove_image(self, item_id: int) -> tuple[bool, str | None] | None:
        """删掉图片行，返回 `(是否真的删了, 被删掉的存储键)`。

        衣物不存在 → `None`；衣物存在但没有图片 → `(False, None)`（调用方给 404
        `item_image_not_found`）。文件删除由调用方在提交成功后进行。
        """
        item = self.lock_item(item_id)
        if item is None:
            return None

        image = self.get_image(item_id)
        if image is None:
            return (False, None)

        key = image.storage_key
        try:
            self._session.delete(image)
            item.image_ref = None
            self._session.flush()
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        self._commit()
        return (True, key)

    # ------------------------------------------------------------------
    # 事务辅助
    # ------------------------------------------------------------------
    def _commit(self) -> None:
        """提交。**提交阶段的失败翻译成 `CommitOutcomeUnknown`**。

        这是本模块唯一允许调用 `commit()` 的地方（`_commit` 之外不得再写
        `self._session.commit()`），因为"提交失败意味着什么"必须只有一种解释：
        COMMIT 可能已生效、也可能没有，调用方**不得**据此清理已写入的副作用。
        """
        try:
            self._session.commit()
        except SQLAlchemyError as exc:
            self._rollback_quietly()
            raise CommitOutcomeUnknown() from exc

    def _rollback_quietly(self) -> None:
        """尽力回滚；回滚自身失败**不得覆盖**原始异常。

        只记固定文本、不记 `exc_info`：异常消息里可能出现 DSN 与会话令牌，
        而脱敏过滤器覆盖不到异常堆栈（Phase 3 的 `_safe_rollback` 同理）。
        """
        try:
            self._session.rollback()
        except SQLAlchemyError:
            logger.warning("item repository rollback failed; original exception preserved")
