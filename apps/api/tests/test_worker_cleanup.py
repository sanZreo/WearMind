"""清理任务的行为测试（Phase 12）。

这些用例都跑在 `db_session` 那套"外层事务最后 rollback"的隔离里：数据不会落库，
但**事务内**的提交/回滚语义仍然真实（提交退化成 SAVEPOINT 释放）。文件用临时目录，
从不碰 `var/uploads`。

覆盖的是最容易自欺的几件事：

| 场景 | 必须是 |
|---|---|
| 提交结果未知 | 这一轮**一个文件都不删**，下一轮接着删 |
| 删文件失败 | 墓碑留着、`attempts+1`、`next_attempt_at` 前移，过一会儿重试 |
| 有效引用还在 | 文件留着，墓碑丢掉（宁可多留一个文件，也不删被引用的） |
| 键非法 | 立即 `dead`，不再浪费重试 |
| 未过期 / 正式图片 / 别人的未过期数据 | 一个都不动 |
| 重复执行 | 第二次零清理，且不报错 |
| dry-run | 有计数、**零写入**（连执行记录都不写） |
| 停止信号 | 做完手上这一条就收尾，状态 `stopped`，下一轮接着做 |
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest
from app.core.config import Settings
from app.db.retention import due_receipt_ids, expired_draft_ids, utcnow
from app.db.session import CommitOutcomeUnknown
from app.models.auth_session import Session as AuthSession
from app.models.cleanup_tombstone import CleanupTombstone
from app.models.data_lifecycle import AuthToken
from app.models.draft_image import DraftImage
from app.models.enums import CleanupKind, CleanupState
from app.models.item import Item
from app.models.item_image import ItemImage
from app.models.recommendation import RecommendationFeedback, RecommendationReceipt
from app.models.worker_run import WorkerRun
from app.services.export_storage import ExportStorage
from app.services.image_storage import LocalImageStorage
from sqlalchemy import select, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker
from wearmind_worker.cleanup import (
    Budget,
    _delete_file,
    run_draft_images,
    run_maintenance,
    run_receipts,
    run_worker_runs,
)
from wearmind_worker.db import AdvisoryLock, LockLost
from wearmind_worker.runner import execute_run
from wearmind_worker.runs import recent_runs

from tests.factories import make_user

#: 测试用的假 DSN：本文件里**从不**真正连它（Engine 由 `db_engine` 提供、
#: Worker 的 session factory 由下面的夹具注入）。Settings 只是要一个合法形状。
FAKE_DSN = "postgresql+psycopg://worker:worker@127.0.0.1:5432/never_used"


# ---------------------------------------------------------------------------
# 夹具：一个事务内的 Worker 环境
# ---------------------------------------------------------------------------


@dataclass
class Rig:
    connection: Connection
    factory: sessionmaker
    settings: Settings
    storage: LocalImageStorage
    export_storage: ExportStorage
    root: Path
    export_root: Path

    def session(self) -> Session:
        return self.factory()

    def keys(self) -> list[str]:
        """当前库里的墓碑键（按插入顺序）。"""
        with self.session() as session:
            return list(
                session.execute(
                    select(CleanupTombstone.storage_key).order_by(CleanupTombstone.id)
                ).scalars()
            )

    def tombstones(self) -> list[CleanupTombstone]:
        with self.session() as session:
            return list(
                session.execute(select(CleanupTombstone).order_by(CleanupTombstone.id)).scalars()
            )

    def count(self, model) -> int:
        with self.session() as session:
            return len(list(session.execute(select(model.id)).scalars()))

    def files(self) -> set[str]:
        return {path.name for path in self.root.iterdir()} if self.root.exists() else set()


@pytest.fixture
def rig(db_engine, tmp_path) -> Rig:
    connection = db_engine.connect()
    transaction = connection.begin()
    factory = sessionmaker(bind=connection, autoflush=False, expire_on_commit=False)
    root = tmp_path / "uploads"
    root.mkdir()
    export_root = tmp_path / "exports"
    export_root.mkdir()
    settings = Settings(
        _env_file=None,
        database_url=FAKE_DSN,
        upload_dir=str(root),
        worker_batch_size=2,
        worker_max_items_per_run=100,
        worker_run_deadline_s=30.0,
        worker_file_max_attempts=3,
        worker_file_backoff_base_s=30,
        worker_file_backoff_max_s=60,
        feedback_retention_days=90,
    )
    try:
        yield Rig(
            connection=connection,
            factory=factory,
            settings=settings,
            storage=LocalImageStorage(root),
            export_storage=ExportStorage(export_root),
            root=root,
            export_root=export_root,
        )
    finally:
        if transaction.is_active:
            transaction.rollback()
        connection.close()


def _budget(max_items: int = 100, *, stop: threading.Event | None = None) -> Budget:
    return Budget(deadline=time.monotonic() + 60.0, max_items=max_items, stop=stop)


def _file(rig: Rig, key: str, data: bytes = b"payload") -> Path:
    path = rig.root / key
    path.write_bytes(data)
    return path


def _draft(rig: Rig, user, *, delta: timedelta) -> tuple[DraftImage, str, Path]:
    key = f"{secrets.token_hex(16)}.jpg"
    _file(rig, key)
    with rig.session() as session:
        asset = DraftImage(
            user_id=user.id,
            storage_key=key,
            content_type="image/jpeg",
            byte_size=7,
            width=1,
            height=1,
            expires_at=utcnow() + delta,
        )
        session.add(asset)
        session.commit()
    return asset, key, rig.root / key


def _item_image(rig: Rig, user) -> tuple[ItemImage, str, Path]:
    key = f"{secrets.token_hex(16)}.png"
    _file(rig, key)
    with rig.session() as session:
        item = Item(user_id=user.id, name="正式衣物", category="top")
        session.add(item)
        session.flush()
        image = ItemImage(
            user_id=user.id,
            item_id=item.id,
            storage_key=key,
            content_type="image/png",
            byte_size=7,
            width=1,
            height=1,
        )
        session.add(image)
        session.commit()
        return image, key, rig.root / key


def _receipt(
    rig: Rig,
    user,
    *,
    created_days_ago: float = 0,
    expires_in_hours: float = -1,
    receipt_id: str | None = None,
) -> RecommendationReceipt:
    receipt_id = receipt_id or uuid.uuid4().hex
    with rig.session() as session:
        receipt = RecommendationReceipt(
            id=receipt_id,
            user_id=user.id,
            worn_on=utcnow().date(),
            occasion="work",
            variant=0,
            source="rules",
            rules_version="rules-2",
            candidates=[
                {
                    "candidate_id": 1,
                    "signature": "1-2",
                    "items": [{"item_id": 1, "name": "衬衫", "category": "top", "color": None}],
                }
            ],
            expires_at=utcnow() + timedelta(hours=expires_in_hours),
            created_at=utcnow() - timedelta(days=created_days_ago),
        )
        session.add(receipt)
        session.commit()
    return receipt


def _feedback(rig: Rig, receipt: RecommendationReceipt, user) -> None:
    with rig.session() as session:
        session.add(
            RecommendationFeedback(
                user_id=user.id,
                receipt_id=receipt.id,
                candidate_id=1,
                verdict="like",
                reason=None,
                signature="1-2",
                candidate_snapshot=[
                    {"item_id": 1, "name": "衬衫", "category": "top", "color": None}
                ],
                rules_version="rules-2",
                source="rules",
            )
        )
        session.commit()


def _all_runs(rig: Rig) -> list[WorkerRun]:
    with rig.session() as session:
        return list(session.execute(select(WorkerRun).order_by(WorkerRun.id)).scalars())


def _tombstone(rig: Rig, key: str, *, state: str = "pending", attempts: int = 0) -> None:
    with rig.session() as session:
        session.add(
            CleanupTombstone(
                kind="draft_image",
                storage_key=key,
                state=state,
                attempts=attempts,
                next_attempt_at=utcnow() - timedelta(seconds=1),
            )
        )
        session.commit()


def _worker_run(rig: Rig, *, days_ago: float, task: str = "receipts", status: str = "ok"):
    """插一条执行记录。`started_at` 是保留期判定的唯一依据。"""
    started = utcnow() - timedelta(days=days_ago)
    with rig.session() as session:
        row = WorkerRun(
            run_id=uuid.uuid4().hex,
            task=task,
            status=status,
            started_at=started,
            finished_at=started,
            duration_ms=1,
            counts={"synthetic": 0},
        )
        session.add(row)
        session.commit()
        return row


def _run_drafts(rig: Rig, *, max_items: int = 100, stop=None):
    return run_draft_images(
        sessions=rig.factory,
        storage=rig.storage,
        settings=rig.settings,
        budget=_budget(max_items, stop=stop),
    )


@pytest.fixture
def alice(rig):
    """用户必须建在**同一个连接**上：换一条连接就看不到未提交的行，外键会直接拒绝。"""
    with rig.session() as session:
        user = make_user(session, "worker-alice")
        session.commit()
        return user


@pytest.fixture
def bob(rig):
    with rig.session() as session:
        user = make_user(session, "worker-bob")
        session.commit()
        return user


# ---------------------------------------------------------------------------
# 任务一：过期草稿
# ---------------------------------------------------------------------------


def test_expired_draft_row_and_file_are_removed(rig, alice):
    _, _, path = _draft(rig, alice, delta=timedelta(hours=-1))

    outcome = _run_drafts(rig)

    assert outcome.status == "ok"
    assert outcome.counts["rows_deleted"] == 1
    assert outcome.counts["files_deleted"] == 1
    assert not path.exists()
    assert rig.count(DraftImage) == 0
    assert rig.keys() == [], "删完文件，墓碑也该清掉"


def test_unexpired_and_other_users_assets_survive(rig, alice, bob):
    _, fresh, fresh_path = _draft(rig, alice, delta=timedelta(hours=1))
    _, bob_fresh, bob_path = _draft(rig, bob, delta=timedelta(hours=1))
    _, _, bob_stale_path = _draft(rig, bob, delta=timedelta(hours=-2))

    _run_drafts(rig)

    assert fresh_path.exists() and bob_path.exists()
    assert not bob_stale_path.exists(), "过期的跨用户资产正是本任务该清的"
    with rig.session() as session:
        left = set(session.execute(select(DraftImage.storage_key)).scalars())
    assert left == {fresh, bob_fresh}


def test_official_item_image_is_never_touched(rig, alice):
    _, key, path = _item_image(rig, alice)
    # 故意塞一条指向正式图片的墓碑：直接检验"有效引用优先于清理"
    _tombstone(rig, key)

    outcome = _run_drafts(rig)

    assert path.exists()
    assert outcome.counts["files_skipped"] == 1
    assert outcome.counts["files_deleted"] == 0
    assert rig.keys() == [], "引用有效 → 丢掉这条墓碑，不再反复尝试"


def test_unknown_commit_deletes_no_files_this_round(rig, alice):
    """提交结果未知 → 这一轮不删文件；下一轮按已提交的墓碑接着删。"""
    _, key, path = _draft(rig, alice, delta=timedelta(hours=-1))

    ack_lost = sessionmaker(bind=rig.connection, class_=_AckLostSession, expire_on_commit=False)
    outcome = run_draft_images(
        sessions=ack_lost, storage=rig.storage, settings=rig.settings, budget=_budget()
    )

    assert outcome.status == "partial"
    assert outcome.error_class == CommitOutcomeUnknown.__name__
    assert path.exists(), "提交结果未知时删文件就是在赌哪一半成功了"
    assert rig.keys() == [key], "墓碑必须与删行同事务落库，否则文件再也没人知道该删"

    second = _run_drafts(rig)
    assert second.counts["files_deleted"] == 1
    assert not path.exists()
    assert rig.keys() == []


def test_file_delete_failure_is_retried_with_backoff(rig, alice, monkeypatch):
    _, _key, path = _draft(rig, alice, delta=timedelta(hours=-1))

    def _deny(self, missing_ok=False):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(Path, "unlink", _deny)
    outcome = _run_drafts(rig)

    assert outcome.counts["files_retry"] == 1
    assert path.exists()
    (tomb,) = rig.tombstones()
    assert tomb.state == CleanupState.pending.value
    assert tomb.attempts == 1
    assert tomb.last_error_class == "PermissionError"
    assert tomb.next_attempt_at > utcnow()

    # 退避期内的第二轮不会重试同一条
    second = _run_drafts(rig)
    assert second.counts["files_retry"] == 0
    assert len(rig.tombstones()) == 1

    # 退避到点 + 权限恢复 → 删掉
    monkeypatch.undo()
    with rig.session() as session:
        session.execute(
            CleanupTombstone.__table__.update().values(next_attempt_at=utcnow())
        )
        session.commit()
    third = _run_drafts(rig)
    assert third.counts["files_deleted"] == 1
    assert not path.exists()
    assert rig.keys() == []


def test_file_delete_gives_up_after_max_attempts(rig, alice, monkeypatch):
    _, _, path = _draft(rig, alice, delta=timedelta(hours=-1))

    def _deny(self, missing_ok=False):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(Path, "unlink", _deny)
    for _ in range(rig.settings.worker_file_max_attempts):
        _run_drafts(rig)
        with rig.session() as session:
            # 手动清掉退避，模拟"每次重试都已经到点"
            session.execute(CleanupTombstone.__table__.update().values(next_attempt_at=utcnow()))
            session.commit()

    (tomb,) = rig.tombstones()
    assert tomb.state == CleanupState.dead.value
    assert tomb.attempts == rig.settings.worker_file_max_attempts
    assert path.exists(), "重试用完就停手，不再无限重试"

    monkeypatch.undo()
    outcome = _run_drafts(rig)
    assert outcome.counts["files_deleted"] == 0
    assert path.exists()


def test_missing_file_is_success_not_failure(rig, alice):
    """文件已经不在了 → 删除是**幂等成功**：墓碑清掉，不算失败。"""
    _tombstone(rig, "f" * 32 + ".jpg")

    outcome = _run_drafts(rig)

    assert outcome.counts["files_deleted"] == 1
    assert outcome.counts["files_retry"] == 0
    assert rig.keys() == []


def test_invalid_key_is_dead_immediately(rig, alice):
    """键非法是**永久**错误：一次就 `dead`，不浪费 3 次重试。

    数据库 CHECK 已经让非法键进不了队列，所以这条分支是"数据库被绕过之后"的
    兜底（例如有人手工改库、或文件被替换成指向根目录外的符号链接）。
    仍然必须证明它会**停手**，而不是每轮重试同样一条。
    """
    import wearmind_worker.cleanup as cleanup_module

    _tombstone(rig, "e" * 32 + ".jpg")
    (tomb,) = rig.tombstones()

    result = cleanup_module._handle_tombstone(
        rig.factory,
        rig.storage,
        rig.settings,
        kind=CleanupKind.draft_image,
        tomb_id=tomb.id,
        key="../../etc/passwd",
        attempts=0,
        now=utcnow(),
    )

    assert result == "dead"
    (after,) = rig.tombstones()
    assert after.state == CleanupState.dead.value
    assert after.attempts == 1
    assert after.last_error_class == "InvalidStorageKey"


def test_path_traversal_key_never_reaches_the_filesystem(rig, tmp_path):
    """`path_for` 是唯一拼路径的地方：非法键直接拒绝，不碰任何文件。"""
    victim = tmp_path / "victim.txt"
    victim.write_text("must survive", encoding="utf-8")

    gone, error_class, permanent = _delete_file(rig.storage, "../../victim.txt")

    assert (gone, error_class, permanent) == (False, "InvalidStorageKey", True)
    assert victim.exists()


def test_tombstone_rejects_path_like_key_at_database_level(rig):
    """数据库 CHECK 是最后一道：队列里根本写不进路径。"""
    with pytest.raises(IntegrityError):
        _tombstone(rig, "../../etc/passwd")


def test_repeated_runs_are_idempotent(rig, alice):
    _draft(rig, alice, delta=timedelta(hours=-1))

    first = _run_drafts(rig)
    second = _run_drafts(rig)

    assert first.counts["rows_deleted"] == 1
    assert second.counts["rows_deleted"] == 0
    assert second.counts["files_deleted"] == 0
    assert second.status == "ok"


def test_batch_cap_leaves_the_rest_for_next_run(rig, alice):
    for _ in range(5):
        _draft(rig, alice, delta=timedelta(hours=-1))

    partial = _run_drafts(rig, max_items=2)

    assert partial.status == "partial"
    assert partial.counts["rows_deleted"] == 2
    assert len(rig.tombstones()) == 2, "删了行、没删文件 → 墓碑就是下一轮的线索"

    rest = _run_drafts(rig)
    assert rest.counts["rows_deleted"] == 3
    assert rest.counts["files_deleted"] == 5
    assert rest.status == "ok"
    assert rig.count(DraftImage) == 0
    assert rig.keys() == []


def test_stop_signal_finishes_current_item_then_stops(rig, alice, monkeypatch):
    _draft(rig, alice, delta=timedelta(hours=-1))
    _draft(rig, alice, delta=timedelta(hours=-1))
    stop = threading.Event()

    import wearmind_worker.cleanup as cleanup_module

    real_handler = cleanup_module._handle_tombstone
    calls = {"n": 0}

    def _stop_after_first(*args, **kwargs):
        result = real_handler(*args, **kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            stop.set()
        return result

    monkeypatch.setattr(cleanup_module, "_handle_tombstone", _stop_after_first)

    outcome = _run_drafts(rig, stop=stop)

    assert outcome.status == "stopped"
    assert outcome.counts["files_deleted"] == 1
    assert len(rig.tombstones()) == 1, "停止不是丢线索：没做完的那条必须留着"
    assert len(rig.files()) == 1

    monkeypatch.undo()
    rest = _run_drafts(rig)
    assert rest.counts["files_deleted"] == 1
    assert rig.keys() == []
    assert rig.files() == set()


def test_stop_before_start_does_nothing(rig, alice):
    _, _, path = _draft(rig, alice, delta=timedelta(hours=-1))
    stop = threading.Event()
    stop.set()

    outcome = _run_drafts(rig, stop=stop)

    assert outcome.status == "stopped"
    assert outcome.counts["rows_deleted"] == 0
    assert path.exists()
    assert rig.count(DraftImage) == 1


def test_dry_run_changes_nothing(rig, alice):
    baseline = rig.count(WorkerRun)
    _, key, path = _draft(rig, alice, delta=timedelta(hours=-1))
    _receipt(rig, alice, expires_in_hours=-1)

    report = execute_run(
        settings=rig.settings,
        sessions=rig.factory,
        storage=rig.storage,
        export_storage=rig.export_storage,
        dry_run=True,
    )

    by_task = {outcome.task: outcome for outcome in report.outcomes}
    assert by_task["draft_images"].counts["rows_expired"] == 1
    assert by_task["receipts"].counts["receipts_due"] == 1
    assert path.exists()
    assert rig.count(DraftImage) == 1
    assert rig.keys() == []
    assert rig.count(RecommendationReceipt) == 1
    assert rig.count(WorkerRun) == baseline, "dry-run 连执行记录都不写"
    assert rig.files() == {key}, "文件一个都不能少"


def test_run_records_are_written_without_sensitive_details(rig, alice, caplog):
    _, key, _ = _draft(rig, alice, delta=timedelta(hours=-1))

    with caplog.at_level(logging.INFO, logger="wearmind.worker"):
        execute_run(
            settings=rig.settings,
            sessions=rig.factory,
            storage=rig.storage,
            export_storage=rig.export_storage,
        )

    # 每任务一行；limit 必须 >= 任务数，否则最早那条会被截掉（本题就踩过）
    rows = recent_runs(rig.factory, limit=10)
    assert {row["task"] for row in rows} == {
        "account_deletions",
        "exports",
        "draft_images",
        "receipts",
        "maintenance",
        "worker_runs",
    }
    assert all(row["counts"] for row in rows)

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert key not in logged, "日志不写文件名"
    assert str(rig.root) not in logged, "日志不写完整路径"
    assert alice.display_name not in logged, "日志不写用户名"


# ---------------------------------------------------------------------------
# 接口侧的删除路径：同一套墓碑
# ---------------------------------------------------------------------------


def test_api_side_purge_writes_tombstone_in_same_transaction(rig, alice):
    """删行与写墓碑在同一事务 —— 这条不成立，"提交后崩溃"就会永久丢线索。"""
    from app.core.user_context import UserContext, UserOrigin
    from app.repositories.draft_image_repository import DraftImageRepository

    _, key, path = _draft(rig, alice, delta=timedelta(hours=-1))
    ctx = UserContext(
        user_id=alice.id,
        public_id=alice.public_id,
        origin=UserOrigin.development_identity,
    )

    with rig.session() as session:
        repo = DraftImageRepository(session, ctx)
        assert repo.purge_expired() == [key]
        assert rig.keys() == [key], "行删了、墓碑没写 → 文件再也没人知道该删"
        assert repo.clear_cleanup_tombstones([key]) == 1

    assert rig.keys() == []
    assert path.exists(), "仓储不碰文件：文件由调用方在提交成功后删"


def test_draft_service_deletes_file_then_clears_tombstone(rig, alice):
    """上传时的顺手清理：文件删掉、墓碑清掉、新资产照常落库。"""
    from types import SimpleNamespace

    from app.core.user_context import UserContext, UserOrigin
    from app.repositories.draft_image_repository import DraftImageRepository
    from app.services.draft_service import DraftService

    _, _old_key, old_path = _draft(rig, alice, delta=timedelta(hours=-1))
    ctx = UserContext(
        user_id=alice.id,
        public_id=alice.public_id,
        origin=UserOrigin.development_identity,
    )
    normalized = SimpleNamespace(
        data=b"new-image",
        extension=".jpg",
        content_type="image/jpeg",
        byte_size=9,
        width=1,
        height=1,
    )

    with rig.session() as session:
        service = DraftService(
            drafts=DraftImageRepository(session, ctx),
            storage=rig.storage,
            llm=None,
            settings=rig.settings,
        )
        asset = service.store_asset(normalized)

    assert not old_path.exists()
    assert rig.keys() == [], "文件删掉之后，墓碑必须跟着清掉"
    assert asset.storage_key in rig.files()
    assert rig.count(DraftImage) == 1


# ---------------------------------------------------------------------------
# 任务二：过期凭据与到期反馈
# ---------------------------------------------------------------------------


def test_expired_receipt_without_feedback_is_removed(rig, alice):
    _receipt(rig, alice, expires_in_hours=-1)
    kept = _receipt(rig, alice, expires_in_hours=1)

    outcome = run_receipts(sessions=rig.factory, settings=rig.settings, budget=_budget())

    assert outcome.counts["receipts_deleted"] == 1
    with rig.session() as session:
        left = set(session.execute(select(RecommendationReceipt.id)).scalars())
    assert left == {kept.id}


def test_expired_receipt_with_feedback_is_kept(rig, alice):
    expired = _receipt(rig, alice, expires_in_hours=-1)
    _feedback(rig, expired, alice)

    outcome = run_receipts(sessions=rig.factory, settings=rig.settings, budget=_budget())

    assert outcome.counts["receipts_deleted"] == 0
    assert rig.count(RecommendationReceipt) == 1
    assert rig.count(RecommendationFeedback) == 1


def test_retention_wins_over_feedback(rig, alice):
    stale = _receipt(rig, alice, created_days_ago=91, expires_in_hours=-1)
    _feedback(rig, stale, alice)

    outcome = run_receipts(sessions=rig.factory, settings=rig.settings, budget=_budget())

    assert outcome.counts["receipts_deleted"] == 1
    assert outcome.counts["feedback_deleted"] == 1
    assert rig.count(RecommendationReceipt) == 0
    assert rig.count(RecommendationFeedback) == 0


def test_retention_boundary_is_exclusive(rig, alice):
    """`created_at < now - retention` 是**严格小于**：卡在边界那一刻不删。"""
    past = utcnow() - timedelta(days=90)
    with rig.session() as session:
        session.add(
            RecommendationReceipt(
                id="b" * 32,
                user_id=alice.id,
                worn_on=past.date(),
                occasion="work",
                variant=0,
                source="rules",
                rules_version="rules-2",
                candidates=[
                    {
                        "candidate_id": 1,
                        "signature": "1",
                        "items": [{"item_id": 1, "name": "x", "category": "top", "color": None}],
                    }
                ],
                # 故意让凭据"还没过期"：这样被选中的唯一原因只能是"超过保留期"，
                # 两条判定不会互相掩护
                expires_at=past + timedelta(days=200),
                created_at=past,
            )
        )
        session.commit()

    exact = due_receipt_ids(now=past + timedelta(days=90), retention_days=90, limit=10)
    with rig.session() as session:
        assert list(session.execute(exact).scalars()) == []

    later = due_receipt_ids(now=past + timedelta(days=90, seconds=1), retention_days=90, limit=10)
    with rig.session() as session:
        assert list(session.execute(later).scalars()) == ["b" * 32]


def test_draft_expiry_boundary_is_inclusive(rig, alice):
    moment = utcnow()
    with rig.session() as session:
        session.add(
            DraftImage(
                user_id=alice.id,
                storage_key="c" * 32 + ".jpg",
                content_type="image/jpeg",
                byte_size=1,
                width=1,
                height=1,
                expires_at=moment,
            )
        )
        session.commit()

    at_moment = expired_draft_ids(now=moment, limit=10)
    with rig.session() as session:
        assert len(list(session.execute(at_moment).scalars())) == 1
    before = expired_draft_ids(now=moment - timedelta(seconds=1), limit=10)
    with rig.session() as session:
        assert list(session.execute(before).scalars()) == []


def test_user_scoped_queries_only_see_own_rows(rig, alice, bob):
    _receipt(rig, alice, expires_in_hours=-1)
    _receipt(rig, bob, expires_in_hours=-1)

    mine = due_receipt_ids(now=utcnow(), retention_days=90, limit=10, user_id=alice.id)
    with rig.session() as session:
        assert len(list(session.execute(mine).scalars())) == 1

    drafts = expired_draft_ids(now=utcnow(), user_id=bob.id)
    with rig.session() as session:
        assert list(session.execute(drafts).scalars()) == []


def test_receipts_commit_outcome_unknown_stops_cleanly(rig, alice):
    _receipt(rig, alice, expires_in_hours=-1)

    ack_lost = sessionmaker(bind=rig.connection, class_=_AckLostSession, expire_on_commit=False)
    outcome = run_receipts(sessions=ack_lost, settings=rig.settings, budget=_budget())

    assert outcome.status == "partial"
    assert outcome.error_class == CommitOutcomeUnknown.__name__

    # 重放：真实提交已生效（模拟里可见），这一次什么都不该删，也不该报错
    second = run_receipts(sessions=rig.factory, settings=rig.settings, budget=_budget())
    assert second.counts["receipts_deleted"] == 0
    assert second.status == "ok"


# ---------------------------------------------------------------------------
# 并发：跨进程互斥
# ---------------------------------------------------------------------------


def test_advisory_lock_blocks_a_second_worker(db_engine):
    with AdvisoryLock(db_engine) as first:
        assert first is True
        with AdvisoryLock(db_engine) as second:
            assert second is False, "第二个 Worker 必须拿不到锁"
    with AdvisoryLock(db_engine) as again:
        assert again is True, "释放之后必须能再次拿到"


# ---------------------------------------------------------------------------
# 单轮额度：批量不得越过剩余额度（Phase 13 修正）
# ---------------------------------------------------------------------------


def test_batch_never_exceeds_remaining_quota(rig, alice):
    """上限**小于**批量：批量 100、上限 3 → 只处理 3 条。

    只按批量取会一次拿走 100 条 —— 配置里的"单轮上限"形同虚设，而它正是
    "这轮可以安全叫停"的前提。
    """
    for _ in range(6):
        _draft(rig, alice, delta=timedelta(hours=-1))

    outcome = _run_drafts(rig, max_items=3)

    assert outcome.counts["rows_deleted"] == 3
    assert outcome.status == "partial"
    assert len(rig.tombstones()) == 3, "额度用完了，文件留到下一轮"
    assert rig.count(DraftImage) == 3


def test_quota_that_is_not_a_multiple_of_batch(rig, alice):
    """上限**非批量整数倍**：批量 2、上限 5 → 2+2+1，正好 5，不多不少。"""
    for _ in range(9):
        _draft(rig, alice, delta=timedelta(hours=-1))

    outcome = _run_drafts(rig, max_items=5)

    assert outcome.counts["rows_deleted"] == 5
    assert rig.count(DraftImage) == 4

    rest = _run_drafts(rig)
    assert rest.counts["rows_deleted"] == 4


def test_quota_smaller_than_the_batch_is_a_valid_config(rig, alice):
    """`MAX_ITEMS < BATCH_SIZE` 是**合法配置**（想每轮只做一点时用它）。

    上一版在配置校验里直接拒绝这种组合，而 `batch_limit()` 之后它完全有效 ——
    这条用例同时守住"配置能被接受"和"真的只做 3 条"两件事。
    """
    for _ in range(5):
        _draft(rig, alice, delta=timedelta(hours=-1))

    settings = Settings(
        _env_file=None,
        database_url=FAKE_DSN,
        upload_dir=str(rig.root),
        worker_batch_size=100,
        worker_max_items_per_run=3,
    )
    outcome = run_draft_images(
        sessions=rig.factory,
        storage=rig.storage,
        settings=settings,
        budget=Budget.start(settings, None),
    )

    assert outcome.counts["rows_deleted"] == 3
    assert rig.count(DraftImage) == 2


def test_file_phase_respects_remaining_quota(rig, alice):
    """文件阶段同样受额度约束：5 条待删、上限 3 → 只删 3 个文件。"""
    keys = []
    for _ in range(5):
        key = f"{secrets.token_hex(16)}.jpg"
        _file(rig, key)
        _tombstone(rig, key)
        keys.append(key)

    outcome = _run_drafts(rig, max_items=3)

    assert outcome.counts["files_deleted"] == 3
    assert outcome.status == "partial"
    assert len(rig.tombstones()) == 2
    assert len(rig.files()) == 2


def test_receipts_respect_the_same_quota(rig, alice):
    for _ in range(5):
        _receipt(rig, alice, expires_in_hours=-1)

    outcome = run_receipts(sessions=rig.factory, settings=rig.settings, budget=_budget(2))

    assert outcome.counts["receipts_deleted"] == 2
    assert outcome.status == "partial"
    assert rig.count(RecommendationReceipt) == 3


# ---------------------------------------------------------------------------
# 咨询锁：必须由同一条物理连接持有；连接丢了就不许再假定互斥
# ---------------------------------------------------------------------------


def test_lock_reports_the_backend_pid_holding_it(db_engine):
    lock = AdvisoryLock(db_engine)
    try:
        assert lock.acquire() is True
        assert isinstance(lock.backend_pid, int)
        lock.check()  # 仍活着：不抛
    finally:
        lock.release()
    assert lock.backend_pid is None


def test_lock_check_detects_a_lost_connection(db_engine):
    """从**另一条连接**杀掉持锁后端（真实场景：网络断、服务端重启、DBA 清理）。"""
    lock = AdvisoryLock(db_engine)
    try:
        assert lock.acquire() is True
        pid = lock.backend_pid

        with db_engine.connect() as killer:
            killed = killer.execute(
                text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}
            ).scalar()
            killer.commit()
        assert killed is True

        with pytest.raises(LockLost):
            lock.check()
    finally:
        lock.release()  # 连接已死：只记 warning，不抛


def test_run_aborts_when_the_lock_is_lost(rig, alice):
    """锁一丢就收尾：不再删文件、不再取下一批。"""
    _draft(rig, alice, delta=timedelta(hours=-1))
    calls = {"n": 0}

    def guard() -> None:
        calls["n"] += 1
        if calls["n"] > 1:
            raise LockLost("advisory lock connection lost")

    outcome = run_draft_images(
        sessions=rig.factory,
        storage=rig.storage,
        settings=rig.settings,
        budget=_budget(),
        guard=guard,
    )

    assert outcome.status == "failed"
    assert outcome.error_class == LockLost.__name__
    assert outcome.counts["rows_deleted"] == 1
    assert outcome.counts["files_deleted"] == 0, "锁没了就不再删文件"
    assert len(rig.tombstones()) == 1, "线索必须留着，下一轮接着删"


def test_check_after_release_is_not_silently_ok(db_engine):
    lock = AdvisoryLock(db_engine)
    lock.acquire()
    lock.release()
    with pytest.raises(LockLost):
        lock.check()


# ---------------------------------------------------------------------------
# 任务三：执行记录保留策略（Phase 14）
# ---------------------------------------------------------------------------


def test_runs_task_deletes_only_rows_past_the_retention(rig, alice):
    """只删过期的**观测**记录；业务数据一行都不动。"""
    old = _worker_run(rig, days_ago=40)
    recent = _worker_run(rig, days_ago=1)
    asset, _key, path = _draft(rig, alice, delta=timedelta(minutes=-30))  # 未过期草稿
    receipt = _receipt(rig, alice, expires_in_hours=24)

    outcome = run_worker_runs(
        sessions=rig.factory, settings=rig.settings, budget=_budget()
    )

    assert outcome.counts["runs_deleted"] == 1
    assert outcome.status == "ok"
    remaining = {row.id for row in _all_runs(rig)}
    assert old.id not in remaining
    assert recent.id in remaining
    # 业务数据必须原样：保留策略只作用于 worker_runs
    assert rig.count(DraftImage) == 1
    assert rig.count(RecommendationReceipt) == 1
    assert path.exists()
    assert asset.id and receipt.id


def test_runs_task_honours_the_configured_retention(rig, alice):
    """保留期来自配置，不是代码常量：7 天时 10 天前的删、3 天前的留。"""
    ten_days = _worker_run(rig, days_ago=10)
    three_days = _worker_run(rig, days_ago=3)
    settings = rig.settings.model_copy(update={"worker_run_retention_days": 7})

    run_worker_runs(sessions=rig.factory, settings=settings, budget=_budget())

    remaining = {row.id for row in _all_runs(rig)}
    assert ten_days.id not in remaining
    assert three_days.id in remaining


def test_runs_task_respects_the_round_quota(rig, alice):
    baseline = rig.count(WorkerRun)
    for _ in range(5):
        _worker_run(rig, days_ago=60)

    outcome = run_worker_runs(
        sessions=rig.factory, settings=rig.settings, budget=_budget(2)
    )

    assert outcome.counts["runs_deleted"] == 2
    assert outcome.status == "partial"
    assert rig.count(WorkerRun) == baseline + 3


def test_runs_task_dry_run_counts_without_writing(rig, alice):
    baseline = rig.count(WorkerRun)
    _worker_run(rig, days_ago=60)
    _worker_run(rig, days_ago=61)

    outcome = run_worker_runs(
        sessions=rig.factory, settings=rig.settings, budget=_budget(), dry_run=True
    )

    assert outcome.counts["runs_due"] == 2
    assert rig.count(WorkerRun) == baseline + 2, "dry-run 不能删任何东西"


# ---------------------------------------------------------------------------
# 会话与一次性令牌的清理（Phase 20）
# ---------------------------------------------------------------------------


def _session_row(
    rig: Rig, user, *, absolute_days_ago: float, revoked: bool = False
) -> int:
    """插一条会话；`absolute_days_ago` 为正是"已经到期多少天"。"""
    now = utcnow()
    absolute = now + timedelta(days=-absolute_days_ago)
    with rig.session() as session:
        row = AuthSession(
            user_id=user.id,
            token_hash=secrets.token_bytes(32),
            issued_at=now - timedelta(days=60),
            last_seen_at=now,
            absolute_expires_at=absolute,
            revoked_at=now if revoked else None,
            revoked_reason="logout" if revoked else None,
        )
        session.add(row)
        session.commit()
        return row.id


def _auth_token(rig: Rig, user, *, expires_days_ago: float) -> int:
    """插一条一次性令牌；`expires_days_ago` 为正是"已经过期多少天"。"""
    with rig.session() as session:
        row = AuthToken(
            user_id=user.id,
            purpose="password_reset",
            token_hash=secrets.token_bytes(32),
            expires_at=utcnow() + timedelta(days=-expires_days_ago),
        )
        session.add(row)
        session.commit()
        return row.id


def test_maintenance_deletes_only_rows_past_retention(rig, alice, bob):
    """过期 30 天的删；未到期、已撤销但未到绝对期的一律留。

    "已撤销"看起来没用了，但 `revoked_reason` 是排障主线 —— 与
    `purge_expired` 的取舍一致：清理是为了控表大小，不是抹证据。
    """
    old_session = _session_row(rig, alice, absolute_days_ago=30)
    revoked_recent = _session_row(rig, alice, absolute_days_ago=-10, revoked=True)
    live = _session_row(rig, alice, absolute_days_ago=-5)
    old_token = _auth_token(rig, alice, expires_days_ago=30)
    fresh_token = _auth_token(rig, bob, expires_days_ago=-1)

    outcome = run_maintenance(
        sessions=rig.factory, settings=rig.settings, budget=_budget()
    )

    assert outcome.counts == {"sessions_deleted": 1, "tokens_deleted": 1}
    assert outcome.status == "ok"
    with rig.session() as session:
        remaining_sessions = set(session.execute(select(AuthSession.id)).scalars().all())
        remaining_tokens = set(session.execute(select(AuthToken.id)).scalars().all())
    assert old_session not in remaining_sessions
    assert {revoked_recent, live} <= remaining_sessions
    assert remaining_tokens == {fresh_token}, "未到期的令牌不能删"
    assert old_token not in remaining_tokens


def test_maintenance_dry_run_counts_without_deleting(rig, alice):
    _session_row(rig, alice, absolute_days_ago=30)
    _session_row(rig, alice, absolute_days_ago=31)
    _auth_token(rig, alice, expires_days_ago=30)

    outcome = run_maintenance(
        sessions=rig.factory, settings=rig.settings, budget=_budget(), dry_run=True
    )

    assert outcome.counts["sessions_due"] == 2
    assert outcome.counts["tokens_due"] == 1
    assert outcome.counts["sessions_deleted"] == 0
    with rig.session() as session:
        assert len(list(session.execute(select(AuthSession.id)).scalars())) == 2
        assert len(list(session.execute(select(AuthToken.id)).scalars())) == 1


def test_maintenance_respects_budget_and_reports_partial(rig, alice):
    """上限 2 条时只删 2 条，剩下的下一轮继续 —— 不能一次扫成大事务。"""
    for _ in range(3):
        _session_row(rig, alice, absolute_days_ago=30)

    outcome = run_maintenance(
        sessions=rig.factory, settings=rig.settings, budget=_budget(2)
    )

    assert outcome.counts["sessions_deleted"] == 2
    assert outcome.status == "partial"
    with rig.session() as session:
        assert len(list(session.execute(select(AuthSession.id)).scalars())) == 1


# ---------------------------------------------------------------------------
# 辅助：模拟"COMMIT 已生效、应答丢失"
# ---------------------------------------------------------------------------


class _AckLostSession(Session):
    """真正的提交**之后**再抛错 —— 唯一能证明"提交结果未知"的方式。

    只抛错（不提交）会被当成"确定失败"，测不出"文件必须留着"这条语义。
    """

    def commit(self) -> None:
        super().commit()
        raise OperationalError("COMMIT", {}, Exception("ack lost"))
