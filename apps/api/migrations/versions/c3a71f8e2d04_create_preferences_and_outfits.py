"""create preference_tags, outfits and outfit_items

Revision ID: c3a71f8e2d04
Revises: 9f4c2b71ad30
Create Date: 2026-10-30 11:45:00.000000

Phase 6：显式偏好与手动穿搭记录。**纯增量**：只新建三张表，不改任何既有列，
既有 `users` / `items` / `item_images` 数据原样保留。

三处结构性决定：

1. `preference_tags` 用行存标签，而不是一个 JSON 列 —— 数量、长度、取值都能
   写成约束（JSON 做不到），且每条带自己的 `source`，将来显式与推断可以共存。
2. `outfits.worn_on` 是**穿搭日期**，与 `created_at`（系统写入时间）分开：
   补记上周三的穿搭时两者必然不同。
3. `outfit_items.item_id → items.id ON DELETE SET NULL`：删衣物后历史仍保留
   名称/类别/颜色快照，只失去"跳回衣柜"的链接。快照列不可为空，因为它们是
   历史记录的**唯一**可读来源。

回滚只删这三张表；不回填、不改既有数据。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3a71f8e2d04"
down_revision: str | Sequence[str] | None = "9f4c2b71ad30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS = "('style', 'avoid')"
_SOURCES = "('user_explicit', 'model_inferred')"
_OCCASIONS = (
    "('work', 'casual', 'date', 'party', 'sport', 'travel', 'formal', 'other')"
)
_CATEGORIES = (
    "('top', 'bottom', 'outerwear', 'dress', 'shoes', 'accessory', 'other')"
)


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "preference_tags",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("label", sa.String(length=32), nullable=False),
        sa.Column(
            "source",
            sa.String(length=24),
            server_default="user_explicit",
            nullable=False,
        ),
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
        sa.CheckConstraint(f"kind IN {_KINDS}", name=op.f("ck_preference_tags_kind_valid")),
        sa.CheckConstraint(f"source IN {_SOURCES}", name=op.f("ck_preference_tags_source_valid")),
        sa.CheckConstraint(
            "length(btrim(label)) > 0", name=op.f("ck_preference_tags_label_not_blank")
        ),
        sa.CheckConstraint("length(label) <= 32", name=op.f("ck_preference_tags_label_length")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_preference_tags_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_preference_tags")),
        sa.UniqueConstraint(
            "user_id", "kind", "label", name=op.f("uq_preference_tags_user_id_kind_label")
        ),
    )
    op.create_index(
        op.f("ix_preference_tags_user_id"), "preference_tags", ["user_id"], unique=False
    )

    op.create_table(
        "outfits",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("worn_on", sa.Date(), nullable=False),
        sa.Column("occasion", sa.String(length=16), nullable=False),
        sa.Column("note", sa.String(length=200), nullable=True),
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
        sa.CheckConstraint(f"occasion IN {_OCCASIONS}", name=op.f("ck_outfits_occasion_valid")),
        sa.CheckConstraint(
            "length(btrim(occasion)) > 0", name=op.f("ck_outfits_occasion_not_blank")
        ),
        sa.CheckConstraint("length(note) <= 200", name=op.f("ck_outfits_note_length")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_outfits_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_outfits")),
    )
    op.create_index(op.f("ix_outfits_user_id"), "outfits", ["user_id"], unique=False)
    op.create_index("ix_outfits_user_id_worn_on", "outfits", ["user_id", "worn_on"], unique=False)

    op.create_table(
        "outfit_items",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("outfit_id", sa.BigInteger(), nullable=False),
        sa.Column("item_id", sa.BigInteger(), nullable=True),
        sa.Column("item_name", sa.String(length=120), nullable=False),
        sa.Column("item_category", sa.String(length=32), nullable=False),
        sa.Column("item_color", sa.String(length=32), nullable=True),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.CheckConstraint(
            f"item_category IN {_CATEGORIES}", name=op.f("ck_outfit_items_item_category_valid")
        ),
        sa.CheckConstraint(
            "length(btrim(item_name)) > 0", name=op.f("ck_outfit_items_item_name_not_blank")
        ),
        sa.CheckConstraint("position >= 0", name=op.f("ck_outfit_items_position_non_negative")),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["items.id"],
            name=op.f("fk_outfit_items_item_id_items"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["outfit_id"],
            ["outfits.id"],
            name=op.f("fk_outfit_items_outfit_id_outfits"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_outfit_items")),
        sa.UniqueConstraint(
            "outfit_id", "position", name=op.f("uq_outfit_items_outfit_id_position")
        ),
        sa.UniqueConstraint(
            "outfit_id", "item_id", name=op.f("uq_outfit_items_outfit_id_item_id")
        ),
    )
    op.create_index(op.f("ix_outfit_items_outfit_id"), "outfit_items", ["outfit_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_outfit_items_outfit_id"), table_name="outfit_items")
    op.drop_table("outfit_items")
    op.drop_index("ix_outfits_user_id_worn_on", table_name="outfits")
    op.drop_index(op.f("ix_outfits_user_id"), table_name="outfits")
    op.drop_table("outfits")
    op.drop_index(op.f("ix_preference_tags_user_id"), table_name="preference_tags")
    op.drop_table("preference_tags")
