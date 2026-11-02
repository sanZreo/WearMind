# ROUND 3 —— T1 硬前置代码缺陷修复（S2/S3 已做，S1/S4 待决策）

- 日期：2026-10-25
- 本轮起点 `HEAD`：`06726f8`（ahead=4 / behind=0）
- 本轮终点 `HEAD`：`2657b90`（ahead=6 / behind=0，**未推送**）
- 范围：`errors.py` 代码改动 1 处 + 回归测试 1 个文件 + 设计文档 1 份；**未引入 argon2、未建迁移、未改 `.env`**

---

## 1. 结论摘要

| 项 | 结果 |
|---|---|
| **S1** 续期 UPDATE 被回滚 | ⏸ **仅出 A/B 方案对比，未写一行实现**（等用户裁决，见 §3） |
| **S2** `AppError` 支持 headers | ✅ 已完成，先红后绿，证据见 §4 |
| **S3** 一致性断言改为可实现形式 | ✅ 已完成（仅文档），并指出审核原文一句不可实现，见 §5 |
| **S4** `auth_mode` 拆分 | ✅ 已出方案（仅文档），未改代码，见 §6 |
| 后端测试 | ✅ **107 passed in 8.64s**，exit=0（原 104 + 新增 3） |
| `ruff check` | ✅ **All checks passed!**，exit=0 |
| `ruff format --check` | ⚠️ `7 files would be reformatted, 34 files already formatted`（原 8/32，本次顺带修好 1 个、新增 1 个已格式化文件） |
| 是否有 `git add -A` / `.` | ❌ 没有，两次都显式路径 |
| 是否 push / amend / reset / rebase / force | ❌ 全部没有 |

---

## 2. 本轮改动清单

| 文件 | 变更 | 提交 |
|---|---|---|
| `apps/api/app/core/errors.py` | +14 / −2：`AppError` 加 `headers`；处理器透传 | `4ca42c1` |
| `apps/api/tests/test_error_headers.py` | 新建 68 行，3 个用例 | `4ca42c1` |
| `docs/design/phase3-auth-design.md` | +40 / −6：§10 表、§10.5 新增、§13.3、§16.1、§17 | `2657b90` |
| `docs/reports/2026-10-25-phase3-t1-prereq-fixes.md` | 新建（本文件，**未提交**） | — |

**没有改**：`config.py`、`deps.py`、`health.py`、`identity.py`、`main.py`、`user_context.py`、任何迁移、任何 `.env`、`pyproject.toml`、`uv.lock`。

---

## 3. S1 —— 续期 UPDATE 被静默回滚（**待你裁决，未实现**）

### 3.1 问题复述（基于代码事实）

`apps/api/app/api/deps.py::get_db_session` 的形状是：

```python
session = get_session_factory()()
try:
    yield session
finally:
    session.close()          # 只关，从不 commit
```

`Session.close()` 对**未提交**的事务等价于 rollback。因此解析阶段发出的
`UPDATE sessions SET last_seen_at = now()` 会在请求结束被静默丢弃；
如果此时响应里已经带了 `Set-Cookie`（浏览器把过期时间往后推了），
就出现"服务端认为会话已过期、浏览器还在送"的反向不一致 —— 设计文档自己把它判为**真空洞**。

### 3.2 一个必须先说清的点：**别把 `commit()` 塞进 `finally`**

最省事的写法是在 `finally` 里 `session.commit()`。**这是错的**：`finally` 在路由抛异常时也会执行，
于是"路由写到一半就失败"的半成品数据会被提交，用户看到 500 但数据已经变了。两种方案都必须避开这条。

### 3.3 A/B 对比

| 对比维度 | **A) 依赖层条件式 commit** | **B) 独立短事务** |
|---|---|---|
| 具体形态 | 在 `resolve_user_context` 内，条件 UPDATE 命中（`rowcount==1`）后立即 `session.commit()`，再把"要发 Set-Cookie"的事实交给上层 | 用 `get_engine().begin()` 开**另一条连接**执行同一条条件 UPDATE，与请求 Session 无关 |
| **失败模式** | commit 抛错时**仍在解析阶段、路由未执行**：直接返回 500/503，**不会发出 `Set-Cookie`**，顺序天然安全。反过来，若实现成"先发 Cookie 再 commit"就会重现真空洞 —— 纪律：**commit 成功是发 Cookie 的前置条件** | 独立事务失败时有两种选择，都不理想：① **降级继续** → 续期静默丢失，用户在第 7 天被踢，日志只有一个 WARNING；② **失败即 500** → 数据库抖动会拖垮本来能成功的**读**请求，可用性下降 |
| **与请求主事务的关系** | 同一 Session、同一连接。续期提交后主请求在**新事务**里继续，互不干扰；**但**解析阶段挂在 session 上的任何其他待提交变更会被一起提交（隐性耦合，见 §3.5 触发条件） | 完全独立。主事务回滚不影响续期（这是 B 的真正价值：即使路由抛错回滚，"用户确实来过"仍成立），反之亦然 |
| **并发影响** | 条件 UPDATE 带 `WHERE last_seen_at < now() - 5min`，命中 1 行、行锁；因为 **commit 被提前到解析阶段**，持锁时间只有"一条 UPDATE + commit"，比"拖到请求结束"短得多。并发 6 个请求里只有 1 个 `rowcount=1`，其余早退，不互相阻塞 | 每个请求**额外占用一条池连接**。现状 `pool_size=5 + max_overflow=5 = 10`，而"主连接 + 续期连接"每请求 2 条 → **并发 6 个请求就要 12 条，直接撞池上限**，`QueuePool` 会排队甚至超时。这是 B 在小配置下最实际的代价 |
| **对现有 104 项测试的影响** | **零影响**（现在还没有任何代码在解析阶段写库，A 今天等价 no-op）。将来：测试把 `get_db_session` 覆盖成事务内 Session，`commit()` 退化为 SAVEPOINT 释放，外层统一 rollback → 仍然零污染 | **有真实成本**：`conftest._clean_env` 特意把 `DATABASE_URL` **置空**（为了验证降级路径），而 B 调 `get_engine()` 会直接 `RuntimeError` → 现有测试环境下**炸给你看**。即使改成注入 engine，独立连接是**真提交**，测试的事务回滚隔离**失效**，会污染开发库 |
| **测试写法（如何断言"续期真的落库"）** | 用假时钟 + 现有的 `db_session`：① 第 2 次请求后 `last_seen_at` 前移；② `rowcount=0` 时**必须没有** `Set-Cookie`；③ 想验证"跨连接可见"再加一条用**独立 Engine** 的集成用例（S6 已指出并发用例同样需要独立 Engine） | 必须先把续期执行器做成**可注入接缝**，否则测试没法既断言"提交了"又不污染库：① spy 断言"被调用 + 参数正确"；② 真实实现单独用独立 Engine 在事务内测；③ 每个用例结束要显式清理真实会话行 |
| **实现复杂度** | **低**：约 10 行（一个 `commit()` + 顺序约束 + docstring + 一条"解析阶段禁止其他写入"的测试） | **中高**：新增 writer 抽象 / 依赖注入接缝 / 连接生命周期管理 / 测试双路径（spy + 集成），且要重新设计连接池预算 |

### 3.4 我的推荐：**A**，理由按权重排序

1. **顺序正确性是结构保证的，不靠自觉**。续期在路由之前，commit 又在"决定发不发 Cookie"之前 —— 只要保持这个顺序，"发了 Cookie 但库没更新"在物理上不可能发生。B 若选"降级继续"，恰恰会留下这个窗口（Cookie 发了、库没写）。
2. **不吃第二份连接**。B 让单请求连接数翻倍，在当前 10 条连接池下并发 6 就会排队；这不是理论问题，是 `pool_size=5/max_overflow=5` 的算术。
3. **测试隔离模型现成**。A 完全兼容 Phase 2 建立的外层事务 + SAVEPOINT 方案；B 要么在测试里炸（`DATABASE_URL` 被置空），要么绕开隔离去真写库。
4. **与现有架构一致**。仓储层每个写操作自己 `commit()` 并被 docstring 明确"一次操作一个工作单元"；A 是同一原则在解析层的延伸。

### 3.5 A 的真实弱点，以及什么时候该换成 B（请一并裁决）

A 把"解析阶段的写入"和"续期"绑在同一个 commit 上。当前解析阶段只有这一处写入，所以可控。
但如果将来出现**第二个**解析阶段的写入 —— 例如"登录失败计数"、"last_used_ip"、"session 设备信息回填" ——
那个写入会跟着续期一起被提交，commit 的边界就不再是"只提交续期"。**一旦出现第二个写入，就该换 B。**
建议把这个触发条件写进 T3 的注释，而不是写进文档深处。

### 3.6 顺带排除一个看起来更优雅的选项 C

"把续期丢进 `BackgroundTask` / 响应后执行"听上去最不打扰主流程，但**响应已经发出、`Set-Cookie` 已经下发**之后再去写库，写失败就精确复现真空洞，且无法补救（客户端已经拿着新过期时间的 Cookie）。**不推荐**。

### 3.7 为什么我不自己选

这不是"哪个更好"的偏好问题，而是**事务边界归属**问题：它决定"谁负责在哪个时刻提交"这条长期约定，
一旦定错，T3（会话服务）与 T7（身份接入）都要返工。按你的规则「需要用户决策的停下来问」，此处停下。

> **S1 待用户决策，未实现。** 你回 A 或 B 之后我再动代码。

---

## 4. S2 —— `AppError` 支持 headers（已完成）

### 4.1 改了什么

```diff
 class AppError(Exception):
-    """业务异常基类。抛出它即可得到结构化的错误响应。"""
+    """业务异常基类。抛出它即可得到结构化的错误响应。
+
+    `headers` 用于让某一类错误附带必须随响应下发的头。当前唯一的使用场景是
+    401：会话 Cookie 是 `HttpOnly`，前端删不掉，只能由服务端在 401 上下发
+    `Set-Cookie: ...; Max-Age=0` 来清除。默认 `None`，因此现有调用无需改动。
+    """
@@
         code: str | None = None,
         status_code: int | None = None,
+        headers: Mapping[str, str] | None = None,
     ) -> None:
         self.details = details
+        self.headers: Mapping[str, str] | None = headers
@@
-    return JSONResponse(status_code=exc.status_code, content=_body(exc.code, exc.message, exc.details))
+    return JSONResponse(
+        status_code=exc.status_code,
+        content=_body(exc.code, exc.message, exc.details),
+        headers=exc.headers,
+    )
```

三个刻意的设计选择：

| 选择 | 理由 |
|---|---|
| `headers` 是**关键字专用**（在 `*` 之后） | 现有调用全是 `AppError("msg", code=..., status_code=...)`，位置参数不受影响；将来也不会有人"顺手"把 headers 当地三个位置参数传进来 |
| 类型是 `Mapping[str, str]` 而非 `dict` | 调用方可以传 `MappingProxyType` 之类的只读映射，不必为了适配而复制 |
| `headers` 默认 `None` 并原样传 `JSONResponse(headers=None)` | `JSONResponse` 自身接受 `None`；不额外造 `{}`，避免"永远多一个空头集合"这种无意义差异 |

### 4.2 兼容性证明（不是"我觉得没问题"）

`grep` 全仓现有调用点，共 3 处，全部不带 `headers`、且 message 走位置参数：

```
apps/api/app/api/deps.py:38:            raise DatabaseUnavailable("数据库未配置（DATABASE_URL 为空）")
apps/api/app/api/v1/routes/items.py:30: return NotFoundError(_ITEM_NOT_FOUND_MESSAGE, code=_ITEM_NOT_FOUND_CODE)
apps/api/app/services/identity.py:54:   raise AuthenticationRequired()
```

新增参数只加在 `*` 之后 → 这 3 处一个字节都不用改。

### 4.3 先红后绿的实测证据（关键，请重点看这段）

**红**（改动前的 `AppError.__init__` 上跑新测试）：

```
$ .venv/Scripts/python.exe -m pytest apps/api/tests/test_error_headers.py -p no:cacheprovider --tb=short
  File "E:\WearMind\apps\api\tests\test_error_headers.py", line 33, in expired_session
    raise AuthenticationRequired(headers={"Set-Cookie": CLEAR_COOKIE})
TypeError: AppError.__init__() got an unexpected keyword argument 'headers'
=========================== short test summary info ===========================
FAILED apps/api/tests/test_error_headers.py::test_app_error_headers_reach_the_client
FAILED apps/api/tests/test_error_headers.py::test_app_error_headers_do_not_change_the_error_envelope
2 failed, 1 passed in 1.83s
```

**绿**（改动后，同一文件）：

```
$ .venv/Scripts/python.exe -m pytest apps/api/tests/test_error_headers.py -p no:cacheprovider --tb=short
...                                                                      [100%]
3 passed in 0.94s
```

第 3 个用例（`test_app_error_without_headers_injects_nothing`）在改动前**就是绿的** —— 它守的是"不传 headers 时不得凭空产生 `Set-Cookie`"，属于**防回归的基线断言**，不是凑数。3 个用例分工：

| 用例 | 守住什么 |
|---|---|
| `test_app_error_headers_reach_the_client` | 401 上的 `Set-Cookie` 真的能到客户端（原缺陷） |
| `test_app_error_headers_do_not_change_the_error_envelope` | 加了 headers 后信封仍是 `{code, message, details, request_id}`，`details` 仍为 `null` |
| `test_app_error_without_headers_injects_nothing` | 不传 headers 时一个额外头都不多，隐性行为变更会被这条挡住 |

### 4.4 顺手修掉的 format 欠账

`errors.py:94` 本来是 `ruff format --check` 报的 8 个未格式化文件之一（那行太长）。这次改这一行时直接按 format 结果写成多行，于是该文件退出欠账名单：**8 → 7**。`errors.py` 现在 `ruff format --check` 通过。**没有**对其它 7 个文件执行 `ruff format`（属路线图 §12 未决项）。

---

## 5. S3 —— 一致性断言（已完成，仅文档）

### 5.1 改了 4 处

| 位置 | 原文 | 现文 |
|---|---|---|
| §10 表「登录：邮箱不存在」 | **与密码错逐字节一致**（…、响应头） | **除 `request_id` 外逐字段相等**（…、其余响应头）；精确断言见 §10.5 |
| §10「实现要点」 | 「…结构已经统一…，**不需要改异常处理器**」 | 结构统一，**唯一例外是 `headers`**（401 清 Cookie），已改处理器（v3 修正） |
| §13.3 标题 + 脚注 | 「响应**逐字节**一致」 | 「响应**除 `request_id` 外逐字段一致**」，脚注指向 §10.5 |
| §16.1「登录有测试」 | 「与错误密码**响应体逐字节相同**」 | 「**除 `request_id` 外逐字段相等**（断言写法与排除项见 §10.5，**不要写"逐字节相同"** —— 那必然红灯）」 |

### 5.2 新增 §10.5：把"怎么断言"写死

核心是 A1–A5 五条（正文有表），要点：

- **A2**：两次响应的 JSON **删掉 `error.request_id`** 后完全相等（含 `details` 为 `null` 这个事实）；
- **A3**：信封结构 `{code, message, details, request_id}` 不许变；
- **A4**：**同一请求内三处一致** —— `error.request_id` == 响应头 `X-Request-ID` == 该请求日志里的 `request_id`（`RequestContextMiddleware` 现状已经这么写响应头）；
- **A5**：**排除项**：`request_id`、`Date`、`Content-Length`、`X-Request-ID`、`Set-Cookie`。

### 5.3 必须指出：审核原文里有一句按字面无法实现

原文要求写「**除 `request_id` 外逐字段相等；两条路径在同一请求内共用同一个 `request_id`**」。

前半句正确且已照写。**后半句按字面不可实现**：两条登录路径（错误密码 / 不存在邮箱）是**两次独立请求**，
`request_id` 由中间件**每请求**生成，结构上不可能"共用同一个"。如果真按字面写进测试，
就会出现"为了让两条请求共享 request_id 而手工塞同一个 `X-Request-ID`"这种**为测试而测试**的写法
（该头客户端可任意伪造，只用于串联日志，**不是安全边界**）。

我按它的**实际语义**落地为 A4：**一次请求内**响应体、响应头、日志三处的 `request_id` 必须是同一个值。
如果你确实要"跨请求可比"，正确做法是测试显式发相同 `X-Request-ID`，并在文档里注明**生产不依赖**。
这一条已写进 §10.5，请确认这个解释符合你的本意。

---

## 6. S4 —— `auth_mode` 拆分方案（**只出方案，未改代码**）

### 6.1 冲突是怎么来的

| 事实 | 出处 |
|---|---|
| `Settings.auth_mode` 是 **property**，返回 `development_identity` / `unauthenticated` **两值**，只取决于 `development_identity_allowed`（= 环境 + 开关 + public_id 三条件） | `app/core/config.py:152` |
| `/health` 通过 `identity_debug_info(settings)` 输出 `auth_mode`，**没有请求上下文**（`health.py:75`） | 实测 |
| T7 却写着「`auth_mode` 三值」（第三个是 `session`） | 设计文档 T7 行 |
| §17 又写着 `config.py ❌ 不改` | 设计文档 §17 |

`session` 是**每请求**才知道的事实（有没有 Cookie、Cookie 是否有效），
而 `auth_mode` 是**进程级**配置视图。**把请求级事实塞进进程级字段是范畴错误** —— 不是"补个分支"能解决的。

### 6.2 拆分后的两个概念（名字必须分开）

| 概念 | 值 | 从哪来 | 出现在哪 | 回答什么问题 |
|---|---|---|---|---|
| **进程级 `auth_mode`**（保留，仍两值） | `development_identity` / `unauthenticated` | 配置（`Settings` property） | 启动日志、`/health.identity.auth_mode`、`safe_summary()` | 「**这个实例允许什么**身份来源」 |
| **请求级 `identity_source`**（已有载体） | `development_identity` / `authenticated` | 运行时解析结果 | `UserContext.origin`（**现有字段，无需新增**）、审计日志 | 「**这次请求**用的是哪种身份」 |

**关键发现：不需要新增枚举。** `UserOrigin` 已经有两个值（`app/core/user_context.py:25`）：
`development_identity` 与 `authenticated`。T7 里会话分支只要构造
`UserContext(..., origin=UserOrigin.authenticated, session_id=...)` 即可，
`identity_source` 就是 `ctx.origin` —— **零新增类型**。所以"三值 auth_mode"这条需求本身就是多余的。

### 6.3 需要改动的具体位置

| # | 位置 | 改什么 | 本轮是否改 |
|---|---|---|---|
| 1 | `app/core/config.py::auth_mode` | **保持两值**，不新增 `session`；只在 docstring 明确"进程级，不表示单次请求的身份来源" | ❌ 未改（等确认） |
| 2 | `app/core/user_context.py::UserOrigin` | **不用改**（`authenticated` 已存在）；T7 只加 `session_id` 字段 | ❌ 未改 |
| 3 | `app/services/identity.py::identity_debug_info` | 保持输出进程级 `auth_mode`；**不要**往里加 `session` | ❌ 未改 |
| 4 | `app/api/v1/routes/health.py:75` | **不用改**（继续输出进程级） | ❌ 未改 |
| 5 | 审计日志（T9） | 新增字段 `identity_source`，取值来自 `ctx.origin`；日志里同时保留进程级 `auth_mode` 便于对照 | ❌ 未做（T9 范围） |
| 6 | 设计文档 **T7 行** | 「`auth_mode` 三值」→「进程级 `auth_mode` 保持两值；请求级来源记入 `UserContext.origin`（T7 起会出现 `authenticated`），审计日志输出 `identity_source`」 | ❌ 未改（等确认） |
| 7 | 设计文档 **§17** `config.py` 行 | 现写「❌ 不改，保留，补测试」→ 补一句「`auth_mode` 仍两值，**不得**为展示 `session` 而改造它」 | ❌ 未改（等确认） |
| 8 | 设计文档 **§13.2 矩阵** | 无需改（矩阵按环境/凭据分，本来就是进程级 + 请求级混排，已在行内区分） | — |
| 9 | 测试 | `/health.identity.auth_mode` 继续断言两值（`test_health_reports_identity_mode_honestly` 已在守）；将来新增「带会话请求的审计日志 `identity_source=authenticated`」「401 不产生 `identity_source`」 | ❌ 未做（T7/T9） |

### 6.4 建议的 T7 措辞（可直接替换）

> T7 身份接入：`resolve_user_context` 签名改为可访问 `Request`；Cookie 名按 `COOKIE_NAME_PREFIX` **只认当前环境一个**；
> **先会话、后开发身份**（仅"无 Cookie"时回落）；`UserContext` 增可选 `session_id`，会话分支用
> `origin=UserOrigin.authenticated`；**进程级 `auth_mode` 保持两值不动**（`session` 不是进程级事实，
> 它是单请求的 `ctx.origin`）；审计日志新增 `identity_source`。

**未确认前不改代码。** 你点头后我只改文档 2 行（#6 #7），代码留到 T7 一起动。

---

## 7. 实际执行的命令（按时间顺序）

```bash
git rev-parse HEAD                                              # → 06726f8...（起点）
git status --porcelain=v1 --untracked-files=all                 # → 2 条未跟踪报告
# ---- 新建测试（先写测试，此时实现还没动）----
.venv/Scripts/python.exe -m pytest apps/api/tests/test_error_headers.py -p no:cacheprovider --tb=short
                                                                # → 2 failed, 1 passed（TypeError: unexpected keyword 'headers'）
# ---- 改 apps/api/app/core/errors.py（AppError.headers + 处理器透传）----
.venv/Scripts/python.exe -m pytest apps/api/tests/test_error_headers.py -p no:cacheprovider --tb=short
                                                                # → 3 passed in 0.94s
.venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=short
                                                                # → 107 passed in 9.74s
.venv/Scripts/python.exe -m ruff check apps/api                 # → I001 import 顺序（新测试文件）
.venv/Scripts/python.exe -m ruff format --check apps/api/tests/test_error_headers.py apps/api/app/core/errors.py
                                                                # → errors.py 需格式化（空行多一行）
# 修 import 顺序 + 去掉多余空行
.venv/Scripts/python.exe -m ruff check apps/api                 # → All checks passed!
.venv/Scripts/python.exe -m ruff format --check <两文件>         # → 2 files already formatted
.venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=short
                                                                # → 107 passed in 10.55s
# ---- 改设计文档（§10 / §10.5 / §13.3 / §16.1 / §17）----
git status --porcelain=v1 --untracked-files=all                 # → 2 M + 3 ??
git diff --check                                                # → 无输出
git diff -- apps/api/app/core/errors.py                         # 完整看过
git diff -- docs/design/phase3-auth-design.md                    # 完整看过
git add -- apps/api/app/core/errors.py apps/api/tests/test_error_headers.py
git diff --cached --name-only                                   # → 仅这 2 个
git commit -m "fix(api): let AppError carry response headers"    # → 4ca42c1
git add -- docs/design/phase3-auth-design.md
git diff --cached --name-only                                   # → 仅该文件
git commit -m "docs: make login-failure assertions implementable and fix errors.py scope"  # → 2657b90
# ---- 提交后复核 ----
.venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=short   # → 107 passed in 8.64s, exit=0
.venv/Scripts/python.exe -m ruff check apps/api                 # → All checks passed!
.venv/Scripts/python.exe -m ruff format --check apps/api        # → 7 files would be reformatted, 34 files already formatted
git status --porcelain=v1 --untracked-files=all                 # → 仅 2 条未跟踪报告
git rev-list --left-right --count origin/main...HEAD            # → 0	6
```

---

## 8. 测试与静态检查原始输出（提交后，最终状态）

```
$ .venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=short
........................................................................ [ 67%]
...................................                                      [100%]
107 passed in 8.64s
exit=0
```

```
$ .venv/Scripts/python.exe -m ruff check apps/api
All checks passed!
exit=0
```

```
$ .venv/Scripts/python.exe -m ruff format --check apps/api
7 files would be reformatted, 34 files already formatted
exit=1
```

- 用例数 **107** = 原 104 + 新增 3，**一个都没少、没有一个被改成 skip**。
- 与 ROUND 2 的 104 相比净增 3，全部来自 `test_error_headers.py`。
- `ruff format --check` 仍有 7 个文件待格式化 —— 与 M-2 记录的"8 个"相比少了 1，因为 `errors.py` 本次顺带修好；新增的测试文件本身是格式化的，故"已格式化"从 32 变 34。
- **未执行** `ruff format`（真改写），理由同上：属 §12 未决项，会改 7 个与本次无关的文件。

---

## 9. 提交

| SHA | 标题 | 文件 | 行数 |
|---|---|---|---|
| `4ca42c15320b952b0aeaeae75876bec35e74b9c6` | `fix(api): let AppError carry response headers` | `apps/api/app/core/errors.py`、`apps/api/tests/test_error_headers.py` | +82 / −2 |
| `2657b900d92a1ed3ca96176a0d11d78dbe36698d` | `docs: make login-failure assertions implementable and fix errors.py scope` | `docs/design/phase3-auth-design.md` | +40 / −6 |

- `origin/main` 仍为 `d6d9e98`，**ahead=6 / behind=0**，未推送。
- 代码与文档**分两个提交**：改代码那个只含代码+测试，审代码时不必在 diff 里翻文档。

---

## 10. 未执行的操作（逐项声明）

- ❌ `git push` / `git fetch` / `git pull`
- ❌ `git reset` / `git rebase` / `git merge` / `git revert` / `git cherry-pick` / `git clean`
- ❌ `git commit --amend` / 任何历史重写 / `--force` / `--force-with-lease`
- ❌ `git add -A` / `git add .`（两次都是显式路径）
- ❌ 安装或升级任何依赖（`argon2-cffi` **仍未安装**）
- ❌ 创建迁移 / 建表 / 改库结构 / 执行 `alembic`
- ❌ 修改 `.env`、`.env.example`、`pyproject.toml`、`uv.lock`、`.gitignore`
- ❌ 读取或输出任何 `.env` 真实值、密码、令牌、私钥
- ❌ 修改 `.workbuddy/handoff/` 下除 `state.txt` 之外的任何文件（`review.md`、`AUDIT_LOG.md`、`PROTOCOL.md` 均未动）
- ❌ 把本报告纳入任何提交（保持未跟踪）
- ❌ 执行 **S1** 的任何实现代码（等裁决）
- ❌ 执行 **S4** 的任何代码改动（等确认）

---

## 11. 过程性、事后不可复现的断言

| 断言 | 为何不可复现 |
|---|---|
| 「先跑测试看到红，再改实现」 | 时序动作，无日志。**部分可证**：`4ca42c1` 的 tree 里测试与实现同时存在，把实现回退掉重跑可复现红（下条给出做法），但"我当时的顺序"本身不可证 |
| `ruff check` 中间那次 I001 报错 | 已修掉，当前文件不再触发；只能靠本报告记录 |
| 「`git add` 之前完整看过 diff」 | 时序动作，无痕迹 |
| `git diff --check` 当时无空白错误 | 只对运行时刻有效 |
| `107 passed in 8.64s` | 绑定当时工作区与真实开发库状态；耗时每次不同（本轮另两次为 9.74s / 10.55s） |
| 时间戳 | 取自本机时钟，无外部校验 |

**可复现的结果层证据**：两个提交 SHA、`git show --stat`、`git rev-list` 计数、`git status` 未跟踪列表、
以及"把 `errors.py` 的 `headers` 参数删掉后 `test_error_headers.py` 必然 2 红"这一**可重放实验**（做法：临时回退该文件再跑，本文 §4.3 已给出当时的原始报错文本）。

---

## 12. T1 前置条件更新

| # | 条件 | ROUND 2 状态 | 现在 |
|---|---|---|---|
| 1 | 续期 UPDATE 被回滚（S1） | ❌ 未解决 | ⏸ **待裁决 A/B**（方案已给，§3） |
| 2 | `AppError` 支持 headers（S2） | ❌ 未解决 | ✅ **已解决**（`4ca42c1`，附 3 个回归用例） |
| 3 | 一致性断言可实现（S3） | ❌ 未解决 | ✅ **已解决**（§10.5 给出 A1–A5 与排除项） |
| 4 | `auth_mode` 拆分（S4） | ❌ 未解决 | 🟡 **方案已给**，待你确认后改 2 行文档（§6） |
| 5 | 环境矩阵补 staging 行、注明无 `test`（ROUND 2 报告 §9.5） | ❌ 未解决 | ❌ 仍未做（不在本轮范围） |
| 6 | §9.6 规则 2 加「已解析出会话」限定（ROUND 2 报告） | ❌ 未解决 | ❌ 仍未做（不在本轮范围） |
| 7 | 旧复审报告状态更正（ROUND 2 报告 §9.7） | ❌ 未解决 | ❌ 仍未做（需授权） |
| 8 | 是否推送当前 ahead=6 | ⏸ 待授权 | ⏸ 仍待授权 |
| 9 | 确认 Phase 3 按单实例单 worker 验收 | ⏸ 待确认 | ⏸ 仍待确认 |
| 10 | `argon2-cffi` + 实测 Argon2id 耗时定参 | 未开始 | 未开始（**本轮未引入**） |

**结论：T1 仍不能开工**，卡在 #1（S1 裁决）。#2/#3 已不再阻塞。

---

## 13. 需要你回复的三件事

1. **S1 选 A 还是 B**（我推荐 A，理由 §3.4；A 的失效触发条件见 §3.5，建议一并认可）。
2. **S4 是否按 §6.3 的 #6/#7 改那 2 行文档**（只在文档里把"三值"改掉，代码留到 T7）。
3. **§5.3 的解释是否接受**（"两条路径共用同一个 request_id"按字面不可实现，我按"同一请求内三处一致"落地）。
