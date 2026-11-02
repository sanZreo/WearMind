"""草稿语义的测试（Phase 9，纯函数，不碰数据库与网络）。

盯的是四件事：

1. **文本路径不假装识别**：类别/颜色来自关键词就标 `uncertain`，用户自己选的才是 `certain`；
2. **不确定就是不确定**：没有值 = `unknown`，没有百分比；
3. **无关信息进不来**：模型返回品牌/人物/身体属性时整份输出被拒（`extra="forbid"`）；
4. **草稿可以很空**：什么都认不出来时返回一个全 `unknown` 的草稿，
   而不是编一个像样的答案。
"""

from __future__ import annotations

import pytest
from app.models.enums import ItemCategory
from app.services.item_draft import (
    MAX_NAME_CHARS,
    Confidence,
    DraftOrigin,
    InvalidVisionDraft,
    VisionDraftResult,
    draft_from_text,
    draft_from_vision,
)
from pydantic import ValidationError

# ---------------------------------------------------------------------------
# 文本路径
# ---------------------------------------------------------------------------


def test_text_draft_marks_keyword_guesses_as_uncertain():
    draft = draft_from_text("白色棉质衬衫")

    assert draft.origin is DraftOrigin.text
    assert draft.name == "白色棉质衬衫"
    assert draft.category is ItemCategory.top
    assert draft.color == "白色"
    # 名称是用户原话 → certain；类别与颜色是猜的 → uncertain
    assert draft.name_confidence is Confidence.certain
    assert draft.category_confidence is Confidence.uncertain
    assert draft.color_confidence is Confidence.uncertain
    assert draft.uncertain_fields == ("category", "color")
    assert draft.notes and "关键词" in draft.notes[0]


def test_explicit_category_and_color_are_certain_and_not_overridden():
    draft = draft_from_text(
        "灰色针织衫", category=ItemCategory.bottom, color="藏青"
    )

    assert draft.category is ItemCategory.bottom, "用户选定的类别不能被关键词覆盖"
    assert draft.color == "藏青"
    assert draft.category_confidence is Confidence.certain
    assert draft.color_confidence is Confidence.certain
    assert draft.notes == ()


def test_sentence_like_description_marks_the_name_uncertain():
    draft = draft_from_text("上周买的灰色针织衫，很软，还没穿过")

    assert draft.name_confidence is Confidence.uncertain
    assert "name" in draft.uncertain_fields


def test_long_description_is_truncated_to_the_column_length():
    draft = draft_from_text("长" * 300)

    assert draft.name is not None
    assert len(draft.name) == MAX_NAME_CHARS


def test_unknown_keywords_produce_unknown_not_a_guess():
    draft = draft_from_text("一件说不上是什么的东西")

    assert draft.category is None
    assert draft.category_confidence is Confidence.unknown
    assert draft.color is None
    assert draft.color_confidence is Confidence.unknown


def test_category_hint_ordering_prefers_the_specific_word():
    assert draft_from_text("藏青连衣裙").category is ItemCategory.dress
    assert draft_from_text("牛仔半身裙").category is ItemCategory.bottom
    assert draft_from_text("卡其风衣").category is ItemCategory.outerwear


def test_blank_description_is_rejected():
    with pytest.raises(ValueError):
        draft_from_text("   ")


# ---------------------------------------------------------------------------
# 视觉路径
# ---------------------------------------------------------------------------


def _vision(**overrides) -> VisionDraftResult:
    payload = {
        "name": "白色棉质衬衫",
        "category": "top",
        "color": "白色",
        "uncertain": [],
        "notes": [],
    }
    payload.update(overrides)
    return VisionDraftResult(**payload)


def test_vision_draft_maps_every_field():
    draft = draft_from_vision(_vision(), fake=False)

    assert draft.origin is DraftOrigin.vision
    assert draft.name == "白色棉质衬衫"
    assert draft.category is ItemCategory.top
    assert draft.color == "白色"
    assert draft.uncertain_fields == ()


def test_vision_draft_marks_self_reported_uncertainty():
    draft = draft_from_vision(_vision(color="白色", uncertain=["color"]), fake=False)

    assert draft.color_confidence is Confidence.uncertain
    assert draft.uncertain_fields == ("color",)


def test_vision_unknown_category_becomes_none():
    draft = draft_from_vision(_vision(category="unknown"), fake=False)

    assert draft.category is None
    assert draft.category_confidence is Confidence.unknown
    assert "category" in draft.uncertain_fields


def test_vision_fake_is_labelled_as_fake():
    draft = draft_from_vision(_vision(), fake=True)

    assert draft.origin is DraftOrigin.fake, "Fake 的来源必须可区分，界面要标「测试数据」"


def test_vision_cannot_invent_a_category():
    with pytest.raises(InvalidVisionDraft):
        draft_from_vision(_vision(category="spacesuit"), fake=False)


def test_vision_cannot_mark_an_unknown_field_as_uncertain():
    with pytest.raises(InvalidVisionDraft):
        draft_from_vision(_vision(uncertain=["brand"]), fake=False)


def test_vision_output_rejects_extra_fields():
    """品牌、人物、身体属性必须**根本进不来** —— 不是"进来了但不保存"。"""
    with pytest.raises(ValidationError):
        VisionDraftResult(
            name="白衬衫",
            category="top",
            color="白色",
            brand="某品牌",
            body_type="偏瘦",
            person="一位女性",
        )


def test_vision_notes_are_bounded():
    with pytest.raises(ValidationError):
        VisionDraftResult(name="x", category="top", notes=["a"] * 4)


def test_vision_note_text_is_normalised_and_truncated():
    draft = draft_from_vision(
        _vision(notes=["  图片较暗，\n颜色可能不准  "], uncertain=["color"]), fake=False
    )

    assert draft.notes == ("图片较暗， 颜色可能不准",)


def test_empty_vision_result_stays_honestly_empty():
    draft = draft_from_vision(
        VisionDraftResult(name=None, category="unknown", color=None), fake=False
    )

    assert draft.name is None and draft.category is None and draft.color is None
    assert set(draft.uncertain_fields) == {"name", "category", "color"}
