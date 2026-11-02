"""create draft_images

Revision ID: d81c4f0a6b27
Revises: c3a71f8e2d04
Create Date: 2026-10-30 15:55:00.000000

Phase 9：识别用的临时图片资产。**纯增量**：只新建一张表，不改任何既有列。

三条结构性决定：

1. `user_id` 外键 + `ON DELETE CASCADE`：删账号连带删临时资产行（文件由清理逻辑
   按行删；账号删除时文件会成为孤儿，这是与 `item_images` 相同的已知取舍）。
2. `expires_at` 是**服务端算出来的**列，不是"创建时间 + 应用判断"：清理与识别
   过滤都直接用它，两处必须一致，写进列里只算一次。
3. `storage_key` 的 CHECK 与 `item_images` 同源（32 位十六进制 + .jpg/.png）：
   往这一列塞路径在数据库层就插不进去。

回滚只删这张表；不影响既有数据。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d81c4f0a6b27"
down_revision: str | Sequence[str] | None = "c3a71f8e2d04"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONTENT_TYPES = "('image/jpeg', 'image/png')"
_STORAGE_KEY_PATTERN = r"^[0-9a-f]{32}\.(jpg|png)$"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "draft_images",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("storage_key", sa.String(length=64), nullable=False),
        sa.Column("content_type", sa.String(length=32), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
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
            f"content_type IN {_CONTENT_TYPES}", name=op.f("ck_draft_images_content_type_valid")
        ),
        sa.CheckConstraint(
            f"storage_key ~ '{_STORAGE_KEY_PATTERN}'",
            name=op.f("ck_draft_images_storage_key_pattern"),
        ),
        sa.CheckConstraint("byte_size > 0", name=op.f("ck_draft_images_byte_size_positive")),
        sa.CheckConstraint(
            "width > 0 AND height > 0", name=op.f("ck_draft_images_dimensions_positive")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_draft_images_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_draft_images")),
        sa.UniqueConstraint("storage_key", name=op.f("uq_draft_images_storage_key")),
    )
    op.create_index(
        "ix_draft_images_user_id_expires_at",
        "draft_images",
        ["user_id", "expires_at"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_draft_images_user_id_expires_at", table_name="draft_images")
    op.drop_table("draft_images")
