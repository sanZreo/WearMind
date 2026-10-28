"""认证路由（Phase 3 / T4 → T8b）。

端点按阶段列出，**顺序即阶段**：

| 端点 | 阶段 | 备注 |
|---|---|---|
| `POST /auth/register`、`POST /auth/login` | T4 | 响应 `csrf_token` 自 T8a 起加入（D21） |
| `GET /auth/csrf` | T8a | 需会话；`no-store` |
| `GET /auth/me`、`GET /auth/sessions` | T7 | 只读 |
| `POST /auth/logout`、`DELETE /auth/sessions/{id}`、`POST /auth/password` | **T8b** | 写操作；§9.6 要求 `Origin`（有会话时还要 `X-CSRF-Token`） |

仍然**没有**的：`/auth/forgot-password`、`/auth/reset-password`、`/auth/verify-email`
（需要邮件通道）、`/auth/delete-account`（§19）。`test_auth_api.py` 的 OpenAPI 清单
用例会把"顺手提前实现"在 CI 里红掉。

## 关于 `SessionDep`

`app/api/deps.py` 的约定是"路由拿不到 `Session`，只能通过仓储间接访问数据"。
认证路由是**有意例外**（T4 开工前审查已记录）：注册要让 `users` / `auth_identities` /
`sessions` 同属一个事务，而事务所有权按 D23 属于用例级服务 `auth_service`。
路由仍然**不提交、不回滚**，只把 Session 传下去 —— 它拿到的不是写权限，是一个句柄。
仓储层那条规则（归属只能来自 `UserContext`）在认证路由里不适用：这里还没有身份。

## 最小 `Origin` 校验

T4 的两个端点都是**写操作**，而 CSRF 的通用设施要到 T8a 才落地（§9.6）。
若这段时间不校验 `Origin`，就是一个"跨站可注册/可登录"的真空窗（§3.4 U6b 的 Login CSRF）。
因此 T4 先实现了**最小版** `require_origin`。

**2026-10-27（T8a）**：它已**逐字搬迁**到 `app/api/deps.py`，本文件改为导入 ——
判断条件、白名单来源、错误码一行未改（D25 的"只抽取不改行为"）。因此 T4 的
既有测试在抽取后**不需要任何修改**仍然通过。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, Response, status

from app.api.cookies import delete_session_cookie, set_session_cookie
from app.api.deps import (
    LoginAttemptDep,
    OptionalContextDep,
    SessionDep,
    UserContextDep,
    enforce_csrf_issue_limit,
    enforce_register_ip_limit,
    require_authenticated_session,
    require_csrf,
    require_csrf_optional,
    require_origin,
    session_token,
)
from app.api.v1.schemas.auth import (
    AuthResponse,
    CsrfOut,
    LoginRequest,
    MeOut,
    PasswordChangeOut,
    PasswordChangeRequest,
    RegisterRequest,
    SessionOut,
    UserOut,
)
from app.core.csrf import issue_csrf_token
from app.core.errors import AuthenticationRequired, InvalidCredentials, NotFoundError
from app.services import auth_service, session_service
from app.services.auth_service import AuthResult

router = APIRouter(prefix="/auth", tags=["auth"])

#: 路径参数声明在模块级：`Path(...)` 放进默认值会触发 B008（默认参数里调用函数）。
#: `ge=1` 让 `0` / 负数变成 422 而不是"一次注定失败的查询"。
SessionIdPath = Annotated[int, Path(ge=1, description="会话 ID（自增整数）")]


def _to_response(result: AuthResult) -> AuthResponse:
    """把 `AuthResult` 转成响应体，并顺手签发该会话的 CSRF 令牌（D21）。

    key 是**这个新会话**的 `token_hash`（由刚落库的 `raw_token` 做 SHA-256 得出），
    不是进程级常量 —— 换一个会话，同一个客户端拿到的令牌就换了。
    """
    csrf_token, _expires_in = issue_csrf_token(
        session_service.hash_session_token(result.session.raw_token)
    )
    return AuthResponse(
        user=UserOut(public_id=result.public_id, display_name=result.display_name),
        csrf_token=csrf_token,
    )


@router.post(
    "/register",
    response_model=AuthResponse,
    status_code=status.HTTP_201_CREATED,
    summary="注册并自动登录",
    description=(
        "创建账号（`users` + `auth_identities` + `sessions` 同一事务）、签发会话并把令牌写入 "
        "`HttpOnly` Cookie。响应体**只有** `user`；`csrf_token` 自 T8a 起加入。\n\n"
        "邮箱已注册 → `409 email_taken`（D3：明确告知，属知情接受的取舍）。"
        "口令不合规 → `422 validation_error`，响应体不回显输入。\n\n"
        "必须带 `Origin` 头（不在白名单 → `403 origin_not_allowed`）。"
    ),
    responses={
        403: {"description": "Origin 缺失或不在白名单"},
        409: {"description": "该邮箱已注册"},
        422: {"description": "请求体校验失败或口令不合规"},
    },
    dependencies=[Depends(require_origin), Depends(enforce_register_ip_limit)],
)
def register(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    session: SessionDep,
) -> AuthResponse:
    result = auth_service.register(
        session,
        email=payload.email,
        password=payload.password,
        display_name=payload.display_name,
        user_agent=request.headers.get("user-agent"),
    )
    set_session_cookie(response, result.session)
    return _to_response(result)


@router.post(
    "/login",
    response_model=AuthResponse,
    summary="登录并签发新会话",
    description=(
        "校验邮箱口令并签发**新**会话（不复用请求带来的任何 Cookie，防会话固定）。\n\n"
        "邮箱不存在与口令错误返回**完全相同**的 `401 invalid_credentials`"
        "（除 `request_id` 外逐字段相等，§10.5）。\n\n"
        "必须带 `Origin` 头（不在白名单 → `403 origin_not_allowed`）。"
    ),
    responses={
        401: {"description": "凭据无效（两条失败路径同形）"},
        403: {"description": "Origin 缺失或不在白名单"},
        422: {"description": "请求体校验失败"},
        429: {"description": "触发限流（账号退避或 IP 频次），带 Retry-After"},
    },
    dependencies=[Depends(require_origin)],
)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    session: SessionDep,
    attempt: LoginAttemptDep,
) -> AuthResponse:
    try:
        result = auth_service.login(
            session,
            email=payload.email,
            password=payload.password,
            user_agent=request.headers.get("user-agent"),
        )
    except InvalidCredentials:
        # 只有"凭据不成立"才记账。注意**不区分**成因：邮箱不存在与口令错误都记一笔，
        # 否则计数本身就变成了账号存在性探针（§11.4）。
        attempt.record_failure()
        raise
    # 成功即清零该账号的失败计数（§11.2 的 `reset()` 注释、§11.4 第 6 行）。
    # 清零只影响**退避**，不影响 IP 频次的滑动窗口 —— 后者是实现层面的配额，
    # 与"这个人刚刚证明了他是账号主人"无关。
    attempt.reset()
    set_session_cookie(response, result.session)
    return _to_response(result)


# ---------------------------------------------------------------------------
# CSRF 令牌（T8a；§9.3 / §9.4）
#
# 这是 **GET**：按 §9.6 的矩阵它不需要 `Origin`（那是写操作的要求），也不需要
# CSRF 令牌（没有副作用），但**需要会话** —— 令牌必须绑在某个 `token_hash` 上，
# 没有会话就没有可绑的东西。
# ---------------------------------------------------------------------------


@router.get(
    "/csrf",
    response_model=CsrfOut,
    summary="取一个与会话绑定的 CSRF 令牌",
    description=(
        "返回 `{csrf_token, expires_in}`，令牌有效期 12 小时、无状态、可多标签页并存。\n\n"
        "**同一个会话可以同时持有任意多个有效令牌**（不做轮换）：轮换会让先打开的"
        "标签页立刻失效，而这不会带来任何额外防护。\n\n"
        "需要有效会话；响应 `Cache-Control: no-store`（§9.5），每会话限流 60 次/小时。"
    ),
    responses={
        401: {"description": "无有效会话"},
        429: {"description": "该会话取令牌过于频繁，带 Retry-After"},
    },
    dependencies=[Depends(enforce_csrf_issue_limit)],
)
def issue_csrf(request: Request, response: Response) -> CsrfOut:
    # 认证相关响应一律不进共享缓存（§9.5）：否则代理可能把这个令牌发给别人
    response.headers["Cache-Control"] = "no-store"

    raw_token = session_token(request)
    if raw_token is None:  # pragma: no cover - 上面的依赖已保证有会话
        raise AuthenticationRequired()

    token, expires_in = issue_csrf_token(session_service.hash_session_token(raw_token))
    return CsrfOut(csrf_token=token, expires_in=expires_in)


# ---------------------------------------------------------------------------
# 只读端点（T7）
#
# 两个都是 GET：按 §9.6 的矩阵不需要 `Origin`（那是写操作的要求），也不需要
# CSRF 令牌（没有副作用）。但它们**需要身份** —— 由 `UserContextDep` 提供，
# 无有效会话时 401（并清掉失效 Cookie，见 `deps.get_user_context`）。
# ---------------------------------------------------------------------------


@router.get(
    "/me",
    response_model=MeOut,
    summary="当前用户资料",
    description=(
        "返回 `public_id`、`display_name` 与**完整**邮箱（本人的邮箱不需要脱敏）。\n\n"
        "开发身份注入的账号没有注册记录，`email` 为 `null`。"
    ),
    responses={401: {"description": "无有效会话"}},
)
def me(ctx: UserContextDep, session: SessionDep, response: Response) -> MeOut:
    # 认证相关响应一律不进共享缓存（§9.5）：否则代理可能把 A 的资料发给 B。
    response.headers["Cache-Control"] = "no-store"

    profile = auth_service.get_profile(session, user_id=ctx.user_id)
    if profile is None:  # pragma: no cover - 会话有效即外键保证用户存在
        raise AuthenticationRequired()

    return MeOut(
        public_id=profile.public_id,
        display_name=profile.display_name,
        email=profile.email,
    )


@router.get(
    "/sessions",
    response_model=list[SessionOut],
    summary="本人当前活跃的会话",
    description=(
        "只返回**真正可用**的会话：与鉴权共用同一套判据（未撤销 + 未过绝对期 + "
        "未空闲超时），因此不会出现「列表里有、一用就 401」的行。\n\n"
        "按最近活跃倒序，最多 50 条；`current` 标记发起本次请求的那个会话。"
    ),
    responses={401: {"description": "无有效会话"}},
)
def list_sessions(ctx: UserContextDep, session: SessionDep, response: Response) -> list[SessionOut]:
    response.headers["Cache-Control"] = "no-store"

    rows = session_service.list_active_sessions(
        session,
        user_id=ctx.user_id,
        current_session_id=ctx.session_id,
    )
    return [
        SessionOut(
            id=row.session_id,
            issued_at=row.issued_at,
            last_seen_at=row.last_seen_at,
            user_agent=row.user_agent,
            current=row.current,
        )
        for row in rows
    ]


# ---------------------------------------------------------------------------
# 写端点（T8b；§7.1 / §9.6 / §10）
#
# 三个都按 §9.6 的矩阵挂 `Origin`，有会话时还要 `X-CSRF-Token`。
# 事务一律由 `auth_service` 提交（D23）—— 这里的函数体没有一行 `commit`。
#
# 响应头 `Cache-Control: no-store` 照 §9.5 一以贯之：退出与改密的结果若进了共享
# 缓存，代理可能把"A 已退出"这类事实发给 B。
# ---------------------------------------------------------------------------


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="退出当前会话（幂等）",
    description=(
        "撤销**当前**会话（`revoked_reason='logout'`）并清除 Cookie。\n\n"
        "**幂等**：没有有效会话时同样返回 `204` —— 客户端想退出时，“我本来就不在”"
        "与“我刚被删掉”不该有区别（区分它们会给“这个令牌刚刚还有效吗”提供侧信道）。\n\n"
        "`Origin` 强制；`X-CSRF-Token` **仅当携带有效会话时**必需（§9.6）。"
    ),
    responses={
        403: {"description": "Origin 缺失/不在白名单，或带会话但缺/错 CSRF 令牌"},
    },
    dependencies=[Depends(require_origin), Depends(require_csrf_optional)],
)
def logout(
    response: Response,
    session: SessionDep,
    ctx: OptionalContextDep,
) -> None:
    response.headers["Cache-Control"] = "no-store"

    if ctx is not None and ctx.session_id is not None:
        auth_service.logout(session, user_id=ctx.user_id, session_id=ctx.session_id)

    # 清除**无论有没有会话都做**：客户端手里可能攥着一个早已失效的 Cookie，
    # 顺手下发清除头让它别再带着这个坏值到处跑。
    delete_session_cookie(response)


@router.delete(
    "/sessions/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="撤销本人指定的一个会话",
    description=(
        "只能撤销**自己的**会话。他人的 / 不存在的 / 已撤销的一律 `404` —— "
        "不用 `403` 是刻意的：403 与 404 的差别会告诉攻击者“这个 id 存在”。\n\n"
        "`Origin` 与 `X-CSRF-Token` 均为强制（§9.6：撤销他人设备是账号接管后的常见动作）。"
    ),
    responses={
        401: {"description": "无有效会话"},
        403: {"description": "Origin 缺失/不在白名单，或缺/错 CSRF 令牌"},
        404: {"description": "会话不存在、不属于当前用户、或已撤销"},
    },
    dependencies=[
        Depends(require_origin),
        Depends(require_authenticated_session),
        Depends(require_csrf),
    ],
)
def delete_session(
    session_id: SessionIdPath,
    response: Response,
    session: SessionDep,
    ctx: UserContextDep,
) -> None:
    response.headers["Cache-Control"] = "no-store"

    if not auth_service.revoke_session(session, user_id=ctx.user_id, session_id=session_id):
        # 三种成因（不存在 / 不是你的 / 已撤销）共用同一个 404 与同一句文案。
        raise NotFoundError("会话不存在")


@router.post(
    "/password",
    response_model=PasswordChangeOut,
    status_code=status.HTTP_200_OK,
    summary="修改密码并踢掉其他设备",
    description=(
        "校验**当前密码**后更新口令哈希，并撤销该用户**其他所有**会话"
        "（`revoked_reason='password_change'`）。当前会话保留 —— 改密后立刻把本人踢下线，"
        "会让人以为“改密失败了”。\n\n"
        "响应里的 `revoked_sessions` 是本次被踢下线的会话数（§13 U11：需要明确告知）。\n\n"
        "当前密码错 → `401 invalid_credentials`（与登录失败同形，不区分“账号不存在”）；"
        "新口令不合规 → `422 validation_error`。"
    ),
    responses={
        401: {"description": "当前密码不正确（或该身份没有口令）"},
        403: {"description": "Origin 缺失/不在白名单，或缺/错 CSRF 令牌"},
        422: {"description": "新口令不符合策略"},
    },
    dependencies=[
        Depends(require_origin),
        Depends(require_authenticated_session),
        Depends(require_csrf),
    ],
)
def change_password(
    payload: PasswordChangeRequest,
    response: Response,
    session: SessionDep,
    ctx: UserContextDep,
) -> PasswordChangeOut:
    response.headers["Cache-Control"] = "no-store"

    # `require_authenticated_session` 已保证有会话；这里再挡一次是防"依赖被删了
    # 而没人注意到"——`revoke_others` 的 `keep_session_id` 若是 `None`，
    # 就会把**所有**会话（含当前这条）一起踢掉。
    if ctx.session_id is None:  # pragma: no cover - 上面的依赖已拦
        raise AuthenticationRequired()

    revoked = auth_service.change_password(
        session,
        user_id=ctx.user_id,
        session_id=ctx.session_id,
        current_password=payload.current_password,
        new_password=payload.new_password,
    )
    return PasswordChangeOut(revoked_sessions=revoked)
