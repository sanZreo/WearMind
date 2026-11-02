"""衣物图片上传/读取/删除（Phase 4）的 API 测试。

覆盖六类边界：

1. **正常闭环**：上传 → 读回 → 替换 → 删除；
2. **跨用户**：读、换、删他人衣物的图片全部 404，且**不产生任何文件**；
3. **不可控路径**：文件名里的 `../` 被丢弃，落盘名由服务端生成；
4. **伪造与畸形**：声明的 MIME / 后缀不作数，非 JPEG/PNG 与坏图分别 415 / 422；
5. **超限**：请求字节数、单边像素、总像素三个上限各自拒绝；
6. **一致性**：数据库失败时不留孤儿文件；删除衣物连带删文件；行在文件缺失时 404 而不是 500。

存储一律指向 `tmp_path`，绝不写进仓库的 `var/uploads`。
"""

from __future__ import annotations

import io
import pathlib

import pytest
from PIL import Image
from sqlalchemy import func, select

from tests.factories import make_user

BASE = "/api/v1/items"
ORIGIN = {"Origin": "http://localhost:3000"}


# ---------------------------------------------------------------------------
# 夹具与工具
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _origin(api_client):
    api_client.headers.update(ORIGIN)
    yield
    api_client.headers.pop("Origin", None)


@pytest.fixture(autouse=True)
def upload_root(tmp_path, monkeypatch):
    """每个用例一个独立存储目录 —— 断言"目录里到底有几个文件"才可靠。"""
    root = tmp_path / "uploads"
    monkeypatch.setenv("UPLOAD_DIR", str(root))
    return root


def _files(root):
    if not root.exists():
        return []
    return sorted(p for p in root.rglob("*") if p.is_file())


def _png_bytes(size: tuple[int, int] = (8, 8), color=(255, 0, 0)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def _jpeg_bytes(size: tuple[int, int] = (8, 8), color=(0, 128, 255), exif: bytes | None = None):
    buffer = io.BytesIO()
    image = Image.new("RGB", size, color)
    params = {"format": "JPEG"}
    if exif is not None:
        params["exif"] = exif
    image.save(buffer, **params)
    return buffer.getvalue()


def _create_item(api_client, name: str = "白衬衫") -> int:
    resp = api_client.post(BASE, json={"name": name, "category": "top"})
    assert resp.status_code == 201
    return resp.json()["id"]


def _upload(
    api_client, item_id: int, data: bytes, *, filename="photo.png", content_type="image/png"
):
    return api_client.post(
        f"{BASE}/{item_id}/image",
        files={"file": (filename, data, content_type)},
    )


@pytest.fixture
def other_user_item(db_session):
    from app.models import Item

    bob = make_user(db_session, "Bob")
    item = Item(user_id=bob.id, name="Bob 的外套", category="outerwear")
    db_session.add(item)
    db_session.flush()
    return item


# ---------------------------------------------------------------------------
# 正常闭环
# ---------------------------------------------------------------------------


def test_upload_read_replace_delete_roundtrip(api_client, upload_root):
    item_id = _create_item(api_client)

    created = _upload(api_client, item_id, _png_bytes())
    assert created.status_code == 201
    body = created.json()
    assert body["item_id"] == item_id
    assert body["content_type"] == "image/png"
    assert body["width"] == 8 and body["height"] == 8
    assert body["byte_size"] > 0
    # 不返回存储键：客户端只该知道"哪件衣服有图"，不该知道文件名
    assert "storage_key" not in body

    (first_file,) = _files(upload_root)
    assert first_file.suffix == ".png"

    got = api_client.get(f"{BASE}/{item_id}/image")
    assert got.status_code == 200
    assert got.headers["content-type"] == "image/png"
    assert got.headers["cache-control"] == "private, no-store"
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.content == first_file.read_bytes()

    # 衣物列表里的 image_ref 已指向该图（前端据此知道"有图"）
    assert api_client.get(f"{BASE}/{item_id}").json()["image_ref"] is not None

    replaced = _upload(
        api_client, item_id, _jpeg_bytes(), filename="b.jpg", content_type="image/jpeg"
    )
    assert replaced.status_code == 201
    assert replaced.json()["content_type"] == "image/jpeg"

    # 替换：旧文件被删，目录里只剩一个
    remaining = _files(upload_root)
    assert len(remaining) == 1
    assert remaining[0].suffix == ".jpg"
    assert first_file.exists() is False

    deleted = api_client.delete(f"{BASE}/{item_id}/image")
    assert deleted.status_code == 204
    assert _files(upload_root) == []
    assert api_client.get(f"{BASE}/{item_id}/image").status_code == 404


def test_upload_strips_metadata_and_bakes_orientation(api_client, upload_root):
    """EXIF 里的描述与方向都不该出现在产物中，但方向要**烘进像素**。"""
    exif = Image.Exif()
    exif[0x010E] = "secret-location-note"  # ImageDescription
    exif[0x0112] = 6  # Orientation: 顺时针 90°
    # 4×2 + orientation 6 → 显示出来应是 2×4
    payload = _jpeg_bytes(size=(4, 2), exif=exif.tobytes())

    item_id = _create_item(api_client)
    resp = _upload(api_client, item_id, payload, filename="x.jpg", content_type="image/jpeg")
    assert resp.status_code == 201
    assert (resp.json()["width"], resp.json()["height"]) == (2, 4), "方向没有被烘进像素"

    stored = api_client.get(f"{BASE}/{item_id}/image").content
    with Image.open(io.BytesIO(stored)) as image:
        assert not image.getexif(), "EXIF 必须为空"
        assert "exif" not in image.info
    assert b"secret-location-note" not in stored


def test_reupload_keeps_exactly_one_row(api_client, db_session, upload_root):
    from app.models import ItemImage

    item_id = _create_item(api_client)
    assert _upload(api_client, item_id, _png_bytes()).status_code == 201
    assert _upload(api_client, item_id, _png_bytes(color=(0, 255, 0))).status_code == 201

    rows = db_session.execute(
        select(func.count()).select_from(ItemImage).where(ItemImage.item_id == item_id)
    ).scalar_one()
    assert rows == 1
    assert len(_files(upload_root)) == 1


# ---------------------------------------------------------------------------
# 跨用户
# ---------------------------------------------------------------------------


def test_cross_user_cannot_read_write_or_delete(api_client, other_user_item, upload_root):
    item_id = other_user_item.id
    assert _upload(api_client, item_id, _png_bytes()).status_code == 404
    assert api_client.get(f"{BASE}/{item_id}/image").status_code == 404
    assert api_client.delete(f"{BASE}/{item_id}/image").status_code == 404
    # 越权请求**一个文件都不该产生**（先判归属再碰字节）
    assert _files(upload_root) == []


def test_404_bodies_are_identical_for_missing_and_foreign(api_client, other_user_item):
    mine = _png_bytes()
    foreign = _upload(api_client, other_user_item.id, mine).json()
    missing = _upload(api_client, 999_999_999, mine).json()

    assert foreign["error"]["code"] == missing["error"]["code"] == "item_image_not_found"
    assert foreign["error"]["message"] == missing["error"]["message"]


# ---------------------------------------------------------------------------
# 路径不可控 / 伪造
# ---------------------------------------------------------------------------


def test_client_filename_cannot_escape_the_upload_root(api_client, upload_root):
    repo_uploads = pathlib.Path(__file__).resolve().parents[3] / "var" / "uploads"
    before = sorted(repo_uploads.rglob("*")) if repo_uploads.exists() else []

    item_id = _create_item(api_client)
    resp = _upload(api_client, item_id, _png_bytes(), filename="../../../evil.png")
    assert resp.status_code == 201

    (stored,) = _files(upload_root)
    assert stored.parent == upload_root
    assert stored.name.endswith(".png")
    assert len(stored.stem) == 32, "文件名必须是 secrets.token_hex(16)，不能来自客户端"
    assert "evil" not in stored.name
    # 仓库里的 var/uploads 一个文件都没多（测试绝不写进版本库目录）
    after = sorted(repo_uploads.rglob("*")) if repo_uploads.exists() else []
    assert after == before


def test_gif_disguised_as_png_is_rejected(api_client, upload_root):
    buffer = io.BytesIO()
    Image.new("P", (4, 4)).save(buffer, format="GIF")
    item_id = _create_item(api_client)

    resp = _upload(
        api_client, item_id, buffer.getvalue(), filename="looks.png", content_type="image/png"
    )
    assert resp.status_code == 415
    assert resp.json()["error"]["code"] == "unsupported_media_type"
    assert _files(upload_root) == []


@pytest.mark.parametrize(
    "payload",
    [
        b"not an image at all",
        b"\x89PNG\r\n\x1a\n" + b"\x00" * 40,  # PNG 魔数 + 垃圾
    ],
    ids=["plain_text", "corrupt_png"],
)
def test_malformed_payload_is_rejected(api_client, upload_root, payload):
    item_id = _create_item(api_client)
    resp = _upload(api_client, item_id, payload)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "invalid_image"
    assert _files(upload_root) == []


# ---------------------------------------------------------------------------
# 上限
# ---------------------------------------------------------------------------


def test_request_byte_limit_returns_413(api_client, upload_root, monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_BYTES", str(64 * 1024))
    item_id = _create_item(api_client)
    # 一张 512×512 的噪声 PNG 会明显超过 64 KiB
    noise = Image.effect_noise((512, 512), 100).convert("RGB")
    buffer = io.BytesIO()
    noise.save(buffer, format="PNG")

    resp = _upload(api_client, item_id, buffer.getvalue())
    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "payload_too_large"
    assert _files(upload_root) == []


def test_side_limit_is_enforced(api_client, upload_root, monkeypatch):
    monkeypatch.setenv("MAX_IMAGE_SIDE", "4")
    item_id = _create_item(api_client)
    resp = _upload(api_client, item_id, _png_bytes((8, 8)))
    assert resp.status_code == 422
    assert resp.json()["error"]["details"] == {"reason": "side_too_large"}
    assert _files(upload_root) == []


def test_pixel_limit_is_enforced(api_client, upload_root, monkeypatch):
    monkeypatch.setenv("MAX_IMAGE_PIXELS", "16")
    item_id = _create_item(api_client)
    resp = _upload(api_client, item_id, _png_bytes((8, 8)))
    assert resp.status_code == 422
    assert resp.json()["error"]["details"] == {"reason": "too_many_pixels"}


# ---------------------------------------------------------------------------
# 一致性与失败清理
# ---------------------------------------------------------------------------


def test_database_failure_leaves_no_orphan_file(api_client, upload_root, monkeypatch):
    from app.repositories.item_repository import ItemRepository

    item_id = _create_item(api_client)

    def boom(*_args, **_kwargs):
        raise RuntimeError("db is down")

    monkeypatch.setattr(ItemRepository, "replace_image", boom)
    with pytest.raises(RuntimeError):
        _upload(api_client, item_id, _png_bytes())

    assert _files(upload_root) == [], "数据库失败后新文件必须被清掉"


def test_missing_file_on_disk_yields_404_not_500(api_client, upload_root):
    item_id = _create_item(api_client)
    assert _upload(api_client, item_id, _png_bytes()).status_code == 201

    (stored,) = _files(upload_root)
    stored.unlink()

    resp = api_client.get(f"{BASE}/{item_id}/image")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "item_image_not_found"


def test_deleting_the_item_removes_the_image_file(api_client, db_session, upload_root):
    from app.models import ItemImage

    item_id = _create_item(api_client)
    assert _upload(api_client, item_id, _png_bytes()).status_code == 201
    assert len(_files(upload_root)) == 1

    assert api_client.delete(f"{BASE}/{item_id}").status_code == 204
    assert _files(upload_root) == []

    rows = db_session.execute(
        select(func.count()).select_from(ItemImage).where(ItemImage.item_id == item_id)
    ).scalar_one()
    assert rows == 0, "子表行应由 ON DELETE CASCADE 清掉"


def test_upload_requires_origin(api_client, upload_root):
    item_id = _create_item(api_client)
    api_client.headers.pop("Origin", None)

    resp = _upload(api_client, item_id, _png_bytes())
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "origin_not_allowed"
    assert _files(upload_root) == []


def test_image_endpoints_require_identity(api_client, monkeypatch):
    """没有身份时三个端点都 401 —— 图片不是"公开资源"。"""
    item_id = _create_item(api_client)
    assert _upload(api_client, item_id, _png_bytes()).status_code == 201

    monkeypatch.setenv("DEV_USER_ENABLED", "false")
    assert api_client.get(f"{BASE}/{item_id}/image").status_code == 401
    assert _upload(api_client, item_id, _png_bytes()).status_code == 401
    assert api_client.delete(f"{BASE}/{item_id}/image").status_code == 401
