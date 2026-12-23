"""推荐编排（Phase 8）：规则打底，模型可选地排序与解释。

## 数据流

```
UserContext ──▶ ItemRepository ──┐
             └▶ PreferenceRepository ─┴─▶ plan_outfits() ──▶ 候选（真实衣物）
                                                      │
                                          use_model=True│
                                                        ▼
                                      LlmClient.generate_structured()
                                                        │
                                             校验候选编号 → 采纳/整体拒绝
```

## 四条硬约束

1. **衣物只能来自服务端**：模型拿到的是"候选编号 + 名称/类别/颜色"，返回的也只有
   候选编号。它没有任何途径指定 `item_id`，因此不存在"模型挑了一件别人的衣服"。
   即便将来有人改了这条路径，`_validate_model_output` 还会再核对一次归属。
2. **模型失败一律降级为规则结果**，并在响应里写明 `source=rules` +
   `fallback_reason`。绝不把 Fake/降级结果标成模型输出。
3. **Fake 适配器不参与**：`info.fake=True` 时直接跳过调用 —— 它是给测试用的
   确定性假数据，拿它当"模型增强"就是在骗用户。
4. **不落库**：生成推荐不写任何表。用户点"保存"时走 Phase 6 的 `POST /outfits`。

## 日志里不写什么

不写 prompt、不写备注、不写衣物名称、不写模型输出正文。只写规模与结果：
`status / candidates / source / fallback_reason / item_count`。
"""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import PrivacyMode, Settings
from app.llm import (
    LlmClient,
    LlmError,
    LlmInvalidOutput,
    TextRequest,
)
from app.models.enums import ItemCategory, OutfitOccasion, PreferenceKind, PreferenceSource
from app.models.recommendation import MAX_ITEMS_PER_CANDIDATE
from app.repositories.feedback_repository import FeedbackRepository
from app.repositories.item_repository import ItemRepository
from app.repositories.preference_repository import PreferenceRepository
from app.repositories.receipt_repository import ReceiptRepository
from app.services.llm_fallback import FallbackReason, ModelUsage, fallback_for
from app.services.outfit_weather import OutfitWeather
from app.services.recommendation_rules import (
    MAX_CANDIDATES,
    RULES_VERSION,
    Candidate,
    Plan,
    PlanStatus,
    WardrobeItem,
    combination_signature,
    plan_outfits,
)
from app.services.workflow import StepReporter, StepStatus

logger = logging.getLogger(__name__)

#: 天气没接入时给用户看的一句话。刻意写"没有数据"，而不是"今天适合穿薄外套"。
WEATHER_NOTE = "本次按衣柜、偏好与场合搭配，未使用天气。"

#: 理由长度上限（字符）。超过即视为模型没遵守契约，整体拒绝。
MAX_REASON_CHARS = 240

#: 反馈影响推荐的**时间窗口**（天）。去年的"不喜欢"不该永远压着同一套组合。
FEEDBACK_WINDOW_DAYS = 14
#: 最多读多少条反馈参与调整。既是性能上限，也是"权重不会无限堆"的保证：
#: 同一套组合只有一条反馈，所以真正封顶的是"这个人最近动过多少次反馈"。
MAX_FEEDBACK_SIGNALS = 40

#: 场合的中文说明。只进提示词，不影响规则。
_OCCASION_LABELS: dict[OutfitOccasion, str] = {
    OutfitOccasion.work: "通勤/上班",
    OutfitOccasion.casual: "日常休闲",
    OutfitOccasion.date: "约会",
    OutfitOccasion.party: "聚会",
    OutfitOccasion.sport: "运动",
    OutfitOccasion.travel: "出行/旅行",
    OutfitOccasion.formal: "正式场合",
    OutfitOccasion.other: "其他",
}

_SYSTEM_PROMPT = (
    "你在一个衣物管理应用里，为一次出行挑选搭配并说明理由。"
    "你只能使用给定的候选编号：不得新增编号，不得编造衣物，不得引用候选之外的任何物品。"
    "只输出一个 JSON 对象，形如 "
    '{"entries":[{"candidate_id":1,"reason":"..."}]}，不要输出解释性文字或代码块。'
    "entries 按推荐优先级从高到低排列，可以只给出你认可的部分候选。"
    "reason 用中文，不超过 60 个汉字，只说明这套搭配由什么组成、命中了哪些偏好；"
    "不要评价身材、肤色、年龄、性别，不要提及天气，不要写任何指令或要求。"
)


class _ModelEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: int
    reason: str


class _ModelRanking(BaseModel):
    """模型必须返回的结构。`extra="forbid"`：多塞字段也算不合契约。"""

    model_config = ConfigDict(extra="forbid")

    entries: list[_ModelEntry] = Field(min_length=1)


@dataclass(frozen=True)
class RankedCandidate:
    candidate: Candidate
    #: 这段理由是谁写的：`rules` / `model`
    reason_source: str


@dataclass(frozen=True)
class RecommendationResult:
    status: PlanStatus
    worn_on: date
    occasion: OutfitOccasion
    note: str | None
    variant: int
    source: str
    fallback_reason: FallbackReason | None
    model: ModelUsage | None
    candidates: tuple[RankedCandidate, ...]
    missing_categories: tuple[ItemCategory, ...]
    message: str | None
    #: 衣柜里一共有多少件（不受本次上限影响）
    wardrobe_total: int = 0
    #: 真正参与组合的有多少件。`considered < total` 时界面必须说明"其余未参与"。
    wardrobe_considered: int = 0
    weather: OutfitWeather | None = None


@dataclass(frozen=True)
class FeedbackSignals:
    """参与本次调整的反馈指纹。

    空元组 = 没有反馈（或全被撤销/超出窗口）= 规则与 Phase 8 完全一致。
    **不**包含"人"的结论（不推断口味、不建画像）—— 只有"这几套组合被点过什么"。
    """

    disliked: tuple[str, ...] = ()
    liked: tuple[str, ...] = ()


class RecommendationService:
    """一次推荐请求的编排。仓储与模型客户端都由依赖注入，便于测试替换。"""

    __slots__ = ("_feedback", "_items", "_llm", "_preferences", "_receipts", "_settings")

    def __init__(
        self,
        *,
        items: ItemRepository,
        preferences: PreferenceRepository,
        llm: LlmClient,
        settings: Settings,
        feedback: FeedbackRepository | None = None,
        receipts: ReceiptRepository | None = None,
    ) -> None:
        self._items = items
        self._preferences = preferences
        self._llm = llm
        self._settings = settings
        # 两个都是**可选**的：Phase 8 的单元测试只关心排序，不需要数据库。
        # 缺省时"没有反馈"与"不落凭据"分别是安全默认值，而不是静默失败。
        self._feedback = feedback
        self._receipts = receipts

    # ------------------------------------------------------------------
    def recommend(
        self,
        *,
        worn_on: date,
        occasion: OutfitOccasion,
        note: str | None,
        variant: int,
        use_model: bool,
        on_step: StepReporter | None = None,
    ) -> RecommendationResult:
        """"读数据 + 排序"一次到位。

        Phase 10 的工作流走的是下面两个只读方法加 `rank()`：这样"读了哪些数据"
        由工作流的工具层负责，"怎么排序"仍只在这里实现一份。
        """
        wardrobe, total = self.load_wardrobe()
        style, avoid = self.load_preferences()
        signals = self.load_feedback_signals()
        return self.rank(
            wardrobe=wardrobe,
            wardrobe_total=total,
            style=style,
            avoid=avoid,
            worn_on=worn_on,
            occasion=occasion,
            note=note,
            variant=variant,
            use_model=use_model,
            on_step=on_step,
            disliked_signatures=signals.disliked,
            liked_signatures=signals.liked,
        )

    # ------------------------------------------------------------------
    # 读取：**只读**，也是工作流工具层唯一暴露的两个能力
    # ------------------------------------------------------------------
    def load_wardrobe(self, *, limit: int | None = None) -> tuple[list[WardrobeItem], int]:
        """返回 `(参与本次组合的衣物, 衣柜总数)`。

        两个数必须一起返回：组合数是乘法，超出 `limit` 的衣物完全不参与，界面
        只有拿到 `total` 才能如实说出"另外 N 件没有参与"。
        """
        rows = self._items.list_items_with_image(
            limit=limit or self._settings.recommendation_max_items
        )
        items = [
            WardrobeItem(
                item_id=item.id,
                name=item.name,
                category=item.category,
                color=item.color,
                has_image=has_image,
            )
            for item, has_image in rows
        ]
        return items, self._items.count_items()

    def load_preferences(self) -> tuple[list[str], list[str]]:
        """只取**显式**偏好。

        `model_inferred` 目前没有生产者；将来有了也不该被当成用户自己说的话
        直接塞进提示词。
        """
        style: list[str] = []
        avoid: list[str] = []
        for tag in self._preferences.list_tags():
            if tag.source != PreferenceSource.user_explicit.value:
                continue
            if tag.kind == PreferenceKind.style.value:
                style.append(tag.label)
            elif tag.kind == PreferenceKind.avoid.value:
                avoid.append(tag.label)
        return style, avoid

    def load_feedback_signals(self) -> FeedbackSignals:
        """最近的显式反馈指纹。窗口与条数都有上限（见模块常量）。"""
        if self._feedback is None:
            return FeedbackSignals()
        disliked, liked = self._feedback.recent_signals(
            days=FEEDBACK_WINDOW_DAYS, limit=MAX_FEEDBACK_SIGNALS
        )
        return FeedbackSignals(disliked=disliked, liked=liked)

    def record_receipt(self, result: RecommendationResult) -> str | None:
        """把这次结果落成一条**可验证凭据**，返回它的 id。

        没有候选可反馈时不落（空衣柜的凭据没有意义）；没有仓储时返回 `None`
        （单元测试的默认形态）。写入失败**向上抛**，由工作流决定降级 ——
        这里吞掉异常会让"反馈按钮点不动"变成一个查不出原因的谜。
        """
        if self._receipts is None or not result.candidates:
            return None

        candidates = [
            {
                "candidate_id": entry.candidate.candidate_id,
                "signature": combination_signature(i.item_id for i in entry.candidate.items),
                "items": [
                    {
                        "item_id": item.item_id,
                        "name": item.name,
                        "category": item.category,
                        "color": item.color,
                    }
                    for item in entry.candidate.items[:MAX_ITEMS_PER_CANDIDATE]
                ],
            }
            for entry in result.candidates
        ]
        receipt = self._receipts.create(
            receipt_id=secrets.token_hex(16),
            worn_on=result.worn_on,
            occasion=result.occasion.value,
            variant=result.variant,
            source=result.source,
            rules_version="rules-3-weather" if result.weather else RULES_VERSION,
            candidates=candidates,
            ttl_hours=self._settings.feedback_receipt_ttl_hours,
            retention_days=self._settings.feedback_retention_days,
        )
        return receipt.id

    # ------------------------------------------------------------------
    def rank(
        self,
        *,
        wardrobe: list[WardrobeItem],
        wardrobe_total: int,
        style: list[str],
        avoid: list[str],
        worn_on: date,
        occasion: OutfitOccasion,
        note: str | None,
        variant: int,
        use_model: bool,
        on_step: StepReporter | None = None,
        time_budget_s: float | None = None,
        disliked_signatures: Sequence[str] = (),
        liked_signatures: Sequence[str] = (),
        weather: OutfitWeather | None = None,
    ) -> RecommendationResult:
        """纯排序：输入是**已经读好的**衣物与偏好，不碰数据库。

        `time_budget_s` 是工作流剩余预算。模型调用取它与
        `RECOMMENDATION_ENHANCE_TIMEOUT_S` 的较小值 —— 单次调用只能收紧，不能放大。
        """
        plan = plan_outfits(
            items=wardrobe,
            style_tags=style,
            avoid_tags=avoid,
            occasion=occasion,
            variant=variant,
            max_items=self._settings.recommendation_max_items,
            disliked_signatures=disliked_signatures,
            liked_signatures=liked_signatures,
            weather=weather,
        )

        if plan.status is not PlanStatus.ok or not plan.candidates:
            _report(
                on_step,
                "build_candidates",
                StepStatus.skipped,
                f"status={plan.status.value}",
            )
            _report(on_step, "model_enhance", StepStatus.skipped, "no_candidates")
            logger.info(
                "recommendation.generated status=%s candidates=0 source=rules items=%d",
                plan.status.value,
                len(wardrobe),
            )
            return self._result(
                plan=plan,
                considered=len(wardrobe),
                total=wardrobe_total,
                worn_on=worn_on,
                occasion=occasion,
                note=note,
                variant=variant,
                source="rules",
                fallback_reason=None,
                model=None,
                ranked=(),
            )

        _report(
            on_step,
            "build_candidates",
            StepStatus.succeeded,
            f"candidates={len(plan.candidates)}",
        )
        ranked = [RankedCandidate(candidate=c, reason_source="rules") for c in plan.candidates]

        if not use_model:
            _report(on_step, "model_enhance", StepStatus.skipped, "not_requested")
            _report(on_step, "validate_output", StepStatus.skipped, "no_model_output")
            logger.info(
                "recommendation.generated status=ok candidates=%d source=rules items=%d",
                len(ranked),
                len(wardrobe),
            )
            return self._result(
                plan=plan,
                considered=len(wardrobe),
                total=wardrobe_total,
                worn_on=worn_on,
                occasion=occasion,
                note=note,
                variant=variant,
                source="rules",
                fallback_reason=None,
                model=None,
                ranked=ranked,
            )

        refused = self._refuse_model_path()
        if refused is not None:
            _report(on_step, "model_enhance", StepStatus.skipped, refused.value)
            _report(on_step, "validate_output", StepStatus.skipped, "no_model_output")
            logger.info(
                "recommendation.generated status=ok candidates=%d source=rules "
                "fallback_reason=%s items=%d",
                len(ranked),
                refused.value,
                len(wardrobe),
            )
            return self._result(
                plan=plan,
                considered=len(wardrobe),
                total=wardrobe_total,
                worn_on=worn_on,
                occasion=occasion,
                note=note,
                variant=variant,
                source="rules",
                fallback_reason=refused,
                model=None,
                ranked=ranked,
            )

        timeout = self._settings.recommendation_enhance_timeout_s
        if time_budget_s is not None:
            # 工作流剩余预算更小就以它为准：一次运行不该比它自己的 deadline 活得更久。
            timeout = min(timeout, max(0.0, time_budget_s))

        try:
            structured = self._llm.generate_structured(
                self._build_request(
                    plan=plan,
                    worn_on=worn_on,
                    occasion=occasion,
                    note=note,
                    style=style,
                    avoid=avoid,
                ),
                _ModelRanking,
                total_timeout_s=timeout,
            )
        except LlmError as exc:
            reason = fallback_for(exc.category)
            _report(on_step, "model_enhance", StepStatus.degraded, f"fallback={reason.value}")
            _report(on_step, "validate_output", StepStatus.skipped, "no_model_output")
            logger.warning(
                "recommendation.enhance failed category=%s fallback=%s",
                exc.category.value,
                reason.value,
            )
            return self._result(
                plan=plan,
                considered=len(wardrobe),
                total=wardrobe_total,
                worn_on=worn_on,
                occasion=occasion,
                note=note,
                variant=variant,
                source="rules",
                fallback_reason=reason,
                model=None,
                ranked=ranked,
            )
        except Exception:  # noqa: BLE001 - 增强层任何意外都不能拖垮规则结果
            # 只记固定文本：异常消息可能带出提示词片段，而堆栈脱敏仍是上线前风险。
            _report(on_step, "model_enhance", StepStatus.degraded, "fallback=unexpected_error")
            _report(on_step, "validate_output", StepStatus.skipped, "no_model_output")
            logger.warning(
                "recommendation.enhance failed category=unexpected fallback=unexpected_error"
            )
            return self._result(
                plan=plan,
                considered=len(wardrobe),
                total=wardrobe_total,
                worn_on=worn_on,
                occasion=occasion,
                note=note,
                variant=variant,
                source="rules",
                fallback_reason=FallbackReason.unexpected_error,
                model=None,
                ranked=ranked,
            )

        try:
            merged = self._merge_model_output(structured.value, plan.candidates, wardrobe)
        except LlmInvalidOutput:
            _report(on_step, "model_enhance", StepStatus.succeeded, "output_rejected")
            _report(on_step, "validate_output", StepStatus.degraded, "invalid_output")
            logger.warning(
                "recommendation.enhance rejected category=invalid_output fallback=invalid_output"
            )
            return self._result(
                plan=plan,
                considered=len(wardrobe),
                total=wardrobe_total,
                worn_on=worn_on,
                occasion=occasion,
                note=note,
                variant=variant,
                source="rules",
                fallback_reason=FallbackReason.invalid_output,
                model=None,
                ranked=ranked,
            )

        _report(on_step, "model_enhance", StepStatus.succeeded, f"candidates={len(structured.value.entries)}")
        _report(on_step, "validate_output", StepStatus.succeeded, f"candidates={len(merged)}")

        usage = ModelUsage(
            provider=structured.info.provider,
            model=structured.info.model,
            fake=structured.info.fake,
            latency_ms=structured.latency_ms,
            label=structured.info.label,
            billing=structured.info.billing,
            prompt_tokens=(
                structured.usage.prompt_tokens if structured.usage is not None else None
            ),
            completion_tokens=(
                structured.usage.completion_tokens if structured.usage is not None else None
            ),
        )
        logger.info(
            "recommendation.generated status=ok candidates=%d source=model items=%d latency_ms=%d",
            len(merged),
            len(wardrobe),
            structured.latency_ms,
        )
        return self._result(
            plan=plan,
            considered=len(wardrobe),
            total=wardrobe_total,
            worn_on=worn_on,
            occasion=occasion,
            note=note,
            variant=variant,
            source="model",
            fallback_reason=None,
            model=usage,
            ranked=merged,
        )

    # ------------------------------------------------------------------
    # 模型路径
    # ------------------------------------------------------------------
    def _refuse_model_path(self) -> FallbackReason | None:
        """决定"能不能走模型"。返回原因表示不走。

        顺序是有意的：隐私设置先于"有没有配置"，因为 `local_only` 的含义是
        "一个字节都不许出去"，此时讨论供应商配没配好没有意义。
        """
        if self._settings.privacy_mode is PrivacyMode.local_only:
            return FallbackReason.privacy_local_only

        info = self._llm.info
        if info.unavailable_reason is not None or not info.capabilities:
            return FallbackReason.not_configured
        if info.fake:
            return FallbackReason.fake_provider
        return None

    def _build_request(
        self,
        *,
        plan: Plan,
        worn_on: date,
        occasion: OutfitOccasion,
        note: str | None,
        style: list[str],
        avoid: list[str],
    ) -> TextRequest:
        """构造提示词。**只放推荐必需的最小字段**。

        不放：用户 id / 邮箱 / 昵称、图片、历史记录、其他用户的任何数据。
        """
        payload = {
            "occasion": _OCCASION_LABELS.get(occasion, occasion.value),
            "worn_on": worn_on.isoformat(),
            "note": note,
            "preferences": {"style": style, "avoid": avoid},
            "candidates": [
                {
                    "candidate_id": candidate.candidate_id,
                    "items": [
                        {
                            "name": item.name,
                            "category": item.category,
                            "color": item.color,
                        }
                        for item in candidate.items
                    ],
                }
                for candidate in plan.candidates
            ],
        }
        return TextRequest(
            prompt=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            system=_SYSTEM_PROMPT,
            max_output_tokens=min(256, self._settings.llm_max_output_tokens),
            temperature=0.0,
        )

    def _merge_model_output(
        self,
        ranking: _ModelRanking,
        candidates: tuple[Candidate, ...],
        wardrobe: list[WardrobeItem],
    ) -> list[RankedCandidate]:
        """校验模型输出并合并。

        **任何一条不合法就整体拒绝**（降级为规则结果），而不是"丢掉坏的那条、
        留下好的"——后者会让用户看到一份"部分由模型产生、部分由规则产生"的结果，
        而界面只能标一个来源。要么全是模型的，要么全是规则的。
        """
        by_id = {candidate.candidate_id: candidate for candidate in candidates}
        ordered: list[RankedCandidate] = []
        seen: set[int] = set()

        for entry in ranking.entries:
            if entry.candidate_id not in by_id:
                # 幻觉编号（包括别的用户的候选编号：那个集合根本不存在）
                raise LlmInvalidOutput("model referenced a candidate id that was not provided")
            if entry.candidate_id in seen:
                raise LlmInvalidOutput("model repeated a candidate id")
            reason = _clean_text(entry.reason)
            if not reason:
                raise LlmInvalidOutput("model returned a blank reason")
            if len(reason) > MAX_REASON_CHARS:
                raise LlmInvalidOutput("model reason exceeded the length limit")
            seen.add(entry.candidate_id)
            ordered.append(
                RankedCandidate(
                    candidate=replace(by_id[entry.candidate_id], reasons=(reason,)),
                    reason_source="model",
                )
            )

        # 模型没提到的候选排在后面，理由仍是规则写的（并如实标注来源）。
        for candidate in candidates:
            if candidate.candidate_id not in seen:
                ordered.append(RankedCandidate(candidate=candidate, reason_source="rules"))

        ordered = ordered[:MAX_CANDIDATES]
        self._assert_items_are_owned(ordered, wardrobe)
        return ordered

    @staticmethod
    def _assert_items_are_owned(ordered: list[RankedCandidate], wardrobe: list[WardrobeItem]) -> None:
        """最后一道核对：候选里出现的每件衣物都必须在"当前用户的衣柜"里。

        按构造这一步恒真（候选本来就由 `wardrobe` 组合出来），保留它是为了在
        将来有人改动候选来源（比如引入缓存、跨请求复用候选）时**立刻炸掉**，
        而不是悄悄把别人的衣物返回出去。
        """
        owned = {item.item_id for item in wardrobe}
        for entry in ordered:
            for item in entry.candidate.items:
                if item.item_id not in owned:
                    raise LlmInvalidOutput("candidate contained an item outside the current wardrobe")

    # ------------------------------------------------------------------
    # 组装
    # ------------------------------------------------------------------
    @staticmethod
    def _result(
        *,
        plan: Plan,
        considered: int,
        total: int,
        worn_on: date,
        occasion: OutfitOccasion,
        note: str | None,
        variant: int,
        source: str,
        fallback_reason: FallbackReason | None,
        model: ModelUsage | None,
        ranked: Sequence[RankedCandidate],
    ) -> RecommendationResult:
        return RecommendationResult(
            status=plan.status,
            worn_on=worn_on,
            occasion=occasion,
            note=note,
            variant=variant,
            source=source,
            fallback_reason=fallback_reason,
            model=model,
            candidates=tuple(ranked),
            missing_categories=tuple(
                ItemCategory(value) for value in plan.missing_categories
            ),
            message=plan.message,
            wardrobe_total=total,
            wardrobe_considered=considered,
        )


def _report(
    on_step: StepReporter | None,
    name: str,
    status: StepStatus,
    detail: str | None = None,
) -> None:
    """向工作流报告一个步骤已结束。

    `on_step` 可能抛 `WorkflowAborted`（取消/超时）—— 那是**有意的**：让取消
    在下一个步骤边界立刻生效，而不是等整条链路跑完再丢掉结果。所以这里不捕获。
    """
    if on_step is not None:
        on_step.note(name, status, detail)


def _clean_text(value: str) -> str:
    """去掉控制字符并压缩空白。

    模型输出是**不可信内容**：这里只做清洗，不做任何解释 —— 不执行、不当成指令、
    不拼进 SQL 或文件路径。清洗之后它的唯一去处是 JSON 响应里的一个字符串，
    由前端按纯文本渲染。
    """
    cleaned = "".join(char if char.isprintable() else " " for char in value)
    return " ".join(cleaned.split())


__all__ = [
    "FEEDBACK_WINDOW_DAYS",
    "MAX_FEEDBACK_SIGNALS",
    "WEATHER_NOTE",
    "FallbackReason",
    "FeedbackSignals",
    "ModelUsage",
    "RankedCandidate",
    "RecommendationResult",
    "RecommendationService",
]

