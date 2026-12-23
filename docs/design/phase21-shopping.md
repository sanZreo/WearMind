# Phase 21：购物平台好物推荐

## 1. 目标与边界

在已有的"衣柜推荐 / 全服装搭配"之上增加一条**购物平台接入层**：

- 用户可以按**价格区间、风格、购物平台、类别、颜色、关键词**筛选好物；
- 在穿搭顾问的候选搭配里，可以一键为每件衣物找同款 / 同类商品；
- 用户可以把默认价格区间、风格、平台保存为自己的**购物偏好**（一人一行）。

本阶段**不做什么**：

- 不接入任何需要申请密钥的真实平台 Open API，也不伪造"实时价格 / 销量 / 评分"；
- 不做下单、支付、购物车、返利/联盟链接改写、价格监控；
- 不把用户身份、衣柜、穿搭历史发送给购物平台 —— 搜索词只由商品目录或
  "类别 + 颜色 + 风格"这类界面已展示的信息构成。

## 2. 架构

```text
routes/shopping.py          路由：限流、开关、Origin/CSRF、HTTP 形状
        │
services/shopping_service.py 服务：筛选值校验、链接协议校验、同款分组/去重/放宽规则
        │
shopping/base.py            ShoppingProvider 协议 + ProductOffer / ShoppingQuery / ProviderMeta
        │
shopping/catalog.py         内置目录 Provider（JSON 驱动、离线、确定性）
shopping/factory.py         按配置选择 Provider（接入真实平台的唯一改动点）
```

### 为什么先定协议

购物平台是外部依赖：接口、鉴权、字段、限流各不相同。协议把"路由/服务/前端"与
"某个平台怎么调"隔开：

- `ShoppingQuery`：平台无关的查询条件（关键词、类别、颜色、风格、平台、价格区间、排序、分页）；
- `ProductOffer`：平台无关的最小商品字段（`offer_id`、标题、类别、颜色、风格、整数分价格、
  平台、店铺、`https` 跳转地址）；
- `ShoppingProvider`：只要求实现 `meta`（筛选元信息 + 免责声明）与 `search(query)`。

内置 `CatalogShoppingProvider` 读取 `apps/api/app/shopping/data/catalog.json`：
34 条覆盖上装/下装/外套/连衣裙/鞋/配饰的示例商品、7 种风格、3 个平台（淘宝/京东/拼多多）。
它完全离线、结果确定（同条件同顺序），并通过 `data_source="demo_catalog"` 与
`disclaimer` 明确标注**演示数据**：商品名称/价格/店铺不代表平台真实在售商品，
点击按钮是跳转到对应平台的**搜索结果页**（由标题 + `quote` 生成），不是伪造的商品详情链接。

## 3. 数据模型

迁移：`b7d2e4f6a810_phase21_shopping_preferences.py`（`down_revision = f4a9c2e71b63`），
只新建一张表 `shopping_preferences`：

| 列 | 类型 | 约束 |
|---|---|---|
| `user_id` | BIGINT | 主键、`FK users.id ON DELETE CASCADE`（一人一行） |
| `min_price_cents` | INTEGER NULL | `>= 0` |
| `max_price_cents` | INTEGER NULL | `>= 0` |
| `style` | VARCHAR(32) NULL | 非空白、`length <= 32` |
| `platform` | VARCHAR(24) NULL | 非空白、`length <= 24` |
| `created_at` / `updated_at` | TIMESTAMPTZ | `now()` 默认值 |

- 金额一律用**整数分**：展示层换算元，避免浮点比较误差；
- `CHECK (min IS NULL OR max IS NULL OR min <= max)` 兜底价格区间方向；
- `style` / `platform` 存 Provider 元信息里的 **id**（如 `minimal` / `taobao`），
  合法性在写入路径对照**当前** Provider 校验，不写死成数据库 CHECK ——
  接入新风格/平台时不需要迁移；
- 个人数据导出（`GET /me/export`）新增 `shopping_preferences` 字段与 scope
  `shopping_preferences`；账号删除由外键级联清掉这一行。

## 4. API 契约（`/api/v1/shopping`）

除 `GET /meta` 外都需要登录身份（`UserContextDep`）；`POST /search`、`POST /outfit`、
`PUT /preferences` 施加 `Origin` 白名单 + 会话绑定 CSRF 校验；`POST /search` 与
`POST /outfit` 每用户每分钟 30 次（`KeyKind.shopping_user`）。所有响应带
`Cache-Control: no-store`。

| 端点 | 说明 |
|---|---|
| `GET /meta` | 开关、Provider 标识、`data_source`、`disclaimer`、风格/平台/价格预设/排序选项、条数上限。总开关关闭时仍 200，返回 `enabled=false` 和空选项 |
| `POST /search` | `{keyword?, category?, color?, style?, platform?, min_price_cents?, max_price_cents?, sort?, limit?, offset?}` → `{items, total, limit, offset, provider, data_source, disclaimer}` |
| `POST /outfit` | `{items: [{name, category, color?}]（1–10 件）, style?, platform?, min_price_cents?, max_price_cents?, sort?, per_category?（1–6，默认 3）}` → `{groups: [{category, source_item_name, color, offers, note}], ...}` |
| `GET /preferences` | 当前用户的默认购物筛选；从未保存过时各字段与 `updated_at` 均为 `null` |
| `PUT /preferences` | 整体替换：`{min_price_cents, max_price_cents, style, platform}`，`null` = 不限 |

校验要点：

- 请求体 `extra="forbid"`：不能塞 `user_id` 之类字段；
- `min_price_cents > max_price_cents` → 422 `validation_error`；
- `style` / `platform` 不在当前 Provider 元信息内 → 422 `validation_error`，
  `details.reason = unknown_style / unknown_platform`（不静默返回空列表）；
- 总开关 `SHOPPING_ENABLED=false` 时，除 `/meta` 外一律 503 `shopping_disabled`。

## 5. 同款推荐规则（`POST /outfit`）

对每个单品（类别 + 名称 + 颜色）：

1. **硬条件**：类别、购物平台、价格区间 —— 任何情况下都不放宽；
2. 尝试顺序：严格（颜色 + 风格）→ 去颜色 → 去风格 → 两者都去；
3. 找到结果后，在分组 `note` 如实写明放宽了哪一项（例如"已放宽颜色筛选"）；
   全部尝试都为空时 `offers=[]` 且 `note` 提示放宽价格或切换平台；
4. 跨单品按 `offer_id` 去重（同一商品不会在两个分组重复占位）；查询时多取
   `已去重条数` 作为补偿，上限 20；
5. 每条 offer 带 `reason`（如 `匹配：上装 · 白色 · 简约风格`），只描述**实际生效**的条件
   （放开颜色后不会声称匹配了原颜色）。

## 6. 安全与隐私

- 身份只来自 `UserContext`；购物偏好仓储与其它仓储一致，没有接收 `user_id` 的入口；
- 外链只允许 `https://`（服务层校验 `urlparse`），前端固定
  `target="_blank" rel="noopener noreferrer nofollow"`；
- 不调用在线模型、不向外发任何用户内容；接入真实平台后由适配器决定最小必要参数；
- 演示数据与真实平台数据用 `data_source` / `disclaimer` 区分，前端原样展示，不允许
  前端改写"实时价格""真实库存"等措辞。

## 7. 接入真实购物平台的步骤

1. 新建 `apps/api/app/shopping/<platform>.py`，实现 `ShoppingProvider`：
   - `meta` 返回自己的 `provider`/`data_source`/`disclaimer`/风格/平台/价格预设；
   - `search(query)` 把平台结果映射成 `ProductOffer`（金额转整数分、链接必须 https）；
   - 超时、重试、出站白名单、密钥读取留在适配器内（不进入路由/服务）；
2. 在 `app/shopping/factory.py` 中按新配置选择该适配器（可保留内置目录作为离线回退）；
3. 如有新配置项，加到 `core/config.py` 的 `Settings` 与 `.env.example`，只进
   `safe_summary()` 的布尔/枚举摘要，不打印密钥；
4. 前端无需改动：筛选选项来自 `/meta`，商品卡片字段已经与平台无关。

**不写代码的替代路径**：运维可以把 `SHOPPING_CATALOG_PATH` 指向自有 JSON 目录
（格式见 `catalog.py` 的 `_CatalogDocument`），用于接入自有商品表或离线快照；
`data_source`/`disclaimer` 仍必须如实填写，否则前端会按目录里的声明展示。

## 8. 前端

- `lib/api.ts`：补充购物类型与 `fetchShoppingMeta` / `searchShopping` /
  `recommendShoppingOutfit` / `getShoppingPreferences` / `saveShoppingPreferences`；
- `components/shopping/shopping-explorer.tsx`：筛选面板（价格预设 + 自定义区间、
  风格、平台、排序、关键词）、保存偏好、商品网格、按单品分组的同款结果、
  免责声明、加载/错误/空态；请求 250ms 防抖 + `AbortController` 丢弃旧响应；
- `app/shopping/page.tsx` + `components/shopping/shopping-screen.tsx`：独立好物页
  （未登录给登录入口，登录后进入浏览模式）；
- `components/advisor/advisor-screen.tsx`：候选搭配操作区与**全服装搭配（AI 搭配）结果**都
  内置"好物推荐"面板（默认展开，可收起），直接以当前这套搭配的衣物（名称 + 类别）调用同款推荐；
  换一套 / 换候选 / 换一批时面板自动跟随新的单品刷新；卡片左侧用品类衣物图标作装饰占位
  （示例目录没有真实商品图，不伪造图片）；全服装搭配结果另提供"去好物页浏览全部"入口；
- `lib/nav.ts` / `components/site-header.tsx`：导航新增"好物"。

## 9. 测试与验证

- `apps/api/tests/test_shopping.py`：Provider 筛选/关键词 AND/排序/分页/坏目录；
  服务层筛选值校验、外链协议、同款分组去重与放宽规则；API meta/search/outfit/
  preferences 形状、Origin、422、开关、跨用户隔离、单人一行、导出包含购物偏好；
- `apps/api/tests/test_model_registry.py`：新增表注册与列/约束契约；
- 隔离 schema `wm_p21` 上 `alembic upgrade head → downgrade f4a9c2e71b63 → upgrade head`
  通过；全量后端测试、前端 `tsc` / `eslint` / `next build` 在交付前执行。

## 10. 已知边界

- 内置目录是示例数据，**不是**真实平台库存；价格/店铺/在售情况均不代表实际；
- 没有商品详情页、库存校验与价格刷新，跳转的是平台搜索页；
- 未实现按"场合"映射风格（场合到风格的权重属于审美判断，留给用户显式选择）；
- 偏好只存价格/风格/平台三项，未存颜色/类别/排序（可在下一阶段按需要扩展）。
