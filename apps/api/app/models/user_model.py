"""用户自带的模型配置与选择（BYOK）。

## 三类数据严格分离

- `model_providers` / `model_catalog`：管理员维护，所有用户只读；
- `user_model_configs`：**只属于一个用户**，密钥加密后存这里；
- `user_model_selection`：每用户一行，记录文本/视觉各自用哪一类配置。

所有仓储方法都带 `user_id` 条件。管理端没有任何读取这张表的代码路径 ——
"管理员不能看别人的 Key"不是靠 UI 隐藏，而是**没有那扇门**。

## 密钥字段只有密文

`secret_ciphertext` 里是 `v1||nonce||AES-GCM 密文`，AAD 绑定 `user_id`。
明文只在两次调用之间存在：写入时（来自请求体）与调用时（解密后立刻交给适配器）。
任何响应、日志、异常都不回传它。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.models.enums import ModelSource, ModelTestStatus

_SOURCES_IN = ", ".join(f"'{value}'" for value in ModelSource.values())
_STATUSES_IN = ", ".join(f"'{value}'" for value in ModelTestStatus.values())


class UserModelConfig(Base, TimestampMixin):
    """一条"我的 Key + 某个端点上的某个模型"。"""

    __tablename__ = "user_model_configs"

    __table_args__ = (
        # 同一用户下展示名不重复：否则选择器里会出现两个一模一样的名字
        UniqueConstraint("user_id", "display_name"),
        CheckConstraint("length(btrim(display_name)) > 0", name="display_name_not_blank"),
        CheckConstraint("length(secret_ciphertext) > 0", name="secret_present"),
        CheckConstraint(
            f"last_test_status IS NULL OR last_test_status IN ({_STATUSES_IN})",
            name="test_status_valid",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: RESTRICT：管理员不能"顺手删供应商"把别人的配置一起删掉
    provider_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("model_providers.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    model_key: Mapped[str] = mapped_column(String(100), nullable=False)
    display_name: Mapped[str] = mapped_column(String(64), nullable=False)
    #: `v1 || nonce(12) || ciphertext`；AAD = `user:{user_id}`
    secret_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    #: 停用后不参与解析，也不出现在"可用"列表里；数据与密钥都保留
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    #: 视觉能力是**单独**验证的状态：文本测试通过不代表能看图
    vision_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_test_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: 只记异常**类名**（如 TimeoutError / LlmAuthError），不记消息正文
    last_test_error_class: Mapped[str | None] = mapped_column(String(64), nullable=True)


class UserModelSelection(Base, TimestampMixin):
    """文本/视觉各选一个来源。没有任何行 = 用公共模型（若可用）。"""

    __tablename__ = "user_model_selection"

    __table_args__ = (
        CheckConstraint(f"text_source IN ({_SOURCES_IN})", name="text_source_valid"),
        CheckConstraint(f"vision_source IN ({_SOURCES_IN})", name="vision_source_valid"),
        # `personal` 必须指向一条配置；非 personal 时引用必须为空。
        # 允许 personal + NULL 的**瞬态**（配置被删时由外键 SET NULL 产生），
        # 解析层把这种行当成 `none`，不会 500。
        CheckConstraint(
            "text_config_id IS NULL OR text_source = 'personal'", name="text_config_only_personal"
        ),
        CheckConstraint(
            "vision_config_id IS NULL OR vision_source = 'personal'",
            name="vision_config_only_personal",
        ),
    )

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    text_source: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ModelSource.none.value
    )
    text_config_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("user_model_configs.id", ondelete="SET NULL"),
        nullable=True,
    )
    vision_source: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ModelSource.none.value
    )
    vision_config_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("user_model_configs.id", ondelete="SET NULL"),
        nullable=True,
    )
