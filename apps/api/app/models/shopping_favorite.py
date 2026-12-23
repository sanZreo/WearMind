"""购物好物收藏（Phase 24）。

## 为什么存快照，而不是只存 offer_id

购物平台的商品与价格随时会变，甚至下架。只存 id 的话，用户回来看收藏时要么
打不开、要么需要重新请求一次平台；而收藏夹是用户自己的清单，应当**独立可读**。
因此这里保存收藏那一刻的标题、价格、平台、链接快照（列表里的"比价"提示是
对照当前目录另算的，不改快照本身）。

`(user_id, offer_id)` 是联合主键：同一用户对同一商品只保留一条（重复收藏 = 更新快照），
不同用户互不影响。用户被删除时随 `ON DELETE CASCADE` 一并清除。

金额仍用整数分；链接只允许 `https://`（由 CHECK 兜底，schema 也再校验一次）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import ItemCategory

MAX_OFFER_ID_LENGTH = 64
MAX_TITLE_LENGTH = 120
MAX_COLOR_LENGTH = 32
MAX_CURRENCY_LENGTH = 8
MAX_PLATFORM_LENGTH = 24
MAX_PLATFORM_NAME_LENGTH = 32
MAX_SHOP_LENGTH = 64
MAX_URL_LENGTH = 512

_CATEGORY_IN = ", ".join(f"'{value}'" for value in ItemCategory.values())


class ShoppingFavorite(Base):
    __tablename__ = "shopping_favorites"

    __table_args__ = (
        CheckConstraint(f"category IN ({_CATEGORY_IN})", name="category_valid"),
        CheckConstraint("price_cents >= 0", name="price_non_negative"),
        CheckConstraint("url LIKE 'https://%'", name="url_https"),
        CheckConstraint("length(btrim(title)) > 0", name="title_not_blank"),
        CheckConstraint("length(btrim(platform)) > 0", name="platform_not_blank"),
        # 收藏列表按时间倒序；"我的收藏"永远只查当前用户
        Index("ix_shopping_favorites_user_id_created_at", "user_id", "created_at"),
    )

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    offer_id: Mapped[str] = mapped_column(String(MAX_OFFER_ID_LENGTH), primary_key=True)

    title: Mapped[str] = mapped_column(String(MAX_TITLE_LENGTH), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    color: Mapped[str | None] = mapped_column(String(MAX_COLOR_LENGTH), nullable=True)
    price_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(MAX_CURRENCY_LENGTH), nullable=False)
    platform: Mapped[str] = mapped_column(String(MAX_PLATFORM_LENGTH), nullable=False)
    platform_name: Mapped[str] = mapped_column(String(MAX_PLATFORM_NAME_LENGTH), nullable=False)
    shop: Mapped[str] = mapped_column(String(MAX_SHOP_LENGTH), nullable=False)
    url: Mapped[str] = mapped_column(String(MAX_URL_LENGTH), nullable=False)

    #: 首次收藏时间。快照更新不重置它 —— "什么时候收的"比"什么时候改过"更有意义。
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<ShoppingFavorite user_id={self.user_id} offer_id={self.offer_id!r} "
            f"price_cents={self.price_cents}>"
        )


__all__ = ["ShoppingFavorite"]
