"""单件衣物草稿：文本推测与视觉结果 → 统一的草稿契约（Phase 9）。

## 这一层不碰数据库、不碰网络

`draft_from_text()` 是纯函数；`draft_from_vision()` 只把"已经解析好的结构化结果"
翻译成草稿。调用模型、读资产、落库都在 `draft_service.py`，这里只负责**语义**：
什么算确定、什么算不确定、哪些内容一律不许进草稿。

## 三条刻意的取舍

1. **三档确定度，没有百分比。** `certain / uncertain / unknown` 能被用户直接理解，
   也能被界面直接渲染成"⚠ 待确认"。而"置信度 0.83"是编出来的精确 —— 模型没给
   这种数字（给了也不可信），我们也不造。
2. **文本路径不假装是识别。** 它只是把用户自己写的一句话拆成"名称 + 类别 + 颜色"，
   类别与颜色来自**关键词表**，因此一律标 `uncertain`；名称是用户原话，标 `certain`
   （除非它看起来像一整句话）。
3. **无关信息直接丢弃。** 品牌、价格、人物、身体属性、地点不进草稿，也不进日志。
   视觉结果里出现这些字段时不是"报错"，而是**根本不在 Schema 里** ——
   `extra="forbid"` 会让它们变成一次明确的拒绝，而不是悄悄被保存下来。

## 两条路都不创建衣物

草稿是返回值，不是数据库行。保存必须由用户点"保存"走 `POST /items`。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import ItemCategory

#: 名称长度上限，与 `items.name VARCHAR(120)` 一致。超了草稿就截断 ——
#: 截断比"422 让你自己删"更符合草稿的语义。
MAX_NAME_CHARS: Final = 120
#: 颜色长度上限，与 `items.color VARCHAR(32)` 一致。
MAX_COLOR_CHARS: Final = 32
#: 说明/建议条数与单条长度。模型的"备注"是自由文本，必须设上限。
MAX_NOTES: Final = 3
MAX_NOTE_CHARS: Final = 80

#: 看起来像"一整句话"的标点。带这些符号的文本不该直接当衣物名称。
_SENTENCE_MARKS: Final = ("，", "。", "；", "！", "？", ",", ".", ";", "!", "?")

#: 类别关键词。**顺序有意义**：先匹配更具体的（连衣裙优先于半身裙，
#: 外套优先于上衣），否则"连衣裙"会被"裙"抢先判成下装。
_CATEGORY_HINTS: Final[tuple[tuple[ItemCategory, tuple[str, ...]], ...]] = (
    (ItemCategory.dress, ("连衣裙", "长裙", "旗袍", "连体裤")),
    (ItemCategory.outerwear, ("外套", "大衣", "风衣", "夹克", "羽绒", "皮衣", "开衫", "西装")),
    (ItemCategory.bottom, ("裤", "裙", "短裤", "打底")),
    (ItemCategory.shoes, ("鞋", "靴", "拖鞋", "凉鞋")),
    (ItemCategory.accessory, ("帽", "围巾", "包", "皮带", "腰带", "手套", "眼镜", "项链", "耳环")),
    (ItemCategory.top, ("衬衫", "T恤", "t恤", "卫衣", "毛衣", "针织", "背心", "吊带", "上衣", "polo")),
)

#: 颜色词 → 规范化写法。单字别名（"白"）单独列，避免"白色"被拆成两段匹配。
_COLOR_HINTS: Final[dict[str, str]] = {
    "白色": "白色",
    "白": "白色",
    "黑色": "黑色",
    "黑": "黑色",
    "灰色": "灰色",
    "灰": "灰色",
    "蓝色": "蓝色",
    "蓝": "蓝色",
    "藏青": "藏青",
    "藏蓝": "藏青",
    "红色": "红色",
    "红": "红色",
    "绿色": "绿色",
    "绿": "绿色",
    "黄色": "黄色",
    "黄": "黄色",
    "橙色": "橙色",
    "橘色": "橙色",
    "紫色": "紫色",
    "粉色": "粉色",
    "棕色": "棕色",
    "咖啡色": "棕色",
    "卡其": "卡其",
    "米色": "米色",
    "驼色": "驼色",
    "银色": "银色",
    "金色": "金色",
    "牛仔蓝": "牛仔蓝",
    "军绿": "军绿",
}


class Confidence(StrEnum):
    """三档确定度。**刻意没有数值** —— 见模块 docstring。"""

    certain = "certain"
    uncertain = "uncertain"
    unknown = "unknown"


class DraftOrigin(StrEnum):
    text = "text"
    vision = "vision"
    #: 适配器自报 `fake=True` 的结果。界面必须标注"测试数据"。
    fake = "fake"


@dataclass(frozen=True)
class ItemDraft:
    """一份草稿。**不创建任何记录**，只是给用户改的中间态。"""

    name: str | None
    category: ItemCategory | None
    color: str | None
    name_confidence: Confidence
    category_confidence: Confidence
    color_confidence: Confidence
    origin: DraftOrigin
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def uncertain_fields(self) -> tuple[str, ...]:
        """需要用户确认的字段名（`unknown` 也算要确认）。"""
        names = ("name", "category", "color")
        confidences = (self.name_confidence, self.category_confidence, self.color_confidence)
        return tuple(
            name
            for name, confidence in zip(names, confidences, strict=True)
            if confidence is not Confidence.certain
        )


# ---------------------------------------------------------------------------
# 视觉结果的 Schema（模型必须按这个形状回答）
# ---------------------------------------------------------------------------


class VisionDraftResult(BaseModel):
    """模型看图后必须返回的结构。

    `extra="forbid"` 是隐私的一部分：模型若擅自返回 `brand` / `person` /
    `body_type` 之类的字段，整次识别会被判为"输出不合法"而丢弃，
    而不是把这些信息顺手存下来。
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=MAX_NAME_CHARS)
    category: str = Field(default="unknown", max_length=32)
    color: str | None = Field(default=None, max_length=MAX_COLOR_CHARS)
    #: 模型自报"我拿不准"的字段名，只能是 name / category / color
    uncertain: list[str] = Field(default_factory=list, max_length=3)
    #: 给用户看的提示（例如"图片较暗，颜色可能不准"）
    notes: list[str] = Field(default_factory=list, max_length=MAX_NOTES)


_VALID_FIELDS: Final = frozenset({"name", "category", "color"})
_UNKNOWN_CATEGORY: Final = "unknown"


class InvalidVisionDraft(ValueError):
    """模型输出形状对、但语义不可用（例如编了一个不存在的类别）。"""


# ---------------------------------------------------------------------------
# 文本路径
# ---------------------------------------------------------------------------


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    collapsed = " ".join(value.split())
    return collapsed or None


def _truncate(value: str, limit: int) -> str:
    return value[:limit]


def _hint_category(text: str) -> ItemCategory | None:
    for category, keywords in _CATEGORY_HINTS:
        if any(keyword in text for keyword in keywords):
            return category
    return None


def _hint_color(text: str) -> str | None:
    # 长词优先："白色" 应该赢过 "白"，"牛仔蓝" 应该赢过 "蓝"
    for word in sorted(_COLOR_HINTS, key=len, reverse=True):
        if word in text:
            return _COLOR_HINTS[word]
    return None


def draft_from_text(
    description: str,
    *,
    category: ItemCategory | None = None,
    color: str | None = None,
) -> ItemDraft:
    """把用户写的一句话拆成草稿。

    `category` / `color` 若由用户显式给出（来自表单控件），就是 `certain`；
    由关键词猜出来的才是 `uncertain`。名称永远是用户原话，除非它看起来像一整句话。
    """
    text = _clean(description)
    if text is None:
        raise ValueError("描述不能为空")

    name = _truncate(text, MAX_NAME_CHARS)
    looks_like_sentence = len(text) > 60 or any(mark in text for mark in _SENTENCE_MARKS)

    hinted_category = category or _hint_category(text)
    hinted_color = color or _hint_color(text)
    guessed: list[str] = []
    if category is None and hinted_category is not None:
        guessed.append("类别")
    if color is None and hinted_color is not None:
        guessed.append("颜色")
    notes: tuple[str, ...] = (
        (f"{'、'.join(guessed)}来自关键词推测，请确认。",) if guessed else ()
    )

    return ItemDraft(
        name=name,
        category=hinted_category,
        color=_truncate(hinted_color, MAX_COLOR_CHARS) if hinted_color else None,
        name_confidence=Confidence.uncertain if looks_like_sentence else Confidence.certain,
        category_confidence=(
            Confidence.certain
            if category is not None
            else (Confidence.uncertain if hinted_category else Confidence.unknown)
        ),
        color_confidence=(
            Confidence.certain
            if color is not None
            else (Confidence.uncertain if hinted_color else Confidence.unknown)
        ),
        origin=DraftOrigin.text,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# 视觉路径
# ---------------------------------------------------------------------------


def draft_from_vision(result: VisionDraftResult, *, fake: bool) -> ItemDraft:
    """把校验过的结构化结果翻译成草稿。

    `fake=True` 时来源标 `fake`：这条信息会一路带到界面，用来显示"测试数据"。
    """
    raw_category = (result.category or "").strip()
    if raw_category and raw_category != _UNKNOWN_CATEGORY:
        try:
            category: ItemCategory | None = ItemCategory(raw_category)
        except ValueError as exc:
            raise InvalidVisionDraft("unknown category value") from exc
    else:
        category = None

    name = _clean(result.name)
    color = _clean(result.color)

    uncertain = {item.strip().lower() for item in result.uncertain if item.strip()}
    if not uncertain <= _VALID_FIELDS:
        raise InvalidVisionDraft("uncertain listed an unknown field")

    notes = tuple(
        _truncate(" ".join(note.split()), MAX_NOTE_CHARS) for note in result.notes if note.strip()
    )[:MAX_NOTES]

    def confidence(value: str | None, field_name: str) -> Confidence:
        if value is None:
            return Confidence.unknown
        return Confidence.uncertain if field_name in uncertain else Confidence.certain

    return ItemDraft(
        name=_truncate(name, MAX_NAME_CHARS) if name else None,
        category=category,
        color=_truncate(color, MAX_COLOR_CHARS) if color else None,
        name_confidence=confidence(name, "name"),
        category_confidence=confidence(category.value if category else None, "category"),
        color_confidence=confidence(color, "color"),
        origin=DraftOrigin.fake if fake else DraftOrigin.vision,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# 提示词
# ---------------------------------------------------------------------------

VISION_SYSTEM_PROMPT: Final = (
    "你在为一个衣物管理应用识别**单件**衣物。只输出一个 JSON 对象，形如 "
    '{"name":"白色棉质衬衫","category":"top","color":"白色","uncertain":[],"notes":[]}，'
    "不要输出代码块或解释性文字。\n"
    "category 只能取：top / bottom / outerwear / dress / shoes / accessory / other / unknown。\n"
    "name 不超过 20 个字，只描述衣物本身；看不清就给 null。\n"
    "color 用最常见的中文颜色词，看不清就给 null。\n"
    "拿不准的字段名放进 uncertain（只能写 name / category / color）。\n"
    "notes 最多 3 条、每条不超过 40 字，只写与这件衣物本身有关的提示。\n"
    "禁止输出品牌、价格、人物、身体特征（身高体重体型肤色年龄性别）、地点、"
    "拍摄设备等与衣物无关的信息；不要推测谁在穿、穿给谁看。"
)

VISION_USER_PROMPT: Final = "请识别这张图片里的单件衣物，并按约定的 JSON 返回。"


__all__ = [
    "VISION_SYSTEM_PROMPT",
    "VISION_USER_PROMPT",
    "Confidence",
    "DraftOrigin",
    "InvalidVisionDraft",
    "ItemDraft",
    "VisionDraftResult",
]
