"""Argon2 并发闸门：配置边界 + 真实接线（§8.3 / 裁决 D11）。

D11 的原文是"配置与接线必须同时落地，不允许只加配置不接线"。因此本文件
**分两部分**，缺一不可：

1. 配置边界 —— `Settings` 构造期拒绝范围外的值；
2. 接线 —— 闸门真的把同时执行的 Argon2 数量压在上限内。

只测 1 会出现"旋钮转得动、机器照样被压垮"；只测 2 则会漏掉"生产配了 20"这种
最可能在事故现场出现的状态。
"""

from __future__ import annotations

import threading
import time

import pytest
from app.core import security
from app.core.config import Settings
from app.core.errors import ConfigurationError
from pydantic import ValidationError

#: 长度 22、不在弱口令黑名单里
VALID_PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def _reset_gate_after_each_test():
    """每个用例结束后把闸门还原成"下次按当前配置重建"。

    不还原的话，被 `monkeypatch.setenv` 改过的容量会留给后面的用例 ——
    这种污染只会在并发用例里显形，排查成本极高。
    """
    yield
    security.reset_hash_gate()


# ---------------------------------------------------------------------------
# 1. 配置边界（构造期，不是运行期）
# ---------------------------------------------------------------------------


def _settings(**overrides) -> Settings:
    # `_env_file=None`：不读本机 .env，避免测试结果依赖环境
    return Settings(_env_file=None, **overrides)


def test_default_is_four():
    """默认 4 来自 §8.2 的实测（4 × 64 MiB ≈ 最紧可用内存的 22%）。"""
    assert _settings().auth_hash_concurrency == 4


@pytest.mark.parametrize("value", [1, 2, 3, 4])
def test_in_range_values_are_accepted(value):
    assert _settings(auth_hash_concurrency=value).auth_hash_concurrency == value


@pytest.mark.parametrize("value", [0, 5, -1, 99])
def test_out_of_range_values_fail_at_construction(value):
    """必须是**构造期**失败：运行期才发现"上限是 99"时，事故已经发生了。"""
    with pytest.raises(ValidationError) as excinfo:
        _settings(auth_hash_concurrency=value)

    assert "AUTH_HASH_CONCURRENCY" in str(excinfo.value)


def test_gate_rejects_zero_capacity_even_when_settings_validation_is_bypassed(monkeypatch):
    """闸门自己要拒绝 0，不能只靠配置校验（T5 补充）。

    `threading.BoundedSemaphore(0)` **构造成功**（实测 `value=0/0`），效果是
    `acquire()` 永久阻塞 —— 标准库只拒绝负数。若只靠 `Settings` 的校验，
    一次 `model_construct` 绕过就能得到一个"所有哈希请求静默挂死、
    进程看着还活着"的状态。这里用 `model_construct` 精确模拟那次绕过。
    """
    bypassed = Settings.model_construct(auth_hash_concurrency=0)
    monkeypatch.setattr(security, "get_settings", lambda: bypassed)
    security.reset_hash_gate()

    with pytest.raises(ConfigurationError) as excinfo:
        security._hash_gate_semaphore()

    assert "AUTH_HASH_CONCURRENCY" in str(excinfo.value)
    assert str(security.get_settings().auth_hash_concurrency) == "0"


# ---------------------------------------------------------------------------
# 2. 接线：闸门真的限制并发
# ---------------------------------------------------------------------------


class _InstrumentedHasher:
    """包住真实 hasher，统计**同时处于哈希调用中**的线程数峰值。

    刻意在计数器加一之后 sleep：若只统计"调用次数"，并发限制有没有生效
    从计数上完全看不出来。
    """

    def __init__(self, inner: object, hold_seconds: float) -> None:
        self._inner = inner
        self._hold = hold_seconds
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def _enter(self) -> None:
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(self._hold)

    def _leave(self) -> None:
        with self._lock:
            self.active -= 1

    def hash(self, password: str) -> str:
        self._enter()
        try:
            return self._inner.hash(password)
        finally:
            self._leave()

    def verify(self, phc: str, password: str) -> None:
        self._enter()
        try:
            self._inner.verify(phc, password)
        finally:
            self._leave()

    def check_needs_rehash(self, phc: str) -> bool:
        return self._inner.check_needs_rehash(phc)


def _run_threads(target, count: int) -> list[BaseException]:
    """让 `count` 个线程尽可能同时进入 `target`，收集所有异常。"""
    barrier = threading.Barrier(count)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=10)
            target()
        except BaseException as exc:  # noqa: BLE001 - 测试要如实收集，不是吞掉
            errors.append(exc)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    return errors


def _hash_password() -> None:
    security.hash_password(VALID_PASSWORD)


def _verify_password() -> None:
    # 用模块里的固定 PHC：口令不匹配也仍会真正跑一次 Argon2
    security.verify_password("not-the-dummy-password", security._DUMMY_PHC)


def _dummy_verify() -> None:
    security.dummy_verify()


@pytest.mark.parametrize(
    "entrypoint",
    [_hash_password, _verify_password, _dummy_verify],
    ids=["hash_password", "verify_password", "dummy_verify"],
)
def test_peak_concurrency_never_exceeds_the_configured_limit(monkeypatch, entrypoint):
    """三个入口**都必须**受闸门约束。

    漏掉任何一个（最常见的是 `dummy_verify`）就等于给攻击者留了一条
    "用不存在的邮箱触发等时校验、绕过并发限制"的路径。
    """
    limit = 2
    monkeypatch.setenv("AUTH_HASH_CONCURRENCY", str(limit))
    security.reset_hash_gate()

    instrumented = _InstrumentedHasher(security._hasher, hold_seconds=0.02)
    monkeypatch.setattr(security, "_hasher", instrumented)

    errors = _run_threads(entrypoint, count=6)

    assert errors == [], f"闸门内不该抛异常：{errors}"
    assert instrumented.peak <= limit, (
        f"峰值并发 {instrumented.peak} 超过上限 {limit}：闸门没有生效"
    )
    # 若 peak 恒为 1，说明测试本身没有制造并发（或闸门退化成串行），
    # 那样 "peak <= limit" 就变成了一条永远成立的假绿断言。
    assert instrumented.peak >= 2, "未观测到并发，断言无区分力"


def test_waiters_block_until_a_slot_frees_up(monkeypatch):
    """上限为 1 时，后来的请求**排队**而不是失败。

    这是"信号量"与"快速失败"的关键区别：认证是必须成功的路径，
    直接 503 会把负载高峰变成可用性事故。
    """
    monkeypatch.setenv("AUTH_HASH_CONCURRENCY", "1")
    security.reset_hash_gate()

    instrumented = _InstrumentedHasher(security._hasher, hold_seconds=0.05)
    monkeypatch.setattr(security, "_hasher", instrumented)

    started = time.monotonic()
    errors = _run_threads(_hash_password, count=3)
    elapsed = time.monotonic() - started

    assert errors == [], f"排队中的请求不该失败：{errors}"
    assert instrumented.peak == 1, "上限为 1 时不应出现并行"
    # 三次串行、每次至少 hold 秒：总耗时不小于 3 × hold，证明它们确实排了队
    assert elapsed >= 3 * 0.05


def test_gate_is_rebuilt_when_the_limit_changes(monkeypatch):
    """`reset_hash_gate()` 之后必须按新配置重建，否则测试会互相污染。"""
    monkeypatch.setenv("AUTH_HASH_CONCURRENCY", "1")
    security.reset_hash_gate()
    first = security._hash_gate_semaphore()

    monkeypatch.setenv("AUTH_HASH_CONCURRENCY", "3")
    security.reset_hash_gate()
    second = security._hash_gate_semaphore()

    assert first is not second
    # BoundedSemaphore 没有公开容量属性，用"能同时拿几次"来验证容量
    assert second.acquire(blocking=False) is True
    assert second.acquire(blocking=False) is True
    assert second.acquire(blocking=False) is True
    assert second.acquire(blocking=False) is False
    for _ in range(3):
        second.release()
