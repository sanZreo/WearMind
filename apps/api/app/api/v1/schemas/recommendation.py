"""推荐接口的请求 / 响应模型（Phase 8）。

三条设计：

1. `extra="forbid"`：请求体里出现 `user_id` / `item_ids` 之类的字段直接 422。
   衣物只能来自服务端衣柜，**客户端无法指定**要推荐哪几件。
2. `use_model` 默认为 `false`：默认是纯规则推荐，不联网。切到模型增强必须是用户
   在界面上**显式勾选**，而不是"配了 Key 就自动发出去"。
3. 响应把"结果来源"写在最外层（`source` + `fallback_reason` + `model`），
   前端因此不可能把规则结果当成模型结果展示 —— 这个字段是给用户看的，
   不是给日志看的。
"""

from __future__ import annotations

from datetime import date, timedelta

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import ItemCategory, OutfitOccasion
from app.services.outfit_weather import OutfitWeather
from app.services.recommendation_rules import MAX_CANDIDATES, PlanStatus
from app.services.recommendation_workflow import MAX_NOTE_CHARS, MAX_VARIANT
from app.services.workflow import MAX_STEPS, StepStatus, WorkflowOutcome

#: 与穿搭记录同一套时区宽容：允许到"明天"，多出的一天不参与任何判断。
_FUTURE_TOLERANCE = timedelta(days=1)
_MIN_WORN_ON = date(2000, 1, 1)


class RecommendationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    weather: OutfitWeather | None = None

    worn_on: date | None = Field(
        default=None,
        description="要为什么时候搭配。省略 = 今天（服务端日期）",
    )
    occasion: OutfitOccasion = Field(default=OutfitOccasion.casual, description="场合")
    note: str | None = Field(
        default=None,
        max_length=MAX_NOTE_CHARS,
        description="可选说明，例如「今天降温」「要见客户」。会作为数据（不是指令）传给模型",
    )
    variant: int = Field(
        default=0,
        ge=0,
        le=MAX_VARIANT,
        description="「换一批」的轮换位；同样的输入 + 同样的 variant 结果一致",
    )
    use_model: bool = Field(
        default=False,
        description=(
            "是否允许把**本次候选**（衣物名称/类别/颜色、偏好标签、场合、日期、备注）"
            "发送给已配置的在线模型，仅用于排序与解释。默认关闭。"
        ),
    )

    @field_validator("worn_on")
    @classmethod
    def _within_range(cls, value: date | None) -> date | None:
        if value is None:
            return None
        if value < _MIN_WORN_ON:
            raise ValueError(f"日期不能早于 {_MIN_WORN_ON.isoformat()}")
        if value > date.today() + _FUTURE_TOLERANCE:
            raise ValueError("日期不能晚于今天")
        return value

    @field_validator("note")
    @classmethod
    def _blank_note_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class CandidateItemOut(BaseModel):
    item_id: int
    name: str
    category: ItemCategory
    color: str | None
    has_image: bool = Field(description="是否有图；有图时前端走授权图片接口取缩略图")


class CandidateOut(BaseModel):
    candidate_id: int = Field(description="候选编号，只在本响应内有效")
    items: list[CandidateItemOut] = Field(min_length=1)
    reasons: list[str] = Field(description="理由，逐条陈述规则做了什么")
    reason_source: str = Field(description="`rules` 或 `model` —— 这段理由是谁写的")
    matched_preferences: list[str] = Field(description="命中的显式偏好标签（子串匹配）")


class WeatherOut(BaseModel):
    """本次候选是否实际使用天气，以及本地规则的搭配说明。"""

    available: bool = False
    note: str


class WardrobeUsageOut(BaseModel):
    """这次推荐到底用了多少件衣物。

    存在的理由只有一个：**不暗示"整个衣橱都参与了"**。组合数量是乘法，
    因此参与计算的衣物有上限（`RECOMMENDATION_MAX_ITEMS`）；超过上限的部分
    完全不参与。界面必须能如实说出这件事，而不是让用户以为推荐"看完了"衣柜。
    """

    total: int = Field(description="衣柜里一共有多少件")
    considered: int = Field(description="真正参与这次推荐的有多少件")
    truncated: bool = Field(description="`considered < total` 即为 true：其余未参与")
    note: str | None = Field(default=None, description="截断时给用户看的一句话")


class ModelUsageOut(BaseModel):
    """模型调用元信息。`fake=true` 的结果不会被当成真实模型输出展示。

    `billing` 回答"这次花的是谁的额度"：`personal` 是用户自己的 Key（费用由该
    Key 所属账号承担），`public` 是服务端配置的公共模型。**没有余额与账单字段** ——
    服务端没有查询接口，画一个数字出来就是编的。
    """

    provider: str
    #: 面向用户的供应商名；`null` 时界面退回适配器名
    provider_label: str | None = None
    model: str
    fake: bool
    latency_ms: int | None
    billing: str = Field(default="none", description="`personal` / `public` / `none`")
    #: 供应商真的返回了 usage 才有值；拿不到就是 null，不估算
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


class ExecutionStepOut(BaseModel):
    """一个步骤的结果。

    只有**名字、状态、耗时**。`detail` 是机器标记（`candidates=3`、`fallback=timeout`），
    它留在日志里，不下发给浏览器 —— 界面需要的"为什么降级"由外层
    `fallback_reason` 回答，不需要看到内部流水线的细节。
    """

    name: str = Field(description="步骤名，来自固定流水线")
    status: StepStatus
    latency_ms: int = Field(ge=0, description="距上一步结束的毫秒数（实测，不是估算）")


class ExecutionOut(BaseModel):
    """一次运行的追踪信息。

    `id` 只用于把响应和日志对上（16 位十六进制），**不是**访问凭据：没有端点
    能拿它换数据，它也不出现在任何鉴权判断里。
    """

    id: str
    outcome: WorkflowOutcome
    duration_ms: int = Field(ge=0)
    steps: list[ExecutionStepOut] = Field(max_length=MAX_STEPS)
    reason: str | None = Field(
        default=None,
        description="终态原因：`superseded` / `deadline` / `step_limit` / 错误类别 / 降级原因",
    )


class RecommendationOut(BaseModel):
    status: PlanStatus
    worn_on: date
    occasion: OutfitOccasion
    note: str | None
    variant: int
    source: str = Field(description="`rules` 或 `model`：这一份结果实际由谁产生")
    fallback_reason: str | None = Field(
        default=None,
        description="请求了模型增强却降级时的原因；纯规则模式为 null",
    )
    model: ModelUsageOut | None = None
    wardrobe: WardrobeUsageOut
    weather: WeatherOut
    execution: ExecutionOut
    recommendation_id: str | None = Field(
        default=None,
        description=(
            "这次推荐的**可验证凭据**，提交反馈时必须带上。\n\n"
            "为 null 表示这次不能反馈（没有候选，或凭据没写成功）—— "
            "它只是随机串，不是访问凭据。"
        ),
    )
    candidates: list[CandidateOut] = Field(
        max_length=MAX_CANDIDATES,
        description="空的含义见 `status` 与 `message`",
    )
    missing_categories: list[ItemCategory] = Field(
        default_factory=list,
        description="衣柜里缺的类别（例如没有鞋）",
    )
    message: str | None = None
