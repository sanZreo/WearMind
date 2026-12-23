"""管理员维护的供应商与模型目录（BYOK 的"可选端点"清单）。

## 为什么用户不能自己填地址

地址是 SSRF 的唯一入口。本轮**不开放自由地址**：用户只能在管理员登记过的
`base_url` 上绑自己的 Key。等完整 SSRF 防护（解析后校验 IP、禁私网/回环/元数据段、
禁重定向）落地后再开放自定义，这是"没准备好就不给入口"，而不是"先开了再补"。

## 本机 Ollama 为什么只能管理员配

`http://127.0.0.1:11434` 对服务端意味着"访问自己所在的主机"。允许用户填这个地址，
等于把服务端变成一个内网探测器。管理员登记它是运维决定，不是用户权利。
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Identity,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.models.enums import ModelProtocol

_PROTOCOLS_IN = ", ".join(f"'{value}'" for value in ModelProtocol.values())


class ModelProvider(Base, TimestampMixin):
    """一个可绑定的 OpenAI 兼容端点。"""

    __tablename__ = "model_providers"

    __table_args__ = (
        CheckConstraint(f"protocol IN ({_PROTOCOLS_IN})", name="protocol_valid"),
        # slug 出现在 URL 与前端选择器里，只允许小写字母/数字/连字符
        CheckConstraint("slug ~ '^[a-z0-9][a-z0-9-]{0,31}$'", name="slug_shape"),
        CheckConstraint("length(btrim(base_url)) > 0", name="base_url_not_blank"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    slug: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(String(64), nullable=False)
    protocol: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ModelProtocol.openai_compatible.value
    )
    base_url: Mapped[str] = mapped_column(String(255), nullable=False)
    #: 关掉后不再出现在用户的可选项里；已存在的个人配置也停止调用（不是删除）
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    #: 是否允许用户在自己的 Key 上使用该端点。全关 = 只保留公共模型
    allow_personal_key: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    #: 管理员显式声明的"本机服务"：允许把这个 HTTP 地址登记进目录。
    #: **不构成个人 Key 的例外** —— 个人 Key 一律只走 HTTPS（本机模型
    #: 的独立认证方案后续单独提供）。见 `user_model_service._require_https`。
    is_local_service: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    note: Mapped[str | None] = mapped_column(String(200), nullable=True)


class ModelCatalogEntry(Base, TimestampMixin):
    """端点下的一个模型。`supports_vision` 是**声明**，不是探测结果。"""

    __tablename__ = "model_catalog"

    __table_args__ = (
        UniqueConstraint("provider_id", "model_key"),
        CheckConstraint("length(btrim(model_key)) > 0", name="model_key_not_blank"),
        CheckConstraint("length(btrim(display_name)) > 0", name="display_name_not_blank"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    provider_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("model_providers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    #: 发给供应商的模型标识，原样使用（不做任何映射或猜测）
    model_key: Mapped[str] = mapped_column(String(100), nullable=False)
    display_name: Mapped[str] = mapped_column(String(64), nullable=False)
    supports_vision: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
