# T4 开工前设计裁决方案（Q1–Q8）

| 项 | 值 |
|---|---|
| 产出时间 | 2026-10-26 19:00 (GMT+8) |
| 性质 | **只读分析 + 拟修改建议**。未写入任何文件（本文件除外），未改代码/测试/配置/迁移/依赖 |
| 依据 | `docs/design/phase3-auth-design.md`（1450 行，mtime 16:59:01）、`apps/api/app/core/errors.py`、`apps/api/app/services/session_service.py`、`apps/api/app/core/config.py` |
| 当前 HEAD | `2990624`（未变），origin/main `d6d9e98`，ahead 17 |
| 重要声明 | **本次未运行 pytest**。下文的 `272 passed` 是**历史记录**，不是本轮重新验证的结果 |

---

## 证据来源分级（务必区分）

| 标记 | 含义 |
|---|---|
| **【实测】** | 本轮我在只读检查中直接看到的（文件内容、grep 结果、路径存在性） |
| **【文档】** | 设计文档原文，未验证其实现是否已落地 |
| **【建议】** | 我提出的方案，尚未被采纳 |

---

## 一、Q1–Q8 建议裁决表

| # | 议题 | 建议 | 文档现状 | 结论 |
|---|---|---|---|---|
| Q1 | 错误类型 | 用 `AppError` 内联，不依赖 T5 | **已裁决 D22** | **建议采纳** |
| Q2 | CSRF 会话来源 | `GET /auth/csrf` 移至后续阶段 | **已裁决 D21/D26 → 归 T8a** | **建议采纳** |
| Q3 | CSRF 令牌函数 | 归 T8a，T4 不自造 HMAC | **已裁决 D21** | **建议采纳** |
| Q4 | 注册事务 | 新增 `auth_service.py` 拥有事务 | **已裁决 D23** | **建议采纳** |
| Q5 | 用户响应字段 | 只返回 `public_id` + `display_name` | **已裁决（§14）** | **建议采纳** |
| Q6 | Cookie 配置 | 单字段 `cookie_secure` 派生名字 + 生产守卫 | **已裁决 D24** | **建议采纳（但有一处需人工确认）** |
| Q7 | 端点范围 | T4 只做 register + login | **已裁决 D21/D26** | **建议采纳** |
| Q8 | Origin 空窗 | **方案 A**：T4 先做最小 Origin | **已裁决 D25** | **建议采纳（但需补实测）** |

> **关键判断**：模板要求"形成待审批的方案"，但设计文档**已经完成 D21–D27 全部裁决**（§18.8，L1364–1375）。因此本轮的真实工作不是"重新提议"，而是**逐条核对既有裁决是否成立、是否有缺口**。

---

## 二、逐项核实

### Q1 —— 错误类型【实测 + 文档】

**【实测】** `AppError.__init__` 签名（`errors.py:38-52`）：

```python
def __init__(self, message=None, *, details=None, code=None,
             status_code=None, headers=None)
```

**【实测】** 全局处理器 `_app_error_handler`（`errors.py:100-106`）输出结构：

```json
{"error": {"code": ..., "message": ..., "details": ..., "request_id": ...}}
```

**【实测】** `_validation_error_handler`（L116-129）只输出 `loc` / `msg` / `type`，**不含 `input`**。

**结论**：`AppError(message, code="invalid_credentials", status_code=401)` 与 `AppError(..., code="email_taken", status_code=409)` **完全可行且格式与全局处理器兼容**。T4 无需依赖 T5。
**建议采纳。**

> ⚠️ **一个未在文档中强调的风险【实测】**：`_app_error_handler` 第 101 行会执行
> `logger.warning("business error: code=%s message=%s", exc.code, exc.message)`。
> 如果 T4 把用户输入拼进 `message`，就会进日志。**T4 必须保证 `message` 是静态字符串**
> （如"邮箱或密码不正确"），任何动态内容只能放 `details`，且 `details` 也不得含明文邮箱/密码。
> 这一点设计文档 §12.1 有纪律，但**未明确绑定到 `_app_error_handler` 的具体行为**，建议补一句。

### Q2 —— CSRF 会话来源【文档】

**【文档】** §14 L1110：`GET /auth/csrf` 归 **T8a**，理由"需要会话 + 令牌函数，两者都不在 T4"。
**【文档】** §15.1 / §14 L1157：消除 `T4 → T7 → T4` 倒置。

**结论**：已正确移出 T4，且明确"不得复制一套独立的 Cookie/会话解析逻辑"（T7 才做解析）。
需同步修改的清单见第四节。
**建议采纳。**

### Q3 —— CSRF 令牌函数【文档】

**【文档】** §15 T8a 行：`HMAC-SHA256`，key = `token_hash`；§9.3 定义格式。
**【实测】** 当前 `apps/api/app/` 下**没有任何** HMAC / csrf 相关实现（grep 无命中）。

**结论**：T4 不得自造。**建议采纳。**

### Q4 —— 注册事务【文档 + 实测】

**【文档】** D23：`auth_service.py` 为用例级服务，拥有事务；三表同事务；成功才 commit；冲突先 rollback；**按约束名**判 `IntegrityError`。
**【实测】** `session_service.py` 五个函数**均不 commit**（L206-207 docstring 明确"不 commit"）。
**【实测】** 迁移中有 `uq_auth_identities_provider_subject`（T2 已建）。

**结论**：D23 与 D17 不矛盾 —— `session_service` 不管提交，`auth_service` 管。
**建议采纳。**

> ⚠️ **需补充的一条【建议】**：文档说"按约束名判 `IntegrityError`"，但**没有写"回滚后如何验证没有孤儿行"的具体测试**。
> 建议 T4 测试必须包含：构造一个"users 已插入、auth_identities 冲突"的场景，
> 断言 `users` 表**行数未增加**。这是"回滚真的生效"的唯一证据。

### Q5 —— 用户响应字段【文档】

**【文档】** §14 L1093-1094：响应 `{ user: {public_id, display_name} }`。
**【实测】** 未在文档中找到相反规定。

**结论**：**建议采纳。**

> **建议补一条【建议】**：明确写"响应 schema 中**不存在** `email` / `password_hash` / `session_id` / `token` 字段，并以 Pydantic `response_model` 强制"，而非靠"记得别写"。

### Q6 —— Cookie 配置【文档 + 实测】

**【文档】** D24（L1373）/ §9.1（L588-601）：
- 固定值：`HttpOnly=true`、`Path=/`、`SameSite=Lax`、不设 `Domain`、不设 `Expires`
- 派生：`Secure` 与**名字**来自单一字段 `cookie_secure`
- `Max-Age` = `min(7天, absolute_expires_at - now)`
- 生产守卫：`app_env=production` 且 `cookie_secure=False` → 构造期 `ValueError`

**【实测】** 与 T3 一致性核对：

| | T3 常量 | §9.1 Cookie | 一致性 |
|---|---|---|---|
| 空闲 | `IDLE_TIMEOUT_DAYS = 7` | `Max-Age` 7 天 | ✅ |
| 绝对 | `ABSOLUTE_TIMEOUT_DAYS = 30` | `min(7天, absolute - now)` | ✅ 取更小者，正确 |

**【实测】** `config.py` **当前没有** `cookie_secure` 字段（grep 无命中），属 T4 待落地。
**【实测】** `app/core/cookies.py` **不存在**（无 Cookie 工具函数，属 T4 待建）。

**结论**：**建议采纳**，但有两处需人工确认（见第五节）。

### Q7 —— 端点范围【文档】

**【文档】** §14 L1106-1113 阶段归属表：

| 端点 | 阶段 |
|---|---|
| register / login | **T4** |
| me / sessions(GET) | T7 |
| csrf | T8a |
| logout / sessions(DELETE) / password | T8b |

**结论**：**建议采纳**。`GET /auth/sessions` 与 `DELETE` 分属 T7/T8b 的理由（只读 vs 写）成立。

### Q8 —— Origin 安全空窗【建议，需人工决定】

**方案 A**（文档当前选择，D25）：T4 对 register/login 做最小 Origin 校验，T8a 抽取复用。

| 评估 | 内容 |
|---|---|
| 优点 | ① T4 上线即有保护，不存在真空窗；② 白名单与 CORS 同源，不会出现两套配置漂移；③ 代码量极小（一个依赖函数） |
| 缺点 | ① T4 阶段 `items` 写操作**仍无 CSRF/Origin 保护**（T8a 才覆盖）；② "最小实现"若与 T8a 行为不一致，会引入回归 |
| 未覆盖风险 | **T4→T8a 期间 `/items` 写端点无 CSRF 防护**。文档用"当前仅有开发身份、未部署公网"对冲，但**这是记录风险 ≠ 风险已解决** |

**方案 B**：T8 前严格限制本机开发，通过配置/启动条件防误部署。

| 评估 | 内容 |
|---|---|
| 优点 | 无需写"临时"实现 |
| 缺点 | ① 需要额外的"防误部署"机制（比一个依赖函数更复杂）；② 一旦防误部署失效，暴露面更大（连 register/login 都无保护）；③ 与 D25 已裁决冲突 |

**我的推荐：方案 A**，但必须补两项：

1. **T4 阶段的 `/items` 无保护必须作为已知风险显式记入 §19 上线检查清单**，而不是只在 D25 里一句"不允许真空窗"；
2. **T8a 抽取时，建议用同一份测试同时跑 T4 与 T8a 的实现**，证明"行为逐字一致"。

**标记：需要人工决定**（是否接受 `/items` 在 T4→T8a 期间无保护）。

---

## 三、阶段依赖图核对【文档 + 实测】

**【文档】** §15 L1150：`T1→T2→T3→T4`；`T5←T4`、`T6←T4`；`T7←{T3,T4}`；`T8a←{T3,T4,T7}`；`T8b←{T7,T8a}`；`T9←T7`；`T10←全部`。

**逐条核对**：

| 依赖 | 是否成立 | 依据 |
|---|---|---|
| T4 ← T3 | ✅ | T4 需 `issue` / `hash_session_token` / `resolve`，均已存在【实测】 |
| T5 ← T4 | ✅ | T5 抽 T4 已内联的错误类（D22） |
| T6 ← T4 | ✅ | T6 把限流挂到 T4 的两个端点上 |
| T7 ← {T3,T4} | ✅ | T7 需会话解析 + T4 的 Cookie 写入 |
| T8a ← {T3,T4,T7} | ✅ | 需 `require_csrf` 依赖"已解析会话"，归 T7 |
| T8b ← {T7,T8a} | ✅ | 写端点需会话 + CSRF |
| T9 ← T7 | ✅ | 审计需 `identity_source` |

**结论：无循环依赖、无阶段倒置。**

**一个小瑕疵【建议】**：`T5 ← T4` 与 `T6 ← T4` 是并列的，但 `T6`（限流）其实**不依赖 T5**。当前图没有画 `T5 → T6`，是正确的。但文档也未明确"T5 与 T6 可并行"，建议补一句。

---

## 四、D20 复核

**【文档】** §18.7 L1360：D20 **未裁决**，T3 取"`resolve` 纯读"。
**【文档】** §20 L1442：D20 不阻塞 T4（T4 不碰 `renew`、不写 `last_seen_at`/`revoked_at`）。
**【实测】** `session_service.resolve`（L246-298）**确实只有 SELECT，无任何写入**。

**结论**：D20 的阻塞范围**限于 T7**，不应扩大到 T4。**本次未发现需要扩大阻塞的证据。**

---

## 五、尚待用户决定的事项（4 项）

| # | 事项 | 需要决定什么 | 我的建议 |
|---|---|---|---|
| **A1** | Q8 的 `/items` 无保护窗口 | T4→T8a 期间 `/items` 写操作无 CSRF 防护，是否接受？ | 接受，但必须写入 §19 上线清单 |
| **A2** | `cookie_secure` 默认值 | 文档定 `False`（开发态）。这意味着**默认配置下 Cookie 无 `Secure`**。是否需要更强保护（如非 localhost 时强制 `True`）？ | 保持 `False` + 生产守卫，但建议加"若 `app_env != development` 则强制 True"的守卫 |
| **A3** | `GET /auth/sessions` 的 4 个未定项 | 排序/分页、活跃判据、是否标"本机"、是否返回 `revoked_reason`（§14 L1119-1124） | T7 开工前必须定，现在不定不阻塞 T4 |
| **A4** | `IntegrityError` 约束名清单 | 文档说"按约束名判"，但只举了 `uq_auth_identities_provider_subject`。是否还有其他约束需映射到 409？ | 只映射这一个；其他一律 500 并记日志 |

---

## 六、设计文档拟修改清单（**未写入，待批准**）

| # | 章节 | 拟改内容 | 理由 |
|---|---|---|---|
| M1 | §9.6 阶段挂载表 | 增补一行：**T4→T8a 期间 `/items` 写端点无 CSRF/Origin 保护**，为已知风险 | 当前只写"不允许真空窗"，但事实上窗口存在 |
| M2 | §10（错误语义） | 明确：**`_app_error_handler` 的 `logger.warning` 会记录 `exc.message`**，因此 `message` 必须是静态串 | 防用户输入进日志 |
| M3 | §15 T4 行 | 补充测试要求："构造 users 已插入 + auth_identities 冲突，断言 users 行数未增加" | 证明 rollback 真生效 |
| M4 | §14 register/login 行 | 补充："响应 schema 中不存在 email/password_hash/session_id/token 字段，以 `response_model` 强制" | 防"记得别写" |
| M5 | §9.1 生产守卫 | 补充建议：`app_env != development` 且 `cookie_secure=False` → 拒绝启动（当前只 guard `production`） | 防 staging 误用不安全 Cookie |
| M6 | §15 依赖图说明 | 补一句"T5 与 T6 互不依赖，可并行" | 明确并行性 |
| M7 | §19 上线检查清单 | 加入"`/items` CSRF 覆盖（T8a 完成前视为未完成）" | 让风险可追踪 |

---

## 七、明确声明

1. **未修改任何代码、测试、配置、迁移或依赖。** 本文件是唯一新增文件（审核报告）。
2. **未启动 T4 实现**：`routes/auth.py` / `services/auth_service.py` / `schemas/auth.py` 经实测**均不存在**。
3. **未创建 Git commit、未 push。** HEAD 仍为 `2990624`。
4. **未运行 pytest**。文中 `272 passed` 是历史记录（来自上一轮审核），**不是本次重新验证结果**。
5. **未读取或输出任何 `.env` / 密码 / 令牌 / 密钥的真实值。**
6. 所有"建议"均未经用户确认，Agent 未自动接受任何设计决定。
7. 因仓库已被 `git gc` 打包，**无法核对设计文档相对 HEAD 的实际 diff**，标注「未验证」。

**已完成，等待人工审核。**
