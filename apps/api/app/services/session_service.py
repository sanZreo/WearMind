"""会话服务（Phase 3 / T3）：签发、解析、撤销、批量撤销、过期清理。

设计依据：`docs/design/phase3-auth-design.md` §7.1（令牌形态与四判据）、
§7.2（滑动续期，本轮**不接线**）、§7.4（并发与清理边界）、§12.1（日志禁入清单）。

## 这个模块拥有什么、不拥有什么

**拥有**：令牌生成、`SHA-256` 摘要、四判据校验 SQL、撤销语句、清理语句。
**不拥有事务边界**：五个函数**都不 commit**。

这一条与 `ItemRepository`（写方法内部 `commit()`）**刻意不同**，理由不是风格：

- 会话的写入永远与"别的东西"同属一个工作单元 —— 注册要同时建 `users` +
  `auth_identities` + `sessions`；改密要同时写 `secret_hash` 并把其它会话置为
  `password_change`。若本模块自己 commit，就等于把调用方尚未写完的半成品一起提交，
  这正是设计文档 §15.1 警告的"连坐"事故（用户收到 500，数据却变了）。
- 反过来，"忘了 commit" 不会静默：解析侧查不到刚签发的会话，登录测试立刻红。

## 令牌：哈希的是"传输形态的字符串"（§7.1，精确到字节）

    raw  = base64url(secrets.token_bytes(32)) 去填充 → 43 个 ASCII 字符
    hash = SHA-256( raw 的 ASCII 字节 )               → 32 字节，存 BYTEA

**不是**对 32 字节随机源直接取摘要。两者差一步 base64 编码，混淆会让"库里算出来的
摘要"与"请求里送上来的令牌"永远对不上，而且不会有任何报错，只是所有人都登不进去。
**也不对令牌用 Argon2**：会话令牌是 256 bit 均匀随机，慢哈希只会在每个请求上多烧几十毫秒，
换不到任何安全性（§7.1 第 6 行）。

## 解析为什么不写库（一处必须说清的设计冲突）

§7.2 的表格里有一行"过期后的收尾：读到'存在但已过期'的行时，best-effort 写
`revoked_at` + `revoked_reason`"。但那与 §15.1 裁决的 A 方案正面冲突：

> 解析阶段（`resolve` + `renew`，即 T7 的 `resolve_user_context` 全路径）
> **除续期外没有任何 INSERT/UPDATE/DELETE**；出现第二个写入 → 改用 B。

A 方案是**后拍板且更严**的一条（它决定了 `commit()` 放哪里），而"过期收尾写"
只是 §7.2 表格里的一句 hope。两者不能同时成立：在 `resolve` 里写 `revoked_at`，
`renew_last_seen` 的 `commit()` 就会把这行一起提交，A 方案的边界当场失效。

因此本轮 `resolve` **纯读**，不写任何东西，也不接线 `renew_last_seen`。
这条冲突**未裁决**，已记入报告；T7 接线前必须先决定：要么把过期收尾移出解析阶段
（例如交给 `purge_expired` / 一个独立的收尾步骤），要么整体改用 B（独立短事务）。

## 通知：本轮**没有** `renew` 包装函数

设计文档 §15 的 T3 行把 `renew` 列为产出，但续期的事务边界已经单独落在
`app/services/session_renewal.py::renew_last_seen`（S1 裁决 A），包一层只是转发。
本轮范围明确排除"接线续期"，因此 `renew` 不写在这里 —— 差异已记入报告，
由 T7 或 §15 的修订收口。

## 清理的保留期是**必填参数**，不是默认值

§7.4 只说"把超绝对期 **N** 天后的行物理删除或归档"，**N 没有定**。
所以 `purge_expired(retention_days=...)` 要求调用方显式给出 N —— 本模块**不替产品
做决定**，也不设默认值（设了默认值就等于在一行常量里偷偷定了策略，
而且没人会再回来看这个数字）。N 定下来之前，本函数可以调用，但调用点必须写明依据。

删除判据只有一条，且故意保守：

    absolute_expires_at <= now() - N 天   → 物理删除

- 绝对到期是**硬上限**，一旦越过就再也不可能变回有效会话，所以这条判据永远
  不可能删掉一个还能用的会话（这是本函数唯一不可退让的性质）；
- 已撤销但尚未到绝对期的行**不删**：`revoked_at` 的审计价值随时间衰减，
  但"提前删除"是不可逆的，而多留几行只是占空间；
- 空闲过期（`last_seen_at` 超 7 天）**单独不构成删除理由**：这类行的
  `absolute_expires_at` 还在未来，删了会丢掉"用户最后一次活跃是什么时候"，
  而 `purge` 的触发频率远高于审计需求的变化频率。
- 代价已承认：一行最长可存活 `absolute 30 天 + N 天`。清理性能需要的
  `absolute_expires_at` 索引属设计明确列为"后续再加"（§6.3 索引表只有两条），
  本轮**不建**，也不用 Python 分页去掩盖它。

## 日志

只记事件与数量，不记令牌、摘要、邮箱、密码（§12.1）。因此：

- `IssuedSession.raw_token` 用 `field(repr=False)`：数据类默认的 `repr` 会把
  令牌原样打出来，而 `logger.info("%s", issued)` 这种写法在排障时太容易写出来。
- `ResolvedSession` **不含 `token_hash`**：T8 的 CSRF 令牌以 `token_hash` 为 HMAC key，
  需要时用 `hash_session_token(raw)` 现算，而不是让它跟着一个会被随手打印的对象到处走。
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import string
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, insert, literal_column, select, text, update
from sqlalchemy.orm import Session as DbSession

from app.models.auth_session import REVOKED_REASONS, Session
from app.services.session_renewal import renew_last_seen

logger = logging.getLogger(__name__)

# --- 常量（数值全部来自 §7.1 的表格，不在这里重新定义语义）--------------------
#: `secrets.token_bytes(32)` = 256 bit（§7.1 第 1 行）
TOKEN_BYTES = 32
#: base64url 无填充后固定 43 字符（§7.1 第 2 行）
TOKEN_LENGTH = 43
#: 空闲超时 7 天（§7.1「空闲超时」行，判据用 `last_seen_at`）
IDLE_TIMEOUT_DAYS = 7
#: 绝对超时 30 天（§7.1「绝对超时」行，签发时写死，不因活跃而延长）
ABSOLUTE_TIMEOUT_DAYS = 30
#: `sessions.user_agent` 的列宽（VARCHAR(255)，按**字符**计，见 `_normalize_user_agent`）
MAX_USER_AGENT_LENGTH = 255

#: base64url 的字母表，不含 `=`（无填充）。长度 + 字符集就是 §7.1 第 2 步的全部判据。
_TOKEN_ALPHABET = frozenset(string.ascii_letters + string.digits + "-_")


@dataclass(frozen=True)
class IssuedSession:
    """一次签发的产物。`raw_token` 是**唯一**一次可以看到明文令牌的地方。

    调用方拿到后必须立刻：① 写进 `Set-Cookie`（`HttpOnly`，§9.1）；
    ② 丢掉引用。落库的只有摘要，库泄漏也拿不到可用令牌（§7.1）。
    """

    session_id: int
    issued_at: datetime
    last_seen_at: datetime
    absolute_expires_at: datetime
    #: `repr=False` 不是洁癖：`repr()` 会进日志、进异常消息、进调试器输出。
    raw_token: str = field(repr=False)


@dataclass(frozen=True)
class ResolvedSession:
    """解析成功的会话。**不含 `token_hash`**，理由见模块 docstring 的「日志」段。

    没有 `user_agent` / `revoked_at`：解析路径只需要"这个请求属于谁、会话什么时候到期"，
    多带的每个字段都会成为将来某次 `logger.info("%s", resolved)` 的泄漏面。
    """

    session_id: int
    user_id: int
    issued_at: datetime
    last_seen_at: datetime
    absolute_expires_at: datetime


# ---------------------------------------------------------------------------
# 令牌
# ---------------------------------------------------------------------------


def new_session_token() -> str:
    """生成一枚新的会话令牌：32 字节密码学安全随机数 → base64url 去填充（43 字符）。

    用 `secrets` 而不是 `random`：后者是 Mersenne Twister，观测到足够输出即可预测后续值。
    """
    raw = secrets.token_bytes(TOKEN_BYTES)
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def hash_session_token(raw_token: str) -> bytes:
    """令牌的存储形态：`SHA-256(传输形态字符串的 ASCII 字节)`，32 字节（§7.1）。

    前置条件：`raw_token` 是 base64url 的 ASCII 字符串（`new_session_token()` 的产物
    或经 `is_well_formed_token()` 校验过的输入）。传入非 ASCII 会抛 `UnicodeEncodeError`
    —— 刻意不加 `errors="ignore"`：那会把不同的非法输入折叠成同一个摘要。

    公开此函数是为了 T8：CSRF 令牌以 `token_hash` 作 HMAC key，需要从 Cookie 原值现算，
    不必让摘要挂在 `ResolvedSession` 上到处传递。
    """
    return hashlib.sha256(raw_token.encode("ascii")).digest()


def is_well_formed_token(raw_token: object) -> bool:
    """长度恰好 43 且每个字符都在 base64url 字母表内。

    §7.1 第 2 步明确禁止任何"宽容处理"：**不 trim、不补 padding、不纠正大小写**。
    每一种宽容都会扩大等价令牌集合 —— 例如允许补 `=` 就等于让 43 字符与 44 字符
    指向同一个会话，等于把有效熵按比例削掉。
    """
    if not isinstance(raw_token, str):
        return False
    if len(raw_token) != TOKEN_LENGTH:
        return False
    return all(ch in _TOKEN_ALPHABET for ch in raw_token)


# ---------------------------------------------------------------------------
# 签发
# ---------------------------------------------------------------------------


def issue(db: DbSession, *, user_id: int, user_agent: str | None = None) -> IssuedSession:
    """为 `user_id` 签发一条新会话，返回**仅此一次**可见的明文令牌。

    时间全部由**数据库**决定（`now()`），不接受调用方传入的 `datetime`：

    - `issued_at` / `last_seen_at` = `now()`
    - `absolute_expires_at` = `now() + 30 days`

    理由与 §7.1 把四判据写进 SQL 是同一条：会话的生死由数据库时钟裁决，
    若签发时用应用进程时钟、校验时用 `now()`，两者的漂移会直接变成"刚登录就过期"
    或"过期了还能用"，而且只在跨机器部署时才暴露。

    **不 commit**（见模块 docstring）。也不接受外部传来的令牌：登录必须新建会话，
    绝不复用客户端送来的值，否则就是会话固定（§7.1「登录时」行）。
    """
    raw_token = new_session_token()
    # INSERT ... RETURNING：时间由数据库算，再把算出来的值原样取回。
    # 不先 `SELECT now()` 再在 Python 里加 30 天 —— 那是两次往返，且两次之间的
    # 时间差会把"两个时钟"的差异重新混进来。这样"写进去的"与"返回给调用方的"
    # 是同一批值，测试可以直接拿它们跟库里的行逐字段比对。
    row = db.execute(
        insert(Session)
        .values(
            user_id=user_id,
            token_hash=hash_session_token(raw_token),
            issued_at=func.now(),
            last_seen_at=func.now(),
            absolute_expires_at=_days_after_now(ABSOLUTE_TIMEOUT_DAYS),
            user_agent=_normalize_user_agent(user_agent),
        )
        .returning(
            Session.id,
            Session.issued_at,
            Session.last_seen_at,
            Session.absolute_expires_at,
        )
    ).one()

    return IssuedSession(
        session_id=row.id,
        issued_at=row.issued_at,
        last_seen_at=row.last_seen_at,
        absolute_expires_at=row.absolute_expires_at,
        raw_token=raw_token,
    )


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def _active_session_predicates() -> tuple[object, ...]:
    """「这条会话仍然活跃」的三条件（§7.1 四判据里除令牌哈希外的全部）。

    **必须是唯一一份定义**，由 `resolve` 与 `list_active_sessions` 共用。

    理由不是省代码，而是防一类特定的事故：列表说"你有 3 个活跃设备"、其中 2 个
    一用就 401 —— 用户的第一反应是"账号被盗了"。两份各写一遍的判据一定会漂移，
    而漂移方向通常是"列表忘了排除过期行"（因为列表只查 `revoked_at IS NULL`
    看起来就够了）。
    """
    return (
        Session.revoked_at.is_(None),
        Session.absolute_expires_at > func.now(),
        Session.last_seen_at > _days_before_now(IDLE_TIMEOUT_DAYS),
    )


def resolve(db: DbSession, raw_token: str | None) -> ResolvedSession | None:
    """按原始令牌解析出有效会话；任何失败一律返回 `None`。

    **四个判据全部写在 SQL 里**（§7.1），不取出来再用 Python `if` 判 ——
    这是为了两件事：① 不会出现"查到了但漏判一个分支"；② 并发撤销（另一事务刚
    提交 `revoked_at`）在 READ COMMITTED 下被同一条语句的快照正确排除。

        token_hash 查不到            → 无行（伪造 / 已被清理）
        revoked_at IS NOT NULL       → 无行（退出 / 改密被踢 / 管理员）
        absolute_expires_at <= now() → 无行（绝对过期）
        last_seen_at <= now() - 7d   → 无行（空闲过期）

    边界刻意取"`<=` 即无效"：与 §7.1 的判据块（`now() >= absolute_expires_at → 无效`、
    `now() - last_seen_at >= 7d → 无效`）逐字一致，而不是用 `>` 写成相反方向 ——
    同一件事写两遍且方向相反，早晚有一处写错，而这类错误只会表现为"偶尔提前/推迟一秒"。

    **失败不区分原因**：令牌格式错、查不到、已撤销、已过期，对外必须是同一个结果
    （§10：不能成为探测手段）。要区分原因只能走日志/审计，且 T3 不做 ——
    在解析阶段写任何东西都会破坏 §15.1 的 A 方案，见模块 docstring。

    用户是否还存在不单独查：`sessions.user_id` 是 `NOT NULL` 外键 + `ON DELETE CASCADE`，
    用户被删时这些行早已不存在，"会话存在但用户不存在"在数据库层面不可达。
    多一次 JOIN 只会多一个可以写错的分支，而不会多一层保证。
    """
    if not is_well_formed_token(raw_token):
        return None
    assert isinstance(raw_token, str)  # 供类型收窄；上一行已保证

    row = db.execute(
        select(
            Session.id,
            Session.user_id,
            Session.issued_at,
            Session.last_seen_at,
            Session.absolute_expires_at,
        ).where(
            Session.token_hash == hash_session_token(raw_token),
            *_active_session_predicates(),
        )
    ).first()

    if row is None:
        return None

    return ResolvedSession(
        session_id=row.id,
        user_id=row.user_id,
        issued_at=row.issued_at,
        last_seen_at=row.last_seen_at,
        absolute_expires_at=row.absolute_expires_at,
    )


# ---------------------------------------------------------------------------
# 拒绝成因（T9；**只进日志**，绝不进响应 —— §10）
# ---------------------------------------------------------------------------

#: `describe_rejection()` 的返回值。`unknown` 同时覆盖"格式不对"与"没这行"：
#: 两者的区别对排障没有价值，而对攻击者有价值（格式探测）。
REJECTION_UNKNOWN = "unknown"
REJECTION_REVOKED = "revoked"
REJECTION_ABSOLUTE_EXPIRED = "absolute_expired"
REJECTION_IDLE_EXPIRED = "idle_expired"
#: 按下面的判据看这是条**活跃**会话 —— 也就是说"本函数认为它没被拒"。
#: 本函数只在 `resolve` 已经返回 `None` 的路径上被调用，所以在那里出现这个值，
#: 说明两份判据已经不一致（bug）。日志里必须显眼，而不是被当成又一条普通 401。
#: 单独跑本函数做判据对照时，它的含义就是"活跃"（见 `test_describe_rejection_…`）。
REJECTION_NOT_REJECTED = "not_rejected"


def describe_rejection(db: DbSession, raw_token: str | None) -> str:
    """`resolve` 拒绝这条令牌的**成因**（只用于日志）。

    ## 为什么是独立的第二条查询

    `resolve` 的四个判据全在 SQL 里，`None` 就是"某一条不满足"，拿不到是哪一条。
    把 `resolve` 改成返回成因会动 T3 已定稿的构件级契约（D17 区域），而这里只需要
    在**已经要返回 401** 的那条路径上多一次按唯一索引的点查询 ——— 失败路径的
    额外开销由限流（T6）兜住，成功路径一次都不付。

    ## 与 `resolve` 的判据必须**互为补集**

    | `resolve` 认为有效 | 本函数认为失效 |
    |---|---|
    | `absolute_expires_at > now()` | `absolute_expires_at <= now()` |
    | `last_seen_at > now() - 7d` | `last_seen_at <= now() - 7d` |

    "一边 `>`、一边 `<`"会在边界上留一个谁都说不清的空隙，所以这里刻意写成
    **正好的补集**，并由 `test_describe_rejection_agrees_with_resolve` 对四种
    构造状态逐一验证"resolve 拒绝 ⟺ 本函数给出非活跃成因"。
    """
    if not is_well_formed_token(raw_token):
        return REJECTION_UNKNOWN
    assert isinstance(raw_token, str)  # 供类型收窄；上一行已保证

    row = db.execute(
        select(
            case(
                (Session.revoked_at.is_not(None), REJECTION_REVOKED),
                (Session.absolute_expires_at <= func.now(), REJECTION_ABSOLUTE_EXPIRED),
                (
                    Session.last_seen_at <= _days_before_now(IDLE_TIMEOUT_DAYS),
                    REJECTION_IDLE_EXPIRED,
                ),
                else_=REJECTION_NOT_REJECTED,
            )
        ).where(Session.token_hash == hash_session_token(raw_token))
    ).first()

    return REJECTION_UNKNOWN if row is None else str(row[0])


# ---------------------------------------------------------------------------
# 活跃会话列表（T7）
# ---------------------------------------------------------------------------

#: 单次返回的活跃会话上限（2026-10-26 裁决 B-1）。
ACTIVE_SESSION_LIMIT = 50


@dataclass(frozen=True)
class ActiveSession:
    """一行"活跃会话"的对外投影。

    刻意不含 `revoked_reason`（裁决 B-4）：列表只含未撤销行，该字段恒为 NULL；
    若将来放宽判据把已撤销行也列出来，它会告诉一个已控制会话的攻击者
    "管理员刚刚做了什么" —— 那是反向信息泄漏。
    """

    session_id: int
    issued_at: datetime
    last_seen_at: datetime
    user_agent: str | None
    #: 是否为**当前请求**所属的会话（裁决 B-3）。客户端读不到 `HttpOnly` Cookie，
    #: 无法自己判断，必须由服务端算出来，否则"别删错设备"这个 UX 无法实现。
    current: bool = False


def list_active_sessions(
    db: DbSession,
    *,
    user_id: int,
    current_session_id: int | None = None,
    limit: int = ACTIVE_SESSION_LIMIT,
) -> list[ActiveSession]:
    """列出该用户**当前真正可用**的会话（§14 / 裁决 B-1~B-4）。

    判据与 `resolve` 共用 `_active_session_predicates()`：列表必须与鉴权同口径，
    否则会出现"列表说活跃、请求说 401"这种让用户误判账号被盗的不一致。

    排序 `last_seen_at DESC, id DESC`：`id` 作为 tie-breaker **不是可选项** ——
    同一秒内的多次续期会让 `last_seen_at` 完全相同，只按它排序时 PG 的返回顺序
    不稳定，用户会看到列表"自己跳"。`(last_seen_at, id)` 也正好是 keyset 分页的
    天然游标，将来要翻页不必改排序。

    `limit` 默认 50（裁决 B-1）：不设上限的查询会随"每次登录一行 + 最长 30+N 天
    存活"持续变重。超额时**静默截断**，不返回 truncated 标志 —— 多一次 COUNT
    换一个用户不会据此做决策的布尔值并不值得，文档写明上限即可。

    只查本人：`user_id` 是必填关键字参数，越权在 SQL 层就不可能发生。
    """
    if limit < 1:
        raise ValueError("limit 必须 ≥ 1")

    rows = db.execute(
        select(
            Session.id,
            Session.issued_at,
            Session.last_seen_at,
            Session.user_agent,
        )
        .where(Session.user_id == user_id, *_active_session_predicates())
        .order_by(Session.last_seen_at.desc(), Session.id.desc())
        .limit(limit)
    ).all()

    return [
        ActiveSession(
            session_id=row.id,
            issued_at=row.issued_at,
            last_seen_at=row.last_seen_at,
            user_agent=row.user_agent,
            current=current_session_id is not None and row.id == current_session_id,
        )
        for row in rows
    ]


# ---------------------------------------------------------------------------
# 续期（P-1：包装归 T7，逻辑仍在 session_renewal）
# ---------------------------------------------------------------------------


def renew(db: DbSession, *, session_id: int) -> bool:
    """续期的**委托**入口（P-1 裁决 / §15.1 的 T7 五项之一）。

    只做转发，**不复制**条件 UPDATE，也不另写提交逻辑 —— 事务边界已经完整落在
    `session_renewal.renew_last_seen`。这里存在的唯一理由：让调用方（依赖层）
    从 `session_service` 一个模块就能拿到全部会话能力，而不必知道续期被拆到了
    另一个文件。

    返回值语义与 `renew_last_seen` 完全一致：`True` 仅当条件 UPDATE 恰好命中
    1 行**且** commit 成功，此时上层才允许下发 `Set-Cookie`。
    """
    return renew_last_seen(db, session_id)


# ---------------------------------------------------------------------------
# 撤销
# ---------------------------------------------------------------------------


def revoke(db: DbSession, *, session_id: int, user_id: int, reason: str) -> bool:
    """撤销指定会话；返回"本次是否真的撤销了"。

    **条件更新**（`revoked_at IS NULL` 在 WHERE 里），不是"先查再改"：

    - 并发下两个请求同时退出，只有一个 `rowcount == 1`，另一个为 0 —— 后者不是错误；
    - 已撤销的行不会被覆盖，因此 `revoked_reason` 保留**第一次**撤销的真实原因
      （"用户退出" 不会被后来的 "admin 踢人" 改写，审计才不会说谎）。

    `user_id` 是**必填**而不是可选：`sessions.id` 是自增整数，可枚举。把归属写进
    WHERE 之后，"拿着别人的 session_id 调退出"命中 0 行，行为与"会话不存在"完全一致，
    既撤销不了别人，也探测不到别人有没有这个 id。

    返回 `False` 的三种情况（不存在 / 不属于该用户 / 已撤销）刻意不区分：
    调用方对它们应当做同一件事（清 Cookie、返回 200 或 401），区分只会制造泄漏面。
    """
    _ensure_reason_allowed(reason)

    result = db.execute(
        update(Session)
        .where(
            Session.id == session_id,
            Session.user_id == user_id,
            Session.revoked_at.is_(None),
        )
        .values(revoked_at=func.now(), revoked_reason=reason)
    )
    return result.rowcount == 1


def revoke_others(db: DbSession, *, user_id: int, keep_session_id: int, reason: str) -> int:
    """撤销该用户**除 `keep_session_id` 以外**的全部未撤销会话；返回撤销条数。

    典型调用点是改密（`reason='password_change'`，§7.1「改密」行）：当前会话保留，
    其余全下线 —— 被盗后用户能自己把别人的登录收回去。

    `user_id` 必须来自已验证的身份（`UserContext.user_id`）或可信内部参数，
    **不得**来自请求体：这条 SQL 的作用域完全由它决定，传错就是把别人的会话全踢了，
    而 `rowcount` 只会告诉你"踢了 3 条"，不会告诉你踢错了人。

    已撤销的行被 `revoked_at IS NULL` 排除，因此不会二次覆盖已有的撤销原因；
    `revoked_at` 与 `revoked_reason` 在同一条 UPDATE 里同时写入，
    天然满足 `ck_sessions_revocation_fields_consistent`（不会出现"只写一半"）。

    返回**条数**而不是布尔：改密后的审计事件要报"撤销了几个会话"（§12 表格）。
    """
    _ensure_reason_allowed(reason)

    result = db.execute(
        update(Session)
        .where(
            Session.user_id == user_id,
            Session.id != keep_session_id,
            Session.revoked_at.is_(None),
        )
        .values(revoked_at=func.now(), revoked_reason=reason)
    )
    return result.rowcount


def revoke_all_sessions(db: DbSession, *, user_id: int, reason: str) -> int:
    """撤销该用户**全部**未撤销会话（管理员停用 / 撤销会话用）；返回撤销条数。

    与 `revoke_others` 的差别只有一个：没有 `keep_session_id`。存在的理由是
    Phase 16 的管理动作必须把目标用户**所有**设备踢下线，包括调用方不可能知道
    id 的那些 —— 传一个"恰好不存在的 keep_session_id" 去绕过这个参数会让代码
    读起来像 bug。真正的差异用新函数表达，比给旧函数加一个 `keep: int | None`
    再在内部拼 `IS NOT NULL` 条件更不容易出错。

    `user_id` 必须是**目标用户**的内部 id，且只能来自管理服务的已授权上下文；
    它完全决定这条 UPDATE 的作用域，传错就是把无关用户的会话全踢了。

    与 `revoke` / `revoke_others` 一样**不 commit**（D17）：管理停用要把
    "改状态 + 撤会话 + 写审计"落进同一个事务。
    """
    _ensure_reason_allowed(reason)

    result = db.execute(
        update(Session)
        .where(Session.user_id == user_id, Session.revoked_at.is_(None))
        .values(revoked_at=func.now(), revoked_reason=reason)
    )
    return result.rowcount


# ---------------------------------------------------------------------------
# 清理
# ---------------------------------------------------------------------------

#: 判据只有一条，且用 `make_interval(days => :n)` 传参 —— 不做字符串拼接。
#: 之所以敢这么保守（只按绝对到期删），见模块 docstring「清理的保留期」段：
#: 越过绝对到期的行**不可能**再通过 §7.1 的四判据，所以这条 DELETE 删不掉活会话。
_PURGE_EXPIRED = text(
    """
    DELETE FROM sessions
     WHERE absolute_expires_at <= :cutoff
    """
)


def purge_expired(
    db: DbSession, *, retention_days: int, now: datetime | None = None
) -> int:
    """物理删除"越过绝对到期已经 `retention_days` 天"的会话，返回删除条数。

    `retention_days` **必填且没有默认值**：设计文档 §7.4 只写了"超绝对期 N 天后"，
    N 本身未定。给默认值等于在一行常量里替产品定策略，而且以后没人会回来核对它。

    为什么只按 `absolute_expires_at` 判：

    - 绝对到期是不可挽回的硬上限（§7.1），越过它的行无论撤销与否都不可能再有效；
    - 空闲过期（`last_seen_at` 早于 7 天）的行绝对期还没到，删了会丢掉
      "最后一次活跃在什么时候"，而清理是为了控制表大小，不是为了删证据；
    - 已撤销但未到绝对期的行同理保留：`revoked_reason` 是排障的主要线索，
      提前删除不可逆，多留几行只花磁盘。

    没有后台任务、没有批量循环：一次 DELETE 由调用方（运维脚本 / 将来的定时任务）
    决定频率与批次。引入调度器不在本阶段范围内（§7.4 末行）。

    **Phase 20 起**：常驻清理由 Worker 的 `maintenance` 任务承担，它用
    `db.retention.stale_session_ids` 按同一判据 (absolute_expires_at <= now-N)
    分批删除（有 `LIMIT`，不会一次锁住整表）。本函数保留给"一次性清理 / 脚本"，
    两者判据必须一致，改动时同时改。

    `now` 可注入：Worker 与测试共用同一时间基准，不在 SQL 里读数据库时钟。

    不打印令牌或凭据；只记条数。
    """
    if retention_days < 0:
        raise ValueError("retention_days 不能为负：负值会把尚未越过绝对到期的会话删掉")

    # 截止时刻由**应用时钟**算好再传进 SQL（`now` 参数便于测试与 Worker 共用同一基准）。
    # 不写 `now()`：那会让"现在几点"取决于数据库时钟，而 `absolute_expires_at`
    # 是应用时钟写的 —— 两者混用会让边界在跨时区/时钟漂移时变得不可复现。
    cutoff = (now or datetime.now(UTC)) - timedelta(days=retention_days)
    result = db.execute(_PURGE_EXPIRED, {"cutoff": cutoff})
    deleted = result.rowcount or 0
    if deleted:
        logger.info("清理过期会话 %d 条（绝对到期后保留 %d 天）", deleted, retention_days)
    return deleted


# ---------------------------------------------------------------------------
# 内部辅助
# ---------------------------------------------------------------------------


def _ensure_reason_allowed(reason: str) -> None:
    """在发 SQL 之前挡住非法原因，给一个立刻能看懂的报错。

    数据库的 `ck_sessions_revoked_reason_valid` 也会拦住它，但那时报的是
    `IntegrityError` + 约束名，且事务已被标记为失败；在服务层先挡一次，
    是"编程错误应当立刻炸在调用点"而不是"变成一次 500"。
    """
    if reason not in REVOKED_REASONS:
        raise ValueError(f"revoked_reason 必须是 {REVOKED_REASONS} 之一，收到 {reason!r}")


def _normalize_user_agent(value: str | None) -> str | None:
    """把 UA 收敛到列宽内：去首尾空白、空串归一为 `NULL`、超长按**字符**截断到 255。

    §6.3 只写了"截断存储"而没有给截断语义（字符还是字节、超长是截断还是拒绝），
    这是本轮补的**实现决定**（已记入报告，等设计文档收口）：

    - 按字符而非字节：列是 `VARCHAR(255)`，PostgreSQL 按字符计长。按字节截断会让
      中文 UA 在 85 个字符左右就被砍掉，而库里明明还有空间；
    - 截断而不拒绝：UA 是客户端可控的元数据，为它返回 400 等于让任何人用一个
      超长 UA 就让别人登不进来；截断只损失"我的登录设备"列表的显示精度；
    - 空串归一为 `NULL`：`""` 与"没有这个头"在业务上是一回事，存两种值只会让
      将来的查询多一个分支。
    """
    if value is None:
        return None
    trimmed = value.strip()
    if not trimmed:
        return None
    return trimmed[:MAX_USER_AGENT_LENGTH]


def _days_after_now(days: int):
    """`now() + interval 'N days'`（数据库时钟）。

    用 `literal_column` 而不是 `text`：前者是可比较的列元素，能直接出现在
    `values()` / 比较表达式里；`text` 只在少数位置被接受，容易在换一处写法时报错。
    `days` 是模块内常量（int），不来自任何外部输入。
    """
    return func.now() + literal_column(f"interval '{int(days)} days'")


def _days_before_now(days: int):
    """`now() - interval 'N days'`。参数来源同上，仅用于内部常量。"""
    return func.now() - literal_column(f"interval '{int(days)} days'")
