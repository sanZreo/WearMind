"""错误类的对外契约（§10 / §10.5，T5 抽取后的回归锁）。

**为什么这里写的是字面量而不是引用实现里的常量**：契约的意义就在于它不跟着实现走。
如果谁在抽取时"顺手优化"了文案、状态码或 `code`，本文件的断言必须红 ——
否则 §10.5 的 A2/A3 断言与前端映射会在无人察觉的情况下漂移。
"""

from __future__ import annotations

import uuid

import pytest
from app.core.errors import (
    AppError,
    CsrfTokenExpired,
    CsrfTokenInvalid,
    CsrfTokenMissing,
    EmailTaken,
    InvalidCredentials,
    OriginNotAllowed,
    TooManyAttempts,
)

BASE = "/api/v1/auth"
ORIGIN_HEADERS = {"Origin": "http://localhost:3000"}
#: 长度 22、不在弱口令黑名单里（与 test_auth_api.py 同值）
PASSWORD = "correct horse battery"

#: 错误响应体的固定四个键。少一个前端要改解析，多一个就是新的泄漏面。
ERROR_KEYS = {"code", "message", "details", "request_id"}


def _unique_email() -> str:
    return f"contract-{uuid.uuid4().hex[:12]}@example.com"


# ---------------------------------------------------------------------------
# 三个抽取类：与 T4 内联时的三要素逐字相同（D22）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc_type", "status", "code", "message"),
    [
        (InvalidCredentials, 401, "invalid_credentials", "邮箱或密码不正确"),
        (EmailTaken, 409, "email_taken", "该邮箱已注册"),
        (OriginNotAllowed, 403, "origin_not_allowed", "请求来源不被允许"),
    ],
    ids=["invalid_credentials", "email_taken", "origin_not_allowed"],
)
def test_extracted_errors_keep_the_t4_three_tuple(exc_type, status, code, message):
    exc = exc_type()

    assert isinstance(exc, AppError)
    assert exc.status_code == status
    assert exc.code == code
    assert exc.message == message
    # 三者都是 401/409/403，不该带任何响应头（只有会话失效的 401 才需要清 Cookie）
    assert exc.details is None
    assert exc.headers is None


def test_auth_service_builds_the_same_error_on_both_failure_paths():
    """两条失败路径共用 `_invalid_credentials()` 这一个构造点。

    抽类之前是"两处各写一份相同参数"（约定迟早漂移），抽类之后是"两处调同一个函数"。
    这条断言锁的是后者：同类型、同三要素。
    """
    from app.services.auth_service import _invalid_credentials

    first = _invalid_credentials()
    second = _invalid_credentials()

    assert type(first) is type(second) is InvalidCredentials
    assert (
        (first.code, first.status_code, first.message)
        == (
            second.code,
            second.status_code,
            second.message,
        )
        == ("invalid_credentials", 401, "邮箱或密码不正确")
    )


# ---------------------------------------------------------------------------
# 四个"只定义不实现"的类（T8a / T6 使用）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc_type", "status", "code"),
    [
        (CsrfTokenMissing, 403, "csrf_token_missing"),
        (CsrfTokenInvalid, 403, "csrf_token_invalid"),
        (CsrfTokenExpired, 403, "csrf_token_expired"),
        (TooManyAttempts, 429, "too_many_attempts"),
    ],
    ids=["missing", "invalid", "expired", "too_many"],
)
def test_csrf_and_rate_limit_codes_match_the_design_table(exc_type, status, code):
    exc = exc_type()

    assert isinstance(exc, AppError)
    assert exc.status_code == status
    assert exc.code == code
    assert exc.message  # 非空即可：文档只规定了 code 与状态码
    assert exc.details is None


def test_too_many_attempts_carries_retry_after_only_when_provided():
    """§10 要求 429 带 `Retry-After`。类只负责"怎么带上"，不负责算出该是多少。"""
    assert TooManyAttempts().headers is None
    assert TooManyAttempts(retry_after=30).headers == {"Retry-After": "30"}


# ---------------------------------------------------------------------------
# 端到端的响应形状：抽类之后必须与抽类之前完全一致
# ---------------------------------------------------------------------------


def _assert_error_shape(resp, *, code: str) -> None:
    assert resp.status_code in (401, 403, 409)
    error = resp.json()["error"]
    assert set(error) == ERROR_KEYS, f"错误响应体形状变了：{sorted(error)}"
    assert error["code"] == code
    assert error["details"] is None


def test_forbidden_response_shape_is_unchanged(api_client):
    resp = api_client.post(f"{BASE}/login", json={"email": _unique_email(), "password": PASSWORD})

    assert resp.status_code == 403
    _assert_error_shape(resp, code="origin_not_allowed")


def test_unauthorized_response_shape_is_unchanged(api_client):
    resp = api_client.post(
        f"{BASE}/login",
        json={"email": _unique_email(), "password": PASSWORD},
        headers=ORIGIN_HEADERS,
    )

    assert resp.status_code == 401
    _assert_error_shape(resp, code="invalid_credentials")


def test_conflict_response_shape_is_unchanged(api_client):
    email = _unique_email()
    payload = {"email": email, "password": PASSWORD}

    first = api_client.post(f"{BASE}/register", json=payload, headers=ORIGIN_HEADERS)
    assert first.status_code == 201

    second = api_client.post(f"{BASE}/register", json=payload, headers=ORIGIN_HEADERS)
    assert second.status_code == 409
    _assert_error_shape(second, code="email_taken")
