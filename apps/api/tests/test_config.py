"""配置模块的单元测试。

重点：密钥绝不能出现在 safe_summary() 中，非法 DSN 必须被拒绝。
"""

from __future__ import annotations

import pytest
from app.core.config import PrivacyMode, Settings
from pydantic import ValidationError


def _settings(**overrides) -> Settings:
    base = {
        "_env_file": None,  # 不读 .env，避免本机环境影响测试
    }
    return Settings(**base, **overrides)


def test_defaults_are_safe():
    s = _settings()
    assert s.database_configured is False
    assert s.online_model_configured is False
    assert s.privacy_mode is PrivacyMode.hybrid


def test_safe_summary_never_contains_key():
    dummy_key = "dummy-value-for-leak-test-only"
    s = _settings(
        online_model_provider="openai",
        online_model_base_url="https://api.example.com/v1",
        online_model_name="gpt-vision-test",
        online_model_api_key=dummy_key,
        database_url="postgresql+psycopg://u:p@localhost:5432/db",
    )
    summary = s.safe_summary()
    rendered = str(summary)

    assert s.online_model_configured is True
    assert dummy_key not in rendered
    assert "p@localhost" not in rendered
    assert "api_key" not in rendered


def test_online_model_requires_base_url_to_be_configured():
    """Phase 7：只有模型名和 Key 不算"已配置" —— 没有端点就发不出去。"""
    s = _settings(
        online_model_provider="openai",
        online_model_name="gpt-vision-test",
        online_model_api_key="dummy-value-for-config-test",
    )
    assert s.online_model_configured is False


def test_default_provider_is_fake_and_offline():
    """默认不依赖外部 API：Fake 适配器，且不会因为有 Key 就自动联网。"""
    from app.core.config import LLMProviderName

    s = _settings()
    assert s.llm_provider is LLMProviderName.fake
    assert s.llm_max_retries >= 0
    assert s.llm_max_concurrency >= 1


def test_llm_timeouts_must_be_positive():
    with pytest.raises(ValidationError):
        _settings(llm_total_timeout_s=0)


def test_connect_timeout_cannot_exceed_total():
    with pytest.raises(ValidationError):
        _settings(llm_connect_timeout_s=10, llm_total_timeout_s=5)


def test_llm_concurrency_must_be_positive():
    with pytest.raises(ValidationError):
        _settings(llm_max_concurrency=0)


def test_invalid_database_url_rejected():
    with pytest.raises(ValidationError):
        _settings(database_url="mysql://user:pass@localhost/db")


def test_valid_database_url_accepted():
    s = _settings(database_url="postgresql+psycopg://wearmind:secret@localhost:5432/wearmind")
    assert s.database_configured is True


def test_cors_origins_parsed():
    s = _settings(cors_origins="http://localhost:3000, http://127.0.0.1:3000 ")
    assert s.cors_origin_list == ["http://localhost:3000", "http://127.0.0.1:3000"]


def test_production_rejects_insecure_session_cookie():
    """生产环境 `COOKIE_SECURE=false` 必须是**启动失败**，不能只是一条警告（§9.1 / D24）。

    警告在生产日志里等于没发生，后果是会话令牌以明文走 HTTP —— 一次误部署就足够。
    """
    with pytest.raises(ValidationError) as excinfo:
        _settings(app_env="production", cookie_secure=False)
    assert "COOKIE_SECURE" in str(excinfo.value)


def test_production_accepts_secure_session_cookie():
    # 生产环境还有两条底线（Phase 14）：必须有数据库、CORS 必须是 https 公网地址。
    # 本条只关心 Cookie，把另外两项补成合法值。
    s = _settings(
        app_env="production",
        cookie_secure=True,
        database_url="postgresql+psycopg://wearmind:secret@localhost:5432/wearmind",
        cors_origins="https://wearmind.example.com",
    )
    assert s.cookie_secure is True


def test_development_defaults_to_insecure_cookie():
    """开发环境是 http://localhost，`Secure` 会让浏览器直接不存这个 Cookie。"""
    assert _settings().cookie_secure is False
