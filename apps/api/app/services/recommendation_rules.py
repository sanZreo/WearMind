"""确定性候选生成：Phase 8 推荐的"规则底座"。

## 这一层负责什么

输入是**已经属于当前用户**的衣物与显式偏好，输出是最多 3 套候选组合。全程纯函数：
不查库、不联网、不看时间、不用随机数。同样的输入 + 同样的 `variant` 永远给同样的
输出 —— 这是"推荐可复现、可人工抽查"的前提，也是测试能断言具体组合的前提。

## 为什么先做规则再做模型

模型放在规则**之后**，只负责排序与解释。这样即使模型不可用、超时或胡说，用户拿到的
仍然是一套由真实衣物组成的搭配；反过来（先让模型挑、再拿规则兜底）就会在降级时
必然暴露"降级结果和正常结果完全是两套东西"。

## 明确的边界

- **不推断**性别、体型、年龄、肤色。这些属性用户没有提供，我们就不假装知道。
- 有当日天气时调整衣物与外套；缺少天气时沿用原有规则。
- 场合只影响**结构**（例如正式/约会/聚会时，连衣裙会被优先考虑），
  不影响"什么风格适合你"——那需要审美判断，本阶段没有数据支撑。
- 偏好标签是自由文本，只能做**名称/颜色的子串匹配**。命中就写"命中你的偏好"，
  没命中就不写 —— 不编造"风格契合度 87%"这种数字。

## 规模上限

衣柜可能有几百件，而组合是乘法：60 件上装 × 60 件下装就是 3600 套。所以每个类别先
截断、骨架生成再截断、最终只回 3 套。上限全部是常量而不是配置：它们表达的是
"单次请求的 CPU 预算"，不是产品可调项。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from app.models.enums import ItemCategory, OutfitOccasion
from app.services.outfit_weather import OutfitWeather

#: 参与计算的衣物上限（按"最近添加"取前 N 件）。
MAX_ITEMS_CONSIDERED: Final = 60
#: 每个类别进入骨架生成的上限。
MAX_PER_CATEGORY: Final = 6
MAX_SHOES: Final = 4
MAX_OUTERWEAR: Final = 3
MAX_ACCESSORY: Final = 3
#: 骨架（组合）上限：先截断再打分，避免 O(n²) 之后再排序。
MAX_SKELETONS: Final = 48
#: 一次响应最多几套候选。
MAX_CANDIDATES: Final = 3

#: 规则版本。凭据与反馈都记录它：规则一改，旧反馈就不该再按新规则解释。
#: `rules-1` = Phase 8（只按偏好与场合）；`rules-2` = Phase 11（加入显式反馈调整）。
RULES_VERSION: Final = "rules-2"
#: 每套候选最多几条理由（理由太多会淹没"这套由什么组成"）。
MAX_REASONS: Final = 3

_STYLE_HIT: Final = 1.0
#: 命中"要避开的"是**重罚而不是一票否决**：如果整个类别都命中，我们仍要给出一套
#: 能穿的组合，但必须把那句"请注意"写出来 —— 直接返回空会比给一套带警告的更糟。
_AVOID_HIT: Final = -2.5
_SHOES_BONUS: Final = 0.5
_OUTERWEAR_BONUS: Final = 0.2
_DRESS_BONUS: Final = 0.4
#: 命中"你之前喜欢过同一套组合"的加分。
#:
#: 刻意**小于**一条风格偏好（1.0）：一次点赞不该压过用户自己写下的长期偏好。
#: 而且只对**完全相同的组合**（同一组 item id）生效 —— 不把点赞扩散到"其中的每一件"。
_LIKE_HIT: Final = 0.6

#: 这些场合优先考虑连衣裙（结构层面：一件成型的整体比"上装+下装"更贴合）。
_DRESS_FIRST: Final = frozenset(
    {OutfitOccasion.formal, OutfitOccasion.date, OutfitOccasion.party}
)

CATEGORY_LABELS: Final[dict[str, str]] = {
    ItemCategory.top.value: "上装",
    ItemCategory.bottom.value: "下装",
    ItemCategory.outerwear.value: "外套",
    ItemCategory.dress.value: "连衣裙",
    ItemCategory.shoes.value: "鞋",
    ItemCategory.accessory.value: "配饰",
    ItemCategory.other.value: "其他",
}

#: 理由里描述"这套包含什么"时的固定顺序（不按衣柜顺序，读起来才稳定）。
_DISPLAY_ORDER: Final = (
    ItemCategory.top.value,
    ItemCategory.bottom.value,
    ItemCategory.dress.value,
    ItemCategory.outerwear.value,
    ItemCategory.shoes.value,
    ItemCategory.accessory.value,
    ItemCategory.other.value,
)


class PlanStatus(StrEnum):
    ok = "ok"
    #: 一件衣物都没有
    empty_wardrobe = "empty_wardrobe"
    #: 有衣物，但凑不出完整一套（缺上装/下装，也没有连衣裙）
    insufficient_items = "insufficient_items"


@dataclass(frozen=True)
class WardrobeItem:
    """候选里的一件衣物。**只含展示与解释需要的字段**，不含图片二进制。"""

    item_id: int
    name: str
    category: str
    color: str | None
    has_image: bool


@dataclass(frozen=True)
class Candidate:
    """一套候选。`candidate_id` 由服务端分配，**只在本响应内有效**。"""

    candidate_id: int
    items: tuple[WardrobeItem, ...]
    score: float
    reasons: tuple[str, ...]
    matched: tuple[str, ...]


@dataclass(frozen=True)
class Plan:
    status: PlanStatus
    candidates: tuple[Candidate, ...]
    missing_categories: tuple[str, ...]
    message: str | None


# ---------------------------------------------------------------------------
# 内部：打分与排序
# ---------------------------------------------------------------------------


def combination_signature(item_ids: Iterable[int]) -> str:
    """一套组合的稳定指纹：升序 item id 用 `-` 连接。

    去重并排序是刻意的：候选内部顺序（上装在前还是鞋在前）不参与判定，
    只有"这到底是哪几件"有意义。
    """
    return "-".join(str(value) for value in sorted({int(item_id) for item_id in item_ids}))


def _text_of(item: WardrobeItem) -> str:
    return f"{item.name} {item.color or ''}".lower()


def _rank(
    pool: Sequence[WardrobeItem], style: Sequence[str], avoid: Sequence[str],
    weather: OutfitWeather | None,
) -> list[tuple[WardrobeItem, float, tuple[str, ...], tuple[str, ...]]]:
    """按偏好给同类别衣物排序。

    先剔除"命中要避开的"那一批；如果剔除后整类为空（比如所有上装都是荧光色），
    就把它们放回来 —— 但分数是负的，理由里也会写明。宁可给一套带警告的，
    也不返回"你没有可穿的上装"（那是假的）。
    """
    scored: list[tuple[WardrobeItem, float, tuple[str, ...], tuple[str, ...]]] = []
    for item in pool:
        text = _text_of(item)
        matched = tuple(tag for tag in style if tag and tag.lower() in text)
        clashes = tuple(tag for tag in avoid if tag and tag.lower() in text)
        score = len(matched) * _STYLE_HIT + len(clashes) * _AVOID_HIT
        if weather is not None:
            score += weather.garment_score(item.name)
        scored.append((item, score, matched, clashes))

    clean = [row for row in scored if not row[3]]
    ordered = clean or scored
    # 稳定排序：同分时保留仓库给的顺序（最近添加在前），因此结果确定。
    return sorted(ordered, key=lambda row: -row[1])


def _decorate(
    base: Sequence[WardrobeItem],
    index: int,
    *,
    shoes: Sequence[WardrobeItem],
    outerwear: Sequence[WardrobeItem],
    accessory: Sequence[WardrobeItem],
    layer: bool | None,
) -> tuple[WardrobeItem, ...]:
    """给"上装+下装"补上鞋/外套/配饰。

    用下标轮转而不是"总取第一件"：否则 36 套候选里每一套的鞋都一模一样，
    用户点"换一批"看到的只是上装换了。
    """
    picks = list(base)
    if shoes:
        picks.append(shoes[index % len(shoes)])
    if outerwear and (layer is True or (layer is None and index % 2 == 0)):
        picks.append(outerwear[(index // 2) % len(outerwear)])
    if accessory and index % 3 == 0:
        picks.append(accessory[(index // 3) % len(accessory)])
    return tuple(picks)


def _build_skeletons(
    ranked: dict[str, list[tuple[WardrobeItem, float, tuple[str, ...], tuple[str, ...]]]],
    layer: bool | None,
) -> list[tuple[WardrobeItem, ...]]:
    def take(category: str, limit: int) -> list[WardrobeItem]:
        return [row[0] for row in ranked.get(category, [])][:limit]

    tops = take(ItemCategory.top.value, MAX_PER_CATEGORY)
    bottoms = take(ItemCategory.bottom.value, MAX_PER_CATEGORY)
    dresses = take(ItemCategory.dress.value, MAX_PER_CATEGORY)
    shoes = take(ItemCategory.shoes.value, MAX_SHOES)
    outerwear = take(ItemCategory.outerwear.value, MAX_OUTERWEAR)
    accessory = take(ItemCategory.accessory.value, MAX_ACCESSORY)

    skeletons: list[tuple[WardrobeItem, ...]] = []
    index = 0
    for top in tops:
        for bottom in bottoms:
            if len(skeletons) >= MAX_SKELETONS:
                return skeletons
            skeletons.append(
                _decorate(
                    (top, bottom),
                    index,
                    shoes=shoes,
                    outerwear=outerwear,
                    accessory=accessory,
                    layer=layer,
                )
            )
            index += 1

    # 连衣裙是"一件成型"的另一条结构，单独成骨架（不与上装/下装混搭）。
    for dress in dresses:
        if len(skeletons) >= MAX_SKELETONS:
            return skeletons
        skeletons.append(
            _decorate((dress,), index, shoes=shoes, outerwear=outerwear, accessory=accessory, layer=layer)
        )
        index += 1

    return skeletons


def _score_skeleton(
    items: Sequence[WardrobeItem],
    scores: dict[int, float],
    occasion: OutfitOccasion,
) -> float:
    total = sum(scores.get(item.item_id, 0.0) for item in items)
    categories = {item.category for item in items}
    if ItemCategory.shoes.value in categories:
        total += _SHOES_BONUS
    if ItemCategory.outerwear.value in categories:
        total += _OUTERWEAR_BONUS
    if ItemCategory.dress.value in categories and occasion in _DRESS_FIRST:
        total += _DRESS_BONUS
    return total


def _describe(
    items: Sequence[WardrobeItem],
    matched: Sequence[str],
    clashes: Sequence[str],
    *,
    liked: bool = False,
    disliked: bool = False,
) -> tuple[str, ...]:
    """理由只陈述**规则做了什么**，不评价"好看/显瘦/适合你"。"""
    labels = [CATEGORY_LABELS.get(item.category, item.category) for item in items]
    present = set(labels)
    ordered = [
        CATEGORY_LABELS.get(category, category)
        for category in _DISPLAY_ORDER
        if CATEGORY_LABELS.get(category, category) in present
    ]
    reasons: list[str] = ["这套包含：" + "、".join(dict.fromkeys(ordered or labels))]

    # 顺序即优先级：理由最多 3 条，最需要被看到的排在前面。
    # "这套被你否过"必须稳定出现在前两条 —— 否则一旦凑巧还命中了偏好，
    # 它就会被截断，用户看到的是一套没有任何提示的旧组合。
    if disliked:
        reasons.append("这套和你最近标记不喜欢的组合相同，请自行确认")
    if clashes:
        unique = "、".join(dict.fromkeys(clashes))
        reasons.append(f"注意：可能与你要避开的「{unique}」有关，请自行确认")
    if liked:
        # 只陈述"你给过这套正反馈"，不编"因为符合你的品位"
        reasons.append("你之前喜欢过同一套组合")
    if matched:
        unique = "、".join(dict.fromkeys(matched))
        reasons.append(f"命中你的偏好：{unique}")
    if ItemCategory.shoes.value not in {item.category for item in items}:
        reasons.append("衣柜里还没有鞋，这套不含鞋类")

    return tuple(reasons[:MAX_REASONS])


# ---------------------------------------------------------------------------
# 对外：生成候选
# ---------------------------------------------------------------------------


def plan_outfits(
    *,
    items: Sequence[WardrobeItem],
    style_tags: Sequence[str],
    avoid_tags: Sequence[str],
    occasion: OutfitOccasion,
    variant: int = 0,
    max_candidates: int = MAX_CANDIDATES,
    max_items: int = MAX_ITEMS_CONSIDERED,
    disliked_signatures: Sequence[str] = (),
    liked_signatures: Sequence[str] = (),
    weather: OutfitWeather | None = None,
) -> Plan:
    """生成候选。纯函数：不读库、不看时钟、不联网。"""
    if not items:
        return Plan(
            status=PlanStatus.empty_wardrobe,
            candidates=(),
            missing_categories=(),
            message="衣柜还是空的。先在衣柜里添加几件衣物，才能从这里得到搭配建议。",
        )

    groups: dict[str, list[WardrobeItem]] = {}
    for item in items[:max_items]:
        groups.setdefault(item.category, []).append(item)

    ranked = {category: _rank(pool, style_tags, avoid_tags, weather) for category, pool in groups.items()}
    scores = {row[0].item_id: row[1] for rows in ranked.values() for row in rows}
    matches = {row[0].item_id: (row[2], row[3]) for rows in ranked.values() for row in rows}

    has_dress = bool(ranked.get(ItemCategory.dress.value))
    missing_core = [
        category
        for category in (ItemCategory.top.value, ItemCategory.bottom.value)
        if not ranked.get(category)
    ]
    if missing_core and not has_dress:
        labels = "、".join(CATEGORY_LABELS.get(c, c) for c in missing_core)
        return Plan(
            status=PlanStatus.insufficient_items,
            candidates=(),
            missing_categories=tuple(missing_core),
            message=f"还凑不出一套：缺少{labels}。至少需要一件上装和一件下装，或一条连衣裙。",
        )

    skeletons = _build_skeletons(ranked, weather.layer if weather else None)
    if not skeletons:
        return Plan(
            status=PlanStatus.insufficient_items,
            candidates=(),
            missing_categories=tuple(missing_core),
            message="还凑不出一套完整的搭配，先补充几件衣物。",
        )

    liked = frozenset(liked_signatures)
    disliked = frozenset(disliked_signatures)

    # 每套组合只算一次签名：它是"这是不是同一套"的唯一判据。
    scored = [
        (
            skeleton,
            _score_skeleton(skeleton, scores, occasion)
            + (_LIKE_HIT if combination_signature(i.item_id for i in skeleton) in liked else 0.0),
            combination_signature(i.item_id for i in skeleton),
        )
        for skeleton in skeletons
    ]

    # 最近明确不喜欢过的**同一套组合**先让位。注意匹配的是整套，不是其中某件衣物：
    # "不喜欢这套"不等于"讨厌里面的衬衫"。
    preferred = [row for row in scored if row[2] not in disliked]
    # 全都被否过时仍然给结果 —— 返回空比给一套带说明的更糟（与 avoid 同一套取舍）。
    pool = preferred or scored

    # 同分时：件数多的优先（更完整），再按 id 升序 —— 保证顺序确定。
    pool.sort(key=lambda row: (-row[1], -len(row[0]), tuple(i.item_id for i in row[0])))

    ordered = pool
    if variant > 0 and len(pool) > max_candidates:
        offset = (variant * max_candidates) % len(pool)
        ordered = pool[offset:] + pool[:offset]

    picked: list[tuple[tuple[WardrobeItem, ...], float, str]] = []
    seen: set[frozenset[int]] = set()
    for skeleton, score, signature in ordered:
        key = frozenset(item.item_id for item in skeleton)
        if key in seen:
            continue
        seen.add(key)
        picked.append((skeleton, score, signature))
        if len(picked) >= max_candidates:
            break

    candidates: list[Candidate] = []
    for position, (skeleton, score, signature) in enumerate(picked, start=1):
        matched_all: list[str] = []
        clashes_all: list[str] = []
        for item in skeleton:
            matched, clashes = matches.get(item.item_id, ((), ()))
            matched_all.extend(matched)
            clashes_all.extend(clashes)
        candidates.append(
            Candidate(
                candidate_id=position,
                items=skeleton,
                score=round(score, 2),
                reasons=_describe(
                    skeleton,
                    matched_all,
                    clashes_all,
                    liked=signature in liked,
                    disliked=signature in disliked,
                ),
                matched=tuple(dict.fromkeys(matched_all)),
            )
        )

    missing = [
        category
        for category in (ItemCategory.shoes.value,)
        if not ranked.get(category)
    ]

    return Plan(
        status=PlanStatus.ok,
        candidates=tuple(candidates),
        missing_categories=tuple(missing),
        message=None,
    )
