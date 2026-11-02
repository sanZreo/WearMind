# Phase 8：穿搭推荐 MVP

> 目标：从**真实衣柜**里组出可解释、可复现、可验证的搭配；模型只做排序与解释，
> 不可用时如实降级为规则结果。状态：已实现（后端 + `/advisor` 前端闭环）。

## 1. 一个端点

```
POST /api/v1/recommendations      （需要登录 + Origin + CSRF）
```

请求（`extra="forbid"`，出现 `user_id` / `item_ids` 直接 422）：

| 字段 | 说明 |
|---|---|
| `worn_on` | 日期，省略 = 服务端今天；范围 2000-01-01 ～ 今天+1 |
| `occasion` | 复用 `OutfitOccasion`（work / casual / date / party / sport / travel / formal / other） |
| `note` | ≤200 字，可选。**作为数据**传给模型，不作为指令 |
| `variant` | 0–20，「换一批」的轮换位；同输入 + 同 variant 结果完全一致 |
| `use_model` | 默认 `false`。`true` 才允许把本次候选发给在线模型 |

响应要点：

| 字段 | 含义 |
|---|---|
| `status` | `ok` / `empty_wardrobe` / `insufficient_items` |
| `source` | `rules` / `model` —— **这一份结果实际由谁产生** |
| `fallback_reason` | 请求了模型增强却降级时的原因码，纯规则模式为 `null` |
| `model` | `{provider, model, fake, latency_ms}`；规则模式为 `null` |
| `weather` | `{available:false, note:"本阶段没有接入天气服务…"}` |
| `candidates[]` | `candidate_id`（**只在本响应内有效**）、`items[]`、`reasons[]`、`reason_source`、`matched_preferences` |
| `missing_categories` | 缺的类别（例如没有鞋） |
| `message` | 空衣柜 / 衣物不足时的说明 |

生成推荐**不写任何表**；保存走 Phase 6 的 `POST /outfits`，由用户点「保存为穿搭记录」触发。

## 2. 规则层（`app/services/recommendation_rules.py`）

纯函数：不查库、不看时钟、不用随机数。

1. 取当前用户最近 60 件（`RECOMMENDATION_MAX_ITEMS`，SQL 侧 `LIMIT` + `LEFT JOIN item_images` 一次拿完）。
2. 每个类别截断（上装/下装/连衣裙 6、鞋 4、外套 3、配饰 3），生成骨架：
   - `上装 × 下装`（笛卡尔，**截断到 48 套**）；
   - `连衣裙`（一件成型，不与上装/下装混搭）；
   - 按序号轮转补鞋 / 外套 / 配饰 —— 否则"换一批"只会看到上装变了。
3. 打分：偏好标签命中 `+1.0`、命中"要避开的" `-2.5`、有鞋 `+0.5`、有外套 `+0.2`、
   正式/约会/聚会时的连衣裙 `+0.4`；同分按件数多者优先、再按 id 升序。
4. 取前 3 套作为候选，`candidate_id` 从 1 开始。

**偏好匹配只有一种能力：名称与颜色的子串匹配。** 命中就写"命中你的偏好：简约"，
没命中就不写 —— 不生成"风格契合度 87%"这类数字。

明确不做：

- 不推断性别、体型、年龄、肤色（用户没提供，就不装作知道）；
- 不编天气、不写"今天适合穿薄外套"；
- 衣橱里没有的衣物绝不会出现（候选只由输入衣柜组合）。

**禁忌不是一票否决**：如果某一类衣物全部命中"要避开的"，仍然给出一套，但理由里
必须写「注意：可能与你要避开的「荧光」有关，请自行确认」。返回空比返回带警告的更糟。

## 3. 模型层（只增强，不决策）

模型拿到的是"候选编号 + 名称/类别/颜色 + 场合/日期/备注 + 显式偏好"，**看不到**
`item_id`、用户 id、邮箱、图片、历史。

要求返回：

```json
{"entries": [{"candidate_id": 1, "reason": "…"}]}
```

校验（`_merge_model_output`）：

| 情况 | 处理 |
|---|---|
| 编号不在本次候选里（幻觉 / 越权） | **整体拒绝** → 规则结果 + `invalid_output` |
| 编号重复 | 整体拒绝 |
| 理由为空 / 超过 240 字 | 整体拒绝 |
| 多出未声明字段 / 非 JSON / 不符合 Schema | 整体拒绝 |
| 候选里出现不属于当前衣柜的衣物 | 整体拒绝（`_assert_items_are_owned`，按构造恒真，留作改动时的绊线） |
| 模型只提了部分候选 | 采纳其顺序，未提到的接在后面、理由仍标 `rules` |

**不做"部分采纳"**：界面只能标一个来源，混着来就没法诚实标注。要么整份是模型的，
要么整份是规则的。

降级原因（对用户可见）：

| 原因码 | 触发 |
|---|---|
| `privacy_local_only` | `PRIVACY_MODE=local_only`（先于"有没有配置"判断） |
| `not_configured` | 在线模型三项配置不齐 / ollama 未实现 |
| `fake_provider` | 适配器自报 `fake=True` —— **不调用**，不允许把假数据当模型结果 |
| `timeout` / `rate_limited` / `unavailable` / `auth_failed` / `budget_exceeded` | Phase 7 的错误类别 |
| `invalid_output` | 上面的校验拒绝 |
| `unexpected_error` | 增强层的任何意外（规则结果照常返回） |

模型输出是**不可信内容**：清洗控制字符后只作为字符串进 JSON 响应，由 React 按纯文本
渲染。不 `eval`、不解析成指令、不触发文件/数据库/工具操作。

## 4. 隐私

- **默认离线**：`use_model` 默认 `false`，为 `false` 时一次模型调用都不发生
  （`test_default_is_offline_rules_mode` 用"provider 一次都没被调用"钉住）。
- **显式选择**：界面上的勾选框旁边直接写明会发送哪些字段、不会发送什么。
- **最小字段**：只有本次候选的名称/类别/颜色、偏好标签、场合、日期、备注。
  图片、历史、账号信息一律不发（`test_prompt_contains_only_the_minimum_fields`）。
- **不落库**：不保存提示词、不保存模型输出全文、不写偏好、不写历史。
  日志只有 `status / candidates / source / fallback_reason / item_count / latency_ms`。

## 5. 配置

| 变量 | 默认 | 说明 |
|---|---|---|
| `RECOMMENDATION_MAX_ITEMS` | 60 | 参与计算的衣物上限（SQL 与规则层同一来源） |
| `RECOMMENDATION_ENHANCE_TIMEOUT_S` | 8.0 | 在线增强这一次调用的总预算；实际生效值取 `min(它, LLM_TOTAL_TIMEOUT_S)` |
| `PRIVACY_MODE` | `hybrid` | `local_only` 时在线增强直接拒绝 |

限流：`POST /recommendations` 每用户每分钟 20 次（`RECOMMEND_USER_POLICY`），
超限 429 + `Retry-After`。

## 6. 测试

- `tests/test_recommendation_rules.py`（18）：空衣柜、缺类别、只有连衣裙、候选完整性、
  编号连续、理由不评价人、同输入同输出、`variant` 轮换、偏好命中/未命中、禁忌排除与
  "全部命中时给警告"、正式场合优先连衣裙、缺鞋的提示、60×60 规模截断。
- `tests/test_recommendation_service.py`（21）：桩仓储 + 脚本化适配器，覆盖 Fake 拒用、
  未配置、隐私阻断、超时/401 降级、意外异常不外泄、幻觉/重复/空理由/多余字段/非 JSON
  整体拒绝、模型排序与理由替换、未提及候选保留规则理由、不可信文本清洗、提示词字段
  与规模上限。
- `tests/test_recommendations_api.py`（22）：空状态、缺类别、只用自己的衣物、他人衣柜
  零泄漏、`has_image` 反映真实图片行、模型成功标记来源、未配置/幻觉降级、默认不联网、
  生成不写历史、显式保存进 `/outfits`、`item_ids`/`user_id` 被 422、缺 Origin 403、
  7 组非法入参 422、第 21 次请求 429、无身份 401。
- `test_health.py` 的端点守卫改为"没有 agent / 通用模型代理端点，但有 `/recommendations`"。

全量：`767 passed, 1 skipped`。

## 7. 没做的事（明确不在本轮）

- 天气接入（`weather.available` 恒为 false）；
- 视觉理解（图片不进候选计算）；
- 反馈学习、推荐接受率、推断偏好（`model_inferred` 仍无生产者）；
- 通用模型代理端点；
- 推荐结果持久化 / 缓存 / 游标分页。

## 8. 剩余风险

1. **偏好匹配是子串匹配**：用户写"简约"而衣物叫"基础款"时不算命中。命中率取决于
   用户怎么命名衣物，这会让"命中偏好"的说服力有限。
2. **规则只调结构不调审美**：场合仅影响"连衣裙优先级"，没有"什么场合穿什么风格"的
   领域知识；打分权重是人工设定的常量，没有数据支撑。人工抽查样例衣柜时就能看到：
   `formal` 且衣柜里没有连衣裙时，第一套是「白衬衫 + 直筒牛仔裤 + 小白鞋 + 西装外套」
   —— 结构完整，但牛仔裤和小白鞋对正式场合并不合适。要修这个问题需要"衣物风格"这一
   维度（标签或视觉），本阶段没有，**也不打算用名称关键词去猜**。
3. **`variant` 是轮换不是重新生成**：候选池只有 48 套，轮换超过池子大小会开始重复。
4. **模型增强只有一条路径**（结构化排序 + 理由），没有"生成新组合"的能力 —— 这是
   刻意的，避免模型绕过"只能引用真实衣物"的限制。
5. **单次请求仍有 60 件的计算上限**：超出部分完全不参与推荐。Phase 9 起响应里
   带 `wardrobe.total / considered / truncated` 与一句说明，界面会写
   "这次只用了 N 件，另外 M 件没有参与"—— **能看见了，但依然没有参与**。
6. **`local_only` 只用于阻断在线增强**，并没有让"规则推荐"变成本地模型 —— 规则本来就
   是本地计算，所以这是准确的，但界面上"隐私模式"的语义仍需要产品侧统一。
7. **异常链日志脱敏仍未实施**（Phase 3 遗留），保持为上线前风险。
