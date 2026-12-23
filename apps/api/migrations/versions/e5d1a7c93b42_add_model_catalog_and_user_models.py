"""add model catalog and per-user model configs (BYOK)

Revision ID: e5d1a7c93b42
Revises: c4b8f2a91d37
Create Date: 2026-11-03 16:05:00.000000

Phase 17 补充（个人自带 API Key）。四张表，两类数据严格分开：

- `model_providers` / `model_catalog`：管理员维护的端点与模型清单，全体只读；
- `user_model_configs`：每行只属于一个用户，`secret_ciphertext` 是 AES-GCM 密文；
- `user_model_selection`：每用户一行，文本/视觉各自用哪一类来源。

## 为什么密钥列是 BYTEA 而不是 TEXT

密文是二进制（nonce + 认证标签），Base64 存 TEXT 只会让"看起来像密码"的字符串
在库浏览工具里更容易被复制出去。BYTEA 至少不会在 `SELECT *` 里显示成可读文本。

## 预设数据

只插入一个 `deepseek` 端点（官方 OpenAI 兼容地址）与两个文本模型。**不猜视觉能力**：
`supports_vision=false`，需要管理员确认后再打开。其余供应商由管理员登记，
本迁移不凭空写地址 —— 一个"看起来能用"的错误地址比空目录更糟。

## 回滚

按外键依赖逆序删表。用户表、衣物、图片、穿搭、会话、审计都不动。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e5d1a7c93b42"
down_revision: str | Sequence[str] | None = "c4b8f2a91d37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "model_providers",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), primary_key=True),
        sa.Column("slug", sa.String(length=32), nullable=False),
        sa.Column("display_name", sa.String(length=64), nullable=False),
        sa.Column(
            "protocol",
            sa.String(length=32),
            nullable=False,
            server_default="openai_compatible",
        ),
        sa.Column("base_url", sa.String(length=255), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "allow_personal_key", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
        sa.Column("note", sa.String(length=200), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("slug", name=op.f("uq_model_providers_slug")),
        sa.CheckConstraint(
            "protocol IN ('openai_compatible')",
            name=op.f("ck_model_providers_protocol_valid"),
        ),
        sa.CheckConstraint(
            "slug ~ '^[a-z0-9][a-z0-9-]{0,31}$'", name=op.f("ck_model_providers_slug_shape")
        ),
        sa.CheckConstraint(
            "length(btrim(base_url)) > 0", name=op.f("ck_model_providers_base_url_not_blank")
        ),
    )

    op.create_table(
        "model_catalog",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), primary_key=True),
        sa.Column("provider_id", sa.BigInteger(), nullable=False),
        sa.Column("model_key", sa.String(length=100), nullable=False),
        sa.Column("display_name", sa.String(length=64), nullable=False),
        sa.Column(
            "supports_vision", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["provider_id"],
            ["model_providers.id"],
            name=op.f("fk_model_catalog_provider_id_model_providers"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "provider_id", "model_key", name=op.f("uq_model_catalog_provider_id_model_key")
        ),
        sa.CheckConstraint(
            "length(btrim(model_key)) > 0", name=op.f("ck_model_catalog_model_key_not_blank")
        ),
        sa.CheckConstraint(
            "length(btrim(display_name)) > 0",
            name=op.f("ck_model_catalog_display_name_not_blank"),
        ),
    )
    op.create_index(
        op.f("ix_model_catalog_provider_id"), "model_catalog", ["provider_id"], unique=False
    )

    op.create_table(
        "user_model_configs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("provider_id", sa.BigInteger(), nullable=False),
        sa.Column("model_key", sa.String(length=100), nullable=False),
        sa.Column("display_name", sa.String(length=64), nullable=False),
        sa.Column("secret_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "vision_verified", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("last_test_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_test_status", sa.String(length=16), nullable=True),
        sa.Column("last_test_error_class", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_user_model_configs_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["provider_id"],
            ["model_providers.id"],
            name=op.f("fk_user_model_configs_provider_id_model_providers"),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "user_id", "display_name", name=op.f("uq_user_model_configs_user_id_display_name")
        ),
        sa.CheckConstraint(
            "length(btrim(display_name)) > 0",
            name=op.f("ck_user_model_configs_display_name_not_blank"),
        ),
        sa.CheckConstraint(
            "length(secret_ciphertext) > 0", name=op.f("ck_user_model_configs_secret_present")
        ),
        sa.CheckConstraint(
            "last_test_status IS NULL OR last_test_status IN ('ok', 'failed')",
            name=op.f("ck_user_model_configs_test_status_valid"),
        ),
    )
    op.create_index(
        op.f("ix_user_model_configs_user_id"), "user_model_configs", ["user_id"], unique=False
    )
    op.create_index(
        op.f("ix_user_model_configs_provider_id"),
        "user_model_configs",
        ["provider_id"],
        unique=False,
    )

    op.create_table(
        "user_model_selection",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "text_source", sa.String(length=16), nullable=False, server_default="none"
        ),
        sa.Column("text_config_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "vision_source", sa.String(length=16), nullable=False, server_default="none"
        ),
        sa.Column("vision_config_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_user_model_selection_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["text_config_id"],
            ["user_model_configs.id"],
            name=op.f("fk_user_model_selection_text_config_id_user_model_configs"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["vision_config_id"],
            ["user_model_configs.id"],
            name=op.f("fk_user_model_selection_vision_config_id_user_model_configs"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_user_model_selection")),
        sa.CheckConstraint(
            "text_source IN ('none', 'public', 'personal')",
            name=op.f("ck_user_model_selection_text_source_valid"),
        ),
        sa.CheckConstraint(
            "vision_source IN ('none', 'public', 'personal')",
            name=op.f("ck_user_model_selection_vision_source_valid"),
        ),
        sa.CheckConstraint(
            "text_config_id IS NULL OR text_source = 'personal'",
            name=op.f("ck_user_model_selection_text_config_only_personal"),
        ),
        sa.CheckConstraint(
            "vision_config_id IS NULL OR vision_source = 'personal'",
            name=op.f("ck_user_model_selection_vision_config_only_personal"),
        ),
    )

    # ---- 预设：DeepSeek（官方 OpenAI 兼容端点）--------------------------------
    op.execute(
        sa.text(
            """
            INSERT INTO model_providers (slug, display_name, protocol, base_url, note)
            VALUES (
                'deepseek',
                'DeepSeek',
                'openai_compatible',
                'https://api.deepseek.com/v1',
                '管理员预设；个人 Key 由用户自备，费用由该 Key 所属账号承担'
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO model_catalog (provider_id, model_key, display_name, supports_vision)
            SELECT id, 'deepseek-chat', 'DeepSeek Chat', false
            FROM model_providers WHERE slug = 'deepseek'
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO model_catalog (provider_id, model_key, display_name, supports_vision)
            SELECT id, 'deepseek-reasoner', 'DeepSeek Reasoner', false
            FROM model_providers WHERE slug = 'deepseek'
            """
        )
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("user_model_selection")
    op.drop_index(op.f("ix_user_model_configs_provider_id"), table_name="user_model_configs")
    op.drop_index(op.f("ix_user_model_configs_user_id"), table_name="user_model_configs")
    op.drop_table("user_model_configs")
    op.drop_index(op.f("ix_model_catalog_provider_id"), table_name="model_catalog")
    op.drop_table("model_catalog")
    op.drop_table("model_providers")
