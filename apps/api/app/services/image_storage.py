"""本地私有图片存储（Phase 4）。

## 三条硬约束

1. **文件名由服务端生成**：`secrets.token_hex(16)` + 真实格式后缀。
   客户端既不提供路径，也不提供文件名 —— 上传时的 `filename` 一律丢弃
   （它只可能带来两种东西：脏字符，和 `../`）。
2. **根目录之外一个字节都不能读写**：`path_for()` 既按正则校验键的形状
   （32 位小写十六进制 + `.jpg`/`.png`，不可能是路径），又把解析后的绝度路径
   与根目录比对一次。两层都过才拼路径 —— 前者挡应用层传错，后者挡
   "文件系统上有符号链接"这类前一层看不见的情况。
3. **原子落盘**：先写同目录下的临时文件再 `os.replace`。半截文件永远不会
   以正式键的形式存在，因此"读到半张图"不是一种可能的状态。

## 为什么不做"公共静态目录 + 随机名"

随机名只降低猜测概率，不构成授权：URL 一旦泄漏（转发、日志、Referer），
任何人拿到即可下载。图片必须经过 `GET /items/{id}/image` 的身份与归属校验，
因此存储目录**不在**任何静态挂载点之下。
"""

from __future__ import annotations

import os
import re
import secrets
from pathlib import Path

#: 与模型里的 CHECK 约束同源（`app/models/item_image.py` 的 `STORAGE_KEY_PATTERN`）。
#: 两处都写一遍是刻意的重复：数据库那份防"绕过应用的直接写入"，
#: 这份防"应用层把非法键拼进路径"。任一处单独存在都不够。
STORAGE_KEY_RE = re.compile(r"^[0-9a-f]{32}\.(jpg|png)$")

_ALLOWED_EXTENSIONS = frozenset({".jpg", ".png"})


class LocalImageStorage:
    """把图片字节写进 `root` 下的随机文件名。"""

    __slots__ = ("_root",)

    def __init__(self, root: Path | str) -> None:
        self._root = Path(root)

    @property
    def root(self) -> Path:
        return self._root

    # ------------------------------------------------------------------
    def save(self, data: bytes, *, extension: str) -> str:
        """写入并返回 `storage_key`。调用方拿到的键可以直接写进数据库。"""
        if extension not in _ALLOWED_EXTENSIONS:
            # 后缀来自 `image_pipeline` 的白名单，走到这里说明有人绕过了它
            raise ValueError(f"不支持的存储后缀：{extension!r}")

        self._root.mkdir(parents=True, exist_ok=True)
        key = f"{secrets.token_hex(16)}{extension}"
        target = self.path_for(key)
        temporary = target.with_name(f".tmp-{secrets.token_hex(8)}")

        # 0o600：图片是用户的私人内容，不需要给同机其它账号读的权限
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        except BaseException:
            # 任何失败都不要留下临时文件：它与正式文件同目录，残留久了会被误当成图片
            temporary.unlink(missing_ok=True)
            raise
        return key

    def path_for(self, storage_key: str) -> Path:
        """键 → 绝对路径。键不合法或逃出根目录时抛 `ValueError`。"""
        if not STORAGE_KEY_RE.match(storage_key):
            raise ValueError("非法的存储键")
        root = self._root.resolve()
        path = (root / storage_key).resolve()
        if path.parent != root:
            # 正则已经排除了分隔符；这里是对"符号链接/解析差异"的第二道检查
            raise ValueError("存储键逃出了上传根目录")
        return path

    def delete(self, storage_key: str) -> bool:
        """尽力删除；文件本就不存在也算成功（幂等）。

        **不抛异常**：删除发生在数据库事务提交之后，此时抛错只会让调用方
        以为"数据库也失败了"。删不掉的文件是孤儿文件（有清理脚本兜底），
        而不是数据损坏。
        """
        try:
            self.path_for(storage_key).unlink(missing_ok=True)
        except (ValueError, OSError):
            return False
        return True
