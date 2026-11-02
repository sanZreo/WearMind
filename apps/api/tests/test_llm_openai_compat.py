"""OpenAI 兼容适配器的测试（Phase 7）。

用 `httpx2.MockTransport` 在进程内伪造响应，**不发任何真实网络请求**。
覆盖：正常解析、请求构造、401/429/5xx/4xx 分类、非 JSON、缺字段、
响应体上限、URL 校验，以及"凭据不出现在异常消息里"。
"""

from __future__ import annotations

import json
import time

import httpx2
import pytest
from app.llm import (
    Capability,
    LlmAuthError,
    LlmInvalidOutput,
    LlmRateLimited,
    LlmRejected,
    LlmTimeout,
    LlmUnavailable,
    TextRequest,
    TimeBudget,
)
from app.llm.providers.openai_compat import OpenAiCompatibleProvider

BASE_URL = "https://api.example.com/v1"
DUMMY_KEY = "test-key-not-a-real-secret"


def make_budget(total_s: float = 5.0) -> TimeBudget:
    return TimeBudget.starting(total_s=total_s, connect_s=1.0, read_s=2.0)


def make_provider(handler, *, max_response_bytes: int = 64 * 1024):
    transport = httpx2.MockTransport(handler)
    client = httpx2.Client(transport=transport)
    provider = OpenAiCompatibleProvider(
        base_url=BASE_URL,
        api_key=DUMMY_KEY,
        model="test-model",
        max_response_bytes=max_response_bytes,
        client=client,
    )
    return provider, client


def ok_payload(content: str = "hello", model: str = "test-model") -> dict:
    return {
        "model": model,
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------


def test_parses_text_model_and_usage():
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=ok_payload("你好"))

    provider, client = make_provider(handler)
    try:
        response = provider.complete(TextRequest(prompt="hi"), make_budget())
    finally:
        client.close()

    assert response.text == "你好"
    assert response.model == "test-model"
    assert response.usage is not None
    assert response.usage.total_tokens == 18
    assert seen[0].url == f"{BASE_URL}/chat/completions"
    assert seen[0].headers["authorization"] == f"Bearer {DUMMY_KEY}"


def test_request_body_shape_with_system_prompt():
    captured: dict = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured["body"] = request.read().decode("utf-8")
        return httpx2.Response(200, json=ok_payload())

    provider, client = make_provider(handler)
    try:
        provider.complete(
            TextRequest(prompt="推荐一套", system="你是穿搭顾问", max_output_tokens=42),
            make_budget(),
        )
    finally:
        client.close()

    import json

    body = json.loads(captured["body"])
    assert body["model"] == "test-model"
    assert body["max_tokens"] == 42
    assert body["stream"] is False
    assert body["messages"] == [
        {"role": "system", "content": "你是穿搭顾问"},
        {"role": "user", "content": "推荐一套"},
    ]


def test_capabilities_are_declared_conservatively():
    provider, client = make_provider(lambda request: httpx2.Response(200, json=ok_payload()))
    try:
        info = provider.info
    finally:
        client.close()

    assert info.fake is False
    assert Capability.text in info.capabilities
    assert Capability.structured_output in info.capabilities
    # 本阶段没有实现，就不能声明
    assert Capability.vision not in info.capabilities
    assert Capability.tool_calling not in info.capabilities


# ---------------------------------------------------------------------------
# 错误分类
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403])
def test_auth_errors_are_classified_and_do_not_leak_the_key(status: int):
    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json={"error": "invalid api key"})

    provider, client = make_provider(handler)
    try:
        with pytest.raises(LlmAuthError) as caught:
            provider.complete(TextRequest(prompt="hi"), make_budget())
    finally:
        client.close()

    assert DUMMY_KEY not in str(caught.value)
    assert caught.value.retryable is False


def test_rate_limit_carries_retry_after():
    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(429, headers={"Retry-After": "3"}, json={})

    provider, client = make_provider(handler)
    try:
        with pytest.raises(LlmRateLimited) as caught:
            provider.complete(TextRequest(prompt="hi"), make_budget())
    finally:
        client.close()

    assert caught.value.retry_after_s == 3.0
    assert caught.value.retryable is True


def test_rate_limit_without_header():
    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(429, json={})

    provider, client = make_provider(handler)
    try:
        with pytest.raises(LlmRateLimited) as caught:
            provider.complete(TextRequest(prompt="hi"), make_budget())
    finally:
        client.close()

    assert caught.value.retry_after_s is None


def test_server_error_is_retryable_unavailable():
    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, text="upstream down")

    provider, client = make_provider(handler)
    try:
        with pytest.raises(LlmUnavailable) as caught:
            provider.complete(TextRequest(prompt="hi"), make_budget())
    finally:
        client.close()

    assert caught.value.retryable is True


def test_bad_request_is_not_retryable():
    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(400, json={"error": "bad"})

    provider, client = make_provider(handler)
    try:
        with pytest.raises(LlmRejected) as caught:
            provider.complete(TextRequest(prompt="hi"), make_budget())
    finally:
        client.close()

    assert caught.value.retryable is False


def test_connection_error_maps_to_unavailable():
    def handler(_request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused")

    provider, client = make_provider(handler)
    try:
        with pytest.raises(LlmUnavailable):
            provider.complete(TextRequest(prompt="hi"), make_budget())
    finally:
        client.close()


def test_timeout_maps_to_timeout():
    def handler(_request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectTimeout("too slow")

    provider, client = make_provider(handler)
    try:
        with pytest.raises(LlmTimeout):
            provider.complete(TextRequest(prompt="hi"), make_budget())
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 响应体校验与上限
# ---------------------------------------------------------------------------


def test_non_json_body_is_invalid_output():
    provider, client = make_provider(
        lambda _request: httpx2.Response(200, text="<html>not json</html>")
    )
    try:
        with pytest.raises(LlmInvalidOutput):
            provider.complete(TextRequest(prompt="hi"), make_budget())
    finally:
        client.close()


def test_missing_choices_is_invalid_output():
    provider, client = make_provider(lambda _request: httpx2.Response(200, json={"model": "m"}))
    try:
        with pytest.raises(LlmInvalidOutput):
            provider.complete(TextRequest(prompt="hi"), make_budget())
    finally:
        client.close()


def test_non_string_content_is_invalid_output():
    payload = {"choices": [{"message": {"content": {"nested": True}}}]}
    provider, client = make_provider(lambda _request: httpx2.Response(200, json=payload))
    try:
        with pytest.raises(LlmInvalidOutput):
            provider.complete(TextRequest(prompt="hi"), make_budget())
    finally:
        client.close()


def test_oversized_response_is_rejected_while_reading():
    payload = ok_payload("x" * 5000)
    provider, client = make_provider(
        lambda _request: httpx2.Response(200, json=payload), max_response_bytes=1024
    )
    try:
        with pytest.raises(LlmInvalidOutput) as caught:
            provider.complete(TextRequest(prompt="hi"), make_budget())
    finally:
        client.close()

    assert "size limit" in str(caught.value)


# ---------------------------------------------------------------------------
# 总预算：慢滴响应必须在块边界上被截断（2026-10-30）
# ---------------------------------------------------------------------------


def _drip_handler(*, chunks: int, delay_s: float, closed: list[bool]):
    """每 `delay_s` 吐一小块，**每一块都远快于 read 超时**。"""

    def handler(_request: httpx2.Request) -> httpx2.Response:
        def body():
            try:
                for _ in range(chunks):
                    time.sleep(delay_s)
                    yield b'{"choices":[{"message":{"content":"'
            finally:
                # 生成器被 close()（或被打断）时一定走这里。
                # 用它证明"停止读取并释放连接"真的发生了，而不只是返回了一个异常。
                closed.append(True)

        return httpx2.Response(200, content=body())

    return handler


def test_slow_drip_stream_is_cut_off_at_the_total_deadline():
    """每块都在 read 超时之内，但整体远超预算 —— 必须在块边界被截断。

    这条用例专门盯住"单次读取超时 ≠ 整次调用 deadline"：`read_s=2.0` 远大于
    总预算 0.4s，只看 read 超时的话，这个响应可以一直读下去（200 × 20ms）。
    """
    closed: list[bool] = []
    provider, client = make_provider(_drip_handler(chunks=200, delay_s=0.02, closed=closed))
    budget = TimeBudget.starting(total_s=0.4, connect_s=0.2, read_s=2.0)

    started = time.monotonic()
    try:
        with pytest.raises(LlmTimeout) as caught:
            provider.complete(TextRequest(prompt="hi"), budget)
        elapsed = time.monotonic() - started
    finally:
        client.close()

    assert "total time budget" in str(caught.value)
    assert elapsed < 1.5, f"应当在预算附近中止，实际 {elapsed:.2f}s"
    assert closed == [True], "响应流没有被关闭：连接会留在池里"


def test_drip_stream_that_finishes_in_time_is_accepted():
    """反向对照：同样的分块方式，只要在预算内读完就必须正常返回。

    没有这条，上面那条用例可以被"一律读几块就报超时"的假实现蒙过去。
    """
    payload = ok_payload("hello")
    encoded = json.dumps(payload).encode("utf-8")
    pieces = [encoded[:10], encoded[10:25], encoded[25:]]

    def handler(_request: httpx2.Request) -> httpx2.Response:
        def body():
            for piece in pieces:
                time.sleep(0.01)
                yield piece

        return httpx2.Response(200, content=body())

    provider, client = make_provider(handler)
    try:
        response = provider.complete(TextRequest(prompt="hi"), make_budget(total_s=5.0))
    finally:
        client.close()

    assert response.text == "hello"
    assert response.model == "test-model"


def test_exhausted_budget_never_sends_the_request():
    """预算在发请求前就耗尽时，连一次出站连接都不该建立。"""
    calls: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(200, json=ok_payload())

    provider, client = make_provider(handler)
    budget = TimeBudget.starting(total_s=0.05, connect_s=0.05, read_s=0.05)
    time.sleep(0.08)  # 让预算真的过期
    try:
        with pytest.raises(LlmTimeout):
            provider.complete(TextRequest(prompt="hi"), budget)
    finally:
        client.close()

    assert calls == []


# ---------------------------------------------------------------------------
# 配置校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "base_url",
    [
        "",
        "ftp://example.com/v1",
        "file:///etc/passwd",
        "https://user:pass@example.com/v1",
        "https:///nohost",
    ],
)
def test_invalid_base_url_is_rejected(base_url: str):
    with pytest.raises(ValueError):
        OpenAiCompatibleProvider(
            base_url=base_url,
            api_key=DUMMY_KEY,
            model="m",
            max_response_bytes=1024,
        )


def test_missing_api_key_is_rejected():
    with pytest.raises(ValueError):
        OpenAiCompatibleProvider(
            base_url=BASE_URL, api_key="", model="m", max_response_bytes=1024
        )


def test_trailing_slash_is_normalised():
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        return httpx2.Response(200, json=ok_payload())

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    provider = OpenAiCompatibleProvider(
        base_url=BASE_URL + "/",
        api_key=DUMMY_KEY,
        model="m",
        max_response_bytes=1024,
        client=client,
    )
    try:
        provider.complete(TextRequest(prompt="hi"), make_budget())
    finally:
        client.close()

    assert seen == [f"{BASE_URL}/chat/completions"]
