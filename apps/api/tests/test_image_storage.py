"""图片存储层（`app/services/image_storage.py`）的单元测试。

这里只测"文件系统边界"，不碰数据库与 HTTP：
- 键必须是服务端生成的样子；
- 任何形状不对的键都不能被拼成路径；
- 写入原子、权限最小、删除幂等。

**不测**"符号链接逃逸"：Windows 上创建符号链接需要额外权限，测试会变成
"看跑测试的人有没有管理员权限"，那不是一个可靠的断言。
该场景由 `path_for()` 的第二道 `resolve()` 检查覆盖（代码在那儿，静态可读）。
"""

from __future__ import annotations

import os
import stat

import pytest
from app.services.image_storage import LocalImageStorage


@pytest.fixture
def storage(tmp_path):
    return LocalImageStorage(tmp_path / "uploads")


def test_save_generates_random_key_and_file(storage):
    key = storage.save(b"payload", extension=".png")

    assert len(key) == 32 + len(".png")
    assert key.endswith(".png")
    assert all(ch in "0123456789abcdef" for ch in key[:32])

    path = storage.path_for(key)
    assert path.read_bytes() == b"payload"
    assert path.parent == storage.root


def test_save_uses_unpredictable_names(storage):
    keys = {storage.save(b"x", extension=".jpg") for _ in range(8)}
    assert len(keys) == 8, "同名文件会互相覆盖，这等于给了客户端覆盖他人文件的能力"


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows 不支持 POSIX 权限位：stat 一律报告 0o666，断言只会测出平台差异",
)
def test_saved_file_is_not_world_readable(storage):
    key = storage.save(b"x", extension=".jpg")
    mode = stat.S_IMODE(os.stat(storage.path_for(key)).st_mode)
    assert mode & 0o077 == 0, f"图片权限过宽：{oct(mode)}"


@pytest.mark.parametrize(
    "key",
    [
        "../escape.png",
        "..\\escape.png",
        "/etc/passwd",
        "a" * 32 + ".gif",
        "A" * 32 + ".png",  # 大写不合法（token_hex 只会产出小写）
        "a" * 31 + ".png",
        "a" * 33 + ".png",
        "a" * 32,  # 没有后缀
        "a" * 32 + ".png/../x.png",
    ],
)
def test_path_for_rejects_anything_but_a_generated_key(storage, key):
    with pytest.raises(ValueError):
        storage.path_for(key)


def test_delete_is_idempotent_and_never_raises(storage):
    key = storage.save(b"x", extension=".png")
    assert storage.delete(key) is True
    assert storage.delete(key) is True, "重复删除应当无害（文件已经不在）"
    assert storage.delete("../nope.png") is False, "非法键只报告失败，不抛异常"


def test_save_rejects_unknown_extension(storage):
    with pytest.raises(ValueError):
        storage.save(b"x", extension=".svg")


def test_failed_write_leaves_no_temporary_file(storage, monkeypatch):
    """写一半失败时，临时文件必须消失 —— 否则目录里会攒下 `.tmp-*` 垃圾。"""
    original_replace = os.replace

    def boom(_src, _dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        storage.save(b"x", extension=".png")
    monkeypatch.setattr(os, "replace", original_replace)

    leftovers = [p.name for p in storage.root.iterdir()] if storage.root.exists() else []
    assert leftovers == []
