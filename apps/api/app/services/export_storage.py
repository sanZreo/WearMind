"""导出文件的私有存储（Phase 19）。

与图片存储同一个思路，但换了后缀与根目录：

- 文件名 `secrets.token_hex(16) + ".json"`，客户端永远不参与命名；
- `path_for()` 先用正则校验键的形状，再把解析结果与根目录比对；
- 原子落盘：先写同目录 `.tmp-*` 再 `os.replace`，不会出现半截 JSON；
- 目录**不在**任何静态挂载点下，下载必须走 `GET /me/export/{id}/download`。

为什么不复用 `LocalImageStorage`：它的后缀白名单是 jpg/png，放开 `.json`
等于让图片接口也能拼到导出文件；两个根目录分开后，即使键被错传，也会因为
根目录不匹配而失败。
"""

from __future__ import annotations

import os
import re
import secrets
from pathlib import Path

#: 与 `app/models/data_lifecycle.py` 的 `EXPORT_KEY_PATTERN` 同源。
#: 两处都写是刻意的：数据库防绕过应用的写入，这里防应用层拼出非法路径。
EXPORT_KEY_RE = re.compile(r"^[0-9a-f]{32}\.json$")


class ExportStorage:
    __slots__ = ("_root",)

    def __init__(self, root: Path | str) -> None:
        self._root = Path(root)

    @property
    def root(self) -> Path:
        return self._root

    def save(self, data: bytes) -> str:
        """写入并返回随机键。"""
        self._root.mkdir(parents=True, exist_ok=True)
        key = f"{secrets.token_hex(16)}.json"
        target = self.path_for(key)
        temporary = target.with_name(f".tmp-{secrets.token_hex(8)}")

        # 0o600：导出里有用户的偏好、衣物与反馈，同机其它账号不该读到
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        return key

    def path_for(self, storage_key: str) -> Path:
        """键 → 绝对路径。键不合法或逃出根目录时抛 `ValueError`。"""
        if not EXPORT_KEY_RE.match(storage_key):
            raise ValueError("非法的导出键")
        root = self._root.resolve()
        path = (root / storage_key).resolve()
        if path.parent != root:
            raise ValueError("导出键逃出了存储根目录")
        return path

    def delete(self, storage_key: str) -> bool:
        """删一个文件；不存在视为成功（删除是幂等的）。"""
        path = self.path_for(storage_key)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            return False
        return True


__all__ = ["EXPORT_KEY_RE", "ExportStorage"]
