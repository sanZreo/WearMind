"""衣物图片模型（Phase 4）。

## 为什么单独一张表，而不是复用 `items.image_ref`

`items.image_ref` 是一列文本，谁都能写 —— 客户端在 `POST /items` 里传什么就是什么。
图片一旦真的开始存文件，这一列就必须变成**服务端生成**的产物：路径不能由客户端
指定，否则就是"任意文件读取"的入口。把图片的权威信息放进独立表，让 `image_ref`
退化成"指向这张图的键"，客户端改写它最多得到一个 404，拿不到别人路径上的字节。

## 规则（刻意选最简单的一档）

- **每件衣物 0 或 1 张图**：`UNIQUE (item_id)`。上传即替换（旧的先删后写），
  不需要"多图排序 / 封面选择"这类策略，也不会出现"删哪一张"的歧义。
  将来要多图，删掉这条唯一约束、加 `position` 列即可，是独立的一次迁移。
- **删衣物连带删图**：复合外键 `(user_id, item_id) → items (user_id, id)`
  `ON DELETE CASCADE`。复合键而不只是 `item_id` 单列外键，是为了让数据库
  自己保证"图片的 user_id 与它所属衣物的 user_id 一致" —— 靠应用代码记得
  加过滤，迟早会漏一处，而漏掉的那一处就是跨用户读文件。
- **`storage_key` 是随机文件名，不是路径**：形如 `3f2a...c1.jpg`，由
  `secrets.token_hex(16)` + 解码出的真实格式后缀构成。`CHECK` 用正则钉死形态，
  于是"往这一列塞 `../../etc/passwd`"在数据库层面就插不进去。
- **不存原文件名**：原文件名由客户端控制，既没有用途，又会把"用户输入"
  带进文件系统命名空间。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKeyConstraint,
    Identity,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.models.enums import ImageContentType

if TYPE_CHECKING:
    from app.models.item import Item

_CONTENT_TYPES_IN = ", ".join(f"'{value}'" for value in ImageContentType.values())

#: `secrets.token_hex(16)` = 32 个小写十六进制字符；后缀由解码结果决定，
#: 只有 `.jpg` / `.png` 两种。把这条写成 CHECK，等于"数据库拒绝可疑键"的兜底。
STORAGE_KEY_PATTERN = r"^[0-9a-f]{32}\.(jpg|png)$"


class ItemImage(Base, TimestampMixin):
    __tablename__ = "item_images"

    __table_args__ = (
        # 每件衣物最多一张图：替换走"先删旧行再插新行"，天然幂等
        UniqueConstraint("item_id"),
        CheckConstraint(f"content_type IN ({_CONTENT_TYPES_IN})", name="content_type_valid"),
        CheckConstraint(f"storage_key ~ '{STORAGE_KEY_PATTERN}'", name="storage_key_pattern"),
        CheckConstraint("byte_size > 0", name="byte_size_positive"),
        CheckConstraint("width > 0 AND height > 0", name="dimensions_positive"),
        # 复合外键：图片与衣物必须属于同一用户（数据库层保证，不靠应用记得过滤）
        ForeignKeyConstraint(
            ["user_id", "item_id"],
            ["items.user_id", "items.id"],
            ondelete="CASCADE",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)

    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    item_id: Mapped[int] = mapped_column(BigInteger, nullable=False)

    #: 随机文件名（**不是路径**）。落地位置由存储层拼，客户端永远碰不到。
    storage_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    #: 解码得出的真实类型，不是客户端声明的 MIME
    content_type: Mapped[str] = mapped_column(String(32), nullable=False)
    #: 重编码后的字节数（不是上传时的字节数）
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)

    item: Mapped[Item] = relationship(back_populates="image")

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        # 刻意不打印 storage_key：它是"能定位文件"的信息，没必要出现在日志里
        return f"<ItemImage id={self.id} item_id={self.item_id} type={self.content_type!r}>"
