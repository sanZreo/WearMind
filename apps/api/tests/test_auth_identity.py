"""T7 身份接入：会话优先、不回落、Cookie 名唯一、续期接线。

## 这组用例防的是什么

1. **有 Cookie 但无效时回落开发身份** —— 开发环境里"登录成功"、生产里 401，
   这类只在特定环境消失的差异几乎不可能被别的测试发现。
2. **两个 Cookie 名都认** —— 子域可用 `Domain=example.com` 覆盖无前缀名，
   `__Host-` 的加固当场归零。
3. **续期与 `Set-Cookie` 脱节** —— 库续了浏览器没续，用户 7 天后"随机掉线"。
4. **失效 Cookie 不被清除** —— 用户每次请求都带着同一个坏 Cookie。
"""

from __future__ import annotations

import re
import uuid

from app.core.config import get_settings
from app.services.session_service import hash_session_token
from sqlalchemy import text

BASE = "/api/v1/auth"
ORIGIN_HEADERS = {"Origin": "http://localhost:3000"}
PASSWORD = "correct horse battery"


def _email(prefix: str = "ident") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


def _register(client, email: str | None = None):
    return client.post(
        f"{BASE}/register",
        json={"email": email or _email(), "password": PASSWORD},
        headers=ORIGIN_HEADERS,
    )


def _cookie_name() -> str:
    """当前环境允许的那个名字（与实现同源：生产 `__Host-`，开发无前缀）。"""
    return "__Host-wm_session" if get_settings().cookie_secure else "wm_session"


# ---------------------------------------------------------------------------
# 会话优先 / 不回落
# ---------------------------------------------------------------------------


def test_session_identity_wins_over_development_identity(api_client):
    """`api_client` 默认开着 `DEV_USER_ENABLED=true`；注册后请求应来自**会话**。

    判定依据用邮箱：开发身份没有 `auth_identities` 行，`/auth/me` 的 `email`
    必然是 `null`；能看到刚注册的邮箱，就说明走的是会话分支。
    """
    email = _email()
    reg = _register(api_client, email)
    assert reg.status_code == 201

    me = api_client.get(f"{BASE}/me")

    assert me.status_code == 200
    assert me.json()["public_id"] == reg.json()["user"]["public_id"]
    assert me.json()["email"] == email


def test_invalid_cookie_never_falls_back_to_development_identity(api_client):
    """格式合法但不存在的令牌 → 401。

    这一条是本次改造最核心的安全性质：开发身份**只**在"完全没有 Cookie"时生效。
    若回落了，本地开发会看到"坏令牌也能登录"，而上线后同一个请求是 401。
    """
    api_client.cookies.set(_cookie_name(), "A" * 43)

    resp = api_client.get(f"{BASE}/me")

    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "authentication_required"


def test_empty_cookie_value_is_treated_as_a_present_cookie(api_client):
    """`wm_session=`（空值）也算"带了这个 Cookie" → 401，不是回落。

    判 `is not None` 而不是真值，正是为了这一格。空令牌本身也解析不出会话。
    """
    api_client.cookies.set(_cookie_name(), "")

    resp = api_client.get(f"{BASE}/me")

    assert resp.status_code == 401


def test_only_the_environment_cookie_name_is_accepted(api_client):
    """拿另一个环境的名字送有效令牌 → 不认。

    开发环境的合法名是 `wm_session`；把同一个令牌放进 `__Host-wm_session`
    必须**当没带 Cookie**（从而回落到开发身份，`email` 为 `null`）。
    "两个名字都认"会让子域种的同名 Cookie 覆盖 `__Host-` 那个。
    """
    reg = _register(api_client)
    assert reg.status_code == 201
    token = reg.cookies.get(_cookie_name())
    assert token

    api_client.cookies.clear()
    other_name = "wm_session" if _cookie_name() == "__Host-wm_session" else "__Host-wm_session"
    api_client.cookies.set(other_name, token)

    me = api_client.get(f"{BASE}/me")

    # 没有被当作会话 → 回落到开发身份 → 没有邮箱
    assert me.status_code == 200
    assert me.json()["email"] is None


def test_invalid_cookie_is_cleared_on_401(api_client):
    """401 必须顺手清掉失效 Cookie（§7.2），否则用户每次请求都带着同一个坏值。"""
    api_client.cookies.set(_cookie_name(), "B" * 43)

    resp = api_client.get(f"{BASE}/me")

    assert resp.status_code == 401
    set_cookie = resp.headers.get("set-cookie", "")
    assert _cookie_name() in set_cookie
    assert "Max-Age=0" in set_cookie
    assert "HttpOnly" in set_cookie


def test_401_without_cookie_does_not_send_a_clear_header(api_client, monkeypatch):
    """本来就没带 Cookie 的 401 不该附带清除头 —— 那是噪声。"""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DEV_USER_ENABLED", "false")
    monkeypatch.setenv("COOKIE_SECURE", "true")
    # Phase 14：生产环境还要求有数据库、CORS 是 https 公网地址，否则 Settings 构造期失败
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://wearmind:synthetic@localhost:5432/wm")
    monkeypatch.setenv("CORS_ORIGINS", "https://wearmind.example.com")
    api_client.cookies.clear()

    resp = api_client.get(f"{BASE}/me")

    assert resp.status_code == 401
    assert "set-cookie" not in resp.headers


# ---------------------------------------------------------------------------
# 续期接线（§7.2 的"一个动作、两个效果"）
# ---------------------------------------------------------------------------


def _age_session(db_session, token: str, *, minutes: int) -> None:
    """把该令牌对应会话的 `last_seen_at` 推到 `minutes` 分钟前。"""
    db_session.execute(
        text(
            "UPDATE sessions SET last_seen_at = now() - (:m * interval '1 minute')"
            " WHERE token_hash = :h"
        ),
        {"m": minutes, "h": hash_session_token(token)},
    )
    db_session.commit()


def test_stale_session_is_renewed_and_cookie_reissued(api_client, db_session):
    """超过 5 分钟阈值 → 续期命中 → **同一个令牌**重发，`Max-Age` 为 7 天。"""
    reg = _register(api_client)
    assert reg.status_code == 201
    token = reg.cookies.get(_cookie_name())
    _age_session(db_session, token, minutes=10)

    resp = api_client.get(f"{BASE}/me")

    assert resp.status_code == 200
    set_cookie = resp.headers.get("set-cookie", "")
    assert set_cookie, "续期命中却没有重发 Set-Cookie：库续了、浏览器没续"
    assert f"{_cookie_name()}={token}" in set_cookie, "续期必须沿用同一个令牌"
    assert "Max-Age=604800" in set_cookie


def test_fresh_session_does_not_reissue_cookie(api_client):
    """阈值内 → `rowcount == 0` → **不发** `Set-Cookie`（否则每个请求都是一次写放大）。"""
    reg = _register(api_client)
    assert reg.status_code == 201

    resp = api_client.get(f"{BASE}/me")

    assert resp.status_code == 200
    assert "set-cookie" not in resp.headers


def test_renewal_does_not_reissue_for_a_revoked_session(api_client, db_session):
    """已撤销的会话：解析阶段就 401，谈不上续期，更不该发 Cookie。"""
    reg = _register(api_client)
    token = reg.cookies.get(_cookie_name())
    db_session.execute(
        text(
            "UPDATE sessions SET revoked_at = now(), revoked_reason = 'logout' WHERE token_hash = :h"
        ),
        {"h": hash_session_token(token)},
    )
    db_session.commit()

    resp = api_client.get(f"{BASE}/me")

    assert resp.status_code == 401
    assert "Max-Age=604800" not in resp.headers.get("set-cookie", "")


def test_renewal_writes_once_per_window_across_many_requests(api_client, db_session):
    """§16.3 第 5 项：一个窗口内只续期一次 —— 首个越阈请求发 Cookie，之后 5 次都不发。

    ## 这条测什么、不测什么（边界写清楚，避免假绿）

    `api_client` 复用测试的 `db_session`，整个用例跑在**同一个事务**里，而 `now()`
    是事务时间、恒定不变。实测确认：在同一事务内重复 `UPDATE ... SET last_seen_at
    = now()` 既改不了值，也改不了 `xmin`（同一事务的所有写入共享同一个 xid）——
    因此**"每个请求都写一次库"在 HTTP 层根本观测不到**，用值比对或 `xmin` 比对
    写出来的断言都是空的。

    库层面的写放大由服务层用例负责，它们跑在真实提交的事务里：
    `test_session_renewal.py::test_skips_within_threshold`（刚写过 → 不写）与
    `test_just_inside_the_window_is_not_renewed`（4 分 59 秒 → 不写）。

    这里测的是只有这一层能测的另一半：**续期判定有没有真的接到响应上**。
    """
    reg = _register(api_client)
    token = reg.cookies.get(_cookie_name())
    _age_session(db_session, token, minutes=10)

    first = api_client.get(f"{BASE}/me")
    assert first.status_code == 200
    assert "set-cookie" in first.headers, "首个越阈请求应当续期并重发 Cookie"

    following = [api_client.get(f"{BASE}/me") for _ in range(5)]

    assert [resp.status_code for resp in following] == [200] * 5
    assert [resp.headers.get("set-cookie") for resp in following] == [None] * 5, (
        "同一窗口内的后续请求不得重发 Cookie（否则浏览器侧被无限续期）"
    )


def test_near_absolute_expiry_shrinks_the_reissued_max_age(api_client, db_session):
    """绝对期只剩 12 小时 → 重发的 `Max-Age` ≈ 43200，而不是 604800。

    纯函数的收缩行为在 `test_cookie_max_age.py` 已有断言；这一条补的是**接线**：
    依赖层必须把库里真实的 `absolute_expires_at` 交给 `refresh_session_cookie`。
    若它退回"用签发时刻算差值"（那份 30 天的常量），纯函数测试依然全绿，
    而线上会发出一个比会话长 29 天的 Cookie。

    允许秒级误差：`Max-Age` 由响应生成时刻计算，比 `now() + 12h` 晚几毫秒，
    `int()` 向下取整。区间取 [43200-10, 43200] 已足够严格 —— 任何"退回 7 天"
    或"用了错误时间"的改动都远在这个区间之外。
    """
    reg = _register(api_client)
    token = reg.cookies.get(_cookie_name())
    db_session.execute(
        text(
            "UPDATE sessions"
            "   SET last_seen_at = now() - interval '10 minutes',"
            "       absolute_expires_at = now() + interval '12 hours'"
            " WHERE token_hash = :h"
        ),
        {"h": hash_session_token(token)},
    )
    db_session.commit()

    resp = api_client.get(f"{BASE}/me")

    assert resp.status_code == 200
    set_cookie = resp.headers.get("set-cookie", "")
    assert set_cookie, "续期命中却没有重发 Cookie"
    match = re.search(r"Max-Age=(\d+)", set_cookie, re.IGNORECASE)
    assert match is not None, f"Set-Cookie 里没有 Max-Age：{set_cookie!r}"
    max_age = int(match.group(1))
    assert max_age != 604800
    assert 0 <= max_age <= 604800
    assert 43190 <= max_age <= 43200, f"Max-Age 未按绝对期剩余收缩：{max_age}"
