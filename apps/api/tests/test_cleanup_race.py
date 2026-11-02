"""接口侧清理与 Worker 清理**并发**（Phase 13）。

两条路径都会删同一批过期草稿：上传时的顺手清理（`DraftImageRepository.purge_expired`
+ 删文件 + 清墓碑），以及 Worker 的批量清理。它们跑在不同连接上、各自独立提交，
所以"谁先看到什么"是不确定的。

真正要保的不变量只有两条：

1. **还在的行，它的文件必须还在**（"有行无文件"是数据损坏，孤儿只是浪费磁盘）。
2. 同一批数据被两边都处理时**不抛异常**：删除是幂等的，重复删不是错误。

因此这里的断言不看"谁删了多少"，只看这两条 —— 前者是安全边界，后者是可用性。
"""

from __future__ import annotations

import secrets
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import timedelta

import pytest
from app.core.user_context import UserContext, UserOrigin
from app.db.retention import utcnow
from app.models.cleanup_tombstone import CleanupTombstone
from app.models.draft_image import DraftImage
from app.models.user import User
from app.repositories.draft_image_repository import DraftImageRepository
from app.services.image_storage import LocalImageStorage
from sqlalchemy import Engine, create_engine, delete, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool
from wearmind_worker.cleanup import Budget, run_draft_images

DRAFTS = 12
_PREFIX = "p13-race-"


def _engine(database_url: str) -> Engine:
    return create_engine(database_url, poolclass=NullPool)


@pytest.fixture
def race_setup(database_url, tmp_path) -> Iterator[dict]:
    """真实提交的一个用户 + N 条过期草稿 + 一条未过期草稿。用完按用户删（CASCADE）。"""
    root = tmp_path / "uploads"
    root.mkdir()
    storage = LocalImageStorage(root)
    marker = f"{_PREFIX}{uuid.uuid4().hex[:10]}"

    admin = _engine(database_url)
    with Session(bind=admin) as session:
        user = User(display_name=marker)
        session.add(user)
        session.flush()
        user_id = user.id
        public_id = user.public_id

        keys: list[str] = []
        for _ in range(DRAFTS):
            key = f"{secrets.token_hex(16)}.jpg"
            (root / key).write_bytes(b"expired")
            session.add(
                DraftImage(
                    user_id=user_id,
                    storage_key=key,
                    content_type="image/jpeg",
                    byte_size=7,
                    width=1,
                    height=1,
                    expires_at=utcnow() - timedelta(hours=2),
                )
            )
            keys.append(key)

        live_key = f"{secrets.token_hex(16)}.jpg"
        (root / live_key).write_bytes(b"keep me")
        session.add(
            DraftImage(
                user_id=user_id,
                storage_key=live_key,
                content_type="image/jpeg",
                byte_size=7,
                width=1,
                height=1,
                expires_at=utcnow() + timedelta(hours=3),
            )
        )
        session.commit()

    payload = {
        "user_id": user_id,
        "public_id": public_id,
        "keys": keys,
        "live_key": live_key,
        "root": root,
        "storage": storage,
    }
    try:
        yield payload
    finally:
        with Session(bind=admin) as session:
            session.execute(delete(User).where(User.id == user_id))
            session.commit()
        for path in root.glob("*"):
            path.unlink()
        admin.dispose()


def _api_side(database_url: str, payload: dict, barrier: threading.Barrier, errors: list) -> None:
    engine = _engine(database_url)
    ctx = UserContext(
        user_id=payload["user_id"],
        public_id=payload["public_id"],
        origin=UserOrigin.development_identity,
    )
    try:
        barrier.wait(timeout=10)
        with Session(bind=engine, expire_on_commit=False) as session:
            repo = DraftImageRepository(session, ctx)
            keys = repo.purge_expired()
            deleted = [key for key in keys if payload["storage"].delete(key)]
            if deleted:
                repo.clear_cleanup_tombstones(deleted)
    except BaseException as exc:  # noqa: BLE001 - 线程里的异常要带回主线程断言
        errors.append(exc)
    finally:
        engine.dispose()


def _worker_side(database_url: str, payload: dict, barrier: threading.Barrier, errors: list) -> None:
    engine = _engine(database_url)

    def factory() -> Session:
        return Session(bind=engine, autoflush=False, expire_on_commit=False)

    settings = _worker_settings(payload)
    try:
        barrier.wait(timeout=10)
        run_draft_images(
            sessions=factory,
            storage=payload["storage"],
            settings=settings,
            # Budget 用的是 time.monotonic 的绝对时刻，不是墙上时间
            budget=Budget(deadline=time.monotonic() + 60, max_items=500),
        )
    except BaseException as exc:  # noqa: BLE001
        errors.append(exc)
    finally:
        engine.dispose()


def _worker_settings(payload: dict):
    from app.core.config import Settings

    return Settings(
        _env_file=None,
        database_url="postgresql+psycopg://worker:worker@127.0.0.1:5432/never_used",
        upload_dir=str(payload["root"]),
        worker_batch_size=5,
        worker_max_items_per_run=100,
        worker_file_max_attempts=3,
    )


def test_api_and_worker_can_clean_the_same_batch(database_url, race_setup):
    payload = race_setup
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    threads = [
        threading.Thread(target=_api_side, args=(database_url, payload, barrier, errors)),
        threading.Thread(target=_worker_side, args=(database_url, payload, barrier, errors)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
        assert not thread.is_alive()

    assert errors == [], f"并发清理不该抛异常：{errors!r}"

    # 不变量 1：还在的行，文件必须还在
    engine = _engine(database_url)
    try:
        with Session(bind=engine) as session:
            rows = list(
                session.execute(
                    select(DraftImage.storage_key, DraftImage.expires_at).where(
                        DraftImage.user_id == payload["user_id"]
                    )
                ).all()
            )
            tombstones = list(
                session.execute(
                    select(CleanupTombstone.storage_key).where(
                        CleanupTombstone.storage_key.in_([*payload["keys"], payload["live_key"]])
                    )
                ).scalars()
            )
    finally:
        engine.dispose()

    for key, expires_at in rows:
        assert (payload["root"] / key).exists(), "有行无文件 = 数据损坏"

    # 未过期的那条必须原样在
    assert payload["live_key"] in {key for key, _ in rows}
    assert (payload["root"] / payload["live_key"]).exists()

    # 不变量 2：两边都跑完，墓碑不该留着（文件都已不存在）
    assert tombstones == []

    # 过期行要么被删、要么仍在；"行在文件没了"上面已经逐行断言过
    assert all((payload["root"] / key).exists() for key, _ in rows)
