# Phase 3 / T2 实施报告：身份与会话模型 + 迁移

- 日期：2026-10-26
- 提交：`95c4edf` `feat(auth): add identity and session models`
- 迁移：`af37d9912ee1`（`down_revision = 6efff137cb6c`）
- 结论：**T2 完成并已提交（未推送）**

---

## 1. 结论

T2 的全部范围（两个模型 + 一次迁移 + 必要测试 + 设计文档同步）已完成，`upgrade → downgrade -1 → upgrade` 往返通过，`alembic check` exit 0，全量测试 **214 passed**。已创建独立提交，**未推送**，未开始 T3。

## 2. 基线

| 项 | 起始 | 结束 |
|---|---|---|
| 分支 | `main` | `main` |
| HEAD | `50d050d82f72c415a04b3aee5c7266bf12c52c4b` ✅ 与预期一致 | `95c4edf6e5116f9d72b0de26522e5e64371c35dd` |
| 迁移 revision | `6efff137cb6c`（`alembic current` = `alembic heads`） | `af37d9912ee1`（= head） |
| `origin/main` | `d6d9e98185c3b6ba1d3bb1b2f1c1f4e7b9a2e54f` | 同左（**未移动**） |
| ahead / behind | `14 / 0` | `15 / 0` |
| 目标库 | 本机 `wearmind`（PostgreSQL 17.11），`alembic_version=6efff137cb6c`，3 张表 | 同库，5 张表 |

起始工作区无任何已跟踪文件改动、无暂存内容；8 份未跟踪报告原样保留。

## 3. 文件清单

**新增（4）**

| 文件 | 行数 | 内容 |
|---|---|---|
| `apps/api/app/models/auth_identity.py` | 99 | `AuthIdentity`，8 列 + 2 CHECK + 1 UNIQUE + 1 索引 + FK CASCADE |
| `apps/api/app/models/auth_session.py` | 128 | `Session`（表 `sessions`），9 列 + 2 CHECK + 1 UNIQUE + 1 索引 + FK CASCADE；`BYTEA` 令牌摘要 |
| `apps/api/migrations/versions/af37d9912ee1_create_auth_identities_and_sessions.py` | 124 | 一次迁移建两张表 + 两个业务索引 |
| `apps/api/tests/test_auth_models.py` | 413 | 20 项数据库行为测试 |

**修改（4）**

| 文件 | 变更 |
|---|---|
| `apps/api/app/models/__init__.py` | +8：导入并注册两个模型、`__all__` 补两项，并注明 `Session` 与 `sqlalchemy.orm.Session` 同名的处理约定 |
| `apps/api/tests/test_model_registry.py` | 5 → 19 项；`EXPECTED_TABLES` 扩为 4 表；新增 14 项约束契约断言 |
| `apps/api/tests/conftest.py` | 表存在性判据抽为 `REQUIRED_TABLES`（4 表），缺表 → skip 而不是 `UndefinedTable` |
| `docs/design/phase3-auth-design.md` | +39/−10：§6.2 / §6.3 标注已迁移与实际约束名、§15 T2 行、§16.5 迁移往返与基线、§17 迁移行、新增 §18.6（D13–D16）、§20 状态与下一步 |

**未修改**：`apps/api/migrations/versions/6efff137cb6c_create_users_and_items_tables.py`（见 §5）、`app/models/user.py`、`app/models/item.py`、`app/models/enums.py`、`app/db/*`、`app/core/*`、`pyproject.toml`、`uv.lock`、`.env`、路线图、其余文档与报告。

## 4. 模型实现

### `auth_identities`（§6.2）

| 字段 | 类型 | NULL | 默认 | 说明 |
|---|---|---|---|---|
| `id` | `BIGINT` `Identity(always=False)` | 否 | — | PK `pk_auth_identities` |
| `user_id` | `BIGINT` | 否 | — | FK `fk_auth_identities_user_id_users` → `users.id` **`ON DELETE CASCADE`** |
| `provider` | `VARCHAR(32)` | 否 | — | CHECK `ck_auth_identities_provider_valid IN ('password','github','google')` |
| `subject` | `VARCHAR(255)` | 否 | — | 规范化邮箱（password 时）；255 ≥ 邮箱上限 254 |
| `secret_hash` | `VARCHAR(255)` | **是** | — | Argon2id PHC；CHECK `ck_auth_identities_secret_required`：`provider <> 'password' OR secret_hash IS NOT NULL` |
| `email_verified` | `BOOLEAN` | 否 | `false` | 预留，不阻塞登录（D3） |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | 否 | `now()` | 继承 `TimestampMixin` |
| 唯一 | `uq_auth_identities_provider_subject (provider, subject)` | | | 重复注册的唯一裁决点 |
| 索引 | `ix_auth_identities_user_id (user_id)` | | | 查/撤某用户全部身份 |

**不做的事（按既有约束）**：没有 `before_insert` 钩子、没有函数索引、没有 `lower(subject)` —— 数据库层**零规范化**，唯一入口仍是 `app/core/security.py::normalize_email`。`test_subject_is_stored_verbatim_without_hidden_normalization` 用"大小写不同的两行可以共存"把这一点钉死，防止将来有人偷偷加第二套规则。

### `sessions`（§6.3）

| 字段 | 类型 | NULL | 默认 | 说明 |
|---|---|---|---|---|
| `id` | `BIGINT` `Identity` | 否 | — | PK `pk_sessions` |
| `user_id` | `BIGINT` | 否 | — | FK `fk_sessions_user_id_users` → `users.id` **`ON DELETE CASCADE`** |
| `token_hash` | **`BYTEA`** | 否 | — | `SHA-256(43 字符 base64url)` = **32 字节**；UNIQUE `uq_sessions_token_hash` |
| `issued_at` | `TIMESTAMPTZ` | 否 | **无** | 由 T3 显式赋值 |
| `last_seen_at` | `TIMESTAMPTZ` | 否 | **无** | 续期只改这一列 |
| `absolute_expires_at` | `TIMESTAMPTZ` | 否 | **无** | 硬上限 |
| `revoked_at` | `TIMESTAMPTZ` | 是 | — | 非空即失效 |
| `revoked_reason` | `VARCHAR(32)` | 是 | — | CHECK `ck_sessions_revoked_reason_valid`（六值） |
| `user_agent` | `VARCHAR(255)` | 是 | — | 不存 IP |
| 一致性 | `ck_sessions_revocation_fields_consistent`：`(revoked_at IS NULL) = (revoked_reason IS NULL)` | | | Q2 |
| 索引 | `ix_sessions_user_id_revoked_at (user_id, revoked_at)` | | | 列活跃会话 / 批量撤销 |

### Q1–Q3 落地

| 裁决 | 落地 |
|---|---|
| **Q1** 不继承 `TimestampMixin` | `__table_args__` 之外**不混入任何 mixin**，表只有 9 列，数据库 introspection 确认无 `created_at` / `updated_at`；并有专门测试 `test_sessions_does_not_inherit_timestamp_mixin` |
| **Q2** 加一致性 CHECK | `ck_sessions_revocation_fields_consistent`，模型与迁移两处名称逐字一致；数据库 `pg_get_constraintdef` 实测 `(revoked_at IS NULL) = (revoked_reason IS NULL)` |
| **Q3** 不加 `UNIQUE(user_id, provider)` | 未添加；`test_auth_identities_has_no_user_provider_unique` 反向断言（将来有人加会被测试拦住） |

### ORM 关系

**没有新增任何 `relationship`。** 理由：T2 没有任何代码需要在 `User` 与身份/会话之间导航；删除语义由数据库外键的 `ON DELETE CASCADE` 保证（已用测试证明），ORM 的 `cascade=` 只是便利层。加关系反而引入"关系未配置 `passive_deletes` 时 ORM 先 SELECT 再逐条删"的隐患。`test_mappers_configure_without_error` 仍通过。

## 5. 迁移审查与往返

### 审查结论（逐项对照清单）

| 检查项 | 结果 |
|---|---|
| 无 `op.drop_table` / `drop_column` / `alter_column` / 对 `users`、`items` 的修改 | ✅ 只有 2 个 `create_table` + 2 个 `create_index`（`upgrade`），2 个 `drop_index` + 2 个 `drop_table`（`downgrade`） |
| `down_revision` | ✅ `'6efff137cb6c'`，由 Alembic 自动写入，未手工编造 |
| PK / FK / UNIQUE / CHECK / NULL / server default 与模型一致 | ✅ 逐字核对；`alembic check` exit 0 是最终证据 |
| 两个外键 `ON DELETE CASCADE` | ✅ `ondelete="CASCADE"` 两处 |
| `token_hash` 是 `BYTEA` | ✅ 迁移里是 `postgresql.BYTEA()`；运行库 `pg_typeof` = `bytea` |
| 两个 CHECK 名称与 metadata 一致 | ✅ `ck_auth_identities_provider_valid` / `ck_auth_identities_secret_required` / `ck_sessions_revoked_reason_valid` / `ck_sessions_revocation_fields_consistent` |
| 唯一约束不重复建同名显式索引 | ✅ UNIQUE 内联在 `create_table`，没有额外 `create_index` |
| 索引名稳定且符合 `NAMING_CONVENTION` | ✅ `ix_auth_identities_user_id`、`ix_sessions_user_id_revoked_at` |
| `upgrade()` 顺序 | ✅ `auth_identities` → 其索引 → `sessions` → 其索引 |
| `downgrade()` 严格逆序 | ✅ `ix_sessions_user_id_revoked_at` → `sessions` → `ix_auth_identities_user_id` → `auth_identities` |
| 无数据清理 / 回填 / 触发器 / 扩展 | ✅ 完全没有 |
| 无意外 DDL | ✅ 生成时 Alembic 只报告了 4 项（2 表 + 2 索引） |

### 往返执行（真实退出码）

| 步骤 | 结果 |
|---|---|
| `alembic current`（升级前） | `6efff137cb6c`，exit 0 |
| `alembic upgrade head` | exit 0，`Running upgrade 6efff137cb6c -> af37d9912ee1` |
| introspection（升级后） | 5 张表；两表列/类型/可空/默认/约束名/索引全部与设计一致；6 个时间列均为 `timestamp with time zone` |
| 两表行数 | 0 / 0（无数据可丢，先确认再降级） |
| `alembic downgrade -1` | exit 0，`Running downgrade af37d9912ee1 -> 6efff137cb6c` |
| 降级后检查 | 两张新表已消失（`alembic_version`/`items`/`users`），`users`+`items` 结构指纹 **`8a6402fad439f5b19c6a8ca8ee420794`** 与升级前逐字节相同 |
| `alembic upgrade head`（第二次） | exit 0，结构复核与首次升级一致 |
| `alembic check` | **exit 0**，`No new upgrade operations detected.` |

> 结构指纹 = 对 `users`/`items` 的列定义（列名/类型/可空/默认）、`pg_constraint` 定义、`pg_indexes` 定义三者排序后取 md5。升级前、降级后两次计算结果相同。

### 历史迁移未被修改（双重证据）

- `git diff --stat -- apps/api/migrations/versions/6efff137cb6c_create_users_and_items_tables.py` → **无输出**
- 工作区文件 blob `db8ccbb45d38192bbd1135d22be6d0030a421578` ≡ `HEAD` 中该路径的 blob（`git rev-parse HEAD:...`）→ 同一字节流
- `git log --oneline -- <该文件>` 仍只有 `6c16eeb feat: initial WearMind baseline (Phase 0-2.5)` 一条

## 6. 测试结果

| 命令 | 退出码 | 结果 |
|---|---|---|
| `pytest apps/api -p no:cacheprovider --tb=short -o addopts="" -q`（升级前，仅两个文件） | 0 | `19 passed, 20 skipped` —— 新库测试因表未建而 skip，证明 `REQUIRED_TABLES` 闸门生效 |
| 同上（全量，首次） | **1** | `1 failed, 213 passed` —— 我自己写的 `test_token_hash_...` 前置断言失败：假令牌常量 46 字符而非 43 |
| 同上（修复后） | 0 | **`214 passed in 8.57s`**，0 failed / 0 skipped |
| 同上（格式化后） | 0 | **`214 passed in 9.08s`** |
| 同上（提交前最终） | 0 | **`214 passed in 9.34s`** |
| `ruff check apps/api` | 0 | `All checks passed!` |
| `ruff format --check`（本轮 7 个 py 文件） | 0 | `7 files already formatted` |
| `uv lock --check` | 0 | `Resolved 46 packages in 1ms` |
| `alembic check` | 0 | `No new upgrade operations detected.` |
| `git diff --check` / `--cached --check` / `HEAD^ HEAD --check` | 0 / 0 / 0 | 无输出 |

**数量对账**：180（T1 基线）− 5（旧 `test_model_registry`）+ 19（新 registry）+ 20（`test_auth_models`）= **214**。

**失败的 1 项如实记录**：第一版把令牌常量手写成 46 字符，被"传输形态固定 43 字符"的前置断言当场抓住。修复方式是改为由 32 字节源做 `base64url` 去填充**推导**出 43 字符（`_transport_token()`），不再手写常量。这不是放宽断言，而是让断言的前置条件自己可证。

**未做真实双连接并发测试**（Q4 / D16）：`test_auth_models.py` 里所有唯一约束用例都是单连接 + `begin_nested()`（SAVEPOINT）触发真实 `IntegrityError`。这只证明"约束存在且真的会拒绝重复"，**不证明并发安全**，文件与文档均写明。

## 7. Q4 限制

明确未进行、也无法用当前测试基建进行的项目：

- 两个独立连接同时 `INSERT` 同一个 `(provider, subject)` → 只有一个成功、另一个 23505。当前隔离策略是"外层事务 + 统一 rollback"，开第二个连接就会真往开发库写数据，因此不做。
- 并发撤销与续期的竞态（`renew_last_seen` 的 `rowcount` 语义已在 `test_session_renewal.py` 用独立连接验证过，但那是 T1 的 S1 测试，不是本轮的并发注册）。

留给 T10 或专门的并发测试方案（需要独立测试库或独立 schema）。

## 8. Git 状态

| 项 | 值 |
|---|---|
| 提交哈希 | `95c4edf6e5116f9d72b0de26522e5e64371c35dd` |
| 标题 | `feat(auth): add identity and session models` |
| 文件 | 8 个：新增 4（三个模型/迁移 + 一个测试）、修改 4；`1003 insertions(+), 10 deletions(-)` |
| ahead / behind | `15 / 0`（未推送） |
| 工作区 | 无已修改未提交文件、无暂存内容；**8 份原有未跟踪报告原样保留** |
| 暂存方式 | 逐文件 `git add <path>` 共 8 次；未用 `git add -A` / `.` / `commit -a`；未 amend |
| 秘密扫描 | 对 staged diff 跑 `DATABASE_URL=` / 带凭据连接串 / 私钥块 / `password=` 四类模式：**无匹配**；`docs/reports` 未被暂存 |
| 提交前清理 | `git diff --check` 曾报一次 `new blank line at EOF`（文档末多一个空行），已修正后重新暂存 |

## 9. 遗留问题

1. **`Session` 类名与 `sqlalchemy.orm.Session` 同名**。这是设计文档 §15 指定的类名，T2 按设计实现，并在 `app/models/__init__.py` 与测试文件里显式说明：同时需要两者的模块必须 `from sqlalchemy.orm import Session as DbSession`。**这是长期可读性负担，不是当前缺陷**；若希望改成 `AuthSession`，需先改设计文档再改代码。
2. **`user_agent` 的截断语义仍未定**（设计未明确）。列宽 `VARCHAR(255)`，按字符还是按字节截断、超长是截断还是拒绝，由 T3 写入时决定。已在模型 docstring 标注。
3. **`absolute_expires_at` 无索引**（设计未要求）。`purge_expired` 全表扫；数据量小可接受，T3 若需要再加迁移。
4. **`test_session_renewal.py` 仍用 `pg_temp.sessions` 临时表**（只有 `id`/`last_seen_at` 两列）。它靠 `search_path` 遮蔽真实表，因此 T2 建表后该测试**依然通过但不再覆盖真实 schema**。T2 按最小改动未触碰；**T3 应改为打真实表**，否则真实列改名不会被发现。
5. **`docs/planning/phase3-auth-design-review.md` 的 Q1–Q5 与 §6.4 的路线图建议仍未回填**（属既有文档欠账，不在 T2 范围）。本次只在主设计文档里补齐 D13–D16。
6. **迁移文件被 `ruff format` 重排过**（引号与换行），语义未变。历史迁移 `6efff137cb6c` 同样不满足 `ruff format --check`，属既存欠账，本轮**未**改它。
7. 环境：三处 `LF will be replaced by CRLF` 警告是仓库既有换行策略，未做任何换行转换。

## 10. 推送状态

**未执行 `git push`。** 远端 `origin/main` 仍为 `d6d9e98185c3b6ba1d3bb1b2f1c1f4e7b9a2e54f`，本地领先 15 个提交。

---

### 声明

- 未修改历史迁移（blob 哈希与 `HEAD` 一致）。
- 未引入 T3 或后续功能：没有会话签发/校验/撤销、没有注册登录路由、没有 CSRF、没有限流、没有密码找回。
- 未修改依赖和锁文件（`uv lock --check` exit 0，`pyproject.toml` 无改动）。
- 未推送远端。
- 所有验证结果均来自本轮实际执行，退出码与输出见 §5 / §6。
