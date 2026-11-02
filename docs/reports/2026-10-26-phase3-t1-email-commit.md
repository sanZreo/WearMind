# Phase 3 / T1 邮箱功能独立提交报告

- 日期：2026-10-26
- 范围：仅 T1 的邮箱规范化与格式校验（含必要设计文档更新）的一次独立提交
- 结论：**已提交 `50d050d`；未推送远端；未开始 T2；未修改任何数据库迁移或 schema**

---

## 1. 初始状态（只读核对，未 fetch / pull）

| 项 | 实测值 |
|---|---|
| 仓库路径 | `E:/WearMind`（`pwd` 实测） |
| 分支 | `main` |
| 初始 HEAD | `f03c4dada9e26332a2bce375394b2418bcea86d2`（与预期**一致**） |
| `origin/main` | `d6d9e98185c3b6ba1d3bb1b2f1c1f4e7b9a2e54f`（本地远端跟踪引用，未 fetch） |
| 起始 ahead/behind | `13 / 0` |
| 工作区 | `M apps/api/app/core/security.py`、`M docs/design/phase3-auth-design.md`、`?? apps/api/tests/test_email.py`，另有 7 份未跟踪报告 |

`git diff --stat`：2 文件 +174/−12（暂存前）；`git diff --check` → exit 0。

分支、HEAD、工作区与预期完全一致，无需停止。

## 2. 文件范围与实际改动

| 文件 | 状态 | 用途 |
|---|---|---|
| `apps/api/app/core/security.py` | `M`，+123/−4 | 模块 docstring 扩为"密码 + 邮箱"；新增 `MAX_EMAIL_LENGTH=254` / `MAX_EMAIL_LOCAL_LENGTH=64` / `MAX_EMAIL_LABEL_LENGTH=63`、`_LOCAL_ALLOWED` / `_DOMAIN_ALLOWED`、`EmailFormatError`、`normalize_email`、`validate_email_shape` + 两个私有辅助。原有 `hash_password` / `verify_password` / `needs_rehash` / `dummy_verify` **一行未改**，无无关重构 |
| `apps/api/tests/test_email.py` | `A`（新建，229 行，53 项） | 4 项 normalize + 12 项合法形态 + 29 项非法形态（含原因码断言）+ 3 项长度边界 + 1 项原因码区分 + 3 项不回显 + 1 项端到端 422 响应体 |
| `docs/design/phase3-auth-design.md` | `M`，+67/−14 | 新增 §6.4.1（G0–G7 逐条裁决）、§8.3（D11：`AUTH_HASH_CONCURRENCY` 移到 T5）、§11.1 顶部部署前提（D12）、§18.5（D10/D11/D12 索引）；同步 §15 的 T1/T5 两行、§17 配置项行、§20 状态表与"下一步" |

### 本轮对文档做的两处最小必要更新（提交前）

1. **§11.1 / §18.5 / §20 补 D12**。原文档把"Phase 3 是否只按单实例单 worker 验收"写成**尚未回答**（§20 末尾）。本轮该前提已确认，故按"只在本文件内做最小必要更新"的要求补记：§11.1 表头加一条"已确认的验收前提"，§18.5 增 D12 行，§20 状态表增一行，并删掉"仍未回答"的旧段落。
2. **§20 去掉已经失效的"邮箱部分尚未提交"警告**，改写为"T1 已全部提交完毕"。若不改，本次提交本身会包含一句立刻为假的陈述。

另修正 `security.py` 一处注释：`MAX_EMAIL_LABEL_LENGTH` 原写"见报告 §3 缺口 G4"（该报告不入库且章节号不符），改为指向 **§6.4.1 G4（D10 裁决）**，使 `.py` 的引用在仓库内自洽。

## 3. 规则核对（实现 / 测试 / 文档三方一致）

| 编号 | 要求 | 实现 | 测试 | 结论 |
|---|---|---|---|---|
| G0 | 先 normalize 再 validate；校验只接受规范化入参 | `validate_email_shape` 首行判 `email == ""`，随后 `normalize_email(email) != email` → `not_normalized` | `test_rejected_shapes` 用大写/首尾空白/换行/纯空白 5 例钉死 | ✅ |
| G1 | 保留 RFC 5322 atext 风格本地部分；拒空格、控制字符、非 ASCII；不擅自缩窄 | `_LOCAL_ALLOWED` = `a-z` + `0-9` + `` !#$%&'*+-/=?^_`{|}~ `` + `.` | `o'brien@`、`a+b@`、`user_name@` 接受；`a b@`、`用户@`、`ali\nce@` → `local_char` | ✅ |
| G2 | 拒域名标签首尾 `-` | `domain_label_edge_hyphen` | `alice@-.com`、`alice@example-.com` | ✅ |
| G3 | 拒连续点与空标签 | 本地 `local_double_dot`；域名 `domain_empty_label`（与"前后点"分开） | 两例 + `test_empty_domain_and_no_dot_are_distinguished` | ✅ |
| G4 | 单标签 ≤ 63 | `MAX_EMAIL_LABEL_LENGTH=63` | `test_domain_label_length_boundary_is_exactly_63`（63 过 / 64 → 附 `max_length=63`） | ✅ |
| G5 | 不设总长度下限；空串仍拒 | 无下限分支；空串 → `blank` | `("", "blank")`；`a@x.com`（6 字符）在接受列表 | ✅ |
| G6 | 不加"TLD ≥2 字符"或"TLD 必须含字母" | 域名段无 TLD 专项分支 | 无 TLD 用例，无反向断言；`a@x.c` 属有意放行（§6.4.1 G6 已注明） | ✅ 一致（知情接受） |
| G7 | 254 在纯函数与 schema 两处都要有 | 纯函数已落地 | `test_total_length_boundary_is_exactly_254`（254 过 / 255 拒） | ⚠️ 纯函数侧 ✅；**schema 侧不存在**（仓库无 `app/schemas/`），文档已明写"尚不存在，T4/T5 不得省略"，**未声称已完成** |
| R1 | 不加 `AUTH_HASH_CONCURRENCY`、不实现信号量 | `grep -rn "AUTH_HASH_CONCURRENCY\|auth_hash_concurrency\|Semaphore\|BoundedSemaphore" apps/api` → **无匹配** | — | ✅ 未添加 |
| 部署前提 | 单实例、单 worker；保证范围不得写成多实例通用 | §11.1 表 + D12 | — | ✅ 已定稿（本轮补记） |

## 4. 验证结果（真实退出码）

| 命令 | 退出码 | 结果 |
|---|---|---|
| `./.venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=short` | **0** | **180 passed in 8.47s**（与 127 + 53 基线一致） |
| `./.venv/Scripts/python.exe -m ruff check apps/api` | **0** | `All checks passed!` |
| `uv lock --check` | **0** | `Resolved 46 packages in 1ms` |
| `git diff --check` | **0** | 无输出 |
| `git diff --cached --check` | **0** | 无输出 |
| `git diff HEAD^ HEAD --check` | **0** | 无输出 |
| （附加）`ruff format --check` 两个 `.py` | **0** | `2 files already formatted` |

未做全仓批量格式化。

## 5. 提交

- 提交哈希：**`50d050d82f72c415a04b3aee5c7266bf12c52c4b`**
- 标题：`feat(auth): add email normalization and validation`
- 文件清单（3 个，与暂存前 `git diff --cached --name-only` 完全一致）：

```
apps/api/app/core/security.py        | 123 +++++++++++++++++++-
apps/api/tests/test_email.py         | 229 ++++++++++++++++++++++++++++++++++++++
docs/design/phase3-auth-design.md    |  67 +++++++++--
3 files changed, 405 insertions(+), 14 deletions(-)
```

`create mode 100644 apps/api/tests/test_email.py`（新增文件）。未使用 `git add -A` / `.` / `commit -a`，未 amend，未跳过任何钩子（仓库无 pre-commit 钩子触发）。

## 6. 提交后状态

| 项 | 值 |
|---|---|
| `git status --short` | 只剩 7 份未跟踪报告（`docs/reports/` 下），无已修改未提交文件 |
| HEAD | `50d050d82f72c415a04b3aee5c7266bf12c52c4b` |
| `origin/main` | `d6d9e98185c3b6ba1d3bb1b2f1c1f4e7b9a2e54f`（**与提交前相同，未移动**） |
| ahead / behind | `14 / 0` |

未跟踪报告（全部**未**暂存，符合要求）：
`2026-10-25-phase3-doc-closeout.md`、`2026-10-25-phase3-pre-push-audit.md`、
`2026-10-25-phase3-s1-renewal-and-decisions.md`、`2026-10-25-phase3-t1-prereq-fixes.md`、
`2026-10-25-phase3-t1-security.md`、`2026-10-26-phase3-t1-decision-closeout.md`、
`2026-10-26-phase3-t1-email-closeout.md`，以及**本报告**。

## 7. 异常与遗留

1. **无异常**：分支 / HEAD / 工作区与预期一致，四条检查全部 exit 0，暂存区严格 3 文件。
2. **遗留（不影响本次提交的完整性，但需知会）**：
   - `docs/planning/WearMind-Project-Roadmap.md:143` 仍写"当前基线 104 项"（实测 180），`:764` 仍写"当前阶段 3.0 文档收口"。本任务禁止修改未列出文件，故未动。
   - `docs/planning/phase3-auth-design-review.md` 仍自称"五问全解"，与其独立复审结论存在口径差；同样不在本次范围内。
   - `git` 输出两条 `LF will be replaced by CRLF` 警告：仓库既有换行策略，非本次引入，未做任何换行转换。
3. **下一步约束**：T2（`auth_identities` / `sessions` 模型与迁移）尚未开始，也未创建任何迁移文件。

---

**声明**：本任务没有推送远端，没有开始 T2，也没有修改数据库迁移。
