"""Record whether an outfit is an inspiration snapshot.

Revision ID: da2b37f95c04
Revises: c19e5a7b4d21
"""
import sqlalchemy as sa
from alembic import op

revision = "da2b37f95c04"
down_revision = "c19e5a7b4d21"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("outfits", sa.Column("source", sa.String(16), nullable=False, server_default="wardrobe"))
    op.create_check_constraint(op.f("ck_outfits_source_valid"), "outfits", "source IN ('wardrobe', 'inspiration')")


def downgrade() -> None:
    op.drop_constraint(op.f("ck_outfits_source_valid"), "outfits", type_="check")
    op.drop_column("outfits", "source")
