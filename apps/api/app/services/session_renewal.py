"""会话滑动续期的事务边界（Phase 3 / S1 裁决 A 的落地）。

## 为什么单独一个模块

续期是**解析阶段唯一的写操作**，它的事务边界不能散落在依赖层与路由之间：
`get_db_session` 只负责打开/关闭、路由与仓储负责各自的工作单元，而续期发生在
"解析身份"这一步 —— 谁提交它、什么时候提交，必须只有一处答案，否则同一条
`UPDATE` 会在两处被讨论成两种语义。

## 顺序纪律（违反即产生设计文档 §7.2 所说的"真空洞"）

**commit 成功是"上层允许下发 `Set-Cookie`"的前置条件。**

    rowcount == 1  →  commit()  →  返回 True   →  上层才把 Set-Cookie 交给响应
    rowcount != 1  →  什么都不做  →  返回 False  →  上层不发 Set-Cookie

反过来（先发 Cookie 再提交）会出现：浏览器按新的过期时间继续送 Cookie，
而服务端的 `last_seen_at` 还停在旧值，下一次请求直接判定空闲过期 ——
服务端与浏览器对"会话还剩多久"的认知分叉，且没有任何错误日志。

**禁止把 `commit()` 放进 `get_db_session` 的 `finally`。** 路由抛异常时 `finally`
也会执行，那样会把路由写到一半的半成品数据一并提交（用户收到 500，数据却变了）。
commit 只能发生在"这个事务里只可能有续期这一条写入"的时刻。

## A 方案的失效条件（T3 验收清单必须逐项核对）

本模块成立的前提是 **解析阶段只允许"续期"这一处写入**。一旦新增第二个解析期写入
（登录失败计数、`last_used_ip`、设备信息回填……），`commit()` 就会连带提交它，
边界不再可控 —— **届时必须改用 B（独立短事务）**，并重写本模块的测试。
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

#: 空闲多久才真正写一次 `last_seen_at`（与设计文档 §7.2 的 5 分钟阈值一致）。
#: 阈值存在的意义：每个请求都写会让写放大到不可接受，而续期本身只需要"不早于
#: 空闲超时前 5 分钟"这个精度。
IDLE_RENEWAL_MINUTES = 5

# 条件 UPDATE：判据与写入都用**数据库时间**（`now()`），不掺应用进程时钟 ——
# 否则多实例之间的时钟漂移会让"到底续没续"取决于哪台机器处理了请求。
#
# **四个条件，缺一不可**（§7.2 的"写入语句"行逐字对应）：
#   `id` 命中 → 是这条会话；
#   `revoked_at IS NULL` → 不复活已撤销/已退出的会话；
#   `absolute_expires_at > now()` → 不给已撞绝对上限的会话续命；
#   `last_seen_at < now() - 5min` → 节流，避免每个请求都写。
# 后两个条件是 2026-10-26 T7 补的：T3 的版本只有前两个，结果是
# 一个已被撤销的会话只要还有人拿着旧 Cookie 来，`last_seen_at` 就会继续前进 ——
# 鉴权上无害（`resolve` 已经拒绝它），但审计上会出现"已撤销却仍活跃"的行，
# 且绝对已过期的行同样会被无条件续命，与 §7.2 的表格不一致。
_RENEW_STATEMENT = text(
    """
    UPDATE sessions
       SET last_seen_at = now()
     WHERE id = :session_id
       AND revoked_at IS NULL
       AND absolute_expires_at > now()
       AND last_seen_at < now() - (:threshold_minutes * interval '1 minute')
    """
)


def renew_last_seen(session: Session, session_id: int) -> bool:
    """条件式续期：真的命中了才提交，并告诉调用方"可以发 Set-Cookie 了"。

    Args:
        session: 请求级 Session（由 `get_db_session` 提供）。
        session_id: `sessions.id`，来自已解析出的会话。

    Returns:
        True 仅当条件 UPDATE **恰好命中 1 行**且 `commit()` 成功。
        False 表示"还没到续期阈值 / 会话不存在 / 已被撤销" —— 三者都不该发
        `Set-Cookie`，也不该报错（对客户端而言没有区别）。

    Raises:
        提交失败（连接断开、锁超时等）时异常向上抛。**调用方不得吞掉它**
        后继续发 `Set-Cookie` —— 那正是本模块要防的失败模式。
    """
    result = session.execute(
        _RENEW_STATEMENT,
        {"session_id": session_id, "threshold_minutes": IDLE_RENEWAL_MINUTES},
    )
    if result.rowcount != 1:
        return False
    session.commit()
    return True
