"""T1：密码哈希与密码策略的单测。

设计依据：`docs/design/phase3-auth-design.md` §8。

每条用例都必须**能失败**（改动 `app/core/security.py` 的实现会让它红）：
`needs_rehash` / `dummy_verify` / 黑名单 / 长度边界 / 明文不外泄 各有用例守着。
"""

from __future__ import annotations

import json
import statistics
import time

import pytest
from app.core.security import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    PasswordPolicyError,
    dummy_verify,
    hash_password,
    needs_rehash,
    verify_password,
)
from argon2 import PasswordHasher

_GOOD_PASSWORD = "correct horse battery staple"


def _median_ms(fn, repeats: int = 3) -> float:
    samples: list[float] = []
    for _ in range(repeats):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1000)
    return statistics.median(samples)


def test_hash_then_verify_roundtrip() -> None:
    phc = hash_password(_GOOD_PASSWORD)

    assert phc.startswith("$argon2id$")
    assert verify_password(_GOOD_PASSWORD, phc) == (True, False)
    assert verify_password(_GOOD_PASSWORD + "x", phc) == (False, False)


def test_same_password_hashes_differently_because_salt_is_random() -> None:
    first = hash_password(_GOOD_PASSWORD)
    second = hash_password(_GOOD_PASSWORD)

    assert first != second, "盐必须随机：同一密码两次哈希不得相同"
    assert verify_password(_GOOD_PASSWORD, first)[0] is True
    assert verify_password(_GOOD_PASSWORD, second)[0] is True


def test_needs_rehash_detects_weaker_parameters() -> None:
    weak_phc = PasswordHasher(
        time_cost=1, memory_cost=1024, parallelism=1, hash_len=32, salt_len=16
    ).hash(_GOOD_PASSWORD)

    assert needs_rehash(weak_phc) is True
    assert needs_rehash(hash_password(_GOOD_PASSWORD)) is False


def test_verify_flags_rehash_when_stored_hash_is_weak() -> None:
    weak_phc = PasswordHasher(
        time_cost=1, memory_cost=1024, parallelism=1, hash_len=32, salt_len=16
    ).hash(_GOOD_PASSWORD)

    matched, should_rehash = verify_password(_GOOD_PASSWORD, weak_phc)

    assert matched is True
    assert should_rehash is True, "登录成功发现参数过期时必须让调用方静默升级"


def test_invalid_phc_is_a_mismatch_not_a_crash() -> None:
    assert verify_password(_GOOD_PASSWORD, "not-a-phc") == (False, False)


def test_dummy_verify_costs_the_same_order_of_magnitude_as_real_verify() -> None:
    phc = hash_password(_GOOD_PASSWORD)

    real_ms = _median_ms(lambda: verify_password(_GOOD_PASSWORD, phc))
    dummy_ms = _median_ms(dummy_verify)

    # 宽松阈值：只要求同量级，避免在负载波动的机器上 flaky
    assert 0.5 <= dummy_ms / real_ms <= 2.0, (
        f"dummy_verify 必须做与真实校验等量的工作，实测 real={real_ms:.1f}ms "
        f"dummy={dummy_ms:.1f}ms 比值={dummy_ms / real_ms:.2f}"
    )


@pytest.mark.parametrize(
    ("length", "should_pass"),
    [
        (MIN_PASSWORD_LENGTH - 1, False),
        (MIN_PASSWORD_LENGTH, True),
        (MAX_PASSWORD_LENGTH, True),
        (MAX_PASSWORD_LENGTH + 1, False),
    ],
)
def test_length_boundaries(length: int, should_pass: bool) -> None:
    # 用非弱密码的重复串，避免撞上黑名单干扰长度断言
    password = ("Lw9" * 60)[:length]

    if should_pass:
        hash_password(password)  # 不抛异常即为通过
    else:
        with pytest.raises(PasswordPolicyError) as excinfo:
            hash_password(password)
        expected = "too_short" if length < MIN_PASSWORD_LENGTH else "too_long"
        assert excinfo.value.details["reason"] == expected


def test_whitespace_only_password_is_rejected() -> None:
    with pytest.raises(PasswordPolicyError) as excinfo:
        hash_password(" " * MIN_PASSWORD_LENGTH)

    assert excinfo.value.details["reason"] == "blank"


def test_common_password_is_rejected() -> None:
    with pytest.raises(PasswordPolicyError) as excinfo:
        hash_password("password123456")

    assert excinfo.value.details["reason"] == "too_common"


def test_policy_error_never_echoes_the_password() -> None:
    marker = "ZZTOPSECRETZZ"
    overlong = marker + "x" * MAX_PASSWORD_LENGTH

    with pytest.raises(PasswordPolicyError) as excinfo:
        hash_password(overlong)

    error = excinfo.value
    haystacks = {
        "str": str(error),
        "repr": repr(error),
        "args": repr(error.args),
        "message": error.message,
        "details": json.dumps(error.details, ensure_ascii=False),
    }
    for name, text in haystacks.items():
        assert marker not in text, f"{name} 泄漏了密码片段"
        assert overlong not in text, f"{name} 泄漏了完整密码"


def test_verify_does_not_apply_policy_so_old_passwords_still_work() -> None:
    # 策略只在「设置/修改」时执行；若登录也校验，收紧策略后老用户会被永久锁死。
    # 这里绕过 hash_password 直接造一个 8 字符的「历史遗留」哈希。
    legacy_phc = PasswordHasher().hash("oldpass1")

    assert verify_password("oldpass1", legacy_phc)[0] is True
    with pytest.raises(PasswordPolicyError):
        hash_password("oldpass1")
