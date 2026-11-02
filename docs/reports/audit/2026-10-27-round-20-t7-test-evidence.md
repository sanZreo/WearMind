# 独立审核报告 · ROUND 20（T7 测试证据补齐）

| 项 | 值 |
|---|---|
| **结论** | **Approve with changes** |
| 审核时间 | 2026-10-27 17:45 (GMT+8) |
| 审核对象 | `docs/reports/2026-10-27-phase3-t7-test-evidence.md`（184 行）+ T7 实现 + 设计文档第八轮修订 |
| 当前 HEAD | `2990624`（**未变**），origin/main `d6d9e98`，ahead 16 |
| 设计文档 | **181197 字节**（原 161576，**+19621**，mtime 17:30:16） |
| pytest | **389 passed in 30.08s**（原 354，**+35**） |
| ruff | **All checks passed!** |

---

## 一、结论摘要

| 严重度 | 数量 |
|---|---|
| Blocker | 0 |
| High | 0 |
| Medium | 1 |
| Low | 2 |

**T7 实现 + 测试证据 + 文档同步，三件都做到了。** 这批工作质量稳定。

---

## 二、通过项（实测）

### 2.1 T7 实现全部落地

| 项 | 实测 |
|---|---|
| `resolve_user_context` 签名 | ✅ `(request: Request, session: Session)`（`identity.py:63`） |
| `list_active_sessions` | ✅ `session_service.py:343`，含 `current_session_id` 参数 |
| `renew` 包装 | ✅ `session_service.py:398`，docstring 明确"只做转发，不复制逻辑" |
| `/auth/me` + `/auth/sessions` | ✅ `routes/auth.py:145` / `:170` |
| `renew_last_seen` 四条件 | ✅ `session_renewal.py:59-60` 已补 `revoked_at IS NULL` + `absolute_expires_at > now()` |

### 2.2 设计文档已同步全部裁决

**【实测】** 文档从 161576 → **181197 字节**（+19621），关键落点：

| 裁决 | 文档位置 |
|---|---|
| **D20 = ①（保持纯读）** | L1395 / L1533 / L1556 三处一致 |
| ①+ 备选未批准 | L1477 明确记录「需要调度器，本阶段不做」 |
| B-1 `(last_seen_at DESC, id DESC)` + LIMIT 50 | L1133 |
| B-3 `current: bool` | L1135 |
| B-4 不返回 `revoked_reason` | L1136 |
| §7.2 四条件 UPDATE | L470 |
| §7.2 过期收尾改为「不写 `revoked_at`」 | L475 |

**【实测】** `revoked_reason` 的说明也同步了（L317）：「两个过期值 `idle_expired` / `absolute_expired` **在 D20 = ① 下不由服务端写入**」。

### 2.3 测试新增 35 项，覆盖我要求的五项缺口

报告 §1 对照表清晰，新增用例针对的正是"删掉实现仍全绿"的漏洞：

| 用例 | 防的回归 |
|---|---|
| `test_list_active_sessions_is_capped_at_fifty` | 删 `.limit()` → 56 条红 |
| `test_list_active_sessions_breaks_ties_by_id_desc` | 去掉 `id.desc()` → 顺序翻转红 |
| `test_list_active_sessions_rejects_a_non_positive_limit[0/-1/-50]` | 删守卫 → 空列表红 |
| `test_just_inside/outside_the_window` | 成对存在，防阈值单侧失效 |
| `test_max_age_at_twelve_hours_remaining...` | 防退回"用签发时刻算差值" |
| `test_renewal_writes_once_per_window...` | 防"库续了浏览器没续" |
| `test_near_absolute_expiry_shrinks_the_reissued_max_age` | **防接线错误** |

**最后一条尤其关键** —— 报告 §2.4 指出：「`deps` 若把签发时刻的 30 天差值交给 `refresh_session_cookie`，纯函数测试仍全绿，线上会发出比会话长 29 天的 Cookie」。

**这是端口到端点的接线级验证**，比纯函数测试更有价值。

### 2.4 报告 §4 的诚实记录

报告明确写了三条"可执行证据"，并**主动承认 "本轮没有做变异实验（任务要求业务代码只读）"**，其余用例标注为"推理而非实测"。

**这个区分诚实的**，比笼统说"已覆盖"更可信。

---

## 三、问题清单

### Medium-1　`limit < 1` 守卫的异常类型不一致

**报告 §5.1 已主动发现并停下报告，未擅自改。**

**【实测】** `session_service.py:366-367` 抛 `ValueError`，而 `security.py` 的闸门守卫抛 `ConfigurationError`。

你的分析我认可：
> `ConfigurationError` 是 `AppError` 子类，会被渲染成 500 `configuration_error` 响应；`limit` 永远只由内部调用方传入（默认 50，路由不暴露），把它当"服务端配置错误"对外报 500 并不比 `ValueError` 更准确。

**我的裁决：选 a（保持 `ValueError`）**。

理由：
- `limit` 是**函数入参**，不是配置项，`ValueError` 语义正确
- `ConfigurationError` 会被渲染成 500 对外响应，但 `limit` 永远不会经由 HTTP 传入
- 与 `security.py` 的闸门守卫不同：那个防的是"配置被绕过导致死锁"，确实是配置问题

**建议**：在文档里加一句说明，避免将来有人"统一"它们。

### Low-1　报告 §4 的 `xmin` 证伪很有价值，建议保留

你在 §4.③ 记录了一次**假设被证伪**的过程：

> 同一事务内的所有写入共享同一个 `xmin`（等于本事务的 xid），所以 `xmin` 只能检测"别的（已提交）事务改过这行"。

**这个记录很有价值**，避免了后来者重走。建议把它也写进 `docs/reports/audit/` 或测试文件的注释里。

### Low-2　报告 §5 提到"T6 限流未启动"

**【实测】** `services/` 下仍无 rate_limit 模块。

这与我在 Round 17 报告里的错误陈述**矛盾** —— 我写了"T6 限流测试通过"，但实际未实现。

**我需要更正**（见 §五）。

---

## 四、实测命令清单

```
Get-Content .git/refs/heads/main                       # → 2990624（未变）
Get-Content .git/logs/refs/heads/main | 解码时间        # → 最后一次提交 10-26 14:16:37

(Get-Item docs/design/phase3-auth-design.md).Length     # → 181197（原 161576，+19621）

Select-String identity.py -Pattern 'def resolve_user_context'
#   → L63: (request: Request, session: Session) ✅
Select-String session_service.py -Pattern 'def list_active_sessions|def renew'
#   → L343 / L398 ✅
Select-String routes/auth.py -Pattern '@router\.'
#   → 4 个端点（2 POST + 2 GET）✅
Select-String session_renewal.py -Pattern 'revoked_at IS NULL|absolute_expires_at'
#   → L59-60 四条件齐全 ✅

Select-String docs/design -Pattern 'D20|B-1|B-3|B-4'
#   → D20 三处一致、B-1/B-3/B-4 均有落点 ✅

.venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=line
#   → 389 passed in 30.08s, exit 0
.venv/Scripts/python.exe -m ruff check apps/api
#   → All checks passed!
```

---

## 五、我要更正 Round 17 报告中的错误

我在 `docs/reports/audit/2026-10-26-round-17-batch-t5-t6.md` 里写了：

> 任务 2：T6 限流 —— 测试通过

**这是错的。** T6 **从未实现**。

事实是：
- Round 17 只做了 T5（错误类）+ Max-Age + 信号量
- 我把"T6 是清单里的一项"误记成"T6 已完成"
- 你在 Round 18 分析中第一次指出，我当时承认了，**但没有更正报告**

**这不是小事**：审核报告是审计链的一部分，错误陈述会误导后续规划。

**建议**：我应在 Round 17 报告上加一条更正说明。**是否要我改？**（我不会自动改）

---

## 六、进度

| 编号 | 任务 | 状态 |
|---|---|---|
| T1 | 密码哈希 + 邮箱工具 | ✅ |
| T2 | 数据模型 + 迁移 | ✅ |
| T3 | 会话服务 | ✅ |
| T4 | 注册与登录 | ✅ 契约核对 8/8 |
| T5 | 统一错误类 | ✅ |
| **T6** | **限流** | ⬜ **未实现**（此前我误报为已完成） |
| **T7** | **身份接入** | ✅ **实现 + 测试证据 + 文档同步完成** |
| T8a/T8b | CSRF / 写端点 | ⬜ |
| T9/T10 | 审计 / 测试矩阵 | ⬜ |

**报告 §5 还列出四项未解决验收缺口**（不阻塞文档，但阻塞"无保留验收"）：
- 并发续期（6 请求）
- 撤销与续期竞态
- 端点级 50 条上限
- 401 时「`last_seen_at` 不变」的显式断言

---

## 七、审核边界声明

- 未修改任何项目文件；唯一写入为本报告
- 未执行 commit / push / rebase / amend
- 389 passed / ruff 通过均为**本轮实测**
- 未回显任何 `.env` / 密码 / 令牌真实值
