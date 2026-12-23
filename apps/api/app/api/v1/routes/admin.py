"""管理路由（Phase 16）。前缀 `/admin`，**每个端点都独立校验管理员**。

## 授权形状

    GET  → [require_admin]（身份由 UserContextDep 解析，无会话即 401）
    PUT/POST → [require_origin, require_authenticated_session, require_admin,
                require_csrf, enforce_admin_write_limit]

顺序不是随手排的：

1. `Origin` 在最前：写请求的来源校验与身份无关，缺它就该 403，不必先查库。
2. `require_authenticated_session` 在 `require_admin` 之前：没有会话必须是 401，
   不能因为"开发身份没有会话"就把它当成"权限不足"（403 会让前端跳错页面）。
3. `require_admin` 在 `require_csrf` 之前：先确定"能不能做"，再谈"令牌对不对"。
   反过来的话，普通用户会先收到 CSRF 的 403，把一条"你没权限"的事实
   伪装成一个"配置问题"。
4. 限流最后：管理动作先授权、后计量。

## 事务

本文件**没有一行 `commit`**：每个写用例的事务所有权在 `admin_service`
（状态变更 + 撤销会话 + 审计同一事务）。路由只负责取参数、做密码确认、返回。

## 密码确认放在路由层

`confirm_actor_password` 在**调服务之前**执行：确认失败时不应该已经动过任何状态，
也不应该在事务里留下一次需要回滚的写。它失败抛的是 403（不是 401）—— 会话是好的，
只是这个动作需要本人再证明一次。

## 明确没有的端点

没有代登录、没有改角色、没有硬删除、没有读他人衣物/图片/偏好/穿搭/模型内容、
没有执行命令或在线改密钥。这些不是"还没做"，是**不做**（见 `docs/design/phase16-admin.md` §2）。
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import (
    SessionDep,
    UserContextDep,
    enforce_admin_write_limit,
    require_admin,
    require_authenticated_session,
    require_csrf,
    require_origin,
)
from app.api.v1.schemas.admin import (
    AdminCountsOut,
    AdminUserListOut,
    AdminUserOut,
    AuditEntryOut,
    AuditListOut,
    CleanupCountsOut,
    ConfirmRequest,
    DatabaseHealthOut,
    OverviewOut,
    RegistrationOut,
    RegistrationUpdateRequest,
    RevokeSessionsOut,
    UserStatusOut,
    WorkerRunOut,
)
from app.api.v1.schemas.models import (
    AdminProviderCreateIn,
    AdminProviderListOut,
    AdminProviderOut,
    AdminProviderUpdateIn,
    PublicModelIn,
    PublicModelOut,
)
from app.core.errors import NotFoundError
from app.core.logging import get_request_id
from app.models.enums import AdminAction
from app.services import admin_service, model_catalog_service, settings_service

router = APIRouter(prefix="/admin", tags=["admin"])

#: 写操作共用的依赖链（顺序见模块 docstring）。抽成常量是为了让"漏挂一层"
#: 在 diff 里一眼可见：新增写端点只要引用它，不必逐条抄。
_WRITE_GUARDS = [
    Depends(require_origin),
    Depends(require_authenticated_session),
    Depends(require_admin),
    Depends(require_csrf),
    Depends(enforce_admin_write_limit),
]

#: 只读端点只需要"是管理员"。401 由 `UserContextDep` 给出。
_READ_GUARDS = [Depends(require_admin)]


def _no_store(response: Response) -> None:
    """管理面响应一律不进共享缓存（与认证端点同一条约定）。

    这些响应含用户标识与状态。若被代理缓存并按 URL 命中，A 管理员看到 B 管理员的
    页面内容就是一次越权 —— 哪怕内容本身"不敏感"。
    """
    response.headers["Cache-Control"] = "no-store"


@router.get(
    "/overview",
    response_model=OverviewOut,
    summary="运行概览（只读）",
    description=(
        "返回数据库健康、用户计数、清理队列的 pending/dead 计数与最近 5 条 Worker 任务。\n\n"
        "**不返回**原始日志、SQL、配置值或服务器路径。"
    ),
    responses={401: {"description": "无有效会话"}, 403: {"description": "非管理员"}},
    dependencies=_READ_GUARDS,
)
def overview(ctx: UserContextDep, session: SessionDep, response: Response) -> OverviewOut:
    _no_store(response)
    data = admin_service.overview(session)
    return OverviewOut(
        database=DatabaseHealthOut(
            state=data.database_state, latency_ms=data.database_latency_ms
        ),
        users=AdminCountsOut(
            total=data.users_total, active=data.active_users, admins=data.active_admins
        ),
        cleanup=CleanupCountsOut(pending=data.cleanup_pending, dead=data.cleanup_dead),
        recent_runs=[
            WorkerRunOut(
                task=run.task,
                status=run.status,
                started_at=run.started_at,
                duration_ms=run.duration_ms,
                error_class=run.error_class,
                counts={key: int(value) for key, value in (run.counts or {}).items()},
            )
            for run in data.recent_runs
        ],
    )


@router.get(
    "/users",
    response_model=AdminUserListOut,
    summary="用户列表（分页 + 有限搜索）",
    description=(
        "`q` 只匹配展示名（包含）与 `public_id` 前缀；**不搜邮箱** —— 那会把"
        "「某个地址是否注册过」变成一个可查询接口。\n\n"
        "返回字段仅：`public_id`、展示名、打码邮箱、角色、状态、创建时间、最近活跃时间。"
    ),
    responses={401: {"description": "无有效会话"}, 403: {"description": "非管理员"}},
    dependencies=_READ_GUARDS,
)
def list_users(
    ctx: UserContextDep,
    session: SessionDep,
    response: Response,
    q: Annotated[str | None, Query(max_length=64, description="展示名包含 / public_id 前缀")] = None,
    limit: Annotated[int, Query(ge=1, le=admin_service.USER_PAGE_MAX)] = admin_service.USER_PAGE_DEFAULT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AdminUserListOut:
    _no_store(response)
    page = admin_service.list_users(session, query=q, limit=limit, offset=offset)
    return AdminUserListOut(
        items=[
            AdminUserOut(
                public_id=row.public_id,
                display_name=row.display_name,
                email_masked=row.email_masked,
                role=row.role,  # type: ignore[arg-type]
                status=row.status,  # type: ignore[arg-type]
                created_at=row.created_at,
                last_seen_at=row.last_seen_at,
            )
            for row in page.items
        ],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/users/{public_id}/disable",
    response_model=UserStatusOut,
    summary="停用账号并撤销其全部会话",
    description=(
        "停用后：该用户**已有会话立即失效**（下一个请求即 401）、无法再登录；"
        "业务数据（衣物、图片、穿搭、偏好）**全部保留**。\n\n"
        "保护规则：不能停用自己；不能停用最后一个有效管理员（409）。\n\n"
        "需要 `confirm_password`（近期密码确认）、`Origin` 与 `X-CSRF-Token`。"
    ),
    responses={
        401: {"description": "无有效会话"},
        403: {"description": "非管理员 / 密码确认失败 / CSRF 失败"},
        404: {"description": "目标用户不存在"},
        409: {"description": "停用自己或最后一个有效管理员"},
    },
    dependencies=_WRITE_GUARDS,
)
def disable_user(
    public_id: str,
    payload: ConfirmRequest,
    ctx: UserContextDep,
    session: SessionDep,
    response: Response,
) -> UserStatusOut:
    _no_store(response)
    target_id = _parse_public_id(public_id)
    admin_service.confirm_actor_password_or_deny(
        session,
        actor=ctx,
        action=AdminAction.user_disable,
        password=payload.confirm_password,
        target_public_id=target_id,
        request_id=get_request_id(),
    )
    revoked = admin_service.disable_user(
        session, actor=ctx, target_public_id=target_id, request_id=get_request_id()
    )
    return UserStatusOut(public_id=target_id, status="disabled", revoked_sessions=revoked)


@router.post(
    "/users/{public_id}/enable",
    response_model=UserStatusOut,
    summary="恢复账号",
    description=(
        "恢复后可以重新登录，但**已撤销的会话不会复活** —— 需要重新输密码。\n\n"
        "同样需要 `confirm_password`：恢复一个被停用的账号是提权性质的动作。"
    ),
    responses={
        401: {"description": "无有效会话"},
        403: {"description": "非管理员 / 密码确认失败"},
        404: {"description": "目标用户不存在"},
    },
    dependencies=_WRITE_GUARDS,
)
def enable_user(
    public_id: str,
    payload: ConfirmRequest,
    ctx: UserContextDep,
    session: SessionDep,
    response: Response,
) -> UserStatusOut:
    _no_store(response)
    target_id = _parse_public_id(public_id)
    admin_service.confirm_actor_password_or_deny(
        session,
        actor=ctx,
        action=AdminAction.user_enable,
        password=payload.confirm_password,
        target_public_id=target_id,
        request_id=get_request_id(),
    )
    admin_service.enable_user(
        session, actor=ctx, target_public_id=target_id, request_id=get_request_id()
    )
    return UserStatusOut(public_id=target_id, status="active", revoked_sessions=0)


@router.post(
    "/users/{public_id}/revoke-sessions",
    response_model=RevokeSessionsOut,
    summary="撤销目标用户的全部会话",
    description=(
        "只踢下线，**不改账号状态**。目标用户可以立刻重新登录。\n\n"
        "`revoked_sessions` 是实际撤销条数（重复调用会是 0，不是错误）。"
    ),
    responses={
        401: {"description": "无有效会话"},
        403: {"description": "非管理员 / 密码确认失败"},
        404: {"description": "目标用户不存在"},
    },
    dependencies=_WRITE_GUARDS,
)
def revoke_user_sessions(
    public_id: str,
    payload: ConfirmRequest,
    ctx: UserContextDep,
    session: SessionDep,
    response: Response,
) -> RevokeSessionsOut:
    _no_store(response)
    target_id = _parse_public_id(public_id)
    admin_service.confirm_actor_password_or_deny(
        session,
        actor=ctx,
        action=AdminAction.user_revoke_sessions,
        password=payload.confirm_password,
        target_public_id=target_id,
        request_id=get_request_id(),
    )
    revoked = admin_service.revoke_user_sessions(
        session, actor=ctx, target_public_id=target_id, request_id=get_request_id()
    )
    return RevokeSessionsOut(public_id=target_id, revoked_sessions=revoked)


@router.get(
    "/registration",
    response_model=RegistrationOut,
    summary="读取注册开关",
    dependencies=_READ_GUARDS,
)
def read_registration(ctx: UserContextDep, session: SessionDep, response: Response) -> RegistrationOut:
    _no_store(response)
    return RegistrationOut(open=settings_service.is_registration_open(session))


@router.put(
    "/registration",
    response_model=RegistrationOut,
    summary="修改注册开关",
    description=(
        "关闭后**直接调用注册 API 也会失败**（403 `registration_closed`），前端隐藏入口不算数。\n\n"
        "需要 `confirm_password` + `Origin` + `X-CSRF-Token`，写入审计。"
    ),
    responses={
        401: {"description": "无有效会话"},
        403: {"description": "非管理员 / 密码确认失败"},
    },
    dependencies=_WRITE_GUARDS,
    status_code=status.HTTP_200_OK,
)
def update_registration(
    payload: RegistrationUpdateRequest,
    ctx: UserContextDep,
    session: SessionDep,
    response: Response,
) -> RegistrationOut:
    _no_store(response)
    admin_service.confirm_actor_password_or_deny(
        session,
        actor=ctx,
        action=(
            AdminAction.registration_open if payload.open else AdminAction.registration_close
        ),
        password=payload.confirm_password,
        request_id=get_request_id(),
    )
    value = admin_service.set_registration_open(
        session, actor=ctx, open_=payload.open, request_id=get_request_id()
    )
    return RegistrationOut(open=value)


@router.get(
    "/audit",
    response_model=AuditListOut,
    summary="最近的管理操作审计",
    description=(
        "按时间倒序，默认 50 条、上限 200 条。\n\n"
        "字段只有操作者/目标的 `public_id` 快照、动作、结果、异常**类名**与请求 ID —— "
        "不含邮箱、密码、令牌、UA、IP 或被操作对象的任何内容。"
    ),
    responses={401: {"description": "无有效会话"}, 403: {"description": "非管理员"}},
    dependencies=_READ_GUARDS,
)
def list_audit(
    ctx: UserContextDep,
    session: SessionDep,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=admin_service.AUDIT_PAGE_MAX)] = admin_service.AUDIT_PAGE_DEFAULT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AuditListOut:
    _no_store(response)
    rows = admin_service.list_audit(session, limit=limit, offset=offset)
    return AuditListOut(
        items=[
            AuditEntryOut(
                created_at=row.created_at,
                actor_public_id=row.actor_public_id,
                action=row.action,
                target_public_id=row.target_public_id,
                result=row.result,  # type: ignore[arg-type]
                error_class=row.error_class,
                request_id=row.request_id,
            )
            for row in rows
        ],
        limit=limit,
        offset=offset,
    )


def _parse_public_id(raw: str) -> uuid.UUID:
    """路径里的 `public_id` 必须是合法 UUID；否则 404（不是 422）。

    为什么是 404：非法 UUID 与"这个用户不存在"对管理员是同一件事（都找不到目标），
    而把它报成 422 会让"路径格式校验"变成一条额外的信息通道。FastAPI 的路径参数
    这里刻意用 `str` 接收，就是为了把这两种情况收敛到同一个响应。
    """
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise NotFoundError("用户不存在") from None


# ---------------------------------------------------------------------------
# 模型供应商目录（Phase 17 补充；BYOK 收口后带完整守卫）
#
# 这一组只碰目录：`model_providers` / `model_catalog`。**没有**任何读取
# `user_model_configs` 的端点 —— 管理员看不到别人的 Key，不是靠 UI 隐藏，
# 而是这里没有那扇门。
#
# 写操作与用户管理同一套保护：_WRITE_GUARDS（Origin/会话/管理员/CSRF/限流）
# + 密码确认 + 锁后权限复核 + `ok` 审计（操作者/目标 slug/结果）。
# 审计**不记** base_url 与其参数，只记 slug。
# ---------------------------------------------------------------------------


def _provider_out(item: model_catalog_service.ProviderWithModels) -> AdminProviderOut:
    provider = item.provider
    return AdminProviderOut(
        id=provider.id,
        slug=provider.slug,
        display_name=provider.display_name,
        protocol=provider.protocol,
        base_url=provider.base_url,
        enabled=provider.enabled,
        allow_personal_key=provider.allow_personal_key,
        is_local_service=provider.is_local_service,
        note=provider.note,
        models=[
            {
                "id": entry.id,
                "model_key": entry.model_key,
                "display_name": entry.display_name,
                "supports_vision": entry.supports_vision,
                "enabled": entry.enabled,
            }
            for entry in item.models
        ],
    )


@router.get(
    "/model-providers",
    response_model=AdminProviderListOut,
    summary="模型供应商目录（管理员）",
    description="只含端点与模型清单；**不含**任何用户的 Key 或配置。",
    responses={401: {"description": "无有效会话"}, 403: {"description": "非管理员"}},
    dependencies=_READ_GUARDS,
)
def list_model_providers(
    ctx: UserContextDep, session: SessionDep, response: Response
) -> AdminProviderListOut:
    _no_store(response)
    return AdminProviderListOut(
        providers=[_provider_out(item) for item in model_catalog_service.list_providers(session)],
        public_model_enabled=settings_service.is_public_model_enabled(session),
    )


@router.post(
    "/model-providers",
    response_model=AdminProviderOut,
    status_code=status.HTTP_201_CREATED,
    summary="新增模型供应商（管理员）",
    description=(
        "需要 `confirm_password`（近期密码确认）。HTTP 端点必须标记"
        "`is_local_service`（本机/内网服务）才能登记；个人 Key 仍只支持 HTTPS，"
        "本机 HTTP 端点不接受个人 Key。"
    ),
    dependencies=_WRITE_GUARDS,
)
def create_model_provider(
    payload: AdminProviderCreateIn,
    ctx: UserContextDep,
    session: SessionDep,
    response: Response,
) -> AdminProviderOut:
    _no_store(response)
    admin_service.confirm_actor_password_or_deny(
        session,
        actor=ctx,
        action=AdminAction.model_provider_create,
        password=payload.confirm_password,
        request_id=get_request_id(),
    )
    admin_service.guard_catalog_write(
        session, actor=ctx, action=AdminAction.model_provider_create, request_id=get_request_id()
    )
    provider = model_catalog_service.create_provider(
        session,
        slug=payload.slug,
        display_name=payload.display_name,
        base_url=payload.base_url,
        is_local_service=payload.is_local_service,
        note=payload.note,
    )
    admin_service.write_provider_audit(
        session,
        actor=ctx,
        action=AdminAction.model_provider_create,
        provider_slug=provider.slug,
        request_id=get_request_id(),
    )
    session.commit()
    return _provider_out(
        model_catalog_service.ProviderWithModels(provider=provider, models=())
    )


@router.put(
    "/model-providers/{provider_id}",
    response_model=AdminProviderOut,
    summary="修改供应商或整份替换其模型清单（管理员）",
    description=(
        "需要 `confirm_password`（近期密码确认）。\n\n"
        "`models` 给了就整份替换：清单里没有的模型转**停用**，不删除 —— "
        "删除会让指向它的个人配置悬空。\n\n"
        "**地址锁**：已被个人配置引用的端点不允许原地更换 `base_url` —— "
        "那等于把用户的 Key 静默改发到另一个主机。换地址请新建端点。"
    ),
    dependencies=_WRITE_GUARDS,
)
def update_model_provider(
    provider_id: int,
    payload: AdminProviderUpdateIn,
    ctx: UserContextDep,
    session: SessionDep,
    response: Response,
) -> AdminProviderOut:
    _no_store(response)
    # 先取目标：不存在就是 404，不消耗一次密码确认
    existing = model_catalog_service.get_provider(session, provider_id)
    admin_service.confirm_actor_password_or_deny(
        session,
        actor=ctx,
        action=AdminAction.model_provider_update,
        password=payload.confirm_password,
        request_id=get_request_id(),
    )
    admin_service.guard_catalog_write(
        session, actor=ctx, action=AdminAction.model_provider_update, request_id=get_request_id()
    )
    provider = model_catalog_service.update_provider(
        session,
        provider_id,
        display_name=payload.display_name,
        base_url=payload.base_url,
        enabled=payload.enabled,
        allow_personal_key=payload.allow_personal_key,
        is_local_service=payload.is_local_service,
        note=payload.note,
    )
    admin_service.write_provider_audit(
        session,
        actor=ctx,
        action=AdminAction.model_provider_update,
        provider_slug=existing.slug,
        request_id=get_request_id(),
    )
    if payload.models is not None:
        models = model_catalog_service.replace_models(
            session,
            provider_id,
            [
                (entry.model_key, entry.display_name, entry.supports_vision, entry.enabled)
                for entry in payload.models
            ],
        )
        session.commit()
        return _provider_out(
            model_catalog_service.ProviderWithModels(provider=provider, models=models)
        )
    session.commit()
    return _provider_out(
        model_catalog_service.ProviderWithModels(
            provider=provider,
            models=tuple(model_catalog_service.models_of(session, provider.id)),
        )
    )


@router.put(
    "/public-model",
    response_model=PublicModelOut,
    summary="允许 / 禁止用户选择公共模型（管理员）",
    description="关闭后，用户即使此前选了公共模型也会退回规则结果，不会静默改用自己的 Key。",
    dependencies=_WRITE_GUARDS,
)
def update_public_model(
    payload: PublicModelIn, ctx: UserContextDep, session: SessionDep, response: Response
) -> PublicModelOut:
    _no_store(response)
    settings_service.set_public_model_enabled(
        session, enabled=payload.enabled, actor_user_id=ctx.user_id
    )
    session.commit()
    return PublicModelOut(enabled=payload.enabled)
