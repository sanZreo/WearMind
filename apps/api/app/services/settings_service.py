"""运行期设置（Phase 16）：目前只有"注册开关"。

## 读：缺行 = 开

升级到本阶段之前系统没有这张表，行为是"注册开着"。迁移不写初始行，
`is_registration_open()` 因此把"没有这一行"解释为 `True` —— 升级不改变行为。

## 写：不在这里 commit

写入路径（`set_registration_open`）只发 SQL。提交由调用方 `admin_service` 完成，
因为"改开关"与"写审计"必须同一个事务：开关变了而没有审计记录，比开关没变更糟。

## 判定点在注册用例的最前面

`auth_service.register` 在**规范化邮箱与 Argon2 之前**就检查本开关。关闭时：
不哈希、不查库、不产生任何"这个邮箱是否存在"的时序差异。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session as DbSession

from app.models.system_setting import REGISTRATION_OPEN_KEY, SystemSetting

#: 公共模型是否允许被用户选择（Phase 17 补充）。缺行 = 允许，
#: 与注册开关同一口径：升级不改变既有行为。
PUBLIC_MODEL_ENABLED_KEY = "models.public_enabled"

_FALSE_VALUES = frozenset({"false", "0", "no", "off"})


def is_registration_open(db: DbSession) -> bool:
    """服务端注册开关。没有这一行、或值无法识别，都按"开"处理。

    为什么未知值也按"开"：这个开关唯一的危险方向是"以为关了其实没关"。
    未知值意味着有人手工改过库；此时**保持既有行为**（可注册）比"静默关闭注册"
    更容易被发现 —— 后者会让所有人突然登不进新账号，而且没人知道为什么。
    写入侧（见下）只接受 `true` / `false`，所以未知值只可能来自手工改库。
    """
    value = db.execute(
        select(SystemSetting.value).where(SystemSetting.key == REGISTRATION_OPEN_KEY)
    ).scalar_one_or_none()
    if value is None:
        return True
    normalized = value.strip().lower()
    # 只有明确的 false 值算关闭；其它（含 `true` 与无法识别的值）都按"开"处理。
    return normalized not in _FALSE_VALUES


def set_registration_open(db: DbSession, *, open_: bool, actor_user_id: int | None) -> None:
    """写入开关（**不 commit**）。只接受布尔，值域在写入口就收死。"""
    value = "true" if open_ else "false"
    stmt = (
        pg_insert(SystemSetting)
        .values(key=REGISTRATION_OPEN_KEY, value=value, updated_by_user_id=actor_user_id)
        .on_conflict_do_update(
            index_elements=[SystemSetting.key],
            set_={"value": value, "updated_by_user_id": actor_user_id},
        )
    )
    db.execute(stmt)


def is_public_model_enabled(db: DbSession) -> bool:
    """管理员是否允许用户选择"公共模型"（服务端付费的那一个）。

    缺行按"允许"：这与升级前的行为一致（配置了 `ONLINE_MODEL_*` 就能用）。
    只有明确的 false 才算关闭。
    """
    value = db.execute(
        select(SystemSetting.value).where(SystemSetting.key == PUBLIC_MODEL_ENABLED_KEY)
    ).scalar_one_or_none()
    if value is None:
        return True
    return value.strip().lower() not in _FALSE_VALUES


def set_public_model_enabled(db: DbSession, *, enabled: bool, actor_user_id: int | None) -> None:
    """写入公共模型开关（**不 commit**）。"""
    value = "true" if enabled else "false"
    stmt = (
        pg_insert(SystemSetting)
        .values(key=PUBLIC_MODEL_ENABLED_KEY, value=value, updated_by_user_id=actor_user_id)
        .on_conflict_do_update(
            index_elements=[SystemSetting.key],
            set_={"value": value, "updated_by_user_id": actor_user_id},
        )
    )
    db.execute(stmt)


__all__ = [
    "PUBLIC_MODEL_ENABLED_KEY",
    "is_public_model_enabled",
    "is_registration_open",
    "set_public_model_enabled",
    "set_registration_open",
]
