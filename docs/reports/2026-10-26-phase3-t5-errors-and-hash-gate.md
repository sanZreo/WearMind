# Phase 3 / T5：统一错误类 + 哈希并发闸门 + 修 `Max-Age`（Round 17）

- 日期：2026-10-26
- 依据：§15 的 T5 行、§8.3（D11）、§10 / §10.5、§9.1
- 范围：四件事（错误类抽取 / CSRF 限流类定义 / 哈希并发闸门 / 修 `Max-Age`）

## 1. 基线

| 项 | 实测值 |
|---|---|
| 分支 | `main` |
| HEAD | `2990624491a3969da6fba80b445f6c6a9a2d320c`（未变） |
| ahead / behind | 16 / 0（`origin/main = d6d9e98`） |
| 暂存区 | 空 |
| 测试 | **354 passed**（321 基线 + 33 新增），exit 0，21.93s |
| `ruff check` | `All checks passed!`，exit 0 |
| `uv lock --check` | exit 0（未动依赖） |
| `git diff --check` | exit 0 |

> `ruff format --check apps/api`（全目录）报 6 个文件需重排：`middleware.py`、`db/session.py`、`main.py`、`item_repository.py`、迁移 `6efff137cb6c`、`test_items_api.py`。**全部是历史文件**，与本轮无关（沿用的约定是"只格式化本轮文件"）。本轮改动的 10 个文件 `ruff format --check` 全部 `already formatted`。

## 2. 四件事的实现

### 2.1 错误类抽取（`app/core/errors.py`，+85 行）

| 类 | status | code | message |
|---|---|---|---|
| `InvalidCredentials` | 401 | `invalid_credentials` | 邮箱或密码不正确 |
| `EmailTaken` | 409 | `email_taken` | 该邮箱已注册 |
| `OriginNotAllowed` | 403 | `origin_not_allowed` | 请求来源不被允许 |

三处内联改为类：

- `auth_service.py`：删除 `EMAIL_TAKEN_CODE/MESSAGE/STATUS` 与 `INVALID_CREDENTIALS_CODE/MESSAGE/STATUS` 六个常量；`raise AppError(...)` → `raise EmailTaken() from exc`；`_invalid_credentials()` 改为返回 `InvalidCredentials()`（保留这个函数而不是三处直接 `raise`，因为它是"两条失败路径共用同一构造点"的落点）。`EMAIL_TAKEN_CONSTRAINT` **保留**（那是约束名，不是错误码）。
- `routes/auth.py`：删除 `ORIGIN_DENIED_CODE/MESSAGE`；`raise AppError(...)` → `raise OriginNotAllowed()`；`status` 仍用于 `HTTP_201_CREATED`。

`message` 三个值逐字照抄，未做任何"顺带优化"。

### 2.2 CSRF / 限流错误类（只定义，无逻辑）

`CsrfTokenMissing`(403) / `CsrfTokenInvalid`(403) / `CsrfTokenExpired`(403) / `TooManyAttempts`(429)。

`TooManyAttempts` 带一个可选的 `retry_after` 参数，只负责把 §10 要求的 `Retry-After` 头挂上去（`headers={"Retry-After": "30"}`），**不计算**该是多少——计数与退避都在 T6。本轮没有任何代码抛出这四个类。

### 2.3 哈希并发闸门（D11）

**配置**（`core/config.py`）：`auth_hash_concurrency: int = 4`，配 `field_validator` 做 `1 ≤ N ≤ 4` 的构造期校验，越界抛 `ValueError`（pydantic 包成 `ValidationError`）。上下界写成模块常量 `AUTH_HASH_CONCURRENCY_MIN/MAX`，并在注释里写明"这是实测的资源边界，不是调优参数"。

**闸门**（`core/security.py`）：

- `threading.BoundedSemaphore`，**不是** `asyncio.Semaphore`。Argon2 是同步 CPU/内存密集调用，这里没有任何 `await` 点；套 `asyncio.Semaphore` 会让事件循环在哈希期间整段阻塞，限制形同不存在。
- 懒建单例（双检锁）：首次哈希时读 `get_settings().auth_hash_concurrency` 并建闸；不在导入期建，避免"配置写错"表现为 import 崩掉。
- `reset_hash_gate()` 供配置重载与测试切换用（注释里写明"不要在请求处理中调用"）。
- 接线三处：`hash_password`、`verify_password`、`dummy_verify`。`needs_rehash()` 不接（只解析 PHC，微秒级，不占内存）；`validate_password()` 不接（纯字符串判断）。

**已知边界（写进代码注释）**：这是进程内限制。uvicorn 起 N 个 worker 就是 N × 上限，不构成全局并发控制——与 §11 的限流同一个假设，不假装更强。导入期那次 `_DUMMY_PHC` 计算**刻意不过闸门**：那时是单线程，没有并发可限。

### 2.4 修 `Max-Age`（`api/cookies.py`）

```python
def session_cookie_max_age(issued: IssuedSession, *, now: datetime | None = None) -> int:
    current = now or datetime.now(UTC)
    remaining = int((issued.absolute_expires_at - current).total_seconds())
    return max(0, min(_IDLE_CAP_SECONDS, remaining))
```

从 `- issued.issued_at` 改为 `- now`。docstring 把"为什么必须减 now"完整写下来了（差值恒 30 天 → `min()` 是装饰 → T7 续期会发出比会话更长的 Cookie）。`now` 可注入，使"绝对期只剩 2 天"这个状态能被直接断言。

## 3. 测试（+33 项）

| 文件 | 项数 | 覆盖 |
|---|---|---|
| `test_error_contract.py` | 12 | 三个抽取类的三要素**字面量**断言（不复用实现常量）；`_invalid_credentials()` 两条路径同型；四个新类的 status/code；`Retry-After` 仅在给了参数时出现；401/403/409 三种响应的 body 键集合恒为 `{code, message, details, request_id}` |
| `test_hash_concurrency.py` | 14 | 默认值 4；1–4 通过；0/5/-1/99 构造期失败；**三个入口各自**的峰值并发 ≤ 上限；上限为 1 时排队不失败且 `peak == 1`；`reset` 后按新配置重建容量 |
| `test_cookie_max_age.py` | 7 | 满额 = 604800；**只剩 2 天 = 172800**；已过期 = 0；不注入 `now` 时走真实时钟；小数秒向下取整；`min` 两侧各一侧生效 |

关键设计：并发用例在计数器加一之后 `sleep`，再进入真实 Argon2——只统计"调用次数"是看不出并发限制有没有生效的。同时断言 `peak >= 2`，否则"上限为 2、峰值 1"会让 `peak <= limit` 变成永远成立的假绿。

## 4. 变异实验（3/3 KILLED）

每处改动都配了能失败的用例。做法：临时改实现 → 跑对应测试文件 → 恢复并校验 sha256 逐字节相同。

| 变异 | 结果 | 被杀的用例 |
|---|---|---|
| **M1** `Max-Age` 退回 `- issued.issued_at` | exit 1，**5 项失败** | `test_max_age_shrinks_to_the_absolute_expiry_remaining`、`test_expired_session_yields_zero_not_negative`、`test_default_now_is_used_when_not_injected`、`test_missing_fractional_seconds_are_truncated_not_rounded_up`、`test_cap_is_whichever_is_smaller[remaining1]` |
| **M2** 闸门容量改成 1000（等价于"有配置没接线"） | exit 1，**5 项失败** | `test_peak_concurrency_never_exceeds_the_configured_limit[hash_password / verify_password / dummy_verify]`、`test_waiters_block_until_a_slot_frees_up`、`test_gate_is_rebuilt_when_the_limit_changes` |
| **M3** `EmailTaken.message` 改一个字 | exit 1，**1 项失败** | `test_extracted_errors_keep_the_t4_three_tuple[email_taken]` |

M1 在修复前的实现上就是红的——这正是"先红后绿"的证据。M2 证明闸门三个入口**都**真正接线（漏掉 `dummy_verify` 会让"不存在的邮箱"绕过并发限制）。

## 5. 未做的事（明确边界）

1. **CSRF 校验与限流逻辑**：只定义类，行为分别归 T8a / T6。
2. **T5 的其余验收项**：§15 的 T5 行还列了"E1/E2 的 spy 断言"与"§10.5 的 A1–A5"。T4 已把**行为**做到位（两条路径各恰好一次 Argon2、响应同形），本轮四件事未包含把它们升级成 spy 级断言——那属于独立的测试加固轮次。
3. **`auth_hash_concurrency` 未加入 `safe_summary()`**：它是非敏感配置，加进启动日志有排查价值，但不在本轮四件事内；`safe_summary` 是显式白名单，需要单独授权再加一行。
4. **设计文档未改**：本轮全为代码；§15 的 T5 行验收口径与 §20 的状态表留待你决定是否同步。

## 6. 声明

- 未 `commit`、未 `push`、未 `amend`、未 `reset`、未使用 `git add -A` / `git add .`，暂存区为空。
- 未建迁移、未改 `.env`、未改依赖。
- 未实现 CSRF 校验（T8a）、限流（T6）、T7 身份接入。
- `HEAD` 仍为 `2990624`；321 基线全绿，总数 321 → 354（+33）。
