"""管理用例（Phase 16）：用户查询、停用/恢复、撤销会话、角色授予、运行概览、审计。

## 事务边界（本模块**独占**）

每个写用例自己 `commit()`，路由一行提交都不写（与 `auth_service` 同一条约定）。
写用例内部固定是四步，顺序不可换：

    取咨询锁 → 校验守卫 → 改状态（+ 撤销会话）→ 写审计 → commit

审计与状态**同一个事务**：审计写不进去就整体回滚。理由是"操作发生了却没有痕迹"
比"操作没发生"更难善后 —— 尤其"停用了谁"这种事必须能追溯。

失败分两类，处理方式不同：

| 失败 | 处理 |
|---|---|
| 守卫拒绝（停用自己 / 最后一个管理员 / 目标不存在） | 写一条 `denied` 审计并**提交**，再抛 409/404。拒绝本身也是需要留痕的事件 |
| 服务端异常 | `rollback()` 后尽力补一条 `failed` 审计（独立事务），再抛原件。补审计失败只记日志，绝不覆盖原始异常 |

## 并发：一把全局咨询锁

`pg_advisory_xact_lock(ADMIN_LOCK_KEY)` 保护的是"管理员集合"这个**全局**不变量：

- 不用行锁：`SELECT … FOR UPDATE` 锁不住"还没被选中的那个管理员"，
  A 停用 B 与 C 停用 A 两条事务会各自看到"还有两个管理员"并同时通过；
- 不用每用户一把锁：受保护的不是某一行，而是"至少剩一个 active admin"；
- 用 `_xact_` 版本：随事务结束自动释放，异常路径不需要 `finally` 解锁 ——
  泄漏一把锁会让整个后台永久卡住，且没有任何报错。

代价是管理写操作被串行化。管理面本来就是低频人工操作，这个代价可以接受。

## 不读用户内容

本模块的查询只涉及 `users` / `auth_identities.subject`（打码后返回）/ `sessions`
的时间戳 / `worker_runs` / `cleanup_tombstones` 的计数。**没有任何函数**按
`user_id` 去读衣物、图片、偏好、穿搭或模型输入输出 —— "管理员默认看不到"是由
"没有这条查询路径"保证的，不是由某个 `if` 保证的。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NoReturn

from sqlalchemy import Select, String, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DbSession

from app.core import audit
from app.core.config import get_settings
from app.core.errors import (
    AdminOperationConflict,
    AdminRequired,
    AuthenticationRequired,
    EmailTaken,
    NotFoundError,
    PasswordConfirmationFailed,
)
from app.core.security import (
    dummy_verify,
    hash_password,
    validate_password,
    verify_password,
)
from app.core.user_context import UserContext
from app.models import AuthIdentity, Session, User, WorkerRun
from app.models.admin_audit import AdminAuditLog
from app.models.cleanup_tombstone import CleanupTombstone
from app.models.enums import (
    AdminAction,
    AdminAuditResult,
    CleanupState,
    UserRole,
    UserStatus,
)
from app.services import auth_service, session_service, settings_service

logger = logging.getLogger(__name__)

#: 管理写操作的全局咨询锁键。任意常量，只要全项目只有一处使用。
#: `0x574D4144` 是 "WMAD"（WearMind Admin）的 ASCII。
ADMIN_LOCK_KEY = 0x574D4144

#: 列表默认与上限。上限存在的理由与 `ACTIVE_SESSION_LIMIT` 相同：
#: 一次查询的规模不该由调用方决定。
USER_PAGE_DEFAULT = 20
USER_PAGE_MAX = 100
#: 审计列表默认与上限
AUDIT_PAGE_DEFAULT = 50
AUDIT_PAGE_MAX = 200
#: 概览里"最近任务"取几条
RECENT_RUNS = 5


# ---------------------------------------------------------------------------
# 投影
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AdminUserRow:
    """管理列表的一行。**只有**这几个字段。

    没有 `id`（自增）、没有完整邮箱、没有密码哈希、没有会话、没有内容。
    邮箱打码：管理员需要"确认是这个人"，不需要拿到一个可以拿去撞库的地址。
    """

    public_id: uuid.UUID
    display_name: str | None
    email_masked: str | None
    role: str
    status: str
    created_at: datetime
    last_seen_at: datetime | None


@dataclass(frozen=True)
class UserPage:
    items: list[AdminUserRow]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True)
class WorkerRunSummary:
    task: str
    status: str
    started_at: datetime
    duration_ms: int
    error_class: str | None
    counts: dict[str, Any]


@dataclass(frozen=True)
class Overview:
    database_state: str
    database_latency_ms: float | None
    users_total: int
    active_users: int
    active_admins: int
    cleanup_pending: int
    cleanup_dead: int
    recent_runs: list[WorkerRunSummary]


@dataclass(frozen=True)
class AdminAuditRow:
    created_at: datetime
    actor_public_id: str | None
    action: str
    target_public_id: str | None
    result: str
    error_class: str | None
    request_id: str | None


# ---------------------------------------------------------------------------
# 查询（只读）
# ---------------------------------------------------------------------------


def get_user_by_public_id(db: DbSession, public_id: uuid.UUID) -> User | None:
    return db.execute(select(User).where(User.public_id == public_id)).scalar_one_or_none()


def list_users(
    db: DbSession, *, query: str | None = None, limit: int = USER_PAGE_DEFAULT, offset: int = 0
) -> UserPage:
    """管理员用户列表：分页 + 有限搜索。

    搜索只匹配两列：`display_name`（包含）与 `public_id`（文本前缀）。
    **不搜邮箱**：那等于把"某个地址是否注册过"变成一个可查询接口；
    管理员需要按邮箱找人时走 CLI（`admin_cli.py find`），那里没有 HTTP 面。

    `limit` 在这里再收一次上限：schema 已限，但本函数也能被脚本调用。
    """
    if limit < 1 or limit > USER_PAGE_MAX:
        raise ValueError(f"limit 必须在 1–{USER_PAGE_MAX} 之间")
    if offset < 0:
        raise ValueError("offset 不能为负")

    condition = _search_condition(query)
    base: Select[Any] = select(User)
    if condition is not None:
        base = base.where(condition)

    total = db.execute(
        select(func.count()).select_from(base.subquery())
    ).scalar_one()

    rows = db.execute(
        base.order_by(User.created_at.desc(), User.id.desc()).limit(limit).offset(offset)
    ).scalars()

    items: list[AdminUserRow] = []
    for user in rows:
        items.append(
            AdminUserRow(
                public_id=user.public_id,
                display_name=user.display_name,
                email_masked=_mask_email(_primary_email(db, user.id)),
                role=user.role,
                status=user.status,
                created_at=user.created_at,
                last_seen_at=_last_seen_at(db, user.id),
            )
        )
    return UserPage(items=items, total=total, limit=limit, offset=offset)


def overview(db: DbSession) -> Overview:
    """只读运行概览。

    数据源全部是**计数与状态**：没有日志正文、没有 SQL、没有路径、没有配置值。
    数据库健康复用 `check_database()`（它自己开连接），因为概览需要在"数据库已经
    不健康"的时候仍然能返回 —— 否则这个页面最先在故障时失效。
    """
    from app.db.session import check_database

    db_status = check_database()

    users_total = db.execute(select(func.count()).select_from(User)).scalar_one()
    active_users = db.execute(
        select(func.count()).select_from(User).where(User.status == UserStatus.active.value)
    ).scalar_one()
    active_admins = _active_admin_count(db)

    counts = dict(
        db.execute(
            select(CleanupTombstone.state, func.count())
            .group_by(CleanupTombstone.state)
            .where(
                CleanupTombstone.state.in_(
                    [CleanupState.pending.value, CleanupState.dead.value]
                )
            )
        ).all()
    )

    runs = [
        WorkerRunSummary(
            task=row.task,
            status=row.status,
            started_at=row.started_at,
            duration_ms=row.duration_ms,
            error_class=row.error_class,
            counts=row.counts or {},
        )
        for row in db.execute(
            select(WorkerRun).order_by(WorkerRun.started_at.desc(), WorkerRun.id.desc()).limit(
                RECENT_RUNS
            )
        ).scalars()
    ]

    return Overview(
        database_state=db_status.state,
        database_latency_ms=db_status.latency_ms,
        users_total=users_total,
        active_users=active_users,
        active_admins=active_admins,
        cleanup_pending=int(counts.get(CleanupState.pending.value, 0)),
        cleanup_dead=int(counts.get(CleanupState.dead.value, 0)),
        recent_runs=runs,
    )


def list_audit(
    db: DbSession, *, limit: int = AUDIT_PAGE_DEFAULT, offset: int = 0
) -> list[AdminAuditRow]:
    if limit < 1 or limit > AUDIT_PAGE_MAX:
        raise ValueError(f"limit 必须在 1–{AUDIT_PAGE_MAX} 之间")
    rows = db.execute(
        select(AdminAuditLog)
        .order_by(AdminAuditLog.created_at.desc(), AdminAuditLog.id.desc())
        .limit(limit)
        .offset(offset)
    ).scalars()
    return [
        AdminAuditRow(
            created_at=row.created_at,
            actor_public_id=row.actor_public_id,
            action=row.action,
            target_public_id=row.target_public_id,
            result=row.result,
            error_class=row.error_class,
            request_id=row.request_id,
        )
        for row in rows
    ]


# ---------------------------------------------------------------------------
# 模型目录写操作的守卫与审计（BYOK）
# ---------------------------------------------------------------------------


def guard_catalog_write(
    db: DbSession,
    *,
    actor: UserContext,
    action: AdminAction,
    request_id: str | None = None,
) -> None:
    """目录写操作与用户管理**共用同一把咨询锁与同一条权限复核路径**。

    顺序与用户写用例一致：先取全局锁，再在锁内用 `populate_existing` 重读
    操作者 —— "拿到请求时还是管理员"不算数，"锁内此刻仍是管理员"才算。
    密码确认在路由层、调用本函数之前完成（与用户写用例同一约定）。
    """
    _lock(db)
    _require_actor(db, actor, action=action, request_id=request_id)


def write_provider_audit(
    db: DbSession,
    *,
    actor: UserContext,
    action: AdminAction,
    provider_slug: str,
    request_id: str | None = None,
) -> None:
    """目录变更的 `ok` 审计：操作者、目标（供应商 slug）、结果。

    **只记 slug**：base_url 及其查询参数不进审计（URL 里可能带租户路径、
    网关参数等敏感信息；slug 已经唯一确定被改的是哪一行）。
    """
    db.add(
        AdminAuditLog(
            actor_user_id=actor.user_id,
            actor_public_id=str(actor.public_id),
            action=action.value,
            target_user_id=None,
            target_public_id=provider_slug,
            result=AdminAuditResult.ok.value,
            request_id=request_id,
        )
    )
    db.flush()


# ---------------------------------------------------------------------------
# 密码确认（敏感动作的"是不是本人按的"）
# ---------------------------------------------------------------------------

def confirm_actor_password(db: DbSession, *, user_id: int, password: str) -> bool:
    """校验操作者当前密码；失败抛 `PasswordConfirmationFailed`。

    **不抛 `InvalidCredentials`**：那个 401 会让前端以为会话失效并跳登录页，
    而这里会话是好的，只是按钮需要一次"本人证明"。403 的语义是"这个动作被拒绝"。

    账号没有口令身份（开发注入账号）时同样失败：它没有可确认的东西，
    让它通过等于给"无口令账号"开一条免确认的管理通道。
    """
    identity = db.execute(
        select(AuthIdentity)
        .where(AuthIdentity.user_id == user_id, AuthIdentity.provider == "password")
        .order_by(AuthIdentity.id)
        .limit(1)
    ).scalar_one_or_none()

    if identity is None or identity.secret_hash is None:
        # 等时处理：没有身份也做一次同代价的假校验，避免"耗时差"成为账号形态信号
        dummy_verify()
        raise PasswordConfirmationFailed()

    verified, _needs_rehash = verify_password(password, identity.secret_hash)
    if not verified:
        raise PasswordConfirmationFailed()
    return True


def confirm_actor_password_or_deny(
    db: DbSession,
    *,
    actor: UserContext,
    action: AdminAction,
    password: str,
    target_public_id: uuid.UUID | None = None,
    request_id: str | None = None,
) -> None:
    """近期密码确认；失败时**先落一条 denied 审计再抛**。

    ## 为什么路由里不能直接调 `confirm_actor_password`

    密码确认发生在写用例之前，所以失败时业务代码一行都没跑。但"有人拿着已登录的
    管理员会话反复试密码"正是最该被看见的信号之一：只在日志里留一行，等发现时
    早就滚没了。审计表里 `denied` 这个结果本来就包含"动作被拒绝"，密码确认失败
    属于同一类。

    ## 为什么先 commit

    抛异常之后，请求级事务会回滚 —— 审计行也会跟着消失。所以这一条必须独立提交。
    此时业务状态还没被改动（确认在写用例之前），提交它不会带出半截变更。
    """
    try:
        confirm_actor_password(db, user_id=actor.user_id, password=password)
    except PasswordConfirmationFailed as error:
        target = (
            get_user_by_public_id(db, target_public_id)
            if target_public_id is not None
            else None
        )
        _deny(
            db,
            actor=actor,
            action=action,
            target=target,
            request_id=request_id,
            error=error,
        )


# ---------------------------------------------------------------------------
# 写用例
# ---------------------------------------------------------------------------


def disable_user(
    db: DbSession,
    *,
    actor: UserContext,
    target_public_id: uuid.UUID,
    request_id: str | None,
) -> int:
    """停用账号并撤销其全部会话；返回撤销的会话数。

    守卫（都不允许"再想想"，因为后果不可逆地体现在下一个请求上）：
    - 不能停用自己（否则手一抖就把自己锁在外面，且没有第二次机会）；
    - 不能停用最后一个有效管理员（系统会变成没人能进后台）；
    - 已经是 `disabled` 时是**幂等成功**：重复点击不该报错，也不该多撤一次会话。
    """
    _lock(db)
    target = _require_target(db, target_public_id)
    _require_actor(
        db, actor, action=AdminAction.user_disable, target=target, request_id=request_id
    )

    if target.id == actor.user_id:
        _deny(
            db,
            actor=actor,
            action=AdminAction.user_disable,
            target=target,
            request_id=request_id,
            error=AdminOperationConflict("不能停用自己的账号，请让另一位管理员操作"),
        )

    if not target.is_active:
        # 幂等：状态已经是目标状态。仍然写一条 `ok` 审计 —— "谁在什么时候
        # 又点了一次"对排查"是不是有人在乱点"有用。
        _write_audit(
            db,
            actor=actor,
            action=AdminAction.user_disable,
            target=target,
            result=AdminAuditResult.ok,
            request_id=request_id,
        )
        db.commit()
        return 0

    if target.role == UserRole.admin.value and _active_admin_count(db) <= 1:
        _deny(
            db,
            actor=actor,
            action=AdminAction.user_disable,
            target=target,
            request_id=request_id,
            error=AdminOperationConflict("这是最后一个有效管理员，不能停用"),
        )

    target.status = UserStatus.disabled.value
    target.disabled_at = func.now()
    db.flush()

    # 撤销全部会话：`revoke_all_sessions` 不提交（D17），因此与本事务同生共死。
    revoked = session_service.revoke_all_sessions(db, user_id=target.id, reason="admin")

    _write_audit(
        db,
        actor=actor,
        action=AdminAction.user_disable,
        target=target,
        result=AdminAuditResult.ok,
        request_id=request_id,
    )
    db.commit()

    audit.log_event(
        "admin.user.disabled",
        target_public_id=str(target.public_id),
        revoked_sessions=revoked,
    )
    return revoked


def enable_user(
    db: DbSession, *, actor: UserContext, target_public_id: uuid.UUID, request_id: str | None
) -> int:
    """恢复账号。**不复活**任何已撤销的会话（`revoked_at` 不可回退）。

    返回 0 恒成立（没有会话被撤销），保留返回值只是为了让两个用例签名对称 ——
    路由据此不必分叉。
    """
    _lock(db)
    target = _require_target(db, target_public_id)
    _require_actor(
        db, actor, action=AdminAction.user_enable, target=target, request_id=request_id
    )

    if target.is_active:
        _write_audit(
            db,
            actor=actor,
            action=AdminAction.user_enable,
            target=target,
            result=AdminAuditResult.ok,
            request_id=request_id,
        )
        db.commit()
        return 0

    target.status = UserStatus.active.value
    target.disabled_at = None
    db.flush()

    _write_audit(
        db,
        actor=actor,
        action=AdminAction.user_enable,
        target=target,
        result=AdminAuditResult.ok,
        request_id=request_id,
    )
    db.commit()
    audit.log_event("admin.user.enabled", target_public_id=str(target.public_id))
    return 0


def revoke_user_sessions(
    db: DbSession, *, actor: UserContext, target_public_id: uuid.UUID, request_id: str | None
) -> int:
    """撤销目标用户的全部会话，**不改账号状态**。返回撤销条数。

    只看"这个人的会话"，不区分是他在哪台设备 —— 管理面不提供"逐台踢"，
    那需要读会话 UA，而 UA 是客户端可控字符串，对管理员没有决策价值。
    """
    _lock(db)
    target = _require_target(db, target_public_id)
    _require_actor(
        db, actor, action=AdminAction.user_revoke_sessions, target=target, request_id=request_id
    )

    revoked = session_service.revoke_all_sessions(db, user_id=target.id, reason="admin")

    _write_audit(
        db,
        actor=actor,
        action=AdminAction.user_revoke_sessions,
        target=target,
        result=AdminAuditResult.ok,
        request_id=request_id,
    )
    db.commit()
    audit.log_event(
        "admin.user.sessions_revoked",
        target_public_id=str(target.public_id),
        count=revoked,
    )
    return revoked


def set_registration_open(
    db: DbSession, *, actor: UserContext, open_: bool, request_id: str | None
) -> bool:
    """改注册开关；返回改后的值（回显给前端，避免"以为改了"）。"""
    _lock(db)
    _require_actor(
        db,
        actor,
        action=AdminAction.registration_open if open_ else AdminAction.registration_close,
        request_id=request_id,
    )
    settings_service.set_registration_open(db, open_=open_, actor_user_id=actor.user_id)

    action = AdminAction.registration_open if open_ else AdminAction.registration_close
    _write_audit(
        db,
        actor=actor,
        action=action,
        target=None,
        result=AdminAuditResult.ok,
        request_id=request_id,
    )
    db.commit()
    audit.log_event("admin.registration.changed", open=open_)
    return open_


def grant_role(
    db: DbSession,
    *,
    actor_public_id: str | None,
    target_public_id: uuid.UUID,
    request_id: str | None = "cli",
) -> User:
    """授予管理员（CLI 用；**没有**对应的 HTTP 端点）。"""
    _lock(db)
    target = _require_target(db, target_public_id)

    if target.role == UserRole.admin.value:
        _write_audit(
            db,
            actor=None,
            actor_public_id=actor_public_id,
            action=AdminAction.role_grant,
            target=target,
            result=AdminAuditResult.ok,
            request_id=request_id,
        )
        db.commit()
        return target

    target.role = UserRole.admin.value
    target.role_changed_at = func.now()
    db.flush()

    _write_audit(
        db,
        actor=None,
        actor_public_id=actor_public_id,
        action=AdminAction.role_grant,
        target=target,
        result=AdminAuditResult.ok,
        request_id=request_id,
    )
    db.commit()
    audit.log_event("admin.role.granted", target_public_id=str(target.public_id))
    return target


def revoke_role(
    db: DbSession,
    *,
    actor_public_id: str | None,
    target_public_id: uuid.UUID,
    request_id: str | None = "cli",
) -> User:
    """撤销管理员（CLI 用）。最后一个**有效**管理员不允许被撤销。

    "有效"= `role='admin'` 且 `status='active'`：一个已停用的管理员本来就不能
    进后台，把它算进"还剩几个"会让系统在真正只剩一个可用管理员时仍然放行撤权。
    """
    _lock(db)
    target = _require_target(db, target_public_id)

    if target.role != UserRole.admin.value:
        _write_audit(
            db,
            actor=None,
            actor_public_id=actor_public_id,
            action=AdminAction.role_revoke,
            target=target,
            result=AdminAuditResult.ok,
            request_id=request_id,
        )
        db.commit()
        return target

    if target.is_active and _active_admin_count(db) <= 1:
        _deny(
            db,
            actor=None,
            actor_public_id=actor_public_id,
            action=AdminAction.role_revoke,
            target=target,
            request_id=request_id,
            error=AdminOperationConflict("这是最后一个有效管理员，不能撤销其管理员权限"),
        )

    target.role = UserRole.user.value
    target.role_changed_at = func.now()
    db.flush()

    _write_audit(
        db,
        actor=None,
        actor_public_id=actor_public_id,
        action=AdminAction.role_revoke,
        target=target,
        result=AdminAuditResult.ok,
        request_id=request_id,
    )
    db.commit()
    audit.log_event("admin.role.revoked", target_public_id=str(target.public_id))
    return target


def create_user_for_trial(
    db: DbSession,
    *,
    actor_public_id: str | None,
    email: str,
    password: str,
    display_name: str | None = None,
    request_id: str | None = "cli",
) -> User:
    """受控建号（CLI）：校验 → 哈希 → 建 `users` + `auth_identities` → 审计 → commit。

    ## 与 `auth_service.register` 的三点差别

    1. **不看注册开关**：开关管的是"自助注册"，而本函数正是关闭注册后的唯一入口。
    2. **不签发会话**：CLI 没有浏览器，凭空建一条 `sessions` 行只会多一条永远
       不会被使用、却要等到过期才清理的记录。
    3. **写审计**：谁在什么时候给谁开了账号，是受控试用里必须能追溯的事。

    ## 口令从哪来

    由调用方（`scripts/admin_cli.py`）用 `getpass` 两次输入得到，**不经命令行参数**：

    - 命令行参数会进 shell 历史、进进程列表（`ps`），等于公开；
    - 也不生成默认口令 —— 默认口令是所有"忘了改"事故的共同起点。

    校验顺序与注册一致（规范化 → 形状 → 策略），所以"CLI 建号"不会绕过任何口令策略。
    """
    normalized = auth_service.normalize_email(email)
    auth_service.validate_email_shape(normalized)
    auth_service.validate_password(password)
    secret_hash = hash_password(password)

    user = User(display_name=auth_service.normalize_display_name(display_name))
    try:
        _lock(db)
        db.add(user)
        db.flush()
        db.add(
            AuthIdentity(
                user_id=user.id,
                provider="password",
                subject=normalized,
                secret_hash=secret_hash,
            )
        )
        db.flush()

        _write_audit(
            db,
            actor=None,
            actor_public_id=actor_public_id,
            action=AdminAction.user_create,
            target=user,
            result=AdminAuditResult.ok,
            request_id=request_id,
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if auth_service.violated_constraint(exc) == auth_service.EMAIL_TAKEN_CONSTRAINT:
            raise EmailTaken() from exc
        raise
    except Exception:
        db.rollback()
        raise

    audit.log_event("admin.user.created", target_public_id=str(user.public_id))
    return user


def _password_identity(db: DbSession, user_id: int) -> AuthIdentity | None:
    """取用户的本地口令身份（`provider='password'`）；最多一条，按 id 取最早。"""
    return db.execute(
        select(AuthIdentity)
        .where(AuthIdentity.user_id == user_id, AuthIdentity.provider == "password")
        .order_by(AuthIdentity.id)
        .limit(1)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _deny_reset_without_password_identity(
    db: DbSession,
    *,
    actor_public_id: str | None,
    target: User,
    request_id: str | None,
) -> NoReturn:
    _deny(
        db,
        actor=None,
        actor_public_id=actor_public_id,
        action=AdminAction.user_reset_password,
        target=target,
        request_id=request_id,
        error=AdminOperationConflict("该账号没有本地密码身份，无法重置口令"),
    )


def reset_password(
    db: DbSession,
    *,
    actor_public_id: str | None,
    target_public_id: uuid.UUID,
    new_password: str,
    request_id: str | None = "cli",
) -> int:
    """管理员离线重置口令（CLI 用；**没有**对应的 HTTP 端点）。返回被撤销的会话数。

    ## 与自助改密（`auth_service.change_password`）的差别

    1. **不验旧口令**：用户忘了口令正是走这条路的唯一原因；
    2. **撤销全部会话**（`reason='password_reset'`）：口令可能因泄露而重置，
       留着旧会话等于换了锁没换钥匙；
    3. 写审计 `user.reset_password`，只记目标快照与结果，**绝不记**新口令或哈希。

    ## 顺序

    先读目标与口令身份（不锁）→ 策略校验 + 哈希（Argon2 慢、可能失败，放在锁外）
    → 取咨询锁后重新读目标并落库。校验或哈希失败时一行都没写，旧口令仍然可用。

    ## 只对本地密码身份有效

    开发身份 / 第三方身份没有 `provider='password'` 身份行。此时写一条 `denied`
    审计并抛 409：不新建身份 —— 那会是一条没经过邮箱验证的登录路径。
    """
    target = db.execute(
        select(User).where(User.public_id == target_public_id)
    ).scalar_one_or_none()
    if target is None:
        raise NotFoundError("用户不存在")

    if _password_identity(db, target.id) is None:
        _lock(db)
        _deny_reset_without_password_identity(
            db,
            actor_public_id=actor_public_id,
            target=_require_target(db, target_public_id),
            request_id=request_id,
        )

    validate_password(new_password)
    new_hash = hash_password(new_password)

    _lock(db)
    target = _require_target(db, target_public_id)
    identity = _password_identity(db, target.id)
    if identity is None:  # 并发删号等：锁内复查，不让脏写落地
        _deny_reset_without_password_identity(
            db, actor_public_id=actor_public_id, target=target, request_id=request_id
        )

    identity.secret_hash = new_hash
    db.flush()

    revoked = session_service.revoke_all_sessions(
        db, user_id=target.id, reason="password_reset"
    )

    _write_audit(
        db,
        actor=None,
        actor_public_id=actor_public_id,
        action=AdminAction.user_reset_password,
        target=target,
        result=AdminAuditResult.ok,
        request_id=request_id,
    )
    db.commit()
    audit.log_event(
        "admin.user.password_reset",
        target_public_id=str(target.public_id),
        revoked_sessions=revoked,
    )
    return revoked


def purge_audit(db: DbSession, *, retention_days: int | None = None) -> int:
    """删除超过保留期的审计行，返回条数。

    `retention_days` 缺省取 `ADMIN_AUDIT_RETENTION_DAYS`（默认 180）。
    保留期是**策略**而不是实现细节：审计太短会在事故后查不到，太长等于长期留痕。
    """
    days = get_settings().admin_audit_retention_days if retention_days is None else retention_days
    if days < 1:
        raise ValueError("retention_days 必须 ≥ 1：0 会把刚写的审计也删掉")
    result = db.execute(
        text("DELETE FROM admin_audit_log WHERE created_at <= now() - make_interval(days => :d)"),
        {"d": days},
    )
    db.commit()
    deleted = result.rowcount or 0
    if deleted:
        logger.info("清理管理审计 %d 条（保留 %d 天）", deleted, days)
    return deleted


# ---------------------------------------------------------------------------
# 内部
# ---------------------------------------------------------------------------


def _lock(db: DbSession) -> None:
    """取全局咨询锁（事务级）。必须在任何守卫判断**之前**调用。"""
    db.execute(select(func.pg_advisory_xact_lock(ADMIN_LOCK_KEY)))


def _active_admin_count(db: DbSession) -> int:
    return db.execute(
        select(func.count())
        .select_from(User)
        .where(User.role == UserRole.admin.value, User.status == UserStatus.active.value)
    ).scalar_one()


def _require_target(db: DbSession, public_id: uuid.UUID) -> User:
    # `populate_existing`：同一请求里若先前读过这个用户（例如依赖层解析目标），
    # 身份映射会直接返回旧对象。守卫看的是"现在能不能做"，必须看库里的值。
    target = db.execute(
        select(User)
        .where(User.public_id == public_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if target is None:
        # 与"他人的资源不存在"同一条约定：目标不存在就是 404，不区分成因。
        raise NotFoundError("用户不存在")
    return target


def _require_actor(
    db: DbSession,
    actor: UserContext,
    *,
    action: AdminAction,
    target: User | None = None,
    request_id: str | None = None,
) -> User:
    """在**持有咨询锁之后**重新确认"这个操作者现在仍然是有效的管理员"。

    ## 为什么必须有这一步

    依赖层（`require_admin`）读到的是**请求开始时**的 `users` 行。从那一刻到本函数
    之间有两段可以随时被别的事务插入的窗口：解析身份 → 路由 → 密码确认（Argon2，
    约 70ms）→ 排队等这把咨询锁。另一个管理员完全可能在这段时间里把操作者撤权或停用。

    没有这一步的后果很具体：B 撤了 A 的权，A 手里那个"已经通过授权"的请求仍会把
    目标用户停用 —— 撤权在**最需要生效的那个动作**上没有生效。

    ## 为什么用 `populate_existing`

    `UserContext` 来自解析阶段，而同一个 `Session` 的身份映射里已经有一个 `User`
    对象。普通 `select` 会**直接返回那个旧对象**（不覆盖已加载属性），于是"重新查一次"
    实际什么都没查。`populate_existing=True` 强制用库里的行覆盖内存对象。

    这也是为什么不能只比较 `actor.role`：那正是过期快照本身。

    ## 拒绝时

    写一条 `denied` 审计（只含操作者/目标的 `public_id`、动作、结果、请求 ID），
    然后按成因抛 401 或 403：

    - 账号已停用 → 401（这个会话所属的账号已不能访问任何受保护资源）；
    - 角色已不是管理员 → 403 `admin_required`（身份有效，只是没有权限）。

    两者都不回显"是谁在什么时候撤的"——审计里有，响应里不该有。
    """
    fresh = db.execute(
        select(User).where(User.id == actor.user_id).execution_options(populate_existing=True)
    ).scalar_one_or_none()

    if fresh is None or not fresh.is_active:
        _deny(
            db,
            actor=actor,
            action=action,
            target=target,
            request_id=request_id,
            error=AuthenticationRequired(),
        )

    if not fresh.is_admin:
        _deny(
            db,
            actor=actor,
            action=action,
            target=target,
            request_id=request_id,
            error=AdminRequired(),
        )

    return fresh


def _deny(
    db: DbSession,
    *,
    actor: UserContext | None,
    action: AdminAction,
    target: User | None,
    request_id: str | None,
    error: Exception,
    actor_public_id: str | None = None,
) -> NoReturn:
    """写一条 `denied` 审计并提交，然后抛出守卫异常（永不返回）。

    为什么拒绝也要落库：连续多次"停用自己失败"或"想撤掉最后一个管理员"是需要
    被人看到的信号。只在日志里留一行，等发现时早就滚没了。
    """
    _write_audit(
        db,
        actor=actor,
        actor_public_id=actor_public_id or (str(actor.public_id) if actor else None),
        action=action,
        target=target,
        result=AdminAuditResult.denied,
        request_id=request_id,
        error_class=type(error).__name__,
    )
    db.commit()
    raise error


def _write_audit(
    db: DbSession,
    *,
    actor: UserContext | None,
    action: AdminAction,
    target: User | None,
    result: AdminAuditResult,
    actor_public_id: str | None = None,
    request_id: str | None = None,
    error_class: str | None = None,
) -> None:
    db.add(
        AdminAuditLog(
            actor_user_id=actor.user_id if actor is not None else None,
            actor_public_id=actor_public_id or (str(actor.public_id) if actor else None),
            action=action.value,
            target_user_id=target.id if target is not None else None,
            target_public_id=str(target.public_id) if target is not None else None,
            result=result.value,
            error_class=error_class,
            request_id=request_id,
        )
    )
    db.flush()


def _search_condition(query: str | None):
    """搜索条件：展示名包含 或 public_id 前缀。`None` / 空串 → 不过滤。

    `%` 与 `_` 必须转义，否则用户输入 `%` 就等于"匹配所有人"，而 `_` 会变成
    单字符通配 —— 这类"输入变成了语法"的问题在搜索框里最容易被忽略。
    """
    if not query:
        return None
    trimmed = query.strip()
    if not trimmed:
        return None
    escaped = trimmed.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return User.display_name.ilike(f"%{escaped}%", escape="\\") | User.public_id.cast(
        String
    ).ilike(f"{escaped}%", escape="\\")


def _primary_email(db: DbSession, user_id: int) -> str | None:
    return db.execute(
        select(AuthIdentity.subject)
        .where(AuthIdentity.user_id == user_id, AuthIdentity.provider == "password")
        .order_by(AuthIdentity.id)
        .limit(1)
    ).scalar_one_or_none()


def _last_seen_at(db: DbSession, user_id: int) -> datetime | None:
    """最近一次会话活跃时刻。没有会话就是 `None`（不是 `created_at` 的替身）。"""
    return db.execute(
        select(func.max(Session.last_seen_at)).where(Session.user_id == user_id)
    ).scalar_one_or_none()


def _mask_email(email: str | None) -> str | None:
    """`alice@example.com` → `a***@example.com`。

    本地部分只留首字符：管理员需要"区分是哪个地址"，不需要"拿到完整地址"。
    没有 `@` 的异常值整串打码，避免把畸形数据原样回显。
    """
    if not email:
        return None
    local, sep, domain = email.partition("@")
    if not sep or not local or not domain:
        return "***"
    return f"{local[0]}***@{domain}"
