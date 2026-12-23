"""识别草稿的请求 / 响应模型（Phase 9）。

三处刻意的设计：

1. **草稿不是衣物。** 响应里没有 `item_id`，也没有任何"已保存"的暗示 ——
   唯一能创建的入口仍然是 `POST /items`，且必须由用户点。
2. **确定度是三档，不是数字。** `confidence` 与 `uncertain_fields` 一起表达
   "哪些字段要你确认"。没有 `score: 0.83` 这种编出来的精确。
3. **`origin` 一路带到界面。** `fake` 意味着"这是测试适配器的输出"，
   前端必须显示"测试数据"，不能叫"识别结果"。
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.v1.schemas.recommendation import ModelUsageOut
from app.models.enums import ItemCategory
from app.services.item_draft import Confidence, DraftOrigin

#: 一句话描述的长度上限。它会被拆成名称/类别/颜色，不需要很长。
MAX_DESCRIPTION_CHARS = 200


class DraftFromTextRequest(BaseModel):
    """文本路径。`category` / `color` 若由表单明确给出，就是确定值。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    description: str = Field(
        min_length=1,
        max_length=MAX_DESCRIPTION_CHARS,
        description="一句话描述，例如「白色棉质衬衫」",
    )
    category: ItemCategory | None = Field(
        default=None,
        description="用户已经选定的类别。给了就**不再推测**，也不会被猜测覆盖",
    )
    color: str | None = Field(default=None, max_length=32, description="用户已经填的颜色")

    @field_validator("description")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("描述不能为空或全空白")
        return value

    @field_validator("color")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class FieldConfidenceOut(BaseModel):
    """每个字段各自的确定度。分开列，前端才能只给"待确认"的那一格加提示。"""

    name: Confidence
    category: Confidence
    color: Confidence


class ItemDraftOut(BaseModel):
    origin: DraftOrigin = Field(description="text / vision / fake —— `fake` 必须在界面上标成测试数据")
    name: str | None
    category: ItemCategory | None = Field(description="null = 没识别出类别（unknown）")
    color: str | None
    confidence: FieldConfidenceOut
    uncertain_fields: list[str] = Field(
        description="需要用户确认的字段名（`uncertain` 与 `unknown` 都算）"
    )
    notes: list[str] = Field(description="给用户看的提示，例如「类别来自关键词推测」")


class DraftCapabilityOut(BaseModel):
    """"能不能识别"。前端据此决定按钮是可用还是显示原因。"""

    available: bool
    provider: str | None
    #: 面向用户的供应商名（个人配置展示名 / 「服务端公共模型」）
    provider_label: str | None = None
    model: str | None
    fake: bool = Field(description="true = 结果来自测试适配器，界面必须标「测试数据」")
    reason: str | None = Field(description="不可用原因；可用时为 null")
    #: 机器可读原因码：`vision_not_selected` 时前端应给出「去设置选择视觉模型」的入口。
    #: 其余可能是 `vision_config_disabled` / `vision_config_unavailable` /
    #: `vision_not_configured` / `unsupported_capability` / `privacy_local_only`。
    reason_code: str | None = None
    #: 只有视觉探针真的成功过才是 true；null = 无从判断（**不是**"已验证"）
    vision_verified: bool | None = None
    billing: str = Field(default="none", description="`personal` / `public` / `none`")
    max_asset_bytes: int = Field(description="单张图片字节上限（前端可据此预检）")
    asset_ttl_hours: int = Field(description="临时资产有效期（小时）")


class DraftAssetOut(BaseModel):
    """临时资产。只在本用户名下、且只在有效期内可识别。"""

    asset_id: int
    expires_at: datetime
    content_type: str
    byte_size: int
    width: int
    height: int


class DraftFromImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset_id: int = Field(ge=1, description="先通过 POST /drafts/images 上传得到的资产 id")


class VisionDraftOut(BaseModel):
    status: str = Field(description="`ok` / `unavailable` / `failed`")
    reason: str | None = Field(
        default=None,
        description="不可用或失败的原因码（与推荐接口同一套枚举）",
    )
    message: str | None = Field(default=None, description="给用户看的一句话")
    draft: ItemDraftOut | None = Field(default=None, description="只在 `status=ok` 时有值")
    model: ModelUsageOut | None = None

