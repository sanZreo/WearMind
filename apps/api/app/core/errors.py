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


class ShoppingUnavailable(AppError):
    """购物平台好物推荐总开关已关闭（`SHOPPING_ENABLED=false`）。

    与"搜不到结果"区分：前者是功能未开放（客户端不应展示入口），后者是正常空结果。
    """

    status_code = 503
    code = "shopping_disabled"
    message = "购物平台好物推荐暂未开放"


# --- 管理面（Phase 16）------------------------------------------------------
# 四个错误码各自对应一种**客户端处置**：
# 403 admin_required → 这个账号没有后台权限（不要重试）
# 403 password_confirmation_failed → 是本人但密码输错了（重输密码）
# 409 admin_operation_conflict → 守卫拒绝（停用自己 / 最后一个管理员），说明理由
# 403 registration_closed → 注册被关闭（改由管理员建号）


class AdminRequired(AppError):
    """已登录但不是管理员。

    **必须**与"未登录"分开：未登录是 401（`AuthenticationRequired`），
    两者的前端处置完全不同（去登录 vs 到此为止）。普通用户看到 403，
    说明身份被正确识别、只是没有权限 —— 这本身不泄露任何人的信息。
    """

    status_code = 403
    code = "admin_required"
    message = "需要管理员权限"


class PasswordConfirmationFailed(AppError):
    """敏感管理动作的"近期密码确认"未通过。

    刻意**不用** 401：401 会让前端以为会话失效并把人送去登录页，而这里会话是好的，
    只是操作者需要重新证明"是本人在按这个按钮"。
    """

    status_code = 403
    code = "password_confirmation_failed"
    message = "密码确认未通过，请重新输入当前账号的密码"


class AdminOperationConflict(AppError):
    """管理操作被守卫拒绝：停用自己、移除最后一个有效管理员、目标状态不允许。

    文案由服务层给出（`AppError(message)`），因为三种成因要分别说清楚 ——
    这不是可枚举的探测面：能走到这里的请求都已经通过了管理员授权。
    """

    status_code = 409
    code = "admin_operation_conflict"
    message = "该操作被安全规则拒绝"


class RegistrationClosed(AppError):
    """注册开关已关闭。**直接调用注册 API 也一样**，前端隐藏入口不算数。"""

    status_code = 403
    code = "registration_closed"
    message = "注册已关闭，请联系管理员开通账号"


# --- 个人数据生命周期（Phase 19）--------------------------------------------
class ExportTooLarge(AppError):
    """导出超过条数/字节预算。

    整份失败而不是"导出前 N 条"：半份数据看起来像完整的，用户不会知道少了什么。
    """

    status_code = 413
    code = "export_too_large"
    message = "导出数据超过当前上限，请先联系支持再导出"

    def __init__(self, reason: str = "too_large") -> None:
        super().__init__(details={"reason": reason})


class ExportUnavailable(AppError):
    """导出文件不可下载：未生成成功、已过期、或已被清理。

    404 只用于"不是你的/不存在"；这里用一个独立的 410，语义是"曾经有，但现在没了"。
    """

    status_code = 410
    code = "export_unavailable"
    message = "这份导出已失效，请重新生成"


class InvalidOneTimeToken(AppError):
    """一次性令牌无效、过期、已被使用，或用途不匹配。

    四种成因对外**同一个响应**：区分它们等于告诉攻击者"这个令牌存在过"。
    """

    status_code = 400
    code = "invalid_token"
    message = "链接无效或已过期，请重新申请"


class MailDeliveryUnavailable(AppError):
    """邮件通道未启用或发送失败。

    申请重置密码的端点**不会**返回这个错误（统一 202 防枚举）；
    它只用于已登录用户主动"验证邮箱"时给出明确原因。
    """

    status_code = 503
    code = "mail_unavailable"
    message = "邮件通道当前不可用，请稍后再试"


class AccountDeletionConflict(AppError):
    """自助删号被安全规则拒绝（最后一个有效管理员）。"""

    status_code = 409
    code = "account_deletion_conflict"
    message = "当前不能删除这个账号"


class DeletionPaused(AppError):
    """自助删号入口已被运维关闭（`ACCOUNT_DELETION_ENABLED=false`）。

    503 而不是 403/404：这不是"你没有权限"，也不是"这个功能不存在"，
    而是"服务端此刻不受理"—— 与 `mail_unavailable` 同一类语义。
    已受理的任务不受影响（不取消、不改写），处置见 Phase 19 文档的回退一节。
    """

    status_code = 503
    code = "deletion_paused"
    message = "账号删除暂不受理，请联系管理员"


# --- 个人模型（BYOK，Phase 17 补充）-----------------------------------------
# 三个错误码对应三种处置：
# 503 model_keys_unavailable → 服务端没配主密钥，用户改什么都没用（找运维）
# 409 model_config_conflict → 配置本身不允许（端点停用 / 模型不在目录 / 超上限）
# 422 model_key_required → 请求少了必填的密钥或模型标识（改请求）


class ModelKeysUnavailable(AppError):
    """服务端没有配置加密主密钥，个人模型密钥的保存与调用全部不可用。

    **刻意不降级**：退回明文存储会让"暂时没配好"变成永久泄漏面。
    503 而不是 500：这是"依赖的外部条件没就绪"，不是代码崩了。
    """

    status_code = 503
    code = "model_keys_unavailable"
    message = "服务端未配置模型密钥加密主密钥，个人模型功能暂不可用"


class ModelConfigConflict(AppError):
    """保存/选择个人模型时被规则拒绝：端点停用、模型不在目录、数量超限等。"""

    status_code = 409
    code = "model_config_conflict"
    message = "该模型配置不允许这样使用"


class ModelKeyRequired(AppError):
    """创建配置必须带密钥；更新时可以留空表示"保留原密钥"。"""

    status_code = 422
    code = "model_key_required"
    message = "请填写 API Key"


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
