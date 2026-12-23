"""卷容量检查（Phase 20）。

`status --check` 原先只看墓碑与失败任务：磁盘写满时它照样报 `ok`，直到下一次
写文件失败才暴露。这里只做"量一下、给结论"，**不删任何东西** —— 磁盘满不是
自动多删用户数据的理由，删除仍由显式清理任务按保留期决定。

## 为什么按字节而不是 inode

单机试用的瓶颈是字节（图片、导出 JSON）；inode 在容器里的可见值还依赖存储驱动，
拿去告警会得到一条"看着吓人但没法处置"的信号。宁可少一个指标，也不要一个
没人会照着做的指标。
"""

from __future__ import annotations

import shutil
from pathlib import Path


def volume_usage(paths: dict[str, Path]) -> dict[str, float]:
    """每个路径所在卷的已用百分比（保留一位小数）。

    路径不存在、不可读、或总容量为 0 时**跳过该项**：`status` 可能在容器外运行
    （此时 `/data/uploads` 根本不存在），把"看不到"说成"满了"会让告警失去意义。
    """
    usage: dict[str, float] = {}
    for label, path in paths.items():
        try:
            stats = shutil.disk_usage(path)
        except OSError:
            continue
        if stats.total <= 0:
            continue
        usage[label] = round(stats.used * 100 / stats.total, 1)
    return usage


__all__ = ["volume_usage"]
