"""用户上下文（UserContext）。

这是整个后端**唯一**的用户身份载体。设计约束：

1. `UserContext` 由后端在请求进入时解析，**绝不**由请求体、查询参数或普通请求头构造。
   客户端无法通过传 `user_id` 影响数据归属 —— 因为没有任何代码路径把客户端值
   写进 `UserContext`。
2. `frozen=True` + `slots=True`：不可变。仓储层拿到它之后无法被调用方改写，
   避免"中途换用户"这类隐蔽的越权路径。
3. `origin` 显式标注身份来源：
   - `development_identity`：本地开发用的固定身份（**不是认证**）
   - `authenticated`：由服务端会话令牌解析得出（T7 起可用；仍是"有状态会话 +
     `HttpOnly` Cookie"，不是 JWT）

> ⚠️ 两条来源**不同时存在**：请求带 Cookie 时只走会话解析，会话无效就 401，
> **不会**回落成开发身份（否则"无效令牌"在开发环境里会静默变成"登录成功"，
> 而生产行为是 401 —— 这种环境差异最难在测试里发现）。只有**完全没有 Cookie**
> 时才回落到开发身份，且仍需 `APP_ENV=development` + 显式开启。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum


class UserOrigin(StrEnum):
    """身份来源。用于审计与断言，不能作为授权依据。"""

    development_identity = "development_identity"
    authenticated = "authenticated"


@dataclass(frozen=True, slots=True)
class UserContext:
    """当前请求的用户上下文。

    Attributes:
        user_id: 内部数据库主键（`users.id`），仓储层用它做数据隔离。
        public_id: 对外标识（UUID），用于日志与将来的对外接口，不暴露自增顺序。
        origin: 身份来源。`development_identity` 表示开发注入；`authenticated`
            表示本次身份由**会话令牌**解析得出（T7 起，仅此一种认证路径）。
        session_id: `sessions.id`；只有 `authenticated` 来源才有值。开发身份不是
            会话，因此为 `None`。用于"当前会话"标记与续期接线 —— 它**不是**授权
            依据（授权只看 `user_id`）。
        role: 角色（Phase 16）。**每次请求**从 `users.role` 读出来，不在会话里缓存 ——
            撤权因此立即生效，而不是等那个人的会话过期。默认 `user`：任何"没写角色"
            的构造点（测试、脚本）都只能是普通用户，不可能默认获得管理权限。
    """

    user_id: int
    public_id: uuid.UUID
    origin: UserOrigin = UserOrigin.development_identity
    session_id: int | None = None
    role: str = "user"

    def __post_init__(self) -> None:
        # 防御性校验：user_id 必须是正整数，否则说明上游解析出了问题。
        # 放在这里而不是靠类型注解 —— 注解在运行时不生效。
        if not isinstance(self.user_id, int) or isinstance(self.user_id, bool) or self.user_id <= 0:
            raise ValueError(f"UserContext.user_id 必须是正整数，收到 {self.user_id!r}")
        if not isinstance(self.public_id, uuid.UUID):
            raise TypeError("UserContext.public_id 必须是 uuid.UUID")
        if self.session_id is not None and (
            not isinstance(self.session_id, int)
            or isinstance(self.session_id, bool)
            or self.session_id <= 0
        ):
            raise ValueError(
                f"UserContext.session_id 必须是正整数或 None，收到 {self.session_id!r}"
            )
        # 身份来源与会话必须一致：开发身份没有会话，认证身份必来自某条会话。
        # 反之（authenticated 却没有 session_id）说明解析路径漏了一步，
        # 那会让续期静默失效 —— 用户会在 7 天后"随机掉线"且日志里看不出原因。
        if self.origin is UserOrigin.authenticated and self.session_id is None:
            raise ValueError("authenticated 来源必须带 session_id")
        if self.origin is UserOrigin.development_identity and self.session_id is not None:
            raise ValueError("development_identity 来源不应带 session_id")
        # 角色值直接进授权判定（`deps.require_admin`），所以非法值必须在这里炸掉，
        # 而不是让一个 "Admin" / " admin" 之类的拼写静默变成"不是管理员"。
        if self.role not in {"user", "admin"}:
            raise ValueError(f"UserContext.role 必须是 user 或 admin，收到 {self.role!r}")

    @property
    def is_development_identity(self) -> bool:
        return self.origin is UserOrigin.development_identity

    @property
    def is_admin(self) -> bool:
        """是否管理员。**只读** `role`，不做任何"或"判断。"""
        return self.role == "admin"

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<UserContext user_id={self.user_id} origin={self.origin.value} role={self.role}>"
