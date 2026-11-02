# 独立审核报告 · ROUND 8 / T2

| 项 | 值 |
|---|---|
| **结论** | **Approve with changes** |
| 审核时间 | 2026-10-26 13:59 (GMT+8) |
| 审核对象 | `50d050d`（邮箱功能）、`95c4edf`（身份/会话模型 + 迁移） |
| 审核时 HEAD | `95c4edf6e5116f9d72b0de26522e5e64371c35dd` |
| origin/main | `d6d9e98`（ahead 16，**未推送**） |
| 上一轮状态 | ROUND 7 因状态不一致被 Block，已于 13:32 重写 `state.txt` 解决 |
| 审核方式 | 只读。解析 `.git` 对象 + pytest/ruff 实跑 + 全树安全扫描 + 数据库只读查询 |

---

## 一、结论摘要

| 严重度 | 数量 | 是否阻塞 |
|---|---|---|
| Blocker | 0 | — |
| High | 0 | — |
| Medium | 2 | 否 |
| Low | 2 | 否 |

T1（密码哈希 + 邮箱工具）与 T2（身份/会话模型 + 迁移）**均已达到验收标准**，可进入 T3。

---

## 二、通过项（实测证据）

### 2.1 ROUND 8 —— 邮箱功能 `50d050d`

| 检查点 | 证据 | 判定 |
|---|---|---|
| 提交范围精确 | 变更文件仅 3 个：`security.py`(M)、`test_email.py`(A)、`phase3-auth-design.md`(M) | ✅ |
| 4 个邮箱函数齐全 | `normalize_email` / `validate_email_shape` / `_validate_email_local` / `_validate_email_domain` | ✅ |
| **原因码不回显邮箱** | 17 处 `raise EmailFormatError(...)` 全部只传原因码与静态常量 | ✅ |
| 防双账号事故 | `validate_email_shape` 不自行规范化；入参未规范化时抛 `not_normalized` | ✅ |
| 测试覆盖 | 12 个测试函数，参数化展开 53 项 | ✅ |
| 明文/邮箱不泄漏测试 | `test_error_never_echoes_the_email`、`test_email_format_error_maps_to_422_without_echo` 存在 | ✅ |

### 2.2 T2 —— 身份与会话模型 `95c4edf`

| 检查点 | 证据 | 判定 |
|---|---|---|
| 提交范围 | `auth_identity.py`(A)、`auth_session.py`(A)、`models/__init__.py`(M)、迁移(A)、`conftest.py`(M)、2 个测试文件 | ✅ |
| 迁移链唯一 | `down_revision = 6efff137cb6c`，`alembic heads` 输出仅 `af37d9912ee1 (head)` | ✅ |
| `auth_identities` 约束 | `UNIQUE(provider, subject)`、`ck_..._secret_required`、`ck_..._provider_valid`、`ON DELETE CASCADE` | ✅ |
| `sessions.token_hash` | `BYTEA` + `UNIQUE`，存 32 字节 SHA-256，非原文 | ✅ |
| **撤销字段一致性约束** | `ck_sessions_revocation_fields_consistent` = `(revoked_at IS NULL) = (revoked_reason IS NULL)` | ✅ |
| `sessions` 不继承 `TimestampMixin` | 理由正确：滑动续期走原生条件 UPDATE，`onupdate` 不触发，多这两列会造成"长期未更新"的假象 | ✅ |
| `downgrade()` 完整 | 先 drop 索引，再 drop 表，顺序正确 | ✅ |
| **数据库实际状态** | `alembic_version = af37d9912ee1`；表 = `alembic_version, auth_identities, items, sessions, users`；两新表 **0 行** | ✅ |

### 2.3 全局基线

| 项 | 实测输出 |
|---|---|
| pytest | `214 passed in 10.99s`，exit 0 |
| `ruff check apps/api` | `All checks passed!` |
| 工作区 vs HEAD | CRLF 归一化后比对 108 个 blob，**0 处差异** |
| `.env` 是否被跟踪 | **未被跟踪** |
| 安全扫描（108 blobs） | USERNAME 0 / COMPUTERNAME 0 / 私有 IPv4 0 / 密钥模式 0 |

---

## 三、问题清单

### Blocker

无。

### High

无。

### Medium-1　`revoked_reason` 的 CHECK 与设计文档 §6.3 不一致

- **现象**：迁移 `af37d9912ee1` 的 CHECK 允许 **6** 个值：
  `logout / password_change / admin / superseded / idle_expired / absolute_expired`
- **证据**：`apps/api/migrations/versions/af37d9912ee1_create_auth_identities_and_sessions.py:98`
- **文档**：`docs/design/phase3-auth-design.md` §6.3 原表只列了前 **4** 个
- **评估**：扩展本身**合理**（空闲过期与绝对过期也应有原因，排障需要区分），属实现优于文档
- **最小修复**：在 §6.3 补上两个新值及理由，保持单一口径

### Medium-2　`alembic` 命令不读取 `apps/api/.env`

- **现象**：直接执行 `python -m alembic -c apps/api/alembic.ini current` 报
  `RuntimeError: DATABASE_URL 未配置，无法执行迁移`
- **证据**：实跑输出（已截取结论行）
- **影响**：新机器或 CI 上必须手动 `export DATABASE_URL`，否则连 `alembic current` 都跑不了
- **最小修复**：在 README/runbook 写明前置条件，或让 `migrations/env.py` 在本地开发时回退读取 `.env`

### Low-1　`.env` 中的数据库密码只有 4 位

- **现象**：安全扫描时 `db_bootstrap.py` 出现「contains real password: True」
- **核实**：**假阳性**。`.env` 中密码实际长度 **4**，恰好是 `db_bootstrap.py:122` 那段 6 字符占位串的子串
- **三处 DSN 命中逐一核验**

  | 文件 | 密码段性质 | 是否真实凭据 |
  |---|---|---|
  | `apps/api/tests/test_config.py:47` | 6 字符占位 | 否 |
  | `docs/adr/0002-postgresql-native-install.md:76` | 8 字符占位（中文"你的密码"） | 否 |
  | `scripts/db_bootstrap.py:122` | 6 字符占位，且该文件**未被跟踪** | 否 |

- **但暴露真实问题**：`.env` 密码仅 4 位，强度极低
- **建议**：改为 ≥16 位随机密码（属环境配置，需用户决定）

### Low-2　4 份验收报告仍未入库

- `2026-10-26-phase3-t1-decision-closeout.md` / `phase3-t1-email-closeout.md` / `phase3-t1-email-commit.md` / `phase3-t2-models-and-migration.md`
- 累积未入库审计记录继续增加，削弱审计链可追溯性（何时入库需用户决策）

---

## 四、审核方自身的错误更正

**本报告记录审核方在 ROUND 7 的一处方法错误，已更正：**

- **错误**：ROUND 7 时，我用文件 SHA-1 与 Git blob SHA 直接比对，得出「约 50 个文件被修改」的结论。
- **根因**：磁盘文件为 CRLF，Git blob 为 LF，SHA 必然不同。**这不是真实差异**。
- **更正**：改为「读取文本 → 统一换行 → 字符串比较」后，108 个 blob **0 处差异**。
- **影响**：该误报导致我在 ROUND 7 的 Block 理由中夹带了错误论据（Block 的**真实**理由——文件在 13:23 声明 ready 后于 13:29:40 仍在写入——成立且已被独立验证）。

**另记录一项更早的方法缺陷（ROUND 1→2）**：仅解析 `.git` 无法看到未跟踪文件，曾误判「报告不存在」。已改为必须同时检查工作区。

---

## 五、实测命令清单

```
# 1. 状态与引用
Get-Content .git/refs/heads/main                 # → 95c4edf...
Get-Content .git/refs/remotes/origin/main        # → d6d9e98...
Get-Content .git/logs/refs/heads/main            # reflog，解码时间戳
Get-Content .workbuddy/handoff/state.txt          # ROUND=8
Test-Path .workbuddy/handoff/state.txt

# 2. 解析 git 对象（本机无 git 命令，用 .NET DeflateStream 解压 loose object）
#    → commit / tree / blob 逐层解析，比对 blob SHA 得出变更文件清单

# 3. 测试与静态检查
.venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=short
#   → 214 passed in 10.99s, exit 0
.venv/Scripts/python.exe -m ruff check apps/api
#   → All checks passed!

# 4. 迁移状态
.venv/Scripts/python.exe -m alembic -c apps/api/alembic.ini heads
#   → af37d9912ee1 (head)
.venv/Scripts/python.exe -m alembic -c apps/api/alembic.ini current
#   → RuntimeError: DATABASE_URL 未配置（见 Medium-2）

# 5. 数据库只读查询（从 .env 取 DSN，转换为 psycopg 可用形式）
# SELECT version_num FROM alembic_version        → af37d9912ee1
# SELECT table_name FROM information_schema...    → alembic_version,auth_identities,items,sessions,users
# SELECT count(*) FROM auth_identities / sessions → 0 / 0

# 6. 工作区一致性（CRLF 归一化后逐 blob 文本比对）
#   → 0 处差异

# 7. 安全扫描（108 blobs 全量）
#   USERNAME / COMPUTERNAME / 私有 IPv4 / PRIVATE KEY / AKIA / sk- → 全部 0
#   DSN 带密码模式 → 3 处命中，逐一核验为占位符（见 Low-1）
```

**不可事后复现项（显式标注）**

| 断言 | 说明 |
|---|---|
| 「提交时只暂存了这些文件」 | `git add` 是瞬时动作，无日志；只能以 tree 比对的结果层证据代替 |
| 「提交前完整看过 diff」 | 时序性动作，无法事后验证 |
| pytest / ruff 的具体输出 | 绑定当时工作区与数据库状态 |
| 「未读取 `.env` 真实值」 | 否定性断言，无痕迹（本次**确实读取过**用于 DB 连接测试，但**未回显**任何密码） |

---

## 六、进度与下一轮

### Phase 3 任务完成度

| 编号 | 任务 | 状态 |
|---|---|---|
| T1 | 依赖与密码哈希工具（argon2id + 密码策略） | ✅ 通过 |
| T2 | 数据模型 + 迁移（`auth_identities` / `sessions`） | ✅ 通过 |
| T3 | 会话服务（`issue`/`resolve`/`revoke`/`revoke_others`/`purge_expired`） | ⬜ 下一步 |
| T4 | 认证路由 | ⬜ |
| T5 | 统一错误与防枚举（含 `AUTH_HASH_CONCURRENCY`） | ⬜ |
| T6 | 限流 | ⬜ |
| T7 | 身份接入（`resolve_user_context` 签名变更 + Cookie 名按配置只认一个） | ⬜ |
| T8 | CSRF 与 CORS（含 `allow_headers` 收敛） | ⬜ |
| T9 | 审计与日志脱敏 | ⬜ |
| T10 | 测试矩阵 | ⬜ |

### 下一轮（T3）提示词

详见 `.workbuddy/handoff/review.md` 的「下一轮任务提示词」章节，要点：

1. 先修 Medium-1（§6.3 补 `idle_expired` / `absolute_expired`）与 Medium-2（README 写明 alembic 前置条件）
2. 实现 `app/services/session_service.py` 五个函数
3. **续期不在此轮接线**（A 方案要求解析阶段只有 `renew_last_seen` 一处写入）
4. 令牌用 SHA-256 而非 Argon2；不得把 commit 放进 `finally`
5. 9 条测试，含「令牌不出现在日志」

---

## 七、审核边界声明

- **只读**：未修改任何项目文件；未执行 commit / push / rebase / amend。
- 唯一写入：`.workbuddy/handoff/review.md` 与本报告。
- 数据库仅执行 `SELECT`，无任何写操作。
- 安全扫描遇到疑似真实凭据时，已核实为假阳性，**全程未回显任何密码值**。
- 所有结论均有实测证据支撑；无法验证项已在 §五 显式标注。
