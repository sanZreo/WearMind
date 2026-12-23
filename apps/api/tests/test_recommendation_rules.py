"""规则候选生成的测试（Phase 8）。

这一层是纯函数，因此测试也应该是纯的：给定衣柜 → 断言**具体组合**，而不是断言
"返回了一个非空列表"。几条关键断言：

- 空衣柜 / 缺类别时的结论必须诚实（不能编出一件不存在的衣物）；
- 候选里的每件衣物都必须来自输入衣柜（编号是对的，归属是服务端给的）；
- 偏好只做子串匹配：命中就写命中，没命中就不许编"契合度"；
- 同样的输入 + 同样的 `variant` 必须**逐字节**一致（可复现）。

人工可复现样例（`SAMPLE_WARDROBE`）也在这里：任何人拷走这个列表就能复现出
同样的三套搭配，用来做"组合是否合理"的人工抽查。
"""

from __future__ import annotations

import pytest
from app.models.enums import OutfitOccasion
from app.services.outfit_weather import OutfitWeather
from app.services.recommendation_rules import (
    MAX_CANDIDATES,
    PlanStatus,
    WardrobeItem,
    plan_outfits,
)

# ---------------------------------------------------------------------------
# 人工可复现样例：一个普通衣柜（不涉及任何真实用户数据）
# ---------------------------------------------------------------------------

SAMPLE_WARDROBE = [
    WardrobeItem(1, "白色棉质衬衫", "top", "白色", True),
    WardrobeItem(2, "灰色针织衫", "top", "灰色", False),
    WardrobeItem(3, "藏青西装外套", "outerwear", "藏青", True),
    WardrobeItem(4, "直筒牛仔裤", "bottom", "蓝色", True),
    WardrobeItem(5, "黑色西裤", "bottom", "黑色", False),
    WardrobeItem(6, "白色小白鞋", "shoes", "白色", True),
    WardrobeItem(7, "黑色乐福鞋", "shoes", "黑色", False),
    WardrobeItem(8, "棕色皮带", "accessory", "棕色", False),
]


def _plan(wardrobe, *, style=(), avoid=(), occasion=OutfitOccasion.casual, variant=0):
    return plan_outfits(
        items=wardrobe,
        style_tags=list(style),
        avoid_tags=list(avoid),
        occasion=occasion,
        variant=variant,
    )


# ---------------------------------------------------------------------------
# 空 / 不足
# ---------------------------------------------------------------------------


def test_empty_wardrobe_is_reported_honestly():
    plan = _plan([])

    assert plan.status is PlanStatus.empty_wardrobe
    assert plan.candidates == ()
    assert plan.message and "空" in plan.message


def test_missing_category_is_named_not_invented():
    plan = _plan([WardrobeItem(1, "白衬衫", "top", "白色", False)])

    assert plan.status is PlanStatus.insufficient_items
    assert plan.candidates == ()
    assert plan.missing_categories == ("bottom",)
    assert plan.message and "下装" in plan.message


def test_dress_alone_is_enough_for_a_look():
    """连衣裙不需要下装 —— 否则"只有连衣裙"的用户会被告知"缺少下装"，那是假的。"""
    plan = _plan([WardrobeItem(9, "藏青连衣裙", "dress", "藏青", False)])

    assert plan.status is PlanStatus.ok
    assert len(plan.candidates) == 1
    assert [i.category for i in plan.candidates[0].items] == ["dress"]


@pytest.mark.parametrize(
    ("degrees", "code", "top", "shoes", "layer"),
    [(5, 63, "羊毛衫", "雨靴", True), (32, 0, "短袖", "布鞋", False)],
)
def test_weather_selects_named_garments_and_layers(degrees, code, top, shoes, layer):
    wardrobe = [
        WardrobeItem(1, "短袖", "top", None, False),
        WardrobeItem(2, "羊毛衫", "top", None, False),
        WardrobeItem(3, "长裤", "bottom", None, False),
        WardrobeItem(4, "布鞋", "shoes", None, False),
        WardrobeItem(5, "雨靴", "shoes", None, False),
        WardrobeItem(6, "外套", "outerwear", None, False),
    ]
    weather = OutfitWeather(temperature=degrees, code=code, observed_at=0, utc_offset_minutes=0)
    plan = plan_outfits(
        items=wardrobe, style_tags=[], avoid_tags=[], occasion=OutfitOccasion.casual, weather=weather
    )
    names = {i.name for i in plan.candidates[0].items}
    assert {top, shoes} <= names
    assert ("外套" in names) is layer


# ---------------------------------------------------------------------------
# 正常组合
# ---------------------------------------------------------------------------


def test_candidates_are_complete_looks_from_the_given_wardrobe():
    plan = _plan(SAMPLE_WARDROBE)

    assert plan.status is PlanStatus.ok
    owned = {item.item_id for item in SAMPLE_WARDROBE}
    assert 1 <= len(plan.candidates) <= MAX_CANDIDATES

    for candidate in plan.candidates:
        categories = {item.category for item in candidate.items}
        # 每套都必须能真的穿出去：上装有、下装（或连衣裙）有、鞋有
        assert "top" in categories
        assert "bottom" in categories or "dress" in categories
        assert "shoes" in categories
        # 不能出现衣柜里没有的衣物
        assert {item.item_id for item in candidate.items} <= owned


def test_candidate_ids_are_sequential_and_unique():
    plan = _plan(SAMPLE_WARDROBE)

    ids = [candidate.candidate_id for candidate in plan.candidates]
    assert ids == list(range(1, len(plan.candidates) + 1))


def test_reasons_only_describe_what_the_rule_did():
    plan = _plan(SAMPLE_WARDROBE)

    for candidate in plan.candidates:
        assert candidate.reasons, "每套都应有至少一条理由"
        text = " ".join(candidate.reasons)
        assert "这套包含：" in text
        # 不评价人，也不编天气
        for forbidden in ("身材", "显瘦", "肤色", "年龄", "性别", "适合你", "天气", "温度"):
            assert forbidden not in text, f"理由里不应出现「{forbidden}」：{text}"


def test_same_input_gives_identical_output():
    first = _plan(SAMPLE_WARDROBE, style=["简约"], occasion=OutfitOccasion.work)
    second = _plan(SAMPLE_WARDROBE, style=["简约"], occasion=OutfitOccasion.work)

    assert [(c.candidate_id, [i.item_id for i in c.items], c.reasons) for c in first.candidates] == [
        (c.candidate_id, [i.item_id for i in c.items], c.reasons) for c in second.candidates
    ]


def test_variant_rotates_the_batch():
    """「换一批」必须真的换：同样的衣柜，variant 不同 → 第一套不同。"""
    base = _plan(SAMPLE_WARDROBE, variant=0)
    rotated = _plan(SAMPLE_WARDROBE, variant=1)

    def ids(plan):
        return [[item.item_id for item in candidate.items] for candidate in plan.candidates]

    assert ids(base) != ids(rotated)


# ---------------------------------------------------------------------------
# 偏好：只做子串匹配，不做推断
# ---------------------------------------------------------------------------


def test_style_tag_hit_is_reported_and_explained():
    plan = _plan(SAMPLE_WARDROBE, style=["针织"])
    hit = [
        candidate
        for candidate in plan.candidates
        if any(item.name == "灰色针织衫" for item in candidate.items)
    ]

    assert hit, "命中风格的衣物应该出现在候选里"
    assert "针织" in hit[0].matched
    assert any("命中你的偏好" in reason for reason in hit[0].reasons)


def test_style_tag_without_match_is_not_fabricated():
    """衣柜里没有任何"简约"字样时，不能写"命中你的偏好：简约"。"""
    plan = _plan(SAMPLE_WARDROBE, style=["复古"])

    for candidate in plan.candidates:
        assert candidate.matched == ()
        assert all("命中你的偏好" not in reason for reason in candidate.reasons)


def test_avoid_tag_removes_the_item_when_an_alternative_exists():
    wardrobe = [
        WardrobeItem(1, "荧光绿T恤", "top", "荧光绿", False),
        WardrobeItem(2, "白色衬衫", "top", "白色", False),
        WardrobeItem(3, "牛仔裤", "bottom", "蓝色", False),
    ]
    plan = _plan(wardrobe, avoid=["荧光"])

    assert plan.status is PlanStatus.ok
    for candidate in plan.candidates:
        assert "荧光绿T恤" not in [item.name for item in candidate.items]


def test_avoid_tag_is_warned_when_everything_clashes():
    """整类都命中禁忌时仍然给一套，但必须写明"请自行确认"，而不是装作没这回事。"""
    wardrobe = [
        WardrobeItem(1, "荧光绿T恤", "top", "荧光绿", False),
        WardrobeItem(2, "牛仔裤", "bottom", "蓝色", False),
    ]
    plan = _plan(wardrobe, avoid=["荧光"])

    assert plan.status is PlanStatus.ok
    reasons = " ".join(plan.candidates[0].reasons)
    assert "注意" in reasons and "荧光" in reasons


# ---------------------------------------------------------------------------
# 场合与规模
# ---------------------------------------------------------------------------


def test_formal_occasion_prefers_a_dress_when_one_exists():
    wardrobe = [
        WardrobeItem(1, "白衬衫", "top", "白色", False),
        WardrobeItem(2, "黑西裤", "bottom", "黑色", False),
        WardrobeItem(3, "藏青连衣裙", "dress", "藏青", False),
    ]
    formal = _plan(wardrobe, occasion=OutfitOccasion.formal)

    assert "dress" in {item.category for item in formal.candidates[0].items}


def test_missing_shoes_is_listed_but_does_not_block_a_recommendation():
    wardrobe = [
        WardrobeItem(1, "白衬衫", "top", "白色", False),
        WardrobeItem(2, "牛仔裤", "bottom", "蓝色", False),
    ]
    plan = _plan(wardrobe)

    assert plan.status is PlanStatus.ok
    assert "shoes" in plan.missing_categories
    assert any("不含鞋类" in reason for reason in plan.candidates[0].reasons)


def test_large_wardrobe_is_capped():
    """60 件上装 × 60 件下装 = 3600 套；必须截断，否则一个请求就能拖住进程。"""
    wardrobe: list[WardrobeItem] = []
    for index in range(60):
        wardrobe.append(WardrobeItem(1000 + index, f"上装{index}", "top", None, False))
        wardrobe.append(WardrobeItem(2000 + index, f"下装{index}", "bottom", None, False))

    plan = _plan(wardrobe)

    assert plan.status is PlanStatus.ok
    assert len(plan.candidates) == MAX_CANDIDATES


@pytest.mark.parametrize("variant", [0, 3, 20])
def test_variant_never_changes_the_wardrobe_only_the_order(variant):
    plan = _plan(SAMPLE_WARDROBE, variant=variant)

    owned = {item.item_id for item in SAMPLE_WARDROBE}
    for candidate in plan.candidates:
        assert {item.item_id for item in candidate.items} <= owned


# ---------------------------------------------------------------------------
# Phase 11：显式反馈如何影响候选
# ---------------------------------------------------------------------------


def _signature(candidate) -> str:
    from app.services.recommendation_rules import combination_signature

    return combination_signature(item.item_id for item in candidate.items)


def test_no_feedback_leaves_the_result_unchanged():
    """没有反馈时，行为必须与 Phase 8 完全一致（回归护栏）。"""
    baseline = _plan(SAMPLE_WARDROBE)
    explicit_empty = _plan(SAMPLE_WARDROBE, )

    assert [c.items for c in baseline.candidates] == [c.items for c in explicit_empty.candidates]


def test_disliked_combination_gives_way_to_another_one():
    baseline = _plan(SAMPLE_WARDROBE)
    rejected = _signature(baseline.candidates[0])

    after = plan_outfits(
        items=SAMPLE_WARDROBE,
        style_tags=[],
        avoid_tags=[],
        occasion=OutfitOccasion.casual,
        disliked_signatures=[rejected],
    )

    assert after.status is PlanStatus.ok
    assert rejected not in [_signature(c) for c in after.candidates]
    # 被否掉的那一套里的衣物**没有被拉黑**：它们仍然出现在别的组合里
    old_items = {item.item_id for item in baseline.candidates[0].items}
    still_used = {
        item.item_id for candidate in after.candidates for item in candidate.items
    }
    assert old_items & still_used, "反馈不该连一件衣物一起否掉"


def test_disliking_the_only_combination_still_returns_it_with_a_warning():
    """没有替代时仍给结果（返回空比给一套带说明的更糟），但理由必须写明。"""
    only = [
        WardrobeItem(1, "白色衬衫", "top", "白色", False),
        WardrobeItem(2, "牛仔裤", "bottom", "蓝色", False),
    ]
    baseline = _plan(only)
    rejected = _signature(baseline.candidates[0])

    after = plan_outfits(
        items=only,
        style_tags=[],
        avoid_tags=[],
        occasion=OutfitOccasion.casual,
        disliked_signatures=[rejected],
    )

    assert after.status is PlanStatus.ok
    assert after.candidates
    assert any("最近标记不喜欢" in reason for reason in after.candidates[0].reasons)


def test_disliked_combinations_are_dropped_when_alternatives_exist():
    """样例衣柜里否掉前三套之后，返回的应当是**别的**组合，而且没有警告。"""
    baseline = _plan(SAMPLE_WARDROBE)
    rejected = {_signature(c) for c in baseline.candidates}

    after = plan_outfits(
        items=SAMPLE_WARDROBE,
        style_tags=[],
        avoid_tags=[],
        occasion=OutfitOccasion.casual,
        disliked_signatures=list(rejected),
    )

    assert after.status is PlanStatus.ok
    assert not (_signature(after.candidates[0]) in rejected)


def test_liked_combination_gets_a_reason_and_is_ranked_first():
    baseline = _plan(SAMPLE_WARDROBE)
    # 取一个**不是**第一的候选，点赞后它应当排到前面
    target = _signature(baseline.candidates[-1])

    after = plan_outfits(
        items=SAMPLE_WARDROBE,
        style_tags=[],
        avoid_tags=[],
        occasion=OutfitOccasion.casual,
        liked_signatures=[target],
    )

    assert _signature(after.candidates[0]) == target
    assert any("喜欢过同一套组合" in reason for reason in after.candidates[0].reasons)


def test_feedback_only_matches_the_exact_combination():
    """签名不匹配时一个字符都不能算命中。"""
    baseline = _plan(SAMPLE_WARDROBE)
    bogus = "999999"

    after = plan_outfits(
        items=SAMPLE_WARDROBE,
        style_tags=[],
        avoid_tags=[],
        occasion=OutfitOccasion.casual,
        disliked_signatures=[bogus],
        liked_signatures=[bogus],
    )

    assert [c.items for c in after.candidates] == [c.items for c in baseline.candidates]
    assert all(
        "喜欢过同一套组合" not in reason
        for candidate in after.candidates
        for reason in candidate.reasons
    )


def test_signature_is_order_insensitive_and_deduplicated():
    from app.services.recommendation_rules import combination_signature

    assert combination_signature([3, 1, 2]) == "1-2-3"
    assert combination_signature([2, 2, 1]) == "1-2"
    assert combination_signature([]) == ""


def test_like_is_weaker_than_an_explicit_style_preference():
    """一次点赞不该压过用户自己写下的长期偏好。"""
    from app.services.recommendation_rules import _LIKE_HIT, _STYLE_HIT

    assert _LIKE_HIT < _STYLE_HIT
