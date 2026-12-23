"""注册与登录的**用例级**服务（Phase 3 / T4）。

设计依据：§6.4（注册流程）、§10 与 §10.5（错误语义 / 防枚举）、
§18.8 的 D22（错误码用 `AppError` 内联）、D23（事务所有权）、D27（`display_name` 口径）。

## 事务所有权（D23）

本模块是**唯一**拥有注册事务的层：`users` → `auth_identities` → `sessions` 三张表同属
一个工作单元，全部成功才 `commit()`，任一步失败**先 `rollback()`** 再转换错误。
- 路由不提交（见 `routes/auth.py`）；
- 构件级服务 `session_service` 也不提交（D17），本模块调用它的 `issue()` 只拿返回值；
- `session_renewal.renew_last_seen` 按 D8 是**唯一**例外，本模块不碰它。

异常边界覆盖**整段写入**（两次 `flush` + `issue()` + `commit()`），不只是唯一约束那一步：
`IntegrityError` 走"先回滚再按约束名映射 409"的既有路径，其余异常走"尽力回滚再上抛原件"。
**但回滚只对"确实没提交"有效** —— `commit()` 抛错时提交结果可能是未知的（COMMIT 已到
服务端、应答丢失），此时既不能保证没落库，也不能把它当成"注册一定失败"来处理。
对外契约不变：这种情况仍是 500，不是 409、不是 201。**重试的结果取决于那次 COMMIT 是否
真的落库，两种都可能**：若实际已提交，重试会撞唯一约束得到 409（账号已建）；若实际未提交，
重试可能正常成功（201）。因此**既不能断言"重试一定 409"**（未提交时它会成功），
**也不能断言"第一次失败 = 没建号"**（已提交时号是有的）—— 这里只能承认结果未知。

为什么提交点必须在用例级：注册要三张表同生共死。`users` 有了而 `auth_identities`
没有，就是一个"永远登不进去的空账号"；反过来让每个路由自己记得回滚，漏一次就是脏数据。

## 错误码为什么"内联"（D22）

T4 **不新增** `InvalidCredentials` / `EmailTaken` 类，直接用
`AppError(message, code=..., status_code=...)`。T5 抽类时**必须逐字保留**
`code` / 状态码 / `message`，否则 §10.5 的 A2/A3 断言与前端映射会静默漂移。
因此两个错误码的三要素在这里写成**模块级常量**，全项目只此一份。

## 防用户枚举（§10、§10.5）

登录的两条失败路径（邮箱不存在 / 密码错）必须**结构完全同形**：同样的 401、
同样的 `code`、同样的 `message`、`details` 都是 `None`；并且两条路径都恰好做
**一次** Argon2 运算（不存在时走 `dummy_verify()`），否则响应时间本身就成了
"这个邮箱是否注册过"的判据。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DbSession

from app.core import audit
from app.core.errors import EmailTaken, InvalidCredentials, RegistrationClosed
from app.core.security import (
    dummy_verify,
    hash_password,
    normalize_email,
    validate_email_shape,
    validate_password,
    verify_password,
)
from app.models import AuthIdentity, User
from app.services import settings_service
from app.services.session_service import (
    IssuedSession,
    issue,
    revoke,
    revoke_others,
)

logger = logging.getLogger(__name__)

#: 注册邮箱唯一约束名（§6.2）。**按约束名判**，不按 SQLSTATE：
#: `users.public_id` 也有 UNIQUE，凡 `23505` 就当"邮箱重复"会把另一种冲突误报成 409。
EMAIL_TAKEN_CONSTRAINT = "uq_auth_identities_provider_subject"


@dataclass(frozen=True)
class AuthResult:
    """一次注册/登录的产物。

    `session.raw_token` 只在 `Set-Cookie` 里出现一次（`IssuedSession` 已用
    `repr=False` 把它挡在 `repr()` 之外）；本对象因此可以安全地被日志或调试器打印。
    """

    public_id: uuid.UUID
    display_name: str | None
    session: IssuedSession


# ---------------------------------------------------------------------------
# 对外用例
# ---------------------------------------------------------------------------


def register(
    db: DbSession,
    *,
    email: str,
    password: str,
    display_name: str | None = None,
    user_agent: str | None = None,
) -> AuthResult:
    """注册并**自动登录**（D5），返回新用户标识与刚签发的会话。

    **三个校验的顺序不可颠倒**（§6.4.1 G0）：
    `normalize_email` → `validate_email_shape` → `validate_password`。
    形状校验只接受**已规范化**的输入（传入未规范化会抛 `not_normalized`），
    所以先规范化不是风格问题，是前提条件。

    唯一性**不在这里预先查**（那是 TOCTOU）：直接插入，让
    `uq_auth_identities_provider_subject` 把并发者串行化，再按约束名转 409。
    """
    # Phase 16：注册开关的判定点在这里，**早于**邮箱规范化、形状校验与 Argon2。
    # 关闭时这条路径不碰任何哈希，也不查库 —— 因此"关闭"既省资源，也不会因为
    # 耗时差异泄露"这个邮箱是否已注册"。
    #
    # 检查的是**服务端**开关（`system_settings`），不是前端入口是否可见：
    # 直接 POST 到本接口同样会被拒，这正是路线图要求的那条。
    if not settings_service.is_registration_open(db):
        raise RegistrationClosed()

    normalized = normalize_email(email)
    validate_email_shape(normalized)
    validate_password(password)
    # 哈希放在插入之前：与"该邮箱是否已存在"无关，因此不会因为重复注册而少算一次
    # Argon2 —— 注册路径的耗时不随"邮箱是否已注册"变化。
    secret_hash = hash_password(password)

    user = User(display_name=normalize_display_name(display_name))
    try:
        db.add(user)
        db.flush()  # 只为拿到自增 id 与 server_default 生成的 public_id
        db.add(
            AuthIdentity(
                user_id=user.id,
                provider="password",
                subject=normalized,
                secret_hash=secret_hash,
            )
        )
        db.flush()  # 唯一约束在这一步裁决

        # 两个字段在**提交之前**取出来：取值只依赖已经 flush 的行，与 `expire_on_commit`
        # 的配置无关。应用与测试的 Session 都设成 `expire_on_commit=False`
        # （`app/db/session.py` 的 sessionmaker），所以这里**不是**在防过期——
        # 目的是让"取响应字段"不依赖那个配置，也不在提交之后多一次 SELECT。
        public_id = user.public_id
        resolved_display_name = user.display_name

        issued = issue(db, user_id=user.id, user_agent=user_agent)
        db.commit()
    except IntegrityError as exc:
        # 先回滚再转换（D23）：不回滚的话，那条半成品 `users` 行会跟着调用方的
        # 下一次 commit 悄悄落库 —— 一个"永远登不进去的空账号"。
        _safe_rollback(db)
        if is_email_taken(exc):
            raise EmailTaken() from exc
        raise
    except Exception:
        # 除唯一约束外的任何失败（`issue()` 的 INSERT、`commit()` 本身、连接中断……）
        # 同样先尽力回滚再上抛原始异常。**这里不把异常翻译成业务错误**：注册失败
        # 只可能是"服务器没做完"，对外仍是 500，契约不变。
        _safe_rollback(db)
        raise

    # 只记 public_id：邮箱是个人数据（§12.1），口令与哈希永不进日志。
    # §12 的表格**没有**定义注册事件（注册后紧跟自动登录，由 `auth.login.success`
    # 覆盖），因此这里不擅自发明事件名，仍是普通业务日志。
    logger.info("account registered: user_public_id=%s", public_id)
    return AuthResult(public_id=public_id, display_name=resolved_display_name, session=issued)


def login(
    db: DbSession,
    *,
    email: str,
    password: str,
    user_agent: str | None = None,
) -> AuthResult:
    """校验口令并签发**新**会话；任何失败都抛同一个 401。

    **拒绝会话固定**：本函数不接受、也不复用请求带来的任何 Cookie。每次登录
    都是一条全新的 `sessions` 行（§7.1 第 3 行）—— 若复用客户端给的令牌，
    攻击者就能先"种"一个他已知的令牌，再诱使受害者用它登录。
    """
    normalized = normalize_email(email)

    identity = db.execute(
        select(AuthIdentity).where(
            AuthIdentity.provider == "password",
            AuthIdentity.subject == normalized,
        )
    ).scalar_one_or_none()

    if identity is None or identity.secret_hash is None:
        # 等时：账号不存在时也真做一次同参数的 Argon2 运算。
        # 若这里直接 return，响应会快 ~72ms —— 那就是一个可靠的枚举判据。
        dummy_verify()
        _log_login_failure("no_identity", normalized)
        raise _invalid_credentials()

    verified, _needs_rehash = verify_password(password, identity.secret_hash)
    if not verified:
        _log_login_failure("bad_password", normalized)
        raise _invalid_credentials()

    user = db.get(User, identity.user_id)
    if user is None:  # pragma: no cover - 外键 NOT NULL + ON DELETE CASCADE 下不可达
        _log_login_failure("no_identity", normalized)
        raise _invalid_credentials()

    # Phase 16：停用账号不能登录。**与"密码错"完全同形**（同一个 401、同样已经
    # 做过一次 Argon2、同样不建会话）。若这里返回 403 或换一句文案，就等于对外
    # 提供了一个"这个邮箱存在且被停用了"的探测接口。
    if not user.is_active:
        _log_login_failure("disabled", normalized)
        raise _invalid_credentials()

    public_id = user.public_id
    resolved_display_name = user.display_name

    issued = issue(db, user_id=user.id, user_agent=user_agent)
    db.commit()

    audit.login_succeeded(
        user_public_id=public_id,
        session_id=issued.session_id,
        user_agent=user_agent,
    )
    return AuthResult(public_id=public_id, display_name=resolved_display_name, session=issued)


# ---------------------------------------------------------------------------
# 资料读取（GET /auth/me）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UserProfile:
    """`/auth/me` 的对外投影。"""

    public_id: uuid.UUID
    display_name: str | None
    #: 邮箱（`auth_identities.subject`）。开发身份没有身份行，因此为 `None` ——
    #: 这比编一个假邮箱好，也顺带说明"这个账号不是通过注册流程创建的"。
    email: str | None
    #: 角色（Phase 16）。与 `UserContext.role` 同源（都读 `users.role`），
    #: 前端用它决定是否显示 `/admin` 入口；授权不依赖它。
    role: str = "user"


def get_profile(db: DbSession, *, user_id: int) -> UserProfile | None:
    """读取本人资料；用户不存在时返回 `None`（由调用方转 401）。

    只按 `user_id` 查：这是服务端解析出的身份，不是客户端传参，因此不存在越权面。
    邮箱取 `provider='password'` 的那条身份 —— Phase 3 只有这一种 provider。
    用 `first()` 而不是 `scalar_one()`：同一用户理论上可能有多条身份
    （将来的第三方登录），`scalar_one()` 会在那种情况下抛异常，而"取第一条"
    在本阶段语义明确。
    """
    user = db.get(User, user_id)
    if user is None:  # pragma: no cover - 会话存在即外键保证用户存在
        return None

    email = db.execute(
        select(AuthIdentity.subject)
        .where(
            AuthIdentity.user_id == user_id,
            AuthIdentity.provider == "password",
        )
        .order_by(AuthIdentity.id)
        .limit(1)
    ).scalar_one_or_none()

    return UserProfile(
        public_id=user.public_id,
        display_name=user.display_name,
        email=email,
        role=user.role,
    )


# ---------------------------------------------------------------------------
# 写操作：退出 / 撤销指定会话 / 改密（T8b；§7.1 / §9.6 / §10）
#
# 三个函数都是**用例级**服务（D23）：它们拥有事务、在末尾 `commit()`。
# 路由一行提交都不写 —— 路由拿到的 `Session` 只是一个句柄。
# `session_service` 的 `revoke` / `revoke_others` 按 D17 只执行、不提交，
# 因此"改密时更新 `secret_hash` 与撤销其他会话"能落在**同一个**事务里：
# 任何一半失败都不会留下"密码改了但旧设备还在"或反之。
# ---------------------------------------------------------------------------

#: `DELETE /auth/sessions/{id}` 使用的撤销原因。
#:
#: **2026-10-27 裁决改为 `logout`**（Round 22 曾按任务说明写成 `admin`）：
#: §6.3 对 `admin` 的定义是"被管理员踢掉"，而本端点是用户在自己的设备列表里
#: 删掉自己的一台设备 —— 不是管理员行为。审计日志里这个值会被当事实读，
#: 写错会把"用户自己收回了旧设备"误导成"管理员介入过"。
#:
#: 代价是"退出当前设备"与"删掉其他设备"在审计里目前无法区分。要区分须**新增**枚举值
#: （如 `device_deleted`）+ 一个 CHECK 约束迁移 —— 本阶段不做（不建迁移）。
SESSION_DELETE_REASON = "logout"


def logout(db: DbSession, *, user_id: int, session_id: int) -> bool:
    """撤销**当前**会话（`reason='logout'`）并提交；返回是否真的撤销了。

    **幂等来自条件 UPDATE**（`session_service.revoke` 的 `revoked_at IS NULL`）：
    重复调用第二次 `rowcount == 0`，不是错误。路由对两种情况一律返回 204 ——
    对客户端来说"我已经不在了"和"我刚被你删掉"应当没有区别，区分它们只会
    给"这个令牌刚刚还有效吗"提供一条侧信道。

    `user_id` 必须来自 `UserContext`：它进 WHERE，所以拿别人的 `session_id`
    调这里命中 0 行，撤销不了任何东西。
    """
    revoked = revoke(db, session_id=session_id, user_id=user_id, reason="logout")
    db.commit()
    if revoked:
        # 只有真的撤掉了才记事件：重复退出（幂等 204）没有状态变更，
        # 记一条"退出"会让审计里出现比真实会话数更多的退出记录。
        audit.logged_out(session_id=session_id)
    return revoked


def revoke_session(db: DbSession, *, user_id: int, session_id: int) -> bool:
    """撤销该用户自己的**另一台**会话并提交；返回是否真的撤销了。

    返回 `False` 的三种情况（不存在 / 不属于该用户 / 已撤销）**刻意不区分**，
    路由把它们统一映射成 404：如果"存在但不属于你"返回 403、"不存在"返回 404，
    那就是一个可枚举所有 `sessions.id` 的接口（§9.6、§16.1 的"他人 → 404 而非 403"）。

    撤销自己当前这条会话也走这个函数：`revoke` 只改数据库，不清 Cookie，
    下一次请求自然 401（§7.1 的"退出 → 会话失效"）。路由层不会为它特判 ——
    特判会让"删掉自己这台设备"和"删掉别人那台"出现两条不同的代码路径。
    """
    revoked = revoke(db, session_id=session_id, user_id=user_id, reason=SESSION_DELETE_REASON)
    db.commit()
    if revoked:
        audit.session_revoked(reason=SESSION_DELETE_REASON, session_id=session_id)
    return revoked


def change_password(
    db: DbSession,
    *,
    user_id: int,
    session_id: int,
    current_password: str,
    new_password: str,
) -> int:
    """改密：校验当前密码 → 更新 `secret_hash` → 撤销其他会话；返回撤销条数。

    ## 顺序是刻意的

    1. **先验当前密码**（`401 invalid_credentials`），再校验新口令策略（`422`）。
       反过来的话，一个没有当前密码的人可以先探到"这个口令合规吗"—— 策略本身
       是公开的，但"先认证、再处理载荷"是更不容易出错的那条规则。
    2. **哈希先于撤销**：`hash_password` 是唯一可能慢/可能失败的一步（Argon2 内存
       上限、信号量超时）。把它放在撤销之前，失败时整个事务回滚，旧口令仍然可用
       —— 不会出现"密码没改成，其他设备却被踢光了"。
    3. **`session_id` 是当前会话**，`revoke_others` 保留它。改密后当前设备不掉线，
       否则用户刚改完密码就被踢出，会以为改密失败了（U11：需要明确告知的那一条）。

    ## 为什么新口令要在这里再校验一次

    `hash_password` 内部也会调 `validate_password`，但那是"写入前的最后一道"。
    显式调用的目的是让 `422` 在**进入哈希闸门之前**发生 —— 不合规的口令不该
    占用并发额度（§8.3 的 1–4 个槽位在登录风暴时是稀缺资源）。
    """
    identity = db.execute(
        select(AuthIdentity)
        .where(
            AuthIdentity.user_id == user_id,
            AuthIdentity.provider == "password",
        )
        .order_by(AuthIdentity.id)
        .limit(1)
    ).scalar_one_or_none()

    if identity is None or identity.secret_hash is None:
        # 开发身份没有 `auth_identities` 行，因此没有任何口令能"正确"。
        # 仍然做一次等时假校验：让本路径与"身份存在但密码错"耗时同量级。
        dummy_verify()
        raise _invalid_credentials()

    verified, _needs_rehash = verify_password(current_password, identity.secret_hash)
    if not verified:
        logger.warning("password change rejected: reason=bad_current_password")
        raise _invalid_credentials()

    validate_password(new_password)
    identity.secret_hash = hash_password(new_password)
    db.flush()

    revoked = revoke_others(
        db,
        user_id=user_id,
        keep_session_id=session_id,
        reason="password_change",
    )
    db.commit()

    # 审计事件（§12 的 `auth.password.changed`）：只记 public_id 与撤销条数，
    # **绝不**记新旧口令或 `secret_hash`。`public_id` 需要多查一次 `users` ——
    # 改密是低频操作，这一次查询换来"审计里能定位到人"是划算的。
    user = db.get(User, user_id)
    audit.password_changed(
        user_public_id=user.public_id if user is not None else None,
        revoked_sessions=revoked,
    )
    if revoked:
        # 批量撤销只拿得到条数（`revoke_others` 不回 id 列表），因此记 count 而不是
        # 伪造一个 `session.id`。要逐条 id 得让它 `RETURNING id` —— 那会改动 T3
        # 已定稿的构件级服务，不在 T9 范围。
        audit.session_revoked(reason="password_change", count=revoked)
    return revoked


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def normalize_display_name(value: str | None) -> str | None:
    """`"  "` / `""` → `None`（D27）。

    schema 已做一次（`mode="before"`），这里再收一次是因为本函数也可被脚本直接调用：
    "空串与 NULL 是两件事"只在一个地方落地，才不会出现"注册接口归一了、脚本没归一"。
    """
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def violated_constraint(exc: IntegrityError) -> str | None:
    """从 `IntegrityError` 里取出**被违反的约束名**。

    依赖 psycopg3 的诊断对象（`exc.orig.diag.constraint_name`）。取不到就返回 `None`
    —— 此时调用方必须把异常继续上抛，**不能**猜成"邮箱重复"。

    一个容易踩的点：Postgres 对**唯一索引**（`unique=True, index=True` 的列，如
    `users.public_id` → `ix_users_public_id`）报的也是索引名，不一定是 `uq_` 开头的
    约束名。所以判据只能是"等于预期的那一个名字"，不能是"以 `uq_` 开头"。
    """
    diag = getattr(getattr(exc, "orig", None), "diag", None)
    name = getattr(diag, "constraint_name", None)
    return name if isinstance(name, str) else None


def is_email_taken(exc: IntegrityError) -> bool:
    """只有**邮箱唯一约束**被违反才算"邮箱已注册"。

    刻意不写 `exc.orig.pgcode == "23505"`：`users.public_id` 也有 UNIQUE 约束，
    按 SQLSTATE 判会把"UUID 撞车"这类完全不同的错误报成 409 email_taken，
    让真正的故障隐藏在一个业务错误后面。
    """
    return violated_constraint(exc) == EMAIL_TAKEN_CONSTRAINT


def _safe_rollback(db: DbSession) -> None:
    """尽力回滚；**回滚自身失败时只记一行日志，绝不覆盖原始异常**。

    为什么必须包一层：`commit()` 因连接断开而失败时，`rollback()` 往往也会失败
    （连接已经不可用）。若让它直接上抛，调用方拿到的是"回滚也失败了"，
    而"注册究竟为什么失败"这个原始成因当场丢失 —— 排障方向会被带偏到一个
    与故障无关的地方。

    ## 这里**不**承诺什么

    回滚只对"确实没提交"的情况有效。`commit()` 抛错时提交结果可能已经落库
    （COMMIT 已送达服务端、应答在返回途中丢失），此时回滚无事可做，本函数
    也不会知道 —— 它只保证"尽力清理并在失败时保持安静"。

    ## 为什么先回滚再判 `is_email_taken`

    `IntegrityError` 对象自身携带 psycopg 的 `diag`，回滚不会销毁它；而"先判后滚"
    会在判完之后、回滚之前留一个可能再次失败的窗口。顺序按 D23 的原文：
    **先 `rollback()`、再转换**。
    """
    try:
        db.rollback()
    except Exception:  # noqa: BLE001 - 本函数唯一的职责就是吞掉回滚失败，绝不让它覆盖原始异常
        # **只记固定文本，不记 `exc_info`**（2026-10-30 修）：
        # 异常消息与堆栈里可能出现 DSN、会话令牌、邮箱，而 `RedactionFilter` 覆盖不到
        # 异常堆栈 —— `exc_info` 是 formatter 在过滤器之后渲染的（实测：同一段敏感文本
        # 作为普通消息会被脱敏，作为异常消息则原样输出）。
        # 排障不依赖这一行：原始异常由调用方上抛，对外 500 带着 `request_id`，
        # 真正的成因在触发它的那层。
        logger.warning("register rollback failed; original exception preserved (details withheld)")


def _invalid_credentials() -> InvalidCredentials:
    """两条失败路径**共用**的错误对象（`details` 恒为 `None`，保证 §10.5 A2 成立）。

    抽成类之后，"两条路径同形"不再是"两处各写一份相同的参数"（那种约定迟早漂移），
    而是"两处构造同一个类"——想不相等都做不到。
    """
    return InvalidCredentials()


def _log_login_failure(reason: str, normalized_email: str) -> None:
    """记录失败成因，但**不记邮箱明文**（§12.1）。

    哈希与脱敏规则都不在这里 —— `audit.login_failed` 调 `redact.email_fingerprint()`，
    全项目只有那一份实现。之前这里自己算过一遍 `sha256(...)[:8]`，两处并存时
    任何一处改了截断长度，历史日志的指纹就对不上了。
    """
    audit.login_failed(reason=reason, email=normalized_email)
