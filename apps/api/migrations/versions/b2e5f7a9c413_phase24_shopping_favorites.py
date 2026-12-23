"""phase24 shopping favorites

Revision ID: b2e5f7a9c413
Revises: a9c3f5e8b204
Create Date: 2026-12-17 17:20:00.000000

Phase 24：购物好物收藏。**纯增量**：只新建 `shopping_favorites` 表
（(user_id, offer_id) 联合主键，保存收藏时的商品快照），不改任何既有表/列。

回滚只删除这张表；不恢复、不回填任何内容。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b2e5f7a9c413"
down_revision: str | Sequence[str] | None = "a9c3f5e8b204"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "shopping_favorites",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("offer_id", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("color", sa.String(length=32), nullable=True),
        sa.Column("price_cents", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("platform", sa.String(length=24), nullable=False),
        sa.Column("platform_name", sa.String(length=32), nullable=False),
        sa.Column("shop", sa.String(length=64), nullable=False),
        sa.Column("url", sa.String(length=512), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "category IN ('top', 'bottom', 'outerwear', 'dress', 'shoes', 'accessory', 'other')",
            name=op.f("ck_shopping_favorites_category_valid"),
        ),
        sa.CheckConstraint(
            "price_cents >= 0", name=op.f("ck_shopping_favorites_price_non_negative")
        ),
        sa.CheckConstraint(
            "url LIKE 'https://%'", name=op.f("ck_shopping_favorites_url_https")
        ),
        sa.CheckConstraint(
            "length(btrim(title)) > 0", name=op.f("ck_shopping_favorites_title_not_blank")
        ),
        sa.CheckConstraint(
            "length(btrim(platform)) > 0",
            name=op.f("ck_shopping_favorites_platform_not_blank"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_shopping_favorites_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", "offer_id", name=op.f("pk_shopping_favorites")),
    )
    op.create_index(
        "ix_shopping_favorites_user_id_created_at",
        "shopping_favorites",
        ["user_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        "ix_shopping_favorites_user_id_created_at", table_name="shopping_favorites"
    )
    op.drop_table("shopping_favorites")
