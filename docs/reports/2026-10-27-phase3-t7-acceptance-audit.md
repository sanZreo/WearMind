# T7 验收审计（只读）

- 日期：2026-10-27
- 性质：**独立验收审计**。未修改代码、测试、配置、迁移、依赖或设计文档；未修改 `state.txt`；未 commit / push。
- 审计对象：T7「身份接入 + 两个只读端点」，工作区未提交状态
- 方法：静态读码 + 本轮实跑测试（379）+ 逐项比对设计文档。**未重跑变异**（见 §4.2 说明）

## 1. 审计基线

| 项 | 值 |
|---|---|
| 分支 | `main` |
| HEAD | `2990624491a3969da6fba80b445f6c6a9a2d320c`（`2990624`） |
| ahead / behind | 16 / 0（`origin/main` 未被追踪到更新） |
| 暂存区 | **空**（`git diff --cached` 无输出） |
| 工作区 | 14 个已跟踪文件 `M` + 25 个未跟踪项（5 个 T4/T7 源码、5 个测试、15 份报告/目录） |
| 设计文档 | **161576 字节，mtime 2026-10-26 19:39:26**；相对 HEAD 为 `+297/−?`（含 D21–D28、D-A~D-H 等多轮修订），**本轮未触碰** |
| `state.txt` | `ROUND=19`、`STATUS=ready`、`REPORT=docs/reports/2026-10-26-phase3-t7-identity-and-sessions.md` |
| 本轮实测 | `pytest` **379 passed**（exit 0，31.7s）；`ruff check` `All checks passed!`；`git diff --check` exit 0 |

三处首导入顺序均无循环：`import app.services.identity` / `import app.api.deps` / `import app.api.cookies` 各自独立启动均 OK。

## 2. 文件清单（T7 相关）

| 文件 | 状态 | 职责 |
|---|---|---|
| `app/services/session_renewal.py` | M | 续期条件 UPDATE（本轮补两条件）+ 条件式 commit |
| `app/services/session_service.py` | M | `_active_session_predicates` / `renew`（委托）/ `list_active_sessions` / `ActiveSession` |
| `app/services/identity.py` | M | `resolve_user_context(request, session)`：会话优先、开发身份回落 |
| `app/api/deps.py` | M | 续期接线、401 清除头、`Response` 注入 |
| `app/api/cookies.py` | 未跟踪（T4 新建，本轮扩充） | `max_age_for` / `refresh_session_cookie` / `clear_session_cookie_headers` |
| `app/core/user_context.py` | M | `session_id` + 四条不变量校验 |
| `app/api/v1/routes/auth.py` | 未跟踪（T4 新建，本轮扩充） | `GET /auth/me`、`GET /auth/sessions` |
| `app/api/v1/schemas/auth.py` | 未跟踪（T4 新建，本轮扩充） | `MeOut` / `SessionOut` |
| `app/services/auth_service.py` | 未跟踪（T4 新建，本轮扩充） | `get_profile` / `UserProfile` |
| `tests/test_auth_identity.py` | 新增 | 9 项：会话优先 / 不回落 / Cookie 名 / 清除 / 续期 |
| `tests/test_auth_sessions.py` | 新增 | 13 项：`/me` + `/sessions` |
| `tests/test_session_renewal.py` | M | +2 项：撤销 / 绝对过期不续命 |
| `tests/test_user_context.py` / `test_auth_api.py` | M | 适配新签名、端点清单 |

无文件删除。

## 3. 逐项验收矩阵

### 3.1 续期条件与事务边界

| 要求 | 证据 | 结论 |
|---|---|---|
| 含 `revoked_at IS NULL` | `session_renewal.py:59` | ✅ |
| 含 `absolute_expires_at > now()` | `session_renewal.py:60` | ✅ |
| 与 §7.2 一致 | §7.2 写入语句为 `id + revoked_at IS NULL + absolute_expires_at > now() + last_seen_at < now()-5min`；实现四条件逐字对应（`:58-61`） | ✅ |
| 仅 `rowcount == 1` 才成功 | `:86-89`：`if result.rowcount != 1: return False` 后才 `commit()` | ✅（`!= 1` 与 `== 1` 等价，且对驱动返回 `-1` 也走安全方向） |
| 未命中不提交、不重发 Cookie | 同上 + `deps.py:113` 仅在 `renew(...)` 为真时才 `refresh_session_cookie` | ✅ |
| 异常不被吞 | `renew_last_seen` 无 `try/except`；`deps.py:113` 无包裹 | ✅ |
| `renew()` 仅委托 | `session_service.py:409` `return renew_last_seen(db, session_id)` —— 无第二份 SQL / 无提交 | ✅ |
| `resolve` 零写入 | `session_service.py:292-303` 只有 `select(...)`；`test_resolve_does_not_write_anything` 用 `xmin` 断言 | ✅ |
| `resolve_user_context` 零写入 | **部分成立，见 3.7 与 §5.5**：会话分支零写入 ✅；开发身份分支 `ensure_development_user` 有 `pg_insert(User)` + `commit()`（`identity.py:132/138`） | ⚠️ |
| 续期是唯一解析期写入 | `renew` 全项目仅 1 个调用点（`deps.py:113`）；`session_service` 其余函数不被解析路径调用 | ✅（会话分支内） |

### 3.2 身份解析与 Cookie 行为

| 要求 | 证据 | 结论 |
|---|---|---|
| Cookie 名由 `cookie_secure` 派生 | `identity.py:76` → `session_cookie_name(secure=settings.cookie_secure)` | ✅ |
| 只接受一个名字 | `request.cookies.get(<派生名>)` 单次读取，无 `or` 兜底 | ✅ |
| 有 Cookie 优先走会话 | `identity.py:80` `if raw_token is not None: return _context_from_session(...)`，在开发身份判断（`:83`）之前 | ✅ |
| Cookie 无效 → 401 不回落 | `_context_from_session` 在 `resolved is None` 时 `raise AuthenticationRequired()`（`:106-107`），无回落分支 | ✅ |
| 空串仍按"带 Cookie"处理 | `is not None` 判定（`:80`），注释明确；`test_empty_cookie_value_is_treated_as_a_present_cookie` | ✅ |
| 无 Cookie 才回落 | 回落代码在 `raw_token is None` 之后（`:83-96`） | ✅ |
| 开发身份受 `APP_ENV` + 显式开关约束 | `settings.development_identity_allowed`（`:83`）；`config.py` 中该属性要求 development + enabled | ✅ |
| 生产不可绕过 | `test_401_without_cookie_does_not_send_a_clear_header` / `test_sessions_requires_authentication` 以 production + `DEV_USER_ENABLED=false` 断言 401 | ✅ |
| `UserContext` 一致性校验有效 | `user_context.py:57-75`：`user_id` 正整数非 bool、`public_id` 必须 UUID、`session_id` 正整数非 bool、来源与会话双向一致 | ✅ |
| `session_id` 不作授权依据 | `grep session_id` 于 `app/repositories/` 与 `routes/items.py` **无匹配**；仓储隔离仍用 `ctx.user_id` | ✅ |

### 3.3 活跃会话判据的唯一来源

| 要求 | 证据 | 结论 |
|---|---|---|
| `resolve` 与列表共用判据 | `_active_session_predicates()`（`:247-261`）被 `resolve:301` 与 `list_active_sessions:376` 各自 `*` 展开 | ✅ |
| 至少含未撤销 + 绝对期 | 三条件：`revoked_at IS NULL`、`absolute_expires_at > now()`、`last_seen_at > now()-7d` | ✅ |
| 空闲超时一致 | 与 §7.1 的四判据同口径（`IDLE_TIMEOUT_DAYS`） | ✅ |
| 不复制条件 | 仅一处定义，两处引用 | ✅ |
| 仅返回本人 | `.where(Session.user_id == user_id, ...)`（`:376`）；`user_id` 为必填 kw-only | ✅ |
| 排序 `last_seen_at DESC, id DESC` | `:377` | ✅ |
| 上限 50 | `ACTIVE_SESSION_LIMIT = 50`（`:322`）作为默认；`.limit(limit)`（`:378`） | ✅ 实现 / ❌ **无测试** |
| `current` 由服务端算 | `:387` `current_session_id is not None and row.id == current_session_id`；路由传 `ctx.session_id` | ✅ |
| 不返回 `revoked_reason` | `ActiveSession` 无该字段；`SessionOut` 无该字段；`test_sessions_never_exposes_revoked_reason` 断言键集合 | ✅ |
| 测试覆盖 | 用户隔离 ✅、失效的非当前会话 ✅（3 项）、排序 ✅、`current` ✅；**上限 ❌、`id` tie-breaker ❌** | ⚠️ 部分 |

### 3.4 `/auth/me` 与 `/auth/sessions`

| 要求 | 证据 | 结论 |
|---|---|---|
| 字段与文档一致 | `/me`：`public_id`/`display_name`/`email`；`/sessions`：`id`/`issued_at`/`last_seen_at`/`user_agent`/`current`。后者比 §14 的字段集多 `current`（B-3 裁决新增），少 `revoked_reason`（B-4） | ✅（相对裁决） |
| `/me` 字段数 | `test_me_returns_the_full_email_and_exactly_three_fields` 断言 `set(body) == {三者}` | ✅ |
| 开发身份 `email=null` | `get_profile` 查不到 `auth_identities` → `None`；测试断言 | ✅ |
| 邮箱未被省略/泄露 | `/me` 返回**完整**邮箱（B-5）；`UserOut`（登录响应）仍不含邮箱 | ✅ |
| 两个端点 `no-store` | `routes/auth.py` 两处 `response.headers["Cache-Control"] = "no-store"`；两条测试 | ✅ |
| 未认证契约 | 两端点均经 `UserContextDep` → 401 `authentication_required`；`test_sessions_requires_authentication` | ✅（`/me` 的 401 由 identity 测试覆盖） |
| 不跨用户 | `get_profile(user_id=ctx.user_id)`、`list_active_sessions(user_id=ctx.user_id)` | ✅ |
| Schema / 路由 / 测试一致 | 三处字段名逐一对齐 | ✅ |

### 3.5 Cookie 续期重发与 401 清除

| 要求 | 证据 | 结论 |
|---|---|---|
| 续期重发**同一**令牌 | `refresh_session_cookie(raw_token=raw_token)`，`raw_token` 取自请求 Cookie（`deps.py:109/119`）；测试断言 `{name}={token}` 出现在 `Set-Cookie` | ✅ |
| `Max-Age=604800` | `max_age_for(absolute_expires_at)` → `min(7d, 剩余)`，正常情形 `604800`；测试断言字面值 | ✅ |
| 未命中不重发 | `deps.py:113` 条件包裹；`test_fresh_session_does_not_reissue_cookie` 断言无 `set-cookie` | ✅ |
| 仅"确实带 Cookie"才清 | `deps.py:102` `if request.cookies.get(_current_cookie_name()) is not None` | ✅ |
| 清除属性与签发一致 | 两处都传 `path="/"`、`httponly=True`、`secure=cookie_secure`、`samesite="lax"`，名字同源 | ✅ |
| 无 Cookie 的 401 不清 | `test_401_without_cookie_does_not_send_a_clear_header` | ✅ |
| 不泄露令牌 | `AuthenticationRequired` 的 message 固定、无 headers；`delete_cookie` 值为空；`deps.py` 不打印令牌；`refresh_session_cookie` 不写日志 | ✅ |

### 3.6 `UserContext` 不变量

| 要求 | 证据 | 结论 |
|---|---|---|
| `user_id` 正整数非 bool | `user_context.py:57-58` | ✅ |
| `public_id` 为 `uuid.UUID` | `:59-60`（`TypeError`） | ✅ |
| `session_id` 正整数非 bool 或 None | `:61-68` | ✅ |
| `authenticated` 必须有 `session_id` | `:72-73` | ✅ |
| `development_identity` 不得有 | `:74-75` | ✅ |
| 解析路径满足上述 | `identity.py:113-118` 传 `session_id=resolved.session_id` + `authenticated`；`:92-96` 开发身份不传 | ✅ |
| 不能被其他构造入口绕过 | `frozen=True, slots=True`，校验在 `__post_init__`（构造必经）；测试里直接构造非法值会抛 | ✅（`test_user_context.py` 已覆盖） |
| `session_id` 不成为授权依据 | 见 3.2 最后一行 | ✅ |

### 3.7 发现的一处设计张力（新）

**§15.1 的白名单与开发身份首个请求的 INSERT 不一致。**

- §15.1 原文：「解析阶段（`resolve` + `renew`，即 T7 的 `resolve_user_context` 全路径）**除续期外没有任何 INSERT/UPDATE/DELETE**」。
- 实现：`resolve_user_context` → 开发身份分支 → `ensure_development_user` → `pg_insert(User)` + `session.commit()`（`identity.py:132`、`:138`）。
- 触发条件：`APP_ENV=development` + `DEV_USER_ENABLED=true` + 该开发用户**首次**出现。生产环境不可达；幂等（`ON CONFLICT DO NOTHING`）。
- 性质：**不是 A 方案意义上的"连坐"风险** —— 该分支没有会话，不会走到 `renew_last_seen`，两者不会在同一次提交里交叉。
- 但**文档字面不成立**：解析路径确实存在第二类写入（只在开发环境、只发生一次）。
- 判定：**不构成安全缺陷，构成文档精度问题**。建议在 §15.1 该条加一句限定（见 §8）。

### 3.8 分层依赖

| 问题 | 结论 |
|---|---|
| 是否形成 `services → api` 反向依赖 | **是**：`identity.py:42` `from app.api.cookies import session_cookie_name` |
| 循环导入风险 | **当前无环**：`identity → api.cookies → services.session_service`，`session_service` 不回头；三种首导入顺序实测均 OK |
| 是否只有一份 Cookie 名派生 | **是**：`DEV_SESSION_COOKIE_NAME` / `SECURE_SESSION_COOKIE_NAME` / `session_cookie_name` 仅定义于 `api/cookies.py`，无第二份 |
| 下沉 `core/` 的最小改动 | 新建 `app/core/session_cookie.py` 放两常量 + 一个函数；`api/cookies.py` 改为 `from app.core.session_cookie import *`（re-export）；`identity.py` 改导入 `core`。**调用点不变**：`deps.py` 与 `test_auth_api.py` 仍从 `app.api.cookies` 导入（re-export 兼容） |
| 是否影响已提交的 T4 文件 | 若采用 re-export，T4 的文件（`routes/auth.py`、`cookies.py` 的其余部分）与既有测试**零改动**；仅 `identity.py` 一行导入变化 |
| 判定 | **待架构决策**。当前未导致功能或安全问题；属层次整洁性债 |

## 4. 测试与变异证据

### 4.1 本轮新执行（有输出）

| 项 | 结果 |
|---|---|
| `pytest -q`（全量） | **379 passed**，exit 0，31.70s |
| `ruff check apps/api` | `All checks passed!`，exit 0 |
| `git diff --check` | exit 0 |
| 三种首导入顺序 | 均 OK（无循环） |

### 4.2 变异实验：**本轮未重跑**

原因：重跑变异必须临时改写 `session_renewal.py` / `identity.py` / `session_service.py` / `deps.py`，**直接违反本轮"不修改代码"的只读边界**。因此改为**逐项静态核对"变异点 → 断言 → 是否必然失败"**。下表结论属"可推断"，不是本轮实测。

| 变异 | 变异点 | 对应断言 | 若变异成立是否必然失败 |
|---|---|---|---|
| M1 去掉 `revoked_at IS NULL` | `session_renewal.py:59` | `test_revoked_session_is_never_renewed`：撤销后 `renew_last_seen` 返回 `False` 且 `last_seen_at` 不变 | **是**（缺少该条件则 `last_seen_at` 会被更新，两处断言同时红） |
| M2 去掉 `absolute_expires_at > now()` | `:60` | `test_absolutely_expired_session_is_never_renewed` | **是**（同上） |
| M3 会话分支短路 | `identity.py:80` | `test_session_identity_wins...`（email 应为注册邮箱）+ 不回落 + 空 Cookie 等 6 项 | **是**（email 会变成 `null`） |
| M5 同时认两个名字 | `identity.py:76` | `test_only_the_environment_cookie_name_is_accepted`（断言 `email is None`） | **是**（会读到 `__Host-` 里的有效令牌，email 非空） |
| M6 列表判据退回单条件 | `session_service.py:376` | `test_sessions_excludes_absolutely_expired` / `_idle_expired`（断言 `len(rows)==1`） | **是**（会返回 2 条） |
| M7 `current` 恒 False | `:387` | `test_sessions_lists_own_session_and_marks_it_current` 等 6 项 | **是** |
| M8 排序改升序 | `:377` | `test_sessions_are_ordered_by_last_seen_desc`（`rows[0]["current"] is True`） | **是**（旧会话会被排到第一行） |
| M9 续期成功却不重发 | `deps.py:116` | `test_stale_session_is_renewed_and_cookie_reissued`（`assert set_cookie`） | **是** |
| M10 401 不清 Cookie | `deps.py:103` | `test_invalid_cookie_is_cleared_on_401` | **是** |

**但覆盖面不完整**：以下实现点**没有任何测试能杀变异**：

| 未被任何测试覆盖的点 | 说明 |
|---|---|
| `LIMIT 50` | 无"超过 50 条被截断"的用例；把 `limit` 改成 1000 或删掉 `.limit()` 全部测试仍绿 |
| `id` tie-breaker | 排序测试的两条会话 `last_seen_at` 不同，把 `Session.id.desc()` 改成 `asc()` 仍绿 |
| `limit < 1` 守卫（`session_service.py:366-367`） | 无测试 |
| 24 小时制时钟/时区边界 | 无 |

### 4.3 无法从当前工作区复现的历史结论

| 结论 | 状态 |
|---|---|
| "9/9 KILLED" | **无法复现**（本轮不重跑变异）；静态可推断全部成立，但不等于实测 |
| Round 19 报告中的 `pytest 379 passed` | **本轮已复现** ✅ |
| Round 19 报告中的 `ruff` / `diff-check` | **本轮已复现** ✅ |

## 5. 设计文档一致性矩阵

| 项 | 设计要求 | 实现证据 | 状态 |
|---|---|---|---|
| **D8** | A 方案：`rowcount==1` 才 `commit()`；`renew` 由 T7 补且必须复用 | `session_renewal.py:86-89`；`session_service.py:409` 纯委托 | ✅ 通过 |
| **D17** | `session_service` 五个函数不提交；提交权按层划（D23） | 该五个函数仍无 `commit`；`renew` 委托到 `session_renewal`（D8 例外） | ✅ 通过 |
| **§7.2** | 续期 SQL 四条件；`Max-Age=min(7d, 剩余)`；仅命中才发 `Set-Cookie`；401 清 Cookie | 四条件 ✅；`max_age_for` ✅；`deps.py:113` ✅；清洗头 ✅ | ✅ 通过（401 的"不续期"由 `resolve` 先 401 保证） |
| **§15.1** | T7 五项：复用委托 / 提交条件 / 解析期白名单 / 异常不吞 / 前提变更重估 | 前四项 ✅；**第三项在开发身份分支不成立**（见 3.7）；第五项属过程性要求 | ⚠️ **4/5 通过 + 1 项需澄清** |
| **§15 T7 行** | 签名改 Request；Cookie 名派生；先会话后开发；`session_id`；`auth_mode` 两值；续期调用；`renew` 委托；两个端点；`list_active_sessions`；四项未定项须先补齐 | 逐项均已实现；`auth_mode` 未改（仍两值）✅ | ✅ 通过（四项未定项按你的裁决落地） |
| **§16.1** | 有 T4/T8b 的行；**T7 的验收项写的是"待补"** | 文档未更新 | ⚠️ **文档过时** |
| **§16.3** | 续期 8 个场景 | 覆盖 2–3 项（见下表） | ❌ **证据不足** |
| **§17** | 配置项：当前实现 1 项（`cookie_secure`）；`SESSION_*` 与 `auth_hash_concurrency` **不存在** | `auth_hash_concurrency` **已存在**（`config.py:80` + validator，T5 落地） | ❌ **文档过时（T5 遗留）** |
| **§19** | 阶段边界；①+ 方案未记 | 无 ①+ 待办条目 | ⚠️ 待你决定是否追加 |
| **§20** | T7 状态应有描述；D20 标注 | **表格无 T7 行**；**D20 仍写「⚠️ 未裁决」** | ❌ **文档过时** |

### §16.3 逐项覆盖

| 场景 | 覆盖 |
|---|---|
| 5 分钟内连发 10 请求：`last_seen_at` 只变一次、`Set-Cookie` 只出现一次 | ❌ 无 |
| 超 5 分钟：前移 + `Set-Cookie` + `Max-Age=604800` | ✅ |
| `rowcount=0` → 无 `Set-Cookie` | ✅ |
| 临近绝对过期（29.5 天）→ `Max-Age ≈ 43200` | ❌ 无端到端（仅 `max_age_for` 的 2 天单元测试） |
| CSRF 失败不续期 | ⏸ 不适用（CSRF 属 T8a） |
| 401 不续期 + 清 Cookie | ⚠️ 后半 ✅；前半由 `resolve` 先 401 间接保证，无显式断言 |
| 并发 6 请求 | ❌ 无 |
| 撤销与续期并发 | ❌ 无 |

## 6. 未完成项

| 项 | 现状（本轮核对） |
|---|---|
| **T6 限流** | **仍未实现**。`app/services/` 无 rate-limit 模块；`TooManyAttempts` 仅有类定义（`errors.py`）；T6 未启动。报告描述与工作区一致 |
| **D20** | 已按 **①** 落地：会话分支零写入，续期是唯一写入；审计缺口靠查询。**但设计文档 §18.7/§20 仍标"未裁决"** |
| **`renew_last_seen`** | 两条件**已补齐**，有 2 条测试；实现与 §7.2 逐字一致 |
| `sessions.public_id` | 未做（需迁移）；`id` 自增泄漏"累计签发数"已记为已知取舍 |
| §15.1 勾选 / §20 T7 行 / §19 ①+ 待办 | 均未动（本轮禁止，且上轮也未获授权） |

## 7. 建议的文档变更清单（**仅建议，未执行**）

| # | 位置 | 现状 | 建议 | 优先级 |
|---|---|---|---|---|
| 1 | §20 D20 行 | 「⚠️ 未裁决」 | 改为「✅ 已裁决（2026-10-26）：① 保持纯读；审计缺口用查询补；①+ 未批准」 | **高**（与事实直接冲突） |
| 2 | §20 表格 | 无 T7 行 | 新增 T7 行：已实现、未提交、验收审计有条件通过、§16.3 证据缺口待补 | **高** |
| 3 | §17 第 1298 行 | `auth_hash_concurrency` **不存在** | 从"不存在"列表移除，移入"当前实现"（T5 已落地，默认 4、范围 1–4、构造期校验） | **高**（T5 遗留，与代码直接冲突） |
| 4 | §16.1 末尾注 | 「`GET /auth/sessions` 验收项待补…四项未定」 | 四项已裁决（B-1~B-4），改为引用裁决并列出验收项 | 中 |
| 5 | §16.3 | 8 个场景 | 逐项标注"已覆盖/未覆盖"，未覆盖项列为本阶段验收缺口 | 中 |
| 6 | §15.1 第三条 | 「全路径除续期外无 INSERT/UPDATE/DELETE」 | 加限定：「开发身份首次构造用户的那一次 INSERT 不属于会话写入，且发生在无会话分支」 | 中 |
| 7 | §15.1 T7 五项 | 全为 `- [ ]` | 前四项可勾选；第三项勾选前先处理建议 6 | 中 |
| 8 | §19 | 无 ①+ | 追加一条待办：「过期记账两阶段（标记→删除）需引入调度器，暂不批准」 | 低 |
| 9 | §14 未定项表 | 四项标"待人工决定" | 标记为已裁决并指向 B-1~B-4 | 低 |

## 8. 对 T7 的验收结论

**建议：有条件接受 T7 的实现，不视为无保留通过。**

理由：

- **代码行为符合已裁决的契约**：续期四条件、`rowcount==1` 才发 Cookie、会话优先且不回落、单一 Cookie 名、判据唯一来源、`current`/`revoked_reason`/上限/排序均按裁决落地；`session_id` 未进入授权路径。
- **但验收证据不完整**：§16.3 的 8 个续期场景只覆盖 2–3 个；`LIMIT 50`、`id` tie-breaker、`limit<1` 守卫完全没有测试。这些不是"实现错了"，而是"出错也不会被发现"。
- **文档与事实有 4 处硬冲突**（§17 的 `auth_hash_concurrency`、§20 的 D20、§20 缺 T7 行、§16.1 的四项"未定"），其中两处会让后来者基于错误前提做决定。
- **一处新发现的设计张力**（3.7）：§15.1 白名单在开发身份首个请求上字面不成立；无安全影响，但需要在文档里说清，否则下一个人会以为它成立。

### 阻塞项

**无功能性阻塞**（没有发现可被利用的缺陷）。但有 **2 项"证据阻塞"**，建议在标记 T7 通过前处理：

1. `LIMIT 50` 与 `id` tie-breaker 至少各补一条测试（否则上限与稳定排序是"写着但未验证"的承诺）。
2. §16.3 中"5 分钟内多请求只续一次""临近绝对过期收缩"两项补测（这两个正是 §7.2 反复强调的核心行为）。

### 需要你裁决的事项

| # | 事项 | 选项 |
|---|---|---|
| 1 | §15.1 第三条与开发身份 INSERT 的关系 | (a) 文档加限定（推荐）；(b) 把 `ensure_development_user` 移出解析路径；(c) 认为不适用、维持现状 |
| 2 | §16.3 / 上限 / tie-breaker 的测试缺口 | (a) 补测试后再验收（推荐）；(b) 记为技术债，验收通过但登记；(c) 认为上限与 tie-breaker 不值得测 |
| 3 | 是否授权执行 §7 的 9 条文档变更 | 一次授权 or 分批 |
| 4 | 分层依赖（`services → api`） | (a) 维持现状、记为架构债；(b) 下沉 `core/`（改动见 3.8，可保证零破坏） |
| 5 | T7 是否可标记为"已完成" | 建议：代码实现可标记完成；**验收**按上面两项证据补齐后再标 |

## 9. 声明

本轮为只读审计：**未修改**任何 `.py` / 测试 / 配置 / 迁移 / 依赖 / 设计文档；**未修改** `state.txt` 或 `.workbuddy/`；**未** commit / push / amend / reset / clean；**未** 重跑变异（原因见 §4.2）；未启动 T6 / T8。
