"""phase23 item attributes

Revision ID: a9c3f5e8b204
Revises: e4c9b2d7f601
Create Date: 2026-12-17 17:00:00.000000

Phase 23：衣物属性补全。**纯增量**：给 `items` 增加 6 个可空列
（季节、厚薄、材质、适用场合、品牌、尺码）并加对应 CHECK 约束；
老数据全部为 NULL（= 未填写），不需要回填。

回滚只删除这些列与约束；不恢复、不回填任何内容。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a9c3f5e8b204"
down_revision: str | Sequence[str] | None = "e4c9b2d7f601"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("items", sa.Column("season", sa.String(length=16), nullable=True))
    op.add_column("items", sa.Column("thickness", sa.String(length=16), nullable=True))
    op.add_column("items", sa.Column("material", sa.String(length=32), nullable=True))
    op.add_column("items", sa.Column("occasion", sa.String(length=16), nullable=True))
    op.add_column("items", sa.Column("brand", sa.String(length=40), nullable=True))
    op.add_column("items", sa.Column("size", sa.String(length=16), nullable=True))

    # 约束名用裸 SQL 写死（与模型命名约定一致），避免 op.create_check_constraint 再前缀一次。
    op.execute(
        "ALTER TABLE items ADD CONSTRAINT ck_items_season_valid "
        "CHECK (season IN ('spring', 'summer', 'autumn', 'winter'))"
    )
    op.execute(
        "ALTER TABLE items ADD CONSTRAINT ck_items_thickness_valid "
        "CHECK (thickness IN ('thin', 'medium', 'thick'))"
    )
    op.execute(
        "ALTER TABLE items ADD CONSTRAINT ck_items_occasion_valid "
        "CHECK (occasion IN ('work', 'casual', 'date', 'party', 'sport', 'travel', "
        "'formal', 'other'))"
    )
    op.execute(
        "ALTER TABLE items ADD CONSTRAINT ck_items_material_valid "
        "CHECK (material IS NULL OR (length(btrim(material)) > 0 AND length(material) <= 32))"
    )
    op.execute(
        "ALTER TABLE items ADD CONSTRAINT ck_items_brand_valid "
        "CHECK (brand IS NULL OR (length(btrim(brand)) > 0 AND length(brand) <= 40))"
    )
    op.execute(
        "ALTER TABLE items ADD CONSTRAINT ck_items_size_valid "
        "CHECK (size IS NULL OR (length(btrim(size)) > 0 AND length(size) <= 16))"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS ck_items_season_valid")
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS ck_items_thickness_valid")
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS ck_items_occasion_valid")
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS ck_items_material_valid")
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS ck_items_brand_valid")
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS ck_items_size_valid")
    op.drop_column("items", "size")
    op.drop_column("items", "brand")
    op.drop_column("items", "occasion")
    op.drop_column("items", "material")
    op.drop_column("items", "thickness")
    op.drop_column("items", "season")
