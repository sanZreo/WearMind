"""限流的端点级验收（T6；§11.4 的矩阵逐条落地）。

## 时钟

每个用例把 `app.state.rate_limiter` 换成一个**假时钟**驱动的实例：退避与窗口的推进
完全可控，测试里没有 `sleep`。`api_client` 每个用例新建一个 app，因此限流器也

## 边界（不写清楚就会被误读）

全部用例只在"单实例、单 worker"下成立（D12）。多 worker 时每个进程各有一份计数，
实际允许次数是配置值 × worker 数 —— **本文件不做该断言，也不声称覆盖**。

## 登录成功是否清零（2026-10-27 已裁决：清零）

Round 21 的任务说明要求"登录成功**不**清除账号的失败计数"，而 §11.2 的协议注释
与 §11.4 第 6 行两处都写着"登录成功 → 清零该账号的失败计数（否则改对密码后仍被
退避）"。两条互斥，**以设计文档为准**（Round 22 更正）：`login` 路由成功分支调用
`attempt.reset()`，用例 `test_successful_login_clears_the_failure_count` 锁死行为。
"""

from __future__ import annotations

import uuid

import pytest
from app.services.rate_limit import KeyKind, MemoryRateLimiter, rate_limit_key

BASE = "/api/v1/auth"
ORIGIN_HEADERS = {"Origin": "http://localhost:3000"}
PASSWORD = "correct horse battery"
WRONG_PASSWORD = "wrong horse battery"


class FakeClock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def api_client(api_client, clock: FakeClock):
    """在 `conftest.api_client` 之上装一个可控时钟的限流器。"""
    api_client.app.state.rate_limiter = MemoryRateLimiter(clock=clock)
    return api_client


def _email(prefix: str = "rl") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


def _register(client, email: str | None = None):
    return client.post(
        f"{BASE}/register",
        json={"email": email or _email(), "password": PASSWORD},
        headers=ORIGIN_HEADERS,
    )


def _login(client, email: str, password: str = WRONG_PASSWORD):
    return client.post(
        f"{BASE}/login",
        json={"email": email, "password": password},
        headers=ORIGIN_HEADERS,
    )


def _error(resp) -> dict:
    return resp.json()["error"]


def _body_without_request_id(resp) -> dict:
    payload = resp.json()
    payload["error"].pop("request_id", None)
    return payload


# ---------------------------------------------------------------------------
# §11.4 第 1–2 行：连续 5 次失败 → 第 6 次 429 + Retry-After
# ---------------------------------------------------------------------------


def test_sixth_attempt_after_five_failures_is_429(api_client) -> None:
    email = _email()
    assert _register(api_client, email).status_code == 201

    for _ in range(5):
        assert _login(api_client, email).status_code == 401

    blocked = _login(api_client, email)

    assert blocked.status_code == 429
    assert _error(blocked)["code"] == "too_many_attempts"
    retry_after = int(blocked.headers["retry-after"])
    assert 0 < retry_after <= 301, f"Retry-After 越界：{retry_after}"


def test_the_first_five_failures_are_indistinguishable(api_client) -> None:
    """前 5 次必须与"没有退避机制时"完全一样：不泄漏"还剩几次"。"""
    email = _email()
    _register(api_client, email)

    responses = [_login(api_client, email) for _ in range(5)]
    bodies = [_body_without_request_id(resp) for resp in responses]

    assert [resp.status_code for resp in responses] == [401] * 5
    assert all(body["error"]["code"] == "invalid_credentials" for body in bodies)
    assert bodies[0] == bodies[1] == bodies[2] == bodies[3] == bodies[4]
    # `request_id` 已被抹掉，剩下的只能是这三项 —— 多一个字段就是多一条线索
    assert set(bodies[0]["error"]) == {"code", "message", "details"}


def test_backoff_sequence_is_one_two_four_seconds(api_client, clock: FakeClock) -> None:
    """§11.4 第 2 行：+1s / +2s / +4s。

    失败计数直接写进限流器而不是先打 5 次失败：登录 IP 维度是 **10 次/分钟**，
    "5 次失败 + 3 次被拒 + 3 次再试" = 11 次，会在第 11 次撞上 IP 限流，
    把这条用例从"测退避序列"变成"测 IP 限流"。计数本身的正确性由
    `test_sixth_attempt_after_five_failures_is_429` 与单元测试覆盖。
    """
    email = _email()
    _register(api_client, email)
    limiter = api_client.app.state.rate_limiter
    key = rate_limit_key(KeyKind.login_account, email=email)
    for _ in range(5):
        limiter.record_failure(key)

    observed = []
    for _ in range(3):
        blocked = _login(api_client, email)
        assert blocked.status_code == 429
        observed.append(int(blocked.headers["retry-after"]))
        clock.advance(observed[-1])  # 等到可以再试
        assert _login(api_client, email).status_code == 401  # 再错一次 → 计数 +1

    assert observed == [1, 2, 4]


def test_backoff_expires_after_fifteen_quiet_minutes(api_client, clock: FakeClock) -> None:
    """§11.4 第 3 行：推进 901s 后恢复成 401（而不是继续 429）。"""
    email = _email()
    _register(api_client, email)
    for _ in range(5):
        _login(api_client, email)
    assert _login(api_client, email).status_code == 429

    clock.advance(901)

    assert _login(api_client, email).status_code == 401


# ---------------------------------------------------------------------------
# §11.4 第 4–5 行：IP 维度与注册维度
# ---------------------------------------------------------------------------


def test_ip_limit_applies_across_different_accounts(api_client) -> None:
    """同一 IP 一分钟内第 11 次 → 429（账号维度此时都只有 1 次失败）。"""
    statuses = [_login(api_client, _email()).status_code for _ in range(10)]

    assert statuses == [401] * 10
    assert _login(api_client, _email()).status_code == 429


def test_unknown_email_is_not_exempt_from_the_ip_limit(api_client) -> None:
    """§11.4 第 7 行：未注册邮箱同样被 IP 维度限流 → 429 不构成账号存在性信号。"""
    unknown = [_email("ghost") for _ in range(10)]
    for email in unknown:
        assert _login(api_client, email).status_code == 401

    blocked = _login(api_client, _email("ghost"))

    assert blocked.status_code == 429
    assert _error(blocked)["code"] == "too_many_attempts"


def test_register_is_limited_to_five_per_hour(api_client) -> None:
    """§11.4 第 5 行：即使邮箱都不同，第 6 次注册也是 429。"""
    for _ in range(5):
        assert _register(api_client).status_code == 201

    blocked = _register(api_client)

    assert blocked.status_code == 429
    assert _error(blocked)["code"] == "too_many_attempts"
    assert int(blocked.headers["retry-after"]) > 0


def test_global_ip_limit_covers_the_whole_api_surface(api_client) -> None:
    """§11.3 的"全局 300 次/分钟"挂在 `/api/v1` 整组上，`/health` 例外。

    用预置配额而不是真打 300 次请求：后者慢，而且只能证明"第 301 次会 429"，
    证明不了它到底挂在哪一层（路由组 vs 单个端点）。
    """
    limiter = api_client.app.state.rate_limiter
    key = rate_limit_key(KeyKind.global_ip, ip="testclient")
    for _ in range(300):
        limiter.allow(key)

    assert api_client.get(f"{BASE}/me").status_code == 429
    assert api_client.get("/api/v1/items").status_code == 429
    assert api_client.get("/health").status_code == 200, "运维探针不进全局限流"


# ---------------------------------------------------------------------------
# §11.4 第 6 行（与 §11.4 原文相反，见模块 docstring）
# ---------------------------------------------------------------------------


def test_successful_login_clears_the_failure_count(api_client) -> None:
    """§11.4 第 6 行：登录成功清零该账号的失败计数。

    为什么断言"成功后再错一次是 401"而不是"成功后再错 5 次才 429"：前者是**一次**
    请求就能二分的判据 —— 若没清零，此时计数仍在 5，这一次会直接 429。把额度全部
    耗尽再断言会撞上登录的 **IP 维度**（10 次/分钟），429 的成因就说不清了。

    同时用 `consecutive_failures` 直接读计数：它把这个用例与"IP 限流恰好放行"
    这类巧合区分开。
    """
    email = _email()
    _register(api_client, email)
    account_key = rate_limit_key(KeyKind.login_account, email=email)
    limiter = api_client.app.state.rate_limiter

    for _ in range(4):
        assert _login(api_client, email).status_code == 401
    assert limiter.consecutive_failures(account_key) == 4

    assert _login(api_client, email, PASSWORD).status_code == 200, "前置：正确口令应当成功"
    assert limiter.consecutive_failures(account_key) == 0, "登录成功必须清零该账号的失败计数"

    again = _login(api_client, email)

    assert again.status_code == 401, "清零后这一次只算第 1 次失败；未清零时这里会是 429"
    assert limiter.consecutive_failures(account_key) == 1


def test_successful_login_itself_is_never_blocked_below_the_threshold(api_client) -> None:
    """退避只挡"已经在退避中的账号"；正常用户偶尔输错两次仍能登录。"""
    email = _email()
    _register(api_client, email)
    assert _login(api_client, email).status_code == 401
    assert _login(api_client, email).status_code == 401

    assert _login(api_client, email, PASSWORD).status_code == 200


# ---------------------------------------------------------------------------
# §11.4 第 8 行：等时性不被破坏（用调用次数而不是墙钟时间）
# ---------------------------------------------------------------------------


def test_login_failure_paths_still_hash_exactly_once(api_client, monkeypatch) -> None:
    """限流接入不得改变"每个失败路径恰好一次 Argon2"的形态。

    不用真实耗时断言：那在 CI 上必然抖。改数**调用次数** —— 它是等时性的充分条件
    之一（两条路径各做一次同参数运算），而且完全确定。
    """
    from app.services import auth_service

    calls = {"verify": 0, "dummy": 0}
    real_verify = auth_service.verify_password
    real_dummy = auth_service.dummy_verify

    def spy_verify(password: str, phc: str):
        calls["verify"] += 1
        return real_verify(password, phc)

    def spy_dummy() -> None:
        calls["dummy"] += 1
        return real_dummy()

    monkeypatch.setattr(auth_service, "verify_password", spy_verify)
    monkeypatch.setattr(auth_service, "dummy_verify", spy_dummy)

    email = _email()
    _register(api_client, email)
    calls.update(verify=0, dummy=0)

    assert _login(api_client, email).status_code == 401  # 口令错 → verify
    assert calls == {"verify": 1, "dummy": 0}

    calls.update(verify=0, dummy=0)
    assert _login(api_client, _email("ghost")).status_code == 401  # 邮箱不存在 → dummy
    assert calls == {"verify": 0, "dummy": 1}
