"""入口层请求体上限（`app/core/body_limit.py`）。

为什么要单独测这一层：端点里的 `file.read(max+1)` 发生在 multipart 解析**之后**，
而解析本身已经把整个 body 收下来了 —— 只测端点，等于只测"收完之后有没有抱怨"。
这组用例测的是"**超限的字节根本没被交给应用**"。

`TestClient` 传 `content=<生成器>` 时 httpx 用 `Transfer-Encoding: chunked`，
**不发 `Content-Length`** —— 这正是"不能信任声明值"的那条路。用例里用一层
观察中间件把实际收到的请求头记下来，加一条阳性对照，证明这条路真的没有
`Content-Length`；否则"无长度也拦住"可能是靠了一条意外存在的头。
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from app.core.body_limit import BodySizeLimitMiddleware
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import ASGIApp, Receive, Scope, Send


class _ScopeSpy:
    """记住每个请求实际带的头，再原样放行。"""

    def __init__(self, app: ASGIApp, sink: list[list[tuple[bytes, bytes]]]) -> None:
        self._app = app
        self._sink = sink

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            self._sink.append(list(scope.get("headers") or []))
        await self._app(scope, receive, send)


def _build(max_bytes: int, seen: list[list[tuple[bytes, bytes]]] | None = None) -> TestClient:
    async def echo(request: Request) -> PlainTextResponse:
        body = await request.body()
        return PlainTextResponse(str(len(body)))

    app = Starlette(routes=[Route("/echo", echo, methods=["POST"])])
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=max_bytes)
    if seen is not None:
        app.add_middleware(_ScopeSpy, sink=seen)
    return TestClient(app)


def _chunks(total: int, size: int = 1000) -> Iterator[bytes]:
    sent = 0
    while sent < total:
        step = min(size, total - sent)
        yield b"x" * step
        sent += step


def test_chunked_body_really_has_no_content_length() -> None:
    """阳性对照：下面那条"没有 Content-Length 也拦住"不是靠巧合。"""
    seen: list[list[tuple[bytes, bytes]]] = []
    with _build(64 * 1024, seen) as client:
        resp = client.post("/echo", content=_chunks(3000))

    assert resp.status_code == 200
    assert resp.text == "3000"
    header_names = {name.lower() for name, _ in seen[0]}
    assert b"content-length" not in header_names
    assert b"transfer-encoding" in header_names


def test_chunked_body_over_the_limit_is_rejected() -> None:
    seen: list[list[tuple[bytes, bytes]]] = []
    with _build(4096, seen) as client:
        resp = client.post("/echo", content=_chunks(4096 * 3))

    assert resp.status_code == 413
    body = resp.json()
    assert body["error"]["code"] == "payload_too_large"
    assert body["error"]["details"] == {"reason": "request_too_large"}
    # 同上：这条请求确实没有 Content-Length，拦住它靠的是实际字节数
    assert b"content-length" not in {name.lower() for name, _ in seen[0]}


def test_body_exactly_at_the_limit_is_allowed() -> None:
    with _build(4096) as client:
        resp = client.post("/echo", content=_chunks(4096))

    assert resp.status_code == 200
    assert resp.text == "4096"


def test_body_one_byte_over_the_limit_is_rejected() -> None:
    with _build(4096) as client:
        resp = client.post("/echo", content=_chunks(4097))

    assert resp.status_code == 413


def test_rejection_uses_the_standard_error_envelope() -> None:
    """413 的形状必须与 `app/core/errors.py` 的输出一致，前端才只需一套解析。"""
    with _build(1024) as client:
        resp = client.post("/echo", content=_chunks(2048))

    assert set(resp.json()) == {"error"}
    assert set(resp.json()["error"]) == {"code", "message", "details", "request_id"}


@pytest.mark.parametrize("limit", [0, -1])
def test_non_positive_limit_is_a_programming_error(limit: int) -> None:
    with pytest.raises(ValueError):
        BodySizeLimitMiddleware(app=_noop_app, max_bytes=limit)


async def _noop_app(scope: Scope, receive: Receive, send: Send) -> None:  # pragma: no cover
    raise AssertionError("不该被执行")
