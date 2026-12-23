"""身份解析（T7 起：**会话优先**，开发身份仅作回落）。

职责：把"当前请求是谁"解析成 `UserContext`。API 层与仓储层都只依赖
`UserContext`，不关心它是从哪来的。

## 两条来源与优先级

1. **会话令牌**（`authenticated`）：读环境对应的那一个 Cookie 名，交给
   `session_service.resolve` 做四判据校验。这是**唯一**的认证路径。
2. **开发身份**（`development_identity`）：只在**完全没有 Cookie** 时回落，
   且仍需 `APP_ENV=development` + 显式开启。

> 为什么"有 Cookie 但无效"不回落开发身份：那会让"无效令牌"在开发环境里
> 静默变成"登录成功"，而生产是 401 —— 这种只在某个环境下消失的差异，
> 测试里几乎不可能被发现，直到上线。

## 安全边界（务必读）

1. 身份只来自**服务端配置**与会话令牌，不接受请求体、查询参数或普通请求头里的
   任何用户标识。
2. 非开发环境且无会话 → `AuthenticationRequired`（401），**不会**退化成某个默认用户。
3. 开发用户的创建是受控且幂等的（`public_id` 唯一约束 + `ON CONFLICT DO NOTHING`）。

## 一个刻意的层次例外

本模块（services 层）导入了 `app.api.cookies.session_cookie_name`。它虽然是纯函数，
但语义属于 HTTP 层。之所以不把名字常量复制一份：**"两个名字"正是 §9.1 明令禁止的**
（子域可用 `Domain=example.com` 覆盖无前缀名，`__Host-` 的收益当场归零）。
宁可接受一次层次例外，也不接受第二份 Cookie 名定义。
"""

from __future__ import annotations

import logging
import uuid

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.api.cookies import session_cookie_name
from app.core import audit
from app.core.config import Settings, get_settings
from app.core.errors import AppError, AuthenticationRequired
from app.core.user_context import UserContext, UserOrigin
from app.models.user import User
from app.services import session_service

logger = logging.getLogger(__name__)


class DevelopmentUserResolutionError(AppError):
    """开发用户无法解析（通常是数据被手工删除/回滚造成）。"""

    status_code = 500
    code = "development_user_unavailable"
    message = (
        "开发用户初始化失败。请检查 DEV_USER_PUBLIC_ID 配置，"
        "或执行 scripts/db_bootstrap.py 确认数据库状态"
    )


def resolve_user_context(request: Request, session: Session) -> UserContext:
    """解析当前请求的用户上下文。

    Args:
        request: 用于读取会话 Cookie。**只读 Cookie** —— 请求体/查询参数/普通头
            里的任何用户标识都不参与身份判定。
        session: 请求级数据库会话（只用于查询；本函数不提交任何东西）。

    Raises:
        AuthenticationRequired: 带了 Cookie 但会话无效，或（无 Cookie 时）
            不允许使用开发身份。两者对外同形（§13.3）。
    """
    settings = get_settings()
    raw_token = request.cookies.get(session_cookie_name(secure=settings.cookie_secure))

    # 注意判的是 `is not None` 而不是真值：`wm_session=`（空值）也算"带了这个
    # Cookie"，应当走会话解析并得到 401，而不是悄悄回落到开发身份。
    if raw_token is not None:
        return _context_from_session(raw_token, session)

    if not settings.development_identity_allowed:
        # 明确拒绝，而不是"没人登录就当成某个用户"。
        # 成因只进日志（§10：对外四种成因完全同形）。
        audit.authentication_missing(reason="no_cookie")
        raise AuthenticationRequired()

    user = ensure_development_user(
        session,
        public_id=uuid.UUID(settings.dev_user_public_id),
        display_name=settings.dev_user_display_name,
    )
    return UserContext(
        user_id=user.id,
        public_id=user.public_id,
        origin=UserOrigin.development_identity,
        role=user.role,
    )


def _context_from_session(raw_token: str, session: Session) -> UserContext:
    """把令牌解析成上下文；任何失败一律 401，且**不区分原因**（§10）。

    不区分的原因是"令牌伪造 / 已撤销 / 已过期"对外必须同形，否则响应本身
    就成了探测手段。**差异只进日志**（T9 起）：`session_service.describe_rejection`
    在失败路径上多查一次，把成因写进 `app.audit`，响应体一个字段都不改。
    """
    resolved = session_service.resolve(session, raw_token)
    if resolved is None:
        audit.session_rejected(reason=session_service.describe_rejection(session, raw_token))
        raise AuthenticationRequired()

    user = session.get(User, resolved.user_id)
    if user is None:  # pragma: no cover - 外键 NOT NULL + CASCADE 下不可达
        audit.authentication_missing(reason="user_missing")
        raise AuthenticationRequired()

    # Phase 16：账号被停用后**已有会话也立刻失效**。判据读的是每次请求都重新取的
    # `users.status`，不是会话行上的某个快照 —— 否则"停用"要等到会话过期才生效，
    # 而那正好是最需要它立刻生效的场景。
    #
    # 对外仍是同一个 401（与"令牌无效"同形）：停用状态不构成可探测的信号。
    # 成因只进日志。
    if not user.is_active:
        audit.authentication_missing(reason="account_disabled")
        raise AuthenticationRequired()

    return UserContext(
        user_id=user.id,
        public_id=user.public_id,
        origin=UserOrigin.authenticated,
        session_id=resolved.session_id,
        role=user.role,
    )


def ensure_development_user(session: Session, *, public_id: uuid.UUID, display_name: str) -> User:
    """按 `public_id` 取开发用户，不存在则受控创建一次。

    幂等性由数据库唯一约束保证：并发请求可能同时走到 INSERT，
    但 `ON CONFLICT DO NOTHING` 让第二个静默失败，随后 SELECT 到同一条记录。
    """
    existing = _find_by_public_id(session, public_id)
    if existing is not None:
        return existing

    stmt = (
        pg_insert(User)
        .values(public_id=public_id, display_name=display_name)
        .on_conflict_do_nothing(index_elements=[User.public_id])
    )
    try:
        session.execute(stmt)
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("开发用户创建失败（public_id=%s）", public_id)
        raise

    user = _find_by_public_id(session, public_id)
    if user is None:  # pragma: no cover - 唯一约束下不应出现
        raise DevelopmentUserResolutionError()

    # 用 WARNING 而不是 INFO：这是"身份被凭空创建"，日志里必须显眼
    logger.warning(
        "已创建本地开发用户 public_id=%s（仅开发环境；这不是注册流程，也不代表已接入认证）",
        public_id,
    )
    return user


def _find_by_public_id(session: Session, public_id: uuid.UUID) -> User | None:
    return session.execute(select(User).where(User.public_id == public_id)).scalar_one_or_none()


def identity_debug_info(settings: Settings | None = None) -> dict[str, object]:
    """可安全暴露的身份诊断信息（不含任何用户标识的真实值）。"""
    settings = settings or get_settings()
    return {
        "auth_mode": settings.auth_mode,
        "development_identity_allowed": settings.development_identity_allowed,
        "dev_user_configured": bool(settings.dev_user_public_id),
        "dev_user_enabled": settings.dev_user_enabled,
    }
