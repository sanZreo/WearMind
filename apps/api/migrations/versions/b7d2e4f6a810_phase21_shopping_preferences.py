"""phase21 shopping preferences

Revision ID: b7d2e4f6a810
Revises: f4a9c2e71b63
Create Date: 2026-12-16 17:30:00.000000

Phase 21：购物平台好物推荐。**纯增量**：只新建一张 `shopping_preferences` 表，
不改任何既有表/列，既有数据原样保留。

设计要点：
1. `user_id` 同时是主键与外键（CASCADE）：每个用户最多一行默认购物筛选；
2. 金额用整数分，`min_price <= max_price` 与非负由 CHECK 兜底；
3. `style` / `platform` 存 Provider 元信息里的 id，取值合法性由应用层对照当前
   Provider 校验（不写死 CHECK，接入新风格/平台时无需迁移）。

回滚只删这一张表；不恢复、不回填任何内容。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7d2e4f6a810"
down_revision: str | Sequence[str] | None = "f4a9c2e71b63"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "shopping_preferences",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("min_price_cents", sa.Integer(), nullable=True),
        sa.Column("max_price_cents", sa.Integer(), nullable=True),
        sa.Column("style", sa.String(length=32), nullable=True),
        sa.Column("platform", sa.String(length=24), nullable=True),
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
            "min_price_cents IS NULL OR min_price_cents >= 0",
            name=op.f("ck_shopping_preferences_min_price_non_negative"),
        ),
        sa.CheckConstraint(
            "max_price_cents IS NULL OR max_price_cents >= 0",
            name=op.f("ck_shopping_preferences_max_price_non_negative"),
        ),
        sa.CheckConstraint(
            "min_price_cents IS NULL OR max_price_cents IS NULL "
            "OR min_price_cents <= max_price_cents",
            name=op.f("ck_shopping_preferences_price_range_valid"),
        ),
        sa.CheckConstraint(
            "style IS NULL OR (length(btrim(style)) > 0 AND length(style) <= 32)",
            name=op.f("ck_shopping_preferences_style_length"),
        ),
        sa.CheckConstraint(
            "platform IS NULL OR (length(btrim(platform)) > 0 AND length(platform) <= 24)",
            name=op.f("ck_shopping_preferences_platform_length"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_shopping_preferences_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_shopping_preferences")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("shopping_preferences")
