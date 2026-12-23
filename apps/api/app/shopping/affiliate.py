"""真实购物平台适配器共用的映射与构造工具。

平台接口只认"关键词 + 价格区间 + 分页"，而 WearMind 的查询是"类别 + 颜色 + 风格 +
关键词"。两边对不上的地方都在这里翻译，并且**翻译方式必须诚实**：

| 我们的条件 | 平台侧怎么落地 | 为什么这样 |
|---|---|---|
| 类别 | 拼进关键词（"上衣""外套"…） | 三家都没有可靠的"类目 ID ↔ 我们的类别"映射表，编一个 ID 只会搜出别的东西 |
| 颜色 | 拼进关键词 | 同上；平台不返回结构化颜色 |
| 风格 | 拼进关键词 | 平台**没有**风格字段。风格只能作为检索词，**不能**因此给商品打上风格标签 |
| 价格 | 平台原生的价格区间参数 | 这是硬条件，必须由平台侧过滤，而不是拉回来再筛 |
| 平台 | 选对应适配器 | 京东/拼多多各一个；淘宝与天猫共用一个适配器 |

因此适配器返回的 `ProductOffer` 里：

- `style_ids` / `style_labels` **恒为空** —— 我们没有平台给的风格证据，
  打了标签就是伪造；
- `color` **恒为 None** —— 标题里出现"白色"不代表这件就是白色款；
- `category` 在用户选了类别时直接采用该类别；否则从平台类目名/标题推断，
  推断不出来就 `other`（绝不猜一个看起来像的）。
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from urllib.parse import urlsplit

from app.models.enums import ItemCategory
from app.shopping.base import ProductOffer, ShoppingQuery, StyleOption

#: 标题展示上限。平台标题常有 60–100 字，前端卡片放不下，也不该原样塞进响应。
MAX_TITLE_CHARS = 120

#: 拼给平台的关键词上限。淘宝/京东对查询词长度有约束，超长会被截或报错。
MAX_KEYWORD_CHARS = 60

#: 单件商品价格上限（分）。与 schema 层的 `_MAX_PRICE_CENTS` 同量级，防"天文数字"。
MAX_PRICE_CENTS = 100_000_000_000

#: 风格 id →（展示名，平台检索词）。
#: id 与内置演示目录保持一致，这样用户保存过的偏好在切换数据源后仍然有效。
STYLE_KEYWORDS: dict[str, tuple[str, str]] = {
    "minimal": ("简约", "简约"),
    "commute": ("通勤", "通勤"),
    "japanese": ("日系", "日系"),
    "retro": ("复古", "复古"),
    "sporty": ("运动", "运动"),
    "vacation": ("度假", "度假"),
    "street": ("街头", "街头"),
}

STYLE_OPTIONS: tuple[StyleOption, ...] = tuple(
    StyleOption(id=style_id, label=label) for style_id, (label, _) in STYLE_KEYWORDS.items()
)

#: 类别 → 平台检索词。`other` 没有可用词（"其他"搜不出东西），留空。
CATEGORY_KEYWORDS: dict[str, str] = {
    "top": "上衣",
    "bottom": "下装",
    "outerwear": "外套",
    "dress": "连衣裙",
    "shoes": "鞋",
    "accessory": "配饰",
    "other": "",
}

#: 从平台类目名/标题反推我们的类别。顺序敏感：先匹配更具体的词
#（"连衣裙" 必须排在 "裙" 前面，否则所有连衣裙都会被判成下装）。
_CATEGORY_HINTS: tuple[tuple[str, str], ...] = (
    ("连衣裙", "dress"),
    ("半身裙", "bottom"),
    ("裙", "bottom"),
    ("风衣", "outerwear"),
    ("外套", "outerwear"),
    ("夹克", "outerwear"),
    ("羽绒", "outerwear"),
    ("大衣", "outerwear"),
    ("西装", "outerwear"),
    ("卫衣", "top"),
    ("衬衫", "top"),
    ("T恤", "top"),
    ("针织", "top"),
    ("背心", "top"),
    ("上衣", "top"),
    ("裤", "bottom"),
    ("靴", "shoes"),
    ("鞋", "shoes"),
    ("包", "accessory"),
    ("帽", "accessory"),
    ("围巾", "accessory"),
    ("腰带", "accessory"),
    ("饰品", "accessory"),
    ("配饰", "accessory"),
)


def build_keyword(query: ShoppingQuery) -> str:
    """把类别 / 颜色 / 风格 / 用户关键词拼成一句平台检索词。

    顺序固定（颜色 → 类别 → 风格 → 关键词），同一组条件永远得到同一个词 ——
    缓存命中与结果可复现都依赖这一点。
    """
    parts: list[str] = []
    if query.color:
        parts.append(query.color.strip())
    category_word = CATEGORY_KEYWORDS.get(query.category or "", "")
    if category_word:
        parts.append(category_word)
    if query.style:
        entry = STYLE_KEYWORDS.get(query.style)
        if entry is not None:
            parts.append(entry[1])
    if query.keyword:
        parts.append(query.keyword.strip())
    text = " ".join(part for part in parts if part)
    return text[:MAX_KEYWORD_CHARS]


def cents_to_yuan(cents: int) -> str:
    """整数分 → 平台要的"元"字符串（两位小数）。

    用 `Decimal` 而不是 `cents / 100`：浮点会把 `1990` 分算成 `19.899999999999999`，
    传给平台就成了一个看起来像 bug 的价格区间。
    """
    return str((Decimal(cents) / Decimal(100)).quantize(Decimal("0.01")))


def parse_price_cents(value: object) -> int | None:
    """平台返回的价格（"69.9" / 69.9 / 6990）→ 整数分。

    解析不了、不是数字、为负或大得离谱时返回 `None`：调用方据此**丢弃**这条商品，
    而不是猜一个价格 —— 一个错价格比少一条结果有害得多。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    if not text:
        return None
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    if amount < 0:
        return None
    cents = int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP))
    if cents > MAX_PRICE_CENTS:
        return None
    return cents


def normalize_https(url: object) -> str | None:
    """只接受 `https://` 商品链接；`//` 开头的补上协议，其余一律拒绝。

    服务层还会再校验一次（只允许 https）。这里先拦一遍，是为了让"平台给了一个
    我们不认识的链接形状"变成**丢弃一条商品**，而不是让整次搜索 500。
    """
    if not isinstance(url, str):
        return None
    text = url.strip()
    if not text:
        return None
    if text.startswith("//"):
        text = f"https:{text}"
    parts = urlsplit(text)
    if parts.scheme != "https" or not parts.netloc:
        return None
    return text


def infer_category(*, requested: str | None, platform_category: object, title: str) -> str:
    """决定这条商品在我们这边属于哪个类别。"""
    if requested and requested in ItemCategory.values():
        return requested
    texts = [title]
    if isinstance(platform_category, str):
        texts.insert(0, platform_category)
    for text in texts:
        for hint, category in _CATEGORY_HINTS:
            if hint in text:
                return category
    return ItemCategory.other.value


def make_offer(
    *,
    platform_id: str,
    platform_name: str,
    raw_id: object,
    title: object,
    requested_category: str | None,
    platform_category: object,
    price_cents: int | None,
    shop: object,
    url: object,
    image_url: object = None,
) -> ProductOffer | None:
    """把一条平台原始商品变成 `ProductOffer`；任何关键字段缺失就返回 `None`。

    `offer_id` 一律带平台前缀（`taobao:xxx`）：跨平台聚合时同名 ID 不会互相覆盖，
    穿搭同款推荐的跨单品去重也才不会误伤。

    `image_url` 缺失或不是 https 时**不丢弃商品**，只是没有图：图片是加分项，
    不是商品身份的一部分 —— 为一张图扔掉一条真实商品是本末倒置。
    """
    if raw_id is None or (isinstance(raw_id, str) and not raw_id.strip()):
        return None
    if not isinstance(title, str) or not title.strip():
        return None
    if price_cents is None or price_cents < 0:
        return None
    safe_url = normalize_https(url)
    if safe_url is None:
        return None

    clean_title = title.strip()[:MAX_TITLE_CHARS]
    shop_name = shop.strip()[:64] if isinstance(shop, str) else ""
    return ProductOffer(
        offer_id=f"{platform_id}:{str(raw_id).strip()}",
        title=clean_title,
        category=infer_category(
            requested=requested_category,
            platform_category=platform_category,
            title=clean_title,
        ),
        color=None,
        style_ids=(),
        style_labels=(),
        price_cents=price_cents,
        currency="CNY",
        platform=platform_id,
        platform_name=platform_name,
        shop=shop_name,
        url=safe_url,
        image_url=normalize_https(image_url),
    )


__all__ = [
    "CATEGORY_KEYWORDS",
    "MAX_KEYWORD_CHARS",
    "MAX_PRICE_CENTS",
    "MAX_TITLE_CHARS",
    "STYLE_KEYWORDS",
    "STYLE_OPTIONS",
    "build_keyword",
    "cents_to_yuan",
    "infer_category",
    "make_offer",
    "normalize_https",
    "parse_price_cents",
]
