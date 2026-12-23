"""FastAPI 依赖注入。

三层边界：

    路由  →  依赖（本文件）  →  仓储（ItemRepository）
              ↓
         UserContext

路由拿不到 `Session`，也拿不到 `user_id`，只能通过仓储间接访问数据。
依赖统一用 `Annotated[...]` 声明，既符合 FastAPI 官方推荐写法，
也让静态检查（B008：默认参数里不要调用函数）保持严格。

## T7 起这里承担两件 HTTP 层的事

身份解析本身在 `app/services/identity.py`（纯判定，不碰 HTTP）。本文件负责
把它接到 HTTP 上：

1. **续期**：解析成功且有会话时调用 `session_service.renew`；只有它返回 `True`
   （条件 UPDATE 命中 1 行且 commit 成功）才重发 `Set-Cookie`（§7.2 的"一个动作、
   两个效果"）。
2. **401 清 Cookie**：带 Cookie 但会话无效时，在异常上挂清除头（§7.2）。
   没带 Cookie 的 401 没什么可清，不加。
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated

from fastapi import Depends, Request, Response
from sqlalchemy.orm import Session

from app.api.cookies import (
    clear_session_cookie_headers,
    refresh_session_cookie,
    session_cookie_name,
)
from app.api.v1.schemas.auth import LoginRequest
from app.core import audit
from app.core.config import get_settings
from app.core.csrf import verify_csrf_token
from app.core.errors import (
    AdminRequired,
    AuthenticationRequired,
    CsrfTokenExpired,
    CsrfTokenInvalid,
    CsrfTokenMissing,
    DatabaseUnavailable,
    OriginNotAllowed,
    TooManyAttempts,
)
from app.core.proxy import parse_networks, resolve_client_ip
from app.core.user_context import UserContext
from app.db.session import get_session_factory
from app.llm import LlmClient
from app.repositories.draft_image_repository import DraftImageRepository
from app.repositories.feedback_repository import FeedbackRepository
from app.repositories.item_repository import ItemRepository
from app.repositories.outfit_repository import OutfitRepository
from app.repositories.preference_repository import PreferenceRepository
from app.repositories.receipt_repository import ReceiptRepository
from app.repositories.shopping_favorite_repository import ShoppingFavoriteRepository
from app.repositories.shopping_preference_repository import ShoppingPreferenceRepository
from app.services import model_routing, session_service
from app.services.draft_service import DraftService, VisionSelection
from app.services.export_storage import ExportStorage
from app.services.feedback_service import FeedbackService
from app.services.identity import resolve_user_context
from app.services.image_storage import LocalImageStorage
from app.services.mailer import Mailer, build_mailer
from app.services.rate_limit import (
    KeyKind,
    MemoryRateLimiter,
    RateLimiter,
    rate_limit_key,
)
from app.services.rate_limit import enforce as enforce_decision
from app.services.recommendation_service import RecommendationService
from app.services.workflow import WorkflowRunner
from app.shopping import ShoppingProvider, build_provider


def get_db_session() -> Iterator[Session]:
    """请求级数据库会话。

    只负责"打开/关闭"，不负责提交 —— 提交由仓储层在自己的写操作里完成。
    路由不直接依赖它（只依赖仓储），避免业务代码拿到 Session 后绕过隔离。
    """
    settings = get_settings()
    if not settings.database_configured:
        raise DatabaseUnavailable("数据库未配置（DATABASE_URL 为空）")

    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()


SessionDep = Annotated[Session, Depends(get_db_session)]


def _current_cookie_name() -> str:
    """当前环境**唯一**允许读写的那一个 Cookie 名（§9.1 / D24）。"""
    return session_cookie_name(secure=get_settings().cookie_secure)


# ---------------------------------------------------------------------------
# 来源校验（T4 最小实现 → T8a 抽取为通用依赖）
# ---------------------------------------------------------------------------


def require_origin(request: Request) -> None:
    """写请求的 `Origin` 校验（§9.6 规则 1）。

    **本函数是 T4 那份最小实现的逐字搬迁**（2026-10-27 / T8a，D25）：判断条件、
    白名单来源、错误码都没有改动一行，因此 T4 的既有测试不需要任何修改就能继续通过。

    - §9.6 规则 1：写方法**一律**要求 `Origin`，不存在"没有 `Origin` 就放行"的分支。
    - 白名单与 CORS 配置**同源**（`settings.cors_origin_list`），不另建一份 ——
      两份白名单必然漂移，而漂移的方向通常是其中一份忘了收紧。
    - 不做任何"宽容处理"：不 trim、不忽略大小写、不把 `Origin: null`（沙箱 iframe）
      当特例。任何一条宽容都会扩大可伪造的等价集合。
    """
    origin = request.headers.get("origin")
    if not origin or origin not in get_settings().cors_origin_list:
        # 条件保持原样（D25：抽取时行为逐字一致），只是把**成因**记进日志。
        # 不记录 `Origin` 的值本身：它由客户端控制，写进日志等于给日志注入开口子。
        audit.origin_rejected(reason="missing" if not origin else "not_in_whitelist")
        raise OriginNotAllowed()


# ---------------------------------------------------------------------------
# CSRF 令牌校验（T8a；§9.3 / §9.6 规则 2）
# ---------------------------------------------------------------------------

#: 令牌头名。**只从这里取**（§9.6 规则 3：查询参数里的令牌服务端不读）
CSRF_HEADER_NAME = "X-CSRF-Token"

#: 异常类 → 日志成因。三个 403 对外本来就区分（§10），这里只是给日志一个短标签。
_CSRF_REJECTION_REASONS: dict[type[BaseException], str] = {
    CsrfTokenMissing: "missing",
    CsrfTokenInvalid: "invalid",
    CsrfTokenExpired: "expired",
}


def session_token(request: Request) -> str | None:
    """请求携带的会话令牌原文；没带则 `None`。

    只读**当前环境那一个** Cookie 名（§9.1 / D24）。同时认两个名字会让攻击者控制的
    子域用 `Domain=example.com` 覆盖 `__Host-` 那个，加固当场归零。
    """
    return request.cookies.get(_current_cookie_name())


def _verify_csrf_if_session(request: Request, ctx: UserContext | None) -> None:
    """CSRF 的**唯一**判定实现。两个依赖（必需 / 可选身份）都走这里。

    分两个依赖只是为了拿到不同的 `UserContext` 形态：`/items` 那类端点拿不到身份
    就该 401，而 `/auth/logout` 允许"没有身份"（幂等 204）。判定逻辑本身不许有两份
    —— 两份迟早会在"什么情况下跳过校验"上分叉，而这种分叉是静默的。
    """
    if ctx is None or ctx.session_id is None:
        return

    raw_token = session_token(request)
    if raw_token is None:  # pragma: no cover - 有 session_id 必然来自 Cookie
        audit.csrf_rejected(reason="missing")
        raise CsrfTokenMissing()

    # key 由**刚刚校验通过的会话**推出（Cookie 里的原文做 SHA-256），
    # 绝不取请求里任何自报字段（§9.4 第 2 行）。
    try:
        verify_csrf_token(
            request.headers.get(CSRF_HEADER_NAME),
            session_service.hash_session_token(raw_token),
        )
    except (CsrfTokenMissing, CsrfTokenInvalid, CsrfTokenExpired) as exc:
        # 成因进日志、**响应原样重抛**：三个 403 对外本来就该可区分（§10），
        # 因此这里不做任何转译，只是加一行审计。
        audit.csrf_rejected(reason=_CSRF_REJECTION_REASONS[type(exc)])
        raise


def require_csrf(request: Request, ctx: UserContextDep) -> None:
    """会话绑定的 CSRF 校验。**只在"确实解析出了会话"时生效**（§9.6 规则 2）。

    为什么限定语是"已解析出会话"而不是"带了 Cookie"：Cookie 残留但会话已过期/
    已撤销时，解析结果是"无身份" → 这里直接放行，由 `UserContextDep` 已经先给出的
    401 收场。若反过来先要令牌，客户端会拿到 403 `csrf_token_missing`，于是去
    `/auth/csrf` 换令牌（那里同样 401），陷入"换令牌 → 再写 → 又 403"的死循环，
    **永远看不到"该重新登录"这个信号**。

    开发身份（`DEV_USER_ENABLED`，没有会话）同样不走本校验：没有会话就没有
    `token_hash`，令牌无从绑定。它只在开发环境可达，且 §13.2 的矩阵已把
    "开发身份不是认证"写在文档里。
    """
    _verify_csrf_if_session(request, ctx)


def require_csrf_optional(request: Request, ctx: OptionalContextDep) -> None:
    """`POST /auth/logout` 专用：有会话才校验令牌，没有会话直接放行。

    §9.6 矩阵给 logout 的那一行是"**仅当携带有效会话时**"要令牌：
    无会话时它本来就只返回 204，没有任何状态会被改动，此时要令牌等于要求一个
    不存在的东西（令牌必须绑在 `token_hash` 上）。
    """
    _verify_csrf_if_session(request, ctx)


# ---------------------------------------------------------------------------
# 限流（T6；§11）
# ---------------------------------------------------------------------------

#: 限流器挂在 `app.state` 上而不是模块全局单例：每个 app（每个测试）各有一份计数，
#: 测试之间不会互相污染，也不需要额外的 reset 夹具。
RATE_LIMITER_ATTR = "rate_limiter"


def client_ip(request: Request) -> str:
    """调用方 IP，用于按 IP 的限流。

    **TCP 对端是唯一不可伪造的来源**；`X-Forwarded-For` 只有在对端落在
    `TRUSTED_PROXIES` 白名单里时才采信，并且从右往左取第一个不受信地址
    （见 `app/core/proxy.py`）。默认白名单为空 —— 直连部署下这个头完全无效，
    客户端怎么填都换不到一个新的限流桶。

    不要改用 `uvicorn --proxy-headers` 来"顺便解决"：那会把真实对端覆盖掉，
    应用再也无法判断某个转发头是否该被相信。
    """
    peer = request.client.host if request.client is not None else None
    return resolve_client_ip(
        peer=peer,
        forwarded_for=request.headers.get("x-forwarded-for"),
        networks=parse_networks(get_settings().trusted_proxies),
    )


def get_rate_limiter(request: Request) -> RateLimiter:
    """取当前应用的限流器；第一次用到时创建（单实例、进程内，见 `rate_limit` docstring）。"""
    limiter = getattr(request.app.state, RATE_LIMITER_ATTR, None)
    if limiter is None:
        limiter = MemoryRateLimiter()
        setattr(request.app.state, RATE_LIMITER_ATTR, limiter)
    return limiter


RateLimiterDep = Annotated[RateLimiter, Depends(get_rate_limiter)]


def enforce_global_ip_limit(request: Request, limiter: RateLimiterDep) -> None:
    """全局基础保护：每 IP 每分钟 300 次（§11.3）。

    挂在 `/api/v1` 整个路由组上（见 `app/main.py`）：它保护的是"整套 HTTP 面"，
    而不只是认证端点。`/health` 不进这层 —— 运维探针被限流会让故障排查更困难，
    而它不含任何用户数据（§9.6）。
    """
    enforce_decision(limiter.allow(rate_limit_key(KeyKind.global_ip, ip=client_ip(request))))


def enforce_register_ip_limit(request: Request, limiter: RateLimiterDep) -> None:
    """注册：每 IP 每小时 5 次（§11.3）。**在读取请求体之前**就能拒绝。"""
    enforce_decision(limiter.allow(rate_limit_key(KeyKind.register_ip, ip=client_ip(request))))


@dataclass(frozen=True)
class LoginAttempt:
    """一次"已被放行"的登录尝试。路由失败时用它记账。

    为什么把"记账"交给路由而不是自动完成：只有业务层知道"这一次到底算不算失败"
    （`auth_service.login` 抛 `InvalidCredentials` 才算）。自动记在依赖里会把
    "请求进来了"当成失败，退避会按请求量而不是按失败次数增长。
    """

    limiter: RateLimiter
    account_key: str

    def record_failure(self) -> None:
        self.limiter.record_failure(self.account_key)

    def reset(self) -> None:
        """登录成功后清零该账号的失败计数（§11.2 `reset()` / §11.4 第 6 行）。

        不清零的后果是"改对密码也解除不了退避"：用户被自己 15 分钟前输错的
        5 次密码挡在门外，而他此刻的口令完全正确 —— 那会把一次正常的输错
        升级成一次"账号好像被锁了"的求助。
        """
        self.limiter.reset(self.account_key)


def guard_login_attempt(
    payload: LoginRequest,
    request: Request,
    limiter: RateLimiterDep,
) -> LoginAttempt:
    """登录前的两道闸：IP 频次（10 次/分钟）→ 账号退避（连续 5 次失败后）。

    顺序是刻意的：IP 维度先判，因为它与账号是否存在无关 —— 这也保证了
    "未注册的邮箱同样会被 429"，不会因为查不到身份而少受一层限制（§11.4）。

    账号 key 用**邮箱哈希**：未注册邮箱也会累积失败计数、也会被退避，
    行为与已注册账号完全一致，因此 429 不构成账号存在性信号。
    """
    try:
        enforce_decision(limiter.allow(rate_limit_key(KeyKind.login_ip, ip=client_ip(request))))

        account_key = rate_limit_key(KeyKind.login_account, email=payload.email)
        wait = limiter.backoff_remaining(account_key)
        if wait > 0:
            raise TooManyAttempts(wait)
    except TooManyAttempts:
        # §12 把"被限流拦下的尝试"归进登录失败事件（`reason=rate_limited`）。
        # 记在这里而不是路由里：路由根本不会被执行，它无从知道这次被拦了。
        audit.login_rate_limited()
        raise
    return LoginAttempt(limiter=limiter, account_key=account_key)


LoginAttemptDep = Annotated[LoginAttempt, Depends(guard_login_attempt)]


def enforce_csrf_issue_limit(ctx: UserContextDep, limiter: RateLimiterDep) -> None:
    """`GET /auth/csrf`：每会话每小时 60 次（§11.3）。

    **先判会话、再判配额**：没有会话时这里必须给 401 而不是 429 —— `/auth/csrf`
    的准入条件是"有会话"（§9.6），拿不到会话却收到 429，前端会以为"等一会儿就好"，
    实际上它需要重新登录。
    """
    if ctx.session_id is None:
        raise AuthenticationRequired()
    enforce_decision(limiter.allow(rate_limit_key(KeyKind.csrf_session, session_id=ctx.session_id)))


def get_user_context(
    request: Request,
    session: SessionDep,
    response: Response,
) -> UserContext:
    """解析当前用户身份，并在需要时续期 / 清除失效 Cookie。

    ## 续期为什么在这里而不是在路由里

    §7.2 要求"每个通过身份解析的请求都尝试续期（含 GET）"，而路由根本不知道
    自己是不是带着会话——那是解析阶段的产物。放在依赖里，所有使用
    `UserContextDep` 的端点自动获得该行为，不依赖每个路由记得调用。

    ## `Response` 注入是刻意的

    FastAPI 会把依赖里改动的响应头/`Set-Cookie` 合并进最终响应。这正是
    "续期成功才发 Cookie"需要的落点：判定在服务层，写响应在 HTTP 层。

    ## 为什么续期成功后才再解析一次

    `Set-Cookie` 的 `Max-Age` 需要会话的绝对到期时刻（§9.1 要取 7 天与剩余时间的
    较小值），而 `UserContext` 只携带身份。续期命中是**每会话每 5 分钟一次**的
    低频事件，此时多一次索引查询来取 `absolute_expires_at` 是划算的 ——
    代价换来的是不用把会话元数据塞进身份对象。
    """
    try:
        ctx = resolve_user_context(request, session)
    except AuthenticationRequired as exc:
        # 只有"确实带了 Cookie"才需要清：否则给一个本来就没有 Cookie 的客户端
        # 下发 `Set-Cookie: ...; Max-Age=0` 是噪声（虽然无害）。
        if request.cookies.get(_current_cookie_name()) is not None:
            exc.headers = clear_session_cookie_headers()
        raise

    if ctx.session_id is None:  # 开发身份：不是会话，无可续期
        return ctx

    raw_token = request.cookies.get(_current_cookie_name())
    if raw_token is None:  # pragma: no cover - 有 session_id 必然来自 Cookie
        return ctx

    if session_service.renew(session, session_id=ctx.session_id):
        # 走到这里说明 commit 已成功（§7.2 的"两个效果"），才允许下发 Cookie。
        resolved = session_service.resolve(session, raw_token)
        if resolved is not None:
            refresh_session_cookie(
                response,
                raw_token=raw_token,
                absolute_expires_at=resolved.absolute_expires_at,
            )
    return ctx


UserContextDep = Annotated[UserContext, Depends(get_user_context)]


def get_optional_user_context(request: Request, session: SessionDep) -> UserContext | None:
    """ "身份可有可无"的解析：解析不出就返回 `None`，不抛 401。

    只给 `POST /auth/logout` 用（§9.6 矩阵："认证 可选"）。**不做续期**：
    退出请求马上就要把这个会话撤掉，为它续一次期既没有意义，还会多写一次库。

    `AuthenticationRequired` 是唯一被吞掉的异常，且吞掉它的含义很窄 ——
    "本次请求没有可信身份"。解析过程中的其它失败（数据库不可用等）照旧上抛，
    否则 logout 会在库已经挂掉时假装成功，用户以为自己退出了、其实会话还在。
    """
    try:
        return resolve_user_context(request, session)
    except AuthenticationRequired:
        return None


OptionalContextDep = Annotated[UserContext | None, Depends(get_optional_user_context)]


def require_authenticated_session(ctx: UserContextDep) -> None:
    """要求"这一次请求确实来自一个会话"（§9.6 的"需要会话 ✅"两行）。

    与 `UserContextDep` 的区别只在开发身份：它会把 `DEV_USER_ENABLED` 的注入身份
    也算作身份，而 `session_id` 为 `None`。改密与"撤自己的某台设备"都是账号级
    破坏性操作，让一个没有会话的开发注入身份去做，等于在开发环境里凭空造出
    "没有登录也能改密"的路径 —— 而这种路径最容易在上线前的最后一刻被误当成真实能力。

    顺序上它排在 `require_csrf` **之前**（见路由的 `dependencies=[...]`）：
    无会话的请求应当得到"去登录"（401），而不是"缺 CSRF 令牌"（403）——
    后者会把一个登录态问题伪装成配置问题（与 `require_csrf` docstring 同一个理由）。
    """
    if ctx.session_id is None:
        raise AuthenticationRequired()


# ---------------------------------------------------------------------------
# 管理面授权（Phase 16）
# ---------------------------------------------------------------------------


def require_admin(ctx: UserContextDep) -> None:
    """要求当前身份是管理员。**每个管理端点都单独挂它**。

    ## 为什么不是一个 `AdminContextDep` 包住身份解析

    包一层会让"忘了挂"变成"整个路由组都放行了"或"整个路由组都要管理员"两种极端，
    而两者都不会在编译期报错。逐个端点声明 `dependencies=[...]` 时，漏挂的那个
    端点会在越权测试里立刻红 —— 这也是本节检视成本最低的写法。

    ## 与 401 的分工

    `UserContextDep` 已经先把"没有可信身份"变成 401（并清失效 Cookie）。
    能走到本函数的请求**一定**已经通过身份解析，所以这里只会给 403。
    反过来（普通用户先拿到 403、未登录拿到 401）也是刻意的：403 出现在
    未登录响应里，前端会把"该去登录"误判成"权限不足"。

    ## 判据只有一处

    `ctx.is_admin` 直接读 `users.role`（每次请求从库里读，见 `identity`）。
    这里不接受任何请求头、查询参数或请求体里的角色声明 —— 客户端连"声称自己是
    管理员"的入口都没有。
    """
    if not ctx.is_admin:
        # 成因只进日志：对外 403 的文案不区分"你是普通用户"与"你的权限刚被撤"，
        # 两者对客户端是同一件事（这个动作你不能做）。
        audit.log_event("admin.access.denied", level=logging.WARNING, reason="not_admin")
        raise AdminRequired()


def enforce_admin_write_limit(ctx: UserContextDep, limiter: RateLimiterDep) -> None:
    """管理写操作的配额：每管理员每分钟 20 次（`ADMIN_WRITE_POLICY`）。

    按**操作者**计：管理动作是人工触发的低频操作，超出这个量级基本只有两种可能 ——
    脚本在跑，或者会话被人拿走了。按目标用户计会让"批量操作"绕过限制。

    排在 `require_admin` **之后**：先确定"这个人能不能做管理动作"，再谈"他做得多快"。
    顺序反了会让普通用户通过 429/403 的差别推断出配额参数。
    """
    enforce_decision(limiter.allow(rate_limit_key(KeyKind.admin_write, user_id=ctx.user_id)))


def enforce_export_limit(ctx: UserContextDep, limiter: RateLimiterDep) -> None:
    """导出的配额：每用户每小时 `EXPORT_RATE_PER_HOUR` 次。

    导出是同步生成文件的操作，一次可能几 MB；不设上限等于给"反复点导出"
    一个把工作进程写满磁盘的办法。
    """
    settings = get_settings()
    enforce_decision(
        limiter.hit(
            rate_limit_key(KeyKind.export_user, user_id=ctx.user_id),
            limit=settings.export_rate_per_hour,
            window=timedelta(hours=1),
        )
    )


def enforce_account_delete_limit(ctx: UserContextDep, limiter: RateLimiterDep) -> None:
    """删号请求的配额：每用户每小时 5 次。

    这个端点带密码确认，必须有上限 —— 否则一个被劫持的会话可以把这里
    当成"在线撞库"的入口（每次都能试一个密码）。
    """
    enforce_decision(limiter.allow(rate_limit_key(KeyKind.account_delete, user_id=ctx.user_id)))


def enforce_model_test_limit(ctx: UserContextDep, limiter: RateLimiterDep) -> None:
    """"测试连接"的配额：每用户每小时 `MODEL_KEY_TESTS_PER_HOUR` 次。

    按**操作者**计，且排在身份校验之后：这个动作会真的用一次真实 Key 发请求，
    既可能产生费用，也可能被当成对外探测工具。上限走配置而不是写死，
    因为不同供应商的免费额度差别很大。
    """
    settings = get_settings()
    decision = limiter.hit(
        rate_limit_key(KeyKind.model_test, user_id=ctx.user_id),
        limit=settings.model_key_tests_per_hour,
        window=timedelta(hours=1),
    )
    enforce_decision(decision)


def get_item_repository(session: SessionDep, ctx: UserContextDep) -> ItemRepository:
    """构造一个已绑定当前用户的衣物仓储。"""
    return ItemRepository(session, ctx)


ItemRepositoryDep = Annotated[ItemRepository, Depends(get_item_repository)]


def get_preference_repository(session: SessionDep, ctx: UserContextDep) -> PreferenceRepository:
    """构造一个已绑定当前用户的偏好仓储（Phase 6）。

    与 `ItemRepository` 同一条边界：仓储只认 `UserContext`，路由拿不到 `user_id`。
    """
    return PreferenceRepository(session, ctx)


PreferenceRepositoryDep = Annotated[PreferenceRepository, Depends(get_preference_repository)]


def get_outfit_repository(session: SessionDep, ctx: UserContextDep) -> OutfitRepository:
    """构造一个已绑定当前用户的穿搭仓储（Phase 6）。"""
    return OutfitRepository(session, ctx)


OutfitRepositoryDep = Annotated[OutfitRepository, Depends(get_outfit_repository)]


def get_image_storage() -> LocalImageStorage:
    """当前配置指向的本地图片存储。

    每次依赖解析都新建一个轻量对象（只有根路径一个字段），不做单例缓存：
    测试用 `monkeypatch.setenv("UPLOAD_DIR", tmp_path)` 切换目录时，
    缓存过的实例会继续往旧目录写，而且**不会报错**。
    """
    return LocalImageStorage(get_settings().upload_root)


ImageStorageDep = Annotated[LocalImageStorage, Depends(get_image_storage)]


def get_export_storage() -> ExportStorage:
    """导出文件的私有存储。与图片存储**不同根**，每次依赖解析新建轻量对象。

    理由同 `get_image_storage`：测试要能通过环境变量切换目录。
    """
    return ExportStorage(get_settings().export_root)


ExportStorageDep = Annotated[ExportStorage, Depends(get_export_storage)]


def get_mailer() -> Mailer:
    """当前配置对应的邮件通道。未配置时是 `DisabledMailer`（明确失败，不假装发送）。"""
    return build_mailer(get_settings())


MailerDep = Annotated[Mailer, Depends(get_mailer)]


def enforce_password_reset_ip_limit(request: Request, limiter: RateLimiterDep) -> None:
    """找回密码申请：每 IP 每小时 `PASSWORD_RESET_REQUESTS_PER_HOUR` 次。"""
    settings = get_settings()
    enforce_decision(
        limiter.hit(
            rate_limit_key(KeyKind.password_reset_ip, ip=client_ip(request)),
            limit=settings.password_reset_requests_per_hour,
            window=timedelta(hours=1),
        )
    )


def enforce_password_reset_account_limit(
    *, email: str, limiter: RateLimiter, settings
) -> None:
    """每个邮箱每小时同样上限（防"换 IP 继续试同一个账号"）。

    由路由在解析完请求体后调用：它需要 body 里的 email，不能作为
    FastAPI 依赖在 body 解析之前执行。
    """
    enforce_decision(
        limiter.hit(
            rate_limit_key(KeyKind.password_reset_account, email=email),
            limit=settings.password_reset_requests_per_hour,
            window=timedelta(hours=1),
        )
    )


# ---------------------------------------------------------------------------
# 推荐（Phase 8）
# ---------------------------------------------------------------------------


def get_text_llm_client(session: SessionDep, ctx: UserContextDep) -> LlmClient:
    """**当前用户**的文本模型客户端（Phase 17 补充 BYOK）。

    每次请求按用户的选择解析：个人配置 → 个人 Key；公共模型 → 服务端配置；
    都没有 → 一个"未配置"客户端（业务侧据此降级到规则结果，不报 500）。

    单独抽成依赖而不是在服务里直接 `get_llm_client()`：测试要能在**不碰配置、
    不碰网络**的前提下换成脚本化适配器。
    """
    return model_routing.client_for(session, ctx, purpose="text")


def get_vision_llm_client(session: SessionDep, ctx: UserContextDep) -> LlmClient:
    """**当前用户**的视觉模型客户端。与文本分开选，互不代偿。"""
    return model_routing.client_for(session, ctx, purpose="vision")


#: 兼容旧名：历史测试与路由用它覆盖"文本"这一个。
get_llm_client_dep = get_text_llm_client
LlmClientDep = Annotated[LlmClient, Depends(get_text_llm_client)]
VisionLlmClientDep = Annotated[LlmClient, Depends(get_vision_llm_client)]


def get_recommendation_service(
    items: ItemRepositoryDep,
    preferences: PreferenceRepositoryDep,
    llm: LlmClientDep,
    feedback: FeedbackRepositoryDep,
    receipts: ReceiptRepositoryDep,
) -> RecommendationService:
    """把"读衣柜 + 读偏好 + 可选模型增强"装配成一个服务。

    两个仓储都已经绑定 `UserContext`，因此这个服务没有任何"传 user_id"的入口。
    """
    return RecommendationService(
        items=items,
        preferences=preferences,
        llm=llm,
        settings=get_settings(),
        feedback=feedback,
        receipts=receipts,
    )


RecommendationServiceDep = Annotated[RecommendationService, Depends(get_recommendation_service)]


# ---------------------------------------------------------------------------
# 识别草稿（Phase 9）
# ---------------------------------------------------------------------------


def get_draft_image_repository(
    session: SessionDep, ctx: UserContextDep
) -> DraftImageRepository:
    """构造一个已绑定当前用户的草稿资产仓储（Phase 9）。"""
    return DraftImageRepository(session, ctx)


DraftImageRepositoryDep = Annotated[DraftImageRepository, Depends(get_draft_image_repository)]


def get_draft_service(
    session: SessionDep,
    ctx: UserContextDep,
    drafts: DraftImageRepositoryDep,
    storage: ImageStorageDep,
    llm: VisionLlmClientDep,
) -> DraftService:
    """把"临时资产 + 视觉模型"装配成识别服务。

    图片字节只在服务内部从资产读，路由拿不到路径 —— 不存在"客户端指定文件"的入口。

    额外带上"视觉那一栏选了什么"：它**不参与**能不能调的判断（那由解析出的
    客户端决定），只用于把"暂不可识别"拆成"你还没选 / 选的那条停用了 /
    服务端没配"，让界面能给出正确的下一步。
    """
    settings = get_settings()
    summary = model_routing.describe(session, ctx, settings)["vision"]
    vision = VisionSelection(
        source=str(summary.get("source") or "none"),
        label=summary.get("label") if isinstance(summary.get("label"), str) else None,
        model=summary.get("model") if isinstance(summary.get("model"), str) else None,
        enabled=bool(summary.get("enabled")),
        vision_verified=(
            summary.get("vision_verified")
            if isinstance(summary.get("vision_verified"), bool)
            else None
        ),
    )
    return DraftService(
        drafts=drafts,
        storage=storage,
        llm=llm,
        settings=settings,
        vision=vision,
    )


DraftServiceDep = Annotated[DraftService, Depends(get_draft_service)]


# ---------------------------------------------------------------------------
# 受控工作流（Phase 10）
# ---------------------------------------------------------------------------


def get_workflow_runner() -> WorkflowRunner:
    """按当前配置构造执行器。

    刻意**不**做进程级单例：`deadline` 来自配置，测试要能在不重启进程的前提下
    换一个更短的预算。构造本身只是一次对象分配，没有连接、没有 I/O。
    """
    return WorkflowRunner(deadline_s=get_settings().workflow_deadline_s)


WorkflowRunnerDep = Annotated[WorkflowRunner, Depends(get_workflow_runner)]


# ---------------------------------------------------------------------------
# 推荐反馈（Phase 11）
# ---------------------------------------------------------------------------


def get_receipt_repository(session: SessionDep, ctx: UserContextDep) -> ReceiptRepository:
    """构造一个已绑定当前用户的推荐凭据仓储。"""
    return ReceiptRepository(session, ctx)


ReceiptRepositoryDep = Annotated[ReceiptRepository, Depends(get_receipt_repository)]


def get_feedback_repository(session: SessionDep, ctx: UserContextDep) -> FeedbackRepository:
    """构造一个已绑定当前用户的反馈仓储。"""
    return FeedbackRepository(session, ctx)


FeedbackRepositoryDep = Annotated[FeedbackRepository, Depends(get_feedback_repository)]


def get_feedback_service(
    receipts: ReceiptRepositoryDep, feedback: FeedbackRepositoryDep
) -> FeedbackService:
    """反馈服务。两个仓储都已绑定 `UserContext`，服务里没有"指定用户"的入口。"""
    return FeedbackService(receipts=receipts, feedback=feedback)


FeedbackServiceDep = Annotated[FeedbackService, Depends(get_feedback_service)]


# ---------------------------------------------------------------------------
# 购物平台好物推荐（Phase 21）
# ---------------------------------------------------------------------------


def get_shopping_provider() -> ShoppingProvider:
    """当前配置对应的购物 Provider。

    每次请求按配置构造一次（内置目录只有几十条，解析成本可忽略）；不做进程级
    单例：测试要能通过 `SHOPPING_CATALOG_PATH` 切换目录，缓存过的实例会继续读旧数据。
    接入真实平台后，这里换成对应适配器即可，路由与服务不动。
    """
    return build_provider(get_settings())


ShoppingProviderDep = Annotated[ShoppingProvider, Depends(get_shopping_provider)]


def get_shopping_preference_repository(
    session: SessionDep, ctx: UserContextDep
) -> ShoppingPreferenceRepository:
    """构造一个已绑定当前用户的购物偏好仓储。"""
    return ShoppingPreferenceRepository(session, ctx)


ShoppingPreferenceRepositoryDep = Annotated[
    ShoppingPreferenceRepository, Depends(get_shopping_preference_repository)
]


def get_shopping_favorite_repository(
    session: SessionDep, ctx: UserContextDep
) -> ShoppingFavoriteRepository:
    """构造一个已绑定当前用户的购物收藏仓储。"""
    return ShoppingFavoriteRepository(session, ctx)


ShoppingFavoriteRepositoryDep = Annotated[
    ShoppingFavoriteRepository, Depends(get_shopping_favorite_repository)
]
