"""`app.llm` 门面的测试（Phase 7）。

全部用 Fake / 桩适配器，**不触网**、不读真实 `.env`、不发任何用户数据。
覆盖：确定性、结构化校验、输入/输出上限、未配置、能力声明、重试边界、
超时、限流、认证失败、预算、并发上限，以及"日志里没有提示词"。
"""

from __future__ import annotations

import logging
import threading
import time

import pytest
from app.core.config import Settings
from app.llm import (
    Capability,
    LlmBudgetExceeded,
    LlmClient,
    LlmInputTooLong,
    LlmInvalidOutput,
    LlmNotConfigured,
    LlmRateLimited,
    LlmTimeout,
    LlmUnavailable,
    LlmUnsupportedCapability,
    ModelInfo,
    TextRequest,
    TimeBudget,
)
from app.llm.errors import LlmAuthError
from app.llm.providers import FakeProvider, UnconfiguredProvider
from app.llm.providers.base import LlmProvider
from app.llm.types import ProviderResponse
from pydantic import BaseModel


class OutfitIdea(BaseModel):
    title: str
    item_ids: list[int]


def make_settings(**overrides: object) -> Settings:
    """独立于 .env 的配置（`_env_file=None`），每个用例显式给全参数。"""
    values: dict[str, object] = {
        "_env_file": None,
        "llm_provider": "fake",
        "llm_connect_timeout_s": 1.0,
        "llm_read_timeout_s": 2.0,
        "llm_total_timeout_s": 5.0,
        "llm_max_retries": 1,
        "llm_max_concurrency": 2,
        "llm_max_input_chars": 200,
        "llm_max_output_tokens": 64,
        "llm_max_response_bytes": 4096,
        "llm_calls_per_minute": 1000,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def make_client(provider: LlmProvider, **overrides: object) -> LlmClient:
    return LlmClient(
        make_settings(**overrides),
        provider=provider,
        sleep=lambda _seconds: None,
    )


# ---------------------------------------------------------------------------
# Fake 的确定性与标记
# ---------------------------------------------------------------------------


def test_fake_is_deterministic_and_marked():
    client = LlmClient(make_settings())

    first = client.generate_text(TextRequest(prompt="hello"))
    second = client.generate_text(TextRequest(prompt="hello"))

    assert first.text == second.text
    assert first.text.startswith("fake:")
    # 必须能一眼看出不是真实模型输出
    assert first.info.fake is True
    assert first.info.provider == "fake"
    assert first.info.model == "fake-text-1"
    assert first.attempts == 1


def test_fake_distinguishes_different_prompts():
    client = LlmClient(make_settings())
    assert (
        client.generate_text(TextRequest(prompt="a")).text
        != client.generate_text(TextRequest(prompt="b")).text
    )


# ---------------------------------------------------------------------------
# 结构化输出
# ---------------------------------------------------------------------------


def test_structured_output_parses_valid_json():
    provider = FakeProvider(responses=['{"title": "通勤", "item_ids": [1, 2]}'])
    client = make_client(provider)

    result = client.generate_structured(TextRequest(prompt="give me an outfit"), OutfitIdea)

    assert result.value.title == "通勤"
    assert result.value.item_ids == [1, 2]
    assert result.attempts == 1


def test_invalid_json_raises_invalid_output():
    client = make_client(FakeProvider(responses=["这不是 JSON"]))
    with pytest.raises(LlmInvalidOutput):
        client.generate_structured(TextRequest(prompt="x"), OutfitIdea)


def test_schema_mismatch_raises_invalid_output():
    client = make_client(FakeProvider(responses=['{"title": "只有标题"}']))
    with pytest.raises(LlmInvalidOutput):
        client.generate_structured(TextRequest(prompt="x"), OutfitIdea)


def test_single_fenced_block_is_accepted():
    """整条回复是一个围栏代码块时按内容解析。

    真实端点上的模型经常无视"不要用代码块"，这时失败原因是**外壳**而不是能力。
    把它当成 `invalid_output` 会让首轮接入的结论完全错位。
    """
    provider = FakeProvider(
        responses=['```json\n{"title": "通勤", "item_ids": [1]}\n```']
    )
    client = make_client(provider)

    result = client.generate_structured(TextRequest(prompt="x"), OutfitIdea)

    assert result.value.title == "通勤"


def test_prose_around_json_is_still_rejected():
    """前后带解释性文字时不猜 —— 只认"整条就是围栏"，不做"从散文里挑 JSON"。"""
    client = make_client(
        FakeProvider(responses=['好的，结果如下：{"title": "通勤", "item_ids": [1]}'])
    )
    with pytest.raises(LlmInvalidOutput):
        client.generate_structured(TextRequest(prompt="x"), OutfitIdea)


def test_invalid_output_does_not_leak_values():
    """错误消息里不能出现模型输出的内容（它可能是用户数据）。"""
    client = make_client(FakeProvider(responses=['{"title": "SECRET-VALUE-123"}']))
    with pytest.raises(LlmInvalidOutput) as caught:
        client.generate_structured(TextRequest(prompt="x"), OutfitIdea)
    assert "SECRET-VALUE-123" not in str(caught.value)


# ---------------------------------------------------------------------------
# 输入 / 输出上限
# ---------------------------------------------------------------------------


def test_input_over_limit_rejected_before_calling_provider():
    provider = FakeProvider()
    client = make_client(provider, llm_max_input_chars=10)

    with pytest.raises(LlmInputTooLong):
        client.generate_text(TextRequest(prompt="x" * 11))

    assert provider.calls == []


def test_input_limit_counts_system_prompt():
    provider = FakeProvider()
    client = make_client(provider, llm_max_input_chars=10)
    with pytest.raises(LlmInputTooLong):
        client.generate_text(TextRequest(prompt="123456", system="12345"))


def test_output_tokens_are_capped_by_configuration():
    provider = FakeProvider()
    client = make_client(provider, llm_max_output_tokens=32)

    client.generate_text(TextRequest(prompt="x", max_output_tokens=999))

    assert provider.calls[0].max_output_tokens == 32


def test_empty_prompt_is_rejected():
    client = make_client(FakeProvider())
    with pytest.raises(ValueError):
        client.generate_text(TextRequest(prompt="   "))


# ---------------------------------------------------------------------------
# 未配置 / 能力
# ---------------------------------------------------------------------------


def test_online_without_configuration_reports_not_configured():
    client = LlmClient(make_settings(llm_provider="online"))
    with pytest.raises(LlmNotConfigured):
        client.generate_text(TextRequest(prompt="hi"))


def test_online_partial_configuration_still_not_configured():
    """只有模型名和 Key、没有 base_url —— 不能当成"已配置"。"""
    client = LlmClient(
        make_settings(
            llm_provider="online",
            online_model_name="some-model",
            online_model_api_key="dummy-key",
        )
    )
    with pytest.raises(LlmNotConfigured):
        client.generate_text(TextRequest(prompt="hi"))


def test_ollama_is_reported_as_not_implemented():
    client = LlmClient(make_settings(llm_provider="ollama"))
    with pytest.raises(LlmNotConfigured) as caught:
        client.generate_text(TextRequest(prompt="hi"))
    assert "ollama" in str(caught.value).lower()


class _TextOnlyProvider:
    """只声明 text 的桩：用来验证"能力按声明判定"。"""

    info = ModelInfo(
        provider="stub",
        model="stub-text",
        capabilities=frozenset({Capability.text}),
    )

    def complete(self, request: TextRequest, budget: object):  # pragma: no cover - 不会被调用
        raise AssertionError("should not be called")


def test_capability_is_enforced_from_declaration_not_name():
    client = make_client(_TextOnlyProvider())  # type: ignore[arg-type]
    with pytest.raises(LlmUnsupportedCapability):
        client.generate_structured(TextRequest(prompt="x"), OutfitIdea)


def test_unconfigured_provider_capabilities_are_empty():
    provider = UnconfiguredProvider(provider="online", model="m", reason="missing")
    assert provider.info.capabilities == frozenset()
    assert provider.info.unavailable_reason == "missing"


# ---------------------------------------------------------------------------
# 重试
# ---------------------------------------------------------------------------


def test_retries_once_on_unavailable_then_succeeds():
    calls = {"n": 0}

    def responder(_request: TextRequest) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise LlmUnavailable("first attempt failed")
        return "ok"

    provider = FakeProvider(responder=responder)
    client = make_client(provider)

    result = client.generate_text(TextRequest(prompt="x"))

    assert result.text == "ok"
    assert result.attempts == 2
    assert calls["n"] == 2


def test_stops_after_retry_limit():
    calls = {"n": 0}

    def responder(_request: TextRequest) -> str:
        calls["n"] += 1
        raise LlmUnavailable("always down")

    client = make_client(FakeProvider(responder=responder), llm_max_retries=2)

    with pytest.raises(LlmUnavailable):
        client.generate_text(TextRequest(prompt="x"))

    assert calls["n"] == 3  # 1 次 + 2 次重试


def test_auth_error_is_not_retried():
    calls = {"n": 0}

    def responder(_request: TextRequest) -> str:
        calls["n"] += 1
        raise LlmAuthError("bad key")

    client = make_client(FakeProvider(responder=responder), llm_max_retries=3)

    with pytest.raises(LlmAuthError):
        client.generate_text(TextRequest(prompt="x"))

    assert calls["n"] == 1


def test_timeout_is_not_retried():
    calls = {"n": 0}

    def responder(_request: TextRequest) -> str:
        calls["n"] += 1
        raise LlmTimeout("slow")

    client = make_client(FakeProvider(responder=responder), llm_max_retries=3)

    with pytest.raises(LlmTimeout):
        client.generate_text(TextRequest(prompt="x"))

    assert calls["n"] == 1


def test_rate_limit_retry_honours_backoff():
    delays: list[float] = []
    calls = {"n": 0}

    def responder(_request: TextRequest) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise LlmRateLimited("429", retry_after_s=0.5)
        return "ok"

    client = LlmClient(
        make_settings(),
        provider=FakeProvider(responder=responder),
        sleep=delays.append,
    )
    result = client.generate_text(TextRequest(prompt="x"))

    assert result.text == "ok"
    assert delays == [0.5]


def test_retry_is_skipped_when_backoff_exceeds_budget():
    """等待时间超过剩余预算时不重试 —— 否则重试只会把预算烧穿。"""
    calls = {"n": 0}

    def responder(_request: TextRequest) -> str:
        calls["n"] += 1
        raise LlmRateLimited("429", retry_after_s=300)

    client = LlmClient(
        make_settings(llm_total_timeout_s=1.0),
        provider=FakeProvider(responder=responder),
        sleep=lambda _s: None,
    )

    with pytest.raises(LlmRateLimited):
        client.generate_text(TextRequest(prompt="x"))

    assert calls["n"] == 1


# ---------------------------------------------------------------------------
# 预算与并发
# ---------------------------------------------------------------------------


def test_budget_exceeded_after_quota_is_used():
    client = make_client(FakeProvider(), llm_calls_per_minute=1)

    client.generate_text(TextRequest(prompt="first"))
    with pytest.raises(LlmBudgetExceeded):
        client.generate_text(TextRequest(prompt="second"))


def test_concurrency_limit_serialises_calls():
    provider = FakeProvider(delay_s=0.2)
    client = make_client(provider, llm_max_concurrency=1, llm_total_timeout_s=5.0)

    errors: list[Exception] = []

    def worker() -> None:
        try:
            client.generate_text(TextRequest(prompt="x"))
        except Exception as exc:  # noqa: BLE001 - 测试里要收集任意失败，而不是只收集 LlmError
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    started = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    elapsed = time.monotonic() - started

    assert not errors
    # 上限为 1 时两次 0.2s 的调用必须串行（并行会接近 0.2s）
    assert elapsed >= 0.35


def test_concurrency_wait_times_out_when_slot_never_frees():
    """占满唯一槽位的调用不结束，后来者必须在预算内放弃等待。"""
    release = threading.Event()

    def responder(_request: TextRequest) -> str:
        release.wait(2.0)
        return "ok"

    client = make_client(
        FakeProvider(responder=responder),
        llm_max_concurrency=1,
        llm_connect_timeout_s=0.1,
        llm_read_timeout_s=0.2,
        llm_total_timeout_s=0.3,
    )

    holder_errors: list[Exception] = []

    def hold() -> None:
        try:
            client.generate_text(TextRequest(prompt="hold"))
        except Exception as exc:  # noqa: BLE001 - 这个线程的失败由主线程的断言负责
            holder_errors.append(exc)

    holder = threading.Thread(target=hold)
    holder.start()
    time.sleep(0.05)
    try:
        with pytest.raises(LlmTimeout) as caught:
            client.generate_text(TextRequest(prompt="wait"))
        assert "slot" in str(caught.value)
    finally:
        release.set()
        holder.join()


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------


def test_logs_never_contain_the_prompt(caplog: pytest.LogCaptureFixture):
    secret = "SENSITIVE-PROMPT-42"
    client = make_client(FakeProvider())

    with caplog.at_level(logging.DEBUG, logger="app.llm"):
        client.generate_text(TextRequest(prompt=secret, system=f"system {secret}"))

    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert secret not in messages
    # 但该有的元信息要在
    assert "provider=fake" in messages
    assert "outcome=ok" in messages


def test_failure_log_records_category_not_payload(caplog: pytest.LogCaptureFixture):
    secret = "SENSITIVE-PROMPT-99"

    def responder(_request: TextRequest) -> str:
        raise LlmUnavailable("provider is down")

    client = make_client(FakeProvider(responder=responder), llm_max_retries=0)

    with caplog.at_level(logging.WARNING, logger="app.llm"), pytest.raises(LlmUnavailable):
        client.generate_text(TextRequest(prompt=secret))

    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "category=unavailable" in messages
    assert secret not in messages


def test_success_log_includes_usage_fields(caplog: pytest.LogCaptureFixture):
    client = make_client(FakeProvider())
    with caplog.at_level(logging.INFO, logger="app.llm"):
        client.generate_text(TextRequest(prompt="x"))
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "prompt_tokens=" in messages
    assert "latency_ms=" in messages


# ---------------------------------------------------------------------------
# 总预算：单次调用只能收紧，且超时后必须释放并发槽位（2026-10-30）
# ---------------------------------------------------------------------------


class _SlowThenFast:
    """第一次慢（超预算），之后立刻返回。用来验证槽位真的被释放。"""

    def __init__(self) -> None:
        self._info = ModelInfo(
            provider="stub",
            model="stub-1",
            capabilities=frozenset({Capability.text}),
        )
        self.calls = 0

    @property
    def info(self) -> ModelInfo:
        return self._info

    def complete(self, request: TextRequest, budget: TimeBudget) -> ProviderResponse:
        self.calls += 1
        if self.calls == 1:
            time.sleep(0.3)
            raise LlmTimeout("stub timed out")
        return ProviderResponse(text="ok", model=self._info.model)


def test_concurrency_slot_is_released_after_a_timeout():
    """超时路径必须把信号量还回去，否则一次超时就把整个进程的模型通道堵死。"""
    provider = _SlowThenFast()
    client = make_client(
        provider,
        llm_max_concurrency=1,
        llm_connect_timeout_s=0.1,
        llm_read_timeout_s=0.2,
        llm_total_timeout_s=0.2,
        llm_max_retries=0,
    )

    with pytest.raises(LlmTimeout):
        client.generate_text(TextRequest(prompt="first"))

    # 槽位没释放的话，这里会在 acquire 上超时（而不是真的调进 provider）
    result = client.generate_text(TextRequest(prompt="second"))
    assert result.text == "ok"
    assert provider.calls == 2


def test_per_call_budget_can_shrink_the_configured_total():
    """业务侧能把预算收紧（在线增强用 8 秒），但不可能放大配置值。"""
    client = make_client(FakeProvider(delay_s=0.25), llm_total_timeout_s=5.0)

    started = time.monotonic()
    with pytest.raises(LlmTimeout):
        client.generate_text(TextRequest(prompt="x"), total_timeout_s=0.15)
    assert time.monotonic() - started < 1.0


def test_per_call_budget_larger_than_configured_is_ignored():
    """传一个比配置更大的值，实际生效的仍是配置值（这里用"必超时"来观测）。"""
    provider = FakeProvider(delay_s=0.4)
    client = make_client(
        provider,
        llm_connect_timeout_s=0.1,
        llm_read_timeout_s=0.2,
        llm_total_timeout_s=0.2,
        llm_max_retries=0,
    )

    with pytest.raises(LlmTimeout):
        client.generate_text(TextRequest(prompt="x"), total_timeout_s=60.0)


def test_result_that_arrives_after_the_deadline_is_rejected():
    """provider 自己没守预算（例如单次阻塞读取跨过了 deadline），client 仍要拒绝。"""

    class _Overrun:
        def __init__(self) -> None:
            self._info = ModelInfo(
                provider="stub",
                model="stub-1",
                capabilities=frozenset({Capability.text}),
            )

        @property
        def info(self) -> ModelInfo:
            return self._info

        def complete(self, request: TextRequest, budget: TimeBudget) -> ProviderResponse:
            time.sleep(0.25)  # 比预算长，但不抛异常
            return ProviderResponse(text="late", model="stub-1")

    client = make_client(
        _Overrun(),
        llm_connect_timeout_s=0.1,
        llm_read_timeout_s=0.15,
        llm_total_timeout_s=0.15,
        llm_max_retries=0,
    )
    with pytest.raises(LlmTimeout) as caught:
        client.generate_text(TextRequest(prompt="x"))

    assert "after the total time budget" in str(caught.value)
