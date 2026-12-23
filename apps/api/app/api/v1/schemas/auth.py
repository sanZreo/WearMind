"""认证 API 的请求 / 响应模型（Phase 3 / T4）。

三条硬约束（与 `schemas/item.py` 同源，理由也相同）：

1. `extra="forbid"` —— 请求体里出现 `user_id` / `public_id` / `csrf_token` 等任何未声明
   字段都会被 **422** 拒绝。归属只可能来自服务端身份上下文，客户端连"试图指定"的入口
   都没有（§6.4 第 1 行、§16.1）。
2. **不对 `password` 做 strip，也不加长度约束** —— 见下方注释。
3. 邮箱只做**粗筛**（总长 ≤ 254）；形状校验仍在 `validate_email_shape()`。
   §6.4.1 G7 要求两处都有：这里是纵深里的浅层，纯函数是自己完整的那层
   （脚本 / 内部工具不经 schema 调用时也不能绕过上限）。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.security import MAX_EMAIL_LENGTH

#: 与 `users.display_name VARCHAR(64)` 一致（§18.8 D27）
MAX_DISPLAY_NAME_LENGTH: Final = 64

#: 只做长度粗筛；规范化与形状校验都在 `app/core/security.py`（唯一事实来源）
EmailField = Annotated[
    str,
    Field(
        max_length=MAX_EMAIL_LENGTH,
        description="邮箱；大小写与首尾空白由服务端规范化，客户端无需预处理",
    ),
]

DisplayNameField = Annotated[
    str,
    Field(max_length=MAX_DISPLAY_NAME_LENGTH, description="展示名，可省略；空串视为未填"),
]


class RegisterRequest(BaseModel):
    """注册。**没有** user_id / public_id 字段。"""

    model_config = ConfigDict(extra="forbid")

    email: EmailField
    password: str = Field(
        description=(
            "明文口令。刻意不设 min_length / max_length，也不 strip："
            "策略只在 `validate_password()` 里判（§8），"
            "在 schema 里再判一次会让同一个不合法输入产生两种不同的错误形状；"
            "strip 还会悄悄改掉用户真实的口令（` pa ss ` 与 `pa ss` 不是同一个口令）"
        )
    )
    display_name: DisplayNameField | None = None

    @field_validator("display_name", mode="before")
    @classmethod
    def _blank_to_none(cls, value: object) -> object:
        """`"  "` / `""` 归一为 `None`（D27）。

        用 `mode="before"`：先去空白再判长度，否则 `"   ${60 个字符}   "` 会因为
        首尾空白被算进 64 而误拒 —— 用户看到的字符数才是他以为的长度。
        """
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


class LoginRequest(BaseModel):
    """登录。

    邮箱同样只做长度粗筛：**不做形状校验**。形状不合法的邮箱必然查不到对应身份，
    因此会与"邮箱不存在"走同一条失败路径，输出同一个 401 —— 若在这里先 422，
    等于给"这个地址格式对不对"单独开了一个可区分的响应，也破坏了 §10 的
    "两条失败路径同形"。
    """

    model_config = ConfigDict(extra="forbid")

    email: EmailField
    password: str = Field(description="明文口令，只在本次请求体内存在；不落库、不进日志")


class UserOut(BaseModel):
    """对外的用户表示。

    **只有 `public_id` 与 `display_name`**（D27）：不回邮箱（避免把"谁注册过"
    从成功响应里再泄漏一次，§12.1）、不回 `id`（自增 ID 会泄漏注册顺序与总量，
    见 `User.public_uuid` 的注释）、不回任何会话字段。
    """

    public_id: uuid.UUID
    display_name: str | None


class AuthResponse(BaseModel):
    """注册 201 / 登录 200 的响应体。

    `csrf_token` **自 T8a 起加入**（D21 的正式落地）：登录/注册成功时直接把新会话的
    令牌放进响应体，省一次往返，也避免"前端先写请求后取令牌"的竞态（§9.4 第 4 行）。
    除这一个字段外，结构与 T4 完全一致（`user` 不动）。

    令牌与会话绑定（key = 该会话的 `token_hash`），因此客户端必须**丢弃**旧令牌 ——
    旧令牌属于旧会话，本来就验不过。
    """

    user: UserOut
    csrf_token: str


class CsrfOut(BaseModel):
    """`GET /auth/csrf` 的响应体（T8a）。"""

    csrf_token: str
    #: 满额有效期（秒）。不是"剩余时间"：令牌是刚签发的（§9.3 的 12h 窗口）
    expires_in: int


class PasswordChangeRequest(BaseModel):
    """`POST /auth/password` 的请求体（T8b）。

    与 `RegisterRequest` 同一套约束：`extra="forbid"`，且**不对口令做 strip 或长度
    限制**（策略只在 `validate_password()` 里判，见 §8）。
    """

    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(description="当前口令；错则 401 invalid_credentials")
    new_password: str = Field(description="新口令；不合规则 422 validation_error")


class PasswordChangeOut(BaseModel):
    """`POST /auth/password` 的响应体。

    返回**撤销了几个会话**是刻意的（§13 表格 U11 的"需在响应里明确告知"）：
    改密会把其他设备全部踢下线，用户如果不知道"踢了几台"，会以为"我另外那台
    是不是还没被踢"。当前设备不在此列 —— 它被 `revoke_others` 的
    `keep_session_id` 保留了。
    """

    revoked_sessions: int


class PasswordResetRequestIn(BaseModel):
    """`POST /auth/password-reset/request`。**响应对是否存在这个邮箱完全一致**。"""

    model_config = ConfigDict(extra="forbid")

    email: EmailField


class PasswordResetConfirmIn(BaseModel):
    """用邮件里的令牌设置新口令。令牌原文字段名沿用 `token`。"""

    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=20, max_length=200, description="邮件里的一次性令牌")
    new_password: str = Field(description="新口令；不合规则 422")


class EmailVerifyConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=20, max_length=200)


class AcceptedOut(BaseModel):
    """统一受理响应：不透露"这个邮箱有没有账号"，也不回显任何令牌。"""

    status: Literal["accepted"] = "accepted"


class AuthCapabilitiesOut(BaseModel):
    """认证相关的**能力摘要**（Phase 19 补充）。

    只回答"这个部署现在能不能做某件事"，不涉及任何账号、也不含配置值：
    - `password_reset`：找回密码是否真的能送达（`MAIL_BACKEND` 未启用时为 false）；
    - `email_verification`：同上，针对已登录用户的邮箱验证。

    界面用它决定"显示入口 / 显示暂未开放说明"，而不是靠试一次请求 ——
    试一次只会拿到统一的 202，从响应上根本分辨不出信有没有发出去。
    """

    password_reset: bool
    email_verification: bool


class PasswordResetOut(BaseModel):
    """重置成功。`revoked_sessions` 让用户知道"所有设备都被踢了"。"""

    revoked_sessions: int


class MeOut(BaseModel):
    """`GET /auth/me`（T7）。

    **返回完整邮箱**（2026-10-26 裁决 B-5）：这是本人看自己，脱敏只对"给别人看"
    有意义；本人看不到自己的邮箱只会怀疑"是不是登错账号了"。若担心响应体被
    日志/截屏带出，应靠 §12.1 的日志过滤解决，而不是对本人打码。

    `email` 可能为 `None`：开发身份（`DEV_USER_ENABLED`）不是通过注册创建的，
    没有 `auth_identities` 行，因此没有邮箱。**不编造占位值**。
    """

    public_id: uuid.UUID
    display_name: str | None
    email: str | None
    #: 角色（Phase 16）。前端据它决定是否显示 `/admin` 入口 —— 但这**只是界面提示**，
    #: 真正的授权在每个管理端点里独立校验。返回自己的角色不泄露任何人的信息
    #: （本人本来就知道自己有没有后台）。
    role: Literal["user", "admin"] = "user"


class SessionOut(BaseModel):
    """`GET /auth/sessions` 的一行（T7；§14 字段集 + 裁决 B-1~B-4）。

    刻意**不含** `revoked_reason`（B-4）：列表只含未撤销行，该字段恒为 NULL；
    若将来放宽判据把已撤销行也列出来，它会告诉一个已控制会话的攻击者
    "管理员刚刚做了什么"。

    字段名沿用 §14 的 `id`。⚠️ 这是**自增整数**，会泄漏"该用户累计签发过多少
    个会话"（≈ 注册时长 × 登录频率）。已知取舍（2026-10-26）：`DELETE
    /auth/sessions/{id}` 本来就必须暴露它，且只能枚举自己的、越权一律 404；
    要彻底消除需给 `sessions` 加 `public_id` 列 —— 那要迁移，本阶段不做。

    ⚠️ `user_agent` 是**客户端完全可控**的字符串（服务端只截断到 255 字符，
    不做也不该做内容清洗）。前端渲染到设备列表时**必须转义**，否则就是一个
    存储型 XSS 入口。
    """

    id: int
    issued_at: datetime
    last_seen_at: datetime
    user_agent: str | None
    #: 是否为发起本次请求的那个会话（裁决 B-3）。客户端读不到 `HttpOnly` Cookie，
    #: 无法自己判断，必须由服务端给出。
    current: bool
