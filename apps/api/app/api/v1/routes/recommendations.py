"""穿搭推荐路由（Phase 8 引入，Phase 10 改为受控工作流）。

只有**一个**端点，而且是 POST：它不改任何数据，但需要一个结构化的请求体
（日期、场合、说明、是否允许模型增强），并且每次都会真的去读衣柜、可能发起一次
模型调用 —— 用 GET + 查询串既表达不了 `use_model` 这种"要不要外发"的开关，
也会被中间层缓存。

## 这里的职责边界

路由只做四件事：限流、登记运行、执行流水线、把终态翻译成 HTTP。

- **不**自己读数据（工具层在读）；
- **不**自己做降级判断（服务层在判断）；
- **不**自己拼错误文案（错误类在 `core/errors.py`）。

## 安全

- 归属来自 `UserContext`，请求体里没有任何衣物 id 或 user_id（`extra="forbid"`）；
- 写操作那一套 `Origin` + `CSRF` 依赖照旧施加（它确实会改变服务端状态：花掉配额）；
- 每用户每分钟 20 次，429 带 `Retry-After`；
- 生成推荐**不写库**，因此没有"半条记录"需要清理；
- 终态为取消/超时/失败时**不返回任何候选** —— 半份结果比没有结果更危险。
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Response
from fastapi import status as http_status

from app.api.deps import (
    PreferenceRepositoryDep,
    RateLimiterDep,
    RecommendationServiceDep,
    SessionDep,
    UserContextDep,
    WorkflowRunnerDep,
    require_csrf,
    require_origin,
)
from app.api.v1.schemas.recommendation import (
    CandidateItemOut,
    CandidateOut,
    ExecutionOut,
    ExecutionStepOut,
    ModelUsageOut,
    RecommendationOut,
    RecommendationRequest,
    WardrobeUsageOut,
    WeatherOut,
)
from app.core.config import PrivacyMode, get_settings
from app.core.errors import (
    AppError,
    ModelKeysUnavailable,
    WorkflowCancelled,
    WorkflowFailed,
    WorkflowInputInvalid,
    WorkflowTimeout,
)
from app.core.model_key_crypto import ModelKeyDecryptError
from app.services import model_routing, open_outfit_service
from app.services.rate_limit import KeyKind, enforce, rate_limit_key
from app.services.recommendation_service import (
    WEATHER_NOTE,
    RankedCandidate,
)
from app.services.recommendation_workflow import (
    RecommendationInput,
    RecommendationOutcome,
    run_recommendation,
)
from app.services.workflow import (
    WorkflowOutcome,
    WorkflowRun,
    live_runs,
    new_execution_id,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/recommendations", tags=["recommendations"])


@router.post(
    "/free",
    response_model=open_outfit_service.OpenOutfitResult,
    summary="使用个人模型自由搭配",
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
def create_open_outfit(
    payload: open_outfit_service.OpenOutfitInput,
    response: Response,
    ctx: UserContextDep,
    session: SessionDep,
    preferences: PreferenceRepositoryDep,
    limiter: RateLimiterDep,
) -> open_outfit_service.OpenOutfitResult:
    response.headers["Cache-Control"] = "no-store"
    settings = get_settings()
    if settings.privacy_mode is PrivacyMode.local_only:
        raise AppError("当前隐私模式禁止在线模型", code="local_only", status_code=403)
    enforce(limiter.allow(rate_limit_key(KeyKind.recommend_user, user_id=ctx.user_id)))
    try:
        client = model_routing.personal_client(session, ctx, payload.config_id, settings)
    except ModelKeyDecryptError:
        raise ModelKeysUnavailable() from None
    return open_outfit_service.suggest(
        payload, client, preferences, settings.recommendation_enhance_timeout_s
    )


@router.post(
    "",
    response_model=RecommendationOut,
    status_code=http_status.HTTP_200_OK,
    summary="生成一套穿搭推荐（受控工作流）",
    description=(
        "从**当前用户**的衣柜里生成最多 3 套候选搭配。\n\n"
        "- 固定流水线：验证输入 → 读取本人衣物与偏好 → 规则候选 → 可选模型增强 → 校验输出；\n"
        "- 默认纯规则（`source=rules`），不联网、不外发任何数据；\n"
        "- `use_model=true` 时，仅把**本次候选**（衣物名称/类别/颜色）、显式偏好、"
        "场合、日期与备注发送给已配置的在线模型，用于排序与解释；模型不可用、超时、"
        "未配置或输出不合法时，自动降级为规则结果并在 `fallback_reason` 说明；\n"
        "- 响应带 `execution`：执行 ID、终态、每步状态与耗时（只有名字/状态/毫秒，"
        "不含提示词或工具参数）；\n"
        "- 生成推荐**不写库**；要保存成穿搭记录，请随后调用 `POST /outfits`。\n"
        "- 当日可提供约略天气数值用于规则搭配。响应说明是否实际采用。"
    ),
    responses={
        409: {"description": "本次生成已被同一用户更新的一次请求取代"},
        504: {"description": "超过工作流总预算，已中止"},
    },
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
def create_recommendation(
    payload: RecommendationRequest,
    service: RecommendationServiceDep,
    ctx: UserContextDep,
    limiter: RateLimiterDep,
    runner: WorkflowRunnerDep,
) -> RecommendationOut:
    enforce(limiter.allow(rate_limit_key(KeyKind.recommend_user, user_id=ctx.user_id)))

    execution_id = new_execution_id()
    token, superseded = live_runs.start(
        ctx.user_id, execution_id, deadline_s=runner.deadline_s
    )
    if superseded is not None:
        # 只记两个执行 ID：它们是随机串，不含任何用户内容。
        logger.info("workflow.superseded execution=%s previous=%s", execution_id, superseded)

    try:
        run = runner.execute(
            execution_id=execution_id,
            token=token,
            body=lambda recorder: run_recommendation(
                recorder,
                service=service,
                request=_as_input(payload),
                max_items=get_settings().recommendation_max_items,
            ),
        )
    finally:
        live_runs.finish(ctx.user_id, execution_id)

    if not run.ok or run.result is None:
        raise _failure(run)
    return _to_response(run.result, run)


def _as_input(payload: RecommendationRequest) -> RecommendationInput:
    return RecommendationInput(
        worn_on=payload.worn_on,
        occasion=payload.occasion,
        note=payload.note,
        variant=payload.variant,
        use_model=payload.use_model,
        weather=payload.weather,
    )


def _failure(run: WorkflowRun[RecommendationOutcome]) -> Exception:
    """终态 → HTTP 错误。**只给执行 ID 与机器原因**，不给堆栈、不给内部消息。"""
    details = {"execution_id": run.execution_id, "reason": run.reason}
    if run.outcome is WorkflowOutcome.cancelled:
        return WorkflowCancelled(details=details)
    if run.outcome is WorkflowOutcome.expired:
        return WorkflowTimeout(details=details)
    if run.reason == "input_invalid":
        return WorkflowInputInvalid(details=details)
    return WorkflowFailed(details=details)


def _to_response(
    outcome: RecommendationOutcome, run: WorkflowRun[RecommendationOutcome]
) -> RecommendationOut:
    result = outcome.result
    return RecommendationOut(
        status=result.status,
        worn_on=result.worn_on,
        occasion=result.occasion,
        note=result.note,
        variant=result.variant,
        source=result.source,
        fallback_reason=result.fallback_reason.value if result.fallback_reason else None,
        model=(
            ModelUsageOut(
                provider=result.model.provider,
                provider_label=result.model.label,
                model=result.model.model,
                fake=result.model.fake,
                latency_ms=result.model.latency_ms,
                billing=result.model.billing,
                prompt_tokens=result.model.prompt_tokens,
                completion_tokens=result.model.completion_tokens,
            )
            if result.model is not None
            else None
        ),
        wardrobe=WardrobeUsageOut(
            total=result.wardrobe_total,
            considered=result.wardrobe_considered,
            truncated=result.wardrobe_considered < result.wardrobe_total,
            note=(
                f"这次只用了最近添加的 {result.wardrobe_considered} 件；"
                f"衣柜里另外 {result.wardrobe_total - result.wardrobe_considered} 件没有参与。"
                if result.wardrobe_considered < result.wardrobe_total
                else None
            ),
        ),
        weather=WeatherOut(
            available=result.weather is not None,
            note=result.weather.summary(
                any(i.category == "outerwear" for c in result.candidates for i in c.candidate.items)
            ) if result.weather else WEATHER_NOTE,
        ),
        recommendation_id=outcome.recommendation_id,
        execution=ExecutionOut(
            id=run.execution_id,
            outcome=run.outcome,
            duration_ms=run.duration_ms,
            steps=[
                ExecutionStepOut(
                    name=step.name, status=step.status, latency_ms=step.latency_ms
                )
                for step in run.steps
            ],
            reason=run.reason,
        ),
        candidates=[_candidate(item) for item in result.candidates],
        missing_categories=list(result.missing_categories),
        message=result.message,
    )


def _candidate(entry: RankedCandidate) -> CandidateOut:
    return CandidateOut(
        candidate_id=entry.candidate.candidate_id,
        items=[
            CandidateItemOut(
                item_id=item.item_id,
                name=item.name,
                category=item.category,
                color=item.color,
                has_image=item.has_image,
            )
            for item in entry.candidate.items
        ],
        reasons=list(entry.candidate.reasons),
        reason_source=entry.reason_source,
        matched_preferences=list(entry.candidate.matched),
    )


__all__ = ["router"]
