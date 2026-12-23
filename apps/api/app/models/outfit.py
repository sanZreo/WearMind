"""手动穿搭记录与衣物快照（Phase 6）。

## 两张表而不是一张

`outfits` 是"一次穿搭"，`outfit_items` 是这一次里的每件衣物。拆开的原因：
一次穿搭本来就包含多件，塞成数组会让"删除其中一件的引用"变成改写数组。

## 快照是这次设计的核心

`outfit_items` 复制了衣物当时的 `name / category / color`，而不是每次读取去
JOIN `items`：

- 衣物被删、改名、改色之后，历史记录仍然能**解释当时穿的是什么**；
- 读取历史时**根本不访问 `items` 表**，因此不存在"借历史记录里的 item_id
  去读别人衣物"的路径 —— 隔离不靠过滤条件，靠"没有那次 JOIN"；
- `item_id` 只作为"还能不能跳回衣柜"的线索保留，衣物删除后由数据库置 NULL。

`item_id` 是单列外键（不是 `(user_id, item_id)` 复合外键）：复合外键要配合
`ON DELETE SET NULL (item_id)` 才能只置空一列，那需要 PostgreSQL 15+ 的列子集
语法且 Alembic 不直接支持。归属校验放在写入路径（必须命中当前用户的衣物），
读取路径不查询 `items`，因此单列外键不构成越权面。

## 本轮不做什么

不记录"推荐 id"、不记录"接受/拒绝"、不计算接受率 —— 这些的前提是已有推荐
（Phase 8）。现在的表结构里没有这些列，也不会有"看起来像反馈"的假数据。
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    ForeignKey,
    Identity,
    Index,
    SmallInteger,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.models.enums import ItemCategory, OutfitOccasion

#: 一次穿搭最多/最少几件。上限防"把整个衣柜塞进一条记录"。
MAX_ITEMS_PER_OUTFIT = 10
MIN_ITEMS_PER_OUTFIT = 1

#: 备注长度上限（列宽同值，应用层先截断判定再入库）
MAX_NOTE_LENGTH = 200

#: 穿搭日期下界。2000-01-01 之后足够覆盖任何真实使用，同时挡住"公元 1 年"这类脏输入。
MIN_WORN_ON = date(2000, 1, 1)

_OCCASIONS_IN = ", ".join(f"'{value}'" for value in OutfitOccasion.values())
_CATEGORIES_IN = ", ".join(f"'{value}'" for value in ItemCategory.values())


class Outfit(Base, TimestampMixin):
    __tablename__ = "outfits"

    __table_args__ = (
        CheckConstraint(f"occasion IN ({_OCCASIONS_IN})", name="occasion_valid"),
        CheckConstraint("length(btrim(occasion)) > 0", name="occasion_not_blank"),
        CheckConstraint("length(note) <= 200", name="note_length"),
        CheckConstraint("source IN ('wardrobe', 'inspiration')", name="source_valid"),
        # 列表按"穿搭日期倒序、同日按创建顺序"翻页，索引顺序与之匹配
        Index("ix_outfits_user_id_worn_on", "user_id", "worn_on"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    #: **穿搭日期**（用户填的那天），不是创建时间。两者刻意分开：
    #: 补记上周三的穿搭时，`worn_on` 是上周三，`created_at` 是今天。
    worn_on: Mapped[date] = mapped_column(Date, nullable=False)
    occasion: Mapped[str] = mapped_column(String(16), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, server_default="wardrobe")
    note: Mapped[str | None] = mapped_column(String(MAX_NOTE_LENGTH), nullable=True)

    items: Mapped[list[OutfitItem]] = relationship(
        back_populates="outfit",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="OutfitItem.position",
        lazy="selectin",
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<Outfit id={self.id} user_id={self.user_id} worn_on={self.worn_on}>"


class OutfitItem(Base):
    """一条快照。**不**继承 `TimestampMixin`：快照落库后不再修改，`updated_at` 无意义。"""

    __tablename__ = "outfit_items"

    __table_args__ = (
        # 同一次穿搭里位置唯一
        UniqueConstraint("outfit_id", "position"),
        # 同一件衣物不能在一条记录里出现两次。`item_id` 为 NULL 的行（衣物已删）
        # 不受影响 —— PostgreSQL 的唯一约束把 NULL 视为互不相等。
        UniqueConstraint("outfit_id", "item_id"),
        CheckConstraint(f"item_category IN ({_CATEGORIES_IN})", name="item_category_valid"),
        CheckConstraint("length(btrim(item_name)) > 0", name="item_name_not_blank"),
        CheckConstraint("position >= 0", name="position_non_negative"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)

    outfit_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("outfits.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    #: 衣物被删除后置 NULL（数据库负责），快照字段保留。
    item_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("items.id", ondelete="SET NULL"),
        nullable=True,
    )

    # --- 快照（写入时复制，之后与 items 无关）---
    item_name: Mapped[str] = mapped_column(String(120), nullable=False)
    item_category: Mapped[str] = mapped_column(String(32), nullable=False)
    item_color: Mapped[str | None] = mapped_column(String(32), nullable=True)

    #: 用户选择顺序，从 0 开始。列表展示按它排，避免"每次刷新顺序都不一样"。
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    outfit: Mapped[Outfit] = relationship(back_populates="items")

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<OutfitItem outfit_id={self.outfit_id} name={self.item_name!r}>"
