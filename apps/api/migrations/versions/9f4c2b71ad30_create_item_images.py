"""create item_images

Revision ID: 9f4c2b71ad30
Revises: af37d9912ee1
Create Date: 2026-10-30 10:20:00.000000

Phase 4：衣物图片元数据表。**增量迁移**：只新建一张表，不改任何既有列，
因此 `items.image_ref` 里的历史值原样保留（它从"客户端随便填的字符串"
变成"服务端写入的存储键"，是语义变化，不是结构变化）。

设计依据 `docs/planning/WearMind-Project-Roadmap.md` 的 Phase 4 与
`app/models/item_image.py` 的 docstring。三处要点：

- `UNIQUE (item_id)`：每件衣物最多一张图。替换＝同事务内"删旧行 + 插新行"。
- 复合外键 `(user_id, item_id) → items (user_id, id)`：让数据库保证
  图片与衣物属于**同一用户**。`items` 上的 `UNIQUE (user_id, id)` 正是为此预留。
- `ck_item_images_storage_key_pattern`：键只能是 32 位小写十六进制 + `.jpg`/`.png`。
  应用层已经生成不了别的东西，这条约束防的是"绕过应用的直接写入"——
  例如有人手工 UPDATE 一列 `../../etc/passwd`，数据库当场拒绝。

**无数据迁移**：表从空开始，不回填。既有衣物的 `image_ref` 保持原值；
其中历史值（若有）不对应任何文件，读图会得到 404 —— 这是有意为之：
不猜测、不伪造文件。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9f4c2b71ad30"
down_revision: str | Sequence[str] | None = "af37d9912ee1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STORAGE_KEY_PATTERN = r"^[0-9a-f]{32}\.(jpg|png)$"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "item_images",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("item_id", sa.BigInteger(), nullable=False),
        sa.Column("storage_key", sa.String(length=64), nullable=False),
        sa.Column("content_type", sa.String(length=32), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "content_type IN ('image/jpeg', 'image/png')",
            name=op.f("ck_item_images_content_type_valid"),
        ),
        sa.CheckConstraint(
            f"storage_key ~ '{_STORAGE_KEY_PATTERN}'",
            name=op.f("ck_item_images_storage_key_pattern"),
        ),
        sa.CheckConstraint("byte_size > 0", name=op.f("ck_item_images_byte_size_positive")),
        sa.CheckConstraint(
            "width > 0 AND height > 0", name=op.f("ck_item_images_dimensions_positive")
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "item_id"],
            ["items.user_id", "items.id"],
            name=op.f("fk_item_images_user_id_items"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_item_images")),
        sa.UniqueConstraint("item_id", name=op.f("uq_item_images_item_id")),
        sa.UniqueConstraint("storage_key", name=op.f("uq_item_images_storage_key")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("item_images")
