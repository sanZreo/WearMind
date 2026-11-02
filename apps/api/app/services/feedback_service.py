"""推荐反馈的业务规则（Phase 11）。

## 唯一入口：服务端自己发出的凭据

客户端提交的三样东西是 `(recommendation_id, candidate_id, verdict)`。前两个必须能在
**服务端自己的**凭据里对上：凭据是自己的、没过期、里面确实有这套候选。对不上就是
404，与"不是你的"同形 —— 不区分"不存在"与"不是你的"，否则就成了探测接口。

因此"编一个候选编号"或"填一个别人的凭据"都不会产生任何效果：不是拒绝得太晚，
而是**根本没有可写入的目标**。

## 反馈不会自动变成偏好

用户点了"喜欢"，`preferences` 表里什么都不会变。想把它变成长期偏好，必须走另一个
**独立动作**（前端读现有偏好 → 合并 → `PUT /preferences`），由用户确认具体标签。
这条边界是路线图明确要求的："喜欢一次不能等于长期偏好"。
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.core.errors import FeedbackTargetNotFound
from app.models.enums import FeedbackReason, FeedbackVerdict
from app.models.recommendation import (
    MAX_ITEMS_PER_CANDIDATE,
    RecommendationFeedback,
    RecommendationReceipt,
)
from app.repositories.feedback_repository import FeedbackRepository
from app.repositories.receipt_repository import ReceiptRepository
from app.services.recommendation_rules import combination_signature

logger = logging.getLogger(__name__)

#: 凭据 id 的形态。先按格式拒绝，省一次数据库往返；格式错的与不存在的一样是 404。
_RECEIPT_ID = re.compile(r"^[0-9a-f]{32}$")


class FeedbackService:
    __slots__ = ("_feedback", "_receipts")

    def __init__(self, *, receipts: ReceiptRepository, feedback: FeedbackRepository) -> None:
        self._receipts = receipts
        self._feedback = feedback

    # ------------------------------------------------------------------
    def submit(
        self,
        *,
        recommendation_id: str,
        candidate_id: int,
        verdict: FeedbackVerdict,
        reason: FeedbackReason | None,
    ) -> tuple[RecommendationFeedback, RecommendationReceipt]:
        """建或覆盖一条反馈。

        `rules_version` 与 `source` 取**凭据里的**值，不是当前常量：这条反馈要能
        解释"在当时的规则下这套是怎么被选出来的"，而不是被后来的版本改写。
        """
        receipt = self._receipt(recommendation_id)
        entry = _candidate_entry(receipt.candidates, candidate_id)

        items = _snapshot(entry)
        signature = combination_signature(item["item_id"] for item in items)
        if signature != entry.get("signature"):
            # 凭据被外部改坏了。不把它当"用户输入错误"，也不拿错的数据去覆盖正确值。
            logger.error("feedback.receipt corrupt signature mismatch")
            raise FeedbackTargetNotFound()

        saved = self._feedback.upsert(
            receipt_id=receipt.id,
            candidate_id=candidate_id,
            verdict=verdict.value,
            reason=reason.value if reason is not None else None,
            signature=signature,
            snapshot=items,
            rules_version=receipt.rules_version,
            source=receipt.source,
        )
        # 连凭据一起返回：调用方要渲染"哪天的、什么场合的第几套"，不必再查一次。
        return saved, receipt

    def revoke(self, *, recommendation_id: str, candidate_id: int) -> None:
        """撤销。**不**要求凭据仍然有效 —— 撤回自己的数据永远应该能做。"""
        self._feedback.delete(receipt_id=recommendation_id, candidate_id=candidate_id)

    def list(
        self, *, limit: int, offset: int, recommendation_id: str | None = None
    ) -> tuple[list[tuple[RecommendationFeedback, Any]], int]:
        rows = self._feedback.list_detailed(
            limit=limit, offset=offset, receipt_id=recommendation_id
        )
        total = self._feedback.count(receipt_id=recommendation_id)
        return rows, total

    # ------------------------------------------------------------------
    def _receipt(self, recommendation_id: str):
        if not _RECEIPT_ID.match(recommendation_id):
            raise FeedbackTargetNotFound()
        receipt = self._receipts.get(recommendation_id)
        if receipt is None:
            # 不存在 / 不是你的 / 已过期：三者同形
            raise FeedbackTargetNotFound()
        return receipt


def _candidate_entry(candidates: list[dict[str, Any]], candidate_id: int) -> dict[str, Any]:
    for entry in candidates:
        if entry.get("candidate_id") == candidate_id:
            return entry
    # 编号不在这次给出的候选里（包括"上一版的编号"）
    raise FeedbackTargetNotFound()


def _snapshot(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """只保留四个展示字段，并**重新构造**字典。

    不直接沿用 JSONB 里的对象：万一里面被塞了别的键（例如某个将来版本的额外字段），
    也不该原样搬运到另一张表里继续流传。
    """
    raw = entry.get("items")
    if not isinstance(raw, list) or not raw:
        raise FeedbackTargetNotFound()
    items: list[dict[str, Any]] = []
    for item in raw[:MAX_ITEMS_PER_CANDIDATE]:
        if not isinstance(item, dict):
            raise FeedbackTargetNotFound()
        item_id = item.get("item_id")
        if not isinstance(item_id, int):
            raise FeedbackTargetNotFound()
        items.append(
            {
                "item_id": item_id,
                "name": str(item.get("name") or "")[:120],
                "category": str(item.get("category") or ""),
                "color": None if item.get("color") is None else str(item.get("color"))[:32],
            }
        )
    return items


__all__ = ["FeedbackService"]
