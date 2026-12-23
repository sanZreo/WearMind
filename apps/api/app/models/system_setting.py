"""运行期可变的少量全局设置（Phase 16）。

## 为什么不用环境变量

本阶段唯一的设置项是**注册开关**，而它必须能被管理员在后台改、立即生效、并留审计。
环境变量需要改 `.env` + 重启容器，既做不到"立即生效"，也留不下"谁在什么时候关的"。

## 为什么是 key/value 而不是一张宽表

将来可能还会有一两个同类开关（例如"是否允许上传"）。宽表每加一项就是一次迁移；
key/value 加一项只是一行 INSERT。代价是没有数据库级类型约束 —— 当前只有一个键，
值域在 `settings_service` 里收口（`REGISTRATION_OPEN` 只接受 `true` / `false`）。

## 缺行 = 用默认值

迁移**不写入**初始行：升级后"没有这一行"必须与升级前行为一致（注册开着）。
把默认值写进模型层而不是靠运维手工补一行，才不会出现"迁移完就没人能注册"。
"""

from __future__ import annotations

from sqlalchemy import BigInteger, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin

#: 键名常量放在模型层：`settings_service` 与迁移/脚本都用同一份字符串。
REGISTRATION_OPEN_KEY = "registration_open"


class SystemSetting(Base, TimestampMixin):
    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 谁改的（`users.id`）。只作排查线索；审计表里另有完整记录。
    updated_by_user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<SystemSetting key={self.key!r} value={self.value!r}>"


__all__ = ["REGISTRATION_OPEN_KEY", "SystemSetting"]
