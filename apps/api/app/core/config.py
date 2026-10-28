"""应用配置。

设计要点：
1. 全部配置项集中在 Settings 中，禁止在业务代码里散落 os.getenv。
2. Settings.safe_summary() 只输出"是否已配置"，绝不输出密钥内容，
   因此可以安全地打进启动日志。
3. DATABASE_URL 允许为空 —— 空值表示"尚未配置"，而不是"已连接"。
"""

from __future__ import annotations

import uuid
from enum import StrEnum

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppEnv(StrEnum):
    development = "development"
    staging = "staging"
    production = "production"


class LogFormat(StrEnum):
    text = "text"
    json = "json"


class LLMProviderName(StrEnum):
    online = "online"
    ollama = "ollama"


class PrivacyMode(StrEnum):
    local_only = "local_only"
    hybrid = "hybrid"
    cloud_ok = "cloud_ok"


#: Argon2 并发上限的合法区间（§8.3 / 裁决 D11）。
#: 这不是"调优参数"：每一路约 64 MiB，4 路 ≈ 最紧可用内存的 22%，正好卡在 §8.1
#: 自定的 25% 上限内。上调必须重做本机可用内存与峰值 RSS 实测并由用户显式授权。
AUTH_HASH_CONCURRENCY_MIN = 1
AUTH_HASH_CONCURRENCY_MAX = 4


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env",),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---- 应用 ----
    app_env: AppEnv = AppEnv.development
    app_name: str = "WearMind"
    app_version: str = "0.1.0"
    api_v1_prefix: str = "/api/v1"
    log_level: str = "INFO"
    log_format: LogFormat = LogFormat.text
    cors_origins: str = "http://localhost:3000"

    # ---- 数据库 ----
    # 空字符串 = 尚未配置。绝不设默认 DSN，避免"看起来连上了"。
    database_url: str = ""
    db_echo: bool = False

    # ---- 会话 Cookie（§9.1 / 裁决 D24）----
    # **唯一**一个 Cookie 配置项：`Secure` 与 **名字**都由它派生。
    # 刻意不单独配"名字前缀"——两个字段迟早出现 `__Host-` + `Secure=False`
    # 这种浏览器直接拒收的组合，而失败现象是"登录看似成功、下一个请求又 401"。
    cookie_secure: bool = False

    # ---- 认证 / 密码哈希并发（§8.3 / 裁决 D11）----
    # 同时执行的 Argon2 运算数上限。D11 要求"配置与接线必须同时落地"：
    # 只加这个字段而不让 `app/core/security.py` 真正受它约束，等于给了一个
    # 看起来能调、实际不生效的旋钮 —— 那比没有更危险。
    auth_hash_concurrency: int = 4

    # ---- 模型接入 ----
    llm_provider: LLMProviderName = LLMProviderName.online
    online_model_provider: str = ""
    online_model_name: str = ""
    online_model_api_key: str = ""
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen3.5:9b"

    # ---- 隐私 ----
    privacy_mode: PrivacyMode = PrivacyMode.hybrid

    # ---- 开发身份（**不是认证**）----
    # 仅当 APP_ENV=development 且 dev_user_enabled=True 时才生效。
    # 生产环境若开启，Settings 会直接拒绝构造（见下方 model_validator），
    # 让"生产环境误用开发身份"变成启动失败，而不是静默放行。
    dev_user_enabled: bool = False
    # 用 UUID 而非自增 ID 作为开发用户标识：不依赖插入顺序，
    # 换机器/重建库后同一个配置仍指向同一个逻辑用户。
    dev_user_public_id: str = ""
    dev_user_display_name: str = "本地开发用户"

    @field_validator("database_url")
    @classmethod
    def _validate_database_url(cls, value: str) -> str:
        value = (value or "").strip()
        if not value:
            return ""
        if not value.startswith(("postgresql+psycopg://", "postgresql://")):
            raise ValueError(
                "DATABASE_URL 必须使用 postgresql+psycopg:// 或 postgresql:// 协议；"
                f"当前值以 {value.split(':', 1)[0]}:// 开头"
            )
        return value

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        allowed = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}
        upper = (value or "INFO").upper()
        if upper not in allowed:
            raise ValueError(f"LOG_LEVEL 必须是 {sorted(allowed)} 之一")
        return upper

    @field_validator("dev_user_public_id")
    @classmethod
    def _validate_dev_user_public_id(cls, value: str) -> str:
        value = (value or "").strip()
        if not value:
            return ""
        try:
            return str(uuid.UUID(value))
        except ValueError as exc:
            raise ValueError(
                "DEV_USER_PUBLIC_ID 必须是合法 UUID（例如 xxxxxxxx-xxxx-4xxx-...）"
            ) from exc

    @model_validator(mode="after")
    def _guard_development_identity(self) -> Settings:
        """把"开发身份被用错环境"变成启动期错误，而不是运行期静默放行。"""
        if self.dev_user_enabled and not self.dev_user_public_id:
            raise ValueError("DEV_USER_ENABLED=true 时必须同时设置 DEV_USER_PUBLIC_ID")

        if self.app_env is AppEnv.production and self.dev_user_enabled:
            raise ValueError(
                "生产环境禁止启用开发身份：请关闭 DEV_USER_ENABLED，"
                "并在接入正式认证后再对外提供服务"
            )
        return self

    @model_validator(mode="after")
    def _guard_cookie_security(self) -> Settings:
        """生产环境的会话 Cookie 必须是 `Secure`（§9.1 / D24）。

        做成**启动期失败**而不是启动期警告：警告在生产日志里等于没发生，
        而后果是会话令牌以明文走 HTTP —— 一次误部署就足够。
        """
        if self.app_env is AppEnv.production and not self.cookie_secure:
            raise ValueError(
                "生产环境必须设置 COOKIE_SECURE=true：会话 Cookie 不允许在明文 HTTP 上传输"
            )
        return self

    @field_validator("auth_hash_concurrency")
    @classmethod
    def _validate_auth_hash_concurrency(cls, value: int) -> int:
        """范围校验必须发生在**构造期**（§8.3）。

        写成启动期失败而不是运行期检查：等第一个登录请求发现"上限是 20"时，
        20 路 Argon2 可能已经把机器压到换页 —— 那时再报错只是记录事故。
        """
        if not AUTH_HASH_CONCURRENCY_MIN <= value <= AUTH_HASH_CONCURRENCY_MAX:
            raise ValueError(
                f"AUTH_HASH_CONCURRENCY 必须在 {AUTH_HASH_CONCURRENCY_MIN}–"
                f"{AUTH_HASH_CONCURRENCY_MAX} 之间（当前 {value}）"
            )
        return value

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    @property
    def database_configured(self) -> bool:
        return bool(self.database_url)

    @property
    def online_model_configured(self) -> bool:
        return bool(
            self.online_model_provider and self.online_model_name and self.online_model_api_key
        )

    @property
    def development_identity_allowed(self) -> bool:
        """开发身份是否可用。三个条件同时满足才行，缺一即为"无身份"。"""
        return (
            self.app_env is AppEnv.development
            and self.dev_user_enabled
            and bool(self.dev_user_public_id)
        )

    @property
    def auth_mode(self) -> str:
        """当前的身份来源模式，给日志与 /health 用。

        - `development_identity`：开发注入，**不是认证**
        - `unauthenticated`：未接入认证且开发身份不可用 → 需要身份的接口全部 401
        """
        return "development_identity" if self.development_identity_allowed else "unauthenticated"

    def safe_summary(self) -> dict[str, object]:
        """可安全写入日志的配置概览 —— 只暴露布尔与枚举，不暴露密钥。"""
        return {
            "app_env": self.app_env.value,
            "database_configured": self.database_configured,
            "llm_provider": self.llm_provider.value,
            "online_model_configured": self.online_model_configured,
            "online_model_provider": self.online_model_provider or None,
            "ollama_base_url": self.ollama_base_url,
            "ollama_model": self.ollama_model,
            "privacy_mode": self.privacy_mode.value,
            # 明确写出"当前身份来自开发注入"，避免被误读成已接入认证
            "auth_mode": self.auth_mode,
        }


def get_settings() -> Settings:
    """返回配置单例（uvicorn --reload 下仍能读到最新值，故不做 lru_cache）。"""
    return Settings()
