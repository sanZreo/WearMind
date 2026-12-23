"""识别草稿路由（Phase 9）。

四个端点，都不创建衣物：

| 端点 | 作用 |
|---|---|
| `GET /drafts/capability` | 能不能识别；不能的话**为什么**（前端据此禁用按钮并显示原因） |
| `POST /drafts` | 文本 → 草稿（关键词推测类别/颜色，标 uncertain） |
| `POST /drafts/images` | 上传一张**临时**图片（识别用，24h 过期，服务端清理） |
| `POST /drafts/recognize` | 用临时资产识别 → 草稿（不落库、不写偏好） |

## 图片只来自"当前用户有权访问的资产"

这里没有任何"帮我读这个路径/这个 URL"的入口。上传走 multipart，字节经
`normalize_image` 解码重编码后由存储层生成随机键；识别时只用 `asset_id` 查
**自己的、未过期的**资产。路径语义从未离开服务端。

## 为什么 `unavailable` 是 200 而不是 4xx

"没配置视觉模型"是默认状态，不是错误。返回 200 + `status=unavailable` 让前端
像处理"这次没识别出来"一样处理它：保住用户已填的内容，继续手动录入。
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, File, UploadFile, status

from app.api.deps import DraftServiceDep, ImageStorageDep, require_csrf, require_origin
from app.api.v1.schemas.item_draft import (
    DraftAssetOut,
    DraftCapabilityOut,
    DraftFromImageRequest,
    DraftFromTextRequest,
    FieldConfidenceOut,
    ItemDraftOut,
    VisionDraftOut,
)
from app.api.v1.schemas.recommendation import ModelUsageOut
from app.core.config import get_settings
from app.core.errors import NotFoundError
from app.services.draft_service import DraftAssetNotFound
from app.services.image_pipeline import normalize_image
from app.services.item_draft import ItemDraft, draft_from_text

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/drafts", tags=["drafts"])

_ASSET_NOT_FOUND_CODE = "draft_asset_not_found"
_ASSET_NOT_FOUND_MESSAGE = "图片资产不存在或已过期"


def _asset_not_found() -> NotFoundError:
    # 不存在 / 不属于我 / 已过期 / 文件丢失，**四者同一个 404**：
    # 区分它们等于告诉攻击者"这个 asset_id 存在，只是不属于你"。
    return NotFoundError(_ASSET_NOT_FOUND_MESSAGE, code=_ASSET_NOT_FOUND_CODE)


def _draft_out(draft: ItemDraft) -> ItemDraftOut:
    return ItemDraftOut(
        origin=draft.origin,
        name=draft.name,
        category=draft.category,
        color=draft.color,
        confidence=FieldConfidenceOut(
            name=draft.name_confidence,
            category=draft.category_confidence,
            color=draft.color_confidence,
        ),
        uncertain_fields=list(draft.uncertain_fields),
        notes=list(draft.notes),
    )


@router.get(
    "/capability",
    response_model=DraftCapabilityOut,
    summary="识别能力",
    description=(
        "当前是否具备视觉识别能力。判定只看**能力声明与配置**，不看模型名。\n\n"
        "`fake=true` 表示结果来自测试适配器，界面必须标注「测试数据」。"
    ),
)
def read_capability(service: DraftServiceDep) -> DraftCapabilityOut:
    settings = get_settings()
    capability = service.capability()
    return DraftCapabilityOut(
        available=capability.available,
        provider=capability.provider,
        provider_label=capability.provider_label,
        model=capability.model,
        fake=capability.fake,
        reason=capability.reason,
        reason_code=capability.reason_code,
        vision_verified=capability.vision_verified,
        billing=capability.billing,
        max_asset_bytes=settings.max_upload_bytes,
        asset_ttl_hours=settings.draft_image_ttl_hours,
    )


@router.post(
    "",
    response_model=ItemDraftOut,
    status_code=status.HTTP_200_OK,
    summary="从一句话生成草稿",
    description=(
        "把一句话拆成「名称 / 类别 / 颜色」。类别与颜色来自**关键词表**，"
        "因此标为 `uncertain`；用户已选定的字段不会被推测覆盖。\n\n"
        "**不创建衣物、不写偏好**，只是给用户改的中间态。"
    ),
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
def create_text_draft(payload: DraftFromTextRequest) -> ItemDraftOut:
    return _draft_out(
        draft_from_text(
            payload.description,
            category=payload.category,
            color=payload.color,
        )
    )


@router.post(
    "/images",
    response_model=DraftAssetOut,
    status_code=status.HTTP_201_CREATED,
    summary="上传识别用的临时图片",
    description=(
        "上传一张临时图片用于识别。**它不是衣物图片**：不挂在任何衣物上，"
        "在 `DRAFT_IMAGE_TTL_HOURS`（默认 24 小时）后失效，由服务端清理。\n\n"
        "只接受 JPEG / PNG，以解码结果为准；超过 `MAX_UPLOAD_BYTES` 返回 413。"
    ),
    responses={
        413: {"description": "文件过大"},
        415: {"description": "不是 JPEG / PNG"},
        422: {"description": "图片无法解码，或尺寸/像素数越界"},
    },
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
async def upload_draft_image(
    file: Annotated[UploadFile, File(description="图片文件（JPEG / PNG）")],
    service: DraftServiceDep,
    storage: ImageStorageDep,
) -> DraftAssetOut:
    settings = get_settings()
    # 多读 1 字节就能判断"超没超"，不把整个请求体塞进内存
    data = await file.read(settings.max_upload_bytes + 1)
    await file.close()

    normalized = normalize_image(
        data,
        max_bytes=settings.max_upload_bytes,
        max_side=settings.max_image_side,
        max_pixels=settings.max_image_pixels,
    )

    asset = service.store_asset(normalized)
    return DraftAssetOut(
        asset_id=asset.id,
        expires_at=asset.expires_at,
        content_type=asset.content_type,
        byte_size=asset.byte_size,
        width=asset.width,
        height=asset.height,
    )


@router.post(
    "/recognize",
    response_model=VisionDraftOut,
    summary="识别一张临时图片，返回草稿",
    description=(
        "对**自己的、未过期的**临时资产做一次识别。\n\n"
        "- 未配置视觉能力 → `status=unavailable`，附原因；用户可继续手动填写；\n"
        "- 识别成功 → `status=ok` + 草稿（`origin` 标明来源，`fake` 必须在界面标「测试数据」）；\n"
        "- 超时/限流/输出不合法 → `status=failed` + 原因码。\n\n"
        "**识别不创建衣物、不修改偏好**；保存由用户点「保存」走 `POST /items`。"
    ),
    responses={404: {"description": "资产不存在、不属于当前用户或已过期"}},
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
def recognize_draft(payload: DraftFromImageRequest, service: DraftServiceDep) -> VisionDraftOut:
    try:
        outcome = service.recognize(payload.asset_id)
    except DraftAssetNotFound:
        raise _asset_not_found() from None

    return VisionDraftOut(
        status=outcome.status,
        reason=outcome.reason.value if outcome.reason else None,
        message=outcome.message,
        draft=_draft_out(outcome.draft) if outcome.draft is not None else None,
        model=(
            ModelUsageOut(
                provider=outcome.model.provider,
                provider_label=outcome.model.label,
                model=outcome.model.model,
                fake=outcome.model.fake,
                latency_ms=outcome.model.latency_ms,
                billing=outcome.model.billing,
                prompt_tokens=outcome.model.prompt_tokens,
                completion_tokens=outcome.model.completion_tokens,
            )
            if outcome.model is not None
            else None
        ),
    )


__all__ = ["router"]
