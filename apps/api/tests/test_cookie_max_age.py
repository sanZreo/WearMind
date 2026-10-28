"""会话 Cookie 的 `Max-Age` 必须按"绝对期剩余"收缩（§9.1，T7 前置）。

## 这组用例为什么存在

旧实现是 `absolute_expires_at - issued_at`。两个时间来自同一条
`INSERT … RETURNING`，差值**恒为 30 天**，于是 `min(7 天, 30 天)` 永远取 7 天 ——
`min()` 是一块装饰，docstring 里"绝对期只剩 2 天时不得再发 7 天 Cookie"的承诺
在数学上不可能成立。

`test_max_age_shrinks_to_the_absolute_expiry_remaining` 在修复前是**红的**
（会得到 604800）。它的存在就是为了让这条缺陷无法悄悄回来。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from app.api.cookies import session_cookie_max_age
from app.services.session_service import IDLE_TIMEOUT_DAYS, IssuedSession

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
FULL_MAX_AGE = IDLE_TIMEOUT_DAYS * 24 * 60 * 60  # 604800
TWO_DAYS = 2 * 24 * 60 * 60  # 172800
TWELVE_HOURS = 12 * 60 * 60  # 43200


def _issued(*, absolute_in: timedelta, issued_ago: timedelta) -> IssuedSession:
    """构造一个会话：`issued_at` 在过去、绝对期在将来。"""
    return IssuedSession(
        session_id=1,
        issued_at=NOW - issued_ago,
        last_seen_at=NOW,
        absolute_expires_at=NOW + absolute_in,
        raw_token="t" * 43,
    )


def test_full_term_session_gets_the_seven_day_cap():
    """刚签发（绝对期还剩 30 天）→ 取空闲上限 7 天。"""
    issued = _issued(absolute_in=timedelta(days=30), issued_ago=timedelta(0))

    assert session_cookie_max_age(issued, now=NOW) == FULL_MAX_AGE


def test_max_age_shrinks_to_the_absolute_expiry_remaining():
    """绝对期只剩 2 天 → 必须是 172800，**不是** 604800。

    这正是旧实现的失效点：它算 `absolute_expires_at - issued_at` = 30 天。
    """
    issued = _issued(absolute_in=timedelta(days=2), issued_ago=timedelta(days=28))

    assert session_cookie_max_age(issued, now=NOW) == TWO_DAYS
    assert session_cookie_max_age(issued, now=NOW) != FULL_MAX_AGE


def test_max_age_at_twelve_hours_remaining_is_not_the_seven_day_cap():
    """会话已活了 29.5 天、绝对期只剩 12 小时 → 43200，而不是 604800。

    这是"临近绝对过期"的典型形态（§16.3 的第 6 项）：用户天天在用，
    空闲从未超时，撞的是 30 天上限。此时代码若退回"用签发时刻算差值"，
    会发出一个比会话本身还长 29 天的 Cookie。
    """
    issued = _issued(
        absolute_in=timedelta(hours=12),
        issued_ago=timedelta(days=29, hours=12),
    )

    max_age = session_cookie_max_age(issued, now=NOW)

    assert max_age == TWELVE_HOURS
    assert max_age != FULL_MAX_AGE
    # 两个不变量：永不为负（否则 Set-Cookie 语义未定义），永不超过 7 天上限
    assert 0 <= max_age <= FULL_MAX_AGE


def test_expired_session_yields_zero_not_negative():
    """绝对期已过 → 0（`Max-Age=0` 让浏览器立刻删掉 Cookie），不能是负数。"""
    issued = _issued(absolute_in=timedelta(days=-1), issued_ago=timedelta(days=31))

    assert session_cookie_max_age(issued, now=NOW) == 0


def test_default_now_is_used_when_not_injected():
    """不注入 `now` 时按真实当前时刻算 —— 否则线上行为与测试证明的不是同一件事。"""
    issued = _issued(absolute_in=timedelta(days=2), issued_ago=timedelta(days=28))

    # 真实 now 必然晚于 NOW（构造于同一分钟），因此剩余严格小于 7 天
    assert session_cookie_max_age(issued) < FULL_MAX_AGE


def test_missing_fractional_seconds_are_truncated_not_rounded_up():
    """小数秒向下取整：`Max-Age` 必须是整数，向上取整会让 Cookie 比会话多活一点。"""
    issued = _issued(absolute_in=timedelta(days=1, seconds=0.9), issued_ago=timedelta(days=29))

    assert session_cookie_max_age(issued, now=NOW) == 24 * 60 * 60 + 0


@pytest.mark.parametrize(
    ("remaining", "expected"),
    [
        (timedelta(days=10), FULL_MAX_AGE),  # 超过上限 → 封顶
        (timedelta(days=6), 6 * 24 * 60 * 60),  # 低于上限 → 跟随剩余
    ],
)
def test_cap_is_whichever_is_smaller(remaining, expected):
    issued = _issued(absolute_in=remaining, issued_ago=timedelta(days=30) - remaining)

    assert session_cookie_max_age(issued, now=NOW) == expected
