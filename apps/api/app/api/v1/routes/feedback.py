"""推荐反馈路由（Phase 11）。

三个动作，都需要登录；写操作复用 `Origin` + `CSRF`（没新造一套）：

| 方法 | 路径 | 语义 |
|---|---|---|
| `PUT` | `/feedback/{recommendation_id}/{candidate_id}` | 建或**覆盖**（同目标只有一条） |
| `DELETE` | `/feedback/{recommendation_id}/{candidate_id}` | 撤销（幂等 204） |
| `GET` | `/feedback` | 我的反馈（可按 `recommendation_id` 过滤） |

## 为什么目标写在路径里

`recommendation_id` + `candidate_id` 是"哪一次、第几套"。它们不是普通的资源 id：
服务端会先证明"我确实给过你这一套"，才允许写入。把它们放进请求体反而会让人误以为
可以同时提交多个目标 —— 一次只对一套打分，语义更窄也更清楚。

## 撤销为什么不校验凭据

撤回自己的数据永远应该做得到。凭据过期之后用户仍然能删掉自己那条反馈，
否则"过期"就变成了"你的数据被锁住了"。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from fastapi import status as http_status

from app.api.deps import (
    FeedbackServiceDep,
    require_csrf,
    require_origin,
)
from app.api.v1.schemas.feedback import (
    MAX_LIMIT,
    FeedbackListOut,
    FeedbackOut,
    FeedbackSnapshotItemOut,
    FeedbackUpsertRequest,
)
from app.models.recommendation import RecommendationFeedback, RecommendationReceipt

router = APIRouter(prefix="/feedback", tags=["feedback"])


@router.put(
    "/{recommendation_id}/{candidate_id}",
    response_model=FeedbackOut,
    status_code=http_status.HTTP_200_OK,
    summary="给某一套推荐打分（重复提交即覆盖）",
    description=(
        "`recommendation_id` 是生成推荐时下发的**凭据**。服务端会自己核对"
        "“这次确实给出过这套候选”，因此客户端无法用编造的候选编号或别人的凭据打分。\n\n"
        "同一 `(凭据, 候选)` 只存在一条反馈：再次提交是**覆盖**，不是叠加。\n"
        "这条反馈**不会**自动变成长期偏好 —— 要改偏好请走 `PUT /preferences`。"
    ),
    responses={404: {"description": "凭据不存在 / 不属于你 / 已过期 / 没有这套候选"}},
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
def upsert_feedback(
    recommendation_id: str,
    candidate_id: int,
    payload: FeedbackUpsertRequest,
    service: FeedbackServiceDep,
) -> FeedbackOut:
    feedback, receipt = service.submit(
        recommendation_id=recommendation_id,
        candidate_id=candidate_id,
        verdict=payload.verdict,
        reason=payload.reason,
    )
    return _to_out(feedback, receipt)


@router.delete(
    "/{recommendation_id}/{candidate_id}",
    status_code=http_status.HTTP_204_NO_CONTENT,
    summary="撤销一条反馈",
    description=(
        "幂等：删到了返回 204，本来就没有也返回 204 —— "
        "“有没有”本身不该被别人试出来。凭据过期后仍然可以撤销。"
    ),
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
def delete_feedback(
    recommendation_id: str,
    candidate_id: int,
    service: FeedbackServiceDep,
) -> None:
    service.revoke(recommendation_id=recommendation_id, candidate_id=candidate_id)


@router.get(
    "",
    response_model=FeedbackListOut,
    summary="我的反馈",
    description="按最近修改倒序。可选 `recommendation_id` 只看某一次推荐的反馈。",
)
def list_feedback(
    service: FeedbackServiceDep,
    limit: int = Query(default=20, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    recommendation_id: str | None = Query(default=None, max_length=32),
) -> FeedbackListOut:
    rows, total = service.list(limit=limit, offset=offset, recommendation_id=recommendation_id)
    return FeedbackListOut(
        items=[_to_out(feedback, receipt) for feedback, receipt in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


def _to_out(feedback: RecommendationFeedback, receipt: RecommendationReceipt) -> FeedbackOut:
    return FeedbackOut(
        id=feedback.id,
        recommendation_id=feedback.receipt_id,
        candidate_id=feedback.candidate_id,
        verdict=feedback.verdict,
        reason=feedback.reason,
        items=[FeedbackSnapshotItemOut(**item) for item in feedback.candidate_snapshot],
        worn_on=receipt.worn_on,
        occasion=receipt.occasion,
        source=feedback.source,
        rules_version=feedback.rules_version,
        created_at=feedback.created_at,
        updated_at=feedback.updated_at,
    )


__all__ = ["router"]
