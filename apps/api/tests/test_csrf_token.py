"""CSRF 令牌的纯函数测试（T8a；§9.3 / §9.4）。

全部用**注入的时钟**：TTL 是 12 小时，真实等待不可能，`sleep` 更不可能。
令牌算法本身是纯函数，除了 key（会话的 `token_hash`）不需要任何外部状态 ——
这正是"无状态、多标签页并存、随会话失效"三个性质的来源。
"""

from __future__ import annotations

import base64

import pytest
from app.core.csrf import CSRF_TOKEN_TTL_SECONDS, issue_csrf_token, verify_csrf_token
from app.core.errors import CsrfTokenExpired, CsrfTokenInvalid, CsrfTokenMissing

KEY = b"k" * 32
OTHER_KEY = b"j" * 32
NOW = 1_790_000_000.0


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _issue(**kwargs) -> str:
    token, _expires_in = issue_csrf_token(KEY, now=kwargs.pop("now", NOW), **kwargs)
    return token


# ---------------------------------------------------------------------------
# 正常路径与形态
# ---------------------------------------------------------------------------


def test_roundtrip_verifies() -> None:
    token = _issue()

    verify_csrf_token(token, KEY, now=NOW)  # 不抛异常即通过


def test_expires_in_is_the_full_ttl() -> None:
    _token, expires_in = issue_csrf_token(KEY, now=NOW)

    assert expires_in == CSRF_TOKEN_TTL_SECONDS == 12 * 60 * 60


def test_token_has_three_base64url_segments_of_fixed_length() -> None:
    """§9.3 的格式：`b64u(nonce) . b64u(ts) . b64u(mac)`，总长 ≈52 字符。"""
    token = _issue()
    parts = token.split(".")

    assert len(parts) == 3
    assert [len(part) for part in parts] == [22, 6, 22]  # 16B / 4B / 16B 的无填充 base64
    assert all("=" not in part for part in parts), "无填充：`=` 在头与 URL 里都是麻烦"
    assert 50 <= len(token) <= 54


def test_each_issue_gets_a_fresh_nonce() -> None:
    """不复用 nonce：同一个会话可以同时持有任意多个有效令牌（多标签页前提）。"""
    first = _issue()
    second = _issue()

    assert first != second
    verify_csrf_token(first, KEY, now=NOW)
    verify_csrf_token(second, KEY, now=NOW)


# ---------------------------------------------------------------------------
# 三个错误类各就各位
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("token", [None, ""])
def test_missing_token(token) -> None:
    with pytest.raises(CsrfTokenMissing):
        verify_csrf_token(token, KEY, now=NOW)


def test_token_bound_to_another_session_is_invalid() -> None:
    """会话绑定的核心：A 的令牌配 B 的 key（= B 的 `token_hash`）必然验不过。"""
    token = _issue()

    with pytest.raises(CsrfTokenInvalid):
        verify_csrf_token(token, OTHER_KEY, now=NOW)


def test_tampered_mac_is_invalid() -> None:
    nonce, ts, mac = _issue().split(".")
    flipped = bytearray(base64.urlsafe_b64decode(mac + "=="))
    flipped[0] ^= 0xFF

    with pytest.raises(CsrfTokenInvalid):
        verify_csrf_token(f"{nonce}.{ts}.{_b64u(bytes(flipped))}", KEY, now=NOW)


def test_tampered_nonce_is_invalid() -> None:
    _nonce, ts, mac = _issue().split(".")
    forged_nonce = _b64u(b"\x00" * 16)

    with pytest.raises(CsrfTokenInvalid):
        verify_csrf_token(f"{forged_nonce}.{ts}.{mac}", KEY, now=NOW)


def test_tampered_timestamp_within_window_is_invalid() -> None:
    """改 ts 但仍在窗口内 → mac 不再匹配 → `invalid`（不是 `expired`）。"""
    nonce, _ts, mac = _issue().split(".")
    forged_ts = _b64u(int(NOW - 10).to_bytes(4, "big"))

    with pytest.raises(CsrfTokenInvalid):
        verify_csrf_token(f"{nonce}.{forged_ts}.{mac}", KEY, now=NOW)


@pytest.mark.parametrize(
    "token",
    [
        "not-a-token",
        "a.b",  # 两段
        "a.b.c.d",  # 四段
        "!!!.???.###",  # 非 base64url 字母表
        f"{_b64u(b'x' * 16)}.{_b64u(b'y' * 3)}.{_b64u(b'z' * 16)}",  # ts 不是 4 字节
        f"{_b64u(b'x' * 8)}.{_b64u(b'y' * 4)}.{_b64u(b'z' * 16)}",  # nonce 不是 16 字节
    ],
)
def test_malformed_tokens_are_invalid(token: str) -> None:
    with pytest.raises(CsrfTokenInvalid):
        verify_csrf_token(token, KEY, now=NOW)


# ---------------------------------------------------------------------------
# 时效（§9.3 第 2 步：`0 <= now - ts <= 12h`）
# ---------------------------------------------------------------------------


def test_expired_after_twelve_hours() -> None:
    token = _issue()

    with pytest.raises(CsrfTokenExpired):
        verify_csrf_token(token, KEY, now=NOW + CSRF_TOKEN_TTL_SECONDS + 1)


def test_still_valid_at_the_last_second() -> None:
    token = _issue()

    verify_csrf_token(token, KEY, now=NOW + CSRF_TOKEN_TTL_SECONDS)


def test_token_from_the_future_is_treated_as_expired() -> None:
    """时钟被改过（ts 在将来）同样不可用。归到 `expired` 而不是 `invalid`：
    对客户端的效果相同（重新取令牌），而 `invalid` 会额外透露"时间戳本身合法"。"""
    token = _issue()

    with pytest.raises(CsrfTokenExpired):
        verify_csrf_token(token, KEY, now=NOW - 60)


def test_a_truncated_timestamp_is_expired_not_crashing() -> None:
    """ts 改成很早以前（仍在 4 字节内）→ 过期，而不是 500。"""
    nonce, _ts, mac = _issue().split(".")
    ancient = _b64u((1).to_bytes(4, "big"))

    with pytest.raises(CsrfTokenExpired):
        verify_csrf_token(f"{nonce}.{ancient}.{mac}", KEY, now=NOW)


# ---------------------------------------------------------------------------
# key 的形状
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_key", [b"", b"short", b"x" * 31, b"x" * 33, b"x" * 64])
def test_key_must_be_the_32_byte_token_hash(bad_key: bytes) -> None:
    """传错东西当 key（例如 hex 字符串、64 字节的别的东西）必须当场失败。

    静默接受会签发一批**永远验不过**的令牌 —— 表现为"用户每次写操作都 403"，
    而原因藏在类型里，排查成本极高。
    """
    with pytest.raises(ValueError):
        issue_csrf_token(bad_key, now=NOW)
    with pytest.raises(ValueError):
        verify_csrf_token("a.b.c", bad_key, now=NOW)
