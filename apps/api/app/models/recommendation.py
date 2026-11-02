"""推荐凭据与推荐反馈（Phase 11）。

## 为什么需要一张"凭据"表

Phase 10 的执行追踪**不落库**：`execution.id` 只是日志关联串，服务端查不到它。
于是"给一次推荐打分"这件事缺一个可验证的锚点 —— 如果只信客户端提交的
`候选编号` 或 `衣物 ID`，那么任何人编一套组合就能提交反馈，而规则会拿这些
编造的组合去调整真实推荐。

`recommendation_receipts` 就是这个锚点：

- **id 由服务端生成**（32 位十六进制随机串），客户端拿不到规律；
- 行里记着**这次到底给出过哪几套候选**（candidate_id + 组合签名 + 衣物快照）；
- 提交反馈时服务端在**自己的行**里查 `(receipt_id, candidate_id)`，查不到就是 404，
  与"不是你的"同形；
- `expires_at` 之外不可用；有反馈的凭据不会被过期清理顺手删掉（见下方保留规则）。

## 为什么把候选放进 JSONB

候选集合是**服务端生成的、形状固定、有上限**的（≤3 套 × ≤10 件），且只被整体读写，
从不按其中某个字段检索。为它再拆两张子表，换来的只是更多 JOIN，没有查询收益。
用它换来的风险（无限增长）由三道约束挡住：数组长度 CHECK、服务端截断、
凭据行本身的 TTL 与保留上限。

**这里不放**：提示词、模型输出正文、图片、执行步骤 —— 那些既不需要，也不该留。

## 反馈的保留与删除

| 事件 | 结果 |
|---|---|
| 撤销（DELETE） | 立刻删掉这一条反馈；凭据保留到自然过期 |
| 凭据过期且**没有**反馈 | 下次生成时清理 |
| 凭据过期但**有**反馈 | 保留，直到超过 `FEEDBACK_RETENTION_DAYS`（默认 90 天） |
| 删账号 | 两张表都 `ON DELETE CASCADE` |

"有反馈就多留一会儿"是刻意的：反馈是用户自己做的判断，用来解释"为什么这套被
降权"；如果第二天凭据就被清理，用户看到推荐变化却找不到原因。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    SmallInteger,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.models.enums import FeedbackReason, FeedbackVerdict, OutfitOccasion

_OCCASIONS_IN = ", ".join(f"'{value}'" for value in OutfitOccasion.values())
_VERDICTS_IN = ", ".join(f"'{value}'" for value in FeedbackVerdict.values())
_REASONS_IN = ", ".join(f"'{value}'" for value in FeedbackReason.values())
_SOURCES_IN = "'rules', 'model'"

#: 凭据 id 的形态：32 位小写十六进制。数据库这一层挡住"自己编一个 id"的尝试。
RECEIPT_ID_PATTERN = r"^[0-9a-f]{32}$"

#: 一套候选最多几件衣物（与规则层的上限一致，这里再卡一次）。
MAX_ITEMS_PER_CANDIDATE = 10


class RecommendationReceipt(Base, TimestampMixin):
    """一次推荐结果的**可验证凭据**。只读：生成后不再修改。"""

    __tablename__ = "recommendation_receipts"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE", name="fk_recommendation_receipts_user_id_users"),
        nullable=False,
    )
    worn_on: Mapped[date] = mapped_column(Date, nullable=False)
    occasion: Mapped[str] = mapped_column(String(16), nullable=False)
    variant: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    #: `rules` / `model`：这一次结果实际由谁产生（反馈据此可以按来源区分）
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    #: 规则版本（`rules-2` 之类）。规则一改，旧反馈就不该再按新规则解读。
    rules_version: Mapped[str] = mapped_column(String(32), nullable=False)
    #: `[{candidate_id, signature, items: [{item_id, name, category, color}]}]`
    candidates: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint(f"occasion IN ({_OCCASIONS_IN})", name="occasion_valid"),
        CheckConstraint(f"source IN ({_SOURCES_IN})", name="source_valid"),
        CheckConstraint("variant >= 0", name="variant_non_negative"),
        CheckConstraint(f"id ~ '{RECEIPT_ID_PATTERN}'", name="id_pattern"),
        # 数组长度可以在 CHECK 里直接判断（不是子查询），所以"最多 3 套"是数据库保证的。
        CheckConstraint(
            "jsonb_array_length(candidates) BETWEEN 1 AND 3", name="candidate_count_bounded"
        ),
        # 过期清理按 (user_id, expires_at) 扫；与迁移里的索引同名同列。
        Index("ix_recommendation_receipts_user_id_expires_at", "user_id", "expires_at"),
    )


class RecommendationFeedback(Base, TimestampMixin):
    """用户对**某一套候选**的显式反馈。

    `(user_id, receipt_id, candidate_id)` 唯一：同一个人对同一套候选只可能有一条
    反馈，"改主意"是覆盖，不是叠加。并发提交由数据库的 `ON CONFLICT` 收口。
    """

    __tablename__ = "recommendation_feedback"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE", name="fk_recommendation_feedback_user_id_users"),
        nullable=False,
    )
    receipt_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey(
            "recommendation_receipts.id",
            ondelete="CASCADE",
            name="fk_recommendation_feedback_receipt_id_recommendation_receipts",
        ),
        nullable=False,
    )
    candidate_id: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    verdict: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: 组合签名（升序衣物 id 用 `-` 连接）。规则层据此识别"同一套组合"，
    #: **不会**把它拆成"讨厌其中每一件"。
    signature: Mapped[str] = mapped_column(String(200), nullable=False)
    #: 反馈当时的快照。衣物后来被删也不影响这条反馈的可读性。
    candidate_snapshot: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    rules_version: Mapped[str] = mapped_column(String(32), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "user_id", "receipt_id", "candidate_id", name="uq_recommendation_feedback_target"
        ),
        CheckConstraint(f"verdict IN ({_VERDICTS_IN})", name="verdict_valid"),
        CheckConstraint(f"reason IS NULL OR reason IN ({_REASONS_IN})", name="reason_valid"),
        CheckConstraint(f"source IN ({_SOURCES_IN})", name="source_valid"),
        CheckConstraint("candidate_id >= 1", name="candidate_id_positive"),
        CheckConstraint("length(btrim(signature)) > 0", name="signature_not_blank"),
        CheckConstraint(
            "jsonb_array_length(candidate_snapshot) BETWEEN 1 AND 10",
            name="snapshot_bounded",
        ),
        Index("ix_recommendation_feedback_user_id_updated_at", "user_id", "updated_at"),
        Index("ix_recommendation_feedback_user_id_signature", "user_id", "signature"),
    )


__all__ = [
    "MAX_ITEMS_PER_CANDIDATE",
    "RECEIPT_ID_PATTERN",
    "RecommendationFeedback",
    "RecommendationReceipt",
]
