"""统一错误处理。

所有错误响应形状固定为：

    {"error": {"code": "...", "message": "...", "details": ..., "request_id": "..."}}

这样前端只需写一次错误解析逻辑；同时 500 类错误不会把堆栈或 DSN 泄露给客户端。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import get_request_id

logger = logging.getLogger(__name__)


class AppError(Exception):
    """业务异常基类。抛出它即可得到结构化的错误响应。

    `headers` 用于让某一类错误附带必须随响应下发的头。当前唯一的使用场景是
    401：会话 Cookie 是 `HttpOnly`，前端删不掉，只能由服务端在 401 上下发
    `Set-Cookie: ...; Max-Age=0` 来清除。默认 `None`，因此现有调用无需改动。
    """

    status_code: int = 500
    code: str = "internal_error"
    message: str = "服务器内部错误"

    def __init__(
        self,
        message: str | None = None,
        *,
        details: Any = None,
        code: str | None = None,
        status_code: int | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.message = message or self.message
        self.details = details
        self.headers: Mapping[str, str] | None = headers
        if code:
            self.code = code
        if status_code:
            self.status_code = status_code
        super().__init__(self.message)


class ConfigurationError(AppError):
    status_code = 500
    code = "configuration_error"
    message = "服务配置不完整"


class AuthenticationRequired(AppError):
    """没有可信身份时的统一响应。

    正式认证尚未实现，因此非开发环境一律 401 —— 而不是"降级成某个默认用户"。
    错误文案刻意不区分"没登录"与"身份无效"，避免成为探测手段。
    """

    status_code = 401
    code = "authentication_required"
    message = "需要认证：未提供有效的用户身份"


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"
    message = "资源不存在"


class DatabaseUnavailable(AppError):
    """数据库未配置或不可用。属于服务端问题，与调用方参数无关。"""

    status_code = 503
    code = "database_unavailable"
    message = "数据库不可用"


# --- 图片上传（Phase 4）------------------------------------------------------
# 三个错误码刻意分开，因为它们对应三种不同的客户端处置：
# 413 → 换小图重试；415 → 换格式重传；422 → 这个文件本身就是坏的（重传同一个没用）。
# `details` 只放一个固定的 `reason` 短标签，**绝不放文件名、字节数、解码器异常文本** ——
# 后者会回显客户端输入，前者会泄露服务器路径或大小策略的细节。


class PayloadTooLarge(AppError):
    """请求体或图片超出大小上限。"""

    status_code = 413
    code = "payload_too_large"
    message = "上传内容过大"

    def __init__(self, reason: str = "too_large") -> None:
        super().__init__(details={"reason": reason})


class UnsupportedMediaType(AppError):
    """解码出的真实格式不在允许集合内（**不看**客户端声明的 MIME 与扩展名）。"""

    status_code = 415
    code = "unsupported_media_type"
    message = "不支持的图片格式（仅支持 JPEG / PNG）"

    def __init__(self, reason: str = "unsupported_format") -> None:
        super().__init__(details={"reason": reason})


class InvalidImage(AppError):
    """文件无法被可靠解码，或尺寸/像素数越界。"""

    status_code = 422
    code = "invalid_image"
    message = "图片无法解析"

    def __init__(self, reason: str = "decode_failed") -> None:
        super().__init__(details={"reason": reason})


# --- 认证相关（§10 错误码表；T5 抽取，D22）----------------------------------
# 抽取前它们是 `auth_service.py` / `routes/auth.py` 里的内联 `AppError(...)`。
# `code` / `status_code` / `message` **逐字保留**：§10.5 的 A2/A3 断言与前端映射
# 都依赖这三个值，改一个空格就会静默漂移。


class InvalidCredentials(AppError):
    """登录失败的唯一对外形态（邮箱不存在 / 密码错 / 将来账号被禁用）。

    刻意**不区分**成因：区分即等于提供账号枚举接口。两条失败路径的响应体
    除 `request_id` 外必须逐字段相等（§10、§10.5）。
    """

    status_code = 401
    code = "invalid_credentials"
    message = "邮箱或密码不正确"


class EmailTaken(AppError):
    """注册时邮箱已存在。明确告知是 D3 的刻意取舍，不是泄漏。"""

    status_code = 409
    code = "email_taken"
    message = "该邮箱已注册"


class OriginNotAllowed(AppError):
    """写请求的 `Origin` 缺失或不在白名单（§9.6）。

    可以"说得清楚"：它不泄漏任何账号信息，且前端需要据此判断是配置问题
    还是登录态问题（§10.1）。
    """

    status_code = 403
    code = "origin_not_allowed"
    message = "请求来源不被允许"


# --- CSRF / 限流（T5 **只定义**，逻辑分别归 T8a 与 T6）----------------------
# 现在定义它们的目的只有一个：让 T8a / T6 落地时不必再改错误契约，
# 也避免各自临时拼 `AppError(code=...)` 而把文案写歪。
# **本轮没有任何代码会抛出这四个类。**


class CsrfTokenMissing(AppError):
    """缺 `X-CSRF-Token`。403 而非 401 —— 前端按 403 去重取令牌（§9.6 规则 5）。"""

    status_code = 403
    code = "csrf_token_missing"
    message = "缺少 CSRF 令牌"


class CsrfTokenInvalid(AppError):
    """令牌结构或签名不符（含"拿别的会话的令牌"）。"""

    status_code = 403
    code = "csrf_token_invalid"
    message = "CSRF 令牌无效"


class CsrfTokenExpired(AppError):
    """令牌超过 12 小时窗口。单独一个码是刻意的：前端据此重取而非重试。"""

    status_code = 403
    code = "csrf_token_expired"
    message = "CSRF 令牌已过期"


class TooManyAttempts(AppError):
    """触发限流（T6 使用）。

    §10 要求该响应带 `Retry-After`。这里只承载"如何带上它"，不做任何计数或
    判定 —— 限流策略与计数存放都在 T6。
    """

    status_code = 429
    code = "too_many_attempts"
    message = "请求过于频繁，请稍后再试"

    def __init__(self, retry_after: int | None = None) -> None:
        super().__init__(
            headers={"Retry-After": str(retry_after)} if retry_after is not None else None
        )


class WorkflowCancelled(AppError):
    """同一用户又发起了一次生成，本次被取代。

    409 而不是"悄悄返回旧结果"：用户看到的是"以最新一次为准"，而不是一份
    已经不成立的搭配。
    """

    status_code = 409
    code = "workflow_cancelled"
    message = "这次生成已被更新的一次请求取代，请以最新结果为准"


class WorkflowTimeout(AppError):
    """总预算耗尽。已经在进行的模型调用可能仍在收尾，但它的结果不会被采用。"""

    status_code = 504
    code = "workflow_timeout"
    message = "生成耗时超过上限，已中止；请重试"


class WorkflowFailed(AppError):
    """工作流内部失败。**不**把原因细节与堆栈给客户端，只给执行 ID 供排查。"""

    status_code = 500
    code = "workflow_failed"
    message = "生成过程中出现服务端错误，请稍后重试"


class FeedbackTargetNotFound(AppError):
    """反馈目标不可验证：凭据不存在、不属于你、已过期，或这次没有那套候选。

    四种情况共用一个 404 是**故意的** —— 分开描述等于给了一个探测接口。
    """

    status_code = 404
    code = "feedback_target_not_found"
    message = "这条推荐已经不可反馈了（可能已过期，或不属于当前账号）"


class WorkflowInputInvalid(AppError):
    """工作流边界复核失败（比 schema 更严的那一层）。"""

    status_code = 422
    code = "invalid_input"
    message = "请求内容不符合要求"


def _body(code: str, message: str, details: Any = None) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "details": details,
            "request_id": get_request_id(),
        }
    }


async def _app_error_handler(_: Request, exc: AppError) -> JSONResponse:
    logger.warning("business error: code=%s message=%s", exc.code, exc.message)
    return JSONResponse(
        status_code=exc.status_code,
        content=_body(exc.code, exc.message, exc.details),
        headers=exc.headers,
    )


async def _http_error_handler(_: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = {404: "not_found", 405: "method_not_allowed", 403: "forbidden"}.get(
        exc.status_code, f"http_{exc.status_code}"
    )
    return JSONResponse(status_code=exc.status_code, content=_body(code, str(exc.detail)))


async def _validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    # errors() 里可能含不可序列化的对象，统一转字符串
    details = [
        {
            "loc": list(err.get("loc", [])),
            "msg": err.get("msg", ""),
            "type": err.get("type", ""),
        }
        for err in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content=_body("validation_error", "请求参数校验失败", details),
    )


async def _unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    # 只记录堆栈，绝不把堆栈返回给客户端
    logger.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content=_body("internal_error", "服务器内部错误"))


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _app_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(Exception, _unhandled_error_handler)
