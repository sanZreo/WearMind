"""T7 的两个只读端点：`GET /auth/me` 与 `GET /auth/sessions`。

覆盖裁决 B-1~B-5：
- B-1 排序 `(last_seen_at DESC, id DESC)` + `LIMIT 50`；
- B-2 活跃判据与鉴权**同口径**（未撤销 + 未过绝对期 + 未空闲超时）；
- B-3 `current` 标记；
- B-4 **不**返回 `revoked_reason`；
- B-5 `/auth/me` 返回**完整**邮箱。

以及 §9.5 的 `Cache-Control: no-store` 与"只能看到自己的会话"。
"""

from __future__ import annotations

import uuid

import pytest
from app.services.session_service import hash_session_token
from sqlalchemy import select, text

BASE = "/api/v1/auth"
ORIGIN_HEADERS = {"Origin": "http://localhost:3000"}
PASSWORD = "correct horse battery"


def _email(prefix: str = "sess") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


def _register(client, email: str | None = None):
    return client.post(
        f"{BASE}/register",
        json={"email": email or _email(), "password": PASSWORD},
        headers=ORIGIN_HEADERS,
    )


def _sessions(client) -> list[dict]:
    resp = client.get(f"{BASE}/sessions")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _set_session_state(db_session, token: str, **columns: str) -> None:
    """把某条会话的列改成给定的 SQL 片段（例如 `last_seen_at="now() - interval '8 days'"`）。"""
    assignments = ", ".join(f"{name} = {expr}" for name, expr in columns.items())
    db_session.execute(
        text(f"UPDATE sessions SET {assignments} WHERE token_hash = :h"),
        {"h": hash_session_token(token)},
    )
    db_session.commit()


# ---------------------------------------------------------------------------
# GET /auth/me
# ---------------------------------------------------------------------------


def test_me_returns_the_full_email_and_no_extra_fields(api_client):
    """B-5：返回**完整**邮箱（本人看自己不需要脱敏），且不多带字段。

    Phase 16 增加 `role`：前端据此决定是否显示 `/admin` 入口。它只有两个取值
    且只描述**本人**，因此不构成对他人的信息泄漏；授权仍由每个管理端点独立校验。
    """
    email = _email()
    reg = _register(api_client, email)

    body = api_client.get(f"{BASE}/me").json()

    assert set(body) == {"public_id", "display_name", "email", "role"}
    assert body["role"] == "user"
    assert body["public_id"] == reg.json()["user"]["public_id"]
    assert body["email"] == email


def test_me_reports_null_email_for_development_identity(api_client):
    """开发身份没有注册记录 → `email` 为 `null`，不编造占位值。"""
    api_client.cookies.clear()

    body = api_client.get(f"{BASE}/me").json()

    assert body["email"] is None
    assert body["display_name"] is not None  # 开发用户有展示名


def test_me_is_not_cacheable(api_client):
    """§9.5：认证相关响应一律 `no-store`，否则共享缓存可能把 A 的资料发给 B。"""
    _register(api_client)

    resp = api_client.get(f"{BASE}/me")

    assert resp.headers["cache-control"] == "no-store"


# ---------------------------------------------------------------------------
# GET /auth/sessions
# ---------------------------------------------------------------------------


def test_sessions_lists_own_session_and_marks_it_current(api_client):
    """B-3：`current` 由服务端算（客户端读不到 HttpOnly Cookie）。"""
    _register(api_client)

    rows = _sessions(api_client)

    assert len(rows) == 1
    assert rows[0]["current"] is True


def test_sessions_never_exposes_revoked_reason(api_client):
    """B-4：列表里不含该字段 —— 它会告诉已控会话的攻击者管理员做了什么。"""
    _register(api_client)

    rows = _sessions(api_client)

    assert set(rows[0]) == {"id", "issued_at", "last_seen_at", "user_agent", "current"}


def test_sessions_are_ordered_by_last_seen_desc(api_client, db_session):
    """B-1：最近活跃在前。

    判定方式用 `current` 而不是比时间字符串：把旧会话的 `last_seen_at` 推到 1 小时前，
    若排序是倒序，当前（新）会话必然在**第一行**；若有人把 `desc()` 写成升序，
    `current` 会掉到第二行 —— 这条断言因此有区分力。
    """
    _register(api_client)
    older_token = api_client.cookies.get("wm_session")
    email = api_client.get(f"{BASE}/me").json()["email"]

    # 再登录一次 → 一条更新（更新）的会话，浏览器 Cookie 随之切换
    relogin = api_client.post(
        f"{BASE}/login",
        json={"email": email, "password": PASSWORD},
        headers=ORIGIN_HEADERS,
    )
    assert relogin.status_code == 200
    _set_session_state(db_session, older_token, last_seen_at="now() - interval '1 hour'")

    rows = _sessions(api_client)

    assert len(rows) == 2
    assert rows[0]["current"] is True, "排序反了：最新会话不在第一行"
    assert rows[1]["current"] is False


def test_sessions_endpoint_returns_exactly_fifty_when_more_are_active(api_client, db_session):
    """B-1 的**端点级**证据：60 条活跃会话 → 恰好 50 条。

    服务层的 `LIMIT 50` 已由 `test_list_active_sessions_is_capped_at_fifty` 覆盖，
    但那证明不了"路由把 limit 用对了"：把 `list_sessions` 里的调用改成 `limit=100`，
    服务层那条测试照样绿。

    ## 为什么请求前必须先把时间戳抹平

    端点进入路由之前先走 `resolve_user_context`，**陈旧**的当前会话会被续期，
    `last_seen_at` 被改写成 `now()` —— "所有会话时间戳相同"这个前提会在请求发出的
    一瞬间失效（`test_list_active_sessions_breaks_ties_by_id_desc` 的注释已记过）。

    这里把 60 条统一改成 `now() - 1 minute`：一条 UPDATE，语句内 `now()` 是常量，
    所以 60 个时间戳**逐微秒相同**；同时它落在 5 分钟节流窗口内，续期不会发生。

    ## 截断而不是过滤

    排序因此在 `id DESC` 上决胜，被截掉的正好是最早的 10 条 —— 当前会话也在其中
    （它是最先签发的那条）。这是 B-1"静默截断"的必然结果，不是缺陷：
    列表只保证"最近活跃的 50 条"，不保证包含当前设备。已记入报告，等产品裁决。
    """
    from app.models import User
    from app.services.session_service import issue

    email = _email()
    reg = _register(api_client, email)
    assert reg.status_code == 201

    user = db_session.execute(
        select(User).where(User.public_id == uuid.UUID(reg.json()["user"]["public_id"]))
    ).scalar_one()

    current_token = api_client.cookies.get("wm_session")
    current_id = db_session.execute(
        text("SELECT id FROM sessions WHERE token_hash = :h"),
        {"h": hash_session_token(current_token)},
    ).scalar_one()

    for _ in range(59):  # 1（注册）+ 59 = 60 条活跃会话
        issue(db_session, user_id=user.id)
    db_session.execute(
        text("UPDATE sessions SET last_seen_at = now() - interval '1 minute' WHERE user_id = :uid"),
        {"uid": user.id},
    )
    db_session.flush()

    all_ids = [
        row[0]
        for row in db_session.execute(
            text("SELECT id FROM sessions WHERE user_id = :uid"), {"uid": user.id}
        )
    ]
    assert len(all_ids) == 60, "前置：必须真的有 60 条活跃会话"

    rows = _sessions(api_client)

    assert len(rows) == 50, f"端点级上限失效：拿到 {len(rows)} 条"
    returned = [row["id"] for row in rows]
    # 时间戳全相同 → 期望顺序只剩 id 降序，这条断言把"截断方向"与"排序"一起钉住
    assert returned == sorted(all_ids, reverse=True)[:50]
    assert current_id == min(all_ids), "前置：注册签发的会话应当是最早的一条"
    assert current_id not in returned, "截断把当前会话切掉了 —— 这正是纯截断的后果"
    assert all(row["current"] is False for row in rows)


def _two_sessions(api_client) -> tuple[str, str]:
    """注册 + 再登录一次 → `(旧令牌, 新令牌)`，且浏览器 Cookie 已切到新令牌。

    测"失效的不出现"时必须用**非当前**的那条会话去改状态：若把当前会话本身
    撤销/过期，紧接着的请求会先 401（`resolve` 就拒绝了），根本走不到列表逻辑 ——
    那样测的是"401 生效"，不是"列表排除"。
    """
    _register(api_client)
    first_token = api_client.cookies.get("wm_session")
    email = api_client.get(f"{BASE}/me").json()["email"]

    relogin = api_client.post(
        f"{BASE}/login",
        json={"email": email, "password": PASSWORD},
        headers=ORIGIN_HEADERS,
    )
    assert relogin.status_code == 200
    return first_token, api_client.cookies.get("wm_session")


def test_sessions_excludes_revoked(api_client, db_session):
    """B-2：已撤销的不算"活跃"。"""
    old_token, _ = _two_sessions(api_client)
    _set_session_state(db_session, old_token, revoked_at="now()", revoked_reason="'logout'")

    rows = _sessions(api_client)

    assert len(rows) == 1
    assert rows[0]["current"] is True


def test_sessions_excludes_absolutely_expired(api_client, db_session):
    """B-2：已过绝对期但**尚未被 purge 清理**的行不得出现。

    这正是"只查 `revoked_at IS NULL` 不够"的那一格：这类行 `revoked_at` 是 NULL，
    但它一用就 401。列出来会让用户以为账号还有活跃设备。
    """
    old_token, _ = _two_sessions(api_client)
    _set_session_state(db_session, old_token, absolute_expires_at="now() - interval '1 second'")

    rows = _sessions(api_client)

    assert len(rows) == 1
    assert rows[0]["current"] is True


def test_sessions_excludes_idle_expired(api_client, db_session):
    """B-2：空闲超过 7 天（绝对期未到）同样不算活跃。"""
    old_token, _ = _two_sessions(api_client)
    _set_session_state(db_session, old_token, last_seen_at="now() - interval '8 days'")

    rows = _sessions(api_client)

    assert len(rows) == 1
    assert rows[0]["current"] is True


def test_sessions_are_scoped_to_the_caller(api_client, db_session):
    """只能看到自己的会话：另一个用户刚签发的会话不得出现。"""
    from app.models import User
    from app.services.session_service import issue

    _register(api_client)

    # 另一个用户 + 一条**同样活跃**的会话（同一个 db_session，因此确实在库里）
    other = User(display_name="someone else")
    db_session.add(other)
    db_session.flush()
    issue(db_session, user_id=other.id)
    db_session.flush()

    rows = _sessions(api_client)

    assert len(rows) == 1, f"串号了：看到了 {len(rows)} 条"
    assert rows[0]["current"] is True


def test_sessions_is_not_cacheable(api_client):
    _register(api_client)

    resp = api_client.get(f"{BASE}/sessions")

    assert resp.headers["cache-control"] == "no-store"


def test_sessions_requires_authentication(api_client, monkeypatch):
    """无有效会话 → 401（不是空列表）：空列表会让"没登录"看起来像"没有设备"。"""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DEV_USER_ENABLED", "false")
    monkeypatch.setenv("COOKIE_SECURE", "true")
    # Phase 14：生产环境还要求有数据库、CORS 是 https 公网地址，否则 Settings 构造期失败
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://wearmind:synthetic@localhost:5432/wm")
    monkeypatch.setenv("CORS_ORIGINS", "https://wearmind.example.com")
    api_client.cookies.clear()

    resp = api_client.get(f"{BASE}/sessions")

    assert resp.status_code == 401


def test_sessions_endpoint_write_verb_requires_origin(api_client):
    """`DELETE /auth/sessions/{id}` 自 T8b 起存在，但**必须**先过 `Origin`。

    这条脱胎于 T7 的 `test_sessions_endpoint_does_not_accept_a_write_verb`
    （当时断言 `404/405`，即"写端点在 T7 还不存在"）。T8b 落地后前半句已不成立，
    但**原意必须保留**：写动词不得以"没挂依赖"的方式可用。现在的判据是
    "缺 `Origin` → 403 而不是 405/204" —— 405 会说明端点不存在，204 会说明
    它被无保护地执行了，两者都不该出现。
    """
    _register(api_client)

    resp = api_client.delete(f"{BASE}/sessions/1")

    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "origin_not_allowed"


# ---------------------------------------------------------------------------
# §16.3 的最后一格：401 不得续期
# ---------------------------------------------------------------------------


def _last_seen(db_session, token: str):
    return db_session.execute(
        text("SELECT last_seen_at FROM sessions WHERE token_hash = :h"),
        {"h": hash_session_token(token)},
    ).scalar_one()


@pytest.mark.parametrize(
    "state",
    [
        # 前两格把 `last_seen_at` 拨到 30 分钟前：此时**如果**代码走了续期分支，
        # 值一定会前进 —— 否则"不续期"与"续期了但被 5 分钟节流"会给出同一个结果，
        # 断言就变成恒真，测不出 401 路径根本没调用续期。
        {
            "revoked_at": "now()",
            "revoked_reason": "'logout'",
            "last_seen_at": "now() - interval '30 minutes'",
        },
        {
            "absolute_expires_at": "now() - interval '1 second'",
            "last_seen_at": "now() - interval '30 minutes'",
        },
        # 空闲过期这一格不需要额外拨：它的 `last_seen_at` 本身就是 8 天前。
        {"last_seen_at": "now() - interval '8 days'"},
    ],
    ids=["revoked", "absolute_expired", "idle_expired"],
)
def test_a_401_does_not_advance_last_seen_at(api_client, db_session, state):
    """§16.1 / §16.3 的最后一格：被拒绝的请求**不得**续期，`last_seen_at` 逐字节不变。

    这条在 T7 验收时只能算"间接证据"（只断言了 401 且响应里没有续期用的
    `Max-Age=604800`）。间接的含义是：响应的头可以丢，库里的写却已经发生
    —— §16.3 的 CSRF 那一格就是这种形态（F1）。所以这里直接读库比对值。
    """
    _register(api_client)
    token = api_client.cookies.get("wm_session")
    assert token, "前置：注册必须签发 Cookie"

    _set_session_state(db_session, token, **state)
    before = _last_seen(db_session, token)

    resp = api_client.get(f"{BASE}/me")

    assert resp.status_code == 401
    assert _last_seen(db_session, token) == before, "401 的请求不得续期（last_seen_at 前进了）"
    # 401 仍要清 Cookie（§7.2）—— 清 Cookie 与续期是两件事，前者必须保留
    assert "max-age=0" in resp.headers.get("set-cookie", "").lower()
