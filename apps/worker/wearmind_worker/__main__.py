"""WearMind 清理 Worker 的命令行入口（Phase 12）。

    # 单次（默认）。cron / 手工排查用它
    uv run python -m wearmind_worker run

    # 只读看一眼：会删多少、有多少待删文件。**不写任何东西**
    uv run python -m wearmind_worker run --dry-run

    # 常驻：按间隔重复（间隔见 WORKER_INTERVAL_S，或 --interval）
    uv run python -m wearmind_worker run --daemon

    # 最近几次执行结果（读 worker_runs，不经过任何 HTTP 端点）
    uv run python -m wearmind_worker status --limit 10

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 正常结束（含"另一进程正在跑，本轮跳过"与收到停止信号） |
| 1 | 至少一个任务失败（数据库不可用、提交结果未知等） |
| 2 | 配置缺失 / 不安全（例如没配 `DATABASE_URL`、`UPLOAD_DIR` 指向根目录） |
| 3 | `status --check` 判定不健康：有 `dead` 墓碑，或某任务最近一次运行失败 |

## 为什么 dry-run 不抢数据库锁

它一个字节都不写，抢锁只会让"人工看一眼"挡住真正该做的清理。代价是 dry-run
的数字可能与随后的真实 run 略有出入 —— 这个代价比"运维想看却看不了"小得多。

## 安全

日志只写任务名、状态、计数、耗时、错误**类名**。不写用户 id、文件名、路径、
异常消息 —— 那些会从日志泄漏到备份、日志平台和截图里。
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from datetime import UTC
from pathlib import Path
from types import FrameType

from app.core.config import Settings
from app.core.logging import setup_logging
from app.services.export_storage import ExportStorage
from app.services.image_storage import LocalImageStorage

from wearmind_worker.cleanup import SessionFactory
from wearmind_worker.config import (
    ConfigError,
    load_settings,
    safe_export_root,
    safe_upload_root,
)
from wearmind_worker.db import AdvisoryLock, build_engine, build_session_factory
from wearmind_worker.health import volume_usage
from wearmind_worker.runner import DEFAULT_TASKS, RunReport, execute_run, run_forever
from wearmind_worker.runs import health_snapshot, recent_runs

logger = logging.getLogger("wearmind.worker")

EXIT_OK = 0
EXIT_TASK_FAILED = 1
EXIT_CONFIG = 2
#: 只由 `status --check` 返回：给人/监控一个"该去看一眼"的信号。
#: 与 1 分开是刻意的 —— 1 是"这一轮跑失败了"，3 是"历史状态不健康"，
#: 两者的处置不同（前者重试，后者要人看 dead 墓碑）。
EXIT_UNHEALTHY = 3


def _setup_logging(fmt: str = "text") -> None:
    """与 API 共用同一套日志设施：`LOG_FORMAT`、`RedactionFilter`、脱敏 formatter。

    为什么要复用而不是继续 `basicConfig`：脱敏在 **formatter 层**（先 `format()`
    再 `redact_text()`）才覆盖得到异常堆栈，而 `basicConfig` 装的是裸 formatter ——
    于是同一条规则在 API 上生效、在 Worker 上失效。这不是理论问题：Worker 里
    `logger.warning("... %s", exc)` 一旦带上驱动消息，就会绕过全部规则。

    代价是格式仍以 API 的 `TEXT_FORMAT` 为准（含 `request_id` 占位 `-`）——
    Worker 没有请求上下文，但字段一致反而让日志平台只维护一套解析规则。
    """
    setup_logging(level="INFO", fmt=fmt)
    # 时间戳一律 UTC：与库里的时间、与 `worker_runs.started_at` 同一基准，
    # 否则"22:10 跑的那轮"在服务器本地时区里会对不上任何一条记录。
    logging.Formatter.converter = time.gmtime


def _install_stop_handlers(stop: threading.Event) -> None:
    """SIGINT / SIGTERM 都只做一件事：置位停止信号。

    真正的收尾发生在任务循环里（做完手上这一条、记账、返回）。在这里直接
    `sys.exit()` 会把"删了文件但没清墓碑"这种半截状态留得更频繁。
    """

    def _handler(signum: int, _frame: FrameType | None) -> None:
        logger.warning("signal received signum=%d; finishing current step then stopping", signum)
        stop.set()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            signal.signal(signum, _handler)
        except (ValueError, OSError):
            # 非主线程 / 平台不支持：没有信号处理也能跑，只是要等当前轮结束
            logger.warning("signal handler not installed signal=%s", name)


def _parse_tasks(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return DEFAULT_TASKS
    tasks = tuple(part.strip() for part in raw.split(",") if part.strip())
    unknown = [task for task in tasks if task not in DEFAULT_TASKS]
    if unknown or not tasks:
        raise ConfigError(f"未知任务：{','.join(unknown) or raw}；可选 {','.join(DEFAULT_TASKS)}")
    return tasks


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m wearmind_worker",
        description="WearMind 过期数据清理 Worker（只做清理，不做模型任务/通知）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="跑清理任务")
    mode = run.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="跑一轮就退出（默认）")
    mode.add_argument("--daemon", action="store_true", help="常驻，按间隔重复")
    run.add_argument("--dry-run", action="store_true", help="只读计数，不写任何东西")
    run.add_argument(
        "--tasks", metavar="A,B", help=f"要跑的任务，逗号分隔（默认 {','.join(DEFAULT_TASKS)}）"
    )
    run.add_argument("--interval", type=int, metavar="SEC", help="常驻模式的间隔（秒）")

    status = sub.add_parser("status", help="查看最近几次执行结果")
    status.add_argument("--limit", type=int, default=10, metavar="N", help="最多显示几条")
    status.add_argument(
        "--check",
        action="store_true",
        help="健康检查模式：有 dead 墓碑或最近一次任务失败时以退出码 3 结束",
    )
    return parser


def _print_report(report: RunReport, *, dry_run: bool) -> None:
    """把结果打到 stderr（与日志同一路），一行一个任务。"""
    prefix = "dry-run" if dry_run else "run"
    for outcome in report.outcomes:
        counts = ",".join(f"{key}={outcome.counts[key]}" for key in sorted(outcome.counts))
        print(
            f"{prefix} task={outcome.task} status={outcome.status} "
            f"error_class={outcome.error_class or '-'} {counts}",
            file=sys.stderr,
        )


def _status(sessions: SessionFactory, settings: Settings, limit: int, *, check: bool = False) -> int:
    rows = recent_runs(sessions, limit=max(1, limit))
    if not rows and not check:
        print("no runs recorded yet", file=sys.stderr)
        return EXIT_OK
    for row in rows:
        counts = ",".join(f"{key}={row['counts'][key]}" for key in sorted(row["counts"]))
        # 库里是 timestamptz，驱动按**本机时区**返回；这里显式转 UTC 再打 `Z`，
        # 否则"18:46Z"会把一个 +08:00 的时刻说成 UTC —— 对排障是直接误导。
        started = row["started_at"].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(
            f"{started} task={row['task']} status={row['status']} "
            f"duration_ms={row['duration_ms']} error_class={row['error_class'] or '-'} "
            f"run_id={row['run_id'][:8]} {counts}"
        )
    if not check:
        return EXIT_OK
    return _check(sessions, settings)


def _check(sessions: SessionFactory, settings: Settings) -> int:
    """健康检查：`dead` 墓碑为 0、没有 `failed` 的最近一次运行、且卷未接近写满。

    为什么把 `dead` 当不健康：那些文件**再也删不掉了**（重试次数已用完），
    它们会一直占着磁盘，且不会自己恢复。监控要么据此告警，要么就永远不知道。

    为什么把磁盘也算进来：墓碑为 0 也可能只是"还没删到"，而磁盘满会让下一轮
    连**记录**都写不进去。两项独立判据，任一命中都值得看一眼。

    磁盘项只对**存在**的路径生效（见 `volume_usage`）：在容器外跑 `status` 时
    `/data/uploads` 不存在，此时不应把"看不到"误报成"满了"。
    """
    snapshot = health_snapshot(sessions)
    failed = [row for row in snapshot["latest"] if row["status"] == "failed"]
    disks = volume_usage(
        {"uploads": Path(settings.upload_dir), "exports": Path(settings.export_dir)}
    )
    over = {name: pct for name, pct in disks.items() if pct >= settings.worker_disk_warn_percent}
    healthy = snapshot["dead"] == 0 and not failed and not over

    disk_text = " ".join(f"disk_{name}={pct:.1f}%" for name, pct in sorted(disks.items()))
    print(
        f"check status={'ok' if healthy else 'unhealthy'} dead={snapshot['dead']} "
        f"pending={snapshot['pending']} failed_tasks={len(failed)} {disk_text or 'disk=-'}",
        file=sys.stderr,
    )
    for row in failed:
        started = row["started_at"].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        # 只报任务名与错误类名：错误消息可能带 SQL/路径，那是日志而非告警该有的内容
        print(
            f"check task={row['task']} last_status=failed at={started} "
            f"error_class={row['error_class'] or '-'}",
            file=sys.stderr,
        )
    if over:
        detail = " ".join(f"{name}={pct:.1f}%" for name, pct in sorted(over.items()))
        print(
            f"check disk=unhealthy warn_percent={settings.worker_disk_warn_percent} {detail}",
            file=sys.stderr,
        )
    return EXIT_OK if healthy else EXIT_UNHEALTHY


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    # 先用 text 兜底：`load_settings()` 失败时也要有一条**可读**的记录。
    # 配置就绪后再按 LOG_FORMAT 切换（见下方），所以这里不是最终格式。
    _setup_logging()

    try:
        settings = load_settings()
        storage_root = safe_upload_root(settings)
        export_root = safe_export_root(settings)
        tasks = _parse_tasks(getattr(args, "tasks", None))
        interval = getattr(args, "interval", None)
        if interval is not None and interval < 10:
            raise ConfigError("--interval 至少 10 秒")
    except ConfigError as exc:
        # 消息里只有"缺什么"，不含任何配置值
        logger.error("config error: %s", exc)
        return EXIT_CONFIG

    # 配置就绪：按 LOG_FORMAT 决定 text / json。两者都带脱敏 formatter，
    # 所以容器里 `LOG_FORMAT=json` 对 Worker 终于也生效了（此前只作用于 API）。
    _setup_logging(settings.log_format.value)

    engine = build_engine(settings)
    sessions = build_session_factory(engine)
    stop = threading.Event()
    _install_stop_handlers(stop)
    storage = LocalImageStorage(storage_root)
    export_storage = ExportStorage(export_root)

    try:
        if args.command == "status":
            return _status(sessions, settings, args.limit, check=args.check)

        if args.dry_run:
            report = execute_run(
                settings=settings,
                sessions=sessions,
                storage=storage,
                export_storage=export_storage,
                tasks=tasks,
                dry_run=True,
                stop=stop,
            )
            _print_report(report, dry_run=True)
            return EXIT_TASK_FAILED if report.failed else EXIT_OK

        lock = AdvisoryLock(engine)
        with lock as granted:
            if not granted:
                # 另一个 Worker 正在跑。这不是错误：清理是幂等的，跳过比排队更安全
                logger.warning("another worker holds the advisory lock; skipping this run")
                return EXIT_OK

            if args.daemon:
                return run_forever(
                    settings=settings,
                    sessions=sessions,
                    storage=storage,
                    export_storage=export_storage,
                    tasks=tasks,
                    stop=stop,
                    interval_s=interval,
                    lock_guard=lock.check,
                )

            report = execute_run(
                settings=settings,
                sessions=sessions,
                storage=storage,
                export_storage=export_storage,
                tasks=tasks,
                stop=stop,
                lock_guard=lock.check,
            )
            _print_report(report, dry_run=False)
            return EXIT_TASK_FAILED if report.failed else EXIT_OK
    except Exception as exc:  # noqa: BLE001 - 顶层兜底：只暴露类名，不打印异常链
        logger.error("worker aborted error_class=%s", type(exc).__name__)
        return EXIT_TASK_FAILED
    finally:
        engine.dispose()
        logger.info("worker exit")


if __name__ == "__main__":
    sys.exit(main())
