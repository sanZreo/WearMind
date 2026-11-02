"""推荐服务编排的测试（Phase 8）。

不打数据库、不联网：两个仓储用桩，模型用 `FakeProvider` / `UnconfiguredProvider` 与
脚本化响应。覆盖的是**降级语义**这个最容易出错、也最容易自欺的部分：

| 场景 | 期望 |
|---|---|
| 没请求模型增强 | `source=rules`，一次模型调用都不发 |
| Fake 适配器 | 不调用，`fallback_reason=fake_provider`（不许把假数据当模型结果） |
| 未配置 | 不调用，`not_configured` |
| 隐私 `local_only` | 不调用，`privacy_local_only` |
| 超时 / 401 | 降级并写明原因，规则结果照常返回 |
| 幻觉编号 / 重复编号 / 空理由 / 非 JSON | 整体拒绝，`invalid_output` |
| 合法输出 | `source=model`，顺序按模型给出的优先级，理由标注来源 |
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from types import SimpleNamespace

import pytest
from app.core.config import Settings
from app.llm import LlmClient
from app.llm.errors import LlmAuthError, LlmTimeout
from app.llm.providers import FakeProvider, UnconfiguredProvider
from app.models.enums import OutfitOccasion
from app.services.recommendation_rules import PlanStatus
from app.services.recommendation_service import (
    FallbackReason,
    RecommendationService,
)

from tests.llm_stubs import ScriptedProvider

TODAY = date(2026, 10, 30)


# ---------------------------------------------------------------------------
# 桩
# ---------------------------------------------------------------------------


@dataclass
class _Row:
    """够用的衣物行：只有推荐真正用到的字段。"""

    id: int
    name: str
    category: str
    color: str | None


class _ItemRepo:
    def __init__(self, rows: list[tuple[_Row, bool]]) -> None:
        self._rows = rows
        self.limit: int | None = None

    def list_items_with_image(self, *, limit: int) -> list[tuple[_Row, bool]]:
        self.limit = limit
        return self._rows[:limit]

    def count_items(self) -> int:
        return len(self._rows)


class _PrefRepo:
    def __init__(self, tags: list[SimpleNamespace]) -> None:
        self._tags = tags

    def list_tags(self) -> list[SimpleNamespace]:
        return list(self._tags)


def tag(kind: str, label: str, source: str = "user_explicit") -> SimpleNamespace:
    return SimpleNamespace(kind=kind, label=label, source=source)


WARDROBE = [
    (_Row(1, "白色衬衫", "top", "白色"), True),
    (_Row(2, "灰色针织衫", "top", "灰色"), False),
    (_Row(3, "牛仔裤", "bottom", "蓝色"), True),
    (_Row(4, "小白鞋", "shoes", "白色"), True),
]


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "llm_provider": "fake",
        "llm_total_timeout_s": 30.0,
        "llm_connect_timeout_s": 3.0,
        "llm_read_timeout_s": 20.0,
        "llm_max_retries": 0,
        "recommendation_enhance_timeout_s": 8.0,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def make_service(
    *,
    rows: list[tuple[_Row, bool]] | None = None,
    tags: list[SimpleNamespace] | None = None,
    provider: object | None = None,
    **settings_overrides: object,
) -> tuple[RecommendationService, LlmClient, _ItemRepo]:
    settings = make_settings(**settings_overrides)
    llm = LlmClient(settings, provider=provider or ScriptedProvider(), sleep=lambda _s: None)
    items = _ItemRepo(WARDROBE if rows is None else rows)
    service = RecommendationService(
        items=items,  # type: ignore[arg-type]
        preferences=_PrefRepo(tags or []),  # type: ignore[arg-type]
        llm=llm,
        settings=settings,
    )
    return service, llm, items


def run(service: RecommendationService, *, use_model: bool = False, note: str | None = None):
    return service.recommend(
        worn_on=TODAY,
        occasion=OutfitOccasion.casual,
        note=note,
        variant=0,
        use_model=use_model,
    )


def ranking(*entries: tuple[int, str]) -> str:
    return json.dumps(
        {"entries": [{"candidate_id": cid, "reason": reason} for cid, reason in entries]},
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# 规则路径
# ---------------------------------------------------------------------------


def test_empty_wardrobe_short_circuits_before_any_model_call():
    provider = FakeProvider()
    service, _llm, _items = make_service(rows=[], provider=provider)

    result = run(service, use_model=True)

    assert result.status is PlanStatus.empty_wardrobe
    assert result.candidates == ()
    assert provider.calls == []


def test_rules_only_never_touches_the_model():
    provider = FakeProvider()
    service, _llm, _items = make_service(provider=provider)

    result = run(service, use_model=False)

    assert result.source == "rules"
    assert result.fallback_reason is None
    assert provider.calls == []
    assert len(result.candidates) >= 1
    assert all(entry.reason_source == "rules" for entry in result.candidates)


def test_only_explicit_preferences_are_used():
    """`model_inferred` 将来会有生产者，但它不该被当成"用户自己说的话"塞进提示词。"""
    provider = ScriptedProvider([ranking((1, "ok"))])
    service, _llm, _items = make_service(
        provider=provider,
        tags=[tag("style", "简约"), tag("style", "复古", source="model_inferred")],
    )

    result = run(service, use_model=True)

    assert result.source == "model"
    prompt = provider.calls[0].prompt
    assert "简约" in prompt
    assert "复古" not in prompt


# ---------------------------------------------------------------------------
# 不该调用模型的三种情况
# ---------------------------------------------------------------------------


def test_fake_provider_is_never_presented_as_a_model_result():
    provider = FakeProvider()
    service, _llm, _items = make_service(provider=provider)

    result = run(service, use_model=True)

    assert result.source == "rules"
    assert result.fallback_reason is FallbackReason.fake_provider
    assert result.model is None
    assert provider.calls == [], "Fake 一次都不该被调用"


def test_unconfigured_provider_degrades_instead_of_pretending():
    provider = UnconfiguredProvider(provider="online", model="m", reason="未配置")
    service, _llm, _items = make_service(provider=provider)

    result = run(service, use_model=True)

    assert result.source == "rules"
    assert result.fallback_reason is FallbackReason.not_configured
    assert result.candidates, "降级后仍必须给出规则结果"


def test_privacy_local_only_blocks_the_model_path():
    provider = ScriptedProvider([ranking((1, "ok"))])
    service, _llm, _items = make_service(provider=provider, privacy_mode="local_only")

    result = run(service, use_model=True)

    assert result.source == "rules"
    assert result.fallback_reason is FallbackReason.privacy_local_only
    assert provider.calls == []


# ---------------------------------------------------------------------------
# 模型调用失败
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "expected"),
    [(LlmTimeout("slow"), FallbackReason.timeout), (LlmAuthError("401"), FallbackReason.auth_failed)],
)
def test_model_failures_degrade_with_the_right_reason(error: Exception, expected: FallbackReason):
    service, _llm, _items = make_service(provider=ScriptedProvider(error=error))

    result = run(service, use_model=True)

    assert result.source == "rules"
    assert result.fallback_reason is expected
    assert result.model is None
    assert result.candidates


def test_unexpected_exception_does_not_escape():
    service, _llm, _items = make_service(provider=ScriptedProvider(error=RuntimeError("boom")))

    result = run(service, use_model=True)

    assert result.source == "rules"
    assert result.fallback_reason is FallbackReason.unexpected_error


# ---------------------------------------------------------------------------
# 模型输出的校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "why"),
    [
        (json.dumps({"entries": [{"candidate_id": 99, "reason": "编造的"}]}, ensure_ascii=False), "幻觉编号"),
        (
            json.dumps(
                {"entries": [{"candidate_id": 1, "reason": "a"}, {"candidate_id": 1, "reason": "b"}]},
                ensure_ascii=False,
            ),
            "重复编号",
        ),
        (json.dumps({"entries": [{"candidate_id": 1, "reason": "   "}]}, ensure_ascii=False), "空理由"),
        (json.dumps({"entries": [{"candidate_id": 1, "reason": "x", "extra": 1}]}), "多余字段"),
        (json.dumps({"entries": []}), "空列表"),
        ("这不是 JSON", "非 JSON"),
        (json.dumps({"entries": [{"candidate_id": 1}]}), "缺字段"),
    ],
)
def test_invalid_model_output_is_rejected_as_a_whole(payload: str, why: str):
    service, _llm, _items = make_service(provider=ScriptedProvider([payload]))

    result = run(service, use_model=True)

    assert result.source == "rules", why
    assert result.fallback_reason is FallbackReason.invalid_output, why
    assert all(entry.reason_source == "rules" for entry in result.candidates), why


def test_valid_model_output_reorders_and_replaces_reasons():
    payload = ranking((2, "这套更沉稳，适合日常"), (1, "基础款，最稳妥"))
    service, _llm, _items = make_service(provider=ScriptedProvider([payload]))

    result = run(service, use_model=True)

    assert result.source == "model"
    assert result.fallback_reason is None
    assert result.model is not None and result.model.fake is False
    assert [entry.candidate.candidate_id for entry in result.candidates[:2]] == [2, 1]
    assert result.candidates[0].reason_source == "model"
    assert result.candidates[0].candidate.reasons == ("这套更沉稳，适合日常",)


def test_candidates_omitted_by_the_model_keep_the_rule_reason():
    payload = ranking((2, "这套更沉稳"))
    service, _llm, _items = make_service(provider=ScriptedProvider([payload]))

    result = run(service, use_model=True)

    assert result.source == "model"
    assert result.candidates[0].candidate.candidate_id == 2
    assert result.candidates[0].reason_source == "model"
    # 剩下的是规则结果，来源也如实标成 rules
    assert result.candidates[1].reason_source == "rules"
    assert result.candidates[1].candidate.reasons


def test_model_reason_is_treated_as_untrusted_text():
    payload = ranking((1, "第一行\n第二行\x00 $ rm -rf / ; DROP TABLE items;"))
    service, _llm, _items = make_service(provider=ScriptedProvider([payload]))

    result = run(service, use_model=True)

    reason = result.candidates[0].candidate.reasons[0]
    # 控制字符被清掉、空白被压缩，但它仍然只是一个字符串 —— 不执行、不解释
    assert "\n" not in reason and "\x00" not in reason
    assert reason.startswith("第一行 第二行")


# ---------------------------------------------------------------------------
# 提示词内容与规模
# ---------------------------------------------------------------------------


def test_prompt_contains_only_the_minimum_fields():
    provider = ScriptedProvider([ranking((1, "ok"))])
    service, _llm, _items = make_service(provider=provider, tags=[tag("style", "简约")])

    run(service, use_model=True, note="今天降温")

    prompt = provider.calls[0].prompt
    assert "今天降温" in prompt
    assert "简约" in prompt
    # 衣物名称会发出去（这是解释所必需的），但**编号、图片、账号信息不会**
    assert "白色衬衫" in prompt
    for forbidden in ("item_id", "public_id", "email", "image", "http://"):
        assert forbidden not in prompt

    payload = json.loads(prompt)
    assert set(payload) == {"occasion", "worn_on", "note", "preferences", "candidates"}
    assert all("item_id" not in item for cand in payload["candidates"] for item in cand["items"])


def test_prompt_is_bounded_by_the_wardrobe_cap():
    # 上下装交错，否则"前 60 件全是上装"会先被判成"缺少下装"，根本走不到模型
    rows: list[tuple[_Row, bool]] = []
    for index in range(200):
        rows.append((_Row(1000 + index, f"衣物{index}", "top", None), False))
        rows.append((_Row(2000 + index, f"下装{index}", "bottom", None), False))
    provider = ScriptedProvider([ranking((1, "ok"))])
    service, _llm, items = make_service(rows=rows, provider=provider)

    run(service, use_model=True)

    assert items.limit == 60, "仓储查询必须有上限"
    assert len(provider.calls[0].prompt) <= 8000


# ---------------------------------------------------------------------------
# 透明度：这次到底用了多少件衣物
# ---------------------------------------------------------------------------


def test_wardrobe_counts_are_reported_when_nothing_is_truncated():
    service, _llm, items = make_service()

    result = run(service)

    assert result.wardrobe_total == len(WARDROBE)
    assert result.wardrobe_considered == len(WARDROBE)
    assert items.limit == 60


def test_wardrobe_counts_expose_truncation():
    """衣柜 120 件、上限 60 件时，必须能说出"另外 60 件没有参与"。"""
    rows: list[tuple[_Row, bool]] = []
    for index in range(60):
        rows.append((_Row(1000 + index, f"上装{index}", "top", None), False))
        rows.append((_Row(2000 + index, f"下装{index}", "bottom", None), False))
    service, _llm, _items = make_service(rows=rows)

    result = run(service)

    assert result.wardrobe_total == 120
    assert result.wardrobe_considered == 60
    assert result.wardrobe_considered < result.wardrobe_total


def test_empty_wardrobe_still_reports_counts():
    service, _llm, _items = make_service(rows=[])

    result = run(service)

    assert result.wardrobe_total == 0
    assert result.wardrobe_considered == 0
