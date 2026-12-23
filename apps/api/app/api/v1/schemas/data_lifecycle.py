"""个人数据管理（Phase 19）的请求/响应模型。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ExportCreateRequest(BaseModel):
    """发起一次导出。密码确认与 CSRF 是两道独立的门。

    `extra="forbid"`：不接受任何"范围"参数 —— 导出范围由服务端固定，
    客户端不能要求"顺便把别人的也导出来"。
    """

    model_config = ConfigDict(extra="forbid")

    confirm_password: str = Field(description="当前账号密码；错则 403")


class ExportJobOut(BaseModel):
    """一份导出的状态。**不包含**文件内容或磁盘路径。"""

    id: int
    state: Literal["ready", "failed", "expired"]
    size_bytes: int | None
    counts: dict[str, Any]
    expires_at: datetime | None
    created_at: datetime
    #: 仅在 state=ready 时给下载用的文件名（不含路径）
    download_filename: str | None = None


class DeletionCreateRequest(BaseModel):
    """发起自助删号。

    二次确认是**字面量**而不是布尔：勾选框很容易被脚本顺手设成 true，
    而"手输一遍删除范围"至少要求调用方读过那句话。
    """

    model_config = ConfigDict(extra="forbid")

    confirm_password: str = Field(description="当前账号密码；错则 403")
    confirm: Literal["delete_my_account"] = Field(
        description='必须原样传 "delete_my_account"'
    )


class DeletionJobOut(BaseModel):
    """删号已被**受理**（不表示已经清理完）。

    界面文案必须按这个语义写："已受理，账号已锁定，数据将由后台清理"。
    """

    id: int
    state: Literal["pending", "completed"]
    requested_at: datetime
    completed_at: datetime | None
    message: str = Field(
        default="已受理：账号已锁定，后台清理完成后将无法登录，也不能恢复。"
    )
