# Phase 3 / T7：身份接入与两个只读端点（Round 19）

- 日期：2026-10-26
- 依据：§15 的 T7 行、§15.1（A 方案 / P-1）、§7.2、§9.1、§10、§14
- 裁决：D20 = **①（保持纯读）**；B-1~B-5 按建议；C-1/C-2 按方案 a；`renew_last_seen` 本轮补条件

## 0. 三条你要求明确列出的状态

| 项 | 状态 |
|---|---|
| **T6 限流** | **仍未实现**。`app/services/` 下无 rate_limit 模块，`TooManyAttempts` 只有类定义。T6 仍是未启动任务 |
| **D20** | **已按 ①（保持纯读）落地**：`resolve` 与 `resolve_user_context` 全路径零写入；续期是唯一写入点；审计缺口用查询补（`absolute_expires_at < now() AND revoked_at IS NULL`） |
| **`renew_last_seen`** | **已补两个条件**：`revoked_at IS NULL`、`absolute_expires_at > now()`，与 §7.2 的写入语句逐字一致；两条新测试锁死 |

## 1. 基线

| 项 | 实测 |
|---|---|
| HEAD | `2990624491a3969da6fba80b445f6c6a9a2d320c`（未变） |
| 暂存区 | 空 |
| 测试 | **379 passed**（354 + 25），exit 0，约 33s |
| `ruff check` | `All checks passed!`，exit 0 |
| `git diff --check` | exit 0 |

## 2. 改动清单

### 2.1 基础修补

| 文件 | 改动 |
|---|---|
| `services/session_renewal.py` | `_RENEW_STATEMENT` 补 `revoked_at IS NULL` 与 `absolute_expires_at > now()`，并在注释里说明 T3 版本的后果（已撤销会话仍会被续期） |
| `core/security.py` | 首行改「（T1 / T5 扩充）」；`_hash_gate_semaphore()` 增加 `limit < 1` 守卫，抛 `ConfigurationError` |
| `tests/test_session_renewal.py` | +2：已撤销 / 已过绝对期 → `rowcount == 0` 且 `last_seen_at` 不变 |
| `tests/test_hash_concurrency.py` | +1：用 `Settings.model_construct(auth_hash_concurrency=0)` 绕过配置校验，断言闸门自己拒绝 |

### 2.2 T7 主体

| 文件 | 改动 |
|---|---|
| `core/user_context.py` | 增 `session_id: int | None`；`__post_init__` 增加"来源与会话必须一致"的一致性校验（`authenticated` 必须有 `session_id`，`development_identity` 不得有） |
| `services/identity.py` | `resolve_user_context(request, session)`；Cookie 名由 `cookie_secure` 派生且**只认当前环境那一个**；先会话、后开发身份；**有 Cookie 但无效一律 401，不回落** |
| `api/deps.py` | `get_user_context(request, session, response)`：解析 → 续期（命中才重发 Cookie）→ 401 时挂清除头 |
| `api/cookies.py` | 抽出 `max_age_for(absolute_expires_at, now=)`；新增 `refresh_session_cookie()`（续期重发同一令牌）与 `clear_session_cookie_headers()`（401 清除） |
| `services/session_service.py` | `_active_session_predicates()`（与 `resolve` 共享的三条件）；`renew()` 委托 `renew_last_seen`；`list_active_sessions()` + `ActiveSession` |
| `services/auth_service.py` | `get_profile()` + `UserProfile`（邮箱取 `provider='password'` 的 subject） |
| `api/v1/schemas/auth.py` | `MeOut`、`SessionOut`（含 `current`，**无** `revoked_reason`） |
| `api/v1/routes/auth.py` | `GET /auth/me`、`GET /auth/sessions`，两者均 `Cache-Control: no-store` |

### 2.3 为什么续期放在依赖层

§7.2 要求"每个通过身份解析的请求都尝试续期（含 GET）"，而路由不知道自己是否带着会话。
放在 `get_user_context`，所有使用 `UserContextDep` 的端点自动获得该行为，不依赖每个路由记得调用。
`Response` 注入让"判定在服务层、写响应在 HTTP 层"这条分工成立。

续期命中后**再解析一次**取 `absolute_expires_at` 算 `Max-Age`：这是一次低频（每会话每 5 分钟）的索引查询，
换来的是不必把会话元数据塞进 `UserContext`。

## 3. 测试（+25）

| 文件 | 项数 | 覆盖 |
|---|---|---|
| `tests/test_auth_identity.py` | 9 | 会话优先于开发身份；无效 Cookie **不回落**；空 Cookie 也算"带 Cookie"；只认当前环境的 Cookie 名；401 清 Cookie；无 Cookie 的 401 不发清除头；陈旧会话续期并重发同一令牌（`Max-Age=604800`）；新鲜会话不重发；已撤销会话不重发 |
| `tests/test_auth_sessions.py` | 13 | `/me` 三字段 + 完整邮箱 + 开发身份 `email=null` + `no-store`；`/sessions` 的 `current`、无 `revoked_reason`、排序、排除已撤销/绝对过期/空闲过期、只含本人、`no-store`、未认证 401、无写动词 |
| `tests/test_session_renewal.py` | +2 | 撤销 / 绝对过期不续命 |
| `tests/test_hash_concurrency.py` | +1 | 闸门自拒 0 容量 |

两条既有测试按新契约更新（不是放宽断言）：
- `test_openapi_exposes_only_the_endpoints_of_landed_stages`：端点清单加入 `/auth/me`、`/auth/sessions`（仍显式排除 csrf/logout/DELETE/password）
- `test_development_user_is_created_once`：适配 `resolve_user_context` 的新签名，传一个无 Cookie 的 `Request`

## 4. 变异实验（9/9 KILLED）

| 变异 | 结果 | 被杀的用例 |
|---|---|---|
| M1 续期丢掉 `revoked_at IS NULL` | KILLED（1） | `test_revoked_session_is_never_renewed` |
| M2 续期丢掉 `absolute_expires_at > now()` | KILLED（1） | `test_absolutely_expired_session_is_never_renewed` |
| M3 会话分支短路（永远回落开发身份） | KILLED（6） | 会话优先 / 不回落 / 空 Cookie 等 |
| M5 同时认两个 Cookie 名 | KILLED（2） | 只认当前环境名 / 空 Cookie |
| M6 列表判据退回"只查 revoked_at" | KILLED（2） | 排除绝对过期 / 空闲过期 |
| M7 `current` 恒 False | KILLED（6） | current 标记 / 排序 / 排除类 |
| M8 排序改升序 | KILLED（1） | `test_sessions_are_ordered_by_last_seen_desc` |
| M9 续期成功却不重发 Cookie | KILLED（1） | `test_stale_session_is_renewed_and_cookie_reissued` |
| M10 401 不清 Cookie | KILLED（1） | `test_invalid_cookie_is_cleared_on_401` |

每个变异后按 sha256 逐字节恢复并校验。

## 5. 一处实现细节需要你知道

`services/identity.py` 导入了 `api/cookies.session_cookie_name` —— 一次 services → api 的层次例外。
原因是"MUST 只有一个 Cookie 名定义"：复制常量会重新打开"两个名字都好使"的口子（子域可覆盖无前缀名）。
纯函数、无 HTTP 对象，代价可控，已在模块 docstring 里写明理由。若你要求严格分层，正确做法是把
`session_cookie_name` 下沉到 `core/`，那会动 T4 已提交文件的导入路径 —— 需单独授权。

## 6. 未做的事（明确边界）

| 项 | 原因 |
|---|---|
| **T6 限流** | 不在本轮范围，仍完全未实现 |
| CSRF 校验 / `csrf_token` | T8a |
| `logout` / `DELETE sessions/{id}` / `password` | T8b（`test_sessions_endpoint_does_not_accept_a_write_verb` 会拦住"顺手实现"） |
| **§15.1 的 T7 五项勾选** | 属文档改动，未经授权。五项实现上均已满足（复用委托、`rowcount==1` 才发 Cookie、解析期唯一写入、异常不吞、前提变更需重估），**建议下一轮单独勾选** |
| **§20 的 T7 状态行** | 同上，建议与勾选一并更新 |
| **§19 追加"①+ 方案"待办** | 你说"如需"——我判断值得记（避免将来重新发明），但未擅自动文档 |
| `sessions.public_id` | 需迁移；`id` 自增泄漏"累计签发会话数"已作为已知取舍写进 `SessionOut` 的 docstring 与 §14 对应说明 |

## 7. 声明

- 未 `commit`、未 `push`、未 `amend`、未 `reset`、未用 `git add -A`/`.`；暂存区为空。
- 未建迁移、未改 `.env`、未动依赖。
- 354 基线全绿，总数 354 → 379（+25）。
- `docs/design/phase3-auth-design.md` 本轮**未修改**（仍是前几轮的 +297）。
