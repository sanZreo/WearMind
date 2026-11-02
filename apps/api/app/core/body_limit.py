"""请求体字节上限（ASGI 入口层，Phase 4 追加）。

## 为什么不能只靠 `Content-Length` 或 `file.read()`

- **`Content-Length` 是客户端声明值**：可以是缺省（`Transfer-Encoding: chunked`）、
  可以谎报、也可以是"超大但没超"。把它当上限，等于让攻击者自己填数字。
- **`await file.read(n)` 发生在 multipart 解析之后**：Starlette 先把整个 body 收下来
  （超过 `spool_max_size` 还会落成临时文件），端点里再读已经晚了 —— 磁盘与内存
  在那之前就被占用完了。

所以上限必须落在**真正收到字节的那一层**：本中间件在 `receive` 上数实际字节，
累计超过上限就立刻回 413，并且**不再把请求交给应用**。

## 为什么是"先读完再转发"，而不是"边转发边计数"

边转发边计数时，超限发生在应用已经读到一半之后 —— 那时应用已经在跑解析器，
我们既不能收回已发出的响应，也没法干净地中断。先缓冲到上限（默认
`5 MiB + 256 KiB`）再整体转发，代价是一份可控的内存副本，换来的是
"超限请求在进入任何业务代码之前就被拒绝"。

## 413 的形状要与其它错误一致

本中间件在 `ExceptionMiddleware` **之外**，抛 `AppError` 不会被统一处理器接住，
所以这里自己拼 `{"error": {...}}`，字段与 `app/core/errors.py` 的 `_body()` 逐字一致。
它是 `PayloadTooLarge` 在入口层的等价物：`code` / `message` 相同，`details.reason`
用 `request_too_large` 区分"入口层"与"端点层"。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import get_request_id

#: 与 `PayloadTooLarge` 保持一致（`app/core/errors.py`）。此处不 import 那个类：
#: 本模块在异常处理器之外运行，用它只会误导"抛了就会被处理"。
_STATUS_TOO_LARGE = 413
_CODE_TOO_LARGE = "payload_too_large"
_MESSAGE_TOO_LARGE = "上传内容过大"
_REASON = "request_too_large"


class BodySizeLimitMiddleware:
    """把**实际收到**的请求体字节数封顶在 `max_bytes`。"""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes 必须为正整数")
        self._app = app
        self._max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        received: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                break
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > self._max_bytes:
                await self._reject(send)
                return
            received.append(chunk)
            if not message.get("more_body", False):
                break

        await self._app(scope, _replay(received, receive), send)

    async def _reject(self, send: Send) -> None:
        payload: dict[str, Any] = {
            "error": {
                "code": _CODE_TOO_LARGE,
                "message": _MESSAGE_TOO_LARGE,
                "details": {"reason": _REASON},
                "request_id": get_request_id(),
            }
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode("ascii")),
        ]
        await send({"type": "http.response.start", "status": _STATUS_TOO_LARGE, "headers": headers})
        await send({"type": "http.response.body", "body": body})


def _replay(chunks: Iterable[bytes], original: Receive) -> Callable[[], Awaitable[Message]]:
    """把已经读到的字节重新按 ASGI 消息喂给应用。

    ## 读完缓冲之后必须交还给原始 `receive`

    不能在这里直接回 `http.disconnect`。框架（尤其是 `BaseHTTPMiddleware`）
    会把"收到 disconnect"读成"客户端断了"，于是在应用还没发出响应时就放弃等待，
    直接抛 `RuntimeError: No response returned.`。正常 ASGI 服务器在 body 读完后
    会让 `receive()` **阻塞**到真的断开 —— 把调用委托给原始 `receive` 才是同一语义。
    """
    buffered = list(chunks)
    state = {"sent": 0}

    async def receive() -> Message:
        if state["sent"] < len(buffered):
            index = state["sent"]
            state["sent"] += 1
            return {
                "type": "http.request",
                "body": buffered[index],
                # 只有最后一条才是 more_body=False —— 否则框架会一直等下一段
                "more_body": index < len(buffered) - 1,
            }
        return await original()

    return receive
