"""DeepSeek 连接探针的最小验证（Mock，不触网）。

## 钉住四件事

1. **只有明确的 DeepSeek 端点**才附加 `{"thinking":{"type":"disabled"}}`；
   通用 OpenAI 兼容请求的 payload 一个字节都不变。
2. 探针**零重试**：`llm_max_retries=0`，一次请求失败就结束。
3. 输出上限有界（`PROBE_MAX_OUTPUT_TOKENS`），不会因思考模式无限生成。
4. 失败分类可区分：截断 / 空内容 / 认证 / 连接失败。
"""

from __future__ import annotations

import base64
import json
import os
import uuid
from types import SimpleNamespace
from typing import ClassVar

import httpx2
import pytest
from app.core.config import Settings
from app.core.model_key_crypto import ModelKeyBox
from app.llm import (
    LlmAuthError,
    LlmClient,
    LlmEmptyOutput,
    LlmError,
    LlmTruncated,
    TextRequest,
    TimeBudget,
    VisionRequest,
)
from app.llm.providers.openai_compat import OpenAiCompatibleProvider
from app.models.model_catalog import ModelCatalogEntry, ModelProvider
from app.models.user_model import UserModelConfig
from app.services import user_model_service
from pydantic import BaseModel
from sqlalchemy.orm import Session as DbSession

from tests.factories import make_context, make_user

BASE_URL = "https://api.deepseek.com/v1"
KEY = "sk-probe-not-a-real-key"


def _budget() -> TimeBudget:
    return TimeBudget.starting(total_s=5.0, connect_s=1.0, read_s=2.0)


def _payload(content: str = '{"answer":"ok"}', finish_reason: str | None = "stop") -> dict:
    return {
        "model": "deepseek-flash",
        "choices": [
            {
                "finish_reason": finish_reason,
                "message": {"role": "assistant", "content": content},
            }
        ],
    }


def _provider(handler, *, thinking_disabled: bool = False):
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    provider = OpenAiCompatibleProvider(
        base_url=BASE_URL,
        api_key=KEY,
        model="deepseek-flash",
        max_response_bytes=64 * 1024,
        thinking_disabled=thinking_disabled,
        client=client,
    )
    return provider, client


# ---------------------------------------------------------------------------
# 请求参数：只对 explicit DeepSeek 生效
# ---------------------------------------------------------------------------


def test_thinking_disabled_is_sent_only_when_requested():
    seen: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(request.content))
        return httpx2.Response(200, json=_payload())

    deepseek, deepseek_client = _provider(handler, thinking_disabled=True)
    try:
        deepseek.complete(TextRequest(prompt="hi", max_output_tokens=256), _budget())
    finally:
        deepseek_client.close()

    generic, generic_client = _provider(handler, thinking_disabled=False)
    try:
        generic.complete(TextRequest(prompt="hi", max_output_tokens=256), _budget())
    finally:
        generic_client.close()

    assert seen[0]["thinking"] == {"type": "disabled"}
    # 通用兼容请求不得多出任何 DeepSeek 专有字段
    assert "thinking" not in seen[1]
    assert seen[0]["max_tokens"] == seen[1]["max_tokens"] == 256


def test_thinking_disabled_applies_to_vision_payload():
    seen: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(request.content))
        return httpx2.Response(200, json=_payload())

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    provider = OpenAiCompatibleProvider(
        base_url=BASE_URL,
        api_key=KEY,
        model="deepseek-flash",
        max_response_bytes=64 * 1024,
        vision=True,
        thinking_disabled=True,
        client=client,
    )
    try:
        provider.complete_vision(
            VisionRequest(
                image=b"\x89PNG\r\n\x1a\n", media_type="image/png", prompt="what is this"
            ),
            _budget(),
        )
    finally:
        client.close()

    assert seen[0]["thinking"] == {"type": "disabled"}


# ---------------------------------------------------------------------------
# 输出截断 / 空内容：与认证失败、连接失败分开
# ---------------------------------------------------------------------------


def test_finish_reason_length_maps_to_truncated():
    provider, client = _provider(
        lambda _request: httpx2.Response(200, json=_payload('{"ans', "length"))
    )
    try:
        with pytest.raises(LlmTruncated) as caught:
            provider.complete(TextRequest(prompt="hi"), _budget())
    finally:
        client.close()
    assert caught.value.category.value == "truncated"


def test_empty_content_maps_to_empty_output():
    provider, client = _provider(
        lambda _request: httpx2.Response(200, json=_payload("", "stop"))
    )
    try:
        with pytest.raises(LlmEmptyOutput) as caught:
            provider.complete(TextRequest(prompt="hi"), _budget())
    finally:
        client.close()
    assert caught.value.category.value == "empty_output"


def test_whitespace_only_content_is_empty_output():
    provider, client = _provider(
        lambda _request: httpx2.Response(200, json=_payload("   \n", "stop"))
    )
    try:
        with pytest.raises(LlmEmptyOutput):
            provider.complete(TextRequest(prompt="hi"), _budget())
    finally:
        client.close()


def _connect_error(_request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("boom")


def test_auth_and_connection_failures_keep_their_own_categories():
    cases = [
        (lambda _r: httpx2.Response(401, json={"error": "bad key"}), LlmAuthError, "auth_failed"),
        (_connect_error, LlmError, "unavailable"),
    ]
    for handler, expected_type, category in cases:
        provider, client = _provider(handler)
        try:
            with pytest.raises(expected_type) as caught:
                provider.complete(TextRequest(prompt="hi"), _budget())
        finally:
            client.close()
        assert caught.value.category.value == category


def test_probe_client_does_not_retry_on_server_error():
    """零重试：503 是可重试类别，但探针设置 `max_retries=0` 后只发一次。"""
    calls: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(503, json={"error": "busy"})

    settings = Settings(
        _env_file=None,
        app_env="development",
        llm_max_retries=0,
        llm_max_output_tokens=256,
    )
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    provider = OpenAiCompatibleProvider(
        base_url=BASE_URL,
        api_key=KEY,
        model="deepseek-flash",
        max_response_bytes=64 * 1024,
        thinking_disabled=True,
        client=client,
    )
    llm = LlmClient(settings, provider=provider)
    try:
        with pytest.raises(LlmError):
            llm.generate_structured(
                TextRequest(prompt="hi", max_output_tokens=64),
                BaseModel,
                total_timeout_s=5.0,
            )
    finally:
        llm.close()

    assert len(calls) == 1
    assert calls[0].headers["Authorization"] == f"Bearer {KEY}"


# ---------------------------------------------------------------------------
# 服务层接线：DeepSeek 才关思考、预算有界、仍然零重试
# ---------------------------------------------------------------------------


class _CapturingProvider:
    captured: ClassVar[list[dict]] = []

    def __init__(self, **kwargs: object) -> None:
        type(self).captured.append(kwargs)
        self.info = SimpleNamespace(model=str(kwargs.get("model", "")), fake=False)

    def close(self) -> None:
        return


class _FakeLlmClient:
    captured: ClassVar[list[dict]] = []
    script: ClassVar[dict[str, object]] = {"kind": "ok"}

    def __init__(self, settings, *, provider=None) -> None:
        type(self).captured.append({"settings": settings, "provider": provider})

    def generate_structured(self, request, schema, *, total_timeout_s):
        type(self).captured[-1]["request"] = request
        type(self).captured[-1]["total_timeout_s"] = total_timeout_s
        kind = type(self).script.get("kind")
        if kind == "truncated":
            raise LlmTruncated("model response was truncated at the max_tokens limit")
        if kind == "empty":
            raise LlmEmptyOutput("model response contained no text")
        return SimpleNamespace(latency_ms=17)

    def close(self) -> None:
        return


@pytest.fixture
def probe_env(db_session: DbSession, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(user_model_service, "OpenAiCompatibleProvider", _CapturingProvider)
    monkeypatch.setattr(user_model_service, "LlmClient", _FakeLlmClient)
    _CapturingProvider.captured = []
    _FakeLlmClient.captured = []
    _FakeLlmClient.script = {"kind": "ok"}
    secret = base64.b64encode(os.urandom(32)).decode("ascii")
    settings = Settings(_env_file=None, app_env="development", model_key_master_secret=secret)
    return db_session, settings, ModelKeyBox(secret)


def _config(db: DbSession, box: ModelKeyBox, *, base_url: str, model_key: str):
    user = make_user(db, f"probe-{uuid.uuid4().hex[:8]}")
    provider = ModelProvider(
        slug=f"probe-{uuid.uuid4().hex[:8]}",
        display_name="probe",
        protocol="openai_compatible",
        base_url=base_url,
    )
    db.add(provider)
    db.flush()
    db.add(
        ModelCatalogEntry(
            provider_id=provider.id,
            model_key=model_key,
            display_name=model_key,
            supports_vision=False,
        )
    )
    db.flush()
    config = UserModelConfig(
        user_id=user.id,
        provider_id=provider.id,
        model_key=model_key,
        display_name=f"cfg-{uuid.uuid4().hex[:6]}",
        secret_ciphertext=box.encrypt(KEY, user_id=user.id),
    )
    db.add(config)
    db.flush()
    return make_context(user), config


def test_service_sends_non_thinking_probe_to_deepseek(probe_env):
    db, settings, box = probe_env
    ctx, config = _config(db, box, base_url=BASE_URL, model_key="deepseek-flash")

    outcome = user_model_service.test_text(db, ctx, config.id, settings=settings)

    assert outcome.status == "ok"
    provider_kwargs = _CapturingProvider.captured[0]
    assert provider_kwargs["thinking_disabled"] is True
    first = _FakeLlmClient.captured[0]
    call = first["settings"]
    assert call.llm_max_retries == 0
    assert call.llm_max_output_tokens == user_model_service.PROBE_MAX_OUTPUT_TOKENS
    assert user_model_service.PROBE_MAX_OUTPUT_TOKENS == 256
    assert first["request"].max_output_tokens == 256
    assert first["total_timeout_s"] == 15.0


def test_service_does_not_send_thinking_flag_to_generic_provider(probe_env):
    db, settings, box = probe_env
    ctx, config = _config(
        db,
        box,
        base_url="https://other.example.test/v1",
        model_key="other-chat",
    )

    outcome = user_model_service.test_text(db, ctx, config.id, settings=settings)

    assert outcome.status == "ok"
    assert _CapturingProvider.captured[0]["thinking_disabled"] is False


@pytest.mark.parametrize(
    ("script_kind", "expected_category", "expected_class"),
    [
        ("truncated", "truncated", "LlmTruncated"),
        ("empty", "empty_output", "LlmEmptyOutput"),
    ],
)
def test_service_reports_probe_failure_category(
    probe_env, script_kind, expected_category, expected_class
):
    db, settings, box = probe_env
    _FakeLlmClient.script = {"kind": script_kind}
    ctx, config = _config(db, box, base_url=BASE_URL, model_key="deepseek-flash")

    outcome = user_model_service.test_text(db, ctx, config.id, settings=settings)

    assert outcome.status == "failed"
    assert outcome.error_class == expected_category
    assert config.last_test_status == "failed"
    assert config.last_test_error_class == expected_class


# ---------------------------------------------------------------------------
# 业务调用也要继承同一套供应商策略
# ---------------------------------------------------------------------------


def test_business_calls_inherit_the_non_thinking_policy(monkeypatch, db_session):
    """识别/推荐走的是 `model_routing`，不能只有"测试连接"关思考。

    DeepSeek 默认开思考，推理 token 计入 max_tokens；识别与排序的预算都只有
    256，思考会把内容挤空 —— 表现成"探针成功、业务永远失败"。
    """
    from types import SimpleNamespace

    from app.services import model_routing

    captured: list[dict] = []

    class _Provider:
        def __init__(self, **kwargs):
            captured.append(kwargs)
            self.info = SimpleNamespace(
                provider="openai_compatible",
                model=kwargs.get("model", "m"),
                capabilities=frozenset(),
                fake=False,
                unavailable_reason=None,
                label=None,
                billing="none",
            )

        def close(self):
            return None

    monkeypatch.setattr(model_routing, "OpenAiCompatibleProvider", _Provider)

    def _run(slug: str, host: str) -> dict:
        provider = SimpleNamespace(
            slug=slug, base_url=f"https://{host}/v1", display_name="DeepSeek"
        )
        entry = SimpleNamespace(model_key="deepseek-flash", supports_vision=True)
        resolved = SimpleNamespace(
            config=SimpleNamespace(id=7777), provider=provider, entry=entry, api_key="sk-x"
        )
        monkeypatch.setattr(
            user_model_service, "resolve_personal", lambda *a, **k: resolved
        )
        model_routing.reset()
        client = model_routing.personal_client(  # type: ignore[arg-type]
            db_session, None, 7777, Settings(_env_file=None)
        )
        client.close()
        return captured[-1]

    deepseek = _run("deepseek", "api.deepseek.com")
    assert deepseek["thinking_disabled"] is True
    assert deepseek["billing"] == "personal"
    assert deepseek["provider_label"] == "DeepSeek"

    generic = _run("openrouter", "openrouter.example.test")
    assert generic["thinking_disabled"] is False, "通用兼容端点不该收到 DeepSeek 专有字段"
