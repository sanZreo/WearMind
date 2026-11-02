"""Worker 的配置、命令行接线与退出码（Phase 12）。

这些用例**不碰数据库**：把 `load_settings` / `build_engine` / `execute_run` 全部
换成记录调用的假实现，测的是"接线与退出码"，不是清理逻辑本身（那在
`test_worker_cleanup.py`）。

为什么值得单独测：一个 CLI 最容易出的错不是"清理算错了"，而是
"`--dry-run` 竟然抢了锁"、"失败却返回 0"、"配置缺失还继续跑"。
这些错误在人工试跑时几乎看不出来，在 cron 里却会让告警永远不响。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from app.db.retention import utcnow
from wearmind_worker import __main__ as cli
from wearmind_worker.cleanup import TaskOutcome
from wearmind_worker.config import REPO_ROOT, ConfigError, load_settings, safe_upload_root
from wearmind_worker.runner import RunReport

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def test_missing_database_url_fails_loudly(tmp_path, monkeypatch):
    env_file = tmp_path / "worker.env"
    env_file.write_text("DATABASE_URL=\n", encoding="utf-8")
    monkeypatch.setenv("WEARMIND_ENV_FILE", str(env_file))

    with pytest.raises(ConfigError) as excinfo:
        load_settings()

    message = str(excinfo.value)
    assert "DATABASE_URL" in message
    # 只报"缺什么"，不回显任何配置值（更不该回显 DSN）
    assert "postgresql" not in message
    assert "password" not in message.lower()


def test_explicit_env_file_must_exist(tmp_path, monkeypatch):
    monkeypatch.setenv("WEARMIND_ENV_FILE", str(tmp_path / "nope.env"))

    with pytest.raises(ConfigError):
        load_settings()


def test_upload_root_refuses_dangerous_directories(monkeypatch, tmp_path):
    def _settings(upload_dir: str) -> SimpleNamespace:
        return SimpleNamespace(upload_root=Path(upload_dir))

    for dangerous in (Path(REPO_ROOT), Path.home(), Path(Path(tmp_path).anchor)):
        with pytest.raises(ConfigError):
            safe_upload_root(_settings(str(dangerous)))

    # 正常的临时目录可以通过（不存在的子目录也算正常：没有文件可删）
    assert safe_upload_root(_settings(str(tmp_path / "uploads"))) == (tmp_path / "uploads").resolve()


# ---------------------------------------------------------------------------
# CLI 接线
# ---------------------------------------------------------------------------


@pytest.fixture
def wiring(monkeypatch):
    """把 CLI 依赖全部换成假实现，并记录调用。"""
    calls: dict[str, list] = {
        "execute_run": [],
        "run_forever": [],
        "lock": [],
        "lock_check": [],
        "disposed": [],
        "status": [],
    }
    state = SimpleNamespace(
        settings=SimpleNamespace(worker_interval_s=300, database_url="postgresql+psycopg://x/y"),
        report=None,
        lock_granted=True,
        raise_on_lock=False,
        snapshot={"dead": 0, "pending": 0, "latest": []},
    )

    class _Engine:
        def dispose(self) -> None:
            calls["disposed"].append(True)

    class _Lock:
        def __init__(self, _engine) -> None:
            calls["lock"].append(True)
            if state.raise_on_lock:
                raise AssertionError("dry-run 不该抢锁")

        def __enter__(self) -> bool:
            return state.lock_granted

        def __exit__(self, *_exc) -> None:
            return None

        def check(self) -> None:
            """每批之前被调用；真实实现会查锁连接是否还是同一条。"""
            calls["lock_check"].append(True)

    def _execute_run(**kwargs):
        calls["execute_run"].append(kwargs)
        return state.report

    def _run_forever(**kwargs):
        calls["run_forever"].append(kwargs)
        return 0

    monkeypatch.setattr(cli, "load_settings", lambda: state.settings)
    monkeypatch.setattr(cli, "safe_upload_root", lambda _settings: Path("/tmp/wearmind-fake"))
    monkeypatch.setattr(cli, "build_engine", lambda _settings: _Engine())
    monkeypatch.setattr(cli, "build_session_factory", lambda _engine: object())
    monkeypatch.setattr(cli, "LocalImageStorage", lambda _root: object())
    monkeypatch.setattr(cli, "AdvisoryLock", _Lock)
    monkeypatch.setattr(cli, "execute_run", _execute_run)
    monkeypatch.setattr(cli, "run_forever", _run_forever)
    monkeypatch.setattr(cli, "_install_stop_handlers", lambda _stop: None)
    monkeypatch.setattr(
        cli, "recent_runs", lambda sessions, limit: calls["status"].append(limit) or []
    )
    monkeypatch.setattr(cli, "health_snapshot", lambda sessions: state.snapshot)
    state.calls = calls
    state.report = RunReport(
        run_id="a" * 32,
        started_at=utcnow(),
        outcomes=[TaskOutcome(task="receipts", status="ok", counts={"receipts_deleted": 0})],
    )
    return state


def test_single_run_exits_zero_and_records(wiring):
    assert cli.main(["run"]) == cli.EXIT_OK
    assert len(wiring.calls["execute_run"]) == 1
    assert wiring.calls["execute_run"][0].get("dry_run", False) is False
    assert len(wiring.calls["disposed"]) == 1


def test_dry_run_does_not_take_the_lock(wiring):
    wiring.raise_on_lock = True  # 一旦抢锁就抛 AssertionError

    assert cli.main(["run", "--dry-run"]) == cli.EXIT_OK
    assert wiring.calls["execute_run"][0]["dry_run"] is True
    assert wiring.calls["lock"] == []


def test_dry_run_with_failed_task_exits_one(wiring):
    wiring.report.outcomes[0].status = "failed"

    assert cli.main(["run", "--dry-run"]) == cli.EXIT_TASK_FAILED


def test_lock_held_by_another_worker_skips_without_work(wiring):
    wiring.lock_granted = False

    assert cli.main(["run"]) == cli.EXIT_OK
    assert wiring.calls["execute_run"] == [], "拿不到锁就什么都不做"
    assert len(wiring.calls["disposed"]) == 1


def test_failed_task_exits_one(wiring):
    wiring.report.outcomes[0].status = "failed"
    wiring.report.outcomes[0].error_class = "OperationalError"

    assert cli.main(["run"]) == cli.EXIT_TASK_FAILED


def test_daemon_passes_interval(wiring):
    assert cli.main(["run", "--daemon", "--interval", "60"]) == cli.EXIT_OK
    assert wiring.calls["run_forever"][0]["interval_s"] == 60
    assert wiring.calls["execute_run"] == []


def test_unknown_task_is_a_config_error(wiring):
    assert cli.main(["run", "--tasks", "draft_images,nope"]) == cli.EXIT_CONFIG
    assert wiring.calls["execute_run"] == []


def test_too_small_interval_is_a_config_error(wiring):
    assert cli.main(["run", "--daemon", "--interval", "5"]) == cli.EXIT_CONFIG


def test_config_error_exits_two(monkeypatch, wiring):
    def _boom():
        raise ConfigError("DATABASE_URL 未配置：Worker 无法运行")

    monkeypatch.setattr(cli, "load_settings", _boom)

    assert cli.main(["run"]) == cli.EXIT_CONFIG


def test_status_command_lists_recent_runs(wiring):
    assert cli.main(["status", "--limit", "3"]) == cli.EXIT_OK
    assert wiring.calls["status"] == [3]


def test_tasks_default_to_all_three(wiring):
    assert cli._parse_tasks(None) == ("draft_images", "receipts", "worker_runs")
    assert cli._parse_tasks(" receipts , draft_images ") == ("receipts", "draft_images")


def test_status_check_is_healthy_without_dead_or_failed(wiring):
    wiring.snapshot = {
        "dead": 0,
        "pending": 2,
        "latest": [{"task": "receipts", "status": "ok", "started_at": utcnow(), "error_class": None}],
    }
    assert cli.main(["status", "--check"]) == cli.EXIT_OK


def test_status_check_flags_dead_tombstones(wiring):
    """`dead` 墓碑 = 重试用完、文件还在。它不会自己恢复，必须让告警看见。"""
    wiring.snapshot = {"dead": 2, "pending": 0, "latest": []}
    assert cli.main(["status", "--check"]) == cli.EXIT_UNHEALTHY


def test_status_check_flags_failed_last_run(wiring):
    wiring.snapshot = {
        "dead": 0,
        "pending": 0,
        "latest": [
            {"task": "draft_images", "status": "failed", "started_at": utcnow(), "error_class": "OperationalError"}
        ],
    }
    assert cli.main(["status", "--check"]) == cli.EXIT_UNHEALTHY


def test_status_without_check_ignores_dead(wiring):
    """普通 `status` 是给人看的，不用退出码表达健康 —— 否则脚本会误判。"""
    wiring.snapshot = {"dead": 5, "pending": 0, "latest": []}
    assert cli.main(["status"]) == cli.EXIT_OK


# ---------------------------------------------------------------------------
# 常驻循环：间隔与失败退避（不碰数据库）
# ---------------------------------------------------------------------------


class _FakeStop:
    """只实现 `is_set` / `wait` 的停止信号，用来观察"等多久"。

    `wait()` 在达到指定次数之后才返回 `True`（=收到停止信号），因此可以观察
    多轮之间的间隔：返回 `True` 会让循环立刻收尾，这一点和真实实现一致。
    """

    def __init__(self, stop_after_waits: int = 1) -> None:
        self.waits: list[float] = []
        self._limit = stop_after_waits

    def is_set(self) -> bool:
        return len(self.waits) >= self._limit

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        return len(self.waits) >= self._limit


def _report(status: str) -> RunReport:
    return RunReport(
        run_id="c" * 32,
        started_at=utcnow(),
        outcomes=[TaskOutcome(task="receipts", status=status, counts={})],
    )


def _run_forever(monkeypatch, reports, stop, interval_s=300):
    from wearmind_worker import runner

    queue = list(reports)
    monkeypatch.setattr(runner, "execute_run", lambda **_kwargs: queue.pop(0))
    return runner.run_forever(
        settings=SimpleNamespace(worker_interval_s=interval_s, worker_file_backoff_max_s=3600),
        sessions=None,
        storage=None,
        stop=stop,
        interval_s=interval_s,
    )


def test_daemon_waits_the_interval_after_a_success(monkeypatch):
    stop = _FakeStop(stop_after_waits=1)

    assert _run_forever(monkeypatch, [_report("ok")], stop) == 0
    assert stop.waits == [300]


def test_daemon_backs_off_after_a_failure(monkeypatch):
    stop = _FakeStop(stop_after_waits=2)

    assert _run_forever(monkeypatch, [_report("failed"), _report("failed")], stop) == 0
    # 第一次失败 → 2×间隔；第二次失败 → 4×间隔（有界：封顶 worker_file_backoff_max_s）
    assert stop.waits == [600, 1200]


def test_daemon_resets_backoff_after_a_success(monkeypatch):
    stop = _FakeStop(stop_after_waits=3)

    assert _run_forever(monkeypatch, [_report("failed"), _report("ok"), _report("ok")], stop) == 0
    assert stop.waits == [600, 300, 300]
