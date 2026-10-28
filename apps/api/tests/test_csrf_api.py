"""CSRF 与来源的端点级验收（T8a；§9.6 矩阵 / §19.2 窗口关闭 / CORS 收敛）。

## 这组用例最重要的两条

1. `test_items_write_without_csrf_header_is_forbidden` —— 它是 **§19.2 记录的
   "T4→T8a 之间 `/items` 写操作无保护窗口"被关闭的证据**。T7 之后任何人都能用
   会话 Cookie 驱动写操作，只有这条 403 才能证明那个窗口真的关上了。
2. `test_items_write_with_valid_csrf_succeeds` —— 光有 403 不够：如果所有写请求
   都被拒，第一条也会"通过"。必须同时证明合法令牌可用。

## 为什么 CSRF 头在开发身份下不需要

`api_client` 默认走开发身份（无会话）。§9.6 规则 2 把令牌限定在"**已解析出会话**"的
写请求上：没有会话就没有 `token_hash`，令牌无从绑定。用开发身份跑 `items` 写操作
只需要 `Origin` —— 这一格由 `test_development_identity_write_needs_origin_only` 钉住。
"""

from __future__ import annotations

import uuid

import pytest
from app.services.rate_limit import KeyKind, rate_limit_key

AUTH = "/api/v1/auth"
ITEMS = "/api/v1/items"
ORIGIN = "http://localhost:3000"
ORIGIN_HEADERS = {"Origin": ORIGIN}
PASSWORD = "correct horse battery"


def _email(prefix: str = "csrf") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


def _register(client, email: str | None = None):
    return client.post(
        f"{AUTH}/register",
        json={"email": email or _email(), "password": PASSWORD},
        headers=ORIGIN_HEADERS,
    )


def _error(resp) -> dict:
    return resp.json()["error"]


def _csrf_from_register(client) -> tuple[str, str]:
    """注册一个账号，返回 `(csrf_token, 会话 id)`。"""
    reg = _register(client)
    assert reg.status_code == 201, reg.text
    csrf_token = reg.json()["csrf_token"]
    rows = client.get(f"{AUTH}/sessions").json()
    return csrf_token, rows[0]["id"]


def _create_item(client, headers: dict[str, str]):
    return client.post(ITEMS, json={"name": "白衬衫", "category": "top"}, headers=headers)


# ---------------------------------------------------------------------------
# GET /auth/csrf
# ---------------------------------------------------------------------------


def test_csrf_endpoint_requires_a_session(api_client):
    """开发身份不是会话 → 401。令牌必须绑在某个 `token_hash` 上，没有会话就没有可绑的。"""
    api_client.cookies.clear()

    resp = api_client.get(f"{AUTH}/csrf")

    assert resp.status_code == 401
    assert _error(resp)["code"] == "authentication_required"


def test_csrf_endpoint_returns_a_token_and_forbids_caching(api_client):
    _register(api_client)

    resp = api_client.get(f"{AUTH}/csrf")

    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"csrf_token", "expires_in"}
    assert body["csrf_token"]
    assert body["expires_in"] == 12 * 60 * 60
    assert resp.headers["cache-control"] == "no-store", "令牌不能进共享缓存（§9.5）"


def test_csrf_endpoint_is_rate_limited_per_session(api_client):
    """§11.3：每会话每小时 60 次。用"预置配额"而不是真打 60 次请求 ——
    后者既慢又只能证明"打到第 61 次会 429"，证明不了它到底绑在哪个 key 上。"""
    _csrf_token, session_id = _csrf_from_register(api_client)
    limiter = api_client.app.state.rate_limiter
    key = rate_limit_key(KeyKind.csrf_session, session_id=session_id)
    for _ in range(60):
        limiter.allow(key)

    blocked = api_client.get(f"{AUTH}/csrf")

    assert blocked.status_code == 429
    assert _error(blocked)["code"] == "too_many_attempts"
    assert int(blocked.headers["retry-after"]) > 0


def test_csrf_endpoint_limit_is_per_session_not_global(api_client):
    """A 会话打满配额不影响 B 会话 —— 否则一个脚本能把所有人锁在门外。"""
    _token_a, session_a = _csrf_from_register(api_client)
    limiter = api_client.app.state.rate_limiter
    key_a = rate_limit_key(KeyKind.csrf_session, session_id=session_a)
    for _ in range(60):
        limiter.allow(key_a)

    email = api_client.get(f"{AUTH}/me").json()["email"]
    relogin = api_client.post(
        f"{AUTH}/login", json={"email": email, "password": PASSWORD}, headers=ORIGIN_HEADERS
    )
    assert relogin.status_code == 200

    assert api_client.get(f"{AUTH}/csrf").status_code == 200


# ---------------------------------------------------------------------------
# §19.2 窗口关闭：/items 写操作
# ---------------------------------------------------------------------------


def test_items_write_without_csrf_header_is_forbidden(api_client):
    """**窗口关闭的证据**：有会话、有合法 `Origin`，但缺 `X-CSRF-Token` → 403。"""
    _csrf_from_register(api_client)

    resp = _create_item(api_client, ORIGIN_HEADERS)

    assert resp.status_code == 403
    assert _error(resp)["code"] == "csrf_token_missing"

    listed = api_client.get(ITEMS).json()["items"]
    assert listed == [], "被 CSRF 拦下的请求不得产生任何写入"


def test_items_write_with_valid_csrf_succeeds(api_client):
    """合法令牌必须能用 —— 否则上面那条 403 可能只是"所有写都坏了"。"""
    csrf_token, _sid = _csrf_from_register(api_client)

    resp = _create_item(api_client, {**ORIGIN_HEADERS, "X-CSRF-Token": csrf_token})

    assert resp.status_code == 201, resp.text
    assert resp.json()["name"] == "白衬衫"


def test_items_write_with_a_token_from_another_session_is_forbidden(api_client):
    """会话绑定：A 的令牌配 B 的 Cookie → 403 `csrf_token_invalid`（§9.4 对照表）。"""
    token_a, _sid = _csrf_from_register(api_client)
    email = api_client.get(f"{AUTH}/me").json()["email"]
    relogin = api_client.post(
        f"{AUTH}/login", json={"email": email, "password": PASSWORD}, headers=ORIGIN_HEADERS
    )
    assert relogin.status_code == 200, "前置：新会话已签发（浏览器 Cookie 已切换）"

    resp = _create_item(api_client, {**ORIGIN_HEADERS, "X-CSRF-Token": token_a})

    assert resp.status_code == 403
    assert _error(resp)["code"] == "csrf_token_invalid"


@pytest.mark.parametrize("method", ["patch", "delete"])
def test_items_mutations_also_require_csrf(api_client, method):
    """PATCH / DELETE 与 POST 同等对待 —— 只保护 POST 是常见的漏法。"""
    _csrf_from_register(api_client)

    call = getattr(api_client, method)
    resp = call(
        f"{ITEMS}/1",
        headers=ORIGIN_HEADERS,
        **({"json": {"name": "x"}} if method == "patch" else {}),
    )

    assert resp.status_code == 403
    assert _error(resp)["code"] == "csrf_token_missing"


def test_login_token_works_for_items(api_client):
    """登录响应里的令牌必须立即可用（§9.4 第 4 行：省一次往返，也避开竞态）。"""
    email = _email()
    _register(api_client, email)
    login = api_client.post(
        f"{AUTH}/login", json={"email": email, "password": PASSWORD}, headers=ORIGIN_HEADERS
    )
    assert login.status_code == 200

    resp = _create_item(api_client, {**ORIGIN_HEADERS, "X-CSRF-Token": login.json()["csrf_token"]})

    assert resp.status_code == 201


def test_origin_is_checked_before_csrf(api_client):
    """缺 `Origin` 且缺令牌 → 403 `origin_not_allowed`（§7.3 的顺序：来源先于令牌）。"""
    _csrf_from_register(api_client)

    resp = _create_item(api_client, {})

    assert resp.status_code == 403
    assert _error(resp)["code"] == "origin_not_allowed"


def test_items_reads_need_neither_origin_nor_csrf(api_client):
    """§9.6 矩阵：GET 不要求 `Origin`、不要求令牌。"""
    _csrf_from_register(api_client)

    resp = api_client.get(ITEMS)

    assert resp.status_code == 200


def test_development_identity_write_needs_origin_only(api_client):
    """开发身份没有会话 → 不要求 CSRF（没有 `token_hash` 可绑），但 `Origin` 照旧必需。"""
    api_client.cookies.clear()

    without_origin = _create_item(api_client, {})
    assert without_origin.status_code == 403
    assert _error(without_origin)["code"] == "origin_not_allowed"

    with_origin = _create_item(api_client, ORIGIN_HEADERS)
    assert with_origin.status_code == 201, with_origin.text


# ---------------------------------------------------------------------------
# CORS 收敛（§9.2 / T8a 强制项）
# ---------------------------------------------------------------------------


def _preflight(client, requested_headers: str):
    return client.options(
        ITEMS,
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": requested_headers,
        },
    )


def test_preflight_allows_the_csrf_header(api_client):
    resp = _preflight(api_client, "content-type, x-csrf-token")

    assert resp.status_code == 200
    allowed = resp.headers["access-control-allow-headers"].lower()
    assert "content-type" in allowed
    assert "x-csrf-token" in allowed


def test_preflight_does_not_allow_arbitrary_headers(api_client):
    """`allow_headers=["*"]` 的回归锁：任意自定义头不得被放行。"""
    resp = _preflight(api_client, "x-evil-header")

    allowed = resp.headers.get("access-control-allow-headers", "").lower()
    assert "x-evil-header" not in allowed


def test_preflight_from_a_foreign_origin_is_rejected(api_client):
    resp = api_client.options(
        ITEMS,
        headers={
            "Origin": "http://evil.example.com",
            "Access-Control-Request-Method": "POST",
        },
    )

    assert "access-control-allow-origin" not in resp.headers


def test_normal_response_carries_vary_origin(api_client):
    """`Vary: Origin` 缺失时，共享缓存可能把 A 的响应发给 B（§9.2 现状偏差项）。"""
    resp = api_client.get(ITEMS)

    assert "origin" in resp.headers["vary"].lower()
