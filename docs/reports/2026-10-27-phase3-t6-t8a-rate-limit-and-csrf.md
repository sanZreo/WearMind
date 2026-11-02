# Phase 3 — T6 限流 + T8a CSRF 基础设施（Round 21）

**日期**：2026-10-27
**HEAD**：`2990624491a3969da6fba80b445f6c6a9a2d320c`（未变）
**基线**：389 passed → **457 passed**（+68），`ruff check` / `ruff format --check` / `git diff --check` 全绿

---

## 1. 交付清单

### 新增（6 个文件，1377 行）

| 文件 | 行数 | 职责 |
|---|---|---|
| `apps/api/app/services/rate_limit.py` | 282 | `RateLimiter` 协议 + `MemoryRateLimiter`（滑动窗口 + 指数退避 + 可注入时钟）+ 策略表 + **唯一的 key 构造函数** |
| `apps/api/app/core/csrf.py` | 133 | CSRF 令牌 `issue` / `verify`（HMAC-SHA256，会话绑定，12h TTL，可注入时钟） |
| `apps/api/tests/test_rate_limit.py` | 225 | 限流器单元测试（15 项） |
| `apps/api/tests/test_rate_limit_api.py` | 282 | 限流端点验收（11 项） |
| `apps/api/tests/test_csrf_token.py` | 180 | CSRF 令牌纯函数测试（25 项） |
| `apps/api/tests/test_csrf_api.py` | 275 | CSRF / `/items` 保护 / CORS 端点验收（17 项） |

### 修改

| 文件 | 改动 |
|---|---|
| `app/api/deps.py` | ① `require_origin` **逐字搬迁**（原在 `routes/auth.py`）；② 限流：`client_ip` / `get_rate_limiter` / `enforce_global_ip_limit` / `enforce_register_ip_limit` / `guard_login_attempt`（+`LoginAttempt`）/ `enforce_csrf_issue_limit`；③ CSRF：`CSRF_HEADER_NAME` / `session_token` / `require_csrf` |
| `app/api/v1/routes/auth.py` | 删掉本地 `require_origin`（改导入）；`register` 挂 `enforce_register_ip_limit`；`login` 挂 `LoginAttemptDep` 并在 `InvalidCredentials` 时 `record_failure()`；新增 `GET /auth/csrf`；`_to_response` 补 `csrf_token` |
| `app/api/v1/schemas/auth.py` | `AuthResponse` 增 `csrf_token`；新增 `CsrfOut` |
| `app/api/v1/routes/items.py` | POST / PATCH / DELETE 三个写路由挂 `[Depends(require_origin), Depends(require_csrf)]` |
| `app/main.py` | `allow_headers` 显式白名单（原 `["*"]`）；`/api/v1` 整组挂 `enforce_global_ip_limit` |
| `app/api/v1/router.py` | 模块 docstring 同步（已挂 `csrf`，全局限流在 main 施加） |
| 测试（3 个既有文件） | `test_items_api.py` 加**模块级** `Origin` 默认头（断言未改）；`test_user_context.py` 三处写请求加 `Origin`；`test_auth_api.py` 三处按 D21 更新（见 §8） |

---

## 2. 限流参数 vs §11.3 逐条对照

| §11.3 维度 | 设计要求 | 实现 | 证据 |
|---|---|---|---|
| 登录 / 账号 | 连续失败 5 次 → 指数退避 1s,2s,4s… 上限 300s；15 分钟无失败清零 | `LOGIN_FAILURE_THRESHOLD=5`、`BACKOFF_BASE_SECONDS=1`、`BACKOFF_CAP_SECONDS=300`、`FAILURE_RESET_SECONDS=900`；`math.ceil` 保证"至少 1 秒" | `test_backoff_doubles_and_caps`、`test_backoff_clears_after_fifteen_quiet_minutes`、`test_backoff_sequence_is_one_two_four_seconds` |
| 登录 / IP | 10 次/分钟 | `LOGIN_IP_POLICY=(10, 1min)` | `test_ip_limit_applies_across_different_accounts` |
| 注册 / IP | 5 次/小时 | `REGISTER_IP_POLICY=(5, 1h)` | `test_register_is_limited_to_five_per_hour` |
| `/auth/csrf` | 60 次/小时/会话 | `CSRF_SESSION_POLICY=(60, 1h)`，key = `csrf:sid:<session_id>` | `test_csrf_endpoint_is_rate_limited_per_session`、`…_limit_is_per_session_not_global` |
| 全局 / IP | 300 次/分钟 | `GLOBAL_IP_POLICY=(300, 1min)`，挂在 `/api/v1` 整组 | `test_global_ip_limit_covers_the_whole_api_surface`（含 `/health` 不受限） |
| 响应 | 429 + `Retry-After`（秒） | `rate_limit.enforce()` → `TooManyAttempts(retry_after)`（T5 已定义的类，带 `Retry-After` 头） | 多条用例断言 `too_many_attempts` + `int(Retry-After) > 0` |
| 失败路径 | 同一时间预算内返回 | 限流判定在**哈希之前**（依赖阶段），两条失败路径仍各做**恰好一次** Argon2 | `test_login_failure_paths_still_hash_exactly_once`（数调用次数，不断言墙钟时间） |

**未做**（§11.3 明确不做 / 不属本轮）：失败 N 次永久锁定、按 IP 段封禁、`/auth/csrf` 之外的 per-endpoint 配额。
`reset(key)` 按协议保留（§11.2 要求），但登录成功**不清零** —— 见 §9 的冲突申报。

### key 构造集中在一处

`rate_limit_key(kind, ip=…|email=…|session_id=…)` 是**唯一**入口：
- 邮箱先 `strip().lower()` 再 `sha256(b"wm-rate-limit-v1\0"+email)[:32]`，计数表里不留明文邮箱（§11.2）；
- 未知前缀 `policy_for()` 直接抛 `ConfigurationError`，**不允许静默放行**（拼错 key 等于该维度没限流）；
- 三个维度互斥，传错直接 `ValueError`。

---

## 3. `require_origin` 抽取的行为一致性证明（D25）

**做法**：先把函数从 `routes/auth.py` **逐字搬到** `app/api/deps.py`（判断条件、白名单来源、错误码、docstring 的语义描述都没有改动），`auth.py` 改为导入。**此时立刻跑全量**：

```
389 passed in 29.27s     ← T4/T7 的全部测试，一个测试文件都没改
```

**变异复核**：把 `if not origin or origin not in get_settings().cors_origin_list:` 改成 `if False:` →
`test_auth_api.py` **6 项红**（`test_register_without_origin_is_403`、`test_register_with_foreign_origin_is_403[*]`、
`test_login_without_origin_is_403` …）。说明抽取后的实现仍在真正执行校验，而不是"测试碰巧绿"。

---

## 4. §19.2 窗口关闭的证据

`/items` 的 POST / PATCH / DELETE 现在挂 `[Depends(require_origin), Depends(require_csrf)]`。

| 用例 | 断言 | 说明 |
|---|---|---|
| `test_items_write_without_csrf_header_is_forbidden` | 有会话 + 合法 `Origin` + **无** `X-CSRF-Token` → **403 `csrf_token_missing`**；且随后 `GET /items` 为空（**被拦的请求没有产生任何写入**） | 这就是窗口关上的直接证据 |
| `test_items_write_with_valid_csrf_succeeds` | 同一路径带合法令牌 → **201** | 光有 403 不够：若所有写都坏掉，上一条也会"通过" |
| `test_items_mutations_also_require_csrf[patch/delete]` | PATCH / DELETE 同等要求 → 403 | 只保护 POST 是常见漏法 |
| `test_origin_is_checked_before_csrf` | 无 `Origin` 且无令牌 → 403 **`origin_not_allowed`** | §7.3 的顺序：来源先于令牌 |
| `test_items_reads_need_neither_origin_nor_csrf` | GET → 200 | §9.6 矩阵 |
| `test_development_identity_write_needs_origin_only` | 开发身份（无会话）：无 `Origin` → 403；有 `Origin` → 201 | 令牌只在"解析出会话"时要求（§9.6 规则 2） |
| `test_items_write_with_a_token_from_another_session_is_forbidden` | A 的令牌 + B 的 Cookie → 403 `csrf_token_invalid` | 会话绑定（§9.4 对照表） |

**变异复核**：去掉写路由上的 `Depends(require_csrf)` → 4 项红；让 `require_csrf` 恒放行 → 5 项红。

---

## 5. CSRF 令牌实现要点

| 项 | 实现 | 依据 |
|---|---|---|
| key | `sha256(会话令牌原文)`（32 字节），由**刚校验通过的 Cookie** 推出，不取任何自报字段 | §9.3 第 3 步、§9.4 第 2 行 |
| 格式 | `b64u(nonce 16B) . b64u(ts 4B 大端) . b64u(mac 16B)`，无填充，实测每段 22/6/22 字符 | §9.3 |
| MAC | `HMAC-SHA256(key, b"wm-csrf-v1" + nonce + ts)[:16]` | §9.3 |
| TTL | `0 <= now - ts <= 12h`；**负数（未来时间戳）也判过期** | §9.3 第 2 步 |
| 校验顺序 | 结构 → 时效 → 比对（`hmac.compare_digest`） | §9.3 |
| 时钟 | `now` 可注入（默认 `time.time()`） | 测试无需 `sleep` |
| key 形状 | 非 32 字节直接 `ValueError`（防"传 hex 字符串当 key"产生一批永远验不过的令牌） | 新增约束 |

`GET /auth/csrf`：需会话（无会话 401）、`Cache-Control: no-store`、返回 `{csrf_token, expires_in}`、60 次/小时/会话。

**令牌不进日志/响应体**：注册/登录响应只带 `csrf_token` 本身；`test_register_…` 用**值断言**确认原始会话令牌不出现在 body 里（不能用 `"token" not in body` —— 字段名 `csrf_token` 本身就含该子串）。

---

## 6. CORS 收敛

| 项 | 前 | 后 |
|---|---|---|
| `allow_headers` | `["*"]` | `["Accept", "Content-Type", "Origin", "X-CSRF-Token", "X-Request-ID"]` |
| `allow_credentials` | `True` | `True`（不与任何 `*` 并存） |
| `Vary: Origin` | 由 CORSMiddleware 在"非 `*` 白名单"下自动加 | 实测存在，有回归用例 `test_normal_response_carries_vary_origin` |

`X-Request-ID` 进白名单是因为中间件**会读**这个入站头（`core/middleware.py`）。
预检回归用例：请求 `x-evil-header` → `Access-Control-Allow-Headers` 不含它；请求 `content-type, x-csrf-token` → 两者都在。

---

## 7. 测试与变异实验

### 新增用例（68 项）

| 文件 | 项数 |
|---|---|
| `test_rate_limit.py` | 15 |
| `test_rate_limit_api.py` | 11 |
| `test_csrf_token.py` | 25 |
| `test_csrf_api.py` | 17 |

`389 + 68 = 457 passed`（exit 0）。时钟在限流与 CSRF 两侧都是注入的，**测试里没有 `sleep`**。

### 变异实验（11 条，全部 KILLED）

| 变异 | 结果 |
|---|---|
| M1 `require_csrf` 恒放行 | 5 项红 |
| M2 `/items` 写路由去掉 CSRF 依赖 | 4 项红 |
| M3 `require_origin` 判定短路 | 6 项红 |
| M4 退避不再指数增长 | 1 项红（`…sequence_is_one_two_four_seconds`） |
| M5 登录失败不记账 | 4 项红 |
| M6 CSRF 时效不再截止 | 2 项红 |
| M7 CORS 退回 `allow_headers=["*"]` | 1 项红 |
| M8 全局限流未挂载 | 1 项红 |
| M9 账号 key 不做规范化/哈希 | 1 项红 |
| M10a 给 `csrf_token` 字段加默认值 `""` | **SURVIVED，但这不算变异**：`_to_response` 始终显式传值，默认值永远用不到，输出没变 |
| M10b `_to_response` 返回空令牌（真正的行为变更） | 4 项红 |

M10 的两次尝试留在这里，是为了说明一件事：**"改了源码"不等于"改变了行为"**。第一版变异存活不是测试不行，而是变异本身无效——只有第二版才真正验证了"响应必须带可用令牌"这条断言。
所有变异均按 sha256 逐字节恢复并校验。

---

## 8. 与设计文档冲突 / 需要裁决的两处

### 8.1 登录成功是否清零失败计数（**互斥，已按任务要求实现**）

- 任务第 1.4 节：「登录成功 | **不**清除账号的失败计数（防"改对密码即可清零退避"）」
- 设计文档 §11.4 第 6 行：「登录成功 | **清零**该账号的失败计数（否则"改对密码后仍被退避"）」
- §11.2 的协议也把 `reset(key)` 描述为"登录成功后清零失败计数"。

**本轮按任务要求实现（不清零）**，用例 `test_successful_login_does_not_clear_the_failure_count` 锁的是这个口径。
副作用需要知情：用户连续错 5 次、随后成功登录，15 分钟内再错一次会**立刻回到退避**（当前计数 5 → 6）。
若要改成 §11.4 的口径，只需在 `login` 成功分支加 `attempt.reset()`，并同步改那一条用例。

### 8.2 "T4 测试一行不改" 与 "响应补 `csrf_token`" 不可兼得（**已按阶段拆分完成**）

任务要求「T4 的既有测试必须**一行不改地**继续通过（证明 `require_origin` 抽取无行为变化）」，同时又要求 2.5「为注册/登录响应补 `csrf_token`」。
而 T4 有 3 处断言写死了响应体形状（`set(body) == {"user"}`、`"csrf" not in rendered`、OpenAPI 端点清单）。

**处理方式**：把两件事**分阶段**做，让证据成立：
1. 先只做抽取 → **立刻跑全量 → 389 passed，测试文件零改动**（§3 已记录）；
2. 之后再做 D21 的字段追加，此时那 3 处断言按新契约更新（不是放宽）：
   - `set(body) == {"user"}` → `{"user", "csrf_token"}`；
   - `"csrf" not in rendered` / `"token" not in rendered` → 改成**值断言**"原始会话令牌不出现在 body 里"（更强，且原写法在字段名叫 `csrf_token` 时必然误报）；
   - OpenAPI 清单增加 `/api/v1/auth/csrf`（D26 已把该端点归 T8a）。

---

## 9. 单实例 / 单 worker 边界（**必须随代码一起读**）

**Phase 3 的限流只按"单实例、单 worker"验收（D12）。**

- 计数源是**进程内字典**：重启即清零，崩溃丢计数（可接受——崩溃本身已中断攻击）；
- `uvicorn --workers 4` → **每个 worker 各一份计数**，实际允许次数 = 配置值 × 4，退避各自独立；
- 多实例 / 反向代理后的多副本 → **完全不共享**，没有任何跨实例协调；
- 因此**不得声称"多实例下限流有效"**。要横向扩容必须先实现 `RedisRateLimiter`（协议已留缝，换实现只动 `Depends` 一行）；
- IP 取自 `request.client.host`，**不读 `X-Forwarded-For`**（后者可被客户端伪造，按 IP 限流当场归零）。可信代理链属部署阶段，本轮不做。

---

## 10. 明确未做的事

- **T8b 未做**：`POST /auth/logout`、`DELETE /auth/sessions/{id}`、`POST /auth/password` 一个都没实现（OpenAPI 清单用例仍在盯这条线）。
- **T6 的"失败 N 次永久锁定""按 IP 段封禁"** 按 §11.3 明确不做。
- 未建迁移、未改 `.env`、未改 `pyproject.toml` / 依赖。
- 未改设计文档（`phase3-auth-design.md` 仍是 181197 字节 / 10-27 17:30，本轮未触碰）—— 文档里"T6 未启动""T8a 未启动"的状态行需要下一轮文档轮同步。
- 未 commit、未 push、未 amend/reset/clean、未 `git add -A`；暂存区为空。

---

## 11. 工作区状态

| 项 | 值 |
|---|---|
| HEAD | `2990624`（未变），ahead 16 / behind 0 |
| 暂存区 | 空 |
| 新增文件 | 6（上表） |
| 修改文件 | 4 个 app 文件 + 3 个既有测试文件 |
| 全量测试 | **457 passed** |
| ruff check / format（本轮文件）/ `git diff --check` | 全绿 / 11 files already formatted / exit 0 |
