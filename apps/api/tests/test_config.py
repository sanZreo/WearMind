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
    s = _settings(app_env="production", cookie_secure=True)
    assert s.cookie_secure is True


def test_development_defaults_to_insecure_cookie():
    """开发环境是 http://localhost，`Secure` 会让浏览器直接不存这个 Cookie。"""
    assert _settings().cookie_secure is False
