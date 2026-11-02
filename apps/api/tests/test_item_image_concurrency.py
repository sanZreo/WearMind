"""图片变更的并发一致性（Phase 4 修正第二项）。

同一件衣物上的三种写操作 —— 上传替换、删图、删衣物 —— 都在**同一事务内**
先 `SELECT ... FOR UPDATE` 锁定父 `items` 行，再读旧图、写新行。本组用例证明
三件事：

1. 锁真的存在（持锁期间另一个事务**必须等**，不是"看起来加了锁"）；
2. 并发的**首次上传**不会撞 `UNIQUE (item_id)`（没有锁时这是必然的竞态）；
3. 替换与删除交错时，**不会出现"文件被删了、数据库还引用着它"**。

并发测试必须用真实事务：`db_session` 那条外层事务里 `now()` 恒定、`commit()`
退化成 SAVEPOINT，两个线程根本不会互相等待。这里每个线程一条独立连接
（`Session(bind=db_engine)`，engine 是 `NullPool`）。

数据用 `p4-cc-` 前缀的临时用户，结束按 id 删除（CASCADE 连带衣物与图片行）。
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Iterator

import pytest
from app.core.user_context import UserContext, UserOrigin
from app.models import Item, User
from app.repositories.item_repository import ItemRepository
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

_PREFIX = "p4-cc-"


# ---------------------------------------------------------------------------
# 夹具与工具
# ---------------------------------------------------------------------------


@pytest.fixture
def concurrent_item(db_engine) -> Iterator[tuple[int, uuid.UUID, int]]:
    with Session(bind=db_engine, expire_on_commit=False) as session:
        user = User(display_name=f"{_PREFIX}{uuid.uuid4().hex[:10]}")
        session.add(user)
        session.flush()
        item = Item(user_id=user.id, name="并发测试衣物", category="top")
        session.add(item)
        session.commit()
        payload = (user.id, user.public_id, item.id)

    try:
        yield payload
    finally:
        with db_engine.begin() as connection:
            connection.execute(delete(User).where(User.id == payload[0]))


def _repo(db_engine, payload) -> tuple[Session, ItemRepository]:
    user_id, public_id, _item_id = payload
    session = Session(bind=db_engine, expire_on_commit=False)
    ctx = UserContext(user_id=user_id, public_id=public_id, origin=UserOrigin.development_identity)
    return session, ItemRepository(session, ctx)


def _race(*workers: Callable[[], object]) -> tuple[list[object], list[BaseException], float]:
    """让所有 worker 同时起跑，返回 (结果, 异常, 最慢耗时)。"""
    barrier = threading.Barrier(len(workers) + 1)
    results: list[object] = [None] * len(workers)
    errors: list[BaseException] = []
    durations: list[float] = [0.0] * len(workers)

    def run(index: int, worker: Callable[[], object]) -> None:
        barrier.wait(timeout=20)
        started = time.monotonic()
        try:
            results[index] = worker()
        except BaseException as exc:  # noqa: BLE001 - 用例要收集全部异常再统一断言
            errors.append(exc)
        finally:
            durations[index] = time.monotonic() - started

    threads = [
        threading.Thread(target=run, args=(index, worker), daemon=True)
        for index, worker in enumerate(workers)
    ]
    for thread in threads:
        thread.start()

    barrier.wait(timeout=20)
    for thread in threads:
        thread.join(timeout=60)

    stuck = [thread for thread in threads if thread.is_alive()]
    assert not stuck, f"{len(stuck)} 个线程 60 秒内没有结束（锁等待卡死）"
    return results, errors, max(durations)


def _image_rows(db_engine, item_id: int) -> list[str]:
    with db_engine.connect() as connection:
        return list(
            connection.execute(
                text("SELECT storage_key FROM item_images WHERE item_id = :i"), {"i": item_id}
            ).scalars()
        )


def _seed_image(db_engine, payload, key: str) -> None:
    session, repo = _repo(db_engine, payload)
    try:
        repo.replace_image(
            payload[2], storage_key=key, content_type="image/png", byte_size=10, width=1, height=1
        )
    finally:
        session.close()


# ---------------------------------------------------------------------------
# 1. 锁真的存在
# ---------------------------------------------------------------------------


def test_lock_item_blocks_while_another_transaction_holds_the_row(
    db_engine, concurrent_item
) -> None:
    """持锁期间另一个事务必须**等** —— 这条是 `FOR UPDATE` 写对了的直接证据。

    只断言"替换能跑通"是测不出锁的：插入子行时，外键本身就会对父行取
    `FOR KEY SHARE`，同样会等待 —— 那种等待即使一行 `FOR UPDATE` 都没写也存在。
    所以这里直接对 `lock_item` 计时：没有 `FOR UPDATE` 时它立刻返回，
    有锁时必须等到持锁方回滚。放行安排在 0.5s，阈值取 0.4s。
    """
    holder = Session(bind=db_engine)
    holder.execute(select(Item).where(Item.id == concurrent_item[2]).with_for_update()).scalar_one()

    def release_later() -> None:
        time.sleep(0.5)
        holder.rollback()

    releaser = threading.Thread(target=release_later, daemon=True)
    releaser.start()

    def lock() -> object:
        session, repo = _repo(db_engine, concurrent_item)
        try:
            return repo.lock_item(concurrent_item[2])
        finally:
            session.close()

    results, errors, slowest = _race(lock)
    releaser.join(timeout=10)
    holder.close()

    assert errors == []
    assert results[0] is not None
    assert slowest >= 0.4, f"没有等待父行锁（耗时 {slowest:.3f}s），FOR UPDATE 可能没生效"


def test_every_image_write_path_takes_the_parent_lock(db_engine, concurrent_item) -> None:
    """替换、删图、删衣物三条写路径都必须先锁父行。

    时间断言只能证明"锁这个东西会阻塞"，证明不了三条路径都用了它 —— 少用一条的
    后果是那条路径与其它两条之间**没有共同的可等待点**（唯一的等待来自外键的
    `KEY SHARE`，而它只在插入时存在，删图与替换之间完全没有）。因此这里用
    记录器把调用点钉住。
    """
    from app.repositories.item_repository import ItemRepository as Repo

    seen: list[int] = []
    original = Repo.lock_item

    def spy(self, item_id: int):
        seen.append(item_id)
        return original(self, item_id)

    monkey = pytest.MonkeyPatch()
    monkey.setattr(Repo, "lock_item", spy)
    try:
        session, repo = _repo(db_engine, concurrent_item)
        try:
            repo.replace_image(
                concurrent_item[2],
                storage_key=f"{5:032x}.png",
                content_type="image/png",
                byte_size=10,
                width=1,
                height=1,
            )
            repo.remove_image(concurrent_item[2])
            repo.delete_item_with_image(concurrent_item[2])
        finally:
            session.close()
    finally:
        monkey.undo()

    assert seen == [concurrent_item[2]] * 3, f"有写路径没有先锁父行：{seen}"


# ---------------------------------------------------------------------------
# 2. 并发首次上传：不能撞唯一约束
# ---------------------------------------------------------------------------


def test_two_concurrent_first_uploads_do_not_hit_the_unique_constraint(
    db_engine, concurrent_item
) -> None:
    keys = [f"{1:032x}.png", f"{2:032x}.png"]

    def upload(key: str) -> Callable[[], object]:
        def run() -> object:
            session, repo = _repo(db_engine, concurrent_item)
            try:
                return repo.replace_image(
                    concurrent_item[2],
                    storage_key=key,
                    content_type="image/png",
                    byte_size=10,
                    width=1,
                    height=1,
                )
            finally:
                session.close()

        return run

    results, errors, _slowest = _race(upload(keys[0]), upload(keys[1]))

    assert errors == [], f"并发首次上传抛异常（多半是 UNIQUE(item_id) 冲突）：{errors}"
    assert all(result is not None for result in results), "两件衣物都在，两次都应成功"

    rows = _image_rows(db_engine, concurrent_item[2])
    assert len(rows) == 1, f"每件衣物只允许一行图片，实际 {rows}"

    survivor = rows[0]
    replaced_by_survivor = {result[0].storage_key: result[1] for result in results}[survivor]
    assert replaced_by_survivor == ({keys[0], keys[1]} - {survivor}).pop(), (
        "后到的那次必须把前一次的键当作'被替换的旧图'返回，否则调用方会去删错文件"
    )

    with db_engine.connect() as connection:
        image_ref = connection.execute(
            text("SELECT image_ref FROM items WHERE id = :i"), {"i": concurrent_item[2]}
        ).scalar_one()
    assert image_ref == survivor


# ---------------------------------------------------------------------------
# 3. 替换与删图交错：不允许"删了文件但行还在"
# ---------------------------------------------------------------------------


def test_replace_racing_remove_never_deletes_a_referenced_file(db_engine, concurrent_item) -> None:
    old_key = f"{9:032x}.png"
    new_key = f"{8:032x}.png"
    _seed_image(db_engine, concurrent_item, old_key)

    def replace() -> Callable[[], object]:
        def run() -> object:
            session, repo = _repo(db_engine, concurrent_item)
            try:
                return repo.replace_image(
                    concurrent_item[2],
                    storage_key=new_key,
                    content_type="image/png",
                    byte_size=10,
                    width=1,
                    height=1,
                )
            finally:
                session.close()

        return run

    def remove() -> Callable[[], object]:
        def run() -> object:
            session, repo = _repo(db_engine, concurrent_item)
            try:
                return repo.remove_image(concurrent_item[2])
            finally:
                session.close()

        return run

    results, errors, _slowest = _race(replace(), remove())
    assert errors == []

    replace_result, remove_result = results
    deleted: set[str] = set()
    if replace_result is not None and replace_result[1] is not None:
        deleted.add(replace_result[1])
    if remove_result is not None and remove_result[0] and remove_result[1] is not None:
        deleted.add(remove_result[1])

    remaining = set(_image_rows(db_engine, concurrent_item[2]))
    assert remaining.isdisjoint(deleted), (
        f"数据库仍引用着被报告为'已删除'的文件：remaining={remaining} deleted={deleted}"
    )
    assert remaining <= {new_key}, "最终留下的只可能是新写入的那张"


# ---------------------------------------------------------------------------
# 4. 并发删图：只能删掉一次
# ---------------------------------------------------------------------------


def test_two_concurrent_image_deletes_succeed_exactly_once(db_engine, concurrent_item) -> None:
    key = f"{7:032x}.png"
    _seed_image(db_engine, concurrent_item, key)

    def remove() -> Callable[[], object]:
        def run() -> object:
            session, repo = _repo(db_engine, concurrent_item)
            try:
                return repo.remove_image(concurrent_item[2])
            finally:
                session.close()

        return run

    results, errors, _slowest = _race(remove(), remove())

    assert errors == []
    assert sorted(bool(result[0]) for result in results) == [False, True], (
        f"两次并发删图应当一次命中一次不命中，实际 {results}"
    )
    assert _image_rows(db_engine, concurrent_item[2]) == []


# ---------------------------------------------------------------------------
# 5. 替换与删衣物交错：不留半张图
# ---------------------------------------------------------------------------


def test_replace_racing_item_delete_leaves_a_consistent_state(db_engine, concurrent_item) -> None:
    new_key = f"{6:032x}.png"

    def replace() -> Callable[[], object]:
        def run() -> object:
            session, repo = _repo(db_engine, concurrent_item)
            try:
                return repo.replace_image(
                    concurrent_item[2],
                    storage_key=new_key,
                    content_type="image/png",
                    byte_size=10,
                    width=1,
                    height=1,
                )
            finally:
                session.close()

        return run

    def delete_item() -> Callable[[], object]:
        def run() -> object:
            session, repo = _repo(db_engine, concurrent_item)
            try:
                return repo.delete_item_with_image(concurrent_item[2])
            finally:
                session.close()

        return run

    results, errors, _slowest = _race(replace(), delete_item())
    assert errors == [], f"替换与删衣物交错时抛异常：{errors}"

    replace_result, delete_result = results
    assert delete_result[0] is True, "衣物此前存在，删除必须命中"

    with db_engine.connect() as connection:
        items_left = connection.execute(
            text("SELECT count(*) FROM items WHERE id = :i"), {"i": concurrent_item[2]}
        ).scalar_one()
        images_left = connection.execute(
            text("SELECT count(*) FROM item_images WHERE item_id = :i"), {"i": concurrent_item[2]}
        ).scalar_one()

    assert items_left == 0
    assert images_left == 0, "衣物没了但图片行还在：删除路径漏了子表"
    if replace_result is not None:
        assert delete_result[1] == new_key, "删除方必须删掉替换方刚写入的那个文件，而不是更早的一个"
