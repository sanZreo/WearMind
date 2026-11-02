"""清理队列（墓碑）的读写辅助（Phase 12）。

两个动作，**不**提交事务 —— 事务边界由调用方决定，这是刻意的：

- `record_tombstones()` 必须与"删行"在**同一个事务**里。分开提交会留下一个
  窗口：行删了、墓碑没写，那个文件就再也没人知道该删。
- `clear_tombstones()` 在文件**确实删掉之后**调用。反过来的顺序（先清墓碑
  再删文件）一旦中途崩溃，就丢了待删线索 —— 正是本轮要避免的那件事。

## 为什么只接受 `storage_key`

队列里不放路径，只放随机键（形如 `3f2a…c1.jpg`）。真正拼路径的仍然只有
`LocalImageStorage.path_for()`：它按正则校验键的形状，并把解析后的绝对路径
与存储根比对一次。队列这一层连"拼接"的能力都没有，是"防误删"的一部分：
即使有人往表里写了一条奇怪的键，删除时也会在键校验处被拒。
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models.cleanup_tombstone import CleanupTombstone
from app.models.enums import CleanupKind


def record_tombstones(
    session: Session, keys: Iterable[str], *, kind: CleanupKind = CleanupKind.draft_image
) -> int:
    """把待删文件记进队列（同键幂等）。返回**请求**的条数，不代表新增条数。

    用 `ON CONFLICT DO NOTHING` 而不是"先查再插"：重放（例如同一批删行重跑）
    会重复入队，而唯一约束 + 冲突忽略能把并发与重放都收敛掉，且只有一条 SQL。
    """
    values = [{"kind": kind.value, "storage_key": key} for key in keys]
    if not values:
        return 0
    session.execute(
        pg_insert(CleanupTombstone)
        .values(values)
        .on_conflict_do_nothing(index_elements=["kind", "storage_key"])
    )
    return len(values)


def clear_tombstones(
    session: Session, keys: Iterable[str], *, kind: CleanupKind = CleanupKind.draft_image
) -> int:
    """文件已删除后清掉对应行。返回删除条数。

    删不掉的墓碑**不是**问题：下一轮会再看到它，发现文件已不存在（删除是幂等的），
    然后再次清理。宁可多留一条记录，也不要为了"干净"在文件还在时就丢掉线索。
    """
    key_list = [key for key in keys]
    if not key_list:
        return 0
    result = session.execute(
        delete(CleanupTombstone).where(
            CleanupTombstone.kind == kind.value,
            CleanupTombstone.storage_key.in_(key_list),
        )
    )
    return int(result.rowcount or 0)


__all__ = ["clear_tombstones", "record_tombstones"]
