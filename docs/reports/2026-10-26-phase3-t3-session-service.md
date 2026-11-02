# Phase 3 / T3 实施报告：会话服务

| 项 | 值 |
|---|---|
| 任务 | Phase 3 / T3 —— 会话服务（`issue` / `resolve` / `revoke` / `revoke_others` / `purge_expired`）+ ROUND 8 的两处 Medium |
| 起始 HEAD | `95c4edf6e5116f9d72b0de26522e5e64371c35dd`（与预期一致） |
| 结束 HEAD | `2990624491a3969da6fba80b445f6c6a9a2d320c` |
| 提交 | `2990624 feat(auth): add session service`（5 文件 / +1269 −24） |
| 迁移 | `af37d9912ee1`（未变，本轮**未建迁移**） |
| 测试基线 | 214 → **272 passed** |
| 推送 | **未推送**（本地 ahead 16） |
| 报告状态 | 未跟踪，**未纳入提交** |

---

## 1. 基线核验

| 检查 | 实测 |
|---|---|
| 分支 / 初始 HEAD | `main` / `95c4edf…` ✅ |
| `origin/main` | `d6d9e98…`（未移动） |
| 起始 ahead / behind | 15 / 0 |
| 起始已跟踪改动 | 无（`git diff`、`git diff --cached` 均为空） |
| `alembic current` / `heads` | `af37d9912ee1 (head)` / 单 head |
| `alembic check` | **exit 0**，`No new upgrade operations detected.` |
| 未跟踪文件 | 9 份报告 + `docs/reports/audit/`，全程未动、未暂存 |

---

## 2. ROUND 8 的两处 Medium

### Medium-1：`revoked_reason` 的六个取值口径

**核实结果与审核报告不同**：审核报告写"§6.3 原表只列了前 4 个"，但 HEAD 上的 §6.3 字段表
**已经列出全部六个**（`docs/design/phase3-auth-design.md:294`），迁移、模型、`test_model_registry`
三处也早已一致。因此这一项**不存在文档缺失**，只缺审核报告要求的"为什么要区分两个过期值"的解释。

**改动**：在 §6.3 字段表之后补一段 blockquote（唯一一处，不另开章节）：

- 声明六个值是**封闭集合**，且与 `REVOKED_REASONS`（模型）、`ck_sessions_revoked_reason_valid`（迁移）
  **逐字一致**，任一处新增取值必须三处同步；
- 解释 `idle_expired` / `absolute_expired` 的区分价值：前者用户能靠"多来几次"避免，
  后者是 30 天硬上限无论如何都躲不掉，合成一个 `expired` 会让两个不同问题共用一条日志；
- 指出两个过期值的**写入落点尚未裁决**（指向 §18.7 D20）。

未修改已提交的 T2 迁移，也未再动 §7.1 的原始判据表。

### Medium-2：`alembic` 命令的环境前置条件

**实跑复现**（只读命令，未连库成功即失败）：

```
$ python -m alembic -c apps/api/alembic.ini current     # CWD = 仓库根
exit = 1
RuntimeError: DATABASE_URL 未配置，无法执行迁移。
请设置环境变量，或在 apps/api/.env 中配置（该文件已被 .gitignore 忽略）。
```

根因已核实：`apps/api/app/core/config.py:43` 的 `env_file=(".env",)` 是**相对路径**，
只认当前工作目录下那一份。

**改动**：只改 `README.md` 的「3. 数据库迁移」——新增一个小节，写明：

- `alembic` 不会自动读 `apps/api/.env`，并给出**实测的**报错原文；
- 两种正确做法（`cd apps/api` / 显式 `export DATABASE_URL=…`），示例全部是 `<user>:<password>@<host>` 占位符；
- 附 PowerShell 写法（本机是 Windows）；
- 明确写"不要为此改 `migrations/env.py` 的配置加载行为"，并给出理由。

**没有**改 `migrations/env.py`，也**没有**在 `docs/runbooks/postgresql-17-install.md` 重复写一遍
（该 runbook 讲的是安装，不涉及 alembic；两处写同一件事必然漂移）。

---

## 3. 五个服务函数的实现

文件：`apps/api/app/services/session_service.py`（459 行）。**五个函数都不 `commit()`**（D17）。

| 函数 | 签名 | 语义要点 |
|---|---|---|
| `issue` | `(db, *, user_id, user_agent=None) -> IssuedSession` | `INSERT … RETURNING`；`issued_at` / `last_seen_at` = `now()`，`absolute_expires_at` = `now() + 30 days`，**时间全由数据库算**；不 commit |
| `resolve` | `(db, raw_token) -> ResolvedSession \| None` | 形态校验 → `SHA-256` → 四判据在 SQL；**纯读**，不续期；任何失败都返回 `None` |
| `revoke` | `(db, *, session_id, user_id, reason) -> bool` | 条件更新（`revoked_at IS NULL` 在 WHERE）；`user_id` **必填** |
| `revoke_others` | `(db, *, user_id, keep_session_id, reason) -> int` | 只动该用户、保留指定会话、跳过已撤销；返回条数 |
| `purge_expired` | `(db, *, retention_days) -> int` | 判据 `absolute_expires_at <= now() - N 天`；`make_interval(days => :n)` 参数化；`retention_days` **必填无默认值** |
| `new_session_token` | `() -> str` | `secrets.token_bytes(32)` → base64url 去填充 = 43 字符 |
| `hash_session_token` | `(raw) -> bytes` | `SHA-256(传输形态的 ASCII 字节)` = 32 字节；公开给 T8 算 CSRF 的 HMAC key |
| `is_well_formed_token` | `(raw) -> bool` | 长度 **恰好 43** + 字符集 `A-Za-z0-9-_`；不 trim、不补 padding、不纠大小写 |

设计上与既有代码的**一处刻意分歧**：`ItemRepository` 是"写方法内部 commit"，本模块不是。理由是
注册/改密要让 `users` / `auth_identities` / `sessions` / `secret_hash` 同属一个工作单元，
服务层自己提交会把调用方的半成品一起交出去（§15.1 的"连坐"）。已写入 §18.7 **D17**。

---

## 4. 过期与撤销语义

**四判据（全部写在 SQL，比较用数据库 `now()`）**

| 判据 | 实现 | 边界 |
|---|---|---|
| 令牌查不到 | 唯一索引等值匹配 | — |
| 已撤销 | `revoked_at IS NULL` | 非空即无效 |
| 绝对过期 | `absolute_expires_at > now()` | **恰好等于 `now()` 即无效** |
| 空闲过期 | `last_seen_at > now() - interval '7 days'` | **恰好 7 天即无效** |

边界取"`<=` 即无效"，与 §7.1 判据块的文字（`now() >= absolute_expires_at → 无效`）逐字对齐。
两个边界都有专门用例（`test_idle_boundary_is_exclusive_on_the_valid_side`、
`test_absolute_boundary_is_exclusive_on_the_valid_side`），因为写成 `>` 还是 `>=` 只差一秒，
没有测试就永远不知道是哪一个。

**失败语义统一**：格式错 / 查不到 / 已撤销 / 已过期一律返回 `None`，不区分原因（§10 防探测）。

**撤销语义**：

- 条件更新，第二次撤销返回 `False` 且**不覆盖第一次的原因**（`logout` 不会被后来的 `admin` 改写——
  否则事后无法回答"是用户自己退的还是被踢的"）；
- `revoked_at` 与 `revoked_reason` 同一条 UPDATE 写入，天然满足
  `ck_sessions_revocation_fields_consistent`；
- `user_id` 进 WHERE：`sessions.id` 是自增整数、可枚举，越权撤销与他人会话不存在返回同一个 `False`；
- 撤销原因在发 SQL **之前**用 `REVOKED_REASONS` 校验，非法值抛 `ValueError`（而不是让事务被
  `IntegrityError` 打成失败状态）。

---

## 5. 令牌、摘要与日志安全

| 项 | 实测证据 |
|---|---|
| 令牌形态 | `test_raw_token_is_43_characters_of_unpadded_base64url`：`^[A-Za-z0-9_-]{43}$`，补回填充后 base64 解码 = **32 字节** |
| 存储形态 | `test_database_stores_only_the_sha256_digest`：`octet_length(token_hash) == 32`、`pg_typeof = bytea`、等于 `hash_session_token(raw)`、既不是原文也不是 hex |
| 唯一性 | 连续签发 200 条，令牌集合大小 = 200 |
| `repr` 不带令牌 | `IssuedSession.raw_token` 用 `field(repr=False)`；有专门用例断言 `repr` / `str` 都不含令牌 |
| `ResolvedSession` 不含摘要 | 避免摘要跟着一个会被随手打印的对象到处走；T8 需要时用 `hash_session_token(raw)` 现算 |
| 日志 | `test_logs_never_contain_the_token_or_its_digest`：五个函数全跑一遍 + `caplog` 抓全量日志，按**值**断言不含原始令牌、摘要 hex、摘要 latin-1、`wm_session`、`argon2` |

对令牌**没有**用 Argon2（§7.1）：256 bit 均匀随机值用慢哈希只会让每个请求多花几十毫秒。

---

## 6. `test_session_renewal.py` 是否改为覆盖真实表

**评估后的做法是"提升到真实 schema，但保留临时表"**，理由是硬约束：

该文件测的是**事务边界**（`commit()` 必须是真的提交，才能区分"续期提交了"与"路由写入没提交"）。
它为此自建一条独立连接；若改用 `public.sessions` 做真提交，就会**向开发库写残留数据**，
与 Phase 2 以来"零残留"的隔离策略直接冲突。

因此：

1. 临时表 DDL 从**手写 2 列**改为 `CREATE TEMPORARY TABLE sessions (LIKE public.sessions INCLUDING ALL)`
   —— 列名、类型、NOT NULL、CHECK、唯一约束全部从真实表照抄，**结构上不可能脱节**；
   `_seed` 相应补全 6 个 NOT NULL 列（`token_hash` 用 `id.to_bytes(32)` 满足 UNIQUE）；
2. 真实表那一半由**新增用例**覆盖：`test_renew_last_seen_works_against_the_real_table`
   （在 `db_session` 的外层事务里对真实 `sessions` 执行续期，断言命中 / 节流 / `last_seen_at` 前进）。

6 个既有用例全绿（一个没删、一个断言没放松）。

---

## 7. 测试与检查（真实退出码）

| 命令 | exit | 结果 |
|---|---|---|
| `pytest apps/api -p no:cacheprovider --tb=short` | **0** | **272 passed**，0 failed，0 skipped（12.52s / 11.75s 两次） |
| `ruff check apps/api` | **0** | All checks passed |
| `ruff format --check`（本轮 3 个 py） | **0** | 3 files already formatted |
| `uv lock --check` | **0** | 46 packages |
| `alembic check` | **0** | No new upgrade operations detected |
| `git diff --check` / `--cached --check` / `HEAD^ HEAD --check` | **0** | 均无输出 |

数量对账：**214 + 58（`test_session_service.py`）= 272**；`test_session_renewal.py` 仍是 6 项
（含在 214 里，本轮只改实现细节未改用例数）。

### 变异实验（8/8 KILLED）

只跑绿不算证据，因此对**被测代码**注入 8 个变异，逐个确认被哪个用例抓住；每次注入后按原文
还原，最终 md5 `e8a66e1a69da9b4c8d06578e669c78a1` 与注入前一致。

| 变异 | 结果 | 抓获者 |
|---|---|---|
| M1 `resolve` 丢掉空闲判据（7 天→14 天） | KILLED | `test_idle_expired_session_cannot_be_resolved`、`test_idle_boundary_…` |
| M2 `resolve` 偷偷写 `last_seen_at` | KILLED | `test_resolve_does_not_write_anything` |
| M3 `revoke` 去掉 `revoked_at IS NULL`（会覆盖原因） | KILLED | `test_repeated_revoke_is_stable_and_keeps_the_first_reason` |
| M4 `revoke` 去掉 `user_id` 过滤 | KILLED | `test_revoke_cannot_touch_another_users_session` |
| M5 `purge_expired` 忽略保留期 | KILLED | `test_purge_expired_deletes_only_rows_past_absolute_expiry_plus_retention` |
| M6 `issue` 用偏移时钟（模拟应用进程时钟） | KILLED | `test_issue_writes_times_from_the_database_clock` |
| M7 形态校验丢掉字符集检查 | KILLED | `test_token_shape_guard_has_no_false_positives`（及非 ASCII 那条） |
| M8 `revoke_others` 去掉 `user_id` 过滤 | KILLED | `test_revoke_others_does_not_cross_users` |

M7 还牵出一个额外收获：原本只断言 `resolve(...) is None` 的话，删掉字符集检查**测试照样绿**
（非法令牌查不到行，一样返回 `None`）。因此补了 `test_token_shape_guard_has_no_false_positives`
（直接断言判据）与 `test_malformed_token_is_rejected_before_any_query`
（用 `before_cursor_execute` 事件统计 SQL 条数，断言**一条都没发**）。

---

## 8. 数据库与迁移

- 迁移 head 仍为 `af37d9912ee1`，`alembic current` = `af37d9912ee1 (head)`，单 head；
- `alembic check` **exit 0**（模型与库零漂移）；
- 本轮**未新建迁移、未改历史迁移、未执行 DDL**；
- 所有测试都跑在外层事务里，结束统一 rollback（含 `purge_expired` 的 DELETE），开发库零残留。

---

## 9. 提交与工作区

`2990624 feat(auth): add session service`，5 文件 / +1269 −24：

| 文件 | 变化（`--numstat` 实测） |
|---|---|
| `apps/api/app/services/session_service.py` | 新增 459 行 |
| `apps/api/tests/test_session_service.py` | 新增 719 行（58 项） |
| `apps/api/tests/test_session_renewal.py` | +29 −14（临时表改用 `LIKE … INCLUDING ALL`，`_seed` 补全列） |
| `docs/design/phase3-auth-design.md` | +36 −10（§6.3 六个取值口径、§15 T3 行、§15.1 勾选状态、新增 §18.7、§20 状态） |
| `README.md` | +26 −0（alembic 前置条件） |

- 逐文件 `git add`，未用 `-A` / `.` / `commit -a`，未 amend；
- 暂存内容扫描：DSN 命中 2 处，**均为 `<user>:<password>@<host>` 占位符**；私钥 0 / PHC 0 / 令牌形态 0；
- `docs/reports/` 与 `docs/reports/audit/` **未暂存**（提交后仍是未跟踪）；
- 提交后工作区无已修改文件，暂存区空，`origin/main` 仍在 `d6d9e98`，ahead **16** / behind 0。

> 一处如实交代：本轮第一次的秘密扫描用的是 shell 里的一长串 `grep -E` 交替式，结果**假阴性**
> （有 DSN 命中却报"无匹配"）。发现后用 Python 正则重扫并加了阳性对照
> （`postgresql+psycopg://realuser:realpass123@…` 能被命中），才得到上表结论。

---

## 10. 未解决的设计问题与风险

| # | 问题 | 严重度 | 状态 |
|---|---|---|---|
| **D20** | §7.2 要求"读到存在但已过期的行时 best-effort 写 `revoked_at`/`revoked_reason`"，而 §15.1 的 A 方案要求"解析阶段除续期外零写入" —— **两者不能同时成立** | **P1（阻塞 T7，不阻塞 T4）** | **未裁决**。T3 按更严的 A 方案走：`resolve` 纯读。T7 接线前必须二选一（移出解析阶段 / 改用 B） |
| **D19** | `purge_expired` 的保留期 N（§7.4 只写"超绝对期 N 天后"） | P2 | 已落地为**必填参数无默认值**，N 仍需产品定值。当前没有调用点（无定时任务，§7.4 末行） |
| — | `token_hash` 的 32 字节长度**只有应用层保证**，数据库没有 `octet_length = 32` 的 CHECK | P2 | 设计未要求，本轮**未加迁移**（§6.3 注释已说明"需要时再单独提"）。若将来加，需一条迁移 |
| — | `absolute_expires_at` 无索引，`purge_expired` 会全表扫 | P2 | §6.3 索引表只有两条，属既知欠账；数据量起来前不影响，届时单独加 |
| — | `Session` 类名与 `sqlalchemy.orm.Session` 同名 | P2 | 设计指定，本模块用 `Session as DbSession` 规避；`session_service.py` 里已注明 |
| — | 撤销原因 `admin` 当前无使用路径：`revoke` 强制要求 `user_id`，管理员踢人需要专用函数 | P2 | CHECK 允许该值，本轮不实现（§19 未含管理端）。将来加管理端时另立函数，不要放宽 `user_id` |
| — | 路线图仍未包含 T2/T3 条目（`grep` 零命中），任务定义只来自 §15 | P2 | 不在本轮范围，未动路线图 |

**已确认不是问题、但需要下游知道的**：
`resolve` 不 JOIN `users` —— "会话存在但用户不存在"在库里不可达（`user_id` 是 `NOT NULL` 外键 +
`ON DELETE CASCADE`），多一次 JOIN 只多一个可写错的分支；已有用例证明删用户后该令牌解析失败。

---

## 11. 声明

**未推送远端**（`origin/main` 仍在 `d6d9e98`，本地 ahead 16）；**未开始 T4**；
未修改历史迁移、未新建迁移、未执行任何 DDL；未修改依赖与 `uv.lock`；
未实现注册/登录/登出路由、CSRF、限流、邮件验证、密码找回；
所有验证结果均来自本轮实际执行，未删除任何既有断言。

> 上面这段"未开始 T4"是**T3 当时**的事实陈述，不改写。T4 已于 Round 13 实现
> （见 `2026-10-26-phase3-t4-register-and-login.md`）。

---

## 12. 补录 A：命令清单（T3 实际执行的命令与退出码）

本节与以下四节是 **Round 13 补录**：审核方读不到未跟踪文件、也读不到 `2990624` 对象，
因此把命令清单、原始输出、设计决策、测试分布与提交统计一并留档。

| # | 命令 | 退出码 | 说明 |
|---|---|---|---|
| 1 | `git status --short` / `git branch --show-current` / `git rev-parse HEAD` / `git rev-parse origin/main` / `git rev-list --left-right --count origin/main...HEAD` | 0 | 基线核验 |
| 2 | `alembic current` / `alembic heads`（在 `apps/api/` 下） | 0 | 均为 `af37d9912ee1 (head)` |
| 3 | `alembic check` | **0** | `No new upgrade operations detected.` |
| 4 | `pytest apps/api -p no:cacheprovider --tb=short -o addopts="" -q` | **0** | **272 passed**（全量，T3 当时） |
| 5 | `ruff check apps/api` | **0** | All checks passed |
| 6 | `ruff format --check <本轮 3 个 py>` | **0** | 3 files already formatted |
| 7 | `uv lock --check` | **0** | 46 packages |
| 8 | `git diff --check` / `git diff --cached --check` / `git diff HEAD^ HEAD --check` | **0** | 均无输出 |
| 9 | `git add <5 个文件，逐个列出>` → `git diff --cached --name-only` → `git diff --cached --stat` | 0 | 未用 `-A` / `.` / `commit -a` |
| 10 | `git commit -m "feat(auth): add session service"` | 0 | `2990624` |
| 11 | 变异实验脚本（Python，注入 8 个变异后逐个跑 pytest 并还原） | 0 | 8/8 KILLED，见 §7 的表 |

## 13. 补录 B：pytest 与 ruff 的原始输出

**先说明可复现性**：T3 当时的终端原始输出没有落盘（对话被压缩），因此不能"回放"。
下面这段是 Round 13 在同一 `HEAD = 2990624` 上，**只跑 T3 归属的两个测试文件**得到的
真实输出 —— 这两个文件的代码与用例在 T3 之后一个字都没改过，所以它是可复现的。

```
$ ./.venv/Scripts/python.exe -m pytest apps/api/tests/test_session_service.py \
      apps/api/tests/test_session_renewal.py -p no:cacheprovider -o addopts="" -q
................................................................         [100%]
64 passed in 4.67s
exit = 0
```

全量 `272 passed` 是 T3 当时的记录值，**现在无法再现**：T4 已把套件扩到 321 项
（272 + 49）。不要把这两个数字混用 —— 能复现的是"T3 归属的 64 项全绿"，
不能复现的是"当时全量正好 272"（那需要把工作区回退到 `2990624`，而回退会掩盖之后的一切）。

```
$ ./.venv/Scripts/python.exe -m ruff check apps/api
All checks passed!
exit = 0

$ ./.venv/Scripts/python.exe -m ruff format --check \
      apps/api/app/services/session_service.py \
      apps/api/tests/test_session_service.py \
      apps/api/tests/test_session_renewal.py
3 files already formatted
exit = 0
```

## 14. 补录 C：五个函数的设计决策（为什么这样写，而不是只写"写了什么"）

### 14.1 四判据为什么写在 SQL 里，而不是"查出来再在 Python 里判断"

| 若在 Python 里判 | 后果 |
|---|---|
| 时间权威变成**应用进程时钟** | 多实例/容器时钟漂移时，同一个会话在 A 机有效、B 机无效；`now()` 只有数据库一个来源，全实例一致 |
| 判据与读取分离 → **TOCTOU 窗口** | 恰好在"查到行"和"判断过期"之间跨过边界的请求，会用到已经过期的会话。写在 `WHERE` 里，这条语句的执行是原子的 |
| 边界语义会散落 | `> now()` 还是 `>= now()` 只写在 SQL 文本一处；两个边界各有专门用例（`…_boundary_is_exclusive_on_the_valid_side`），因为差一秒没人能靠读代码看出来 |
| 传输与判定耦合 | 还得把 `revoked_at` / 两个过期时间一起读进 Python，多三个可能被误用的字段（`ResolvedSession` 刻意只留需要的） |

代价是 SQL 略长、且"过期"这个概念由 SQL 表达而非 Python 表达式；换来的是**唯一事实来源**。

### 14.2 时间为什么一律用数据库 `now()`

- **单一时钟**：签发（`issued_at` / `last_seen_at` / `absolute_expires_at`）、续期（条件 UPDATE 的
  `last_seen_at`）、解析判据三处都取自数据库，因此"Cookie 的 `Max-Age`""库里的绝对期"
  "解析时的比较"三者不会各自漂移。
- **`RETURNING` 取回同一批值**：不做"先 `SELECT now()` 再在 Python 里加 30 天"——那是两次往返，
  中间的时间差会把两个时钟的偏差重新混进来。调用方拿到的到期时刻与库里写的**逐位相同**。
- **不接收调用方传入的 `datetime`**：一旦允许传，测试方便了，但生产上就有了一条"由进程决定
  会话寿命"的路（攻击面：伪造的 `X-Forwarded-Time` 之类最终都可能被接到这里）。
- 副作用也要接受：**单元级"时间旅行"测试**必须在 SQL 层造数据（把 `last_seen_at` 写成
  `now() - interval '8 days'`），不能在 Python 里 monkeypatch 时间。这正是那些用例的写法。

### 14.3 `revoke` 为什么"条件更新 + 必填 `user_id`"

- **条件更新**（`revoked_at IS NULL` 进 `WHERE`）：并发撤销只有一个 `rowcount == 1`；
  重复撤销返回 `False` 且**不覆盖第一次的原因** —— 否则"用户自己退出"会被后来的"管理员踢出"
  改写，事后无法回答是谁先撤的。
- **不用 `SELECT` 再 `UPDATE`**：那是典型的 lost update，而且多一次往返。
- **`user_id` 必填并进 `WHERE`**：`sessions.id` 是自增整数、可枚举。把 `user_id` 放进 `WHERE`
  后，"撤销别人的会话"与"会话不存在"返回**同一个 `False`**，既不越权也不泄漏存在性，
  且不需要"先查归属再改"的两步逻辑。
- **原因在发 SQL 之前**用 `REVOKED_REASONS` 校验：非法值抛 `ValueError`，而不是让数据库 CHECK
  把整个事务打成失败状态（那会让调用方拿到一个 `IntegrityError`，与"业务上不允许"混为一谈）。

### 14.4 为什么五个函数**都不** `commit()`

- 注册/改密要让 `users`、`auth_identities`、`sessions`、`secret_hash` 同属**一个工作单元**。
  服务层自己提交，就等于把调用方还没写完的半成品一起交出去（§15.1 的"连坐"）。
- 与 `ItemRepository` 的"写方法内部 commit"是**刻意的分歧**，不是不一致：
  一个仓储操作在那里正好等于一个完整业务动作；而"签发一条会话"很少是完整动作
  （注册时它只是三步中的第三步）。
- 分层规则（后续 D23 把它写全）：**构件级服务不提交**（`session_service`）、
  **用例级服务提交**（`auth_service`）、**路由不提交**。
  `session_renewal.renew_last_seen` 按 D8 是唯一例外，且它只在 `rowcount == 1` 时提交。
- "忘了提交"不会静默：解析侧查不到刚签发的会话，登录测试立刻红。

### 14.5 会话令牌为什么用 `SHA-256`，而不是像口令那样用 Argon2

| | 会话令牌 | 用户口令 |
|---|---|---|
| 熵 | `secrets.token_bytes(32)` = 256 bit **均匀随机** | 人选的低熵串，可字典攻击 |
| 攻击者拿到摘要后 | 只能暴力猜 2^256 个候选，慢哈希不增加任何成本 | 离线字典 + 慢哈希才有意义 |
| 校验频率 | **每个请求一次** | 登录一次 |
| 代价 | Argon2 单次 ~72ms + 64MiB；每请求付一次会直接毁掉延迟与内存 | 72ms 只在登录时付，可接受 |

结论：对高熵随机值用慢哈希是**纯损耗**——安全不加、延迟与内存白给。要求是"泄库后无法还原
明文令牌"，而 SHA-256 的预映像强度对 256 bit 随机输入足够。同一逻辑也解释了为什么
T8a 的 CSRF 令牌可以直接拿 `token_hash` 当 HMAC key：它本身已经是不可逆摘要。

## 15. 补录 D：64 项测试的分布

`64 = 58（test_session_service.py）+ 6（test_session_renewal.py）`。

| 主题 | 项数 | 用例 |
|---|---|---|
| 签发 `issue` + 令牌形态 + 不提交 | 11 | `issue_persists_a_session_for_the_user`、`issue_writes_times_from_the_database_clock`、`raw_token_is_43_characters…`、`database_stores_only_the_sha256_digest`、`token_bytes_are_unique_across_issues`、`issued_session_repr_does_not_contain_the_token`、`issue_requires_an_existing_user`、`issue_does_not_commit_on_its_own`、`user_agent_is_truncated…`、`blank_user_agent_becomes_null`、`new_session_token_is_ascii_and_never_empty` |
| 令牌形态守卫（含 20 个非法形态参数化） | 20 | `malformed_token_is_rejected_without_touching_the_database[…]` ×11、`token_shape_guard_has_no_false_positives[…]` ×8、`malformed_token_is_rejected_before_any_query` |
| `resolve` 正常 / 未知 | 2 | `resolve_returns_the_owning_user`、`well_formed_but_unknown_token_resolves_to_nothing` |
| 撤销与两种过期（含两条边界） | 5 | `revoked_session_cannot_be_resolved`、`idle_expired…`、`idle_boundary_is_exclusive_on_the_valid_side`、`absolute_expired…`、`absolute_boundary_is_exclusive_on_the_valid_side` |
| `resolve` 纯读（零写入） | 1 | `resolve_does_not_write_anything`（三层断言：字段不变 / `new`·`dirty` 为空 / `xmin` 不变） |
| 真实表上的续期 | 1 | `renew_last_seen_works_against_the_real_table` |
| `revoke` | 8 | 正常写入、重复撤销稳定、非法原因参数化 ×4、越权、未知会话 |
| `revoke_others` | 5 | 保留指定会话、不跨用户、跳过已撤销且保留原因、无其他会话返回 0、非法原因 |
| `purge_expired` | 3 | 只删"绝对期 + 保留期"之前的、无需删除时返回 0、拒绝负保留期 |
| 跨用户隔离 | 1 | `sessions_of_two_users_stay_separate` |
| 日志不含令牌与摘要 | 1 | `logs_never_contain_the_token_or_its_digest` |
| **续期事务边界（test_session_renewal.py）** | 6 | 命中即提交、阈值内跳过、未知会话不报错、无关待写只有提交才落地、路由失败仍保留续期但丢弃路由写入、`rowcount==0` 时不下发 `Set-Cookie` |

## 16. 补录 E：提交 `2990624` 的 `git show --stat`

`git show --stat --oneline 2990624` 的原始输出（本次实测仍可读，`exit = 0`）：

```
2990624 feat(auth): add session service
 README.md                                |  26 ++
 apps/api/app/services/session_service.py | 459 ++++++++++++++++++++
 apps/api/tests/test_session_renewal.py   |  43 +-
 apps/api/tests/test_session_service.py   | 719 +++++++++++++++++++++++++++++++
 docs/design/phase3-auth-design.md        |  46 +-
 5 files changed, 1269 insertions(+), 24 deletions(-)
```

`git show --numstat --format="" 2990624`（逐文件增删，可与上表核对）：

| 文件 | 增 | 删 |
|---|---|---|
| `README.md` | 26 | 0 |
| `apps/api/app/services/session_service.py` | 459 | 0 |
| `apps/api/tests/test_session_renewal.py` | 29 | 14 |
| `apps/api/tests/test_session_service.py` | 719 | 0 |
| `docs/design/phase3-auth-design.md` | 36 | 10 |
| **合计** | **1269** | **24** |

> 上面这张表就是"若将来对象被 gc 掉，仍能凭文本核对提交内容"的凭证。
> 另外注意：`46 +-` 与 `36 增 10 删` 说的是同一件事（`--stat` 给的是总数，`--numstat` 拆开给）。

