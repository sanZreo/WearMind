# Phase 3 — 推送前收口（第二批：fetch 核实 + 报告审查 + 分批规划）

- 日期：2026-10-29
- 性质：**只读核对 + 仅改设计文档**。未改代码 / 测试 / 配置 / 迁移 / 依赖，未 `commit`、未 `push`、未 `git add`。
- 基线：`main` @ `b82d6a1836e4600b1d9c5f1ceda0031216065ccf`（未变）

## 0. fetch 结果

| 时点 | `origin/main` | ahead / behind | 拓扑 |
|---|---|---|---|
| fetch 前（本地陈旧 ref） | `d6d9e98`（2026-10-25） | `0 / 19` | 线性 |
| fetch 后 | **`d6d9e98`（未变）** | **`0 / 19`** | 线性、`merge-base == origin/main` |

- `git fetch --no-tags origin` 退出码 0，`FETCH_HEAD` = `d6d9e98…`（`branch 'main' of https://github.com/sanZreo/WearMind`）。
- `git merge-base --is-ancestor origin/main HEAD` → **YES**，即远端未前进、**无分叉、可快进**。
- 未执行 pull / merge / rebase / reset / cherry-pick / push。

## 1. 工作区状态（本轮前后一致）

```
HEAD      b82d6a18…（未变）
暂存区    0 个文件
已跟踪    M apps/api/app/services/auth_service.py
          M apps/api/tests/test_auth_api.py
          M apps/api/tests/test_auth_sessions.py
          M docs/design/phase3-auth-design.md
未跟踪    26 条 = 1 个新测试文件 + 24 份 docs/reports/*.md + docs/reports/audit/
```

## 2. D23 事务修复核验（读码，非重跑）

| # | 检查项 | 结论 | 证据 |
|---|---|---|---|
| 1 | try 覆盖两次 `flush` + `issue()` + `commit()` | ✅ | 118–139：`flush` 在 120/129，取响应字段 135–136，`issue` 138，`commit` 139 |
| 2 | `_safe_rollback` 不覆盖原始异常 | ✅ | 内部 `try: db.rollback() except Exception: logger.warning(...)`，无 `raise` |
| 3 | 邮箱唯一约束仍 409 | ✅ | 143 `_safe_rollback` → 144 `is_email_taken` → 145 `EmailTaken`；`errors.py` 未被改动 |
| 4 | `commit()` 结果未知已写明 | ✅ | 代码 docstring + 文档 §6.4 四条（回滚 / 原异常 / 结果未知 / 不承诺未落库） |
| 5 | E1/E2、A4/A5、401 不续期断言存在 | ✅ | `test_auth_api.py` 579/628/664/713；`test_auth_sessions.py` 353 |

定向测试（本轮实跑，非历史数字）：`test_register_transaction.py` **6 passed**；
`test_auth_api.py -k "e1 or e2 or a4 or a5"` **6 passed**；`test_auth_sessions.py -k "401_does_not_advance"` **3 passed**。
**未重跑全量**（本轮只改 Markdown）；535 仍是上一轮的实测结论，不是本轮的。

## 3. 设计文档修订（本轮唯一改动，+126 / −47）

| # | 位置 | 改动 | 理由 |
|---|---|---|---|
| 1 | §20「T7 准入」条目（1679 行） | "T7 已实现（**未提交**，见上表）" → "已实现并已提交（`2c32ef3`）"，并补"验收结论仍是有条件接受" | 与同一节状态表冲突；这是全文**唯一**一处当前状态类的旧表述 |
| 2 | 新增「Phase 3 最终状态 §E」 | 5 份入库报告逐份列"证明什么 / 快照时点 / 会读着过期的字段"，并声明报告是时点快照 | 不写这段，入库后报告里的"未提交、基线 512"会与表的"已提交、535"被当成矛盾 |
| 3 | 修订记录 | 追加第十四轮说明 | 常规 |

保留不动：§19.2 里"当时代码未提交（HEAD 仍 `2990624`）"属历史语境（第十三轮已加"后来随 `b82d6a1` 入库"）；§15/§20 的 `2990624` 均为**提交 SHA 引用**，非状态描述。

文档 1795 → **1819 行 / 223345 字节**。

## 4. 报告引用核验

- `grep -o "docs/reports/[0-9a-z.-]*\.md"` → **13 处引用 / 5 个去重目标**，**全部存在于磁盘**，**全部未跟踪**。
- 无 `docs/reports/audit/` 引用；5 份候选报告之间只互相引用 1 次（`acceptance-audit` → `t7-identity-and-sessions`），**闭包成立**。
- **悬空引用 0 个**。

## 5. 候选报告审查（方案 A）

| 报告 | 引用次数 | 敏感信息 | 重复 | 过时状态 | 结论 |
|---|---|---|---|---|---|
| `2026-10-26-phase3-t7-identity-and-sessions.md` | 2 | 6 处长串 = SHA / 测试名 | 无 | 基线 379 量级（时点） | 纳入 |
| `2026-10-27-phase3-t7-acceptance-audit.md` | 1 | 同上 + **1 处 `.workbuddy/` 目录名提及**（276 行，散文，非本机路径） | 无 | "工作区未提交" | 纳入 |
| `2026-10-27-phase3-t6-t8a-rate-limit-and-csrf.md` | 3 | 策略常量（`LOGIN_FAILURE_THRESHOLD=5` 等，设计文档 §11 已公开）+ SHA | 无 | HEAD `2990624` | 纳入 |
| `2026-10-28-phase3-t10-test-matrix.md` | 5 | SHA / 测试名 | 无 | "T4–T10 未提交" | 纳入 |
| `2026-10-29-phase3-t4-register-transaction-fix.md` | 2 | SHA / 测试名 | 无 | "未 commit"（当时属实） | 纳入 |

扫描方法：9 条规则 + **阳性对照**（9/9 命中，规则均有效）。**PEM / 云 AccessKey / argon2 PHC / DSN 内嵌凭据 / 真实邮箱 / Windows 用户名 全部 0 命中。**
跨文件重复：两两共享有效行最多 **1 行**（公共声明行），无重复段落。

## 6. 拟定分批提交清单（**未执行**）

| Batch | 文件 | 消息 |
|---|---|---|
| 1 | `apps/api/app/services/auth_service.py`、`apps/api/tests/test_register_transaction.py` | `fix(auth): roll back on every register failure path` |
| 2 | `apps/api/tests/test_auth_api.py`、`apps/api/tests/test_auth_sessions.py` | `test(auth): strengthen authentication acceptance evidence` |
| 3 | `docs/design/phase3-auth-design.md` | `docs: sync phase 3 status after D23 fix` |
| 4 | 上表 5 份报告（逐条显式路径） | `docs(reports): add referenced phase 3 evidence` |

本报告自身（`docs/reports/2026-10-29-phase3-pre-push-closeout.md`）**不入 Batch 4** —— 它是本轮过程记录，未被设计文档引用。

## 7. 未解决 / 阻塞

- **本报告写于 2026-10-29**，其中"无新增阻塞项"只针对**当时已核对的范围**，**不能**当作后续轮次的审核通过结论。
- 既有待办不变：`login()` 未包异常边界、`get_db_session` 的 `close()` 兜底无测试、D30 分层债务、①+ 未批准、`user.deleted` 无生产者、T4/T7 无人工验收结论。
- **历史提交的可运行性**（2026-10-30 更正，原文误写为"3 个历史批次提交不可独立运行"）：`35a5100`（Commit 1）与 `2c32ef3`（Commit 2）**存在已确认的依赖缺失** —— 前者引用了只在后者出现的 `app.api.deps` 名字，后者引用了只在 `b82d6a1` 才有的 `app.core.csrf`；**最终 HEAD（`b82d6a1`）已包含这些依赖**，整树可 import、可跑测试。因此不是"三个提交都不可独立运行"，而是"前两个中间树存在依赖缺口"。

## 8. 快照边界（2026-10-30 补注）

本报告的数字**全部是 2026-10-29 当次执行的结果**，不是 2026-10-30 的复验：

| 项 | 快照值 | 采集时间 | 后续是否复验 |
|---|---|---|---|
| `git fetch` 结果（`origin/main` = `d6d9e98`，ahead 19 / behind 0） | 见 §0 | 2026-10-29 | **否**（2026-10-30 未 fetch） |
| 工作区文件数（4 个 `M` + 26 个未跟踪） | 见 §1 | 2026-10-29 | 2026-10-30 复核：**28 个未跟踪**（本报告 + 仓库根新增的用户文档 `WearMind_设计方法框架与全流程步骤.md`），`M` 仍 4 个 |
| 定向测试（6 + 6 + 3 passed） | 见 §2 | 2026-10-29 | **是**，2026-10-30 复跑仍为 15 项通过（但用例已被改写，见下） |
| 全量基线 535 | 引自上轮实测 | 2026-10-29 | **否**（2026-10-30 未跑全量） |

**注意**：2026-10-30 的 A4 / A5 两个用例已被改写（A5 改比"名称 + 值"并保留重复头；A4 改走 `setup_logging()` 的生产格式化输出），因此 §2 中"6 passed"的覆盖率口径**只对 10-29 那版用例成立**。
