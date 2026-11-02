# Phase 3 / Round 23 —— T9 审计与日志脱敏 + 两项裁决落地

日期：2026-10-28
HEAD：`2990624491a3969da6fba80b445f6c6a9a2d320c`（**未变、未提交**）
基线：476 passed → **512 passed**
范围：两项裁决（`DELETE` 撤销原因、`password` 响应形状）、T9（红色脱敏 + §12 事件 + 401/403 成因）、文档同步

---

## 0. 基线与交付面

| 项 | 值 |
|---|---|
| 分支 / HEAD | `main` / `2990624`（未变）；`origin/main = d6d9e98`，ahead 16 |
| 暂存区 | **空**（未 `git add`） |
| pytest | **512 passed**（476 + 36），exit 0 |
| ruff | `All checks passed!`；本轮 12 个文件 `format --check` 全部 `already formatted` |
| `git diff --check` | exit 0 |
| 设计文档 | 188259 → **198144** 字节，1585 → 1656 行（本轮 +68/−? 见 §5） |

新增：`app/core/redact.py`（152 行）、`app/core/audit.py`（153 行）、`tests/test_redact.py`（226 行 / 15 项）、`tests/test_audit_log.py`（446 行 / 19 项）。
修改：`core/logging.py`、`core/middleware.py`、`services/session_service.py`、`services/identity.py`、`services/auth_service.py`、`api/deps.py`、`tests/test_session_service.py`（+2 项）、`tests/test_auth_api.py`（1 处阳性对照改用事件名）、`docs/design/phase3-auth-design.md`。

---

## 1. 两项裁决落地

### 1.1 `DELETE /auth/sessions/{id}` 的撤销原因：`admin` → `logout`

```diff
-#: ⚠️ **语义待复核（2026-10-27）**：`admin` …更贴切的取值是 `logout`。
-#: 本轮按任务说明实现为 `admin`…
-SESSION_DELETE_REASON = "admin"
+#: **2026-10-27 裁决改为 `logout`**（Round 22 曾按任务说明写成 `admin`）：
+#: §6.3 对 `admin` 的定义是"被管理员踢掉"，而本端点是用户在自己的设备列表里
+#: 删掉自己的一台设备 —— 不是管理员行为。审计日志里这个值会被当事实读。
+#: 代价是"退出当前设备"与"删掉其他设备"在审计里目前无法区分；要区分须**新增**
+#: 枚举值（如 `device_deleted`）+ 一个 CHECK 约束迁移 —— 本阶段不做（不建迁移）。
+SESSION_DELETE_REASON = "logout"
```

- 新用例 `test_deleting_another_session_records_logout_reason`：断言事件里 `reason=logout`、**且** `reason=admin` 不出现。
- 三条既有 `reason="admin"` 引用在 `test_session_service.py`（T3 的构件级测试，把 `admin` 当**任一合法取值**用）—— 保持不变，它们测的不是本端点。
- 文档：§6.3 的枚举说明段追加"本端点记 `logout` + 将来区分需新增 `device_deleted` 与 CHECK 迁移"；§14 的 `DELETE` 行补注。

### 1.2 `POST /auth/password` 的响应形状：保持 `200 {revoked_sessions: N}`

实现未改。文档补登（§14）：

> **响应 `200 {revoked_sessions: N}`**（§13 U11 要求"需在响应里明确告知"；204 无法告知，故用响应体）

---

## 2. `redact()` 的覆盖面：四类 × 三层

`apps/api/app/core/redact.py` 是**唯一**规则表（调用方只允许 `from app.core.redact import redact_text`，不得自写正则）。

| 类别 | 形态判据 | 处置 | 在哪一层生效 |
|---|---|---|---|
| **四个头** | 键名 `cookie` / `set-cookie` / `authorization` / `x-csrf-token` | 整个值 → `<redacted>` | ③ `redact_value()`（键名优先，即使值"不像"令牌也整体屏蔽） |
| **会话令牌** | **恰好** 43 个 base64url 字符，且两侧不得再接同类字符 | → `<token>` | ② `redact_text()`（出站过滤器） |
| **邮箱** | `local@domain.tld`（比 `validate_email_shape()` 宽） | → `<email:fp=前 8 位哈希>` | ② 同上；① 审计层只接受 `email_fingerprint()` |
| **PHC 串** | `$argon2id$v=…$m=…,t=…,p=…$salt$hash` | → `<phc>` | ② 同上 |

**三层防线**：

| 层 | 位置 | 覆盖 | 谁来测 |
|---|---|---|---|
| ① 源头不写 | `audit.py` 的函数签名 | 根本收不到凭据 | `caplog`（看到的是**未脱敏** record）→ 测的就是这一层 |
| ② 出站过滤 | `RedactionFilter` 挂在 `setup_logging()` 的 handler 上 | `msg` / `args` / `extra_fields` | 直接调过滤器断言改写结果；另有"过滤器真的挂上了"的接线断言 |
| ③ 键名屏蔽 | `redact_value(key, value)` | 四个头按名整体屏蔽，并递归处理 mapping | `test_sensitive_header_names_mask_the_whole_value` |

**为什么过滤器必须挂在 handler 而不是 logger**：logger 名随模块变化（`logging.getLogger(__name__)`），逐个挂必然漏掉新模块；handler 是唯一出口。

### 2.1 实现过程中被测试抓出来的一个真实缺陷

最初邮箱正则用了 RFC 5322 的 atext 全集（含 `/`），结果：

```
redact_text("https://x.test/user.name+tag@example.com")
→ "https:<email:fp=560d99ef>"        # 协议、主机名、路径全被当成邮箱的一部分吃掉
```

安全上无害（该藏的都藏了），但排障时丢掉了唯一有用的部分。**已改为排除 `/` 与 `:`**，并把这个取舍写进注释与测试（`test_non_sensitive_headers_are_still_text_redacted`）。代价是形如 `a/b@example.com` 的极罕见地址会被切成两段（后半段仍被脱敏）。

---

## 3. §12 六个事件的实现对照

| 事件 | 实现函数（`app/core/audit.py`） | 生产者 | 记录字段 | 禁止记录的 | 测试 |
|---|---|---|---|---|---|
| `auth.login.success` | `login_succeeded()` | `auth_service.login()` | `user_public_id`、`session_id`、`user_agent`（先 `safe_text`） | 密码 / 令牌原文 / 令牌哈希 | `test_login_success_event_carries_fields_and_no_secrets` |
| `auth.login.failure` | `login_failed()`、`login_rate_limited()` | `login()` 两条失败路径 + `guard_login_attempt()` 的 429 | `reason`∈{`no_identity`,`bad_password`,`rate_limited`}、`email_fp` | 明文密码、完整邮箱 | `…carries_reason_and_fingerprint`、`test_rate_limited_login_is_recorded_as_a_login_failure` |
| `auth.logout` | `logged_out()` | `auth_service.logout()`（**仅 `rowcount==1`**） | `session_id` | — | `…emitted_once_per_real_revocation`、`…requires_an_actual_revocation` |
| `auth.session.revoked` | `session_revoked()` | `revoke_session()`；`change_password()` 的批量撤销 | `session_id`（单条）/ `count`（批量）、`reason` | — | `…records_logout_reason`、`…password_changed_event…` |
| `auth.password.changed` | `password_changed()` | `change_password()` | `user_public_id`、`revoked_sessions` | 新旧密码、`secret_hash` | `…carries_count_and_no_password` |
| `user.deleted` | `user_deleted()` | **无**（Phase 3 无 `/auth/delete-account`） | `user_public_id`、`cascaded` | 邮箱、密码哈希 | `test_user_deleted_event_shape`（只验形状，不假装被端点触发） |

**没有发明的两个事件**：注册（表里没有，且紧跟自动登录已被 `auth.login.success` 覆盖，仍是 `account registered: user_public_id=…`）、改密被拒（表里没有，仍是 `logger.warning`，不含凭据）。

**结构性保证**：`test_audit_helpers_cannot_accept_raw_credentials` 用 `get_type_hints` 断言 9 个函数的签名里没有 `password` / `new_password` / `current_password` / `token` / `raw_token` / `secret_hash`。**收不了的参数写不进日志。**

**批量撤销只记 count 的理由**：`revoke_others` 只回条数、不回 id 列表；要逐条 id 得让它 `RETURNING id`，那是改 T3 已定稿的构件级服务，不在 T9 范围。文档里写明了这个取舍。

---

## 4. 401/403 的成因：只进日志，响应不变

| HTTP | 事件 | `reason` | 记录点 |
|---|---|---|---|
| 401 | `auth.session.rejected` | `unknown` / `revoked` / `absolute_expired` / `idle_expired` / `not_rejected`（**警报**） | `identity._context_from_session()` → `session_service.describe_rejection()` |
| 401 | `auth.context.missing` | `no_cookie` / `user_missing` | `identity.resolve_user_context()` |
| 403 | `http.origin.rejected` | `missing` / `not_in_whitelist` | `deps.require_origin()` |
| 403 | `http.csrf.rejected` | `missing` / `invalid` / `expired` | `deps._verify_csrf_if_session()`（**原样重抛**） |
| 429 | `auth.login.failure` | `rate_limited` | `deps.guard_login_attempt()` |

**`describe_rejection()` 的设计**：
- 它是**失败路径上的第二条查询**（按 `token_hash` 唯一索引点查）。`resolve` 的判据全在 SQL 里、`None` 说不清是哪条；改 `resolve` 的返回值会动 T3 已定稿契约，所以宁可在**已经要 401** 的路径上多查一次（开销由 T6 限流兜住），成功路径一次都不付。
- **两份判据必须互为补集**：`resolve` 用 `> now()`，`describe_rejection` 用 `<= now()`。方向或常量改错**不会让任何行为测试红掉，只会让日志说谎** —— 由 `test_describe_rejection_agrees_with_resolve` 对四种构造状态逐一验证"resolve 拒绝 ⟺ 成因 ≠ `not_rejected`"，并由变异 M14 证明它能红。
- `Origin` 的**值**不进日志（客户端可控，写进去等于给日志注入开口子），只记分类。

---

## 5. 阳性对照的具体写法（本轮最关键的证据）

日志类测试最容易的假绿是"没抓到日志"被当成"没有泄漏"。因此**每条**"无泄漏"断言都配一条"该出现的出现了"：

```python
# 1) 先证明日志真的抓到了（否则下面的断言全是空转）
assert "event=auth.login.success" in text
assert "user_public_id=" in text and "session_id=" in text

# 2) 再证明抓到的日志里没有秘密
assert email not in text
assert PASSWORD not in text
assert raw_token not in text
assert hash_session_token(raw_token).hex() not in text
```

```python
# 红脱敏自身也要有阳性对照：一个恒返回 MASK 的过滤器能通过所有"没有密码"的断言
assert redact_text("GET /api/v1/items -> 200 (12.3ms)") == "GET /api/v1/items -> 200 (12.3ms)"
assert "auth.login.success" in record.getMessage()   # test_filter_is_not_masking_everything
```

```python
# 访问日志：先证明"这次请求被记了"，再证明四个头的值一个都没进
assert "GET /api/v1/auth/me -> 200" in text
assert raw_token not in text and csrf_token not in text
assert "super-secret-value" not in text          # Authorization 的值
assert "trace-value-not-secret" not in text      # 对照头（不敏感）也没进 —— 证明根本没记头
```

```python
# 成因测试：同一份响应体 vs 不同的日志
assert error["code"] == "authentication_required" and error["details"] is None
assert f"event=auth.session.rejected reason={expected_reason}" in caplog.text
```

**一处必须解释的测试机制**：`caplog` 的 handler **不走** `RedactionFilter`，所以它看到的是**未脱敏**的 record。这正好让"源头不写"与"出站过滤"分开测：`caplog` 的断言检验第 ① 层（源头），过滤器自身由 `test_redact.py` 直接调用来检验。若两者混在一起，"源头写了、过滤器救了"会被判成通过。

---

## 6. 变异实验：15/15 KILLED（其中 1 条暴露了测试本身的缺陷）

| # | 变异 | 结果 | 被杀的用例 |
|---|---|---|---|
| M1 | 令牌规则不替换 | KILLED (4) | `test_token_is_replaced_…`、`…length_is_exact…`、`…multiple_secrets…` 等 |
| M2 | PHC 规则失效 | KILLED (2) | `test_phc_is_masked_as_a_whole`、`…multiple_secrets…` |
| M3 | 邮箱不留指纹（置空） | KILLED (2) | `test_email_becomes_a_fingerprint…`、`…non_sensitive_headers…` |
| M4 | 过滤器没挂到 handler | KILLED (1) | `test_setup_logging_installs_the_filter_on_the_handler` |
| M5 | 过滤器把所有内容都抹掉 | KILLED (2) | `test_filter_rewrites_…`、`test_filter_is_not_masking_everything` |
| M6 | `safe_text` 不清理控制字符 | KILLED (1) | `test_safe_text_removes_control_characters` |
| M7 | 登录失败记明文邮箱 | KILLED (1) | `…carries_reason_and_fingerprint` |
| M8 | 401 成因不进日志 | KILLED (4) | `test_401_cause_is_logged_…`（三种成因）+ unknown |
| M9 | Origin 成因恒为 `missing` | KILLED (1) | `test_origin_rejection_cause_is_logged[not_in_whitelist]` |
| M10 | CSRF 被拒时不记日志 | KILLED (2) | `test_csrf_missing_and_invalid_…`、`test_csrf_expired_cause_…` |
| **M11** | **幂等退出也记事件** | **首次 SURVIVED → 补测后 KILLED** | 见下 |
| M12 | 限流失败不记事件 | KILLED (1) | `test_rate_limited_login_…` |
| M13 | 自删设备退回 `admin` | KILLED (1) | `test_deleting_another_session_records_logout_reason` |
| M14 | 成因判据方向写反 | KILLED (1) | `test_describe_rejection_agrees_with_resolve` |
| M15 | 改密不发 `password.changed` | KILLED (1) | `…carries_count_and_no_password` |

### M11 第一次存活，是我的测试没区分力（已修，值得记录）

原用例通过 HTTP 连按两次退出，断言"只出现一条 `event=auth.logout`"。但**会话一旦撤销，后续请求根本解析不出身份**，`auth_service.logout` 连被调用的机会都没有 —— 于是 `if revoked:` 改成 `if True:` 也不会红。**那条断言永远成立，等于没测。**

补了一条**服务级**用例 `test_logout_event_requires_an_actual_revocation`：直接调 `auth_service.logout()` 两次（第二次 `rowcount == 0`），断言第二次不记事件。重跑 M11 → KILLED。

同时把原 HTTP 用例的 docstring 改成如实说明它**只能**证明"重复请求不会再冒出一条事件"，并指向真正的判据所在。

---

## 7. 设计文档同步（+68 行，五组）

| # | 位置 | 改动 |
|---|---|---|
| 1 | §6.3 | `DELETE` 撤销原因定为 `logout`；写明"将来区分需新增 `device_deleted` + CHECK 迁移"；实现收在一个常量里 |
| 2 | §14 | `POST /auth/password` 补 `200 {revoked_sessions: N}` 与理由；`DELETE /auth/sessions/{id}` 补"撤销原因记 `logout`" |
| 3 | §12 | 六事件 ↔ `audit.py` 的逐条对应表；两个"没有发明的事件"；"签名里没有凭据参数"的结构性保证；中间件落地说明 + 对应用例名 |
| 4 | §12.1 | `redact()` 三层防线表 + 四类形态表 + 三条易错细节（PHC 先于令牌、邮箱正则不含 `/`、过滤器覆盖不到异常堆栈） |
| 5 | **新增 §12.3** | 401/403/429 成因事件表 + 三条实现约束（第二条查询、互补集、响应体不改） |
| 6 | §15 / §20 | T9 行改为已完成（注明实际依赖 `{T7, T8a}`、`user.deleted` 无生产者）；§20 新增 T9 行、"下一步"→ **T10**、基线 → **512**；末尾加第十轮修订说明 |

**核验**：`git diff --check` exit 0；表格列数一致性脚本全量扫描 → 无异常；`##` 级标题 21 个（未变）。

---

## 8. 四条边界声明

1. **未做 T10**：并发续期、撤销与续期竞态、端点级 50 条上限等缺口仍在 §20 末尾清单里，一项没动。
2. **未改 HEAD、未提交**：`2990624` 未变；未 `commit` / `push` / `amend` / `reset` / `clean`；未用 `git add -A`；暂存区为空。
3. **未建迁移、未改 `.env`、未动依赖**；`models/`、`migrations/` 零改动。
4. **`user.deleted` 没有生产者**：Phase 3 没有删号端点（§19），该函数只按 §12 表格落位 + 形状测试，**不假装它已被某个端点触发**。限流仍是单实例、单 worker（D12）边界。

---

## 9. 一处待你确认

`app/audit.py` 里我新增了**五个 §12 原表没有的成因事件**（`auth.session.rejected` / `auth.context.missing` / `http.origin.rejected` / `http.csrf.rejected` + 复用 `auth.login.failure reason=rate_limited`）。这是任务 3.3 的直接要求，但它确实扩了 §12 的事件清单，已写进新增的 §12.3 供你确认——如果希望成因事件用另一套命名前缀（例如 `diag.` 而不是 `auth.`/`http.`），改 5 个字符串即可，测试断言跟着改。
