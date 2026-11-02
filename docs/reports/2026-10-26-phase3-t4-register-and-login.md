# Phase 3 / T4 实施报告：注册与登录路由

| 项 | 值 |
|---|---|
| 任务 | Phase 3 / T4 —— `POST /api/v1/auth/register` + `POST /api/v1/auth/login`（含最小 `Origin` 校验） |
| 起始 HEAD | `2990624491a3969da6fba80b445f6c6a9a2d320c`（与预期一致） |
| 结束 HEAD | **仍为 `2990624`**（本轮未提交，见 §9） |
| 迁移 | `af37d9912ee1`（**未新建迁移**，`alembic check` exit 0） |
| 测试基线 | 272 → **321 passed**（新增 49 项） |
| 提交 / 推送 | **均未执行**（本轮提示词只要求写 `state.txt` 后暂停） |
| 报告状态 | 未跟踪，未纳入任何提交 |

---

## 1. 结论

两个端点按批准的范围实现并全部通过：注册 201 + `HttpOnly` Cookie、登录 200 + 新会话、
重复邮箱 409、凭据错误 401（两条路径除 `request_id` 外逐字段相等）、缺 `Origin` 403。

**没有做**（逐条对照"绝对不做"清单）：`/auth/csrf`、`csrf_token`、CSRF 令牌校验、限流、
哈希信号量、`renew` 接线、`me` / `logout` / `sessions` / `password`。`grep` 与 OpenAPI 双重确认
（§5.2）。

---

## 2. 基线核验

| 检查 | 实测 |
|---|---|
| 分支 | `main` |
| HEAD | `2990624491a3969da6fba80b445f6c6a9a2d320c` ✅ |
| `origin/main` | `d6d9e98185c3b6ba1d3bb1b2f1c1f4e7b9a2e54f`（未移动） |
| ahead / behind | 16 / 0 |
| 开工前已跟踪改动 | **1 个**：`docs/design/phase3-auth-design.md`（**+176/−50**，是 D-A～D-H 那轮的未提交修订）——**原样保留，本轮未碰** |
| 未跟踪 | 10 份 `docs/reports/*.md` + `docs/reports/audit/`（未动） |
| `alembic current` / `heads` | `af37d9912ee1 (head)` / 单 head |
| `alembic check`（开工前 / 收尾） | 0 / **0** |

---

## 3. 文件清单

**新增 5**

| 文件 | 行数 | 职责 |
|---|---|---|
| `apps/api/app/api/v1/schemas/auth.py` | 106 | `RegisterRequest` / `LoginRequest` / `UserOut` / `AuthResponse` |
| `apps/api/app/services/auth_service.py` | 261 | `register` / `login`（**唯一**拥有注册事务的层）+ 约束名判定 |
| `apps/api/app/api/v1/routes/auth.py` | 134 | 两个端点 + `require_origin`（T8a 的 `require_origin` 第一版） |
| `apps/api/app/api/cookies.py` | 74 | 会话 Cookie 的**唯一**构造入口（§9.1 D24） |
| `apps/api/tests/test_auth_api.py` | 647 | 46 项 |

**修改 4**

| 文件 | 变化（`git diff --numstat` 实测） | 说明 |
|---|---|---|
| `apps/api/app/api/v1/router.py` | +7 / −3 | 挂载 `auth.router`（不挂就等于没实现） |
| `apps/api/app/core/config.py` | +19 / −0 | `cookie_secure: bool = False` + 生产守卫（§9.1 D24 要求 T4 落地） |
| `apps/api/tests/test_config.py` | +20 / −0 | 3 项：生产拒绝非 Secure / 生产接受 / 开发默认 |
| `apps/api/tests/test_items_api.py` | +3 / −0 | **只加一行 `COOKIE_SECURE=true`**，见 §8 |
| `apps/api/tests/test_user_context.py` | +3 / −0 | 同上 |

**未修改**：`session_service.py`、`session_renewal.py`、`identity.py`、`deps.py`、`errors.py`、
`security.py`、所有模型、所有迁移、`pyproject.toml`、`uv.lock`、`docs/`、路线图。

### 3.1 超出"三个产出文件"的两处，理由

1. **`app/api/cookies.py`（新）**：§9.1 明确"`HttpOnly`/`Path`/`SameSite`/`Max-Age` 只写在一个
   Cookie 工具函数里，**路由层不得自行拼 `Set-Cookie`**"。放进 `routes/auth.py` 会直接违反这条；
   放进 `app/core/` 会造成 core → services 的反向依赖。所以放在 HTTP 层 `app/api/`。
2. **`config.py`（改）**：D24 写的是"`cookie_secure: bool = False`，名字由它派生，
   生产 `cookie_secure=False` → `Settings` 构造期 `ValueError`"，并注明"T4 落地字段与守卫"。
   不落地就没有 `Secure`/名字的来源，只能写死常量 —— 那正是 D24 反对的做法。

---

## 4. 实现要点（逐条对应"关键实现要求"）

| 要求 | 落地 | 证据 |
|---|---|---|
| 注册顺序：`normalize_email` → `validate_email_shape` → `validate_password` | `auth_service.register()` 前三行，顺序写死并有注释说明"先规范化是前提条件，不是风格" | 变异 M1：把第一行改成直接用原始串 → `test_register_normalizes_email_before_persisting` 立刻红 |
| `IntegrityError` **按约束名**判 409 | `violated_constraint()` 取 `exc.orig.diag.constraint_name`，只与 `uq_auth_identities_provider_subject` 比较 | 变异 M2：改成 `pgcode == "23505"` → 两个 409 用例红 |
| 登录两条失败路径**代码路径与耗时**一致 | 不存在 → `dummy_verify()` + 同一 `_invalid_credentials()`；密码错 → `verify_password` + 同一对象。两条路径都恰好一次 Argon2 运算，`details` 恒为 `None` | 两个 spy 用例：`{dummy:1, verify:0}` 与 `{dummy:0, verify:1}`；A2/A3/A4 逐字段比对 |
| 邮箱不存在时必须调 `dummy_verify()` | 同上 | 变异 M4：删掉那一行 → spy 用例红 |
| 最小 `Origin`：缺失或不在白名单 → 403 `origin_not_allowed` | `require_origin` 依赖，白名单取自 `settings.cors_origin_list`（与 CORS **同源**，不另建一份）；不做 trim / 大小写 / `Origin: null` 特例 | 变异 M6：只判"存在"不判白名单 → 3 个 `foreign_origin` 用例红 |
| 成功响应只有 `{ user }`，不含 `csrf_token` | `AuthResponse` 只有 `user` 字段；`UserOut` 只有 `public_id` + `display_name` | 用例断言 `set(body) == {"user"}`、`set(body["user"]) == {"public_id","display_name"}`、`"csrf" not in body` |
| 路由不 `commit`，事务归 `auth_service`（D23） | 路由只有 `auth_service.register/login(...)` + `set_session_cookie`；`grep commit` 在 `routes/auth.py` 为 0 | — |

### 4.1 几个刻意的决定（都不是"顺手"）

| 决定 | 理由 |
|---|---|
| `password` 字段**没有** `min_length` / `max_length`，也**不** `strip` | 策略只在 `validate_password()` 判一次，两处判会让同一输入产生两种错误形状；`strip` 会悄悄改掉用户真实口令（`" pa ss "` ≠ `"pa ss"`）。所以这个 schema **没有**开 `str_strip_whitespace`（`item.py` 开了，这里不能照抄） |
| 登录**不做**邮箱形状校验 | 形状不合法的邮箱必然查不到身份，会与"不存在"走同一条路径、同一个 401；先 422 等于给"这个地址格式对不对"单开一个可区分响应，破坏 §10 的同形要求 |
| `hash_password` 放在插库**之前** | 注册耗时因此不随"邮箱是否已注册"变化（否则重复注册会明显更快，成为枚举判据的补充信号） |
| `display_name` 的空白归一做了**两次**（schema + service） | 两者管的不是同一件事：schema 决定"长度按什么算"（先去空白再判 64，否则首尾空格会把合法输入挤出去），service 是兜底（脚本直接调 `register()` 不经 schema）。**两层各有独立用例** |
| 认证路由用了 `SessionDep`（违背 `deps.py` 的"路由拿不到 Session"） | 有意例外，已在 `routes/auth.py` 顶部写明：路由拿到的是**句柄**，不是写权限（不 commit / 不 rollback）；仓储那条"归属只能来自 `UserContext`"的规则在认证路由里不适用——这里还没有身份 |

### 4.2 会话 Cookie 的落地

`Set-Cookie` 实测原文（开发环境，令牌已替换）：

```
wm_session=<43 字符>; HttpOnly; Max-Age=604800; Path=/; SameSite=lax
```

- `Max-Age = min(7 天, absolute_expires_at - issued_at)` → 签发瞬间恒为 `604800`；
  取 `min` 是给 T7 的续期路径用（绝对期只剩 2 天时不得再发 7 天有效的 Cookie）。
- 名字与 `Secure` 由**同一个** `cookie_secure` 派生：`False → wm_session` / `True → __Host-wm_session`。
- 不设 `Domain`（host-only）、不设 `Expires`（只发 `Max-Age`）。
- 生产守卫：`app_env=production` 且 `cookie_secure=False` → `Settings` 构造期 `ValueError`（有 3 条用例）。

---

## 5. 范围核对

### 5.1 未实现项（逐条 grep 确认）

| 禁止项 | 实测 |
|---|---|
| `/auth/csrf` | 代码里只在**注释**出现（写明"不属于 T4 / 归 T8a"），没有任何路由或函数；OpenAPI 里没有该路径 |
| `csrf_token` | 代码里只在**注释与 OpenAPI 描述**出现（写明"自 T8a 起加入"）；无字段、无生成、无校验；响应体断言 `"csrf" not in body` |
| CSRF 校验 / `X-CSRF-Token` | 0 处 |
| 限流 | 0 处（`RateLimiter` 不存在） |
| 哈希信号量 / `AUTH_HASH_CONCURRENCY` | 0 处 |
| `renew` / `renew_last_seen` 接线 | `auth_service` **未 import** `session_renewal`（只在 docstring 里说"不碰它"）；`last_seen_at` 只在 `issue()` 里写一次 |
| `me` / `logout` / `sessions` / `password` | 0 处路由 |

### 5.2 OpenAPI 实测

```
/api/v1/auth/register  → ["post"]
/api/v1/auth/login     → ["post"]
```

只有这两条（用例 `test_openapi_exposes_only_register_and_login` 钉住，防止后续有人"顺手"加端点）。

---

## 6. 测试

### 6.1 真实退出码

| 命令 | exit | 结果 |
|---|---|---|
| `pytest apps/api -p no:cacheprovider --tb=short -o addopts="" -q` | **0** | **321 passed**（0 failed / 0 skipped / 16.86s） |
| `ruff check apps/api` | **0** | All checks passed |
| `ruff format --check`（本轮 7 个 py） | **0** | 7 files already formatted |
| `uv lock --check` | **0** | 46 packages |
| `alembic check`（在 `apps/api/`） | **0** | No new upgrade operations detected |
| `git diff --check` | **0** | 无输出 |

数量对账：**272 + 46（test_auth_api）+ 3（test_config）= 321**。

### 6.2 新增 46 项的分布（`test_auth_api.py`）

| 主题 | 项数 |
|---|---|
| 注册成功路径（201 / 响应体字段 / Cookie 六个属性 / 三表同事务 / 令牌摘要与 Cookie 对应） | 1 |
| 邮箱规范化、`display_name` 归一（参数化 5 + 显式 null + schema 层直测 + 规范化落库） | 8 |
| 输入边界（未声明字段 ×4、口令策略、422 信封、非法邮箱 ×6、超长邮箱、超长名字、非 JSON） | 15 |
| `Origin`（缺失、白名单外 ×4、登录缺失） | 6 |
| 重复注册 409（API 层）+ **真提交层无孤儿行** + 约束名判定 | 3 |
| 登录（200 + 新会话、大小写、未声明字段 ×3） | 5 |
| 防枚举（A1–A4 同形、`dummy_verify`、`verify_password`、失败不建会话） | 4 |
| 日志脱敏（含阳性对照） | 1 |
| Cookie 名派生、OpenAPI 范围、无数据库时 503 | 3 |

合计 **46**（`pytest --collect-only` 实测）。

### 6.3 变异实验：10/10 KILLED

只跑绿不算证据。对被测代码注入 10 个变异，逐个确认被哪条用例抓住，每次注入后按原文还原
（4 个文件 md5 一致：`e758ae79…` / `0224b7f7…` / `34e7ab06…` / `a65c7b2f…`）。

| 变异 | 结果 | 抓获者 |
|---|---|---|
| M1 注册不规范化邮箱 | KILLED | `test_register_normalizes_email_before_persisting` |
| M2 409 改按 SQLSTATE `23505` 判 | KILLED | `duplicate_registration_returns_409_without_cookie`、`…leaves_no_orphan_user_row` |
| M3 唯一冲突后不回滚 | KILLED | `…leaves_no_orphan_user_row` |
| M4 邮箱不存在时不走 `dummy_verify` | KILLED | `test_login_calls_dummy_verify_exactly_once_for_unknown_email` |
| M5 两条失败路径用不同文案 | KILLED | `test_login_failure_paths_are_indistinguishable` |
| M6 `Origin` 只判存在、不判白名单 | KILLED | `test_register_with_foreign_origin_is_403` ×3 |
| M7 Cookie 丢掉 `HttpOnly` | KILLED | 注册/登录两个 Cookie 用例 |
| M8 Cookie 不发 `Max-Age` | KILLED | 同上 |
| M9 注册 schema 允许额外字段 | KILLED | `test_register_rejects_undeclared_fields` ×4 |
| M10 `display_name` 不去空白 | **首轮 SURVIVED** → 补用例后 KILLED | `test_register_schema_strips_display_name_before_length_check` |

**M10 的存活是这轮唯一一次"测试没守住"**：`display_name` 的空白归一在 schema 与 service
各做了一次，删掉 schema 那层时 service 兜住了，HTTP 层用例照样全绿。结论不是"删掉重复代码"，
而是"这一层没有直接测试" —— 补了一条直接构造 `RegisterRequest` 的用例，把"长度按去空白后算"
这条语义钉住。这类缺口只有变异实验能发现。

### 6.4 "409 且无孤儿行"为什么需要两层

`db_session` 夹具绑在一个**最终 rollback** 的外层事务上，而 `auth_service` 的 `db.rollback()`
会把整个外层事务一起撤掉 —— 于是"失败前后 `users` 行数不变"退化成恒真（什么都清空了）。
因此另起一个**真提交**的 Session（`commit_session` 夹具，自建引擎、`NullPool`）：

1. 真提交一次注册 → 记下 `users` / `sessions` 行数；
2. 同邮箱再注册 → 断言 409；
3. 断言行数**一个没变**（这一步才是"没有孤儿行"的证据）；
4. `finally` 里按邮箱找回 `user_id` 并 `DELETE`（`ON DELETE CASCADE` 带走身份与会话），
   再真提交 —— 开发库零残留。

变异 M3（删掉 `db.rollback()`）正是被这一步抓住的。

---

## 7. 日志与脱敏

`caplog` 抓全量日志，先做**阳性对照**再断言不存在（否则"抓不到日志"会伪装成"没有泄漏"）：

- 阳性：`"account registered"`、`"login failed"` 必须出现；
- 负向：明文口令、43 字符原始令牌、**完整邮箱**、邮箱本地部分均不得出现。

登录失败只记 `reason`（`unknown_email` / `bad_password`）与**邮箱 SHA-256 前 8 位**
（`§12.1` 的写法），足够串起同一账号的失败，又不足以还原邮箱。

---

## 8. 两处既有测试的必要改动（必须知会）

`test_items_api.py::test_no_identity_in_production` 与
`test_user_context.py::test_production_request_is_rejected` 都在请求期把 `APP_ENV` 设成
`production`，而 `resolve_user_context` 每次请求都会构造 `Settings()` —— 新的生产 Cookie 守卫
让这两个用例直接 `ValidationError` 失败。

处理：各加一行 `monkeypatch.setenv("COOKIE_SECURE", "true")`，**断言一条没改**
（仍然测"生产环境没有身份 → 401"）。这不是"改测试求绿"，而是把环境补成**合法**的生产配置：
按 D24，`production + cookie_secure=false` 本来就不该启动成功。守卫本身另有 3 条专门用例守住。

---

## 9. Git 状态

- **未提交、未推送**：本轮提示词只要求"写 `state.txt`（ROUND=13）后暂停等审核"，
  未授予提交权限。`HEAD` 仍是 `2990624`，ahead 16 / behind 0。
- 工作区实测（`git status --short`）：
  - `M` **6 个**：本轮 5 个（`router.py` / `config.py` / `test_config.py` / `test_items_api.py` /
    `test_user_context.py`）+ `docs/design/phase3-auth-design.md`（+176/−50，D-A～D-H 那轮的**既有**未提交改动，
    **本轮未碰**）；
  - `??` **5 个新 py**（`api/cookies.py`、`routes/auth.py`、`schemas/auth.py`、`services/auth_service.py`、
    `tests/test_auth_api.py`）+ 11 份报告（原有 10 份 + 本轮 1 份）+ `docs/reports/audit/`；
  - 暂存区**空**。

---

## 10. 遗留与待裁决

| # | 事项 | 严重度 | 说明 |
|---|---|---|---|
| **A** | 设计文档 §20 仍写"T4 未启动" | **P1（文档与代码不一致）** | 本轮范围不含文档修订（上一轮刚做过文档收口，不宜再自行改）。建议单开一轮把 §20 的 T4 行改为"已完成"，并补 §18.8 的落地记录。**未擅自改** |
| **B** | 登录成功时**未**按 `needs_rehash` 升级哈希 | P2 | `verify_password` 会返回 `needs_rehash`，本实现忽略了。参数升级路径按 §8 属"登录成功后重算"；但那要写 `secret_hash`，属于登录事务里的第二次写，**未获批准前不加**。已留 `_needs_rehash` 变量与注释 |
| **C** | 时序等时**没有**计时断言 | P2 | 本轮只证明"两条路径各恰好一次 Argon2 运算"（结构等时）。真正的耗时统计属 §10.3 的 E1/E2，归 T5 |
| **D** | `Origin` 校验是 `auth.py` 里的局部依赖 | P2 | 按 D25，T8a 要抽取为通用 `require_origin` 且**行为逐字不变**；抽取时不要顺手改错误码或白名单来源 |
| **E** | 仓库有 3 处既有 `ruff format` 欠账 | P2 | `config.py`（HEAD 就不合格，2 处）、`test_items_api.py`（HEAD 就不合格，2 处）。本轮**只格式化自己新建/改动的行**，没有全仓格式化 |
| **F** | `token_hash` 32 字节仅应用层保证 | P2 | T3 遗留，未变（无 `octet_length` CHECK） |
| **G** | D20 仍未裁决 | 阻塞 T7 | 与本轮无关：T4 只调 `issue` / 纯读的 `resolve`，不碰 `renew`、不写 `last_seen_at`、不写 `revoked_at` |

---

## 11. 声明

未修改任何迁移、未执行任何 DDL、未修改依赖与 `uv.lock`、未读写 `.env`、未提交、未推送。
未实现 T5–T10 的任何功能（无 CSRF、无限流、无信号量、无续期接线、无 `/auth/me`）。
所有验证结果均来自本轮实际执行，未删除或放宽任何既有断言（既有测试的两处改动只增加了
一行环境变量，断言原文未动）。
