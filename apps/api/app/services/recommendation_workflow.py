"""穿搭推荐的受控流水线（Phase 10）。

这个模块只做**编排**：按固定顺序调用工具与 `RecommendationService.rank()`，
把每一步的状态报给 `StepRecorder`。算法本身一行都没有搬过来 —— 规则组合在
`recommendation_rules`，模型增强与降级在 `recommendation_service`。

## 为什么"验证输入"还要再做一次

HTTP 层已经用 pydantic 校验过一遍（超长备注、越界 variant 都是 422）。这里再核
一次不是重复劳动，而是因为流水线将来可能被别的入口调用（例如定时任务、另一个
端点），而**边界检查应该跟着边界走**，不能靠"调用方一定校验过"这种假设。
两次检查用同一组常量，所以不会出现"schema 允许 200 字、工作流只认 80 字"。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime

from app.models.enums import OutfitOccasion
from app.services.outfit_weather import OutfitWeather
from app.services.recommendation_service import RecommendationResult, RecommendationService
from app.services.recommendation_tools import ToolName, ToolRegistry
from app.services.workflow import StepRecorder, StepStatus, WorkflowInputRejected

logger = logging.getLogger(__name__)

#: 备注长度上限。**唯一真源**：HTTP schema 与工作流边界检查都指向这里。
MAX_NOTE_CHARS = 200
#: "换一批"的最大轮换位。再大就只是绕圈重复了。
MAX_VARIANT = 20


@dataclass(frozen=True)
class RecommendationOutcome:
    """流水线的产出：结果本身 + 用来提交反馈的凭据 id。

    `recommendation_id` 为 `None` 有两种合法原因：没有候选可反馈（空衣柜），
    或凭据没写成功（此时步骤会被标成 `degraded`）。两种情况下界面都不该显示
    反馈按钮 —— 没有凭据就没有可验证的目标。
    """

    result: RecommendationResult
    recommendation_id: str | None = None


@dataclass(frozen=True)
class RecommendationInput:
    """流水线的输入。刻意是纯数据：不含用户 id、不含衣物 id、不含任何授权信息。

    归属在这一层之下就不存在"可传"的入口 —— 仓储构造时已绑定 `UserContext`。
    """

    worn_on: date | None
    occasion: OutfitOccasion
    note: str | None
    variant: int
    use_model: bool
    weather: OutfitWeather | None = None


def run_recommendation(
    recorder: StepRecorder,
    *,
    service: RecommendationService,
    request: RecommendationInput,
    max_items: int,
) -> RecommendationOutcome:
    """执行一条固定流水线并返回结果。

    步骤顺序**不可由调用方指定**：没有"跳过某一步"或"先跑模型再读库"的参数。
    """
    with recorder.step("validate_input"):
        worn_on = request.worn_on or date.today()
        _assert_bounds(request)
        weather = request.weather
        if weather and not weather.applies_to(worn_on, datetime.now(UTC)):
            weather = None

    # 工具层是唯一的数据入口：固定白名单、结构化参数、全部只读。
    tools = ToolRegistry(service)

    with recorder.step("read_wardrobe"):
        wardrobe, total = tools.invoke(ToolName.wardrobe_read.value, {"limit": max_items})

    with recorder.step("read_preferences"):
        style, avoid = tools.invoke(ToolName.preferences_read.value, {})

    with recorder.step("read_feedback"):
        signals = tools.invoke(ToolName.feedback_read.value, {})

    # `rank()` 内部会继续报 `build_candidates` / `model_enhance` / `validate_output`，
    # 并把取消当成异常抛出来 —— 因此取消能发生在模型调用之前。
    result = service.rank(
        wardrobe=wardrobe,
        wardrobe_total=total,
        style=style,
        avoid=avoid,
        worn_on=worn_on,
        occasion=request.occasion,
        note=request.note,
        variant=request.variant,
        use_model=request.use_model,
        on_step=recorder,
        time_budget_s=recorder.remaining_s(),
        disliked_signatures=signals.disliked,
        liked_signatures=signals.liked,
        weather=weather,
    )
    if weather and result.candidates:
        result = replace(result, weather=weather)

    if result.fallback_reason is not None:
        # 结果可用，但有一条路径降级了 —— 终态要如实标成 completed_degraded。
        recorder.degrade(result.fallback_reason.value)

    # 落一条**可验证凭据**：反馈必须指向服务端真正给过的一套候选。
    # 写失败不影响这次推荐（用户仍能看到结果），只是这次不能反馈 ——
    # 因此步骤标 `degraded` 而不是让整次运行失败。
    try:
        recommendation_id = service.record_receipt(result)
    except Exception:  # noqa: BLE001 - 凭据是可选的附加能力，不能拖垮推荐
        logger.warning("recommendation.receipt not persisted")
        recorder.note("record_receipt", StepStatus.degraded, "receipt_write_failed")
        recommendation_id = None
    else:
        recorder.note(
            "record_receipt",
            StepStatus.succeeded if recommendation_id else StepStatus.skipped,
            "persisted" if recommendation_id else "no_candidates",
        )

    return RecommendationOutcome(result=result, recommendation_id=recommendation_id)


def _assert_bounds(request: RecommendationInput) -> None:
    if request.note is not None and len(request.note) > MAX_NOTE_CHARS:
        raise WorkflowInputRejected("note is longer than the workflow allows")
    if not 0 <= request.variant <= MAX_VARIANT:
        raise WorkflowInputRejected("variant is out of range")


__all__ = [
    "MAX_NOTE_CHARS",
    "MAX_VARIANT",
    "RecommendationInput",
    "RecommendationOutcome",
    "run_recommendation",
]
