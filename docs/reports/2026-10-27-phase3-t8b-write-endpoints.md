# Phase 3 / Round 22 —— T8b 三个写端点 + 登录清零修正 + 文档同步

日期：2026-10-27
HEAD：`2990624491a3969da6fba80b445f6c6a9a2d320c`（未变，**未提交**）
基线：457 passed → **476 passed**
范围：T8b（logout / DELETE sessions / password）、登录成功清零、设计文档五处同步

---

## 0. 基线与交付面

| 项 | 值 |
|---|---|
| 分支 / HEAD | `main` / `2990624`（未变）；`origin/main = d6d9e98`，ahead 16 |
| 暂存区 | **空**（未 `git add`） |
| pytest | **476 passed**，exit 0（457 + 19） |
| ruff | `All checks passed!`；本轮触及的 6 个文件 `format --check` 全部 `already formatted` |
| `git diff --check` | exit 0 |
| 设计文档 | 181197 → **188259** 字节，1562 → 1585 行（累计 +330/−69，含往轮未提交部分） |

本轮改动文件：

- 新增：`apps/api/tests/test_auth_write_endpoints.py`（382 行 / 19 项）
- 修改：`app/api/deps.py`、`app/api/cookies.py`、`app/api/v1/routes/auth.py`、`app/api/v1/schemas/auth.py`、`app/services/auth_service.py`、`tests/test_auth_api.py`、`tests/test_auth_sessions.py`、`tests/test_rate_limit_api.py`、`docs/design/phase3-auth-design.md`

---

## 1. 任务 1：登录成功清零失败计数

**改动**：`routes/auth.py` 的 `login` 在 `auth_service.login()` 返回后调用 `attempt.reset()`；`deps.LoginAttempt` 新增 `reset()`（委托 `RateLimiter.reset`）。

**为什么这是修正而不是新增**：§11.2 的 `reset(key)` 协议注释与 §11.4 第 6 行两处都写着"登录成功 → 清零"，Round 21 的任务说明写的"不清零"与文档冲突。本轮以文档为准。

**用例改名并重写**：`test_successful_login_does_not_clear_the_failure_count` → `test_successful_login_clears_the_failure_count`。

```python
for _ in range(4):
    assert _login(api_client, email).status_code == 401
assert limiter.consecutive_failures(account_key) == 4
assert _login(api_client, email, PASSWORD).status_code == 200
assert limiter.consecutive_failures(account_key) == 0      # 清零
again = _login(api_client, email)
assert again.status_code == 401                            # 未清零时这里会是 429
assert limiter.consecutive_failures(account_key) == 1
```

**为什么不写成"再错 5 次才 429"**：那需要 11 次请求，会撞上登录的 **IP 维度**（10 次/分钟），429 的成因就说不清；而"成功后再错一次"是**一次请求就能二分**的判据，同时用 `consecutive_failures` 直接读计数，排除"IP 限流恰好放行"的巧合。

---

## 2. 任务 2：T8b 三个写端点

### 2.1 分层与事务（D23）

| 层 | 职责 | 本轮事实 |
|---|---|---|
| 路由（`routes/auth.py`） | **零 `commit`** | `grep -n "commit\|rollback"` 仅命中 1 处**注释**（"事务一律由 `auth_service` 提交"） |
| 用例级服务（`auth_service.py`） | 拥有并提交事务 | `logout` / `revoke_session` / `change_password` 三个函数各自末尾 `commit()` |
| 构件级服务（`session_service.py`） | 只执行不提交（D17） | 复用 `revoke` / `revoke_others`，一行未改 |

改密的"更新 `secret_hash` + 撤销其他会话"因此落在**同一个事务**：任何一半失败都不会留下"密码改了但旧设备还在"。

### 2.2 端点级验收（19 项）

| # | 用例 | 断言要点 |
|---|---|---|
| 1 | `test_logout_revokes_the_current_session_and_clears_the_cookie` | 204 + 空体 + `Set-Cookie` 含 `Max-Age=0` + 库里 `revoked_at` 非空、`revoked_reason='logout'` + 同令牌再请求 401 |
| 2 | `test_logout_without_a_session_returns_204` | 无会话 + 只有 `Origin`（**不带 CSRF**）→ 204，且仍下发清除头 |
| 3 | `test_logout_twice_returns_204` | 已撤销的令牌再退出 → 204（幂等） |
| 4 | `test_logout_requires_origin` | 403 `origin_not_allowed` |
| 5 | `test_logout_with_a_session_requires_csrf` | 403 `csrf_token_missing`，且**会话未被撤销**（被拦下的请求零副作用） |
| 6 | `test_delete_revokes_another_of_my_sessions` | 两条真实会话，删非当前那条 → 204；列表只剩当前 |
| 7 | `test_delete_someone_elses_session_is_404` | **他人 → 404**，且对方 `revoked_at` 仍为 `NULL` |
| 8 | `test_delete_a_nonexistent_session_is_the_same_404` | 不存在与"不是你的"**同码同文案** |
| 9 | `test_delete_cannot_be_replayed` | 已撤销再删 → 404（条件 UPDATE 命中 0 行） |
| 10 | `test_delete_requires_csrf` | 403 + 未撤销 |
| 11 | `test_delete_requires_origin` | 403 `origin_not_allowed` |
| 12 | `test_password_change_keeps_the_current_session_and_revokes_the_others` | 见 §3 |
| 13 | `test_password_change_actually_changes_the_password` | 旧口令登录 401、新口令 200 |
| 14 | `test_password_change_rejects_a_wrong_current_password` | 401 `invalid_credentials`，两条会话都没被踢 |
| 15 | `test_password_change_rejects_a_weak_new_password` | 422 `validation_error`，当前会话未被撤销 |
| 16 | `test_password_change_requires_csrf` | 403 |
| 17 | `test_password_change_requires_origin` | 403 |
| 18 | `test_password_change_requires_a_session_not_just_an_identity` | 开发身份（无会话）→ **401 `authentication_required`** |
| 19 | `test_delete_session_requires_a_session_not_just_an_identity` | 同上 |

**"404 而不是 403"的证据**（第 7 条，逐步）：

1. 注册 → 会话 A；再登录 → 会话 B。此时"当前"是 B。
2. 直接建一个**别的用户**并给 TA 一条会话：`make_user()` + `session_service.issue()`。
3. 用 B 的 Cookie 与 B 的 CSRF 令牌 `DELETE /auth/sessions/{别人的 id}`。
4. 断言 `404` + `code == "not_found"`，并回读库里那一行确认 `revoked_at IS NULL` —— **越权请求不但被拒，而且没产生任何写入**。
5. 第 8 条用 `99999999` 复验"不存在"与"不是你的"响应**同形**，否则 403/404 之差就是一个 `sessions.id` 枚举器。

### 2.3 新增的实现要点

- `deps.get_optional_user_context` → `OptionalContextDep`：只给 logout 用，**不做续期**（马上要撤的会话不值得再写一次库），只吞 `AuthenticationRequired`，其它异常照旧上抛。
- `deps.require_csrf_optional`：与 `require_csrf` **共用同一个判定函数** `_verify_csrf_if_session`。两份判定迟早会在"什么情况下跳过校验"上静默分叉。
- `deps.require_authenticated_session`：把 §9.6 的"需要会话 ✅"两行变成显式依赖。差别只在开发身份（`session_id is None`）—— 让没有会话的注入身份去做改密/删设备，会凭空造出"没有登录也能改密"的路径。
- `cookies.delete_session_cookie(response)`：Cookie 清除的**唯一**入口，`clear_session_cookie_headers()` 改为复用它（401 路径与退出路径共用一份属性）。

---

## 3. 改密："当前会话保留、其他全失效"的证据

用例 `test_password_change_keeps_the_current_session_and_revokes_the_others`，**两条真实会话**（不是一条会话加断言）：

```python
old_token, current_token, csrf_token = _two_sessions(api_client)   # 注册一次 + 再登录一次
resp = _change_password(api_client, csrf_token)
assert resp.json() == {"revoked_sessions": 1}                       # 只踢掉那一条
assert _row(db_session, current_token).revoked_at is None           # 当前会话保留
old = _row(db_session, old_token)
assert old.revoked_at is not None and old.revoked_reason == "password_change"
assert api_client.get(f"{AUTH}/me").status_code == 200               # 当前设备不掉线
_use_token(api_client, old_token)
assert api_client.get(f"{AUTH}/me").status_code == 401               # 其他设备失效
```

为什么必须两条会话：一条时"当前保留"与"全都保留"无法区分；把别的会话都删掉再断言"我还活着"证明的是 `revoke_others` 没删到人。

**测试脚手架的一个坑（已修，值得记录）**：`api_client.cookies.set(name, value)` 造出的 Cookie **无 domain**，而服务端下发的带 `domain=testclient`；两者同名共存时请求可能带上另一条，于是"换成旧令牌"这一步**静默失效**，断言变成了在测当前会话（第一次跑就因此假绿）。改用 `_use_token()`：先 `clear()` 再 `set()`。

---

## 4. 变异实验：12/12 KILLED

每轮只改一个锚点、只跑对应测试文件、结束按 SHA-256 逐字节恢复。

| # | 变异 | 结果 | 被杀的用例 |
|---|---|---|---|
| M1 | 登录成功不清零 | KILLED | `test_successful_login_clears_the_failure_count` |
| M2 | 退出只清 Cookie、不撤会话 | KILLED (2) | `test_logout_revokes_…`、`test_logout_twice_returns_204` |
| M3 | 退出不删 Cookie | KILLED (2) | `test_logout_revokes_…`、`test_logout_without_a_session_…` |
| M4 | 退出记错撤销原因（`logout`→`admin`） | KILLED | `test_logout_revokes_…`（`revoked_reason` 断言） |
| M5 | DELETE 越权不再 404（静默成功） | KILLED (3) | 第 7/8/9 条 |
| M6 | DELETE 漏挂 CSRF | KILLED | `test_delete_requires_csrf` |
| M7 | 改密不撤销其他会话 | KILLED | `test_password_change_keeps_…`（`revoked_sessions`） |
| M8 | 改密把当前会话也踢掉（`keep_session_id=-1`） | KILLED | 同上（当前会话 `revoked_at` 非空） |
| M9 | 改密不校验当前密码 | KILLED | `test_password_change_rejects_a_wrong_current_password` |
| M10 | 退出漏挂 CSRF | KILLED | `test_logout_with_a_session_requires_csrf` |
| M11 | CSRF 判定恒放行 | KILLED (3) | 三个端点的缺令牌用例 |
| M12 | "需要会话"恒通过 | KILLED | `test_delete_session_requires_a_session_not_just_an_identity` |

**一条被跳过的变异（如实记录）**：本想删掉 `change_password` 里的显式 `validate_password(new_password)`，但那**不是有效变异** —— `hash_password()` 内部也会调 `validate_password`，删掉后行为完全不变。显式调用保留的理由是"让 422 在进入哈希闸门之前发生"（不合规口令不该占用 §8.3 的 1–4 个并发槽位），不是"没有它就不校验"。

---

## 5. 三处既有测试的更新（非放宽断言）

| 文件 | 原用例 | 为什么必须改 | 改成什么 |
|---|---|---|---|
| `test_rate_limit_api.py` | `test_successful_login_does_not_clear_the_failure_count` | 文档口径是清零 | `…_clears_…`，断言反而更具体（读 `consecutive_failures`） |
| `test_auth_sessions.py` | `test_sessions_endpoint_does_not_accept_a_write_verb`（断言 `404/405`） | T8b 落地后 `DELETE` 存在，`404/405` 不再成立 | `test_sessions_endpoint_write_verb_requires_origin`：缺 `Origin` → **403**。**原意保留**：写动词不得以"没挂依赖"的方式可用（405＝端点不存在，204＝无保护执行，两者都不该出现） |
| `test_auth_api.py` | `test_openapi_exposes_only_the_endpoints_of_landed_stages` | 端点清单增长 | 加入 `logout` / `password` / `sessions/{session_id}`；仍显式排除 forgot/reset/verify-email 与 delete-account |

---

## 6. 设计文档五处同步（只改文档）

| # | 位置 | 改动 | 规模 |
|---|---|---|---|
| 1 | §15 `T6` 行 | `待做` → **✅ 已完成（2026-10-27，已实现、未提交）**：产出文件、五个挂载点、策略与 §11.3 逐条对应、新增 26 项测试、单实例边界 | 1 行替换（约 +1 长行） |
| 2 | §15 `T8a` 行 | 同上：产出文件、`/items` 挂载、CORS 收敛、新增 42 项、**D25 抽取零行为变化的证据**（先搬迁→389 绿→再补字段） | 1 行替换 |
| 3 | §15 `T8b` 行 | 同上：三端点行为、事务归属、Cookie 唯一入口、新增 19 项，并把 `admin` 语义疑点写进文档 | 1 行替换 |
| 4 | §19.2 | 标题加 **（已于 2026-10-27 关闭）**；新增"状态：已关闭"段：关闭动作、两条互补证据（403 + 201）、"当时代码未提交、HEAD 仍 `2990624`"、**原文与三个接受前提保留不删**；表格第三行改为"T8a 起（窗口关闭，2026-10-27 已实现）" | +10 行，原内容保留 |
| 5 | §11.4 | 表后新增"登录成功清零的落地（2026-10-27 复核）"：文档口径 = 清零、实现已对齐、用例名、以及"Round 21 任务说明与本条冲突，以本条为准" | +2 行 |
| 6 | §20 | `T6` 行与 `T8a / T8b` 行更新为已实现未提交（T8a/T8b 拆成两行）；"下一步"改为 **T9 → T10**、基线 **476**、注明 T4–T8b 全部未提交；末尾新增"第九轮修订说明"（五组改动 + 两处不擅自拍板 + 缺口清单里划掉"T6 未启动"） | 3 行替换 + 约 12 行新增 |

**文档核验**：`git diff --check` exit 0；表格列数一致性脚本全量扫描 → 无异常；`##` 级标题数量未变；本轮只新增段落与替换行，无整章重写。

---

## 7. 两处"不擅自拍板"（请你裁决）

### 7.1 `DELETE /auth/sessions/{id}` 的撤销原因

按本轮任务说明实现为 `reason='admin'`，收在 `auth_service.SESSION_DELETE_REASON` 一个常量里。但 §6.3 对 `admin` 的定义是"**被管理员踢掉**"，而本端点是用户在自己的设备列表里删掉自己的一台设备 —— 语义更贴切的值是 `logout`。两者都在 `REVOKED_REASONS` 里，**改一行、无迁移**。我没有擅自变更，因为在审计日志里这个值会被当事实读。

### 7.2 `POST /auth/password` 的响应形状

返回 **200 + `{"revoked_sessions": N}`**，而不是 204。理由：§13 表格 U11 的缓解措施写着"当前设备保留，**需在响应里明确告知**"，204 无法告知；用户不知道踢了几台，就会怀疑"我另外那台是不是还没被踢"。§14 的端点表此前没规定该端点响应形状，因此这算**补充**而非偏离，已写进 §15 的 T8b 行，供你确认或改回 204。

---

## 8. 边界声明

- **未实现 T9**（审计与日志脱敏）：三个端点只做了最小结构化日志（`logger.info("password changed: user_id=%s revoked_sessions=%d")` / `logger.warning("password change rejected: reason=bad_current_password")`），**不含** `redact()` 统一入口、事件命名规范（`auth.logout` / `auth.password.changed`）与 401/403 成因区分。
- **未实现 T10**（测试矩阵）：并发续期、撤销与续期竞态、端点级 50 条上限等缺口仍在 §20 末尾的清单里。
- **未 commit、未 push、未 amend/reset/clean**；未用 `git add -A`；暂存区为空；HEAD 仍 `2990624`。
- 未建迁移、未改 `.env`、未动依赖；`apps/api/app/models/`、`migrations/` 零改动。
- 限流仍是**单实例、单 worker**（D12）边界，本轮未改变该事实。
