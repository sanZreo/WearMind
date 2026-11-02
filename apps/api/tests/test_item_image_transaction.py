"""图片写入的事务边界（Phase 4 修正第一项）。

三件事必须分清楚，否则"清理"本身就会变成数据损坏：

| 失败点 | 事务状态 | 新文件怎么办 |
|---|---|---|
| `flush()` / 语句执行 | 确定未提交 | **删**（没人引用它） |
| `commit()` | **未知** | **留**（服务端可能已经提交，行正指着它） |

`test_commit_ack_lost_*` 构造的正是"COMMIT 已生效、应答丢失"：用真正的提交
替换 `Session.commit`，在**提交成功之后**抛出 `OperationalError`。这是唯一能
证明"保留文件"不是空话的方式 —— 只断言"没删"很容易靠"根本没写"通过，
所以同时从另一条连接读出 `storage_key`，再断言那个文件还在盘上。

数据一律写入真实数据库（`test_item_images_api.py` 那套依赖覆盖会把 commit
降级成 SAVEPOINT，测不出提交语义），用完即删。
"""

from __future__ import annotations

import asyncio
import io
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from app.core.user_context import UserContext, UserOrigin
from app.db.session import CommitOutcomeUnknown
from app.models import Item, ItemImage, User
from app.repositories.item_repository import ItemRepository
from app.services.image_storage import LocalImageStorage
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import delete, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from starlette.datastructures import Headers, UploadFile

API = "/api/v1/items"
ORIGIN = {"Origin": "http://localhost:3000"}


def _png_bytes(size: tuple[int, int] = (8, 8)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (10, 20, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


#: 只在本轮测试里使用的展示名前缀。清理按它删，避免误伤开发库里已有的数据。
_PREFIX = "p4-tx-"


@pytest.fixture
def real_item(db_engine) -> Iterator[tuple[int, uuid.UUID, int]]:
    """真实提交的一条用户 + 衣物；用例结束按用户 id 删（CASCADE 连带衣物与图片）。"""
    marker = f"{_PREFIX}{uuid.uuid4().hex[:10]}"
    with Session(bind=db_engine, expire_on_commit=False) as session:
        user = User(display_name=marker)
        session.add(user)
        session.flush()
        item = Item(user_id=user.id, name="事务边界测试衣物", category="top")
        session.add(item)
        session.commit()
        payload = (user.id, user.public_id, item.id)

    try:
        yield payload
    finally:
        with db_engine.begin() as connection:
            connection.execute(delete(User).where(User.id == payload[0]))


@pytest.fixture
def upload_root(tmp_path) -> Path:
    return tmp_path / "uploads"


def _upload_file() -> UploadFile:
    return UploadFile(
        file=io.BytesIO(_png_bytes()),
        filename="photo.png",
        headers=Headers({"content-type": "image/png"}),
    )


def _upload(db_engine, payload, storage: LocalImageStorage) -> None:
    user_id, public_id, item_id = payload
    session = Session(bind=db_engine, expire_on_commit=False)
    ctx = UserContext(user_id=user_id, public_id=public_id, origin=UserOrigin.development_identity)
    repo = ItemRepository(session, ctx)
    try:
        from app.api.v1.routes.items import upload_item_image

        asyncio.run(upload_item_image(item_id, _upload_file(), repo, storage))
    finally:
        session.close()


def _referenced_key(db_engine, item_id: int) -> str | None:
    with db_engine.connect() as connection:
        return connection.execute(
            text("SELECT storage_key FROM item_images WHERE item_id = :i"), {"i": item_id}
        ).scalar_one_or_none()


# ---------------------------------------------------------------------------
# 提交结果未知
# ---------------------------------------------------------------------------


def test_commit_ack_lost_keeps_the_file_the_database_references(
    db_engine, real_item, upload_root, monkeypatch
):
    """COMMIT 真的成功了、但应答丢了 → 文件必须留着（库里正指着它）。"""
    _user_id, _public_id, item_id = real_item
    storage = LocalImageStorage(upload_root)
    real_commit = Session.commit

    def commit_then_lose_ack(self: Session) -> None:
        real_commit(self)  # 服务端**确实**提交了
        raise OperationalError("COMMIT", {}, Exception("connection lost after COMMIT"))

    monkeypatch.setattr(Session, "commit", commit_then_lose_ack)

    with pytest.raises(CommitOutcomeUnknown) as excinfo:
        _upload(db_engine, real_item, storage)

    # 原始异常继续上抛（不伪装成功），只是多包了一层"结果未知"
    assert isinstance(excinfo.value.__cause__, OperationalError)

    # 从另一条连接看：行确实在，且它引用的文件还在磁盘上
    key = _referenced_key(db_engine, item_id)
    assert key is not None, "提交其实生效了 —— 行应该在"
    assert (upload_root / key).is_file(), "库里引用的文件被删掉了：这是缺文件，不是孤儿"


def test_commit_failure_is_treated_as_unknown_and_still_keeps_the_file(
    db_engine, real_item, upload_root, monkeypatch
):
    """连"没提交"的提交失败也不回删 —— 调用方无法区分两者，只能保守。

    这条刻意不是"删掉才对"：`commit()` 抛错时我们看不到服务端的最终状态。
    留一个无人引用的文件只占空间；删错一次就是**永久缺图**。
    """

    def commit_raises(self: Session) -> None:
        raise OperationalError("COMMIT", {}, Exception("server closed the connection"))

    monkeypatch.setattr(Session, "commit", commit_raises)

    with pytest.raises(CommitOutcomeUnknown):
        _upload(db_engine, real_item, LocalImageStorage(upload_root))

    assert _referenced_key(db_engine, real_item[2]) is None, "这个分支里行没有落库"
    files = sorted(p for p in upload_root.rglob("*") if p.is_file())
    assert len(files) == 1, "提交阶段的失败一律按未知处理：新文件保留，等清理脚本兜底"


# ---------------------------------------------------------------------------
# 入口层请求体上限（真 app，小上限）
# ---------------------------------------------------------------------------


def test_entry_layer_rejects_an_oversized_body_before_the_endpoint(
    db_session, upload_root, monkeypatch
):
    """超限的 body 在进入端点之前就被回 413，因此**一个文件都不会写**。

    上限设在 64 KiB + 1 KiB 余量，body 给 200 KiB —— 如果这层不存在，端点会先
    收到 200 KiB 再按"不是图片"回 422。拿到 `request_too_large` 才说明拦在入口。
    """
    from app.api.deps import get_db_session
    from app.main import create_app

    monkeypatch.setenv("UPLOAD_DIR", str(upload_root))
    monkeypatch.setenv("MAX_UPLOAD_BYTES", str(64 * 1024))
    monkeypatch.setenv("MULTIPART_OVERHEAD_BYTES", str(1024))
    monkeypatch.setenv("DEV_USER_ENABLED", "true")
    monkeypatch.setenv("DEV_USER_PUBLIC_ID", "8f3a1c2e-0b7d-4e5f-9a61-2c4d8e7b1f30")

    app = create_app()
    app.dependency_overrides[get_db_session] = lambda: db_session

    with TestClient(app) as client:
        client.headers.update(ORIGIN)
        item_id = client.post(API, json={"name": "上限测试", "category": "top"}).json()["id"]

        resp = client.post(
            f"{API}/{item_id}/image",
            files={"file": ("big.png", b"x" * (200 * 1024), "image/png")},
        )

    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "payload_too_large"
    assert resp.json()["error"]["details"] == {"reason": "request_too_large"}
    assert not upload_root.exists() or not list(upload_root.rglob("*")), "入口层拒绝时不得写盘"


def test_file_limit_still_applies_when_the_body_is_within_the_request_limit(
    db_session, upload_root, monkeypatch
):
    """请求体没超、但**文件本身**超了：仍要在端点里回 413。

    两层上限各有各的用途 —— 入口层挡"超大 body"，端点层挡"body 很大一部分是
    文件"（例如把 5 MiB 的图塞进 5.25 MiB 的请求里，包装只占几百字节）。
    """
    from app.api.deps import get_db_session
    from app.main import create_app

    monkeypatch.setenv("UPLOAD_DIR", str(upload_root))
    monkeypatch.setenv("MAX_UPLOAD_BYTES", str(64 * 1024))
    monkeypatch.setenv("MULTIPART_OVERHEAD_BYTES", str(256 * 1024))
    monkeypatch.setenv("DEV_USER_ENABLED", "true")
    monkeypatch.setenv("DEV_USER_PUBLIC_ID", "8f3a1c2e-0b7d-4e5f-9a61-2c4d8e7b1f30")

    app = create_app()
    app.dependency_overrides[get_db_session] = lambda: db_session

    with TestClient(app) as client:
        client.headers.update(ORIGIN)
        item_id = client.post(API, json={"name": "文件上限", "category": "top"}).json()["id"]

        # 100 KiB 文件 → 请求体约 100 KiB（低于 320 KiB 的入口上限），但高于 64 KiB 的文件上限
        resp = client.post(
            f"{API}/{item_id}/image",
            files={"file": ("mid.png", b"y" * (100 * 1024), "image/png")},
        )

    assert resp.status_code == 413
    assert resp.json()["error"]["details"] == {"reason": "request_too_large"}
    assert not list(upload_root.rglob("*"))


def test_item_image_rows_are_removed_with_the_user(db_engine) -> None:
    """夹具自检：按用户删除会连带清掉衣物与图片行（清理脚本的正确性依赖它）。"""
    marker = f"{_PREFIX}{uuid.uuid4().hex[:10]}"
    with Session(bind=db_engine, expire_on_commit=False) as session:
        user = User(display_name=marker)
        session.add(user)
        session.flush()
        item = Item(user_id=user.id, name="级联删", category="top")
        session.add(item)
        session.flush()
        session.add(
            ItemImage(
                user_id=user.id,
                item_id=item.id,
                storage_key=f"{uuid.uuid4().hex}.png",
                content_type="image/png",
                byte_size=10,
                width=1,
                height=1,
            )
        )
        session.commit()
        user_id = user.id

    with db_engine.begin() as connection:
        connection.execute(delete(User).where(User.id == user_id))

    with db_engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT count(*) FROM item_images WHERE user_id = :u"), {"u": user_id}
            ).scalar_one()
            == 0
        )
