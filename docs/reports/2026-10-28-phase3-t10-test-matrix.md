# Phase 3 / Round 24 —— T10 测试矩阵补全（Phase 3 收官）

日期：2026-10-28
HEAD：`2990624491a3969da6fba80b445f6c6a9a2d320c`（**未变、未提交**）
基线：512 passed → **520 passed**（+8）
范围：并发续期、撤销 × 续期竞态、端点级 50 条上限、CSRF 失败 × 续期（§16.3 的四个 ❌/⏸ 格）

---

## 0. 基线与交付面

| 项 | 值 |
|---|---|
| 分支 / HEAD | `main` / `2990624`（未变）；`origin/main = d6d9e98`，ahead 16 |
| 暂存区 | **空**（未 `git add`） |
| pytest | **520 passed**（512 + 8），exit 0，37.60s（本轮之前 32.97s，+4.63s） |
| ruff | `All checks passed!`；三个触及文件 `format --check` 全部 `already formatted` |
| `git diff --check` | exit 0 |
| 设计文档 | **未改**：198144 字节（本轮任务范围为"只加测试"） |
| 业务代码 | **未改**：`session_renewal.py` / `session_service.py` / `deps.py` 的 sha256 在 6 次变异后逐一校验一致 |

新增：`apps/api/tests/test_session_concurrency.py`（**537 行 / 23 328 字节 / 5 项**）。
修改：`apps/api/tests/test_auth_sessions.py`（13 → 14 项，+1）、`apps/api/tests/test_auth_write_endpoints.py`（19 → 21 项，+2）。

用例分布：

| 组 | 文件 | 用例数 |
|---|---|---|
| 3.1 并发续期 | `test_session_concurrency.py` | 2 |
| 3.2 撤销 × 续期 | `test_session_concurrency.py` | 3 |
| 3.3 端点级 50 条上限 | `test_auth_sessions.py` | 1 |
| 3.4 加密文（可选） | —— | 0（已被既有用例覆盖，见 §4） |
| 额外：CSRF 失败 × 续期（§16.3 的 ⏸ 格） | `test_auth_write_endpoints.py` | 2 |

---

## 1. 3.1 并发续期（2 项）

### 1.1 夹具：为什么必须另建一套

`db_session` 把整个用例绑在**一个**外层事务上：`commit()` 退化成 SAVEPOINT 释放，且事务内 `now()` 恒定 —— 续期的节流条件在第一次写之后既不再成立也不会再变，**并发根本构造不出来**。所以每个线程各拿一条独立连接、各自 `commit()`（`join_transaction_mode="control_fully"`）。

`test_session_renewal.py` 的临时表也不能复用：`CREATE TEMPORARY TABLE` 只存在于**创建它的那条连接**上，第二条连接看不见它。

本轮的方案：建一个**真表** `wm_t10_probe.sessions (LIKE public.sessions INCLUDING ALL)`，每条测试连接 `SET search_path TO wm_t10_probe, public`。于是 `renew_last_seen` 里那条**未加 schema 限定**的 `UPDATE sessions ...` 解析到探测表上：

- 被测的仍是**生产那一行 SQL 原文**（不是复制品，不可能漂移）；
- 真实的行锁、真实的 `READ COMMITTED` 重判定、真实的 `COMMIT`；
- 开发库的 `public.sessions` **一行都不被读写**；夹具退出 `DROP SCHEMA ... CASCADE`（开头也先 drop 一次，强杀留下的残骸能自愈）。

`INCLUDING ALL` 复制列 / 类型 / NOT NULL / CHECK / 唯一约束 / identity，但**不复制外键**（PG 语义）。这一点被主动利用：`user_id` 不必对应真实 `users` 行，因此不必往开发库写用户。代价是"外键不参与本测试"，而外键与行锁语义无关。

### 1.2 写入次数用触发器数，不用 `xmin`

`xmin` 只能证明"这行被写过"，不能证明"被写了几次"：读到的永远是最终值，一次写和三次写都是"与初始不同"。探测表上挂：

```sql
AFTER UPDATE ON wm_t10_probe.sessions
FOR EACH ROW WHEN (OLD.last_seen_at IS DISTINCT FROM NEW.last_seen_at)
EXECUTE FUNCTION wm_t10_probe.count_last_seen_write()
```

每次 `last_seen_at` 真的变化就插一行，计数因此**精确**。

### 1.3 两项用例

| 用例 | 断言 |
|---|---|
| `test_six_concurrent_renewals_write_the_row_exactly_once` | ① 6 个结果排序后 `= [False]×5 + [True]`；② `last_seen_writes() == 1`；③ `is_fresh(1) is True`；④ **每个**线程耗时 ≥ 0.3s（= 都在行锁上等过）；⑤ 无异常 |
| `test_concurrent_renewals_do_not_deadlock_or_leak_commits` | 去掉人为锁窗口，让真实竞争自己发生：① 无异常；② 恰好 1 个 True；③ 写入次数仍为 1；④ 60s 内全部 join（否则判为死锁） |

两条一起才钉得死：若有人删掉节流条件，① 变成 6 个 True、② 变成 6 —— 单独任一条都能红，但只有两条都断言才能排除"6 个都写、返回值凑巧"。

---

## 2. 3.2 撤销 × 续期（3 项）

服务层的 `revoke` **不提交**（D17），提交属调用方（生产里是 `auth_service`）。用例显式 `commit()`，那不是测试的妥协，正是生产时序。

| 用例 | 场景 | 断言要点 |
|---|---|---|
| `test_revocation_after_a_successful_renewal_still_revokes` | 顺序一：续期先提交成功，再撤销 | ① 撤销返回 True 且 `revoked_at` 非空；② 把 `last_seen_at` 拨回 30 分钟前（模拟又过了半小时）后再续期 → False；③ 写入计数停在 2（1 次续期 + 1 次我们自己的 backdate）；④ `last_seen_at` 未超过 `renewed_at` |
| `test_revocation_before_renewal_blocks_the_renewal` | 顺序二：撤销先提交 | ① 陈旧行上的续期命中 0 行；② `last_seen_at` 与撤销前**逐微秒相同**；③ **写入计数 0** |
| `test_concurrent_revocation_and_renewal_never_resurrects_a_session` | 真实交错 × 5 轮（每轮一条独立会话） | 顺序无关的三条不变量：① 撤销一定命中；② `writes == (1 if renew_won else 0)` —— 同时抓"续期说成功但没写"与"撤销后仍然写"；③ 尘埃落定后再续期 → False 且 `last_seen_at` 不再前进 |

为什么顺序一要 backdate：不 backdate 的话，撤销后那次 `renew` 会因为"还没到 5 分钟"而返回 False，测出来的是**节流**而不是 `revoked_at IS NULL`，断言就失去区分力。backdate 自身是一次真实写入，因此计数器要显式 `+1`（不做这个记账就会把"续期没写"掩盖成假绿）。

**顺序二是 `revoked_at IS NULL` 条件的唯一有区分力证据**：行是陈旧的（30 分钟前），节流与绝对期条件都会放它过去，只有撤销能拦住它。

---

## 3. 3.3 端点级 50 条上限（1 项）

`test_sessions_endpoint_returns_exactly_fifty_when_more_are_active`（`test_auth_sessions.py`）：

- 注册 1 条 + `issue()` 59 条 = **60 条活跃会话**（同一用户）；
- 一条 UPDATE 把 60 条 `last_seen_at` 统一改成 `now() - interval '1 minute'` —— 语句内 `now()` 是常量，因此 60 个时间戳**逐微秒相同**；同时落在 5 分钟节流窗口内，`resolve_user_context` 的续期不会触发；
- `GET /auth/sessions` → 断言 `len == 50`、`returned == sorted(all_ids, reverse=True)[:50]`（时间戳相同 → 期望顺序只剩 `id DESC`，一条断言同时钉住"截断方向"与"排序"）、被截掉的 10 条是最早的 10 条；
- 另断言当前会话（注册时签发、id 最小）**不在**返回里，且 50 行的 `current` 全为 False。

任务书提到的那个坑（报告 §2.1 / Round 20）确实存在：不先抹平时间戳的话，请求进入路由前的续期会把当前会话的 `last_seen_at` 改成 `now()`，前提当场失效。§16.3 服务层那条用例的注释（`test_list_active_sessions_breaks_ties_by_id_desc`）早就记过这件事。

---

## 4. 3.4 加密文（可选）：**已覆盖，不重复添加**

| 要求 | 既有用例 |
|---|---|
| `GET /auth/me` 返回完整邮箱（B-5） | `test_me_returns_the_full_email_and_exactly_three_fields`（断言字段集恰为 `{public_id, display_name, email}` 且 `email == email`） |
| 两个只读端点 `Cache-Control: no-store` | `test_me_is_not_cacheable`、`test_sessions_is_not_cacheable` |

本轮不重复添加（重复用例只增加维护面，不增加证据）。

---

## 5. 额外补的第 4 组：CSRF 失败 × 续期（2 项）

§16.3 的那一行写着"⏸ **不适用（T8a 之前没有 CSRF 校验）**；T8a 落地后**必须补**，且届时要用服务层"。T8a 早已落地，该行一直是空缺 —— T10 是收官轮，因此补上。**实测结论与文档期望不一致，见 §8 F1**。

| 用例 | 断言 |
|---|---|
| `test_a_csrf_rejected_write_still_renews_the_session` | `DELETE /auth/sessions/999`（缺 `X-CSRF-Token`）→ 403 `csrf_token_missing`；响应**无** `Set-Cookie`；`last_seen_at` **前进了**（30 分钟前 → 现在） |
| `test_a_csrf_rejected_logout_does_not_renew_the_session` | 阴性对照：同样的 403，`POST /auth/logout` 的 `last_seen_at` **不变**、会话未被撤销 |

两条的差别只在依赖选择（logout 走 `OptionalContextDep`，删会话走 `UserContextDep`）。没有阴性对照，第一条的 `last_seen_at > before` 就无法排除"403 路径上有别的什么顺手写了库"。

---

## 6. "真的并发"是如何保证的（三层证据）

**第一层：同时出发。** `threading.Barrier(6 + 1)`，主线程是最后一方 —— 放行的一瞬间 6 个工作线程都已在障碍上等着，出发时刻差在毫秒级。

**第二层：同时在里面。** Barrier 只保证"同时出发"，线程可能在进入 `renew_last_seen` 之前就被调度走。所以加一个**人为的行锁窗口**：

1. 主线程先开一条连接，对目标行做一次 no-op UPDATE（`SET last_seen_at = last_seen_at`）并**不提交** → 该行行锁被它独占；
2. 6 个线程进入 `renew_last_seen`，全部卡在这把锁上；
3. 主线程等 0.6s 后 `commit()` 放行。

于是**每个**线程的耗时都必须 ≥ 0.3s。串行执行时只有第一个会等，其余五个此刻看到的是"行已新鲜"、立刻返回，最小耗时会接近 0 —— 这条断言因此能区分"并发"与"顺序"。no-op UPDATE 不改值，因此不污染触发器计数（`WHEN` 子句排除，且被 `writes == 1` 复核）。

实测（本轮）：6 个线程耗时 `0.603 / 0.604 / 0.603 / 0.603 / 0.603 / 0.603` 秒，全部 ≈ 窗口长度。

**第三层：写入次数。** 触发器计数 `== 1`，而不是"只有一个返回 True"。前者证明"没写放大"，后者只证明"返回值"。删掉节流条件的变异（§7 M2）会同时打红这两条。

**第四层（间接）：无死锁。** `_race` 用**单个** 60 秒 deadline 做 `join`（不是每个线程各 60 秒），超时即 `assert` 失败。撤销 × 续期那条还加了 `outcomes[1] is True` 与写入量自洽，两者都不依赖谁先拿到锁。

---

## 7. 变异实验：6/6 KILLED

每次只改一处，跑目标用例，然后按 sha256 逐字节还原并**校验**（脚本 `finally` 里还原 + 断言，六轮全部 `sha256 ok`）。

| # | 变异 | 结果 | 打红的用例 |
|---|---|---|---|
| M1 | 续期 SQL 去掉 `AND revoked_at IS NULL` | **KILLED** | `test_revocation_after_a_successful_renewal_still_revokes`、`test_revocation_before_renewal_blocks_the_renewal` |
| M2 | 续期 SQL 去掉 5 分钟节流（改 `AND TRUE`） | **KILLED** | 两个并发续期用例 |
| M3 | `ACTIVE_SESSION_LIMIT = 50` → `100` | **KILLED** | **仅** `test_sessions_endpoint_returns_exactly_fifty_when_more_are_active`（78 passed） |
| M4 | `renew_last_seen` 命中后不 `commit()` | **KILLED** | 4 个用例（两条并发 + 续期后撤销 + 竞态） |
| M5 | `get_user_context` 不再续期 | **KILLED** | `test_a_csrf_rejected_write_still_renews_the_session`（阳性用例） |
| M6 | `get_optional_user_context` 也开始续期 | **KILLED** | `test_a_csrf_rejected_logout_does_not_renew_the_session`（阴性对照） |

M3 的结果同时暴露了一个问题，见 §8 F3。

---

## 8. 三个发现（**均未改业务代码**，按任务书§3 停下来报告）

### F1（需裁决）§16.3 的"CSRF 失败不续期"与实现相反

§16.3 的期望是"`last_seen_at` 不变、无 `Set-Cookie`"。实测：

| 断言 | 期望 | 实测 |
|---|---|---|
| 响应不带 `Set-Cookie` | 不带 | ✅ 不带 |
| `last_seen_at` 不变 | 不变 | ❌ **前进了** |

**成因（依赖顺序，不是漏写判断）**：续期在 `get_user_context` 里，而 `require_csrf(request, ctx: UserContextDep)` 的 `ctx` 正是它的产物 —— 身份解析（含续期）必然先于 CSRF 校验执行。403 之所以不带 `Set-Cookie`，是因为异常处理器另造了一个响应，依赖里写进 `Response` 的续期头随之丢弃：**副作用已经落库，只是没告诉浏览器**。

**为什么不是"改一行就行"**：§7.2 的原文是"每个通过**身份解析**的请求都尝试续期（含 GET）"，而被 CSRF 拦下的请求确实通过了身份解析。要满足 §16.3 就得把续期挪到 CSRF 之后，那会同时打破 §7.2 与 §15.1 的 A 方案（续期是解析阶段唯一的写入点，位置不能拆）。

**两个选项（都未实施）**：

- **A（推荐，改文档）**：把 §16.3 那一行改成"CSRF 失败时**仍续期**（§7.2 优先），但**不下发** `Set-Cookie`"。实现不动。
- **B（改代码）**：把续期从 `get_user_context` 拆成独立依赖并排在 `require_csrf` 之后 —— 会与 §7.2 的措辞和 §15.1 的"A 方案"冲突，需要同步重写两处文档与 4 个既有用例。

本轮按 A 的措辞**钉住了当前契约**（`test_a_csrf_rejected_write_still_renews_the_session` 的 docstring 显式标注冲突），与 D29 那次的记录方式一致：断言实际行为 + 标注待裁决，不擅自拍板。

### F2（行为特性，非正确性缺陷）续期落败方会持有该行的 tuple lock 直到事务结束

第一版并发用例**挂死**：一个线程命中并提交后，其余五个永远卡在 `Lock/tuple` 上。`pg_stat_activity` 实测：

```
state=active            wait=Lock/tuple        UPDATE sessions SET last_seen_at = now() ...
state=active            wait=Lock/transactionid UPDATE ...
state=idle in transaction wait=Client/ClientRead  UPDATE ...     ← 落败方，事务仍开着
```

落败方（`rowcount = 0`）按契约"什么都不做"，因此**不提交也不回滚**，它所在的 PostgreSQL 事务继续开着；而一个曾排队等待并发更新的 `UPDATE` 会把该行的 tuple lock **持有到事务结束**。

生产路径不会挂：`get_db_session` 的 `finally` 就是 `session.close()`（→ `ROLLBACK`），锁在请求结束时释放。**但这意味着一个真实的特性**：同一会话的 n 个并发请求会在解析阶段**按请求时长串行** —— R2 要等 R1 整个请求结束才拿到锁，R3 等 R2…… 6 个并行 XHR 会串成一条链。

证据（一次性脚本，未入库）：

| 落败方 | 结果 |
|---|---|
| 不结束事务 | 1 个线程完成，其余 4 个**永久**阻塞（进程被杀才停） |
| `ROLLBACK`（= 生产行为） | 6 个全部完成，耗时均为 0.603s |

**可选修法（未实施，属业务代码改动，等裁决）**：`renew_last_seen` 在 `rowcount != 1` 时 `session.rollback()`。在 A 方案下解析阶段没有别的待提交写入，理论上安全；但它会改变 D8 / §15.1 已定稿的"命中 0 行 → 什么都不做"契约，并让 6 条既有服务层用例的语义变化。**本轮不动**。

测试因此显式复刻请求生命周期（`_renew_in_request` 在 `finally` 里 `session.close()`）—— 那不是测试的便利，是被测行为的一部分。

### F3（测试自身的弱点）服务层上限断言是"自指"的

`test_list_active_sessions_is_capped_at_fifty` 写的是 `assert len(rows) == ACTIVE_SESSION_LIMIT`，**引用被测常量**。M3（把常量从 50 改成 100）下它照样绿 —— 它只证明"函数用了那个常量"，不证明"那个常量是 50"。

本轮新增的端点级用例写死 60 条会话、断言恰好 50 条，因此 M3 只被它打红。**建议**（未实施，因为任务是"只加测试"，改既有断言不属于加）：把服务层那条的期望值写成字面量 50。

---

## 9. 测试隔离与残留检查

| 项 | 结果 |
|---|---|
| 探测 schema 残留 | `select nspname from pg_namespace where nspname like 'wm_t10%'` → **空** |
| `public` 下的探测表 | 空 |
| 开发库数据被写 | 探测表在独立 schema，`public.sessions` / `users` 未被读写（端点级用例仍走外层事务 + 统一 rollback） |
| 残留风险 | 只有"进程被强杀时留下 `wm_t10_probe` schema"；夹具开头先 `DROP SCHEMA IF EXISTS ... CASCADE`，下一轮自愈，且名字一眼可辨 |
| 连接数 | 每个用例峰值约 10 条（NullPool），远低于 PG 默认上限 |

---

## 10. Phase 3 完成度（T1–T10）

| 任务 | 内容 | 状态 | 证据 |
|---|---|---|---|
| **T1** | 依赖 + 密码哈希 + 邮箱工具 | ✅ **已提交** | `app/core/security.py`、`app/core/email.py`、`tests/test_security.py` / `test_email.py`；§8.2 实测数据 |
| **T2** | `users` 之外的两张认证表 + 迁移 | ✅ **已迁移**（`af37d9912ee1`） | `upgrade → downgrade -1 → upgrade` 往返 + `alembic check` exit 0；§16.5 |
| **T3** | 会话服务（签发 / 解析 / 撤销 / 清理） | ✅ **已提交**（`2990624`） | `app/services/session_service.py` + `tests/test_session_service.py` |
| **T4** | 注册与登录路由 | ⚠️ **已实现、未提交** | `auth_service` / `schemas/auth` / `routes/auth`（D21–D27 契约核对见 Round 16 报告） |
| **T5** | 统一错误类 + Argon2 哈希闸门 | ⚠️ **已实现、未提交** | 7 个错误类、`AUTH_HASH_CONCURRENCY` 1–4 + 信号量接线；`tests/test_hash_concurrency.py` |
| **T6** | 限流 | ⚠️ **已实现、未提交** | `app/services/rate_limit.py` + 4 个依赖；**单实例单 worker**（D12），不声称多实例有效 |
| **T7** | 身份接入 + `GET /auth/me` / `GET /auth/sessions` | ⚠️ **已实现、未提交**；验收"有条件接受" | `resolve_user_context`、`UserContext.session_id`、两个只读端点；当时列的 4 项测试缺口本轮补齐 **3 项**（并发、竞态、端点级上限），第 4 项（"401 时 `last_seen_at` 逐字节不变"）仍为间接证据，见 §10 末表 |
| **T8a** | CSRF 基础设施 | ⚠️ **已实现、未提交** | `app/core/csrf.py`、`deps.require_origin` / `require_csrf`、`GET /auth/csrf`、CORS 收敛 |
| **T8b** | 受保护写端点（logout / 删会话 / 改密） | ⚠️ **已实现、未提交** | 三个端点 + 19 项测试（现 21） |
| **T9** | 审计与日志脱敏 | ⚠️ **已实现、未提交** | `core/redact.py`、`core/audit.py`、`describe_rejection()`；512 → 520 |
| **T10** | 测试矩阵补全 | ✅ **本轮完成（未提交）** | 本文档 §1–§7：+8 项、变异 6/6 KILLED、520 passed |

**一句话**：Phase 3 的**功能面**（T1–T9）全部落地，**矩阵面**（T10）的 4 个已知缺口本轮清零；但 **T4–T10 的代码至今一次都没有 `commit`**（HEAD 仍是 `2990624`，即 T3），因此**没有任何一项可以记为"已验收"**。"测试全绿"与"已验收"是两件事。

### §16.3 覆盖率变化

| 场景 | 本轮之前 | 现在 |
|---|---|---|
| 并发 6 个请求 | ❌ | ✅ 2 项（含写入次数精确断言） |
| 撤销与续期并发 | ❌ | ✅ 3 项（两种顺序 + 5 轮真实交错） |
| 端点级 50 条上限 | ❌ | ✅ 1 项（60 条真实会话） |
| CSRF 失败的写请求 | ⏸ | ✅ 2 项（阳性 + 阴性对照），**结论与 §16.3 相反（F1）** |
| 401 时 `last_seen_at` 不变 | ⚠️ 间接 | ⚠️ **仍为间接**（`resolve` 先 401，不会走到续期）；不在本轮任务书的三组内，未加 |

---

## 11. 待办与待裁决（下一轮入口）

1. **F1 裁决**（§8）：改 §16.3 的措辞（推荐）还是把续期挪到 CSRF 之后（会碰 §7.2 与 A 方案）。
2. **F2 裁决**（§8）：`renew_last_seen` 命中 0 行时是否 `rollback()`。不改则"同会话并发请求按请求时长串行"这一特性保留。
3. **F3**：把服务层上限用例的期望值从常量改成字面量 50（一行，属改既有测试）。
4. **文档同步**（本轮未做，按要求"只加测试"）：§16.3 两行 + CSRF 行、§20 的 T10 行与基线（520）、§16.5 的基线沿革。
5. **既有遗留**（未变）：`user.deleted` 无生产者；§15 T5 行的 E1/E2 spy 与 §10.5 A1–A5；D30 分层债务；①+ 未批准；`sessions.public_id`（id 泄漏签发计数）；**全部代码仍未 `commit`**。

---

## 12. 边界声明（本轮**没有**做的事）

1. **未改任何业务代码**：三个业务文件的 sha256 在 6 次变异后逐一校验一致；`git diff --check` exit 0。
2. **未改设计文档**（198144 字节不变）、未建迁移、未改 `.env`、未装依赖。
3. **未 `commit`**：未 `git add`、未 amend / reset / clean，暂存区为空，HEAD 仍 `2990624`。
4. **未把"测试通过"写成"已验收"**：T4–T10 仍全部未提交。
5. **未删除/改动任何既有用例**（只新增；`test_auth_sessions.py` 与 `test_auth_write_endpoints.py` 只做追加）。

---

## 13. 命令与退出码（实际执行）

| 命令 | 结果 |
|---|---|
| `uv run pytest -o addopts="" -q`（本轮之前） | `512 passed in 32.97s`，exit 0 |
| `uv run pytest apps/api/tests/test_session_concurrency.py -o addopts="" -q` | `5 passed in 5.60s`（定稿后复跑；早期一版为 6.46s），exit 0 |
| `uv run pytest apps/api/tests/test_auth_sessions.py -o addopts="" -q` | `14 passed in 3.06s`，exit 0 |
| `uv run pytest apps/api/tests/test_auth_write_endpoints.py -o addopts="" -q` | `21 passed in 5.16s`，exit 0 |
| `uv run pytest -o addopts="" -q`（最终） | **`520 passed in 37.60s`**，exit 0 |
| `uv run ruff check <3 文件>` | `All checks passed!` |
| `uv run ruff format --check <3 文件>` | `3 files already formatted` |
| `git diff --check` | exit 0 |
| 变异实验脚本（6 项） | 6/6 `KILLED`，6/6 `sha256 ok` |

过程中有一次**我自己造成的**事故并已修正，如实记录：并发用例第一版挂死，用 `faulthandler_timeout` 打出线程栈后定位到"落败方未结束事务 → tuple lock 不放"，据此改成复刻请求生命周期（§8 F2）。这次挂死不是业务缺陷，但它是 F2 的来源。
