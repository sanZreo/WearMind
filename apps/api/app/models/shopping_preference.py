"""购物偏好（Phase 21）。

**每用户一行**：`user_id` 既是主键又是外键（`ON DELETE CASCADE`）。
不单独建 `id` 列：这条记录表达的是"这个用户当前的购物筛选默认值"，
历史版本没有消费方，多一个自增主键只会多一个可以指向"别人的偏好行"的 id。

价格用**整数分**（与购物 Provider 的金额单位一致）：`INTEGER` 上限约 2147 万元，
足够覆盖任何单件服饰；`min <= max` 与"非负"由 CHECK 约束兜底，应用层先判定一次。

`style` / `platform` 存的是 Provider 元信息里的 id（如 `minimal` / `taobao`），
存 id 而不是中文标签：标签可以改文案，id 不会漂移。取值合法性在写入路径对照
当前 Provider 校验 —— 数据库不认识的将来值不能写死成 CHECK，否则接新风格就要迁移。
"""

from __future__ import annotations

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin

MAX_STYLE_LENGTH = 32
MAX_PLATFORM_LENGTH = 24


class ShoppingPreference(Base, TimestampMixin):
    __tablename__ = "shopping_preferences"

    __table_args__ = (
        CheckConstraint(
            "min_price_cents IS NULL OR min_price_cents >= 0",
            name="min_price_non_negative",
        ),
        CheckConstraint(
            "max_price_cents IS NULL OR max_price_cents >= 0",
            name="max_price_non_negative",
        ),
        CheckConstraint(
            "min_price_cents IS NULL OR max_price_cents IS NULL "
            "OR min_price_cents <= max_price_cents",
            name="price_range_valid",
        ),
        CheckConstraint(
            f"style IS NULL OR (length(btrim(style)) > 0 AND length(style) <= {MAX_STYLE_LENGTH})",
            name="style_length",
        ),
        CheckConstraint(
            "platform IS NULL OR (length(btrim(platform)) > 0 "
            f"AND length(platform) <= {MAX_PLATFORM_LENGTH})",
            name="platform_length",
        ),
    )

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    min_price_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_price_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    style: Mapped[str | None] = mapped_column(String(MAX_STYLE_LENGTH), nullable=True)
    platform: Mapped[str | None] = mapped_column(String(MAX_PLATFORM_LENGTH), nullable=True)

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<ShoppingPreference user_id={self.user_id} "
            f"style={self.style!r} platform={self.platform!r}>"
        )
