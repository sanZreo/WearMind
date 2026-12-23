"""文件清理的**墓碑**（Phase 12）。

## 为什么需要这张表

清理一个临时资产要动两处：数据库里的行、磁盘上的文件。两者不在一个事务里，
所以"删行成功、删文件前进程没了"是随时会发生的。如果没有一条持久线索，
那个文件就永远是孤儿 —— 没人知道它该被删，也没人知道它属于谁。

墓碑就是那条线索：**删行与写墓碑在同一个事务里提交**。于是：

| 提交结果 | 墓碑 | 文件 | 后果 |
|---|---|---|---|
| 成功 | 有 | 还在 | 下一轮按墓碑删文件，全程可重放 |
| 失败 | 没有 | 还在 | 行还在，文件也还被引用 —— 什么都没发生 |
| **未知** | 可能有、可能没有 | **不删** | 有墓碑则下轮删，没墓碑则行还在；两种都安全 |

"提交结果未知时不删文件"是这张表存在的**前提**：它让我们可以只信**已提交**的状态，
而不必猜。

## 为什么记 `kind` 而不是只记 `storage_key`

眼下只有一类带文件的临时资产（识别草稿）。但"哪些表会产出待删文件"是会变的
（例如将来的导出文件）。多一列 `kind` 就能让同一张队列承接不同来源，而不必
在 storage_key 上猜语义 —— 也避免"这条键到底指哪张表"的隐式约定。

## 为什么 `attempts` 与 `last_error_class`

删文件失败通常是可重试的（被占用、权限暂时不对），但**永远失败**的也可能存在
（键非法、目录被改成只读）。所以：有界重试 + 只记错误**类别**（不记消息：
`OSError` 的消息里常带完整路径，而路径不该进日志或数据库）。

`dead` 是终态：不再自动重试，等运维看一眼再决定。把"重试到天荒地老"换成
"明确停手并留痕"，比在日志里刷同一条警告诚实。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Identity,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.models.enums import CleanupKind, CleanupState

_KINDS_IN = ", ".join(f"'{value}'" for value in CleanupKind.values())
_STATES_IN = ", ".join(f"'{value}'" for value in CleanupState.values())

#: 与 `draft_images` / `item_images` 同一个形态约束；Phase 19 起加上导出文件的
#: `.json`。清理队列只接受随机键，于是"往队列里塞 `../../etc/passwd`"在数据库层
#: 就写不进去 —— 这是路径穿越的第一道（也是唯一不依赖应用代码的）防线。
STORAGE_KEY_PATTERN = r"^[0-9a-f]{32}\.(jpg|png|json)$"


class CleanupTombstone(Base, TimestampMixin):
    __tablename__ = "cleanup_tombstones"

    __table_args__ = (
        CheckConstraint(f"kind IN ({_KINDS_IN})", name="kind_valid"),
        CheckConstraint(f"storage_key ~ '{STORAGE_KEY_PATTERN}'", name="storage_key_pattern"),
        CheckConstraint(f"state IN ({_STATES_IN})", name="state_valid"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        # 同一个文件不需要两条待删记录：删行与写墓碑在同一事务，重放时可能重复入队，
        # 靠这条唯一约束 + `ON CONFLICT DO NOTHING` 收敛，而不是先查后写。
        UniqueConstraint("kind", "storage_key"),
        # 扫描条件固定是「待处理 + 到点了」，索引照着这个形状建
        Index("ix_cleanup_tombstones_state_next_attempt_at", "state", "next_attempt_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)

    kind: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=CleanupKind.draft_image.value
    )
    #: 随机文件名（**不是路径**）。删除时仍要过存储层的键校验与根目录比对。
    storage_key: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(
        String(12), nullable=False, server_default=CleanupState.pending.value
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    #: 下次允许尝试的时刻。失败退避靠它，不靠进程内的 sleep —— 进程重启后照样生效。
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    #: 只记异常的**类名**。消息里常见完整路径，不该落库也不该进日志。
    last_error_class: Mapped[str | None] = mapped_column(String(64), nullable=True)

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        # 不打印 storage_key：它是"能定位文件"的信息
        return f"<CleanupTombstone id={self.id} kind={self.kind!r} state={self.state!r}>"


__all__ = ["STORAGE_KEY_PATTERN", "CleanupTombstone"]
