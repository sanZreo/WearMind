"""结构化审计事件的端点级验收（T9；§12 / §12.1）。

## 每条"没有泄漏"的断言都配一条阳性对照

`caplog` 抓到的是**未经脱敏**的 record（pytest 的 handler 不走 `RedactionFilter`），
因此这组用例检验的是第 1 层防线 —— **源头就没写**。只测第 2 层的话，
"源头写了、过滤器救了"会被判成通过，而那正是最该修的情况。

阳性对照在这组里是硬要求：
- 先断言 `event=auth.login.success` 这类**该出现的事件真的出现了**；
- 再断言密码 / 令牌 / 完整邮箱 / PHC 串**一个都没出现**。

没有前半句，"抓不到日志"会伪装成"没有泄漏" —— 这是日志类测试最常见的假绿。
"""

from __future__ import annotations

import logging
import time
import types
import uuid
from typing import get_type_hints

import pytest
from app.core import audit
from app.core.csrf import issue_csrf_token
from app.core.errors import AuthenticationRequired
from app.core.redact import email_fingerprint
from app.services import auth_service
from app.services.identity import resolve_user_context
from app.services.session_service import hash_session_token
from sqlalchemy import text

BASE = "/api/v1/auth"
ITEMS = "/api/v1/items"
ORIGIN_HEADERS = {"Origin": "http://localhost:3000"}
PASSWORD = "correct horse battery"
NEW_PASSWORD = "a totally different passphrase"
WRONG_PASSWORD = "wrong horse battery"
COOKIE = "wm_session"


def _email(prefix: str = "audit") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


def _register(client, email: str | None = None):
    return client.post(
        f"{BASE}/register",
        json={"email": email or _email(), "password": PASSWORD},
        headers=ORIGIN_HEADERS,
    )


def _login(client, email: str, password: str = PASSWORD):
    return client.post(
        f"{BASE}/login", json={"email": email, "password": password}, headers=ORIGIN_HEADERS
    )


def _csrf_headers(token: str) -> dict[str, str]:
    return {**ORIGIN_HEADERS, "X-CSRF-Token": token}


def _register_with_token(client, email: str | None = None) -> tuple[str, str]:
    """注册，返回 `(会话令牌, CSRF 令牌)`。**邮箱要显式传**，否则后续 `_login` 会用另一个地址。"""
    reg = _register(client, email)
    assert reg.status_code == 201, reg.text
    return client.cookies.get(COOKIE), reg.json()["csrf_token"]


# ---------------------------------------------------------------------------
# §12 的六个事件：阳性对照 + 无泄漏
# ---------------------------------------------------------------------------


def test_login_success_event_carries_fields_and_no_secrets(api_client, caplog):
    caplog.set_level(logging.DEBUG)
    email = _email()
    reg = _register(api_client, email)
    assert reg.status_code == 201
    raw_token = reg.cookies.get(COOKIE)

    assert _login(api_client, email).status_code == 200

    text = caplog.text
    # 阳性对照
    assert "event=auth.login.success" in text
    assert "user_public_id=" in text
    assert "session_id=" in text
    # 无泄漏
    assert email not in text
    assert PASSWORD not in text
    assert raw_token not in text
    assert hash_session_token(raw_token).hex() not in text


def test_login_failure_event_carries_reason_and_fingerprint(api_client, caplog):
    caplog.set_level(logging.DEBUG)
    email = _email()
    _register(api_client, email)

    assert _login(api_client, email, WRONG_PASSWORD).status_code == 401
    unknown = _email("nobody")
    assert _login(api_client, unknown, WRONG_PASSWORD).status_code == 401

    text = caplog.text
    assert "event=auth.login.failure" in text
    assert "reason=bad_password" in text
    assert "reason=no_identity" in text, "未知邮箱必须归到 no_identity（§12 的三个成因之一）"
    # 只留指纹：能把同一账号的多次失败串起来，又不足以还原邮箱
    assert f"email_fp={email_fingerprint(email)}" in text
    assert f"email_fp={email_fingerprint(unknown)}" in text
    assert email not in text
    assert unknown not in text
    assert WRONG_PASSWORD not in text


def test_rate_limited_login_is_recorded_as_a_login_failure(api_client, caplog):
    """§12 把"被限流拦下的尝试"归进 `auth.login.failure`（`reason=rate_limited`）。

    这条必须由**依赖**来记：路由根本不会执行，它无从知道这次被拦了。
    """
    caplog.set_level(logging.DEBUG)
    email = _email()
    _register(api_client, email)
    for _ in range(5):
        assert _login(api_client, email, WRONG_PASSWORD).status_code == 401
    caplog.clear()

    assert _login(api_client, email, PASSWORD).status_code == 429

    assert "event=auth.login.failure reason=rate_limited" in caplog.text


def test_logout_event_is_emitted_once_per_real_revocation(api_client, caplog):
    """幂等退出**不**重复记事件。

    ⚠️ 这条 HTTP 级用例只能证明"重复请求不会再冒出一条事件"，**不能**证明
    `if revoked:` 这个守卫有效 —— 会话一旦撤销，后续请求根本解析不出身份，
    `auth_service.logout` 连被调用的机会都没有。真正有区分力的那一格见
    `test_logout_event_requires_an_actual_revocation`（直接调服务两次）。
    """
    caplog.set_level(logging.DEBUG)
    token, csrf_token = _register_with_token(api_client)
    caplog.clear()

    assert api_client.post(f"{BASE}/logout", headers=_csrf_headers(csrf_token)).status_code == 204
    first = caplog.text.count("event=auth.logout")
    api_client.cookies.clear()
    api_client.cookies.set(COOKIE, token)
    assert api_client.post(f"{BASE}/logout", headers=ORIGIN_HEADERS).status_code == 204

    assert first == 1, "第一次退出必须记一条"
    assert caplog.text.count("event=auth.logout") == 1, "已撤销的会话再退出不该产生第二条事件"
    assert "session_id=" in caplog.text


def test_logout_event_requires_an_actual_revocation(api_client, db_session, caplog):
    """`rowcount == 0`（会话早已撤销）时**不得**记退出事件。

    这一格只能直接调服务来测：并发下两个请求同时退出，第二个必然拿到
    `rowcount == 0`，若它也记一条，审计里的退出次数就会多于真实会话数。

    变异实验（Round 23）：把服务里的 `if revoked:` 改成 `if True:`，
    只有这条用例会红 —— HTTP 级的那条抓不到，因为请求第二次就到不了服务层。
    """
    caplog.set_level(logging.DEBUG)
    token, _csrf = _register_with_token(api_client)
    row = db_session.execute(
        text("SELECT id, user_id FROM sessions WHERE token_hash = :h"),
        {"h": hash_session_token(token)},
    ).one()

    assert auth_service.logout(db_session, user_id=row.user_id, session_id=row.id) is True
    assert caplog.text.count("event=auth.logout") == 1

    caplog.clear()
    assert auth_service.logout(db_session, user_id=row.user_id, session_id=row.id) is False

    assert "event=auth.logout" not in caplog.text, "没有状态变更就不该有审计事件"


def test_deleting_another_session_records_logout_reason(api_client, db_session, caplog):
    """裁决（2026-10-27）：自删设备的撤销原因是 `logout`，不是 `admin`。

    `admin` 在 §6.3 的定义是"被管理员踢掉"；写错会把"用户自己收回旧设备"
    误导成"管理员介入过"。
    """
    caplog.set_level(logging.DEBUG)
    email = _email()
    old_token, _old_csrf = _register_with_token(api_client, email)
    relogin = _login(api_client, email)
    assert relogin.status_code == 200
    current_csrf = relogin.json()["csrf_token"]
    rows = api_client.get(f"{BASE}/sessions").json()
    target = next(row for row in rows if row["current"] is False)
    caplog.clear()

    resp = api_client.delete(f"{BASE}/sessions/{target['id']}", headers=_csrf_headers(current_csrf))

    assert resp.status_code == 204, resp.text
    # 字段顺序不写死（`log_event` 按调用方传参顺序输出）：三个片段分别断言
    assert "event=auth.session.revoked" in caplog.text
    assert f"session_id={target['id']}" in caplog.text
    assert "reason=logout" in caplog.text
    assert "reason=admin" not in caplog.text
    assert old_token  # 令牌值只用于说明"删除的是另一条会话"


def test_password_changed_event_carries_count_and_no_password(api_client, caplog):
    caplog.set_level(logging.DEBUG)
    email = _email()
    old_token, _old_csrf = _register_with_token(api_client, email)
    relogin = _login(api_client, email)
    assert relogin.status_code == 200
    caplog.clear()

    resp = api_client.post(
        f"{BASE}/password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=_csrf_headers(relogin.json()["csrf_token"]),
    )

    assert resp.status_code == 200, resp.text
    text = caplog.text
    assert "event=auth.password.changed" in text
    assert "revoked_sessions=1" in text
    assert "event=auth.session.revoked reason=password_change count=1" in text
    assert PASSWORD not in text
    assert NEW_PASSWORD not in text
    assert "$argon2" not in text
    assert old_token not in text


def test_user_deleted_event_shape(caplog):
    """`user.deleted` 在 Phase 3 **没有生产者**（没有 `/auth/delete-account`）。

    这条只验证 §12 表格的落点可发出、且字段里没有 PII ——
    不假装它已被某个端点触发。
    """
    caplog.set_level(logging.DEBUG)
    public_id = uuid.uuid4()

    audit.user_deleted(user_public_id=public_id, cascaded=3)

    assert f"event=user.deleted user_public_id={public_id} cascaded=3" in caplog.text


# ---------------------------------------------------------------------------
# 401 / 403：成因只进日志，响应保持统一
# ---------------------------------------------------------------------------


def _set_session_state(db_session, token: str, **columns: str) -> None:
    from sqlalchemy import text

    assignments = ", ".join(f"{name} = {expr}" for name, expr in columns.items())
    db_session.execute(
        text(f"UPDATE sessions SET {assignments} WHERE token_hash = :h"),
        {"h": hash_session_token(token)},
    )
    db_session.commit()


@pytest.mark.parametrize(
    ("mutation", "expected_reason"),
    [
        ({"revoked_at": "now()", "revoked_reason": "'logout'"}, "revoked"),
        ({"absolute_expires_at": "now() - interval '1 second'"}, "absolute_expired"),
        ({"last_seen_at": "now() - interval '8 days'"}, "idle_expired"),
    ],
)
def test_401_cause_is_logged_but_response_stays_uniform(
    api_client, db_session, caplog, mutation, expected_reason
):
    token, _csrf = _register_with_token(api_client)
    _set_session_state(db_session, token, **mutation)
    caplog.clear()

    resp = api_client.get(f"{BASE}/me")

    assert resp.status_code == 401
    error = resp.json()["error"]
    # 响应与其它成因**完全同形**（除 request_id）
    assert error["code"] == "authentication_required"
    assert error["message"] == "需要认证：未提供有效的用户身份"
    assert error["details"] is None
    # 成因只在日志里
    assert f"event=auth.session.rejected reason={expected_reason}" in caplog.text


def test_unknown_token_is_logged_as_unknown(api_client, caplog):
    caplog.set_level(logging.DEBUG)
    api_client.cookies.clear()
    api_client.cookies.set(COOKIE, "A" * 43)

    resp = api_client.get(f"{BASE}/me")

    assert resp.status_code == 401
    assert "event=auth.session.rejected reason=unknown" in caplog.text


def test_missing_cookie_is_logged_when_development_identity_is_off(db_session, monkeypatch, caplog):
    """无 Cookie 是一种**独立**成因，与"令牌无效"分开记 —— 排障时它指向配置/前端问题。

    这里直接调 `resolve_user_context`（它只用到 `request.cookies`），
    避免在测试体内 `create_app()`：那会调用 `setup_logging()` 清空 root handlers，
    把 pytest 的日志处理器一起清掉，于是"日志没抓到"会被误当成"没有泄漏"。
    """
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("DEV_USER_ENABLED", "false")
    request = types.SimpleNamespace(cookies={})

    with pytest.raises(AuthenticationRequired):
        resolve_user_context(request, db_session)

    assert "event=auth.context.missing reason=no_cookie" in caplog.text


@pytest.mark.parametrize(
    ("headers", "expected_reason"),
    [
        ({}, "missing"),
        ({"Origin": "http://evil.example.com"}, "not_in_whitelist"),
    ],
)
def test_origin_rejection_cause_is_logged(api_client, caplog, headers, expected_reason):
    """`Origin` 的值**不进日志**（客户端可控，写进去等于给日志注入开口）。"""
    caplog.set_level(logging.DEBUG)
    _register_with_token(api_client)
    caplog.clear()

    resp = api_client.post(f"{BASE}/logout", headers=headers)

    assert resp.status_code == 403
    assert "event=http.origin.rejected reason=" + expected_reason in caplog.text
    assert "evil.example.com" not in caplog.text


def test_csrf_missing_and_invalid_causes_are_logged(api_client, caplog):
    caplog.set_level(logging.DEBUG)
    _register_with_token(api_client)

    caplog.clear()
    assert (
        api_client.post(
            ITEMS, json={"name": "x", "category": "top"}, headers=ORIGIN_HEADERS
        ).status_code
        == 403
    )
    assert "event=http.csrf.rejected reason=missing" in caplog.text

    caplog.clear()
    bad = {"X-CSRF-Token": "not-a-token"}
    resp = api_client.post(
        ITEMS, json={"name": "x", "category": "top"}, headers={**ORIGIN_HEADERS, **bad}
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "csrf_token_invalid"
    assert "event=http.csrf.rejected reason=invalid" in caplog.text


def test_csrf_expired_cause_is_logged(api_client, caplog):
    token, _csrf = _register_with_token(api_client)
    # 用真实密钥签一个**13 小时前**的令牌：TTL 是 12 小时，因此必然过期。
    stale, _ttl = issue_csrf_token(hash_session_token(token), now=time.time() - 13 * 3600)
    caplog.set_level(logging.DEBUG)
    caplog.clear()

    resp = api_client.post(
        ITEMS,
        json={"name": "x", "category": "top"},
        headers={**ORIGIN_HEADERS, "X-CSRF-Token": stale},
    )

    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "csrf_token_expired"
    assert "event=http.csrf.rejected reason=expired" in caplog.text


# ---------------------------------------------------------------------------
# 访问日志不含任何敏感头的值
# ---------------------------------------------------------------------------


def test_access_log_never_contains_sensitive_header_values(api_client, caplog):
    """中间件只记 方法/路径/状态码/耗时。这条守住"顺手把 headers 打出来"的退化。"""
    caplog.set_level(logging.DEBUG)
    raw_token, csrf_token = _register_with_token(api_client)
    api_client.cookies.set(COOKIE, raw_token)
    caplog.clear()

    api_client.get(
        f"{BASE}/me",
        headers={
            "Authorization": "Bearer super-secret-value",
            "X-CSRF-Token": csrf_token,
            "X-Trace": "trace-value-not-secret",
        },
    )

    text = caplog.text
    # 阳性对照：访问日志确实写了这一次请求
    assert "GET /api/v1/auth/me -> 200" in text
    # 四个头的值一个都不许出现
    assert raw_token not in text
    assert csrf_token not in text
    assert "super-secret-value" not in text
    assert "trace-value-not-secret" not in text


# ---------------------------------------------------------------------------
# 结构性保证：签名里根本没有凭据参数
# ---------------------------------------------------------------------------


def test_audit_helpers_cannot_accept_raw_credentials():
    """比"记得别写"更强的保证：**收不了的参数写不进日志**。

    `login_failed` 是唯一收邮箱的函数，它内部立刻转成指纹 —— 因此它收的是
    "用来算指纹的输入"，不是"要写进日志的字段"。
    """
    forbidden = {
        "password",
        "new_password",
        "current_password",
        "token",
        "raw_token",
        "secret_hash",
    }
    functions = [
        audit.login_succeeded,
        audit.login_failed,
        audit.logged_out,
        audit.session_revoked,
        audit.password_changed,
        audit.user_deleted,
        audit.session_rejected,
        audit.origin_rejected,
        audit.csrf_rejected,
    ]

    for function in functions:
        hints = get_type_hints(function)
        assert not (forbidden & set(hints)), f"{function.__name__} 不该接受凭据参数"
