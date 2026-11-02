# 独立审核报告 · ROUND 1–5 汇总（补录）

| 项 | 值 |
|---|---|
| **结论** | Approve with changes（逐轮见下表） |
| 补录时间 | 2026-10-26 14:5x (GMT+8) |
| 说明 | 本文件为 ROUND 1–5 审核结论的**事后汇总存档**。当时这些结论仅存在于对话中与 `review.md`，未产出独立报告文件。按用户 2026-10-26 的新要求，此后每轮都会产出独立报告。 |

> ⚠️ **性质声明**：本文档为**事后汇编**，不是当时即时产出的原始记录。
> 结论与证据来自各轮审核时的实测，但部分细节（如测试耗时）无法完整回溯，
> 已在对应位置标注。

---

## 汇总表

| 轮次 | 日期 | 审核对象 HEAD | 结论 | 主要问题 |
|---|---|---|---|---|
| ROUND 1 | 2026-10-25 16:45 | `c52efed` | Approve with changes | H-1 §3 快照自描述失效；H-2 提交计数错误；M-1 审核方误判 |
| ROUND 2 | 2026-10-25 17:00 | `06726f8` | Approve with changes | H-1 六项代码缺陷未解；审核方撤回 M-1 |
| ROUND 3 | 2026-10-25 17:33 | `2657b90` | Approve with changes | H-1 S1 待决策；M-1 `UserOrigin.authenticated` 未验证 |
| ROUND 4 | 2026-10-25 18:49 | `5b8b57c` | **Approve**（首个无 High 以上） | M-1 `renew_last_seen` 无调用方（属预期） |
| ROUND 5 | 2026-10-25 19:00 | `de86e7f` | 未独立出具（并入 ROUND 8 复查） | — |

---

## ROUND 1 —— Phase 2.8 文档收口（`c52efed`）

### 通过项

- `841bd80` 只改路线图、`c52efed` 只改设计文档
- §12 会话时长已独立为 `[x]` 项（方案②落地）
- §3 基线已更新；§11 已切换到 Phase 3 / 3.0
- Cookie 名「只认一个」写入设计文档 §9.1
- `resolve_user_context` 签名变更写入 T7
- `ruff check` 通过；测试 104 passed

### 问题

| 级别 | 编号 | 内容 |
|---|---|---|
| High | H-1 | §3 把「未来会再产生 2 个提交」写进快照，与实测 ahead=3 冲突 |
| High | H-2 | 线路图写「`6c16eeb` 之后已有 8 个提交」，实测为 11 |
| Medium | M-1 | 审核方误判验收报告「不存在」——见下方错误更正 |

### 审核方错误更正

**M-1 为误判，已撤回。** 原因：审核方仅解析 `.git` 对象，而**未跟踪文件不存在于任何 `.git` 对象中**，tree 视角结构性地看不到它们。修正：此后必须额外检查工作区文件系统。

---

## ROUND 2 —— 修复 H-1/H-2（`06726f8`）

### 通过项

- H-1 已修：§3 改为「只记录书写时刻实测值，本节不预测后续提交数量」
- H-2 已修：改为「以 `git rev-list --count 6c16eeb..HEAD` 实测为准」
- M-1 已补：验收报告 551 行，含 diff、命令、测试、ruff 输出
- 测试 104 passed；`ruff check` 通过
- 安全扫描 98 blobs 无命中

### 问题

| 级别 | 编号 | 内容 |
|---|---|---|
| High | H-1 | WorkBuddy 自报 6 项代码缺陷（§9.1–§9.6），全部标注未解决，阻断 T1 |
| Medium | M-1 | 审核流程盲区需制度化（未跟踪文件检查） |

### 关键发现（由 WorkBuddy 主动提出）

§9.1 **滑动续期 UPDATE 被 `get_db_session` 的 `finally: close()` 静默回滚** —— 这是本轮最有价值的发现，后续 ROUND 4 专门解决了它。

---

## ROUND 3 —— `AppError` + 断言修正（`2657b90`）

### 通过项

- `4ca42c1`：`AppError` 增加 keyword-only `headers`，*最小改动*，向后兼容（3 处既有调用不受影响）
- **先红后绿证据完整**：改动前 `TypeError: unexpected keyword argument 'headers'`（2 failed / 1 passed），改动后 3 passed
- `2657b90`：一致性断言从「逐字节相同」改为「除 `request_id` 外逐字段相等」
- 测试 107 passed；`ruff check` 通过
- S1 未擅自实现、S4 未擅自改码

### 问题

| 级别 | 编号 | 内容 |
|---|---|---|
| High | H-1 | S1 续期事务边界待用户裁决（A/B） |
| Medium | M-1 | 审核方称 `UserOrigin.authenticated` 是否已存在**未验证**（后于 Round 4 前核实确实存在） |

### 审核方错误更正

提示词要求「两条路径在**同一请求内**共用同一个 `request_id`」—— **按字面不可实现**，因为两条登录路径是两次独立请求。WorkBuddy 落地为「同一请求内 body/header/log 三处一致」，语义正确。

---

## ROUND 4 —— S1=A 落地（`5b8b57c`）

### 结论：**Approve**（Phase 3 首个无 High 以上问题的轮次）

### 通过项

| 检查点 | 判定 |
|---|---|
| 条件 UPDATE 用**数据库时间** `now()` 而非应用时钟 | ✅ |
| SQL 使用绑定参数 | ✅ 无注入 |
| `commit()` 仅在 `rowcount == 1` 后调用 | ✅ |
| **未把 commit 放进 `finally`** | ✅ |
| 提交失败时异常上抛，不吞 | ✅ |
| 6 个测试用例齐全 | ✅ 含 `test_route_failure_keeps_renewal_but_discards_route_writes` |
| 测试 113 passed | ✅ |
| pyproject / uv.lock 未变 | ✅ |

### 问题

| 级别 | 编号 | 内容 |
|---|---|---|
| Medium | M-1 | `renew_last_seen` 尚无调用方（T3 接线，属预期） |
| Medium | M-2 | `rowcount` 语义依赖驱动实现，建议补并发测试 |
| Low | L-1 | `IDLE_RENEWAL_MINUTES` 为模块常量而非配置项 |

### 审核方错误更正

要求「在 `resolve_user_context` 内续期」的**前提不成立**（`sessions` 表、Cookie 解析在 T1 阶段都不存在），硬写会得到无法测试的死代码。WorkBuddy 落到独立模块 `session_renewal.py` 是**正确工程判断**。

---

## ROUND 5 —— T1 哈希实现（`de86e7f`）

> 该轮审核结论未单独成文，相关判据已并入 ROUND 8 报告复查。

### 已核实要点

| 检查点 | 判定 |
|---|---|
| Argon2id 显式 `type=Type.ID` | ✅ 不依赖库默认值 |
| 参数常量单一来源 | ✅ |
| `_DUMMY_PHC` **导入时算一次**（非懒加载） | ✅ 论证正确 |
| `dummy_verify` 复用同一 hasher 做真实运算 | ✅ 非空函数、非 sleep |
| `verify_password` **不校验密码策略** | ✅ 否则收紧长度会锁死存量用户 |
| 明文不进 `details` | ✅ |
| 实测 72.2 ms 中位数 / +64.1 MiB | ✅ 落在 50–200ms |
| argon2-cffi 25.1.0 已装 | ✅ |

测试：`test_policy_error_never_echoes_the_password`、`test_dummy_verify_costs_the_same_order_of_magnitude_as_real_verify` 等关键安全测试均存在。

---

## 跨轮次累计教训（审核方）

| # | 错误 | 轮次 | 更正 |
|---|---|---|---|
| 1 | 仅解析 `.git` → 看不到未跟踪文件，误判「报告不存在」 | R1 | 必须额外检查工作区 |
| 2 | 要求「同一请求内共用 request_id」（对两次独立请求不可实现） | R3 | 改为「同一请求内三处一致」 |
| 3 | 要求「在 `resolve_user_context` 内续期」（前提不成立） | R4 | 承认独立模块更正确 |
| 4 | 用 SHA-1 直接比 blob（CRLF/LF 差异）→ 50 个文件误报「被修改」 | R7 | 改为文本归一化后比较 |

**规律**：审核方（我）的自然语言指令多次缺少可实现性检验，被执行方正确识别。此后的提示词已加入「若与代码事实冲突，以事实为准并指出」的常驻条款。

---

## 审核边界声明

- 本文件为**事后汇总**，部分实时细节（如各轮精确耗时）无法完整回溯，未编造补全。
- 所有判定均来自各轮当时的实测证据。
- 未回显任何 `.env` / 密码 / 令牌 / 密钥的真实值。
