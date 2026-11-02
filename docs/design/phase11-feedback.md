# Phase 11 · 显式反馈与可撤销偏好

用户能给一套推荐打分、改主意、撤销、回看；规则会**有限且可解释地**用上这些反馈。
不建画像、不推断口味、不把"点了一次喜欢"当成长期偏好。

## 1. 为什么需要一张"凭据"表

Phase 10 的执行追踪**不落库**，`execution.id` 只是日志关联串。如果反馈只信客户端提交的
`候选编号` 或 `衣物 ID`，任何人编一套组合就能给真实推荐"下绊子"。

因此每次成功生成推荐时，服务端落一条 `recommendation_receipts`：

| 列 | 含义 |
|---|---|
| `id` | 32 位十六进制随机串（主键）。不是自增 id —— 可枚举的键不该用来当凭据 |
| `user_id` | 归属。所有查询都带它 |
| `worn_on` / `occasion` / `variant` | 这次推荐针对什么 |
| `source` | `rules` / `model`：结果由谁产生 |
| `rules_version` | 打分当时的规则版本（`rules-2`） |
| `candidates` | JSONB：`[{candidate_id, signature, items:[{item_id,name,category,color}]}]`，≤3 套 |
| `expires_at` | 有效期（默认 72 小时） |

提交反馈时服务端在**自己的**这一行里查 `(receipt_id, candidate_id)`：查不到就是 404
（与"不是你的"同形）。客户端提交的 `signature`、`item_id`、`user_id` 一律不接受
（请求体 `extra="forbid"`）。

**不存**：提示词、模型输出正文、图片、执行步骤。

## 2. 反馈本身

`recommendation_feedback`，`UNIQUE(user_id, receipt_id, candidate_id)`：

- `verdict`：`like` / `dislike`，只有两种；
- `reason`：可选枚举（`fit` / `not_my_style` / `color_mismatch` / `wrong_occasion` /
  `uncomfortable` / `other`）—— 自由文本既没法聚合，也容易变成对用户的侧写；
- `signature`：组合指纹（升序 item id 用 `-` 连接），规则层据此识别"同一套"；
- `candidate_snapshot`：打分那一刻的衣物快照（≤10 件，只有 id/名称/类别/颜色）；
- `rules_version` / `source`：**取自凭据**，不是当前常量 —— 这条反馈要能解释
  "在当时的规则下这套是怎么被选出来的"。

**覆盖而非叠加**：再次提交走 `INSERT ... ON CONFLICT DO UPDATE`。并发提交由数据库
收口，不存在"先查后写"的两败俱伤（见 `tests/test_feedback_concurrency.py`）。

## 3. 保留与失效规则

| 事件 | 结果 |
|---|---|
| 撤销（`DELETE`） | 立刻删除该条反馈；**不要求凭据仍有效**（撤回自己的数据永远做得到） |
| 凭据过期且**没有**反馈 | 下次生成推荐时清理 |
| 凭据过期但**有**反馈 | 保留到 `FEEDBACK_RETENTION_DAYS`（默认 90 天），之后连反馈一起清 |
| 删账号 | 两张表 `ON DELETE CASCADE` |

保留期与有效期在配置里互相约束：`TTL ≤ RETENTION_DAYS × 24`，否则凭据会在还没过期时
被保留期清掉，反馈窗口名存实亡。

## 4. 反馈如何影响推荐（有限、可解释）

`plan_outfits(disliked_signatures=…, liked_signatures=…)`：

- **不喜欢**：签名**完全相同**的组合先让位（有替代就用替代）；若无替代，仍给一套，
  但理由里必须写"这套和你最近标记不喜欢的组合相同，请自行确认"。
- **喜欢**：同一套组合 +0.6 分，理由写"你之前喜欢过同一套组合"。
  0.6 **小于**一条风格偏好（1.0）：一次点赞不该压过用户自己写下的长期偏好。
- **只匹配整套**：绝不把"不喜欢这套"拆成"不喜欢其中每件衣物"——那套里的单件仍然会
  出现在别的组合里（有测试盯住）。
- **窗口与条数**：只读最近 14 天、最多 40 条（`FEEDBACK_WINDOW_DAYS` /
  `MAX_FEEDBACK_SIGNALS`）。同一套组合只有一条反馈，所以权重不会随请求次数无限增长。
- **无反馈 / 全部撤销**：行为与 Phase 8 完全一致。

人工可复现样例（`tests/test_recommendation_rules.py` 的 `SAMPLE_WARDROBE`）：

```
baseline            候选1 = 白衬衫 + 直筒牛仔裤 + 小白鞋
dislike(候选1签名)  → 候选1 变成 灰针织衫 + 黑西裤 + 乐福鞋（原来那套里的衣物仍在别的组合里）
like(原候选3签名)   → 原候选3 排到第一位，理由里带"你之前喜欢过同一套组合"
```

## 5. 接口

| 方法 | 路径 | 语义 |
|---|---|---|
| `PUT` | `/api/v1/feedback/{recommendation_id}/{candidate_id}` | 建或覆盖，200 |
| `DELETE` | `/api/v1/feedback/{recommendation_id}/{candidate_id}` | 撤销，204 幂等 |
| `GET` | `/api/v1/feedback?limit&offset&recommendation_id` | 我的反馈，倒序 |

写操作复用 `Origin` + `CSRF`（没新造一套）。错误只有一种形状：目标不可验证 → 404
`feedback_target_not_found`（不存在 / 不是你的 / 已过期 / 没有这套候选，四种情况**同形**，
否则就成了探测接口）。

推荐的响应新增 `recommendation_id`：为 `null` 表示这次不能反馈（没有候选，或凭据没写成功）。

## 6. 反馈 ≠ 偏好

点"喜欢"不改 `preference_tags` 一行。要变成长期偏好，走 `/advisor` 里另一个**独立动作**
（"把某个词加入我的偏好 / 避免事项"）：前端读现有显式偏好 → 合并 → `PUT /preferences`。
服务端的替换语句本来就只动 `source='user_explicit'`，因此不会覆盖将来的推断条目。

本轮**没有**任何代码产出 `model_inferred`，也没有隐式画像。

## 7. 测试

| 文件 | 覆盖 |
|---|---|
| `tests/test_feedback_api.py`（36） | 正常打分/快照/枚举原因、覆盖不叠加、伪造与跨用户与过期凭据、撤销幂等、列表与过滤、非法载荷、Origin/401、偏好不被改、保存穿搭不受影响、凭据内容与生命周期（TTL/清理/保留期） |
| `tests/test_feedback_concurrency.py`（1） | 四线程并发覆盖 → 不报错且只有一行 |
| `tests/test_recommendation_rules.py`（+9） | 无反馈不变、拒绝让位、无替代仍给且带说明、喜欢加分与理由、签名精确匹配、理由优先级 |
| `tests/test_recommendations_api.py`（+0） | 推荐响应带 `recommendation_id`（由既有用例覆盖） |

## 8. 已知限制

1. **规则不判断审美**：反馈只能调整"同一套组合"的取舍，学不到"这个人喜欢什么风格"。
2. **凭据有有效期**：72 小时后不能再打分（但已打的反馈保留 90 天）。
3. **`candidates` 是 JSONB**：形状固定、有 CHECK 与写入侧截断，但不做逐字段检索。
4. **清理是"下次生成时"做的**，没有后台任务；单次最多清 20 条。
5. **并发口径是"同一行"**：不同目标之间的并发不在本阶段范围内。
