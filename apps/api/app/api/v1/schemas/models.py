"""个人模型（BYOK）与管理目录的请求/响应模型。

## 白名单式序列化

`ConfigOut` 逐字段列出，**没有** `from_orm` 式的整对象转储：模型里那个
`secret_ciphertext` 不该有任何机会被顺手带上。要新增返回字段必须改这个文件，
这是刻意的摩擦。
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Source = Literal["none", "public", "personal"]


class CatalogModelOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    model_key: str
    display_name: str
    supports_vision: bool


class CatalogProviderOut(BaseModel):
    """用户可见的端点。`base_url` 公开：用户可以知道自己把数据发去哪。"""

    id: int
    slug: str
    display_name: str
    base_url: str
    models: list[CatalogModelOut]


class ConfigOut(BaseModel):
    """一条个人配置的对外形状。**没有密钥字段，也没有密钥长度/前后缀。**"""

    id: int
    display_name: str
    provider_id: int
    provider_name: str
    model_key: str
    model_display_name: str
    enabled: bool
    vision_verified: bool
    last_test_at: datetime | None
    last_test_status: str | None
    last_test_error_class: str | None
    created_at: datetime
    updated_at: datetime
    #: 永远为 true：能返回这一行就说明密钥已配置。留这个字段是为了让前端
    #: 不必用"有没有 key"这种猜测来渲染。
    key_configured: bool = True


class ConfigCreateIn(BaseModel):
    provider_id: int
    model_key: Annotated[str, Field(min_length=1, max_length=100)]
    display_name: Annotated[str, Field(min_length=1, max_length=64)]
    #: 只在请求体内出现；前端提交后立刻清空输入框。服务端不回传、不记日志。
    api_key: Annotated[str, Field(min_length=8, max_length=512)]


class ConfigUpdateIn(BaseModel):
    display_name: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    model_key: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    #: `None` 或空白 = 保留原密钥。清空密钥只能通过删除配置完成。
    api_key: Annotated[str, Field(max_length=512)] | None = None
    enabled: bool | None = None


class SelectionSideIn(BaseModel):
    source: Source
    config_id: int | None = None


class SelectionIn(BaseModel):
    text: SelectionSideIn
    vision: SelectionSideIn


class SelectionSideOut(BaseModel):
    source: str
    config_id: int | None
    label: str | None
    model: str | None
    enabled: bool
    vision_verified: bool


class EffectiveOut(BaseModel):
    text: SelectionSideOut
    vision: SelectionSideOut
    public_available: bool
    personal_keys_enabled: bool


class ModelsOverviewOut(BaseModel):
    """`GET /models` 一次给全：目录、我的配置、当前选择、生效状态。"""

    personal_keys_enabled: bool
    providers: list[CatalogProviderOut]
    configs: list[ConfigOut]
    selection: SelectionIn
    effective: EffectiveOut


class TestResultOut(BaseModel):
    """测试连接结果。只有状态与类别 —— 没有响应正文，也没有响应里的任何字段。"""

    status: str
    provider: str
    model: str
    latency_ms: int | None
    error_class: str | None
    vision_verified: bool


# --- 管理端 ----------------------------------------------------------------


class AdminCatalogModelIn(BaseModel):
    model_key: Annotated[str, Field(min_length=1, max_length=100)]
    display_name: Annotated[str, Field(min_length=1, max_length=64)]
    supports_vision: bool = False
    enabled: bool = True


class AdminCatalogModelOut(BaseModel):
    id: int
    model_key: str
    display_name: str
    supports_vision: bool
    enabled: bool


class AdminProviderOut(BaseModel):
    id: int
    slug: str
    display_name: str
    protocol: str
    base_url: str
    enabled: bool
    allow_personal_key: bool
    is_local_service: bool
    note: str | None
    models: list[AdminCatalogModelOut]


class AdminProviderCreateIn(BaseModel):
    slug: Annotated[str, Field(min_length=1, max_length=32)]
    display_name: Annotated[str, Field(min_length=1, max_length=64)]
    base_url: Annotated[str, Field(min_length=1, max_length=255)]
    #: HTTP 端点的登记标记（本机/内网服务）；**不代表**允许个人 Key
    is_local_service: bool = False
    note: Annotated[str, Field(max_length=200)] | None = None
    #: 目录写操作需要"近期密码确认"（与用户管理同一约定）
    confirm_password: Annotated[str, Field(min_length=1, max_length=1024)]


class AdminProviderUpdateIn(BaseModel):
    display_name: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    base_url: Annotated[str, Field(min_length=1, max_length=255)] | None = None
    enabled: bool | None = None
    allow_personal_key: bool | None = None
    is_local_service: bool | None = None
    note: Annotated[str, Field(max_length=200)] | None = None
    #: 给了就整份替换（未列出的模型转停用，不删除）
    models: list[AdminCatalogModelIn] | None = None
    confirm_password: Annotated[str, Field(min_length=1, max_length=1024)]


class AdminProviderListOut(BaseModel):
    providers: list[AdminProviderOut]
    public_model_enabled: bool


class PublicModelIn(BaseModel):
    enabled: bool


class PublicModelOut(BaseModel):
    enabled: bool


__all__ = [
    "AdminCatalogModelIn",
    "AdminCatalogModelOut",
    "AdminProviderCreateIn",
    "AdminProviderListOut",
    "AdminProviderOut",
    "AdminProviderUpdateIn",
    "CatalogModelOut",
    "CatalogProviderOut",
    "ConfigCreateIn",
    "ConfigOut",
    "ConfigUpdateIn",
    "EffectiveOut",
    "ModelsOverviewOut",
    "PublicModelIn",
    "PublicModelOut",
    "SelectionIn",
    "SelectionSideIn",
    "SelectionSideOut",
    "TestResultOut",
]
