"""并发覆盖的测试（Phase 11）。

## 为什么不能复用 `db_session`

`db_session` 把所有用例绑在一个外层事务上，结束时统一 rollback。并发要的是**多个
真实事务**同时命中同一行 —— 所以每个线程各拿一条独立连接、各自 `commit()`。

## 为什么建探测 schema

`pg_temp` 只存在于创建它的那条连接上，第二条连接根本看不见。因此这里建一个真表：
`wm_p11_probe.recommendation_feedback (LIKE public.recommendation_feedback INCLUDING ALL)`。

`INCLUDING ALL` 会复制唯一约束 —— 这正是被测的东西：`(user_id, receipt_id,
candidate_id)` 上的 `ON CONFLICT` 是否真的把并发收敛成一行。它**不**复制外键，
因此不必为了写一条反馈去造真实的 users / receipts 行。

## 断言什么

- 四个线程同时提交、态度两两不同 → **不报错**，且库里只有 **一行**；
- 最终态度是其中之一（不是四行、也不是"最后写的那行"以外的脏数据）。

"不报错"这一条尤其重要：`先 SELECT 再 INSERT/UPDATE` 的实现在这里必然有一方拿到
`IntegrityError`，而它其实什么都没做错。
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from app.core.user_context import UserContext
from app.repositories.feedback_repository import FeedbackRepository
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

PROBE_SCHEMA = "wm_p11_probe"
THREADS = 4
RECEIPT_ID = "a" * 32


@pytest.fixture
def probe(db_engine: Engine) -> Iterator[str]:
    """建探测 schema → 跑用例 → 关连接 → 删 schema。"""
    with db_engine.connect() as conn:
        # 真实表所在 schema 由连接的 search_path 决定：本地开发库通常是 public，
        # CI 用独立 schema（wm_ci）。写死 public 在 CI 会找不到表。
        schema = conn.execute(text("SELECT current_schema()")).scalar_one()
        conn.execute(text(f"DROP SCHEMA IF EXISTS {PROBE_SCHEMA} CASCADE"))
        conn.execute(text(f"CREATE SCHEMA {PROBE_SCHEMA}"))
        conn.execute(
            text(
                f"CREATE TABLE {PROBE_SCHEMA}.recommendation_feedback"
                f" (LIKE {schema}.recommendation_feedback INCLUDING ALL)"
            )
        )
        conn.commit()
    try:
        yield PROBE_SCHEMA
    finally:
        with db_engine.connect() as conn:
            conn.execute(text(f"DROP SCHEMA IF EXISTS {PROBE_SCHEMA} CASCADE"))
            conn.commit()


def _context() -> UserContext:
    return UserContext(user_id=1, public_id=uuid.uuid4())


def _upsert_once(db_engine: Engine, schema: str, verdict: str, barrier: threading.Barrier) -> None:
    conn = db_engine.connect()
    session = Session(bind=conn, expire_on_commit=False, join_transaction_mode="control_fully")
    try:
        conn.execute(text(f"SET search_path TO {schema}, public"))
        conn.commit()
        repo = FeedbackRepository(session, _context())
        barrier.wait(timeout=10)
        repo.upsert(
            receipt_id=RECEIPT_ID,
            candidate_id=1,
            verdict=verdict,
            reason=None,
            signature="1-2-3",
            snapshot=[{"item_id": 1, "name": "白衬衫", "category": "top", "color": "白色"}],
            rules_version="rules-2",
            source="rules",
        )
    finally:
        session.close()
        conn.close()


def test_concurrent_submissions_converge_to_one_row(db_engine: Engine, probe: str):
    barrier = threading.Barrier(THREADS)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        verdict = "like" if index % 2 == 0 else "dislike"
        try:
            _upsert_once(db_engine, probe, verdict, barrier)
        except BaseException as exc:  # noqa: BLE001 - 任何异常都是失败信号
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == [], f"并发写入抛异常：{errors!r}"

    with db_engine.connect() as conn:
        conn.execute(text(f"SET search_path TO {probe}, public"))
        rows: list[Any] = conn.execute(
            text("SELECT verdict FROM recommendation_feedback WHERE user_id = 1")
        ).all()
        conn.commit()

    assert len(rows) == 1
    assert rows[0][0] in {"like", "dislike"}
