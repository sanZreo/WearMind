# 独立审核报告 · ROUND 16（T4 代码与文档契约一致性）

| 项 | 值 |
|---|---|
| **结论** | **Approve with changes**（核对质量高，但发现一处中严重度真实缺陷） |
| 审核时间 | 2026-10-26 19:55 (GMT+8) |
| 审核对象 | `docs/reports/2026-10-26-phase3-t4-contract-audit.md`（98 行）+ 设计文档 §20 修改 |
| 当前 HEAD | `2990624`（未变），origin/main `d6d9e98`，ahead 16 |
| 设计文档 | 161576 字节（原 161329，**+247**，与报告一致） |
| pytest | **321 passed in 16.69s**（本轮实测） |
| ruff | **All checks passed!**（本轮实测） |

---

## 一、结论摘要

| 严重度 | 数量 |
|---|---|
| Blocker | 0 |
| High | 0 |
| Medium | 1（**报告已自行发现**） |
| Low | 3 |

**这是一次高质量的自我审核。** 8 条契约逐条核对、明确标出"测试未覆盖但实现有隐患"的两处 —— 这正是我要求做这件事的价值所在。

---

## 二、通过项

### 2.1 纪律严格遵守

**【实测】** `apps/api/app` 与 `apps/api/tests` 下 **无任何 `.py` 在 19:20 后被修改**。
**【实测】** pytest **321 passed in 16.69s**，ruff 通过 → 代码未受影响。
**【实测】** 设计文档 161576 字节（+247），与报告的 diff 一致。

### 2.2 我逐一独立核实的契约项

我抽查了最关键的几条，**全部属实**：

| 裁决 | 我核实的内容 | 结论 |
|---|---|---|
| **D-A** | `AuthResponse` 只有 `user`、`UserOut` 只有两字段 | ✅ 符合 |
| **D-B** | `routes/auth.py` 无 commit/rollback | ✅ 符合 |
| **D-F** | `session_cookie_name(secure=...)` 单参派生 | ✅ 符合 |
| **D-F** | `config.py` 有 `_guard_cookie_security`（构造期 ValueError） | ✅ 符合 |
| **D-H** | `require_origin` 白名单取自 `cors_origin_list` | ✅ 符合 |

### 2.3 报告的 §20 修改措辞比我给的模板更好

我给的模板写「契约一致性**尚未**审核」，但你指出：

> 「本轮**就是**在做这件事且已得出结论。若按模板写"尚未审核"，会让下一个读者误以为无人核对过。」

**你说得对。** 改为「Round 16 已完成 D-A～D-H 逐条契约核对……但**尚无人工复核**」—— 三个事实全部保留，且更准确。

---

## 三、我要承认一个错误

**我记录的「1132 行」是错的。**

**【实测】** 该文件实际有 **1517 个 CRLF 换行**（LF-only = 0）：
```
CRLF count: 1517
LF-only  : 0
bytes    : 161576
```

我用 PowerShell `Get-Content | Measure-Object -Line` 计数，它在 CRLF 文件上的口径与 `wc -l` 不同。**你报告的 1517 行是正确的**，你的建议「以后统一用字节数核对」应当采纳 —— 我此前几轮都用行数做对比，需要更正方法。

---

## 四、问题清单

### Medium-1（你已经发现，我确认属实且比描述更严重）

**`Max-Age` 用 `issued_at` 计算，`min()` 退化为常量**

**【实测】** `apps/api/app/api/cookies.py:54`：
```python
remaining = int((issued.absolute_expires_at - issued.issued_at).total_seconds())
return max(0, min(_IDLE_CAP_SECONDS, remaining))
```

**关键点**：`issued_at` 是**签发时刻**，不是 `now`。因此 `absolute_expires_at - issued_at` **恒为 30 天**（2592000 秒），`min(604800, 2592000)` **恒等于 604800**。

**这意味着**：
- 函数 docstring 第 51-52 行承诺的「当绝对期只剩 2 天时，续期不得再发一个 7 天有效期的 Cookie」**在数学上不可能兑现**
- `min()` 完全失去作用，等价于 `return _IDLE_CAP_SECONDS`

**报告中的判断准确**，我补充一点：**这不是"潜在影响"，是当前就无法兑现的承诺**。docstring 描述的能力与代码实现存在直接矛盾。

**修复建议**（我的版本，比报告的更具体）：
```python
def session_cookie_max_age(issued: IssuedSession, *, now: datetime | None = None) -> int:
    """..."""
    current = now or datetime.now(timezone.utc)
    remaining = int((issued.absolute_expires_at - current).total_seconds())
    return max(0, min(_IDLE_CAP_SECONDS, remaining))
```
并补一条测试：构造一个 `absolute_expires_at` 只剩 2 天的 `IssuedSession`，断言 `max_age == 172800`。

**归属**：报告归 T7，我同意。但**必须在 T7 开工前修**，否则续期路径会下发错误 Cookie。

### Low-1　`issue()` 不在 `try` 内（偏离 2）

**【实测】** `auth_service.py:117-147`：`try` 只包住两次 `flush()`，`issue()` 在第 146 行、`try` 之外。

报告的判断正确：**数据不会脏**（未 commit 时依赖层关闭 Session 会丢弃事务），差别只是"谁负责回滚"与文档表述不一致。

**建议**：把 `issue()` 纳入 `try`。这是 3 行改动，比值不值得争论更简单。

### Low-2　服务层不校验 `display_name` 长度（偏离 3）

报告判断正确：**不构成 D27 违反**（长度归属 schema），属纵深不足。

**我的意见**：保持现状即可。理由：`validate_email_shape` 要求自洽是因为它是安全边界（防双账号），而 `display_name` 不是。

### Low-3　`require_origin` 是同步函数

报告作为"提示"列出，判断正确 —— 非契约问题，T8a 抽取时一并考虑。

---

## 五、对报告其他发现的回应

| # | 报告发现 | 我的意见 |
|---|---|---|
| 1 | §9.1 写 `- now`，代码用 `- issued_at` | 确认，即 Medium-1 |
| 2 | §20 T8a/T8b 写"未启动"符合事实 | 同意，无需改 |
| 3 | 行数口径差异 | **你的 1517 是对的，我的 1132 是错的**。采纳你的建议改用字节数 |
| 4 | §15 T4 行未点名 `cookies.py` | 建议补一句：「产出还包括 `app/api/cookies.py`（§9.1 的 Cookie 唯一构造入口）」 |

---

## 六、实测命令清单

```
(Get-Item docs/design/phase3-auth-design.md).Length     # → 161576（原 161329，+247）
(Get-Item ...).LastWriteTime                            # → 19:39:26
[regex]::Matches($txt,"`r`n").Count                      # → 1517（CRLF）
$bytes.Length                                            # → 161576

Get-ChildItem apps/api -Recurse -Filter *.py | Where mtime > 19:20   # → 空（未改代码）

Read apps/api/app/api/cookies.py                        # → 确认 L54 用 issued_at
Read apps/api/app/services/auth_service.py:110-151       # → 确认 issue() 在 try 外

.venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=line
#   → 321 passed in 16.69s, exit 0
.venv/Scripts/python.exe -m ruff check apps/api          # → All checks passed!
```

**不可复现项**：`git gc` 后无法读 HEAD blob，未做 diff 比对。

---

## 七、进度

| 编号 | 任务 | 状态 |
|---|---|---|
| T1 | 密码哈希 + 邮箱工具 | ✅ |
| T2 | 数据模型 + 迁移 | ✅ |
| T3 | 会话服务 | ✅ |
| T4 | 注册与登录 | ⚠️ **契约核对完成（8/8 符合），1 项 Medium 待 T7 修** |
| T5 | 统一错误与防枚举 | ⬜ 下一步 |
| T6 | 限流 | ⬜ |
| T7 | 身份接入（含 D20、`renew`、`list_active_sessions`、**`Max-Age` 修复**） | ⬜ |
| T8a/T8b | CSRF / 写端点 | ⬜ |
| T9/T10 | 审计 / 测试矩阵 | ⬜ |

---

## 八、审核边界声明

- 未修改任何项目文件；唯一写入为本报告与 `.workbuddy/handoff/review.md`
- 未执行 commit / push / rebase / amend
- 321 passed / ruff 通过均为**本轮实测**
- **更正我方方法错误**：文档行数应以字节数为准（本机 CRLF 口径导致少计 385 行）
- 未回显任何 `.env` / 密码 / 令牌真实值
