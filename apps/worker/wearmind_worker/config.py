"""Worker 的配置载入（Phase 12）。

## 为什么 Worker 不复用 `get_settings()` 的默认行为

`Settings` 的 `env_file=".env"` 是**相对当前工作目录**的。API 从 `apps/api`
启动时它指向 `apps/api/.env`（正确）；Worker 从仓库根或任意目录启动时，
它会指向一个不存在的文件 —— 于是 `DATABASE_URL` 变空，Worker 报"数据库未配置"，
而人只会以为是"环境没配好"。

因此这里显式指定同一个 `.env`：

1. `WEARMIND_ENV_FILE`（显式覆盖，测试与多环境用）；
2. `<repo>/apps/api/.env`（存在时）；
3. 交给 pydantic-settings 的默认行为（环境变量仍然最优先）。

**环境变量始终最优先** —— 这与项目其他部分的约定一致：只读 `apps/api/.env`，
临时改动用环境变量，不改文件。

## 配置缺失就明确失败

Worker 不做"没有数据库也能跑"这种降级：它的全部工作就是读写数据库。
缺配置时以退出码 2 结束，并且**一句话说清缺什么**（不打印任何值）。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from app.core.config import Settings
from pydantic import ValidationError

#: 显式指定 env 文件的环境变量名
ENV_FILE_VAR = "WEARMIND_ENV_FILE"

#: `apps/worker/wearmind_worker/config.py` → 上四级是仓库根
REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ENV_FILE = REPO_ROOT / "apps" / "api" / ".env"


class ConfigError(RuntimeError):
    """配置缺失或不安全。CLI 据此以退出码 2 结束。"""


def resolve_env_file() -> Path | None:
    """按优先级找出要读的 `.env`；都不存在时返回 `None`（只吃环境变量）。"""
    override = os.environ.get(ENV_FILE_VAR, "").strip()
    if override:
        path = Path(override).expanduser()
        if not path.is_file():
            # 显式指定却不存在，不能静默回退到默认文件：那会让人以为读的是这一份
            raise ConfigError(f"{ENV_FILE_VAR} 指向的文件不存在")
        return path
    return DEFAULT_ENV_FILE if DEFAULT_ENV_FILE.is_file() else None


def load_settings() -> Settings:
    """构造配置。缺数据库配置直接抛 `ConfigError`。"""
    env_file = resolve_env_file()
    try:
        settings = Settings(_env_file=env_file) if env_file is not None else Settings()
    except ValidationError as exc:
        # 只报**字段名**：pydantic 的消息里可能带具体值，而配置值（尤其是连接串）
        # 不该出现在日志里。字段名足够让运维知道去改哪一行。
        raise ConfigError(f"配置校验失败：{_fields_from(exc)}") from exc
    except Exception as exc:
        raise ConfigError(f"配置校验失败（{type(exc).__name__}），请检查 apps/api/.env") from exc

    if not settings.database_configured:
        raise ConfigError("DATABASE_URL 未配置：Worker 无法运行")
    return settings


def _fields_from(exc: ValidationError) -> str:
    """从校验错误里提取配置项名字（**绝不回显任何值**）。

    字段级错误带 `loc`；本项目多数校验是 `model_validator(mode="after")`，
    `loc` 为空 —— 那时从消息文本里挑出大写配置项名（`WORKER_XXX` 这种形态）。
    两条路都不带值，这是刻意的。
    """
    names: set[str] = set()
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", ()))
        if location:
            names.add(location)
        names.update(re.findall(r"\b[A-Z][A-Z0-9_]{3,}\b", str(error.get("msg", ""))))
    return "，".join(sorted(names)) or "未指明字段"


def safe_export_root(settings: Settings) -> Path:
    """导出存储根。与上传根同样挡掉"明显不该删"的目录。

    额外要求：不能与 `UPLOAD_DIR` 相同（`Settings.export_root` 已经校验，
    这里再比一次是因为 Worker 也可能被单独的运维命令启动）。
    """
    root = settings.export_root.expanduser().resolve()
    forbidden = {Path(root.anchor).resolve(), Path.home().resolve(), REPO_ROOT.resolve()}
    if root in forbidden:
        raise ConfigError("EXPORT_DIR 不能指向文件系统根、仓库根或用户家目录")
    if root == safe_upload_root(settings):
        raise ConfigError("EXPORT_DIR 不能与 UPLOAD_DIR 相同")
    return root


def safe_upload_root(settings: Settings) -> Path:
    """存储根的绝对路径，并挡掉"明显不该删"的目录。

    键校验（32 位十六进制 + 后缀）已经让"删错文件"极不可能，但如果运维把
    `UPLOAD_DIR` 写成 `/`、仓库根或家目录，那就不再是"概率"问题。这里直接拒绝启动：
    清理任务宁可不可用，也不能在一个"什么都可能在里面"的根上工作。

    **不做**目录存在性检查：不存在的目录意味着"没有文件可删"，那是正常状态
    （例如首次部署、临时目录已被清空）。
    """
    root = settings.upload_root.expanduser().resolve()
    forbidden = {Path(root.anchor).resolve(), Path.home().resolve(), REPO_ROOT.resolve()}
    if root in forbidden:
        raise ConfigError("UPLOAD_DIR 不能指向文件系统根、仓库根或用户家目录")
    return root


__all__ = [
    "DEFAULT_ENV_FILE",
    "ENV_FILE_VAR",
    "ConfigError",
    "load_settings",
    "resolve_env_file",
    "safe_export_root",
    "safe_upload_root",
]
