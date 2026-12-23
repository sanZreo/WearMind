"""模型注册表完整性测试。

这类测试不碰数据库，但它守住一个**静默失效**风险：
新增模型文件却忘记在 `app/models/__init__.py` 里 import 时，
Alembic 自动生成会悄无声息地漏掉这张表 —— 没有报错，只是迁移里没有。

Phase 3 / T2 起还包括两张认证表的**约束契约**：约束名必须与设计文档
（`docs/design/phase3-auth-design.md` §6.2 / §6.3）逐字一致，因为
`downgrade()` 与将来的 `ALTER` 都要靠这个名字引用约束，名字漂移会让回滚失败。
"""

from __future__ import annotations

import app.models  # noqa: F401  —— 导入即注册
import pytest
from app.db.base import Base
from sqlalchemy.dialects import postgresql

EXPECTED_TABLES = {
    "users",
    "items",
    "auth_identities",
    "sessions",
    "item_images",
    "preference_tags",
    "outfits",
    "outfit_items",
    "draft_images",
    "recommendation_receipts",
    "recommendation_feedback",
    "cleanup_tombstones",
    "worker_runs",
    # Phase 16：管理后台
    "system_settings",
    "admin_audit_log",
    # Phase 17 补充：个人模型（BYOK）
    "model_providers",
    "model_catalog",
    "user_model_configs",
    "user_model_selection",
    # Phase 19：个人数据管理
    "data_export_jobs",
    "account_deletion_jobs",
    "auth_tokens",
    # Phase 21：购物平台好物推荐
    "shopping_preferences",
    # Phase 24：购物好物收藏
    "shopping_favorites",
}


def test_all_expected_tables_are_registered():
    assert set(Base.metadata.tables) == EXPECTED_TABLES


def test_mappers_configure_without_error():
    """关系配置有误会在这里抛异常（如 back_populates 拼错）。"""
    from sqlalchemy.orm import configure_mappers

    configure_mappers()


def test_items_has_user_id_not_nullable():
    col = Base.metadata.tables["items"].c.user_id
    assert col.nullable is False
    assert [fk.target_fullname for fk in col.foreign_keys] == ["users.id"]


def test_items_foreign_key_is_cascade():
    col = Base.metadata.tables["items"].c.user_id
    (fk,) = col.foreign_keys
    assert fk.ondelete == "CASCADE"


def test_items_composite_unique_exists():
    """UNIQUE (user_id, id) 是将来复合外键的地基，不能在重构中被删掉。"""
    table = Base.metadata.tables["items"]
    target_cols = {"user_id", "id"}
    assert any(
        {c.name for c in constraint.columns} == target_cols
        for constraint in table.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    )


# ---------------------------------------------------------------------------
# auth_identities（§6.2）
# ---------------------------------------------------------------------------


def _unique_column_sets(table) -> set[frozenset[str]]:
    return {
        frozenset(c.name for c in constraint.columns)
        for constraint in table.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    }


def _check_sqltext(table, name: str) -> str:
    for constraint in table.constraints:
        if constraint.__class__.__name__ == "CheckConstraint" and constraint.name == name:
            return str(constraint.sqltext)
    pytest.fail(f"{table.name} 缺少 CHECK 约束 {name}")


def test_auth_identities_columns_and_nullability():
    table = Base.metadata.tables["auth_identities"]

    assert {c.name for c in table.columns} == {
        "id",
        "user_id",
        "provider",
        "subject",
        "secret_hash",
        "email_verified",
        "created_at",
        "updated_at",
    }
    assert table.c.user_id.nullable is False
    assert table.c.provider.nullable is False
    assert table.c.subject.nullable is False
    # 只有 password 有哈希，其它 provider 必须能留空
    assert table.c.secret_hash.nullable is True
    assert table.c.email_verified.nullable is False


def test_auth_identities_subject_is_long_enough_for_max_email():
    """邮箱上限 254（§6.4.1 G7），列宽必须容得下，否则超长合法邮箱会插入失败。"""
    assert Base.metadata.tables["auth_identities"].c.subject.type.length >= 254


def test_auth_identities_foreign_key_is_cascade():
    col = Base.metadata.tables["auth_identities"].c.user_id
    (fk,) = col.foreign_keys
    assert fk.target_fullname == "users.id"
    assert fk.ondelete == "CASCADE"
    assert fk.constraint.name == "fk_auth_identities_user_id_users"


def test_auth_identities_provider_subject_is_unique():
    table = Base.metadata.tables["auth_identities"]
    assert frozenset({"provider", "subject"}) in _unique_column_sets(table)
    names = {c.name for c in table.constraints if c.__class__.__name__ == "UniqueConstraint"}
    assert names == {"uq_auth_identities_provider_subject"}


def test_auth_identities_has_no_user_provider_unique():
    """Q3 裁决（2026-10-26）：不限制"每个用户只能有一条 password 身份"。

    加了 `UNIQUE(user_id, provider)` 会堵死将来"换邮箱 / 绑第二个密码"的路径，
    而设计文档 §6.1 的结构意图恰恰是"一个用户挂多条身份"。
    """
    table = Base.metadata.tables["auth_identities"]
    assert frozenset({"user_id", "provider"}) not in _unique_column_sets(table)


def test_auth_identities_check_constraints():
    table = Base.metadata.tables["auth_identities"]

    provider_sql = _check_sqltext(table, "ck_auth_identities_provider_valid")
    assert "'password'" in provider_sql
    assert "'github'" in provider_sql
    assert "'google'" in provider_sql

    secret_sql = _check_sqltext(table, "ck_auth_identities_secret_required")
    assert "secret_hash IS NOT NULL" in secret_sql
    assert "password" in secret_sql


def test_auth_identities_user_id_index():
    table = Base.metadata.tables["auth_identities"]
    index = next(ix for ix in table.indexes if ix.name == "ix_auth_identities_user_id")
    assert [c.name for c in index.columns] == ["user_id"]
    assert index.unique is False


# ---------------------------------------------------------------------------
# sessions（§6.3）
# ---------------------------------------------------------------------------


def _check_names(table) -> set[str]:
    return {c.name for c in table.constraints if c.__class__.__name__ == "CheckConstraint"}


def test_sessions_columns_match_design():
    table = Base.metadata.tables["sessions"]

    assert {c.name for c in table.columns} == {
        "id",
        "user_id",
        "token_hash",
        "issued_at",
        "last_seen_at",
        "absolute_expires_at",
        "revoked_at",
        "revoked_reason",
        "user_agent",
    }


def test_sessions_does_not_inherit_timestamp_mixin():
    """Q1 裁决（2026-10-26）：**不**继承 `TimestampMixin`。

    理由不是"少两列更简洁"，而是 `updated_at` 会骗人：它的 `onupdate` 只在
    ORM UPDATE 生效，而滑动续期走原生条件 UPDATE（`session_renewal.py`），
    于是 `updated_at` 会长期停在签发时刻，`last_seen_at` 却每天在前进。
    排障时看到"最后更新在三十天前"会得出完全错误的结论。
    """
    columns = Base.metadata.tables["sessions"].c
    assert "created_at" not in columns
    assert "updated_at" not in columns


def test_sessions_token_hash_is_bytea_and_unique():
    table = Base.metadata.tables["sessions"]
    col = table.c.token_hash

    assert isinstance(col.type, postgresql.BYTEA), "必须是 32 字节二进制列，不能退化成文本"
    assert col.nullable is False
    assert frozenset({"token_hash"}) in _unique_column_sets(table)
    names = {c.name for c in table.constraints if c.__class__.__name__ == "UniqueConstraint"}
    assert names == {"uq_sessions_token_hash"}


def test_sessions_foreign_key_is_cascade():
    col = Base.metadata.tables["sessions"].c.user_id
    (fk,) = col.foreign_keys
    assert fk.target_fullname == "users.id"
    assert fk.ondelete == "CASCADE"
    assert fk.constraint.name == "fk_sessions_user_id_users"


def test_sessions_check_constraint_names_and_semantics():
    table = Base.metadata.tables["sessions"]

    assert _check_names(table) == {
        "ck_sessions_revoked_reason_valid",
        "ck_sessions_revocation_fields_consistent",
    }

    reason_sql = _check_sqltext(table, "ck_sessions_revoked_reason_valid")
    for value in (
        "logout",
        "password_change",
        "admin",
        "superseded",
        "idle_expired",
        "absolute_expired",
    ):
        assert f"'{value}'" in reason_sql

    consistent_sql = _check_sqltext(table, "ck_sessions_revocation_fields_consistent")
    assert "revoked_at IS NULL" in consistent_sql
    assert "revoked_reason IS NULL" in consistent_sql


def test_sessions_user_id_revoked_at_index():
    table = Base.metadata.tables["sessions"]
    index = next(ix for ix in table.indexes if ix.name == "ix_sessions_user_id_revoked_at")
    assert [c.name for c in index.columns] == ["user_id", "revoked_at"]


def test_sessions_has_no_secret_columns():
    """§6.3 末尾：CSRF 令牌不建列；§6.3 明确不存 IP。"""
    names = {c.name for c in Base.metadata.tables["sessions"].columns}
    assert "csrf_token" not in names
    assert "ip" not in names
    assert "last_used_ip" not in names


# ---------------------------------------------------------------------------
# Phase 6：preference_tags / outfits / outfit_items
# ---------------------------------------------------------------------------


def test_preference_tags_columns_and_constraints():
    table = Base.metadata.tables["preference_tags"]

    assert {c.name for c in table.columns} == {
        "id",
        "user_id",
        "kind",
        "label",
        "source",
        "created_at",
        "updated_at",
    }
    # 同一用户同一类别不允许重复标签
    assert frozenset({"user_id", "kind", "label"}) in _unique_column_sets(table)
    assert _check_names(table) == {
        "ck_preference_tags_kind_valid",
        "ck_preference_tags_source_valid",
        "ck_preference_tags_label_not_blank",
        "ck_preference_tags_label_length",
    }
    col = table.c.user_id
    (fk,) = col.foreign_keys
    assert fk.target_fullname == "users.id"
    assert fk.ondelete == "CASCADE"


def test_preference_tags_label_is_bounded():
    """标签长度上限写进列宽与 CHECK，两处都用同一个常量。"""
    from app.models.preference import MAX_TAG_LENGTH

    table = Base.metadata.tables["preference_tags"]
    assert table.c.label.type.length == MAX_TAG_LENGTH
    assert str(MAX_TAG_LENGTH) in _check_sqltext(table, "ck_preference_tags_label_length")


def test_preference_tags_source_defaults_to_user_explicit():
    """Phase 6 只产显式条目；`model_inferred` 只是预留的存储位。"""
    col = Base.metadata.tables["preference_tags"].c.source
    assert col.server_default is not None
    assert "user_explicit" in str(col.server_default.arg)
    sql = _check_sqltext(Base.metadata.tables["preference_tags"], "ck_preference_tags_source_valid")
    assert "'model_inferred'" in sql


def test_outfits_columns_and_worn_on_type():
    from sqlalchemy import Date

    table = Base.metadata.tables["outfits"]
    assert {c.name for c in table.columns} == {
        "id",
        "user_id",
        "worn_on",
        "occasion",
        "note",
        "source",
        "created_at",
        "updated_at",
    }
    # `source` 区分"从衣柜生成"与"灵感快照"（迁移 da2b37f95c04）。
    # 默认 wardrobe：老数据与旧调用方都不需要知道这个字段存在。
    assert "wardrobe" in str(table.c.source.server_default.arg)
    # 命名约定在**构造时**就加了前缀，所以这里用完整名（与上面的 preference_tags 一致）
    source_check = next(
        c for c in table.constraints if c.name == "ck_outfits_source_valid"
    )
    assert "'inspiration'" in str(source_check.sqltext)
    # 穿搭日期是 DATE，不是时间戳 —— 与 created_at 明确区分
    assert isinstance(table.c.worn_on.type, Date)
    assert table.c.worn_on.nullable is False
    assert table.c.note.nullable is True

    (fk,) = table.c.user_id.foreign_keys
    assert fk.ondelete == "CASCADE"
    assert "ck_outfits_occasion_valid" in _check_names(table)


def test_outfit_items_snapshot_is_complete_and_item_link_is_nullable():
    table = Base.metadata.tables["outfit_items"]

    assert {c.name for c in table.columns} == {
        "id",
        "outfit_id",
        "item_id",
        "item_name",
        "item_category",
        "item_color",
        "position",
    }
    # 快照三件套不可为空：它们是历史记录唯一的可读来源
    for name in ("item_name", "item_category", "position"):
        assert table.c[name].nullable is False
    assert table.c.item_color.nullable is True

    # 删衣物只置空链接，不删快照
    assert table.c.item_id.nullable is True
    (fk,) = table.c.item_id.foreign_keys
    assert fk.target_fullname == "items.id"
    assert fk.ondelete == "SET NULL"

    # 删记录连带删快照
    (outfit_fk,) = table.c.outfit_id.foreign_keys
    assert outfit_fk.ondelete == "CASCADE"


def test_shopping_preferences_columns_and_constraints():
    """Phase 21：购物偏好一行一用户，金额为整数分，风格/平台可空。"""
    table = Base.metadata.tables["shopping_preferences"]

    assert {c.name for c in table.columns} == {
        "user_id",
        "min_price_cents",
        "max_price_cents",
        "style",
        "platform",
        "created_at",
        "updated_at",
    }
    assert [c.name for c in table.primary_key.columns] == ["user_id"]
    assert table.c.min_price_cents.nullable is True
    assert table.c.max_price_cents.nullable is True
    assert table.c.style.nullable is True
    assert table.c.platform.nullable is True

    (fk,) = table.c.user_id.foreign_keys
    assert fk.target_fullname == "users.id"
    assert fk.ondelete == "CASCADE"

    assert "min_price_cents <= max_price_cents" in _check_sqltext(
        table, "ck_shopping_preferences_price_range_valid"
    )
    assert "length(style) <= 32" in _check_sqltext(
        table, "ck_shopping_preferences_style_length"
    )
    assert "length(platform) <= 24" in _check_sqltext(
        table, "ck_shopping_preferences_platform_length"
    )
    assert "min_price_cents >= 0" in _check_sqltext(
        table, "ck_shopping_preferences_min_price_non_negative"
    )
    assert "max_price_cents >= 0" in _check_sqltext(
        table, "ck_shopping_preferences_max_price_non_negative"
    )


def test_outfit_items_unique_pairs():
    table = Base.metadata.tables["outfit_items"]
    uniques = _unique_column_sets(table)
    assert frozenset({"outfit_id", "position"}) in uniques
    assert frozenset({"outfit_id", "item_id"}) in uniques


def test_admin_audit_action_check_includes_password_reset():
    """Phase 22：CLI 重置口令的审计动作必须在枚举与 CHECK 里同时存在。"""
    from app.models.enums import AdminAction

    assert "user.reset_password" in AdminAction.values()
    table = Base.metadata.tables["admin_audit_log"]
    sql = _check_sqltext(table, "ck_admin_audit_log_action_valid")
    assert "user.reset_password" in sql


def test_items_attribute_check_constraints():
    """Phase 23：衣物可选属性的 CHECK 约束与枚举同源。"""
    table = Base.metadata.tables["items"]
    assert "'spring'" in _check_sqltext(table, "ck_items_season_valid")
    assert "'thin'" in _check_sqltext(table, "ck_items_thickness_valid")
    assert "'casual'" in _check_sqltext(table, "ck_items_occasion_valid")
    assert "material" in _check_sqltext(table, "ck_items_material_valid")
