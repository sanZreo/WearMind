# 独立审核报告 · ROUND 25（Phase 3 收尾）

| 项 | 值 |
|---|---|
| **结论** | **Approve** |
| 审核时间 | 2026-10-28 10:20 (GMT+8) |
| 审核对象 | `docs/reports/2026-10-28-phase3-round25-closeout.md`（180 行） |
| 当前 HEAD | `2990624`（**未变**），origin/main `d6d9e98`，ahead 16 |
| pytest | **520 passed in 48.19s** |
| ruff | All checks passed |
| 设计文档 | **209736 字节**（原 198144，**+11592**），mtime 10:15:33 |

---

## 一、结论摘要

| 严重度 | 数量 |
|---|---|
| Blocker | 0 |
| High | 0 |
| Medium | 0 |
| Low | 0 |

**三项裁决全部落地，五处文档同步完成，Phase 3 状态表建立。**
报告的质量保持了前几轮的水准。

---

## 二、通过项（实测）

### 2.1 F1 落地（改文档，不改代码）

**【实测】** 设计文档 L1367：
> CSRF 失败时**仍续期**（§7.2 优先：每个通过身份解析的请求都尝试续期），但**不下发 `Set-Cookie`**。

**【实测】** L1694 记录了裁决依据：「F1 裁决 = A：改文档、不改代码」。

**报告 §1.2 的说明尤其好**：
> 改文档最容易糊弄的做法是"把断言改得跟实现一致"就完事。那样等于用一次文档编辑抹掉了一个真实的安全性质变化。

它确实把后果写清楚了（能推后空闲计时器、绝对上限不受影响、`SameSite=Lax` 下的限制）。

### 2.2 F2 落地（写文档，不改代码）

**【实测】** §15.1 新增了「已知特性：续期落败方的锁持有」块。

包含：契约现状、PG 语义、可观测后果、生产不挂死的原因、证据指向、未来选项、以及为什么 T10 的并发用例要复刻请求生命周期。

**七个要素齐全**，不是一句话敷衍。

### 2.3 F3 落地（改一行测试）

**【实测】** `test_session_service.py:767`：
```python
assert len(rows) == 50, f"上限失效：拿到 {len(rows)} 条"
```

**【实测】** L752 有说明：「①的期望值写死 50，刻意不引用 `ACTIVE_SESSION_LIMIT`（Round 25 / F3 裁决）」。

**【实测】** L760 仍用 `ACTIVE_SESSION_LIMIT + 6` 造数据 —— 报告的区分正确：「那是**夹具规模**，不是被验收的契约」。

**报告 §3.2 还做了效果验证**（重跑 M3，从 1 failed 变成 2 failed），不是「改了就算」。

### 2.4 文档同步 14 处

**【实测】** 198144 → **209736 字节**（+11592）。

报告 §4 的清单逐条对应，包括：
- §16.5 的**基线沿革**：214 → 272 → 321 → 354 → 389 → 476 → 512 → **520**
- §20 的「下一步」改写：「十个任务已全部落地，**没有下一个任务**」
- 末尾新增「Phase 3 最终状态」独立章节

### 2.5 Phase 3 最终状态表（报告 §5）

三档分类清晰：

| 档 | 任务 |
|---|---|
| **A. 已提交** | T1、T2、T3（`2990624`） |
| **B. 已实现、未提交、未验收** | T4–T10 |
| **C. 进入"已验收"之前必须做的事** | 提交 / 人工复核 / 补证据 / 上线前 |

**「测试全绿、已提交、已验收是三件不同的事」** —— 这个区分完全正确。

---

## 三、最重要的风险（报告 §6 已强调，我确认）

**【实测】** HEAD 仍是 `2990624`（= T3，10-26 14:16 提交），**origin/main 是 `d6d9e98`**（更早）。

**T4–T10 共 7 轮工作全部只在工作区**：
- 520 个测试
- 209736 字节设计文档
- 十几个新增/修改的源文件

**一次误操作就会全部丢失**：
```powershell
git checkout -- .      # 全部改动消失
git reset --hard       # 同上
git clean -fd          # 未跟踪文件全删
```

**这是当前项目的最大风险，超过任何技术债务。**

---

## 四、提交方案（等你授权）

### 建议：分成 3 个提交，不要一次全提

| # | 提交内容 | 文件范围 |
|---|---|---|
| **1** | **T4 + T5**：认证路由、错误类、哈希闸门 | `auth_service.py`、`schemas/auth.py`、`routes/auth.py`、`cookies.py`、`errors.py`、`security.py`、`config.py`、`router.py` + 对应测试 |
| **2** | **T6 + T7**：限流、身份接入、只读端点 | `rate_limit.py`、`identity.py`、`session_service.py`（list/renew）、`deps.py`、`session_renewal.py` + 测试 |
| **3** | **T8a + T8b + T9 + T10**：CSRF、写端点、审计、测试矩阵 | `csrf.py`、`redact.py`、`audit.py`、`logging.py`、`middleware.py`、`items.py`、`main.py` + 测试 + **设计文档** |

**为什么分开**：
- 每个提交可独立回溯
- 出问题可以只回退一个
- 符合路线图「一次一个阶段」的精神

### 提交前必须做的三件事

1. **秘密扫描**：新增文件不得含真实凭据（我可以做）
2. **确认无 `.env`**：`git add` 用显式路径，绝不用 `-A`
3. **完整 diff 审阅**：提交前看 `git diff` 全文

### 我不会自动提交

按路线图 §8 规则：**push 需明确授权，commit 也应如此**。等你确认。

---

## 五、Phase 3 之后的建议

| 选项 | 说明 |
|---|---|
| **A（推荐）** | 先提交 + 人工复核 T4 的 3 项偏离、T7 的"有条件接受"，然后进 Phase 4 |
| B | 直接进 Phase 4（图片与文件服务） |
| C | 先补 T5 的 E1/E2 spy 与 §10.5 A1–A5 |

我倾向 **A** —— 因为 Phase 4 会引入文件上传，安全面比现在大得多，基础不稳会放大问题。

---

## 六、实测命令清单

```
Get-Content .git/refs/heads/main                     # → 2990624（未变）
Get-Content .git/refs/remotes/origin/main            # → d6d9e98

Select-String test_session_service.py -Pattern '== 50|ACTIVE_SESSION_LIMIT'
#   → L767: assert len(rows) == 50  ✅（F3 已改字面量）
#   → L752: docstring 说明「刻意不引用」✅

(Get-Item docs/design/phase3-auth-design.md).Length   # → 209736（原 198144，+11592）

Select-String docs/design -Pattern '仍续期|已知特性：续期落败方'
#   → L1367 F1 已改 ✅
#   → §15.1 F2 已加 ✅

Select-String docs/design -Pattern 'Phase 3 最终状态'
#   → L1704 独立章节存在 ✅

.venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=line
#   → 520 passed in 48.19s, exit 0
```

---

## 七、审核边界声明

- 未修改任何项目文件；唯一写入为本报告
- 未执行 commit / push / rebase / amend
- 520 passed 为**本轮实测**
- 未回显任何 `.env` / 密码 / 令牌真实值
- **未做提交**：需你单独授权
