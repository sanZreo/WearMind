# Phase 23–24：衣物属性补全、首页今日推荐、购物收藏与比价

本轮按 2026-12-17 的产品测评建议，落地三项功能更新：

1. 衣物属性补全（后端 + 前端）
2. 首页「今日推荐」卡片
3. 购物好物收藏与同类比价

## 1. 衣物属性补全（Phase 23）

### 数据模型

`items` 表新增 6 个**可空**列（纯增量迁移 `a9c3f5e8b204`，旧数据全部为 NULL）：

| 列 | 类型 / 取值 | 说明 |
|---|---|---|
| `season` | `spring` / `summer` / `autumn` / `winter` | 适穿季节；没有 `all` 值 —— 未填写（NULL）与"四季可穿"是两件事 |
| `thickness` | `thin` / `medium` / `thick` | 厚薄 |
| `material` | VARCHAR(32) | 材质（自由文本，如"棉"） |
| `occasion` | 同 `OutfitOccasion` 枚举 | 适用场合 |
| `brand` | VARCHAR(40) | 品牌 |
| `size` | VARCHAR(16) | 尺码（如 `M` / `38`） |

每个枚举列与文本列都有 CHECK 约束兜底（`ck_items_*_valid`）；文本列拒绝空白串与超长。
`None` 表示未填写，不编默认值。

### API 与前端

- `ItemCreate` / `ItemUpdate` / `ItemRead` 增加上述字段：创建可省略；PATCH 不传=不改，
  传 `null` 或空串=清空。
- 个人数据导出（`GET /me/export` 的文件内容）的 `items[]` 同步增加这 6 个字段。
- 衣柜编辑表单增加季节/厚薄/场合下拉与材质/品牌/尺码输入框；详情面板展示为
  "季节 / 厚薄"、"材质"、"场合"、"品牌 / 尺码"四行；搜索框可按品牌/材质/季节匹配。

### 已知限制

- 识别草稿流程（`POST /drafts/*`）仍只产出名称/类别/颜色，新属性需在保存后编辑补填。
- 推荐规则尚未消费这些属性（仍是类别 + 颜色 + 天气/场合）；接入前需要单独评测，
  避免改变既有排序行为与测试基线。

## 2. 首页「今日推荐」卡片

`apps/web/components/home/today-outfit.tsx`：已登录用户在首页右栏看到今日推荐。

- 调用 `POST /api/v1/recommendations`（`occasion=casual`、`use_model=false`、`variant` 0–20）。
  **只用规则版**：首页自动发起的请求不会把衣物信息发给在线模型。
- 仅当当前天气是"今天的且足够新鲜"（与顾问页同一口径：90 分钟内）时随请求发送；
  否则不发送，由服务端按无天气处理。
- 展示首选候选的衣物列表（名称 + 类别 + 颜色）、至多两条理由、天气行、"换一套"与"去调整"。
- 空态/错误/加载态都有对应文案：未登录不渲染（由右侧"你的工作室"给出登录入口）；
  空衣柜提示去录入；接口失败可重试。
- 与推荐接口一致的边界：不推断用户未提供的信息；`wardrobe` 截断说明仍以顾问页为准。

## 3. 购物收藏与同类比价（Phase 24）

### 表与迁移

新表 `shopping_favorites`（迁移 `b2e5f7a9c413`，纯增量）：

- 联合主键 `(user_id, offer_id)`：同一用户同一商品只保留一条，重复收藏 = 更新快照；
- 字段：`title`、`category`、`color`、`price_cents`、`currency`、`platform`、`platform_name`、
  `shop`、`url`、`created_at`；
- CHECK：`category` 枚举、`price_cents >= 0`、`url LIKE 'https://%'`、标题与平台非空白；
- `user_id` 外键 `ON DELETE CASCADE`，删号随数据一并清除；
- 索引 `(user_id, created_at)` 支撑"我的收藏"倒序列表。

**为什么存快照**：收藏夹应在平台商品下架/改价后仍可读；比价提示再对照当前目录另算，
不改写快照。

### API

| 方法 | 路径 | 语义 |
|---|---|---|
| GET | `/shopping/favorites` | 当前用户全部收藏（最近在前），每条附 `price_alert` |
| POST | `/shopping/favorites` | 幂等保存/更新快照；每人最多 100 件，超出 409 `favorites_limit_reached` |
| DELETE | `/shopping/favorites/{offer_id}` | 幂等 204；删他人/不存在的 offer 不泄露存在性 |

- 写操作要求 Origin + CSRF；所有收藏端点受 `SHOPPING_ENABLED` 开关与 `extra="forbid"` 约束；
- 快照由客户端从搜索结果带过来，服务端逐字段校验（长度、枚举、整数分上限受 `INTEGER`
  约束 2,147,483,647 分、链接必须 `https://` 且有主机名）；**不接受**任意额外字段；
- `price_alert` = 相同类别 +（收藏时有颜色时）相同颜色、价格严格更低的同类商品；
  返回 `cheaper_count`、`best_price_cents`、`best_platform_name`；同组条件在一次请求内缓存，
  避免重复查询 Provider；价格无更低价（或收藏价为 0）时为 `null`。它是**同类比价**，
  不是同一商品的实时报价，界面文案也按"同类更低价"表述；
- 个人数据导出包含 `shopping_favorites`（`INCLUDED_SCOPES` 已更新）。

### 前端

`ShoppingExplorer`（`/shopping` 页与顾问页内嵌面板共用）：

- 商品卡片增加「☆ 收藏 / ★ 已收藏」按钮（`aria-pressed`）；仅登录用户可见；
  游客（如未登录的全服装搭配）不显示收藏入口、不发收藏请求；
- 新增"我的收藏（N）"折叠面板：列表展示快照标题、平台、店铺、收藏价、外链与"移除"；
  有同类更低价时以绿色一行提示"同类更低价：¥X（平台），共 N 件"；
- 收藏写操作后重新拉取列表，确保 `price_alert` 与最新快照来自服务端；出错时显示在面板内。

## 4. 验证

- `wm_p23` 隔离 schema：迁移 `upgrade → downgrade → upgrade` 通过（head `b2e5f7a9c413`）；
- 后端全量：**1254 passed / 1 skipped**（Windows 权限位跳过项），ruff 通过；
- 新增用例：`test_items_api.py` 属性回环/清空/非法值 422，`test_shopping_favorites.py` 12 条
  （增删查、幂等更新、非法链接/字段、上限 409、无更低价、跨用户隔离、目录存在性）；
- 前端：`tsc --noEmit`、`eslint .`、`next build` 全部通过。

## 5. 未做 / 后续

- 推荐规则使用季节/厚薄/场合属性、穿搭利用率统计口径扩展；
- 购物联盟真实凭据联调（收藏与比价目前基于内置示例目录）；
- 收藏组/分类、降价提醒（需定时任务与通知渠道）。
