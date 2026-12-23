"""自助账号删除的**受理**部分（Phase 19）。

真正的删除由 Worker 执行（`wearmind_worker.cleanup.run_account_deletions`）。
这里只做三件事，且必须在**同一个事务**里：

1. 密码确认（路由层先做）之后，拿管理锁并**在锁内重读**当前用户 ——
   "请求进来时还是管理员"不算数，"锁内此刻仍是管理员"才算。
2. 最后一个有效管理员**不许删自己**：必须先把管理员交给另一个人。
3. 锁定账号（`deletion_pending`）+ 撤销全部会话 + 建删除任务。

## 为什么立即锁定而不是等 Worker

删除是异步的（要删文件、要能重试），但"账号已注销"这件事不能有窗口期：
受理那一刻起，旧会话必须失效、新登录必须被拒。否则用户会以为"我删了，
怎么还能登进去"，而这段时间里的写入又会变成新的待删数据。

## 为什么密码确认在锁之前

密码校验是昂贵的 Argon2 运算，放在全局管理锁里会拖住所有管理写操作。
它也不需要锁：确认的是"这个人知道自己的密码"，与"管理员集合"无关。
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from app.core.errors import AccountDeletionConflict, NotFoundError
from app.core.user_context import UserContext
from app.models.admin_audit import AdminAuditLog
from app.models.data_lifecycle import AccountDeletionJob
from app.models.enums import AdminAction, AdminAuditResult, DeletionState, UserRole, UserStatus
from app.models.user import User
from app.models.user_model import UserModelConfig
from app.services import model_routing, session_service
from app.services.admin_service import ADMIN_LOCK_KEY, confirm_actor_password


def _active_admin_count(db: DbSession) -> int:
    return db.execute(
        select(func.count())
        .select_from(User)
        .where(User.role == UserRole.admin.value, User.status == UserStatus.active.value)
    ).scalar_one()


def request_deletion(
    db: DbSession,
    *,
    ctx: UserContext,
    password: str,
    request_id: str | None = None,
) -> AccountDeletionJob:
    """受理一次自助删号。**会 commit**。

    Raises:
        PasswordConfirmationFailed: 403，密码不对（会话本身仍然有效）。
        AccountDeletionConflict: 409，最后一个有效管理员。
        NotFoundError: 404，用户已不存在（理论不可达，防御性）。
    """
    confirm_actor_password(db, user_id=ctx.user_id, password=password)

    # 与管理写操作共用同一把咨询锁：受保护的是"至少剩一个 active admin"这个
    # 全局不变量，行锁锁不住"还没被选中的另一个管理员"。
    db.execute(select(func.pg_advisory_xact_lock(ADMIN_LOCK_KEY)))

    user = db.get(User, ctx.user_id, populate_existing=True)
    if user is None:
        raise NotFoundError("找不到这个账号")

    if user.status == UserStatus.deletion_pending.value:
        # 正常路径不可达（会话已撤销）；重放时返回已有任务，不重复建。
        existing = db.execute(
            select(AccountDeletionJob).where(AccountDeletionJob.user_id == user.id)
        ).scalar_one_or_none()
        if existing is not None:
            return existing

    if user.role == UserRole.admin.value and _active_admin_count(db) <= 1:
        # 被拒绝的尝试也要留痕：只记 public_id 快照与结果，不记邮箱或内容。
        # 先提交这一行再抛 —— 抛异常会让请求级事务回滚，审计也会跟着消失。
        db.add(
            AdminAuditLog(
                actor_user_id=user.id,
                actor_public_id=str(user.public_id),
                action=AdminAction.account_delete.value,
                target_user_id=user.id,
                target_public_id=str(user.public_id),
                result=AdminAuditResult.denied.value,
                request_id=request_id,
            )
        )
        db.commit()
        raise AccountDeletionConflict(
            "你是当前唯一的管理员。请先把管理员角色交给另一个账号，再删除本账号。"
        )

    now = datetime.now(UTC)
    user.status = UserStatus.deletion_pending.value
    user.disabled_at = now
    user.deletion_requested_at = now

    session_service.revoke_all_sessions(db, user_id=user.id, reason="account_deletion")

    # 提交前先取出配置 id（提交后还在，但这里只读 id、不读密文）。
    config_ids = [
        int(config_id)
        for config_id in db.execute(
            select(UserModelConfig.id).where(UserModelConfig.user_id == user.id)
        ).scalars()
    ]

    job = AccountDeletionJob(
        user_id=user.id,
        user_public_id=user.public_id,
        state=DeletionState.pending.value,
        requested_at=now,
        next_attempt_at=now,
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    # 缓存淘汰放在提交之后：事务回滚时配置还在，缓存也不该先被清空。
    # 这里只清进程内客户端缓存，**不会**用用户 Key 发任何清理请求。
    for config_id in config_ids:
        model_routing.invalidate(config_id)

    _ = request_id  # 由调用方记录请求关联；任务表本身不需要它
    return job


def deletion_job_for(db: DbSession, *, user_id: int) -> AccountDeletionJob | None:
    return db.execute(
        select(AccountDeletionJob)
        .where(AccountDeletionJob.user_id == user_id)
        .order_by(AccountDeletionJob.id.desc())
        .limit(1)
    ).scalar_one_or_none()


__all__ = ["deletion_job_for", "request_deletion"]
