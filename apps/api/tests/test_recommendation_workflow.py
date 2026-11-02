"""受控流水线的编排测试（Phase 10）。

这里验证的是"工作流真的按固定顺序走完、并且真的被边界挡住"：

- 六步顺序固定，且不超过 `MAX_STEPS`；
- 取消之后**一次模型调用都不发生**（不是"调用了但丢掉结果"）；
- 模型降级会被标成 `completed_degraded`，而不是"看起来成功的 completed"；
- 超出工作流边界的输入在进入模型之前就被拒。

算法本身（怎么组合、怎么打分）不在这里测 —— 那是 `test_recommendation_rules.py`
与 `test_recommendation_service.py` 的事。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from types import SimpleNamespace

import pytest
from app.core.config import Settings
from app.llm import LlmClient
from app.llm.providers import UnconfiguredProvider
from app.models.enums import OutfitOccasion
from app.services.recommendation_service import RecommendationService
from app.services.recommendation_workflow import (
    MAX_NOTE_CHARS,
    RecommendationInput,
    run_recommendation,
)
from app.services.workflow import (
    MAX_STEPS,
    CancellationToken,
    StepStatus,
    WorkflowOutcome,
    WorkflowRunner,
)

from tests.llm_stubs import ScriptedProvider

TODAY = date(2026, 10, 30)


@dataclass
class _Row:
    id: int
    name: str
    category: str
    color: str | None


class _ItemRepo:
    def __init__(self, rows: list[tuple[_Row, bool]]) -> None:
        self._rows = rows

    def list_items_with_image(self, *, limit: int) -> list[tuple[_Row, bool]]:
        return self._rows[:limit]

    def count_items(self) -> int:
        return len(self._rows)


class _PrefRepo:
    def __init__(self, tags: list[SimpleNamespace] | None = None) -> None:
        self._tags = tags or []

    def list_tags(self) -> list[SimpleNamespace]:
        return list(self._tags)


WARDROBE = [
    (_Row(1, "白衬衫", "top", "白色"), False),
    (_Row(2, "牛仔裤", "bottom", "蓝色"), False),
    (_Row(3, "小白鞋", "shoes", "白色"), False),
]


def make_service(provider=None) -> RecommendationService:
    settings = Settings(_env_file=None, llm_provider="fake")
    return RecommendationService(
        items=_ItemRepo(WARDROBE),
        preferences=_PrefRepo([SimpleNamespace(kind="style", label="简约", source="user_explicit")]),
        llm=LlmClient(settings, provider=provider or ScriptedProvider(), sleep=lambda _s: None),
        settings=settings,
    )


def make_input(**overrides) -> RecommendationInput:
    base: dict[str, object] = {
        "worn_on": TODAY,
        "occasion": OutfitOccasion.casual,
        "note": None,
        "variant": 0,
        "use_model": False,
    }
    base.update(overrides)
    return RecommendationInput(**base)


def execute(service, request, *, token=None, runner=None, deadline_s=5.0):
    runner = runner or WorkflowRunner(deadline_s=deadline_s)
    token = token or CancellationToken(runner.deadline_s, clock=runner.clock)
    return runner.execute(
        execution_id="trace-1",
        token=token,
        body=lambda recorder: run_recommendation(
            recorder, service=service, request=request, max_items=60
        ),
    )


# ---------------------------------------------------------------------------
# 顺序与终态
# ---------------------------------------------------------------------------


def test_pipeline_runs_the_fixed_steps():
    service = make_service()

    run = execute(service, make_input())

    assert [step.name for step in run.steps] == [
        "validate_input",
        "read_wardrobe",
        "read_preferences",
        "read_feedback",
        "build_candidates",
        "model_enhance",
        "validate_output",
        "record_receipt",
    ]
    assert run.outcome is WorkflowOutcome.completed
    assert run.result is not None
    assert run.result.result.source == "rules"
    # 桩服务没有凭据仓储：这一步如实标成 skipped，而不是假装写过
    assert run.steps[-1].status is StepStatus.skipped


def test_the_pipeline_is_shorter_than_the_hard_step_limit():
    """固定流水线必须留有余量，否则加一步就会撞上限。"""
    assert MAX_STEPS > 8


def test_model_success_completes_without_degradation():
    provider = ScriptedProvider(['{"entries":[{"candidate_id":1,"reason":"这两件很搭"}]}'])
    service = make_service(provider)

    run = execute(service, make_input(use_model=True))

    assert run.outcome is WorkflowOutcome.completed
    assert run.result is not None
    assert run.result.result.source == "model"
    assert len(provider.calls) == 1
    statuses = {step.name: step.status for step in run.steps}
    assert statuses["model_enhance"] is StepStatus.succeeded
    assert statuses["validate_output"] is StepStatus.succeeded


def test_model_fallback_marks_the_run_as_degraded():
    service = make_service(UnconfiguredProvider(provider="online", model="m", reason="未配置"))

    run = execute(service, make_input(use_model=True))

    assert run.outcome is WorkflowOutcome.completed_degraded
    assert run.reason == "not_configured"
    assert run.result is not None
    assert len(run.result.result.candidates) > 0
    statuses = {step.name: step.status for step in run.steps}
    assert statuses["model_enhance"] is StepStatus.skipped


# ---------------------------------------------------------------------------
# 取消
# ---------------------------------------------------------------------------


def test_a_cancelled_run_never_calls_the_model():
    """取消必须在模型调用**之前**生效：不是"发了请求再把结果丢掉"。"""
    provider = ScriptedProvider(['{"entries":[{"candidate_id":1,"reason":"ok"}]}'])
    service = make_service(provider)
    runner = WorkflowRunner(deadline_s=5.0)
    token = CancellationToken(5.0, clock=runner.clock)
    token.cancel("superseded")

    run = execute(service, make_input(use_model=True), token=token, runner=runner)

    assert run.outcome is WorkflowOutcome.cancelled
    assert run.result is None
    assert provider.calls == []
    assert [step.status for step in run.steps] == [StepStatus.aborted]


def test_an_expired_budget_stops_before_reading_the_wardrobe():
    service = make_service()
    runner = WorkflowRunner(deadline_s=0.0)

    run = execute(service, make_input(), runner=runner, deadline_s=0.0)

    assert run.outcome is WorkflowOutcome.expired
    assert run.result is None


# ---------------------------------------------------------------------------
# 边界
# ---------------------------------------------------------------------------


def test_a_too_long_note_is_rejected_before_any_read():
    service = make_service()

    run = execute(service, make_input(note="字" * (MAX_NOTE_CHARS + 1)))

    assert run.outcome is WorkflowOutcome.failed
    assert run.reason == "input_invalid"
    assert run.steps == () or all(step.status is StepStatus.failed for step in run.steps)


@pytest.mark.parametrize("variant", [-1, 21])
def test_out_of_range_variant_is_rejected(variant):
    service = make_service()

    run = execute(service, make_input(variant=variant))

    assert run.reason == "input_invalid"


def test_empty_wardrobe_is_an_honest_empty_state_not_a_failure():
    service = RecommendationService(
        items=_ItemRepo([]),
        preferences=_PrefRepo(),
        llm=LlmClient(Settings(_env_file=None, llm_provider="fake"), provider=ScriptedProvider()),
        settings=Settings(_env_file=None, llm_provider="fake"),
    )

    run = execute(service, make_input())

    assert run.outcome is WorkflowOutcome.completed
    assert run.result is not None
    assert run.result.result.candidates == ()
    assert run.result.result.wardrobe_total == 0
    # 没有候选就没有可反馈的目标，凭据也不该落
    assert run.result.recommendation_id is None
