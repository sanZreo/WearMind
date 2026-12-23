"""align deepseek catalog with the current official model IDs

Revision ID: d6a2c9f4e813
Revises: b8d4e6f2a913
Create Date: 2026-11-04 11:20:00.000000

## 为什么需要这条迁移

`e5d1a7c93b42` 的预设写的是 `deepseek-chat` / `deepseek-reasoner`。按官方
文档核对（**2026-11-04**，来源 `https://api-docs.deepseek.com/quick_start/pricing`
与 Chat Completions API Reference），这两个 ID 已于 **2026-07-24 15:59 UTC**
退役；当前可用的是 `deepseek-flash`（支持视觉）与 `deepseek-v4-pro`（不支持
视觉）。新装环境若继续用旧预设，第一次真实调用必然失败。

## 数据变更的形状

- **增量**：只新增两条模型行；已存在的行不删除。
- **幂等**：`ON CONFLICT (provider_id, model_key) DO UPDATE`，重复执行结果一致。
- **旧行停用而非删除**：删除会让指向它的个人配置悬空；停用后该配置
  在解析阶段被判"不可用"，用户会在界面上看到事实，而不是被静默换模型。
- **不动 `user_model_configs`**：不改任何人的 `model_key`，不替用户做选择。

## 回滚

把新行停用、旧行恢复启用。**不删除新行**：它们可能已被用户配置引用，
删除会制造悬空引用；回滚只回滚"可用性"，不回滚"数据存在性"。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d6a2c9f4e813"
down_revision: str | Sequence[str] | None = "b8d4e6f2a913"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_NEW_MODELS = (
    ("deepseek-flash", "DeepSeek Flash", True),
    ("deepseek-v4-pro", "DeepSeek V4 Pro", False),
)
_LEGACY_MODELS = ("deepseek-chat", "deepseek-reasoner")


def upgrade() -> None:
    """Upgrade schema."""
    for model_key, display_name, supports_vision in _NEW_MODELS:
        op.execute(
            sa.text(
                """
                INSERT INTO model_catalog
                    (provider_id, model_key, display_name, supports_vision, enabled)
                SELECT id, :model_key, :display_name, :vision, true
                FROM model_providers
                WHERE slug = 'deepseek'
                ON CONFLICT (provider_id, model_key) DO UPDATE
                    SET display_name = EXCLUDED.display_name,
                        supports_vision = EXCLUDED.supports_vision,
                        enabled = true,
                        updated_at = now()
                """
            ).bindparams(
                model_key=model_key,
                display_name=display_name,
                vision=supports_vision,
            )
        )

    for legacy_key in _LEGACY_MODELS:
        op.execute(
            sa.text(
                """
                UPDATE model_catalog
                   SET enabled = false, updated_at = now()
                 WHERE provider_id = (SELECT id FROM model_providers WHERE slug = 'deepseek')
                   AND model_key = :model_key
                """
            ).bindparams(model_key=legacy_key)
        )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(
        sa.text(
            """
            UPDATE model_catalog
               SET enabled = false, updated_at = now()
             WHERE model_key IN ('deepseek-flash', 'deepseek-v4-pro')
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE model_catalog
               SET enabled = true, updated_at = now()
             WHERE provider_id = (SELECT id FROM model_providers WHERE slug = 'deepseek')
               AND model_key IN ('deepseek-chat', 'deepseek-reasoner')
            """
        )
    )