""" "本进程只跑一个 API worker"的显式守卫（Phase 14）。

## 为什么这需要一段代码，而不是一句注释

限流计数（`app/services/rate_limit.py`）与进行中的推荐工作流（`LiveRuns`）都在
**进程内**。多开一个 worker 不会报错、不会变慢，只会让"每分钟 300 次"变成
"每分钟 300 × worker 数次"，而所有监控看起来依然正常。这类失效方式不会自己暴露，
所以要在启动时把它变成一个**明确的失败**。

## 能挡什么、挡不住什么

- 挡得住：`WEB_CONCURRENCY` / `UVICORN_WORKERS` / `GUNICORN_WORKERS` 这类
  由环境变量驱动的多 worker 启动。
- 挡不住：有人手工写 `uvicorn --workers 4`。命令行参数对应用不可见，只能靠
  部署模板里固定 `--workers 1`（`deploy/` 已固定）与文档说明。
- 也挡不住：多个容器/多台机器同时连一个库。那是"多实例"，红线更靠前，
  必须先有共享限流与跨实例工作流表。

因此这不是"支持横向扩容"，而是**把不支持的形态挡在启动之前**。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Final

#: 这些变量被 uvicorn / gunicorn / 各平台默认启动脚本用来指定 worker 数
WORKER_COUNT_ENV_VARS: Final = ("WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_WORKERS")


class MultiProcessRefused(RuntimeError):
    """检测到多 worker 启动：本项目当前只支持单进程。"""


def assert_single_process(environ: Mapping[str, str] | None = None) -> None:
    """worker 数 > 1 时抛 `MultiProcessRefused`（启动即失败）。

    值不是数字时**不**报错：`WEB_CONCURRENCY=auto` 这类写法在部分平台存在，
    把它当"多进程"会误杀正常启动；它也不是本函数能解释的东西。
    """
    source = os.environ if environ is None else environ
    for name in WORKER_COUNT_ENV_VARS:
        raw = (source.get(name) or "").strip()
        if not raw.isdigit():
            continue
        if int(raw) > 1:
            raise MultiProcessRefused(
                f"{name}={int(raw)}：当前版本只支持单 API worker。"
                "限流与进行中的工作流都在进程内，多 worker 会让它们各自为政；"
                "要扩容必须先实现共享计数（见 docs/design/phase14-deployment.md）"
            )


__all__ = ["WORKER_COUNT_ENV_VARS", "MultiProcessRefused", "assert_single_process"]
