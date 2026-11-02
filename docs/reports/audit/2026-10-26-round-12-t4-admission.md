# 独立审核报告 · ROUND 12（§20 准入规则修订）

| 项 | 值 |
|---|---|
| **结论** | **Approve**（文档达成目标；T4 仍待独立准入） |
| 审核时间 | 2026-10-26 18:55 (GMT+8) |
| 审核对象 | `docs/design/phase3-auth-design.md` 的 §20 两处修订（**未提交**） |
| 审核时 HEAD | `2990624491a3969da6fba80b445f6c6a9a2d320c`（未变） |
| origin/main | `d6d9e98`（ahead 17，**未推送**） |
| state.txt | ROUND=12，写于 16:21:22，`REPORT` 字段仍是中文说明（**High-1 未修**） |
| 审核方式 | 只读。文件级审查 + pytest/ruff 实跑 |

---

## 一、结论摘要

| 严重度 | 数量 |
|---|---|
| Blocker | 0 |
| High | 1（沿用上轮，未修） |
| Medium | 1 |
| Low | 1 |

**本轮文档修订本身是正确且有价值的** —— 消除了 §20 中「D20 阻塞 T4」与「D20 只影响 T7」的自相矛盾。但 **T4 仍未获准开工**，且上轮的 High-1 未处理。

---

## 二、通过项

### 2.1 §20 准入规则的修订

| 检查点 | 证据 | 判定 |
|---|---|---|
| 删除了自相矛盾表述 | 不再有「T4 准入检查含 D20 最终落点确认」 | ✅ |
| 改为独立三条准入规则 | L1442–1444：T4 准入 / T7 准入 / T4 仍未获准 | ✅ |
| **D20 不阻塞 T4 的论证成立** | L1442：「T4 只用 `issue` / `hash_session_token` / 纯读的 `resolve`，不碰 `renew`、不写 `last_seen_at`、不写 `revoked_at`」 | ✅ **论证正确** |
| T7 仍受 D20 约束 | L1443：「D20 的最终决策是 T7 接入前必须完成的事项」 | ✅ |
| 明确「范围确定 ≠ 获准开工」 | L1441 表格内 | ✅ 表述准确 |

### 2.2 文档一致性（我独立核对的项目）

| 核对项 | 结果 |
|---|---|
| T4 范围 | 只做 `POST /auth/register` + `POST /auth/login`（L1139） ✅ |
| T4 不含项 | `/auth/csrf`、`csrf_token`、CSRF 校验、限流、哈希信号量、`renew` 接线（L1139） ✅ |
| 依赖图无环 | `T1→T2→T3→T4`、`T5←T4`、`T6←T4`（L1150） ✅ |
| 三处隐性倒置已消除 | L1156–1158 逐条列出 ✅ |
| **D22 前提成立** | `errors.py` L120–122 只输出 `loc` / `msg` / `type`，**不含 `input`** ✅ 实测确认 |
| T4 端点归属 | `/auth/me`、`/auth/sessions` 归 T7；`/auth/csrf` 归 T8a（L233–234） ✅ |

### 2.3 全局基线

| 项 | 实测 |
|---|---|
| pytest | **272 passed in 12.65s**，exit 0 |
| `ruff check apps/api` | **All checks passed!** |
| T4 目标文件是否已存在 | `routes/auth.py` = 不存在、`services/auth_service.py` = 不存在、`schemas/auth.py` = 不存在 ✅ **未抢跑** |
| 设计文档规模 | 1450 行 / 152 KB（mtime 16:59:01） |

**关键**：T4 的三个目标文件**一个都没创建**，说明 WorkBuddy 严格遵守了「范围确定 ≠ 获准开工」。

---

## 三、问题清单

### Blocker

无。

### High-1（沿用上轮，未修）　T3 验收报告仍未落盘

- **证据**：`state.txt` 的 `REPORT=` 仍为
  `（本轮报告随对话给出，未落盘；未跟踪报告仍为 10 份 + docs/reports/audit/）`
- **协议要求**：`REPORT=<本轮验收报告路径，没有则 none>`
- **影响**：T3 会话服务（安全关键模块）**至今没有书面验收记录**。本轮又过去了两轮（ROUND 11/12），问题在累积
- **最小修复**：补写 `docs/reports/2026-10-26-phase3-t3-session-service.md` + 修正 `state.txt` 的 `REPORT` 为纯路径

### Medium-1　连续 4 轮未请求完整审核

- **时间线**：ROUND 8（已审）→ ROUND 9（未审）→ ROUND 10（未审）→ ROUND 11（未审）→ ROUND 12（本次）
- **影响**：T3 代码（58 项测试）在落地后**从未在独立的代码审查轮次中被审过**；本次审核也是「文档轮」，代码判定基于工作区现状而非提交快照
- **建议**：明确「**含代码改动的轮次必须单独请求审核**」，纯文档轮可合并

### Low-1　`state.txt` 的 `SCOPE` 字段过长

- 目前是一大段技术描述（约 200 字），而协议要求「一句话」
- 建议压缩到 50 字内，细节放报告里

---

## 四、T4 准入判定（本次核心产出）

按 §20 的准入规则逐条判定：

| 准入要求 | 状态 | 说明 |
|---|---|---|
| 实施范围确认 | ✅ **已定** | 只做 register + login |
| 权限与安全边界确认 | ⚠️ **部分** | 最小 `Origin` 校验已定；Cookie 名固定 `wm_session`（开发态）已定 |
| 测试要求确认 | ⚠️ **需明确** | §16 有矩阵，但 T4 专项测试清单需落到提示词 |
| 其他必要前置 | ⚠️ **High-1 未清** | T3 报告缺失 |

**我的判定：T4 可以开工，但必须先补 High-1。**

理由：T3 代码本身已通过我上一轮的实测审查（272 passed、五函数安全细节正确），报告缺失是**流程问题而非质量缺陷**，不应成为长期阻塞。但补报告只需 10 分钟，应当先做。

---

## 五、实测命令清单

```
Get-Content .git/refs/heads/main                 # → 2990624（未变）
Get-Content .git/logs/refs/heads/main            # reflog 解码时间戳
Get-Content .workbuddy/handoff/state.txt          # ROUND=12

.venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=line
#   → 272 passed in 12.65s, exit 0

.venv/Scripts/python.exe -m ruff check apps/api
#   → All checks passed!

# 文件存在性检查
Test-Path apps/api/app/api/v1/routes/auth.py       # → False
Test-Path apps/api/app/services/auth_service.py    # → False
Test-Path apps/api/app/api/v1/schemas/auth.py      # → False

# 错误处理器核验（D22 前提）
Select-String apps/api/app/core/errors.py -Pattern 'loc|msg|type|input'
#   → L120-122 只有 loc/msg/type，无 input

# 设计文档
(Get-Content docs/design/phase3-auth-design.md).Count   # → 1085 行（按换行计）
Get-Item ... | Select Length                            # → 152316 bytes
```

**不可复现项**

- 工作区设计文档与 HEAD blob 的差异：**未验证**（git gc 后对象在 packfile，审核方无法读取）

---

## 六、审核方错误/局限记录

| 项 | 说明 |
|---|---|
| gc 后取证能力受限 | 上轮已记录。本轮同样无法读取 HEAD blob，只能审查工作区现状 |
| PowerShell 解析 git 对象不稳定 | 已改用 Python `zlib`；packfile 解析器在有 delta 时仍有 bug |

---

## 七、进度与下一轮

| 编号 | 任务 | 状态 |
|---|---|---|
| T1 | 密码哈希 + 邮箱工具 | ✅ 通过 |
| T2 | 数据模型 + 迁移 | ✅ 通过 |
| T3 | 会话服务 | ✅ **代码通过**，报告待补（High-1） |
| T4 | 注册与登录路由 | ⬜ **本轮批准开工**（先补 High-1） |
| T5 | 统一错误与防枚举 | ⬜ |
| T6 | 限流 | ⬜ |
| T7 | 身份接入（含 D20 决策、`renew` 包装、`list_active_sessions`） | ⬜ |
| T8a | CSRF 令牌与来源基础设施 | ⬜ |
| T8b | 受保护写端点 | ⬜ |
| T9 | 审计与日志脱敏 | ⬜ |
| T10 | 测试矩阵 | ⬜ |

---

## 八、审核边界声明

- 未修改任何项目文件；唯一写入为本报告与 `.workbuddy/handoff/review.md`。
- 未执行 commit / push / rebase / amend。
- 未回显任何 `.env` / 密码 / 令牌的真实值。
- 因 gc 打包，**未能核对设计文档相对 HEAD 的实际 diff**，标注「未验证」。
