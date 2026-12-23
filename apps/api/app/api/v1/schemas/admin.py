"""管理 API 的请求 / 响应模型（Phase 16）。

三条与 `schemas/auth.py` 相同的硬约束：

1. `extra="forbid"` —— 请求体里出现未声明字段一律 422。这里尤其重要：
   管理端点**没有** `role`、`user_id`、`actor` 之类的字段，客户端连"指定操作者"
   或"顺手改个角色"的入口都不存在。
2. 响应只包含管理决策真正需要的字段：没有密码哈希、没有令牌、没有自增 id、
   没有完整邮箱、没有任何被管理者的业务内容。
3. 时间一律由服务端给出（`datetime`，带时区），前端只做展示。

`confirm_password` 是"近期密码确认"的载荷：它只在本次请求体内存在，
不进日志、不进审计（`admin_service` 的审计字段里没有它）。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _StrictModel(BaseModel):
    """拒绝未知字段的基类：多传一个字段就 422，而不是被静默忽略。"""

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# 用户列表
# ---------------------------------------------------------------------------


class AdminUserOut(BaseModel):
    """管理列表的一行。

    `email_masked` 是**打码**后的地址（`a***@example.com`）：管理员要确认"是这个人"，
    不需要拿到可撞库的完整地址。要按完整邮箱定位账号时走 CLI，那里没有 HTTP 面。
    """

    public_id: uuid.UUID
    display_name: str | None
    email_masked: str | None
    role: Literal["user", "admin"]
    status: Literal["active", "disabled"]
    created_at: datetime
    #: 最近一次会话活跃时刻；从未登录过则为 `null`（**不用** `created_at` 冒充）
    last_seen_at: datetime | None


class AdminUserListOut(BaseModel):
    items: list[AdminUserOut]
    total: int
    limit: int
    offset: int


# ---------------------------------------------------------------------------
# 写操作
# ---------------------------------------------------------------------------


class ConfirmRequest(_StrictModel):
    """需要"近期密码确认"的写操作的请求体。

    只要求**当前账号密码**，不要求 CSRF 之外的任何令牌：CSRF 已经在依赖层校验，
    这里补的是"按按钮的是不是本人"——例如有人借走了一台已登录的机器。
    """

    confirm_password: str = Field(
        description=(
            "操作者当前账号的密码。只在本次请求体内存在；不落库、不进日志、不进审计。"
            "错误 → 403 password_confirmation_failed"
        )
    )


class RevokeSessionsOut(BaseModel):
    public_id: uuid.UUID
    revoked_sessions: int


class UserStatusOut(BaseModel):
    """停用 / 恢复的结果。

    `revoked_sessions` 明确回显：停用会把该用户所有设备踢下线，管理员需要知道
    "踢了几台"，否则无法判断这次操作到底影响了多少人。
    """

    public_id: uuid.UUID
    status: Literal["active", "disabled"]
    revoked_sessions: int


class RegistrationOut(BaseModel):
    open: bool


class RegistrationUpdateRequest(_StrictModel):
    open: bool = Field(description="true = 允许自助注册；false = 只能由管理员建号")
    confirm_password: str = Field(description="操作者当前账号的密码（敏感动作要求近期确认）")


# ---------------------------------------------------------------------------
# 运行概览
# ---------------------------------------------------------------------------


class WorkerRunOut(BaseModel):
    """最近一次 Worker 任务的摘要。**只有计数与状态**，没有日志、文件名或路径。"""

    task: str
    status: str
    started_at: datetime
    duration_ms: int
    error_class: str | None
    counts: dict[str, int]


class DatabaseHealthOut(BaseModel):
    #: `not_configured` / `connected` / `unreachable`（与 `/health` 同一套口径）
    state: str
    latency_ms: float | None


class AdminCountsOut(BaseModel):
    total: int
    active: int
    admins: int


class CleanupCountsOut(BaseModel):
    pending: int
    dead: int


class OverviewOut(BaseModel):
    database: DatabaseHealthOut
    users: AdminCountsOut
    cleanup: CleanupCountsOut
    recent_runs: list[WorkerRunOut]


# ---------------------------------------------------------------------------
# 审计
# ---------------------------------------------------------------------------


class AuditEntryOut(BaseModel):
    created_at: datetime
    actor_public_id: str | None
    action: str
    target_public_id: str | None
    result: Literal["ok", "denied", "failed"]
    error_class: str | None
    request_id: str | None


class AuditListOut(BaseModel):
    items: list[AuditEntryOut]
    limit: int
    offset: int
