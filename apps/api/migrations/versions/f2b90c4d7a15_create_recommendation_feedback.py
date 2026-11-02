"""create recommendation receipts and feedback

Revision ID: f2b90c4d7a15
Revises: d81c4f0a6b27
Create Date: 2026-10-30 17:30:00.000000

Phase 11：推荐凭据 + 推荐反馈。**纯增量**：只新建两张表，不改任何既有列，
既有数据原样保留。

三条结构性决定：

1. `recommendation_receipts.id` 是**主键**而不是自增 id：它由服务端生成
   （32 位十六进制随机串），客户端拿它当"我对这套候选打过分的凭据"。
   用自增 id 会让"猜一个别人的凭据"变得可行 —— 虽然查询里还有 user_id，
   但没必要留一个可枚举的键。
2. `candidates` 用 JSONB：服务端生成、形状固定、有上限（≤3 套），且只整读整写，
   不为其中字段建索引。数组长度用 CHECK 卡住，写入侧再截断一次。
3. `recommendation_feedback` 上 `(user_id, receipt_id, candidate_id)` 唯一：
   "改主意"是覆盖而不是叠加；并发提交由 `ON CONFLICT` 收口（不是先查后写）。

保留规则：凭据 `expires_at` 之后不再可用于提交反馈；有反馈的凭据不会被
过期清理顺手删掉，直到超过 `FEEDBACK_RETENTION_DAYS`。删账号两张表都 CASCADE。

回滚只删这两张表；不影响既有数据。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "f2b90c4d7a15"
down_revision: str | Sequence[str] | None = "d81c4f0a6b27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OCCASIONS_IN = (
    "('work', 'casual', 'date', 'party', 'sport', 'travel', 'formal', 'other')"
)
_VERDICTS_IN = "('like', 'dislike')"
_REASONS_IN = (
    "('fit', 'not_my_style', 'color_mismatch', 'wrong_occasion', 'uncomfortable', 'other')"
)
_SOURCES_IN = "('rules', 'model')"
_RECEIPT_ID_PATTERN = r"^[0-9a-f]{32}$"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "recommendation_receipts",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("worn_on", sa.Date(), nullable=False),
        sa.Column("occasion", sa.String(length=16), nullable=False),
        sa.Column("variant", sa.SmallInteger(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("rules_version", sa.String(length=32), nullable=False),
        sa.Column("candidates", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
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
            f"occasion IN {_OCCASIONS_IN}",
            name=op.f("ck_recommendation_receipts_occasion_valid"),
        ),
        sa.CheckConstraint(
            f"source IN {_SOURCES_IN}", name=op.f("ck_recommendation_receipts_source_valid")
        ),
        sa.CheckConstraint(
            "variant >= 0", name=op.f("ck_recommendation_receipts_variant_non_negative")
        ),
        sa.CheckConstraint(
            f"id ~ '{_RECEIPT_ID_PATTERN}'", name=op.f("ck_recommendation_receipts_id_pattern")
        ),
        sa.CheckConstraint(
            "jsonb_array_length(candidates) BETWEEN 1 AND 3",
            name=op.f("ck_recommendation_receipts_candidate_count_bounded"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_recommendation_receipts_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_recommendation_receipts")),
    )
    op.create_index(
        "ix_recommendation_receipts_user_id_expires_at",
        "recommendation_receipts",
        ["user_id", "expires_at"],
        unique=False,
    )

    op.create_table(
        "recommendation_feedback",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("receipt_id", sa.String(length=32), nullable=False),
        sa.Column("candidate_id", sa.SmallInteger(), nullable=False),
        sa.Column("verdict", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.String(length=32), nullable=True),
        sa.Column("signature", sa.String(length=200), nullable=False),
        sa.Column("candidate_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("rules_version", sa.String(length=32), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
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
            f"verdict IN {_VERDICTS_IN}", name=op.f("ck_recommendation_feedback_verdict_valid")
        ),
        sa.CheckConstraint(
            f"reason IS NULL OR reason IN {_REASONS_IN}",
            name=op.f("ck_recommendation_feedback_reason_valid"),
        ),
        sa.CheckConstraint(
            f"source IN {_SOURCES_IN}", name=op.f("ck_recommendation_feedback_source_valid")
        ),
        sa.CheckConstraint(
            "candidate_id >= 1", name=op.f("ck_recommendation_feedback_candidate_id_positive")
        ),
        sa.CheckConstraint(
            "length(btrim(signature)) > 0",
            name=op.f("ck_recommendation_feedback_signature_not_blank"),
        ),
        sa.CheckConstraint(
            "jsonb_array_length(candidate_snapshot) BETWEEN 1 AND 10",
            name=op.f("ck_recommendation_feedback_snapshot_bounded"),
        ),
        sa.ForeignKeyConstraint(
            ["receipt_id"],
            ["recommendation_receipts.id"],
            name=op.f("fk_recommendation_feedback_receipt_id_recommendation_receipts"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_recommendation_feedback_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_recommendation_feedback")),
        sa.UniqueConstraint(
            "user_id", "receipt_id", "candidate_id", name="uq_recommendation_feedback_target"
        ),
    )
    op.create_index(
        "ix_recommendation_feedback_user_id_updated_at",
        "recommendation_feedback",
        ["user_id", "updated_at"],
        unique=False,
    )
    op.create_index(
        "ix_recommendation_feedback_user_id_signature",
        "recommendation_feedback",
        ["user_id", "signature"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        "ix_recommendation_feedback_user_id_signature", table_name="recommendation_feedback"
    )
    op.drop_index(
        "ix_recommendation_feedback_user_id_updated_at", table_name="recommendation_feedback"
    )
    op.drop_table("recommendation_feedback")
    op.drop_index(
        "ix_recommendation_receipts_user_id_expires_at", table_name="recommendation_receipts"
    )
    op.drop_table("recommendation_receipts")
