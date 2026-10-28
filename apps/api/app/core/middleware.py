"""请求上下文中间件：为每个请求生成 request_id，并输出结构化访问日志。

## 访问日志**只记四件事**

方法、路径、状态码、耗时。**不记请求头、不记请求体、不记查询串**（§12.1 / T9）。

这不是"暂时没写"，而是一条必须保持的约束：`Cookie` / `Authorization` /
`X-CSRF-Token` 里带着可直接冒充的东西，而"顺手把 headers 打出来方便排障"
是这类泄漏最常见的来源。要排查头部问题时，用 `app/core/redact.py` 的
`redact_value()` 生成脱敏快照 —— 它会按键名整体屏蔽这四个头，而不是靠正则碰运气。

`test_audit_log.py::test_access_log_never_contains_sensitive_header_values`
把这条约束钉住：它会发一个带全部四个头的请求，再断言值一个都没进日志。
"""

from __future__ import annotations

import logging
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.core.logging import request_id_ctx

logger = logging.getLogger("app.access")

REQUEST_ID_HEADER = "X-Request-ID"


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        incoming = request.headers.get(REQUEST_ID_HEADER)
        request_id = incoming if incoming else uuid.uuid4().hex[:16]
        token = request_id_ctx.set(request_id)
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            elapsed_ms = (time.perf_counter() - started) * 1000
            logger.exception("%s %s failed in %.1fms", request.method, request.url.path, elapsed_ms)
            raise
        finally:
            request_id_ctx.reset(token)

        elapsed_ms = (time.perf_counter() - started) * 1000
        response.headers[REQUEST_ID_HEADER] = request_id
        logger.info(
            "%s %s -> %d (%.1fms)",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
        )
        return response
