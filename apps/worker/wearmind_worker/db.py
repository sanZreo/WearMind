"""Worker 的数据库连接与**跨进程**互斥（Phase 12）。

## 为什么不用进程内锁

`threading.Lock` 只能挡住同一个进程里的两个线程。真正会重复执行的是
"运维多起了一个进程"、"systemd 与手动命令同时跑"、"上一轮还没结束、定时器又触发"。
这些情况下进程内锁一个都挡不住。

因此用 PostgreSQL 的**会话级咨询锁**（`pg_try_advisory_lock`）：

- 按一个固定的 bigint 键抢占；拿不到就说明**有别的 Worker 正在跑**，这轮直接放过
  （不排队、不等待 —— 排队会让两个进程串行做同一件事，那正是要避免的）；
- 锁挂在一条**专用连接**上，与业务事务无关：业务连接提交/回滚都不影响它；
- 进程退出（含被 kill）时连接断开，锁由数据库自动释放 —— 不会出现"死锁导致
  永远没人清理"这种僵局。

## 为什么抢到锁之后要立刻 `commit()`

`SELECT pg_try_advisory_lock(...)` 会隐式开一个事务。如果一直挂着，这条连接就会
停在 `idle in transaction` —— 那会挡住 autovacuum（清理墓碑/凭据本来就依赖
autovacuum 保持表小）。咨询锁是**会话级**的，`commit()` 不会释放它，所以
"开锁 → 提交 → 保持连接"既安全又不留长事务。

## 为什么池子只有 2 条

一条给锁，一条给业务。不是"够用就行"，而是**明确上限**：Worker 是可并行的
安全阀，不是吞吐的主力；池子开大只会让"到底占了几条连接"变得不可预测。
"""

from __future__ import annotations

import logging

from app.core.config import Settings
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

logger = logging.getLogger("wearmind.worker")

#: 固定的咨询锁键（`WMLK` 的 ASCII 十六进制）。改动它等于"新旧进程互相看不见"，
#: 因此写成常量而不是配置项 —— 这不是一个该按环境变化的旋钮。
ADVISORY_LOCK_KEY = 0x574D4C4B


def build_engine(settings: Settings) -> Engine:
    """建一个 Worker 专用的 Engine（不做进程级单例）。"""
    return create_engine(
        settings.database_url,
        echo=settings.db_echo,
        pool_pre_ping=True,
        pool_size=2,
        max_overflow=0,
        connect_args={"connect_timeout": 5},
    )


def build_session_factory(engine: Engine) -> sessionmaker[Session]:
    """`expire_on_commit=False`：提交后还要读刚写的计数，别让它再回库一趟。"""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class LockLost(RuntimeError):
    """咨询锁已经不在（连接断开 / 换成另一条连接）。

    **这不是"可以继续跑"的状态**：会话级锁随连接断开由数据库释放，此刻很可能
    已经有第二个 Worker 拿到了锁。继续删文件就不再是"有人保证互斥"，
    而是"两个进程同时改同一批数据"。所以一旦抛出，任务立刻收尾。
    """


class AdvisoryLock:
    """数据库层的互斥。`acquire()` 返回 `False` 表示**别人正在跑**。

    用法：

        with AdvisoryLock(engine) as free:
            if not free:
                ...  # 这轮跳过，不算失败
            lock.check()   # 每批之前调用：连接死了就抛 LockLost

    锁**必须**由同一条物理连接持有与释放：会话级锁绑在连接上，换一条连接执行
    `pg_advisory_unlock` 只会得到 `False`（那条连接根本没持锁）。因此这里记住
    `backend_pid`，`check()` 每次比对它 —— pid 变了就说明物理连接已经换了。
    """

    __slots__ = ("_backend_pid", "_connection", "_engine")

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._connection = None
        self._backend_pid: int | None = None

    @property
    def backend_pid(self) -> int | None:
        """持锁连接的 `pg_backend_pid()`；没持锁时为 `None`。"""
        return self._backend_pid

    def acquire(self) -> bool:
        connection = self._engine.connect()
        try:
            granted = bool(
                connection.exec_driver_sql(
                    "SELECT pg_try_advisory_lock(%s)", (ADVISORY_LOCK_KEY,)
                ).scalar()
            )
            pid = connection.exec_driver_sql("SELECT pg_backend_pid()").scalar()
            # 结束隐式事务：锁是会话级的，提交不会放掉它，但会避免 idle-in-transaction
            connection.commit()
        except BaseException:
            connection.close()
            raise
        if not granted:
            connection.close()
            return False
        self._connection = connection
        self._backend_pid = int(pid) if pid is not None else None
        return True

    def check(self) -> None:
        """确认锁仍由**同一条物理连接**持有。失败即抛 `LockLost`。

        只做一次 `pg_backend_pid()` 查询：它既能发现"连接已断"，也能发现
        "连接被池子换掉了"（pid 不同）。刻意不靠 `connection.closed` 之类的本地状态 ——
        半死不活的 TCP 连接在本地看起来仍然是打开的。
        """
        connection = self._connection
        if connection is None or self._backend_pid is None:
            raise LockLost("advisory lock is not held")
        try:
            pid = connection.exec_driver_sql("SELECT pg_backend_pid()").scalar()
            connection.commit()
        except Exception as exc:
            raise LockLost("advisory lock connection lost") from exc
        if pid is None or int(pid) != self._backend_pid:
            raise LockLost("advisory lock connection changed")

    def release(self) -> None:
        connection = self._connection
        if connection is None:
            return
        try:
            unlocked = connection.exec_driver_sql(
                "SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_KEY,)
            ).scalar()
            connection.commit()
            if not unlocked:
                # 释放时才知道锁已经不在（连接被换/被断）。只记录，不抛：
                # 进程已经在收尾，抛错只会盖掉真正的业务结果。
                logger.warning("advisory lock was no longer held at release time")
        except Exception:  # noqa: BLE001 - 释放失败只影响下一次抢占，连接关闭同样会释放
            logger.warning("advisory lock release failed; closing connection instead")
        finally:
            connection.close()
            self._connection = None
            self._backend_pid = None

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


__all__ = [
    "ADVISORY_LOCK_KEY",
    "AdvisoryLock",
    "LockLost",
    "build_engine",
    "build_session_factory",
]
