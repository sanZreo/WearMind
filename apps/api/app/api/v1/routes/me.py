"""本人数据管理路由（Phase 19）。前缀 `/me`。

| 端点 | 作用 | 门 |
|---|---|---|
| `POST /me/export` | 生成一份导出 | Origin + 会话 + CSRF + 密码确认 + 限流 |
| `GET /me/export/latest` | 最近一份导出的状态 | 会话 |
| `GET /me/export/{id}/download` | 下载本人的导出 | 会话 + 归属 + 有效期 |
| `POST /me/deletion` | 受理自助删号 | Origin + 会话 + CSRF + 密码确认 + 限流 |
| `GET /me/deletion` | 删号任务状态 | 会话 |

## 为什么下载不额外发一个令牌

会话 + 归属 + 未过期已经是完整的授权判定；再发一个令牌只会多一个可泄漏的
凭据，且不会让"浏览器带着会话下载"更安全。响应固定 `no-store`，
文件名固定为 `wearmind-export-<时间>.json` —— 不含服务器路径、不含邮箱。

## 为什么失败也写入任务行

界面要能说"上次导出失败（数据量过大）"，而不是静默回到初始态。
失败行没有文件键，不可下载。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Response
from fastapi.responses import FileResponse

from app.api.deps import (
    ExportStorageDep,
    SessionDep,
    UserContextDep,
    enforce_account_delete_limit,
    enforce_export_limit,
    require_authenticated_session,
    require_csrf,
    require_origin,
)
from app.api.v1.schemas.data_lifecycle import (
    DeletionCreateRequest,
    DeletionJobOut,
    ExportCreateRequest,
    ExportJobOut,
)
from app.core.config import get_settings
from app.core.errors import DeletionPaused, NotFoundError
from app.models.data_lifecycle import AccountDeletionJob, DataExportJob
from app.models.user import User
from app.services import account_lifecycle_service, data_export_service
from app.services.admin_service import confirm_actor_password

router = APIRouter(prefix="/me", tags=["me"])

ExportIdPath = Annotated[int, Path(ge=1, description="导出任务 ID")]

_WRITE_GUARDS = [
    Depends(require_origin),
    Depends(require_authenticated_session),
    Depends(require_csrf),
]


def _job_out(job: DataExportJob) -> ExportJobOut:
    state = data_export_service.effective_state(job)
    return ExportJobOut(
        id=job.id,
        state=state,  # type: ignore[arg-type]
        size_bytes=job.size_bytes,
        counts=job.counts or {},
        expires_at=job.expires_at,
        created_at=job.created_at,
        download_filename=(
            data_export_service.download_filename(job)
            if state == "ready"
            else None
        ),
    )


def _deletion_out(job: AccountDeletionJob) -> DeletionJobOut:
    return DeletionJobOut(
        id=job.id,
        state=job.state,  # type: ignore[arg-type]
        requested_at=job.requested_at,
        completed_at=job.completed_at,
    )


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"


@router.post(
    "/export",
    response_model=ExportJobOut,
    status_code=201,
    summary="生成一份本人数据导出",
    description=(
        "需要 `confirm_password`（近期密码确认）。导出包含本人衣物、偏好、穿搭历史、"
        "反馈与个人模型配置的**非秘密元信息**；**不包含图片文件、密码哈希、会话令牌、"
        "API Key 明文或密文、主密钥、管理审计或他人数据**。"
    ),
    dependencies=[*_WRITE_GUARDS, Depends(enforce_export_limit)],
)
def create_export(
    payload: ExportCreateRequest,
    ctx: UserContextDep,
    session: SessionDep,
    storage: ExportStorageDep,
    response: Response,
) -> ExportJobOut:
    _no_store(response)
    confirm_actor_password(session, user_id=ctx.user_id, password=payload.confirm_password)
    user = session.get(User, ctx.user_id)
    if user is None:
        raise NotFoundError("找不到这个账号")
    job = data_export_service.create_export(
        session,
        ctx=ctx,
        user=user,
        storage=storage,
        settings=get_settings(),
    )
    return _job_out(job)


@router.get(
    "/export/latest",
    response_model=ExportJobOut | None,
    summary="最近一份导出的状态",
    dependencies=[Depends(require_authenticated_session)],
)
def latest_export(
    ctx: UserContextDep, session: SessionDep, response: Response
) -> ExportJobOut | None:
    _no_store(response)
    job = data_export_service.latest_for_user(session, user_id=ctx.user_id)
    return _job_out(job) if job is not None else None


@router.get(
    "/export/{export_id}/download",
    summary="下载本人的导出文件",
    description="只有本人的、状态为 ready 且未过期的导出可下载；固定 `no-store`。",
    dependencies=[Depends(require_authenticated_session)],
)
def download_export(
    export_id: ExportIdPath,
    ctx: UserContextDep,
    session: SessionDep,
    storage: ExportStorageDep,
) -> FileResponse:
    job = data_export_service.get_owned(session, ctx=ctx, export_id=export_id)
    path, filename = data_export_service.download_path(job, storage=storage)
    return FileResponse(
        path,
        media_type="application/json",
        filename=filename,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.post(
    "/deletion",
    response_model=DeletionJobOut,
    status_code=202,
    summary="受理自助删号",
    description=(
        "需要 `confirm_password` 且 `confirm` 必须为 `delete_my_account`。"
        "受理即锁定账号并撤销全部会话；数据由后台任务清理，完成后无法恢复。"
        "**最后一个有效管理员会被拒绝**（409），必须先完成管理员交接。\n\n"
        "运维关闭受理开关（`ACCOUNT_DELETION_ENABLED=false`）时返回 "
        "`503 deletion_paused`；已受理的任务不被取消或改写。"
    ),
    responses={
        503: {"description": "删除受理已被运维关闭"},
    },
    dependencies=[*_WRITE_GUARDS, Depends(enforce_account_delete_limit)],
)
def request_deletion(
    payload: DeletionCreateRequest,
    ctx: UserContextDep,
    session: SessionDep,
    response: Response,
) -> DeletionJobOut:
    _no_store(response)
    # 开关放在**密码确认之前**：关闭时不该再做一次昂贵的 Argon2，也不该产生
    # 任何状态变更。它只拦"新的受理"，已受理的任务原样留在表里。
    if not get_settings().account_deletion_enabled:
        raise DeletionPaused()
    job = account_lifecycle_service.request_deletion(
        session, ctx=ctx, password=payload.confirm_password
    )
    return _deletion_out(job)


@router.get(
    "/deletion",
    response_model=DeletionJobOut | None,
    summary="删号任务状态",
    dependencies=[Depends(require_authenticated_session)],
)
def deletion_status(
    ctx: UserContextDep, session: SessionDep, response: Response
) -> DeletionJobOut | None:
    _no_store(response)
    job = account_lifecycle_service.deletion_job_for(session, user_id=ctx.user_id)
    return _deletion_out(job) if job is not None else None
