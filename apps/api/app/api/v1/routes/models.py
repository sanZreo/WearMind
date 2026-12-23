"""个人模型（BYOK）接口：目录、我的配置、选择、测试连接。

## 权限形状

全部端点都要求**已登录**（`require_authenticated_session`），写操作另外要求
`Origin` 与 CSRF 令牌 —— 与顾问、衣柜等写接口同一套。没有管理员例外：
管理员调用这些接口时看到的也只是**自己**的配置（`user_id` 过滤在服务层）。

## 密钥在协议里的位置

只出现在 `POST/PATCH` 的请求体里。响应模型 `ConfigOut` 没有密钥字段，
测试连接只回状态与错误类别。前端提交后立刻清空输入框（见设置页）。
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, File, Response, UploadFile, status
from sqlalchemy.orm import Session as DbSession

from app.api.deps import (
    SessionDep,
    UserContextDep,
    enforce_model_test_limit,
    require_authenticated_session,
    require_csrf,
    require_origin,
)
from app.api.v1.schemas.models import (
    CatalogModelOut,
    CatalogProviderOut,
    ConfigCreateIn,
    ConfigOut,
    ConfigUpdateIn,
    EffectiveOut,
    ModelsOverviewOut,
    SelectionIn,
    SelectionSideOut,
    TestResultOut,
)
from app.core.config import get_settings
from app.models.model_catalog import ModelProvider
from app.models.user_model import UserModelConfig
from app.services import model_catalog_service, model_routing, user_model_service
from app.services.image_pipeline import normalize_image

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/models", tags=["models"])

_READ_GUARDS = [Depends(require_authenticated_session)]
_WRITE_GUARDS = [
    Depends(require_authenticated_session),
    Depends(require_origin),
    Depends(require_csrf),
]


def _to_out(db: DbSession, config: UserModelConfig) -> ConfigOut:
    provider = db.get(ModelProvider, config.provider_id)
    entry = model_catalog_service.find_entry(db, config.provider_id, config.model_key)
    return ConfigOut(
        id=config.id,
        display_name=config.display_name,
        provider_id=config.provider_id,
        provider_name=provider.display_name if provider else "（已删除）",
        model_key=config.model_key,
        model_display_name=entry.display_name if entry else config.model_key,
        enabled=config.enabled,
        vision_verified=config.vision_verified,
        last_test_at=config.last_test_at,
        last_test_status=config.last_test_status,
        last_test_error_class=config.last_test_error_class,
        created_at=config.created_at,
        updated_at=config.updated_at,
    )


def _selection_out(db, ctx) -> SelectionIn:
    selection = user_model_service.get_selection(db, ctx)
    if selection is None:
        return SelectionIn(
            text={"source": "none", "config_id": None},
            vision={"source": "none", "config_id": None},
        )
    return SelectionIn(
        text={"source": selection.text_source, "config_id": selection.text_config_id},
        vision={"source": selection.vision_source, "config_id": selection.vision_config_id},
    )


def _effective(db, ctx) -> EffectiveOut:
    data = model_routing.describe(db, ctx, get_settings())
    return EffectiveOut(
        text=SelectionSideOut(**data["text"]),  # type: ignore[arg-type]
        vision=SelectionSideOut(**data["vision"]),  # type: ignore[arg-type]
        public_available=bool(data["public_available"]),
        personal_keys_enabled=bool(data["personal_keys_enabled"]),
    )


@router.get(
    "",
    response_model=ModelsOverviewOut,
    summary="模型总览：可绑定的端点、我的配置、当前选择",
    dependencies=_READ_GUARDS,
)
def read_overview(ctx: UserContextDep, session: SessionDep, response: Response) -> ModelsOverviewOut:
    response.headers["Cache-Control"] = "no-store"
    providers = [
        CatalogProviderOut(
            id=item.provider.id,
            slug=item.provider.slug,
            display_name=item.provider.display_name,
            base_url=item.provider.base_url,
            models=[
                CatalogModelOut(
                    id=entry.id,
                    model_key=entry.model_key,
                    display_name=entry.display_name,
                    supports_vision=entry.supports_vision,
                )
                for entry in item.models
            ],
        )
        for item in model_catalog_service.list_selectable(session)
    ]
    return ModelsOverviewOut(
        personal_keys_enabled=get_settings().personal_model_keys_enabled,
        providers=providers,
        configs=[_to_out(session, config) for config in user_model_service.list_configs(session, ctx)],
        selection=_selection_out(session, ctx),
        effective=_effective(session, ctx),
    )


@router.post(
    "/configs",
    response_model=ConfigOut,
    status_code=status.HTTP_201_CREATED,
    summary="添加我的模型配置",
    description="密钥只在请求体里出现一次；服务端加密后入库，响应不回传。",
    dependencies=_WRITE_GUARDS,
)
def create_config(
    payload: ConfigCreateIn, ctx: UserContextDep, session: SessionDep, response: Response
) -> ConfigOut:
    response.headers["Cache-Control"] = "no-store"
    config = user_model_service.create_config(
        session,
        ctx,
        settings=get_settings(),
        provider_id=payload.provider_id,
        model_key=payload.model_key,
        display_name=payload.display_name,
        api_key=payload.api_key,
    )
    session.commit()
    return _to_out(session, config)


@router.patch(
    "/configs/{config_id}",
    response_model=ConfigOut,
    summary="修改我的配置（api_key 留空 = 保留原密钥）",
    dependencies=_WRITE_GUARDS,
)
def update_config(
    config_id: int,
    payload: ConfigUpdateIn,
    ctx: UserContextDep,
    session: SessionDep,
    response: Response,
) -> ConfigOut:
    response.headers["Cache-Control"] = "no-store"
    config = user_model_service.update_config(
        session,
        ctx,
        config_id,
        settings=get_settings(),
        display_name=payload.display_name,
        model_key=payload.model_key,
        api_key=payload.api_key,
        enabled=payload.enabled,
    )
    session.commit()
    model_routing.invalidate_config(config_id)
    return _to_out(session, config)


@router.delete(
    "/configs/{config_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除我的配置（含密钥）",
    description="同时清空引用它的选择与缓存。删除后无法恢复。",
    dependencies=_WRITE_GUARDS,
)
def delete_config(
    config_id: int, ctx: UserContextDep, session: SessionDep, response: Response
) -> Response:
    user_model_service.delete_config(session, ctx, config_id)
    session.commit()
    model_routing.invalidate_config(config_id)
    response.headers["Cache-Control"] = "no-store"
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put(
    "/selection",
    response_model=EffectiveOut,
    summary="选择文本模型与视觉模型",
    dependencies=_WRITE_GUARDS,
)
def put_selection(
    payload: SelectionIn, ctx: UserContextDep, session: SessionDep, response: Response
) -> EffectiveOut:
    response.headers["Cache-Control"] = "no-store"
    user_model_service.set_selection(
        session,
        ctx,
        settings=get_settings(),
        text_source=payload.text.source,
        text_config_id=payload.text.config_id,
        vision_source=payload.vision.source,
        vision_config_id=payload.vision.config_id,
    )
    session.commit()
    return _effective(session, ctx)


@router.post(
    "/configs/{config_id}/test",
    response_model=TestResultOut,
    summary="测试连接（一次有界请求，可能产生费用）",
    description=(
        "只在用户点击时执行：一次请求、`max_tokens=64`、不重试、15 秒上限。\n\n"
        "**文本测试通过不代表能看图** —— 视觉能力要单独用 `/test-vision` 验证。"
    ),
    dependencies=[*_WRITE_GUARDS, Depends(enforce_model_test_limit)],
)
def test_config(
    config_id: int,
    ctx: UserContextDep,
    session: SessionDep,
    response: Response,
) -> TestResultOut:
    response.headers["Cache-Control"] = "no-store"
    outcome = user_model_service.test_text(
        session, ctx, config_id, settings=get_settings()
    )
    session.commit()
    return TestResultOut(
        status=outcome.status,
        provider=outcome.provider_label,
        model=outcome.model,
        latency_ms=outcome.latency_ms,
        error_class=outcome.error_class,
        vision_verified=outcome.vision_verified,
    )


@router.post(
    "/configs/{config_id}/test-vision",
    response_model=TestResultOut,
    summary="测试视觉能力（需要一张你授权使用的图片）",
    description=(
        "图片会先解码重编码（去掉元数据），再以 `data:` URI 发给该配置对应的端点。\n\n"
        "失败时 `vision_verified` 保持 false —— 文本 Key 有效不等于能看图。"
    ),
    dependencies=[*_WRITE_GUARDS, Depends(enforce_model_test_limit)],
)
async def test_vision(
    config_id: int,
    ctx: UserContextDep,
    session: SessionDep,
    response: Response,
    file: Annotated[UploadFile, File(description="测试图片（JPEG / PNG）")],
) -> TestResultOut:
    settings = get_settings()
    data = await file.read(settings.max_upload_bytes + 1)
    await file.close()
    normalized = normalize_image(
        data,
        max_bytes=settings.llm_max_image_bytes,
        max_side=settings.max_image_side,
        max_pixels=settings.max_image_pixels,
    )
    outcome = user_model_service.test_vision(
        session,
        ctx,
        config_id,
        settings=settings,
        image=normalized.data,
        media_type=normalized.content_type,
    )
    session.commit()
    response.headers["Cache-Control"] = "no-store"
    return TestResultOut(
        status=outcome.status,
        provider=outcome.provider_label,
        model=outcome.model,
        latency_ms=outcome.latency_ms,
        error_class=outcome.error_class,
        vision_verified=outcome.vision_verified,
    )

