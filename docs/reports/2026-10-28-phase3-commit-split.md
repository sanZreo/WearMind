# Phase 3 / Round 26 —— 提交授权执行：分 3 个 commit（**未 push**）

日期：2026-10-28
执行前 HEAD：`2990624`（T3）；执行后 HEAD：**`b82d6a1`**
ahead：16 → **19**（`origin/main...HEAD` = `0  19`，behind 0）
测试：**520 passed**（提交后在工作区复跑，54.98s，exit 0）

---

## 1. 三个 commit（实际结果）

| # | 短 SHA | 完整 SHA | 消息 | 文件数 | 增删 |
|---|---|---|---|---|---|
| 1 | `35a5100` | `35a510038f096480a34e94eb8a84ce788db95bd4` | `feat(auth): add registration, login, error classes and hash gate` | 13 | **+2580 / −10** |
| 2 | `2c32ef3` | `2c32ef38c3595fb8303d0e639b0182c1469caf5b` | `feat(auth): add rate limiting, identity resolution and read-only endpoints` | 14 | **+2318 / −36** |
| 3 | `b82d6a1` | `b82d6a1836e4600b1d9c5f1ceda0031216065ccf` | `feat(auth): add CSRF, write endpoints, audit logging and test matrix` | 14 | **+3103 / −86** |

合计 **41 个文件、+8001 / −132**。`git log --oneline -5`：

```
b82d6a1 feat(auth): add CSRF, write endpoints, audit logging and test matrix
2c32ef3 feat(auth): add rate limiting, identity resolution and read-only endpoints
35a5100 feat(auth): add registration, login, error classes and hash gate
2990624 feat(auth): add session service
95c4edf feat(auth): add identity and session models
```

提交后 `git status --porcelain=v1` 只剩 **22 个未跟踪的 `docs/reports/*`**（含 `audit/`），按约定未提交。

---

## 2. 提交前的三项核对

### 2.1 清单 vs 工作区（发现一处不符 → 停下问，已裁决）

| 检查 | 结果 |
|---|---|
| 三份清单共 40 个文件是否都有改动 | ✅ 全部命中（无写错路径、无空操作） |
| git 有改动但**不在任何清单** | ⚠️ **1 个**：`apps/api/app/core/user_context.py` |
| `docs/reports/` 下未跟踪 | 22 个（按约定不提交） |

`user_context.py` 是 T7 的改动（新增 `session_id: int \| None = None` + 身份来源与会话的一致性校验），而 Commit 2 里既有读它的 `deps.py`、构造它的 `identity.py`，也有测它的 `test_user_context.py` —— 三者都在、被测对象不在。按铁律停下询问，**用户裁决：归入 Commit 2**。因此 Commit 2 实际为 14 个文件（清单 13 + 该文件）。

### 2.2 凭据 / PII 扫描（只报路径与类别，不回显值）

自建 9 条规则 + **阳性对照**（首轮「IDE/工具链路径」规则写错、对照未命中 → 修正后重跑，全部命中）。扫描 40 个待提交文件，40 处命中经**掩码上下文**逐条分类，**无真实凭据**：

| 类别 | 处数 | 分类结论 |
|---|---|---|
| 真实邮箱 | 26 | 全部是文档 / 测试里的示例地址（`A@X.COM`、`a@-example.com`、`a@example..com` 等非法样例） |
| env 式赋值 | 7 | 测试用口令常量（`PASSWORD` / `NEW_PASSWORD` / `VALID_PASSWORD`） |
| DSN 内嵌凭据 | 3 | `test_config.py` 里指向 `localhost` 的假 DSN |
| 长随机串 | 3 | 唯一约束名字面量、`DEV_UUID` 常量、设计文档里的令牌形态示例 |
| PEM / 云 AccessKey / 真 PHC / 用户名 / IDE 路径 | **0** | —— |

补充确认：`security.py` 里**没有** PHC 字面量（`_DUMMY_PHC` 是导入期生成的），因此「PHC 规则零命中」不是漏报。`.env` 未被跟踪，`.workbuddy/` 在忽略列表内。

### 2.3 施工痕迹扫描

`print()` / `breakpoint` / `pdb` / `TODO|FIXME|XXX|HACK` / 被注释掉的代码 / 本机绝对路径：**全部 0 命中**。
「临时文件名」7 组命中经逐行核对全是正则误匹配（`exc.orig`、`audit.origin_rejected`、`*.rejected` 被 `\.orig` / `\.rej` 命中），**不是残骸文件**；`config.py:50` 的 `.env` 是 `Settings(env_file=".env")` 的合法用法。

### 2.4 钩子

`core.hooksPath` 未设置、`.git/hooks/` 无自定义钩子 → 提交不经过任何钩子（也**没有**使用 `--no-verify`）。

---

## 3. 一处结构性发现（**未擅自处理**）

按**文件**切分任务，会产生两个「中间树不可 import」的提交：

| 树 | 缺什么 | 证据 |
|---|---|---|
| Commit 1 之后 | `routes/auth.py` 从 `app.api.deps` 导入 **11** 个名字，其中 **9** 个要到 Commit 2 才存在（`require_origin`、`LoginAttemptDep`、`enforce_register_ip_limit`、`require_csrf`、`require_csrf_optional`、`require_authenticated_session`、`enforce_csrf_issue_limit`、`session_token`、`OptionalContextDep`） | 用 AST 比对 `git show HEAD:...routes/auth.py` 的 `ImportFrom` 与 `git show HEAD:...deps.py` 的定义集合 |
| Commit 2 之后 | `deps.py` 导入 `app.core.csrf.verify_csrf_token`，而 `csrf.py` 在 Commit 3 才提交（`git cat-file -e HEAD:apps/api/app/core/csrf.py` → 不存在） | 同上 |

**后果**：`git bisect` / 单独检出中间提交时，那两个提交跑不起来（import 失败）。**Commit 3 之后整体一致，520 passed。**

**没有擅自重排**：修好它需要 amend / rebase / reset —— 三者都在本轮禁止清单里。若需要"每个 commit 独立可跑"的历史，可选（**需另行授权**）：① 把 `deps.py`、`core/csrf.py` 一并前移到 Commit 1；② 或把三个 commit 合成一个。**本轮不动。**

---

## 4. 提交后核对

| 命令 | 结果 |
|---|---|
| `git log --oneline -5` | 见 §1（3 条新提交在第 1–3 行） |
| `git status --porcelain=v1` | 只剩 22 个 `?? docs/reports/...`（含 `audit/`） |
| `git rev-list --left-right --count origin/main...HEAD` | **`0	19`**（behind 0 / ahead 19；提交前为 `0	16`） |
| `uv run pytest -o addopts="" -q` | **520 passed in 54.98s**，exit 0 |
| `git push` | **未执行**（未授权） |

---

## 5. 边界声明

1. **未 push**；`origin/main` 仍停在 `d6d9e98`，本地 ahead 19。
2. **未** amend / reset / rebase / `git add -A` / `git add .`；每次 `git add` 都是 13–14 条**显式路径**。
3. **未** 改任何文件内容：本轮只做 `add` + `commit`；工作区与 HEAD 一致（`status` 无 ` M`）。
4. **未** 提交 `docs/reports/*`（22 个仍为未跟踪）、未提交 `.workbuddy/`（本就在忽略列表）。
5. **未** 使用 `--no-verify`（本来也没有钩子）。
6. 唯一的"内容改动"发生在**提交之前**的 R25（F3 那两行断言），本轮没有新增修改。

---

## 6. 现在的准确表述

- T1–T3 与 **T4–T10 全部已提交**（`2990624` 之后新增 3 个 commit，HEAD `b82d6a1`）。
- **仍未 push**，因此这三条提交只在本机；`origin/main` 仍是 `d6d9e98`。
- **仍未"验收"**：本轮做的是"把工作区落进 git 历史"，不是人工复核。T4 的 3 项低严重度偏离、T7 的"有条件接受"、D30 分层债务、D20 的"①+"仍在 §20 末尾的待办里。
