"""数据库连接模块。

职责：
1. 提供惰性创建的 Engine（导入本模块不会产生任何网络连接）；
2. 提供 check_database() 用于健康检查，如实返回未配置 / 连不上 / 已连接；
3. 提供 get_session_factory() 供数据访问层使用。

注意：本模块存在 ≠ 数据库已验证。是否真正连通以 check_database() 的返回为准。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import AppEnv, get_settings
from app.core.redact import redact_text

logger = logging.getLogger(__name__)

DatabaseState = Literal["not_configured", "connected", "unreachable"]

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


class CommitOutcomeUnknown(RuntimeError):
    """**提交阶段**失败：COMMIT 可能已在服务端生效，也可能没有（Phase 4 修）。

    ## 为什么需要单独一个类型，而不是复用 `SQLAlchemyError`

    "提交前的失败"与"提交时的失败"对调用方的含义完全不同：

    | 失败点 | 事务状态 | 能否清理刚写入的副作用 |
    |---|---|---|
    | `flush()` / 语句执行 | 确定未提交 | **能**：没人会引用它 |
    | `commit()` | **未知** | **不能**：服务端可能已经提交，清理就会制造"库里有行、盘上没文件" |

    典型场景是「COMMIT 已送达数据库、但应答在返回途中丢失」：客户端与进程都
    只看到异常，而数据其实已经落库。此时如果调用方按"失败"去删掉刚写出的文件，
    数据库里那条记录就永远指向一个不存在的文件 —— 孤儿只是占空间，**缺文件是数据损坏**。

    所以这里只表达一件事：*别把这次失败当成"什么都没发生"*。原始异常挂在
    `__cause__` 上，向上抛的语义不变（对外仍是 500，不伪装成功）。
    """

    def __init__(self) -> None:
        super().__init__("事务提交结果未知：COMMIT 可能已生效，不得据此清理已写入的副作用")


@dataclass(frozen=True)
class DatabaseStatus:
    state: DatabaseState
    detail: str
    latency_ms: float | None = None

    @property
    def connected(self) -> bool:
        return self.state == "connected"


def get_engine() -> Engine:
    """惰性创建 Engine。未配置 DATABASE_URL 时直接报错，避免静默使用默认库。"""
    global _engine
    settings = get_settings()
    if not settings.database_configured:
        raise RuntimeError("DATABASE_URL 未配置，数据库功能不可用")
    if _engine is None:
        _engine = create_engine(
            settings.database_url,
            echo=settings.db_echo,
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=5,
            # psycopg 的 libpq 参数：连接超时 2 秒，避免健康检查被长时间挂住
            connect_args={"connect_timeout": 2},
        )
        logger.info("database engine created: %s", _engine.url.render_as_string(hide_password=True))
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(bind=get_engine(), autoflush=False, expire_on_commit=False)
    return _session_factory


def check_database() -> DatabaseStatus:
    """实际尝试 `SELECT 1`。任何异常都归类为 unreachable，且不泄露 DSN。"""
    settings = get_settings()
    if not settings.database_configured:
        return DatabaseStatus(
            state="not_configured",
            detail="DATABASE_URL 未配置",
        )

    started = time.perf_counter()
    try:
        engine = get_engine()
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        return DatabaseStatus(state="connected", detail="SELECT 1 成功", latency_ms=latency_ms)
    except Exception as exc:  # noqa: BLE001 - 健康检查需要吞掉所有连接异常
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        # 只回传异常类型与（脱敏后的）首行；生产环境连这行也不给 ——
        # `/health` 是**未认证**端点，数据库拓扑与驱动行为不该对外描述。
        detail = _safe_failure_detail(exc, settings)
        logger.warning("database health check failed: %s", detail)
        return DatabaseStatus(state="unreachable", detail=detail, latency_ms=latency_ms)


def _safe_failure_detail(exc: Exception, settings) -> str:
    """把连接失败翻译成"可公开"的一句话。"""
    name = type(exc).__name__
    if settings.app_env is AppEnv.production:
        return f"{name}（详情见服务端日志）"

    message = str(exc).strip()
    if not message:
        return name
    # 驱动消息里可能出现整条 DSN（含口令）与用户输入，先过一遍脱敏规则
    return f"{name}: {redact_text(message.splitlines()[0][:200])}"


def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None
