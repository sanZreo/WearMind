"""T8b 三个写端点的端点级验收（§7.1 / §9.6 / §10 / §16.1）。

## 这组用例各自防的是什么

| 用例 | 防的回归 |
|---|---|
| `test_logout_revokes_…` | 退出只清 Cookie 不撤会话 —— 令牌还能用，等于"退出"是假的 |
| `test_logout_without_a_session_…` | 把幂等 204 写成 401 —— 客户端"退出"会报错，用户以为自己没退成 |
| `test_logout_with_session_requires_csrf` | 退出漏挂 CSRF —— 跨站可以让受害者掉线（拒绝服务，且掩盖真实入侵） |
| `test_delete_…_is_404` | 把别人的会话报成 403 —— 403/404 的差别就是一个 `sessions.id` 枚举器 |
| `test_password_change_keeps_current_session_…` | 改密把当前设备也踢掉（用户以为改密失败）／或谁都没踢（被盗账号收不回来） |
| `test_password_change_…_wrong_current_password` | 不校验当前密码 —— 拿到会话就能永久接管账号 |
| `test_password_change_…_weak_new` | 绕过 §8 的口令策略 |

## 为什么"当前会话保留"必须用**两条真实会话**来证

一条会话时，"当前保留"与"全都保留"无法区分；把别的会话都删掉再断言"我还活着"
也不够 —— 那证明的是 `revoke_others` 没删到人。下面的用例注册一次、再登录一次，
手上同时握着两条真实令牌，逐条断言哪条活、哪条死。
"""

from __future__ import annotations

import uuid

from app.services.session_service import hash_session_token, issue
from sqlalchemy import text

from tests.factories import make_user

AUTH = "/api/v1/auth"
ORIGIN_HEADERS = {"Origin": "http://localhost:3000"}
PASSWORD = "correct horse battery"
NEW_PASSWORD = "a totally different passphrase"
WRONG_PASSWORD = "wrong horse battery"
COOKIE = "wm_session"


def _email(prefix: str = "w") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


def _register(client, email: str | None = None):
    return client.post(
        f"{AUTH}/register",
        json={"email": email or _email(), "password": PASSWORD},
        headers=ORIGIN_HEADERS,
    )


def _login(client, email: str, password: str = PASSWORD):
    return client.post(
        f"{AUTH}/login", json={"email": email, "password": password}, headers=ORIGIN_HEADERS
    )


def _csrf_headers(csrf_token: str) -> dict[str, str]:
    return {**ORIGIN_HEADERS, "X-CSRF-Token": csrf_token}


def _error(resp) -> dict:
    return resp.json()["error"]


def _row(db_session, token: str):
    """直接读库里的撤销状态（不经 ORM 身份映射，避免读到缓存值）。"""
    return db_session.execute(
        text("SELECT id, revoked_at, revoked_reason FROM sessions WHERE token_hash = :h"),
        {"h": hash_session_token(token)},
    ).one()


def _sessions(client) -> list[dict]:
    resp = client.get(f"{AUTH}/sessions")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _use_token(client, token: str) -> None:
    """把客户端的会话 Cookie 换成指定令牌。

    **必须先 `clear()` 再 `set()`**：服务端下发的 Cookie 带 domain（`testclient`），
    而 `cookies.set()` 造出来的是无 domain 的一条 —— 两者同名共存时，请求可能带上
    另一条，于是"换成旧令牌"这一步静默失效，断言就变成了在测当前会话。
    """
    client.cookies.clear()
    client.cookies.set(COOKIE, token)


def _register_and_get_token(client, email: str | None = None) -> tuple[str, str]:
    """注册，返回 `(会话令牌原文, CSRF 令牌)`。"""
    reg = _register(client, email)
    assert reg.status_code == 201, reg.text
    token = client.cookies.get(COOKIE)
    assert token, "注册必须下发会话 Cookie"
    return token, reg.json()["csrf_token"]


# ---------------------------------------------------------------------------
# POST /auth/logout
# ---------------------------------------------------------------------------


def test_logout_revokes_the_current_session_and_clears_the_cookie(api_client, db_session):
    token, csrf_token = _register_and_get_token(api_client)

    resp = api_client.post(f"{AUTH}/logout", headers=_csrf_headers(csrf_token))

    assert resp.status_code == 204, resp.text
    assert resp.content == b"", "204 不得带响应体"

    assert resp.headers["cache-control"] == "no-store", "认证响应不进共享缓存（§9.5）"
    set_cookie = resp.headers["set-cookie"]
    assert COOKIE in set_cookie
    assert "max-age=0" in set_cookie.lower(), "清除必须下发 Max-Age=0（§7.2 的退出清除路径）"

    row = _row(db_session, token)
    assert row.revoked_at is not None, "退出必须真的撤销会话，不能只清 Cookie"
    assert row.revoked_reason == "logout"

    # 同一令牌再请求 → 401（令牌已无效，不是"浏览器没 Cookie 了"）
    _use_token(api_client, token)
    assert api_client.get(f"{AUTH}/me").status_code == 401


def test_logout_without_a_session_returns_204(api_client):
    """幂等：没有会话也 204，且**不需要** CSRF 令牌（§9.6 那一格）。"""
    api_client.cookies.clear()

    resp = api_client.post(f"{AUTH}/logout", headers=ORIGIN_HEADERS)

    assert resp.status_code == 204, resp.text
    assert "max-age=0" in resp.headers["set-cookie"].lower(), "没有会话也顺手清一次 Cookie"


def test_logout_twice_returns_204(api_client):
    """第二次退出：会话已撤销 → 解析不出身份 → 仍 204（不 401、不 500）。"""
    token, csrf_token = _register_and_get_token(api_client)
    assert api_client.post(f"{AUTH}/logout", headers=_csrf_headers(csrf_token)).status_code == 204

    _use_token(api_client, token)
    second = api_client.post(f"{AUTH}/logout", headers=ORIGIN_HEADERS)

    assert second.status_code == 204, second.text


def test_logout_requires_origin(api_client):
    _register_and_get_token(api_client)

    resp = api_client.post(f"{AUTH}/logout")

    assert resp.status_code == 403
    assert _error(resp)["code"] == "origin_not_allowed"


def test_logout_with_a_session_requires_csrf(api_client, db_session):
    """有会话时缺令牌 → 403，且**会话没有被撤销**（被拦下的请求不得产生副作用）。"""
    token, _csrf = _register_and_get_token(api_client)

    resp = api_client.post(f"{AUTH}/logout", headers=ORIGIN_HEADERS)

    assert resp.status_code == 403
    assert _error(resp)["code"] == "csrf_token_missing"
    assert _row(db_session, token).revoked_at is None


def _backdate(db_session, token: str, offset: str) -> None:
    """把该会话的 `last_seen_at` 拨回（`offset` 是 SQL 片段，例如 `30 minutes`）。"""
    db_session.execute(
        text(
            f"UPDATE sessions SET last_seen_at = now() - interval '{offset}' WHERE token_hash = :h"
        ),
        {"h": hash_session_token(token)},
    )
    db_session.flush()


def _last_seen(db_session, token: str) -> object:
    return db_session.execute(
        text("SELECT last_seen_at FROM sessions WHERE token_hash = :h"),
        {"h": hash_session_token(token)},
    ).scalar_one()


def test_a_csrf_rejected_write_still_renews_the_session(api_client, db_session):
    """§16.3 的那一格（T8a 之后必须补）：CSRF 失败时"续期了没有、发没发 Cookie"。

    ## 实测（T10）—— 与 §16.3 的期望**不一致**，已记入报告 F1

    | 断言 | §16.3 的期望 | 实测 |
    |---|---|---|
    | 响应不带 `Set-Cookie` | 不带 | ✅ 不带 |
    | `last_seen_at` 不变 | 不变 | ❌ **前进了**（30 分钟前 → 现在） |

    成因是依赖顺序：续期在 `get_user_context` 里，而 `require_csrf(request, ctx)`
    的 `ctx` 正是它的产物 —— 身份解析（含续期）必然先于 CSRF 校验执行。
    403 之所以不带 `Set-Cookie`，是因为异常处理器另造了一个响应，依赖里写进
    `Response` 的续期头随之丢弃：**副作用已经落库，只是没告诉浏览器**。

    ## 为什么这条用例断言"实际行为"而不是"文档期望"

    §7.2 的原文是"每个通过**身份解析**的请求都尝试续期（含 GET）"，而被 CSRF 拦下的
    请求确实通过了身份解析。要满足 §16.3 就得把续期挪到 CSRF 之后，那会同时打破
    §7.2 与 §15.1 的 A 方案（续期是解析阶段唯一的写入点，位置不能拆）。

    所以这里钉住**当前**契约并显式标注冲突，等人工裁决「改文档还是改代码」——
    与 `test_list_active_sessions_rejects_a_non_positive_limit` 记录 D29 的写法一致。
    """
    token, _csrf = _register_and_get_token(api_client)
    _backdate(db_session, token, "30 minutes")
    before = _last_seen(db_session, token)

    # 用 `DELETE /auth/sessions/{id}`（走 `UserContextDep`，即会续期的那条依赖），
    # 而不是 `POST /auth/logout`：后者用的是 `OptionalContextDep`，刻意不续期。
    resp = api_client.delete(f"{AUTH}/sessions/999", headers=ORIGIN_HEADERS)

    assert resp.status_code == 403
    assert _error(resp)["code"] == "csrf_token_missing"
    assert "set-cookie" not in resp.headers, "403 不得携带续期 Cookie"
    assert _last_seen(db_session, token) > before, (
        "本条钉住的是实际行为：续期已于身份解析阶段落库（见 docstring 与报告 F1）"
    )


def test_a_csrf_rejected_logout_does_not_renew_the_session(api_client, db_session):
    """上一条的**阴性对照**：同样的 403，`POST /auth/logout` 却一次都不写。

    两者唯一的差别是依赖选择 —— logout 用 `get_optional_user_context`（明确不续期），
    删会话用 `get_user_context`（续期）。没有这一条，上一条的
    `last_seen_at > before` 就无法排除"403 路径上有别的什么顺手写了库"。
    """
    token, _csrf = _register_and_get_token(api_client)
    _backdate(db_session, token, "30 minutes")
    before = _last_seen(db_session, token)

    resp = api_client.post(f"{AUTH}/logout", headers=ORIGIN_HEADERS)

    assert resp.status_code == 403
    assert _error(resp)["code"] == "csrf_token_missing"
    assert _row(db_session, token).revoked_at is None, "被拦下的退出不得撤销会话"
    assert _last_seen(db_session, token) == before, "logout 的解析路径不续期"


# ---------------------------------------------------------------------------
# DELETE /auth/sessions/{id}
# ---------------------------------------------------------------------------


def _two_sessions(client) -> tuple[str, str, str]:
    """注册一条、再登录一条。返回 `(旧令牌, 当前令牌, 当前 CSRF 令牌)`。"""
    email = _email()
    old_token, _old_csrf = _register_and_get_token(client, email)
    relogin = _login(client, email)
    assert relogin.status_code == 200, relogin.text
    current_token = client.cookies.get(COOKIE)
    assert current_token and current_token != old_token
    return old_token, current_token, relogin.json()["csrf_token"]


def test_delete_revokes_another_of_my_sessions(api_client, db_session):
    old_token, _current_token, csrf_token = _two_sessions(api_client)
    rows = _sessions(api_client)
    assert len(rows) == 2, "前置：手上应有两条活跃会话"
    target = next(row for row in rows if row["current"] is False)

    resp = api_client.delete(f"{AUTH}/sessions/{target['id']}", headers=_csrf_headers(csrf_token))

    assert resp.status_code == 204, resp.text
    assert resp.headers["cache-control"] == "no-store"
    row = _row(db_session, old_token)
    assert row.revoked_at is not None
    assert [item["id"] for item in _sessions(api_client)] == [
        item["id"] for item in rows if item["current"] is True
    ]


def test_delete_someone_elses_session_is_404(api_client, db_session):
    """他人的会话 → **404**（不是 403：403 会确认这个 id 存在）。"""
    _token, _current, csrf_token = _two_sessions(api_client)

    stranger = make_user(db_session, "别人的账号")
    stranger_session = issue(db_session, user_id=stranger.id)
    db_session.flush()
    stranger_id = _row(db_session, stranger_session.raw_token).id

    resp = api_client.delete(f"{AUTH}/sessions/{stranger_id}", headers=_csrf_headers(csrf_token))

    assert resp.status_code == 404
    assert _error(resp)["code"] == "not_found"
    assert _row(db_session, stranger_session.raw_token).revoked_at is None, (
        "越权请求不得撤销任何东西"
    )


def test_delete_a_nonexistent_session_is_the_same_404(api_client):
    """ "不存在"与"不是你的"必须**同形**，否则两者之差就是一个 id 枚举器。"""
    _token, _current, csrf_token = _two_sessions(api_client)

    resp = api_client.delete(f"{AUTH}/sessions/99999999", headers=_csrf_headers(csrf_token))

    assert resp.status_code == 404
    assert _error(resp)["code"] == "not_found"


def test_delete_cannot_be_replayed(api_client):
    """已撤销的会话再删一次 → 404（条件 UPDATE 命中 0 行），不是 204。"""
    _token, _current, csrf_token = _two_sessions(api_client)
    target = next(row for row in _sessions(api_client) if row["current"] is False)
    first = api_client.delete(f"{AUTH}/sessions/{target['id']}", headers=_csrf_headers(csrf_token))
    assert first.status_code == 204

    second = api_client.delete(f"{AUTH}/sessions/{target['id']}", headers=_csrf_headers(csrf_token))

    assert second.status_code == 404


def test_delete_requires_csrf(api_client, db_session):
    old_token, _current, _csrf = _two_sessions(api_client)
    target = next(row for row in _sessions(api_client) if row["current"] is False)

    resp = api_client.delete(f"{AUTH}/sessions/{target['id']}", headers=ORIGIN_HEADERS)

    assert resp.status_code == 403
    assert _error(resp)["code"] == "csrf_token_missing"
    assert _row(db_session, old_token).revoked_at is None


def test_delete_requires_origin(api_client):
    _two_sessions(api_client)
    target = next(row for row in _sessions(api_client) if row["current"] is False)

    resp = api_client.delete(f"{AUTH}/sessions/{target['id']}")

    assert resp.status_code == 403
    assert _error(resp)["code"] == "origin_not_allowed"


# ---------------------------------------------------------------------------
# POST /auth/password
# ---------------------------------------------------------------------------


def _change_password(client, csrf_token: str, current: str = PASSWORD, new: str = NEW_PASSWORD):
    return client.post(
        f"{AUTH}/password",
        json={"current_password": current, "new_password": new},
        headers=_csrf_headers(csrf_token),
    )


def test_password_change_keeps_the_current_session_and_revokes_the_others(api_client, db_session):
    """§16.1 的核心验收：其他会话 401、当前会话 200。"""
    old_token, current_token, csrf_token = _two_sessions(api_client)

    resp = _change_password(api_client, csrf_token)

    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json() == {"revoked_sessions": 1}, "只应踢掉那一条旧会话"

    assert _row(db_session, current_token).revoked_at is None, "当前会话必须保留"
    old_row = _row(db_session, old_token)
    assert old_row.revoked_at is not None
    assert old_row.revoked_reason == "password_change"

    assert api_client.get(f"{AUTH}/me").status_code == 200, "当前设备不该被踢下线"

    _use_token(api_client, old_token)
    assert api_client.get(f"{AUTH}/me").status_code == 401, "其他设备必须失效"


def test_password_change_actually_changes_the_password(api_client):
    email = _email()
    reg = _register(api_client, email)
    assert reg.status_code == 201
    csrf_token = reg.json()["csrf_token"]

    assert _change_password(api_client, csrf_token).status_code == 200

    assert _login(api_client, email, PASSWORD).status_code == 401, "旧口令必须失效"
    assert _login(api_client, email, NEW_PASSWORD).status_code == 200, "新口令必须可用"


def test_password_change_rejects_a_wrong_current_password(api_client, db_session):
    old_token, current_token, csrf_token = _two_sessions(api_client)

    resp = _change_password(api_client, csrf_token, current=WRONG_PASSWORD)

    assert resp.status_code == 401
    assert _error(resp)["code"] == "invalid_credentials"
    assert _row(db_session, current_token).revoked_at is None
    assert _row(db_session, old_token).revoked_at is None, "失败的改密不得踢掉任何会话"


def test_password_change_rejects_a_weak_new_password(api_client, db_session):
    _token, current_token, csrf_token = _two_sessions(api_client)

    resp = _change_password(api_client, csrf_token, new="short")

    assert resp.status_code == 422
    assert _error(resp)["code"] == "validation_error"
    assert _row(db_session, current_token).revoked_at is None


def test_password_change_requires_csrf(api_client):
    _token, _current, _csrf = _two_sessions(api_client)

    resp = api_client.post(
        f"{AUTH}/password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=ORIGIN_HEADERS,
    )

    assert resp.status_code == 403
    assert _error(resp)["code"] == "csrf_token_missing"


def test_password_change_requires_origin(api_client):
    _token, _current, csrf_token = _two_sessions(api_client)

    resp = api_client.post(
        f"{AUTH}/password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers={"X-CSRF-Token": csrf_token},
    )

    assert resp.status_code == 403
    assert _error(resp)["code"] == "origin_not_allowed"


# ---------------------------------------------------------------------------
# "需要会话"的两格（§9.6）：开发身份不是会话
# ---------------------------------------------------------------------------


def test_password_change_requires_a_session_not_just_an_identity(api_client):
    """开发身份（`DEV_USER_ENABLED`，无会话）→ 401，而不是"没有口令的 401"。

    这一格防的是"没有登录也能改密"这种开发环境特有的路径被当成真实能力。
    """
    api_client.cookies.clear()

    resp = api_client.post(
        f"{AUTH}/password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=ORIGIN_HEADERS,
    )

    assert resp.status_code == 401
    assert _error(resp)["code"] == "authentication_required"


def test_delete_session_requires_a_session_not_just_an_identity(api_client):
    api_client.cookies.clear()

    resp = api_client.delete(f"{AUTH}/sessions/1", headers=ORIGIN_HEADERS)

    assert resp.status_code == 401
    assert _error(resp)["code"] == "authentication_required"
