"""识别用的临时图片资产（Phase 9）。

## 为什么需要一张表，而不是"识别时现传一个文件"

识别要发图片给模型，但**识别不能创建衣物**（Phase 9 的核心约束）。于是图片必然
在"衣物还不存在"的时刻就要落盘，必须有一个自己的归属与生命周期：

- **归属**：`user_id` 外键 + 仓储只用 `UserContext` 构造 —— 拿不到别人的资产，
  连"猜 asset_id"都没有用，因为查询里带 user_id。
- **有效期**：`expires_at` 由服务端算（`DRAFT_IMAGE_TTL_HOURS`，默认 24 小时）。
  过期行既不能被识别（查询带 `expires_at > now()`），也会在下次上传时被清理。
- **清理责任**：**服务端**。每次上传先 `purge_expired()`，再按
  `DRAFT_IMAGE_MAX_LIVE` 删掉最早的几条；文件和行一起删。用户什么都不用做，
  也不存在"我忘了删，磁盘被塞满"。

## 与 `item_images` 的关系

刻意不复用那张表：`item_images` 的每一行都意味着"这件衣物有封面图"，
而草稿资产在用户点"保存"之前**不属于任何衣物**。混在一起的话，
"删衣物"会连带删掉一个还在用于识别的文件，或者反过来。
两者共用同一个存储层（同样的随机键、同样的目录），但各自管各自的行。

## 不存原文件名、不存 EXIF

与 `item_images` 同理：文件名由服务端生成，客户端给的名字一律丢弃；
图片在写入前已经过 `image_pipeline` 的重编码，EXIF（含 GPS）不会被保留。
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.models.enums import ImageContentType

if TYPE_CHECKING:
    from app.models.user import User

_CONTENT_TYPES_IN = ", ".join(f"'{value}'" for value in ImageContentType.values())

#: 与 `item_images` 同一个形态约束：32 位小写十六进制 + `.jpg`/`.png`。
#: 数据库这一层挡住"把路径写进 storage_key"的尝试。
STORAGE_KEY_PATTERN = r"^[0-9a-f]{32}\.(jpg|png)$"


class DraftImage(Base, TimestampMixin):
    __tablename__ = "draft_images"

    __table_args__ = (
        CheckConstraint(f"content_type IN ({_CONTENT_TYPES_IN})", name="content_type_valid"),
        CheckConstraint(f"storage_key ~ '{STORAGE_KEY_PATTERN}'", name="storage_key_pattern"),
        CheckConstraint("byte_size > 0", name="byte_size_positive"),
        CheckConstraint("width > 0 AND height > 0", name="dimensions_positive"),
        # "我的、还没过期的" 是最常见的检索形态（识别与清理都走它）
        Index("ix_draft_images_user_id_expires_at", "user_id", "expires_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    #: 随机文件名（**不是路径**），与 `item_images.storage_key` 同一个存储层
    storage_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    content_type: Mapped[str] = mapped_column(String(32), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)

    #: 服务端算出来的过期时间。过了这个点，识别直接 404，清理会删行删文件。
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    user: Mapped[User] = relationship()

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<DraftImage id={self.id} user_id={self.user_id}>"
