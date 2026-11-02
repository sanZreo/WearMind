# Phase 3 / Round 25 —— 收尾：F1 / F2 / F3 裁决落地 + 文档同步 + 提交准备

日期：2026-10-28
HEAD：`2990624491a3969da6fba80b445f6c6a9a2d320c`（**未变、未提交**）
基线：**520 passed 保持全绿**（本轮不增用例，只改一行断言的期望值）
范围：F1（改文档）、F2（写文档）、F3（改一行测试）、五处文档同步、Phase 3 最终状态表

---

## 0. 基线与交付面

| 项 | 值 |
|---|---|
| 分支 / HEAD | `main` / `2990624`（未变）；`origin/main = d6d9e98`，ahead 16 |
| 暂存区 | **空**（未 `git add`） |
| pytest | **520 passed**，exit 0，39.14s |
| ruff | `All checks passed!`；`test_session_service.py` `already formatted` |
| `git diff --check` | exit 0（过程中一度 exit 2：设计文档末尾多一个空行，已修） |
| 设计文档 | 198144 → **209736** 字节，1656 → **1740** 行（+84 行） |
| 业务代码 | **一行未改**（`session_renewal.py` / `session_service.py` / `deps.py` 未触碰） |
| 改动的测试 | **1 个文件、2 行断言**（`test_session_service.py`） |

**没有实现 Phase 4 的任何内容**；未建迁移；未改 `.env`；未加依赖。

---

## 1. F1 落地（裁决 A：改文档、不改代码）

### 1.1 改了什么

| 位置 | 改动 |
|---|---|
| §16.3 第 1367 行（CSRF 行） | **断言列**：`不续期（last_seen_at 不变、无 Set-Cookie）` → `CSRF 失败时**仍续期**（§7.2 优先：每个通过身份解析的请求都尝试续期），但**不下发 Set-Cookie**`，并写明成因（续期在 `get_user_context`，早于 `require_csrf`；403 的异常响应丢弃续期头，但库里 `last_seen_at` 已推进）与钉住它的用例名 |
| 同上（覆盖状态列） | `⏸ 不适用（T8a 之前没有 CSRF 校验）…` → `✅ 已覆盖（2026-10-28，Round 25 / F1 裁决 = A）` + 阳性用例 + **阴性对照**用例名，并注明"本行原文与实现相反，已按裁决改写" |
| §16.3 第 1374 行（新增） | **F1 说明块**：依赖图的顺序是成因；要满足原文就得把续期挪到 CSRF 之后 → 同时打破 §7.2 与 §15.1 的 A 方案；**已承认的后果**（能把空闲计时器一直推后；绝对上限 30 天不受影响；`SameSite=Lax` 下这类请求本就不带 Cookie，同站子域除外）→ 按"低风险、可接受"记录，不引入额外机制 |

代码零改动：`deps.py` 的依赖顺序、`renew_last_seen`、`require_csrf` 全部原样。

### 1.2 为什么必须把"后果"写进去

改文档最容易糊弄的做法是"把断言改得跟实现一致"就完事。那样等于用一次文档编辑抹掉了一个真实的安全性质变化。所以 F1 块里显式记了：**这不再是"不续期"，而是"续期了但不告诉浏览器"**，以及它在什么条件下可被利用、被什么机制限制住。将来若有人问"CSRF 失败会不会延长会话"，答案是"会，且这条已裁决接受"。

---

## 2. F2 落地（写文档、不改代码）

§15.1 第 1288 行新增「已知特性」块（紧跟"为什么不做 B（备查）"之后）：

- 契约现状：`renew_last_seen` 命中 0 行时**既不 `commit()` 也不 `rollback()`**；
- PG 语义：曾排队等待并发更新的 `UPDATE` 会把该行 **tuple lock 持有到事务结束**；
- 可观测后果：**同一会话的 n 个并发请求在解析阶段按请求时长串行**；
- 生产不挂死：`get_db_session` 的 `finally` = `session.close()`（→ `ROLLBACK`）；
- 证据：`docs/reports/2026-10-28-phase3-t10-test-matrix.md` §8 F2（落败方不结束事务 → 6 个线程里 4 个永久阻塞；补 `ROLLBACK` 后 6 个全部 0.603s 完成）；
- 未来选项：落败分支加 `rollback()` —— A 方案下安全，但**会改 D8 / §15.1 的"命中 0 行 → 什么都不做"契约**，因此**本轮不做**；
- 顺带解释 T10 并发用例为什么要复刻请求生命周期（`_renew_in_request` 的 `finally` 里 `session.close()`）。

代码零改动。

---

## 3. F3 落地（改一行测试）

### 3.1 diff 摘要

`apps/api/tests/test_session_service.py::test_list_active_sessions_is_capped_at_fifty`

```diff
-    assert len(issued) > ACTIVE_SESSION_LIMIT, "前置：必须真的超过上限才有截断可测"
+    assert len(issued) > 50, "前置：必须真的超过 50 条才有截断可测"
 
-    assert len(rows) == ACTIVE_SESSION_LIMIT, f"上限失效：拿到 {len(rows)} 条"
+    assert len(rows) == 50, f"上限失效：拿到 {len(rows)} 条"
```

（docstring 同步：① 的措辞由"恰好等于上限"改为"**恰好 50**"，并写明"刻意不引用 `ACTIVE_SESSION_LIMIT`"的原因；造数据仍用 `ACTIVE_SESSION_LIMIT + 6` —— 那是**夹具规模**，不是被验收的契约。）

### 3.2 效果验证（不是"改了就算"）

重跑 M3 变异（把 `ACTIVE_SESSION_LIMIT` 从 50 改成 100）：

| | 改前 | 改后 |
|---|---|---|
| 打红的用例 | 1 条（仅端点级） | **2 条**：`test_auth_sessions.py::test_sessions_endpoint_returns_exactly_fifty_when_more_are_active` **+** `test_session_service.py::test_list_active_sessions_is_capped_at_fifty` |
| pytest 汇总 | 1 failed, 78 passed | **2 failed, 77 passed** |

同时把六条变异整体复跑一遍，仍 **6/6 KILLED**，sha256 逐一还原校验通过。

---

## 4. 文档同步清单（本轮全部改在 `docs/design/phase3-auth-design.md`）

| § | 行 | 改动 | 依据 |
|---|---|---|---|
| §15.1 | 1288 | 新增「已知特性：续期落败方的锁持有」 | 任务 2 / F2 |
| §16.1 注 | 1330 | "未覆盖：并发续期 / 竞态 / 端点级 50 条上限"**划掉**并注明三项已于 T10 补齐；"仍未覆盖"改为"同一时间戳的排序在端点级仍不可直接构造（正面证据仍在服务层）" | 任务 4 |
| §16.3 表头 | 1361 | 覆盖状态列的核对日期 2026-10-27 → **2026-10-28** | 任务 4 |
| §16.3 首行 | 1363 | "5 分钟连发 10 个请求"补一句并发形态的证据（触发器计数：6 个真实事务 → 写 1 次） | 任务 4 |
| §16.3 | 1367 | CSRF 行的断言与覆盖状态（详 §1.1） | 任务 1 / F1 |
| §16.3 | 1368 | 401 行补注"T10 未含此项，仍为间接证据" | 任务 4 |
| §16.3 | 1369 | 并发行 ❌ → ✅ + 用例名与判据（真实事务 + 人为行锁窗口 + 触发器精确计数） | 任务 4 |
| §16.3 | 1370 | 竞态行 ❌ → ✅ + 三条用例与顺序无关不变量 | 任务 4 |
| §16.3 | 1372 | "一句话结论"改写：三格补齐、CSRF 格按 F1 改文档、**唯一剩余的间接证据**点名 | 任务 4 |
| §16.3 | 1374 | 新增 F1 说明块 | 任务 1 / F1 |
| §16.5 | 1399 | "现有测试"行改为**基线沿革**：214 → 272 → 321 → 354 → 389 → 476 → 512 → **520** | 任务 4 |
| §20 | 1654 | 新增 **T10 行**（已实现、未提交；+8 用例；6/6 变异；夹具方案；Round 25 的收尾动作） | 任务 4 |
| §20 | 1662 | "下一步"改写：十个任务**已全部落地、没有下一个任务**；基线 520；**剩下唯一动作是提交且需单独授权**；指向末尾状态表 | 任务 4 / 5 |
| 末尾 | 1692 | 新增**第十一轮修订说明**（五组改动 + 剩余缺口） | 任务 4 |
| 末尾 | 1704 | 新增 **「Phase 3 最终状态」** 独立章节（A 已提交 / B 未提交 / C 待做 + 明确禁令） | 任务 5 |

核对：`§16.3` 与 `§20` 里已经没有"❌ 未覆盖"或"⏸ 不适用"的残留；`§20` 的 T10 行与"下一步"、末尾状态表三处口径一致。

---

## 5. Phase 3 最终状态表

> **"测试全绿"、"已提交"、"已验收"是三件不同的事。** 本表刻意分开列。

### A. 已提交（进入 git 历史）

| 任务 | 内容 | 提交 |
|---|---|---|
| T1 | 依赖、密码哈希、邮箱工具与测试 | 早于 `2990624` |
| T2 | `auth_identities` / `sessions` 模型 + 迁移 `af37d9912ee1` | 早于 `2990624` |
| T3 | 会话服务五函数 + `test_session_service.py` | **`2990624`** |

### B. 已实现、未提交、未验收（只存在于工作区）

| 任务 | 产出 | 状态 / 已知限制 |
|---|---|---|
| T4 | `auth_service` / `schemas/auth` / `routes/auth` | 契约核对：5 符合、**3 项低严重度偏离待人工确认** |
| T5 | 7 个错误类、`AUTH_HASH_CONCURRENCY`(1–4) + 信号量 | E1/E2 spy 与 §10.5 A1–A5 **未做** |
| T6 | `rate_limit.py` + 4 个限流依赖 | **单实例单 worker**（D12），不得声称多实例有效 |
| T7 | `resolve_user_context`、`/auth/me`、`/auth/sessions` | 验收"**有条件接受**"；三项测试缺口已由 T10 补齐 |
| T8a | `csrf.py`、`require_origin` / `require_csrf`、`GET /auth/csrf` | §19.2 的 `/items` 无保护窗口已关闭 |
| T8b | logout / 删会话 / 改密 | 21 项端点级用例 |
| T9 | `redact.py`、`audit.py`、`describe_rejection()` | 15/15 变异 KILLED；`user.deleted` 无生产者 |
| T10 | 并发 / 竞态 / 端点上限 / CSRF × 续期 四组测试 | 6/6 变异 KILLED；520 passed |

### C. 进入"已验收"之前必须做的事

1. **提交**（需用户**单独授权**，本轮未做）。
2. **人工复核**：T4 的 3 项偏离、T7 的"有条件接受"、D30 分层债务、D20 的"①+"未批准。
3. **补证据**：401 时 `last_seen_at` 逐字节不变（现为间接）；§15 T5 行 E1/E2 spy 与 §10.5 A1–A5；`user.deleted` 生产者。
4. **上线前**（§19 / D7）：固定域名 + TLS + `COOKIE_SECURE=true` + CORS 真实域名 + 限流换 Redis。

---

## 6. 明确声明

> **代码仍未 `commit`，Phase 3 未验收。**
>
> - HEAD 仍是 `2990624491a3969da6fba80b445f6c6a9a2d320c`（= T3，2026-10-26）；
> - 暂存区为空（`git diff --cached --name-only | wc -l` → 0），本轮**没有** `git add`、**没有** `commit`、**没有** push；
> - T4–T10 的代码、测试、以及这份 209736 字节的设计文档**全部只存在于工作区**；
> - 因此本轮**没有**写"Phase 3 已完成"，也**没有**写"Phase 3 已交付"。准确表述是：**功能面（T1–T9）与矩阵面（T10）均已落地，代码与文档待提交、待验收。**
>
> 风险已在第一轮提醒过第二次：520 个测试 + 20 万字节文档只有一份，一次误操作（`git checkout -- .`、`git reset --hard`、清理工作区）就会全部丢失。**提交需要用户单独授权。**

---

## 7. 边界声明

1. **未改业务代码**：`session_renewal.py` / `session_service.py` / `deps.py` / `identity.py` 一行未动。
2. **未改设计文档之外的任何文档**（除本报告）；未改 `review.md` / `AUDIT_LOG.md` / `PROTOCOL.md`。
3. **未实现 Phase 4 内容**；未建迁移；未改 `.env`；未加依赖。
4. **未 `commit` / 未 `push` / 未 amend / 未 reset / 未用 `git add -A`**。
5. **未删改既有用例**：唯一改动的测试是 F3 那两行断言（期望值换成字面量），用例数与用例名不变（520 → 520）。

---

## 8. 命令与退出码（实际执行）

| 命令 | 结果 |
|---|---|
| `uv run pytest apps/api/tests/test_session_service.py -o addopts="" -q` | `65 passed in 5.62s`，exit 0 |
| `uv run pytest -o addopts="" -q` | **`520 passed in 39.14s`**，exit 0 |
| `uv run ruff check apps/api/tests/test_session_service.py` | `All checks passed!` |
| `uv run ruff format --check apps/api/tests/test_session_service.py` | `1 file already formatted` |
| `git diff --check` | exit 0（先修掉设计文档末尾多出的一个空行，原为 exit 2） |
| 变异脚本（6 项，复跑） | 6/6 `KILLED`；M3 由 `1 failed` 变为 **`2 failed, 77 passed`**；6/6 `sha256 ok` |
