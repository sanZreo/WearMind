"""结构化审计事件（§12 / §15 的 T9）。

## 一条规则

**只记事件，不记凭据。** 本模块的所有函数签名都**不接受**明文口令、令牌原文、
令牌哈希、邮箱明文 —— 收不了的参数写不进日志，这比"记得别写"可靠。
需要"把同一次尝试串起来"时，用 `email_fingerprint()`（`redact.py`，哈希前 8 位）。

## 为什么单独一个 logger

`app.audit` 与业务日志分开，是为了让采集端能只订阅审计流（§12 的表格就是它的
schema），也让"审计事件少了/多了"能在测试里被精确断言（`caplog` 按 logger 名过滤）。

## 字段口径

`event` 一定出现；其余字段按 §12 的表格给。`event=` 同时写进 message 文本，
因为 text 格式的 formatter 只渲染 message —— 只放在 `extra_fields` 里的话，
本地开发（text 格式）根本看不到事件名，排障时会以为"事件没发出来"。
"""

from __future__ import annotations

import logging
from typing import Any, Final

from app.core.redact import email_fingerprint, safe_text

logger = logging.getLogger("app.audit")

#: 登录失败的四个成因（§12；`disabled` 是 Phase 16 补的）。
#: **不要**在这里加"邮箱是否存在"这类更细的分类：`no_identity` 与 `bad_password`
#: 的区分已经足够排障，再细化就是把枚举答案写进日志。
LOGIN_FAILURE_REASONS: Final = frozenset(
    {"no_identity", "bad_password", "rate_limited", "disabled"}
)

#: 会话解析失败的成因（只进日志，响应仍是统一的 401 —— §10）。
SESSION_REJECTION_REASONS: Final = frozenset(
    {"unknown", "revoked", "absolute_expired", "idle_expired", "not_rejected"}
)


def log_event(event: str, *, level: int = logging.INFO, **fields: Any) -> None:
    """发出一个结构化事件。`None` 值的字段直接省略（不留 `key=None` 噪声）。"""
    payload = {key: value for key, value in fields.items() if value is not None}
    rendered = " ".join(
        f"{key}={safe_text(value) if isinstance(value, str) else value}"
        for key, value in payload.items()
    )
    message = f"event={event}" + (f" {rendered}" if rendered else "")
    logger.log(level, message, extra={"extra_fields": {"event": event, **payload}})


# ---------------------------------------------------------------------------
# §12 的六个事件
# ---------------------------------------------------------------------------


def login_succeeded(*, user_public_id: object, session_id: int, user_agent: str | None) -> None:
    """登录成功。**禁止**记录：密码、令牌原文、令牌哈希。"""
    log_event(
        "auth.login.success",
        user_public_id=str(user_public_id),
        session_id=session_id,
        # 客户端完全可控 → 先净化再截断（D18 的 255），否则可以伪造日志行
        user_agent=safe_text(user_agent) if user_agent else None,
    )


def login_failed(*, reason: str, email: str) -> None:
    """登录失败。`reason` 必须是 `LOGIN_FAILURE_REASONS` 之一。"""
    if reason not in LOGIN_FAILURE_REASONS:
        raise ValueError(f"未知的登录失败成因：{reason!r}")
    log_event(
        "auth.login.failure",
        level=logging.WARNING,
        reason=reason,
        # 只留指纹：能把同一账号的多次失败串起来，又不足以还原出邮箱（§12.1）
        email_fp=email_fingerprint(email),
    )


def login_rate_limited(*, reason: str = "rate_limited") -> None:
    """被限流拦下的登录尝试（§12 把 `rate_limited` 归在登录失败里）。"""
    log_event("auth.login.failure", level=logging.WARNING, reason=reason)


def logged_out(*, session_id: int) -> None:
    """用户主动退出当前会话。"""
    log_event("auth.logout", session_id=session_id)


def session_revoked(
    *, reason: str, session_id: int | None = None, count: int | None = None
) -> None:
    """会话被撤销（退出以外：删设备 / 改密踢下线）。

    `count` 用于批量撤销（改密）：`revoke_others` 只回条数、不回 id 列表，
    因此批量场景记数量而不是伪造 `session.id`。要精确到逐条 id 需让它 `RETURNING id`，
    那会改动 T3 已定稿的构件级服务，不在 T9 范围内。
    """
    log_event("auth.session.revoked", session_id=session_id, reason=reason, count=count)


def password_changed(*, user_public_id: object, revoked_sessions: int) -> None:
    """改密成功。**禁止**记录：新旧密码、`secret_hash`。"""
    log_event(
        "auth.password.changed",
        user_public_id=str(user_public_id),
        revoked_sessions=revoked_sessions,
    )


def user_deleted(*, user_public_id: object, cascaded: int | None = None) -> None:
    """账号删除（Phase 3 无此端点，本函数是 §12 表格的落点，暂无生产者）。

    **禁止**记录：邮箱、密码哈希。级联删除数只说"删了多少行"，不含内容。
    """
    log_event(
        "user.deleted", level=logging.WARNING, user_public_id=str(user_public_id), cascaded=cascaded
    )


# ---------------------------------------------------------------------------
# 成因事件（§10：响应里统一，日志里区分）
#
# 这些不是 §12 原表的六条，而是 3.3 要求的"401/403 成因只进日志"的落点。
# 它们共用 `app.audit` 流，但**名字刻意与对外 error code 不同源**：
# 日志名是排障用的分类，error code 是对外契约，两者不该被同一个常量牵着走。
# ---------------------------------------------------------------------------


def session_rejected(*, reason: str) -> None:
    """会话解析失败。`reason` 必须是 `SESSION_REJECTION_REASONS` 之一。"""
    if reason not in SESSION_REJECTION_REASONS:
        raise ValueError(f"未知的会话拒绝成因：{reason!r}")
    log_event("auth.session.rejected", level=logging.WARNING, reason=reason)


def authentication_missing(*, reason: str) -> None:
    """完全没有可信身份（无 Cookie 且不允许开发身份 / 用户行缺失）。"""
    log_event("auth.context.missing", level=logging.WARNING, reason=reason)


def origin_rejected(*, reason: str) -> None:
    """`Origin` 校验失败：`missing`（头不存在）或 `not_in_whitelist`。

    **不记录 `Origin` 的值**：它是客户端可控字符串，写进日志等于给日志注入
    开一个口子；而"白名单外的来源"这个分类已经够定位配置问题。
    """
    log_event("http.origin.rejected", level=logging.WARNING, reason=reason)


def csrf_rejected(*, reason: str) -> None:
    """CSRF 校验失败：`missing` / `invalid` / `expired`（与对外 error code 一一对应）。"""
    log_event("http.csrf.rejected", level=logging.WARNING, reason=reason)
