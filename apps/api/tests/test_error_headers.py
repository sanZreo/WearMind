"""S2 回归：`AppError` 必须能把响应头带到客户端。

为什么这条测试值得存在（而不是"正向用例凑数"）：

会话 Cookie 是 `HttpOnly` 的，前端 JS **删不掉**它。会话失效时唯一能清掉它的
手段，是服务端在 401 响应里下发 `Set-Cookie: ...; Max-Age=0`。而 401 的唯一出口
是 `AuthenticationRequired` → `_app_error_handler`。若异常处理器吞掉 headers，
这条链路就断了 —— 浏览器会一直带着死 Cookie 重试，用户看到的是"登录了但什么都做不了"。

因此本文件断言的是**能失败的行为**：
1. 带 `headers` 的 `AppError` → 响应里真的出现该 header；
2. 不带 `headers` 的 `AppError` → 不注入任何额外 header（既有契约不变）。
"""

from __future__ import annotations

from app.core.errors import AppError, AuthenticationRequired, register_exception_handlers
from fastapi import FastAPI
from fastapi.testclient import TestClient

# 生产环境实际会下发的形态（`__Host-` 前缀与 Secure 由 T7 按环境拼接，这里只验透传）
CLEAR_COOKIE = "wm_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"


def _make_app() -> FastAPI:
    """最小应用：只注册异常处理器，不碰数据库、不读 .env。"""
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/expired-session")
    def expired_session() -> None:
        raise AuthenticationRequired(headers={"Set-Cookie": CLEAR_COOKIE})

    @app.get("/plain-error")
    def plain_error() -> None:
        raise AppError("普通业务错误", status_code=400, code="plain_error")

    return app


def test_app_error_headers_reach_the_client() -> None:
    """带 headers 的 401 必须原样出现在响应里。"""
    with TestClient(_make_app()) as client:
        response = client.get("/expired-session")

    assert response.status_code == 401
    assert response.headers["set-cookie"] == CLEAR_COOKIE


def test_app_error_headers_do_not_change_the_error_envelope() -> None:
    """加了 headers 之后，错误信封的既有形状一个字段都不能变。"""
    with TestClient(_make_app()) as client:
        response = client.get("/expired-session")

    error = response.json()["error"]
    assert set(error) == {"code", "message", "details", "request_id"}
    assert error["code"] == "authentication_required"
    assert error["details"] is None


def test_app_error_without_headers_injects_nothing() -> None:
    """不传 headers 时不得凭空产生 Set-Cookie —— 否则是隐性行为变更。"""
    with TestClient(_make_app()) as client:
        response = client.get("/plain-error")

    assert response.status_code == 400
    assert "set-cookie" not in response.headers
    assert response.json()["error"]["code"] == "plain_error"
