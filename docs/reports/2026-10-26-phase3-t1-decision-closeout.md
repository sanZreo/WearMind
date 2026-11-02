# Phase 3 / T1 决策确认与设计文档归档 —— 收尾报告

- 日期：2026-10-26
- 范围：把 2026-10-26 已确认的 G0–G7（邮箱规则）与 R1（`AUTH_HASH_CONCURRENCY`）**写进文档**，建立 T2/T5 的确定依据
- 本轮**只改 Markdown**：没有改任何 `.py`、测试、迁移、`pyproject.toml`、`uv.lock`，没有执行任何 Git 写操作
- 结论：**8 项决定全部有明确落点，无一项仍处于"待确认"；文档内部自洽；T2 可以按 §6.4.1 / §8.3 开工**

---

## 1. 修改的文件（唯一一个）

| 文件 | 状态 | 改动 |
|---|---|---|
| `docs/design/phase3-auth-design.md` | 已跟踪，**未暂存**（`M`） | **+54 / −9**，1230 → **1275** 行 |

四处落点，全部是**增补**，没有删除原文的实质内容（−9 行是 §15 T1/T5 两行、§17 配置项行、§18 标题行、§20 的"下一步"段落被改写，不含规则删除）：

| 位置 | 性质 | 内容 |
|---|---|---|
| 新增 **§6.4.1**（line 324） | 规则原文 | G0–G7 逐条裁决表 + 本地部分字符集的确切定义 + G0 为什么刻意变严 |
| 新增 **§8.3**（line 518） | 规则原文 | `AUTH_HASH_CONCURRENCY` 的落地时点、默认值、边界校验、能否上调 |
| 新增 **§18.5**（line 1212） | 决策索引 | D10（= G0–G7）、D11（= R1）两条决策记录，**指向 §6.4.1 / §8.3 而不复述规则** |
| 改 **§15 / §17 / §18 标题 / §20** | 同步 | T1 行去掉"配置字段"、T5 行加信号量、§17 标注字段当前不存在、§20 状态表补 D8–D11 与 T1 完成 |

**为什么把规则放 §6.4.1 / §8.3，决策索引放 §18.5**：规则原文与决策日志各写一份，改一处忘另一处是这类文档最常见的腐烂方式。所以 §18.5 只写"结论 + 指向"，正文只有一份。

---

## 2. G0–G7、R1 的逐条落点与实测核对

表的第三列不是抄文档，是**刚才用实现跑出来的真实行为**（`apps/api/app/core/security.py`，只 import 不修改）。

| # | 你的决定 | 文档落点 | 实现实测（本轮执行） |
|---|---|---|---|
| **G0** | 保持现状：`normalize_email` 只做 `strip().lower()`；`validate_email_shape` 只接受规范化入参，否则 `not_normalized` | §6.4.1 表 G0 + 表下注 | `validate_email_shape("Alice@x.com")` → `not_normalized`；`(" a@x.com")` → `not_normalized`；`("a@x.com ")` → `not_normalized`；`normalize_email(" Alice@X.COM ")` → `'alice@x.com'`，`normalize_email(" a b@x.com ")` → `'a b@x.com'`（内部空格保留，不修内容）✅ |
| **G1** | 保留 RFC 5322 atext 风格；拒绝空格/控制字符/非 ASCII；不改窄成 `a-z0-9._%+-` | §6.4.1 表 G1 + 表前一段（写明确切字符集，并注明"这一串里没有空格"） | `o'brien@x.com` 通过；`用户@x.com` → `local_char` ✅ |
| **G2** | 拒绝标签首尾 `-` | §6.4.1 表 G2 | `a@-x.com`、`a@x-.com` → `domain_label_edge_hyphen` ✅ |
| **G3** | 拒绝空标签（连续点） | §6.4.1 表 G3 | `a@exa..mple.com` → `domain_empty_label` ✅ |
| **G4** | 单标签 ≤ 63 | §6.4.1 表 G4 | `a@` + 64 个 `b` + `.com` → `domain_label_too_long`；常量 `MAX_EMAIL_LABEL_LENGTH = 63` ✅ |
| **G5** | 不设额外总长度下限；空串仍拒绝 | §6.4.1 表 G5 | `a@b.c` 通过；`""` → `blank` ✅ |
| **G6** | 暂不加 TLD 长度/字母规则；记录为**有意选择** | §6.4.1 表 G6（"有意的产品选择，不是遗漏"）+ §18.5 D10 | `a@x.c` 通过、`a@1.2` 通过 —— **与文档描述一致，未偷偷收紧** ✅ |
| **G7** | schema 粗筛与纯函数总长检查都保留，上限 254 | §6.4.1 表 G7 | 纯函数侧：`MAX_EMAIL_LENGTH = 254`，超长 → `too_long`。**schema 侧尚不存在**（仓库里没有 `app/schemas/`），文档已如实写明"T4/T5 新增 schema 时不得省略" ✅ |
| **R1** | 本轮不加配置字段、不加信号量；默认 4 与信号量一起放 T5；实现时用可配置 `Settings` 字段并做边界校验；不得上调 4 | §8.3 全节 + §15 T5 行 + §17 配置项行 + §18.5 D11 | `grep -n "auth_hash\|AUTH_HASH" apps/api/app/core/config.py apps/api/app/core/security.py` → **无任何命中**，与"当前尚未存在"的表述一致 ✅ |

**R1 的边界校验我写成了可执行口径**：`1 ≤ N ≤ 4`，越界在**启动期**报 `ValidationError`。理由：`AUTH_HASH_CONCURRENCY` 是**资源约束**（实测 256 MiB ≈ 最紧可用内存 1.14 GiB 的 22%，卡在 §8.1 的 25% 线内），不是调优旋钮。写成可配置项的目的是"在更小的机器上能调低"，不是"在更大的机器上随手调高"。如果只在代码里写注释"不要超过 4"，下次换人就会调上去。

---

## 3. 一致性检查（实际执行，非推断）

| 检查 | 命令 | 结果 |
|---|---|---|
| 章节编号重复 | 脚本解析 `^#{2,4}\s+(\d+...)` | 79 个编号章节，**无重复** |
| 交叉引用悬空 | 提取全部 `§x.y` 与标题比对 | **无悬空引用**（含新增的 §6.4.1 / §8.3 / §18.5） |
| 表格列数一致 | 逐块统计（跳过转义 `\|`） | **无异常** |
| 代码块成对 | 统计 ``` 数量 | 闭合 |
| 空白错误 | `git diff --check` | **exit 0**，无尾随空白、无冲突标记 |

> 顺带说明一个**假警报**：第一版列数检查器把 §17 里 `session_id: int \| None = None` 的转义竖线当成了列分隔符，报了两处"列数异常"。换成跳过 `\|` 后干净。这条记下来，免得下次又去"修"一个不存在的问题。

---

## 4. 交叉文档检查：审查文档有没有未裁决项？

`docs/planning/phase3-auth-design-review.md`（299 行，2026-10-25 的 v2 修订审查报告）**未修改**，理由如下：

1. 全文检索 `邮箱 / 254 / atext / TLD / 并发上限 / 信号量`，只有三类命中：§6.4、§6.5 与 §8.1 的**章节变更清单**（"§6.4 新增：邮箱规范化 / 格式校验 / 唯一约束 / TOCTOU 说明""§8.1 新增：并发内存成本、信号量上限"）。**它引用的是章节编号，不是规则内容**，因此与 §6.4.1 / §8.3 不冲突。
2. 该文档里**没有** G0–G7 或 `AUTH_HASH_CONCURRENCY` 的待裁决条目，所以"更新为已裁决状态"这一条没有可更新的对象。
3. ⚠️ **同名不同义，必须写下来防止误判**：该文档第 198 行的 **`R1` 是威胁模型的风险编号**（"注册接口可枚举邮箱"），与本轮任务单里的 **`R1` = `AUTH_HASH_CONCURRENCY`** 是两个完全不同的东西。前者早已由 D3（`409 email_taken` + 5 次/小时/IP 限流）解决。谁把这两个 `R1` 当成一件事，就会得出"审查文档还有个 R1 没裁决"的错误结论。

### 仍然"待确认"的条目（不是本轮范围，逐条列出）

| 项 | 位置 | 状态 | 影响 |
|---|---|---|---|
| Phase 3 是否只按"单实例单 worker"验收 | 设计文档 §11.1、§20 末段；审查文档 §10 前置条件② | **仍未回答** | 影响 T6 限流形态（进程内 vs Redis）与 T5 信号量的验收口径。**不影响** `AUTH_HASH_CONCURRENCY` 的取值（那是内存约束） |

### 发现的其它文档矛盾（本轮**未擅自修改**，交给你决定）

| # | 位置 | 现象 | 建议 |
|---|---|---|---|
| C1 | `docs/planning/WearMind-Project-Roadmap.md:764` | 仍写「当前阶段：Phase 3 — 子步骤 3.0「文档收口与前置确认」」，而 T1 实际已完成 | 等 T1 提交后按例更新 §11 当前阶段 |
| C2 | 同文件 `:143` | 仍写「最近一次已知后端测试为 104 passed」，实测已是 **180 passed** | 同 C1 一并更新 |
| C3 | `apps/api/app/core/security.py:170` | 注释写「§6.4 未写，见报告 §3 缺口 G4」，实际缺口在邮箱收尾报告的 **§5**，且现在规则已进 §6.4.1 | 属代码注释，本轮禁改 `.py`；下一轮改注释时一并指向 §6.4.1 |

> C1–C3 都不是"规则冲突"，是**状态快照过期**与**引用路径漂移**。按本轮"只改确实需要更新的 Markdown"的约束，我没有顺手扩大范围；C1/C2 属路线图阶段记录，按既有做法应随该阶段收口一起更新。

---

## 5. 未修改项的证明（不是"我说没改"，是两条独立证据）

1. **文件时间戳**：本轮开工前的第一次只读检查发生在 **13:17** 之后。
   - `apps/api/app/core/security.py` → `13:06:41`（上一轮 T1 收尾）
   - `apps/api/tests/test_email.py` → `13:04:13`（上一轮）
   - `docs/design/phase3-auth-design.md` → `13:21:25`（本轮唯一被写的文件）
2. **按类型的 `git status` 过滤**：
   ```
   $ git status --porcelain=v1 -- '*.py' 'apps/api/migrations' 'apps/api/pyproject.toml' 'pyproject.toml' 'uv.lock'
    M apps/api/app/core/security.py
   ?? apps/api/tests/test_email.py
   ```
   只有上一轮遗留的两项；**迁移目录、`pyproject.toml`、`uv.lock` 均无变化**，本轮未新增任何 `.py`。

---

## 6. 实际执行的命令与真实结果

```
$ git diff --check
exit=0                              （无空白错误）

$ git status --short
 M apps/api/app/core/security.py            ← 上一轮遗留（未暂存）
 M docs/design/phase3-auth-design.md         ← 本轮唯一改动
?? apps/api/tests/test_email.py              ← 上一轮遗留（未跟踪）
?? docs/reports/2026-10-25-phase3-doc-closeout.md
?? docs/reports/2026-10-25-phase3-pre-push-audit.md
?? docs/reports/2026-10-25-phase3-s1-renewal-and-decisions.md
?? docs/reports/2026-10-25-phase3-t1-prereq-fixes.md
?? docs/reports/2026-10-25-phase3-t1-security.md
?? docs/reports/2026-10-26-phase3-t1-email-closeout.md
                                            （本报告写入后新增为第 7 个未跟踪报告）

$ git diff --stat
 apps/api/app/core/security.py     | 123 +++++++++++++++++++++++++++++++++++++-
 docs/design/phase3-auth-design.md |  63 ++++++++++++++++---
 2 files changed, 174 insertions(+), 12 deletions(-)

$ git diff --numstat -- docs/design/phase3-auth-design.md
54	9	docs/design/phase3-auth-design.md

$ ./.venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=short
180 passed in 6.79s                 pytest_exit=0

$ ./.venv/Scripts/python.exe -m ruff check apps/api
All checks passed!                  check_exit=0

$ uv lock --check
Resolved 46 packages in 1ms         uv_exit=0
```

另执行了**只读**的文档结构自检脚本（章节编号 / 悬空引用 / 表格列数 / 代码块闭合）与**只读**的邮箱规则实测脚本（第 2 节那张表的第三列），两者都用 `sys.path.insert(0, "apps/api")` 直接 import 现有实现，**未修改任何文件**。

> 说明：`pytest` 的 180 项与上一轮结束时的数字相同，说明本轮文档改动没有影响任何测试 —— 这不是"拿旧结果充数"，而是刚刚这一次运行的真实输出（`/tmp/pt_final_d10.txt`）。

### 明确未执行的操作

`git add` / `git commit` / `git push` / `git fetch` / `git pull` / `git reset` / `git rebase` / `git checkout` / `git clean` / `git amend` —— **一条都没执行**。`HEAD` 仍是 `f03c4dada9e26332a2bce375394b2418bcea86d2`，ahead/behind 仍是 **13 / 0**（`origin/main = d6d9e98`）。

---

## 7. 遗留事项（按优先级）

| # | 事项 | 为什么不能由我决定 |
|---|---|---|
| 1 | **T1 邮箱部分仍未提交**（`security.py` 的 `M` + `test_email.py` 的 `??`） | Git 写操作本轮被明令禁止。T2 开工前必须提交，否则迁移与规则变更会混在同一次提交里 |
| 2 | Phase 3 是否只按"单实例单 worker"验收（§11.1） | 产品/部署口径，影响 T5/T6 的实现深度 |
| 3 | 路线图 §11 / §3 的状态与 104→180 基线（C1/C2） | 属阶段收口动作，等你确认后更新 |
| 4 | `security.py:170` 的注释引用已漂移（C3） | 需改 `.py`，本轮禁改 |

---

## 8. 结论

- **G0–G7 与 R1 全部有明确记录**，规则原文集中在 §6.4.1 与 §8.3，决策索引在 §18.5 与 §20，**没有任何一条仍写成"待确认"或"待裁决"**。
- **文档与实现逐条对齐**（第 2 节第三列是实测，不是抄写）：8 项决定对应的代码行为全部符合，包括两项最容易悄悄走样的 —— G6 的宽松口子仍开着、R1 的配置字段确实尚不存在。
- **设计文档自洽**：79 个编号章节无重复、无悬空引用、表格列数一致、代码块闭合、`git diff --check` 干净。
- **审查文档无需修改**：它不含 G0–G7 / `AUTH_HASH_CONCURRENCY` 的待裁决条目；它自己的 `R1` 是风险编号，与本次的 `R1` 同名不同义（第 4 节已写明）。
- **未提交、未推送、未改任何代码/迁移/依赖文件**：两条独立证据（时间戳、按类型过滤的 `git status`）。
- **T2 的规则前提已封闭**；真正的阻塞只剩"T1 邮箱部分尚未提交"这一件 Git 动作。
