"""会话 Cookie 的**唯一**构造入口（§9.1 属性表 / 裁决 D24）。

## 为什么必须只有一个函数

`HttpOnly` / `Path=/` / `SameSite=Lax` / 不设 `Domain` / 不设 `Expires` 是**固定值**。
一旦允许各路由自己拼，就一定会有一处漏掉 `HttpOnly` —— 那等于把会话令牌直接
交给页面上的任意脚本（XSS 之后能立刻把令牌外带）。`Max-Age` 同理：各写各的
就会与库里的过期时刻脱节，出现"Cookie 已失效但会话还在"或反过来。

## 为什么名字由 `cookie_secure` 派生，而不是单独配

`__Host-` 前缀强制 `Secure` + `Path=/` + 无 `Domain`，浏览器会**拒绝**不合规的同名
Cookie。于是"名字"和"`Secure`"是两个必须永远一致的事实；配成两个独立字段，
迟早出现 `__Host-wm_session` + `Secure=False`，而失败现象是"登录看起来成功、
下一个请求又 401"，极难定位（D24）。

## 本模块的层次

属于 HTTP 层（`app/api/`），因此可以依赖 `app/services`；`app/core/` 不被依赖，
避免 core → services 的反向依赖。
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import Response

from app.core.config import get_settings
from app.services.session_service import IDLE_TIMEOUT_DAYS, IssuedSession

#: 开发（`http://localhost`）用的名字；生产加 `__Host-` 前缀（见模块 docstring）
DEV_SESSION_COOKIE_NAME = "wm_session"
SECURE_SESSION_COOKIE_NAME = "__Host-wm_session"

#: §9.1：`Max-Age = min(7 天, absolute_expires_at - now)`
_IDLE_CAP_SECONDS = IDLE_TIMEOUT_DAYS * 24 * 60 * 60


def session_cookie_name(*, secure: bool) -> str:
    """当前环境**唯一**允许读写的那个 Cookie 名。

    T7 读 Cookie 时必须调用同一个函数 —— "两个名字都认"会让攻击者控制的子域
    用 `Domain=example.com; name=wm_session` 覆盖 `__Host-` 那个，加固当场归零。
    """
    return SECURE_SESSION_COOKIE_NAME if secure else DEV_SESSION_COOKIE_NAME


def max_age_for(absolute_expires_at: datetime, *, now: datetime | None = None) -> int:
    """按 §9.1 取"7 天"与"绝对期剩余"的较小值。

    ## 为什么必须减 `now` 而不是 `issued_at`

    `absolute_expires_at - issued_at` **恒等于 30 天**（两者由同一条
    `INSERT … RETURNING` 生成），于是 `min(7 天, 30 天)` 永远取 7 天 ——
    `min()` 变成一块装饰。签发瞬间这没问题，因为会话本来就是满额的；但续期时
    拿到同一个 `IssuedSession` 再调用一次（T7 就是这种场景），它仍会算出 30 天，
    在绝对期只剩 2 天时照样发一个 7 天有效期的 Cookie，出现"Cookie 比会话活得久"。

    减 `now` 才能让这个函数在任何时刻被调用都成立。`now` 可注入，是为了让
    "绝对期只剩 2 天"这种状态能被直接断言，而不必真的等 28 天。
    """
    current = now or datetime.now(UTC)
    remaining = int((absolute_expires_at - current).total_seconds())
    return max(0, min(_IDLE_CAP_SECONDS, remaining))


def session_cookie_max_age(issued: IssuedSession, *, now: datetime | None = None) -> int:
    """`max_age_for` 的便捷形式：传一个刚签发的会话。"""
    return max_age_for(issued.absolute_expires_at, now=now)


def set_session_cookie(response: Response, issued: IssuedSession) -> None:
    """把刚签发的会话写进 `Set-Cookie`。**全程只此一处**。

    交给 Starlette 的 `Response.set_cookie` 而不是手拼字符串：属性拼错的可能性
    降到零，且 `samesite="lax"` 会被规范化成合法取值。
    """
    secure = get_settings().cookie_secure
    response.set_cookie(
        key=session_cookie_name(secure=secure),
        value=issued.raw_token,
        max_age=session_cookie_max_age(issued),
        path="/",
        httponly=True,
        secure=secure,
        samesite="lax",
        # 刻意不传 domain / expires：§9.1 要求 host-only 且只发 Max-Age
    )


def refresh_session_cookie(
    response: Response, *, raw_token: str, absolute_expires_at: datetime
) -> None:
    """续期命中时**重发同一个令牌**，只把 `Max-Age` 往前推（§7.2）。

    ## 为什么必须重发，而不是只写库

    §7.2 的"两个时钟"：库里的 `last_seen_at` 前进不等于浏览器 Cookie 也前进。
    只写库不发 `Set-Cookie`，浏览器在最初 7 天后仍会丢弃 Cookie —— 用户在
    "服务端认为还活着"的状态下被踢出。

    ## 为什么不用 `set_session_cookie`

    它要 `IssuedSession`（含 `raw_token` 与签发时刻）；续期时手上只有
    "浏览器这次送上来的令牌"和"库里的绝对期"，没有新的签发。**令牌值不变**是
    刻意的：续期不是重新签发，换一个新令牌等于每次续期都让其他标签页的旧
    Cookie 作废。
    """
    secure = get_settings().cookie_secure
    response.set_cookie(
        key=session_cookie_name(secure=secure),
        value=raw_token,
        max_age=max_age_for(absolute_expires_at),
        path="/",
        httponly=True,
        secure=secure,
        samesite="lax",
    )


def delete_session_cookie(response: Response) -> None:
    """在**已存在**的响应上清除会话 Cookie（§7.2 的退出清除路径）。

    退出登录是 204 且没有响应体，所以不能像 401 那样把 headers 交给异常去透传 ——
    必须直接写在这个 `Response` 上。名字与属性仍然只从本模块派生，理由同
    `clear_session_cookie_headers`：删错名字会留下一个删不掉的 Cookie。

    `delete_cookie` 会同时下发 `Max-Age=0` 与 `expires=1970-01-01`，两者都命中
    才稳：只给 `Max-Age` 时，个别老客户端仍按会话 Cookie 处理。
    """
    secure = get_settings().cookie_secure
    response.delete_cookie(
        key=session_cookie_name(secure=secure),
        path="/",
        httponly=True,
        secure=secure,
        samesite="lax",
    )


def clear_session_cookie_headers() -> dict[str, str]:
    """401 时清除会话 Cookie 的响应头（§7.2 的"已撤销/已过期时的 Cookie"行）。

    返回 headers 而不是直接操作 `Response`，因为调用点在**依赖函数**里：
    那里抛出的是异常，没有可写的 `Response` 对象，只能把 `headers` 交给
    `AppError`（它的异常处理器会原样透传）。

    构造逻辑与 `delete_session_cookie` **共用同一份**：两条清除路径若各写一遍，
    迟早有一处漏掉某个属性，而症状是"401 之后 Cookie 还在，用户每次请求都被踢"。
    """
    response = Response()
    delete_session_cookie(response)
    return dict(response.headers)
