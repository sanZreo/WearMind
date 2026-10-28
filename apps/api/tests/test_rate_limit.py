"""限流器单元测试（T6；§11.2–§11.4）。

## 为什么全部用假时钟

退避与滑动窗口的判定都是"相对时间"的比较。用真实时钟就只能 `sleep` —— 测试慢、
在 CI 上还会抖（同样的断言有时绿有时红），而且**根本测不出边界**：想断言"第 5 次
失败后正好等 1 秒"，真实时钟给不了这个精度。

## 边界（写在这里，避免误读）

本模块测的是 `MemoryRateLimiter` 的**进程内**行为。多 worker 下每个进程各有一份计数，
实际允许次数是配置值 × worker 数 —— **这一层测不了，也不假装测**（D12：Phase 3 按
单实例、单 worker 验收）。
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from app.core.errors import ConfigurationError
from app.services.rate_limit import (
    BACKOFF_CAP_SECONDS,
    CSRF_SESSION_POLICY,
    FAILURE_RESET_SECONDS,
    GLOBAL_IP_POLICY,
    LOGIN_FAILURE_THRESHOLD,
    LOGIN_IP_POLICY,
    REGISTER_IP_POLICY,
    KeyKind,
    MemoryRateLimiter,
    policy_for,
    rate_limit_key,
)


class FakeClock:
    """可推进的假时钟（秒）。"""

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
def limiter(clock: FakeClock) -> MemoryRateLimiter:
    return MemoryRateLimiter(clock=clock)


# ---------------------------------------------------------------------------
# 滑动窗口
# ---------------------------------------------------------------------------


def test_hit_allows_up_to_the_limit_then_denies(limiter: MemoryRateLimiter) -> None:
    key = "probe:window"

    decisions = [limiter.hit(key, limit=3, window=timedelta(minutes=1)) for _ in range(3)]
    denied = limiter.hit(key, limit=3, window=timedelta(minutes=1))

    assert [d.allowed for d in decisions] == [True, True, True]
    assert [d.remaining for d in decisions] == [2, 1, 0]
    assert denied.allowed is False
    assert denied.retry_after > 0, "被拒绝时必须给出等待秒数，否则客户端会立刻重试"


def test_window_slides(limiter: MemoryRateLimiter, clock: FakeClock) -> None:
    """窗口滑过后配额恢复 —— 否则限流就退化成"永久封禁"。"""
    key = "probe:slide"
    for _ in range(3):
        limiter.hit(key, limit=3, window=timedelta(minutes=1))
    assert limiter.hit(key, limit=3, window=timedelta(minutes=1)).allowed is False

    clock.advance(61)

    assert limiter.hit(key, limit=3, window=timedelta(minutes=1)).allowed is True


def test_retry_after_shrinks_as_time_passes(limiter: MemoryRateLimiter, clock: FakeClock) -> None:
    """`retry_after` 必须随剩余时间收缩，而不是每次都返回整个窗口。"""
    key = "probe:retry"
    for _ in range(2):
        limiter.hit(key, limit=2, window=timedelta(seconds=60))

    first = limiter.hit(key, limit=2, window=timedelta(seconds=60)).retry_after
    clock.advance(40)
    second = limiter.hit(key, limit=2, window=timedelta(seconds=60)).retry_after

    assert first == 60
    assert second == 20


def test_keys_are_isolated(limiter: MemoryRateLimiter) -> None:
    """一个 key 用满不影响另一个 —— 否则"一个账号被打满"会连坐所有人。"""
    for _ in range(2):
        limiter.hit("probe:a", limit=2, window=timedelta(minutes=1))

    assert limiter.hit("probe:a", limit=2, window=timedelta(minutes=1)).allowed is False
    assert limiter.hit("probe:b", limit=2, window=timedelta(minutes=1)).allowed is True


# ---------------------------------------------------------------------------
# 指数退避
# ---------------------------------------------------------------------------


def test_no_backoff_below_the_threshold(limiter: MemoryRateLimiter) -> None:
    key = "login:acct:probe"
    for _ in range(LOGIN_FAILURE_THRESHOLD - 1):
        limiter.record_failure(key)

    assert limiter.backoff_remaining(key) == 0, "第 5 次失败之前不该退避"


def test_backoff_doubles_and_caps(limiter: MemoryRateLimiter, clock: FakeClock) -> None:
    """第 5/6/7 次失败后分别等 1s / 2s / 4s，并封顶 300s（§11.3/§11.4）。"""
    key = "login:acct:probe"
    for _ in range(LOGIN_FAILURE_THRESHOLD):
        limiter.record_failure(key)

    observed = []
    for _ in range(3):
        wait = limiter.backoff_remaining(key)
        observed.append(wait)
        clock.advance(wait)  # 等到窗口过去
        limiter.record_failure(key)  # 又错一次

    assert observed == [1, 2, 4]

    # 一路错下去，退避必须封顶，不能无限增长
    for _ in range(20):
        wait = limiter.backoff_remaining(key)
        clock.advance(wait)
        limiter.record_failure(key)

    assert limiter.backoff_remaining(key) == BACKOFF_CAP_SECONDS


def test_backoff_clears_after_fifteen_quiet_minutes(
    limiter: MemoryRateLimiter, clock: FakeClock
) -> None:
    key = "login:acct:probe"
    for _ in range(LOGIN_FAILURE_THRESHOLD):
        limiter.record_failure(key)
    assert limiter.backoff_remaining(key) == 1

    clock.advance(FAILURE_RESET_SECONDS + 1)

    assert limiter.backoff_remaining(key) == 0, "15 分钟无失败必须清零"
    assert limiter.consecutive_failures(key) == 0


def test_reset_clears_both_counters(limiter: MemoryRateLimiter) -> None:
    key = "login:acct:probe"
    limiter.record_failure(key)
    limiter.hit(key, limit=5, window=timedelta(minutes=1))

    limiter.reset(key)

    assert limiter.consecutive_failures(key) == 0
    assert limiter.hit(key, limit=5, window=timedelta(minutes=1)).remaining == 4


# ---------------------------------------------------------------------------
# 策略表与 key 构造
# ---------------------------------------------------------------------------


def test_policies_match_the_design_table() -> None:
    """§11.3 的四个维度逐条对照（数值改错就会在这里红）。"""
    assert GLOBAL_IP_POLICY == (300, timedelta(minutes=1))
    assert LOGIN_IP_POLICY == (10, timedelta(minutes=1))
    assert REGISTER_IP_POLICY == (5, timedelta(hours=1))
    assert CSRF_SESSION_POLICY == (60, timedelta(hours=1))
    assert LOGIN_FAILURE_THRESHOLD == 5
    assert BACKOFF_CAP_SECONDS == 300
    assert FAILURE_RESET_SECONDS == 900


def test_allow_uses_the_policy_of_the_key_prefix(limiter: MemoryRateLimiter) -> None:
    key = rate_limit_key(KeyKind.register_ip, ip="203.0.113.9")

    allowed = [limiter.allow(key).allowed for _ in range(5)]

    assert allowed == [True] * 5
    assert limiter.allow(key).allowed is False


def test_unknown_key_prefix_is_a_configuration_error(limiter: MemoryRateLimiter) -> None:
    """拼错的 key 必须炸掉，不能静默放行 —— 静默放行等于这个维度没有限流。"""
    with pytest.raises(ConfigurationError):
        limiter.allow("loginn:acct:oops")
    with pytest.raises(ConfigurationError):
        policy_for("whatever")


def test_key_builders_are_the_single_entry_point() -> None:
    ip_key = rate_limit_key(KeyKind.login_ip, ip="198.51.100.7")
    account_key = rate_limit_key(KeyKind.login_account, email=" Alice@Example.com ")

    assert ip_key == "login:ip:198.51.100.7"
    assert account_key.startswith("login:acct:")
    assert "alice" not in account_key.lower(), "计数 key 里不能出现明文邮箱"

    # 同一个邮箱的不同写法必须落到同一条计数上（否则等于送一个绕过口）
    assert account_key == rate_limit_key(KeyKind.login_account, email="alice@example.COM")


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"ip": "1.1.1.1", "email": "a@b.c"}, {"ip": "1.1.1.1", "session_id": 1}],
)
def test_key_builder_rejects_ambiguous_parts(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        rate_limit_key(KeyKind.login_ip, **kwargs)
