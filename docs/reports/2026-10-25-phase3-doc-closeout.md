# Phase 3 / 3.0 文档收口与前置确认 —— 验收报告

- 日期：2026-10-25
- 范围：**仅文档**。不写实现代码、不装依赖、不建迁移、不改 `.env`
- 仓库：`E:/WearMind`，分支 `main`
- 执行前 `HEAD`：`57850c9`（ahead=1 / behind=0）
- 执行后 `HEAD`：`c52efed`（ahead=3 / behind=0，**未推送**）

---

## 1. 结论摘要

| 项 | 结果 |
|---|---|
| 文档改动是否全部落地 | ✅ 4 项路线图 + 4 处设计文档 |
| 是否有 `.py` / 依赖 / 迁移 / 配置变更 | ❌ **没有**（`git status` 无任何代码文件） |
| 后端测试基线 | ✅ **104 passed in 9.35s**，exit=0，与改动前一致 |
| 是否 `git add -A` / `git add .` | ❌ 没有，两次均用显式路径 |
| 是否 push / reset / rebase / amend / force | ❌ 全部没有 |
| 提交数 | 2 个，各自只含一个文件 |
| 未跟踪文件 | 2 个（均为报告，按约定不入库） |

---

## 2. 修改文件清单

| 文件 | 变更 | 提交 |
|---|---|---|
| `docs/planning/WearMind-Project-Roadmap.md` | +43 / −27 | `841bd80` |
| `docs/design/phase3-auth-design.md` | +23 / −7 | `c52efed` |
| `docs/reports/2026-10-25-phase3-doc-closeout.md` | 新建（本文件，**未提交**） | — |

**没有修改的文件**（本轮严格排除）：`apps/api/**/*.py`、`apps/web/**`、`pyproject.toml`、`uv.lock`、`alembic` 迁移、`.env`、`.env.example`、`.gitignore`。

---

## 3. 四项裁决的落地位置

### 3.1 R1 → 采用方案 ②：会话时长独立成 [x] 项

**改动**：把「正式认证方式」条目里的从句 `；会话时长见同文件 D2（空闲 7 天 / 绝对 30 天）` **移出**，另建一条：

```
- [x] 会话时长：**空闲 7 天 / 绝对 30 天**。**2026-10-25 确认**，依据 `docs/design/phase3-auth-design.md` §18 D2。
```

**验证**：`grep "空闲 7 天"` 在整份路线图中**只命中 1 行**（`docs/planning/WearMind-Project-Roadmap.md:806`），口径单点化达成。

**结果**：§12 现为 `[x] = 4` / `[ ] = 12`（原 3 / 12）。**未新增任何 `[ ]` 项**，与 §18 D2「已确认」状态一致，不再自相矛盾。

### 3.2 R2 → §3 基线改写（不是追加）

**改动**（4 处，见 §5 完整 diff）：

1. 节标题：`HEAD = d6d9e98` → `HEAD = 57850c9`，时间戳 16:37。
2. 快照声明：补上「16:17 推送完成**之后**又追加 1 个未推送文档提交」。
3. 107–108 行：`HEAD` 改为 `57850c9` 及其标题；把「已同步（ahead=0/behind=0）」改写为「远端 `origin/main` = `d6d9e98`；**本地领先 1、落后 0**，`57850c9` 未推送」，并显式声明「本轮还会产生 2 个文档提交，实际 ahead 会继续增长，**推送一律由用户单独授权**」。
4. 未跟踪文件行：由「当前唯一未跟踪文件」改为「均不纳入提交」的两项表述。

**没有采用追加**，因此不存在「同时写着 ahead=0 和 ahead=1」的矛盾。

### 3.3 R3 → Phase 2.8 完成标准并入 §5

原 §11 的完成标准块整体移入 §5「Phase 2.8：文档脱敏提交」之下，并加了一句来源说明：

> **完成标准**（本节已归档，原列于旧 §11，因 §11 已切换到 Phase 3 而移入此处，内容未改）

**一处需要更正你的计数**：该块实际是 **6 条**，不是 5 条（`仅预期文档进入提交` / `staged diff 已人工核对` / `工作区状态清楚` / `无秘密进入新提交` / `未 push·force·重写` / `报告如实记录`）。6 条**原文照搬**，未增未删未改写。

§11 保留一行指向：`> Phase 2.8 已完成，其任务与完成标准见 §5「Phase 2.8」。本节不再是 Phase 2.8 的执行入口。` —— 历史未被静默删除。

### 3.4 R4 → Cookie 名按配置只认一个（不双认）

写入 §9.1 新增小节「Cookie 名的读取规则（→ T7 必须实现）」：

| `COOKIE_SECURE` | 只读 | 只写 |
|---|---|---|
| `false`（开发） | `wm_session` | `wm_session` |
| `true`（生产） | `__Host-wm_session` | `__Host-wm_session` |

理由按你的裁决逐字写入：若生产也读无前缀名，攻击者控制的子域可用 `Domain=example.com; name=wm_session` 种同名 Cookie 覆盖，`__Host-` 收益当场归零；`__Host-` 之所以有效正是因为浏览器**拒绝**带 `Domain` 的同名 Cookie，「两个名字都认」等于把门重新打开。

另补一条你未要求但属同一逻辑的必要说明：环境切换时旧名字 Cookie 读不到（等于强制重登一次），这是正确行为，**不得为「平滑过渡」加双名兼容**。

### 3.5 R5 → `resolve_user_context` 签名变更

写入了 **5 处**，让文档全文不再残留「只替换实现、签名不变」的说法：

| 位置 | 改动 |
|---|---|
| §1 现状表「身份解析入口」 | `✅ 只有一处要替换` → `⚠️ 只有一处要改，但**签名会变**：必须拿到 `Request` 才读得到 Cookie` |
| §1 结论段 | ③ 补「并让它底层的 `resolve_user_context` 能拿到 `Request`」 |
| §5 选 A 的理由 3 | 「只替换实现」→「**签名会变**……所以『零签名变更』这个说法不成立」 |
| §5 方案比较表「与现有代码契合度」 | `只换 get_user_context` → `只改 get_user_context（其底层签名会变）` |
| **§17 表格（新增一行）** | `app/services/identity.py::resolve_user_context` → **✅ 签名会变（不是「只换实现」）**，并说明调用方 `get_user_context` 需同步传参 |
| §15 **T7** | 明写「现为 `(session: Session)`，**拿不到 `Request`，因此读不到 Cookie**——不改签名这条任务无法实现」，给出建议签名 `(request: Request, session: Session)` |

### 3.6 T8 → CORS `allow_headers` 收敛

三处联动，避免只在 T8 写一句、其他章节仍说「显式配置」却看不到现状：

1. **§9.2 表格后新增「现状偏差（→ 必须由 T8 处理）」引述块**：指出 `apps/api/app/main.py` 当前 `allow_origins=settings.cors_origin_list` + `allow_credentials=True` + **`allow_headers=["*"]`**，说明 `*` 会让带凭据的预检放行任意自声明头，「哪些头允许跨源」这条约束形同不存在，将来新增敏感头会自动可跨源发送。
2. **T8 行**：把 CORS 从「显式配置」升级为「**CORS 收敛（强制项）**」——把 `allow_headers=["*"]` 改为显式列表（至少 `Content-Type`、`X-CSRF-Token`），`allow_credentials=True` 保留但不得与任何 `*` 通配并存，补 `Vary: Origin` 与 `no-store`。
3. §9.2 原有 `allow_methods` / `allow_headers` 行本就要求「不用 `*`」，故这是**代码向文档对齐**，不是新增需求。

**本轮未改 `main.py`**，一行代码都没动，符合「T8 才做」的边界。

---

## 4. 实际执行的命令

以下为本次**实际执行**的全部写入类命令（`git commit` 两条），其余均为只读。

```bash
# 1) 状态核对
git status --porcelain=v1 --untracked-files=all      # → 仅 1 条未跟踪
git rev-parse --short HEAD                           # → 57850c9
git rev-list --left-right --count origin/main...HEAD # → 0	1  (behind=0, ahead=1)
git diff --cached --name-only                        # → 空，无既有暂存需保护

# 2) 测试基线（本轮唯一连接数据库的命令，见 §4.1）
.venv/Scripts/python.exe -m pytest -q                # → 104 个点，exit=0（无汇总行，原因见 §4.1）
.venv/Scripts/python.exe -m pytest -o addopts="" -q  # → 104 passed in 9.35s  ← 取汇总行
.venv/Scripts/python.exe -m pytest --co -q           # → 收集用例按文件分布，合计 104

# 3) 提交 1（路线图，显式路径）
git add -- docs/planning/WearMind-Project-Roadmap.md
git diff --cached --name-only                        # → 仅该文件
git commit -m "docs: update phase 3 execution entry in roadmap"

# 4) 提交 2（设计文档，显式路径）
git add -- docs/design/phase3-auth-design.md
git diff --cached --name-only                        # → 仅该文件
git commit -m "docs: record cors and cookie deviations in phase 3 tasks"

# 5) 事后核验
git log --oneline -4
git rev-list --left-right --count origin/main...HEAD # → 0	3  (behind=0, ahead=3)
git status --porcelain=v1 --untracked-files=all      # → 仅 2 条未跟踪报告
git diff --cached --name-only                        # → 空
git show <sha> --format="" -- <file>                 # 用于导出 §5 的 diff
```

**没有执行**：`git push`、`git fetch`、`git pull`、`git reset`、`git rebase`、`git merge`、`git checkout`、`git cherry-pick`、`git commit --amend`、`git clean`、`git add -A`、`git add .`。

### 4.1 测试的两个必须说明的点

**① 测试会真实连接开发库。** `.venv` 内的 pytest 从 `apps/api/.env` 直读 `DATABASE_URL`，连的是本机 PostgreSQL 17 开发库。每个用例跑在最终整体 rollback 的外层事务里，**不落残留数据**；但「跑测试 = 建立真实数据库连接」是事实，不粉饰。本轮**未修改任何表结构、未执行迁移**。

**② 为什么第一次跑没有 `104 passed` 汇总行。** 根 `pyproject.toml` 的 `addopts = "-q"`，命令行再传 `-q` 等于 `-qq`，pytest 会**丢掉汇总行**，只剩进度点。第一次输出为 2 行圆点（72 + 32 = 104），据此推断通过但**不足以作为证据**。因此追加 `-o addopts="" -q` 重跑，拿到确定性汇总行：`104 passed in 9.35s`，退出码 0。报告只认后者。

---

## 5. 实际 diff

### 5.1 提交 1：`841bd803cd0add6869572a2e9adcaa18b884f6dc`

`docs: update phase 3 execution entry in roadmap` —— 1 file changed, 43 insertions(+), 27 deletions(-)

```diff
-## 3. 当前项目基线（截至 2026-10-25，`HEAD = d6d9e98`）
+## 3. 当前项目基线（截至 2026-10-25 16:37，`HEAD = 57850c9`）
 
 > 这些信息来自当前已审阅的阶段报告；执行下一阶段前，WorkBuddy 必须重新检查实际仓库，不能仅依赖本文件。
-> **本节为快照**：如实记录 2026-10-25 16:17 推送完成后的状态。任何后续提交都会使本节过期，不得反过来以本节为准去否认 `git log` 的事实。
+> **本节为快照**：如实记录 2026-10-25 16:17 推送完成、并在其后追加 1 个未推送文档提交（`57850c9`）之后的状态。任何后续提交都会使本节过期，不得反过来以本节为准去否认 `git log` 的事实。
 
-- 当前 `HEAD`：`d6d9e98`，标题 `docs: clarify follow-up status of phase 2.8 audit`
-- 远程 `origin/main` 与本地 `main` **已同步**（ahead=0 / behind=0）：2026-10-25 16:17 以快进方式推送 7 个提交（`5d6bdd0` … `d6d9e98`），远端实测与本地一致。
+- 当前 `HEAD`：`57850c9`，标题 `docs: update project baseline and decision log in roadmap`
+- 远端 `origin/main`：`d6d9e98`。2026-10-25 16:17 曾以快进方式推送 7 个提交（`5d6bdd0` … `d6d9e98`），当时远端实测与本地一致。
+- **本地领先 1 个提交、落后 0 个**（ahead=1 / behind=0）：`57850c9` 是 `d6d9e98` 之后新增的文档提交，**尚未推送**。本行书写时 ahead=1；本轮「Phase 3 / 3.0 文档收口」会再产生 2 个文档提交（本节更新、设计文档 T7/T8 偏差记录），它们同样尚未推送，故实际 ahead 会继续增长，**推送一律由用户单独授权**。
-- 当前唯一未跟踪文件：`docs/reports/2026-10-25-phase3-pre-push-audit.md`（推送前审计记录，尚未入库）。
+- 未跟踪文件（按约定**均不纳入提交**）：`docs/reports/2026-10-25-phase3-pre-push-audit.md`（推送前审计）；本轮另产出 `docs/reports/2026-10-25-phase3-doc-closeout.md`（文档收口验收报告），同样保持未跟踪。
```

```diff
@@ §5 Phase 2.8（+8 行，完成标准整体移入）@@
+- **完成标准**（本节已归档，原列于旧 §11，因 §11 已切换到 Phase 3 而移入此处，内容未改）：
+- 仅预期文档进入提交。
+- 提交前 staged diff 已人工核对。
+- 提交后工作区状态清楚。
+- 没有秘密或个人目录信息进入新提交。
+- 未执行 push、force push 或历史重写。
+- 验收报告如实记录所有实际命令与结果。
```

```diff
@@ §11（整节替换，−26 / +27）@@
-**当前阶段：Phase 2.8 — 文档脱敏提交。**
+**当前阶段：Phase 3 — 正式身份认证与授权 / 子步骤 3.0「文档收口与前置确认」。**
+
+> Phase 2.8 已完成，其任务与完成标准见 §5「Phase 2.8」。本节不再是 Phase 2.8 的执行入口。
 
-### 目标
-只提交已经审核过的文档脱敏改动，不推送、不改写历史、不开发新功能。
+### 目标
+把 Phase 3 的实现前置条件在**文档层面**收口，使 T1 能无歧义开工。**本步骤不写任何实现代码。**
+
+### 明确不做
+- 不修改任何 `.py` 文件（含 `apps/api/app/main.py` 的 CORS 配置 —— 那是 T8 的事）。
+- 不安装依赖（`argon2-cffi` 仍在 T1 才引入）。
+- 不创建数据库迁移、不建表、不向数据库写入。
+- 不修改 `.env` 与系统配置。
+- 不推送、不改写历史。
 
 ### 任务
-1. 重新检查 `git status --short`。
-2. 查看 `docs/runbooks/postgresql-17-install.md` 的完整 diff。
-3. 确认只存在预期的一行脱敏。
-4. 只暂存该文件。
-5. 提交：
-   `docs: redact machine-specific paths in PostgreSQL runbook`
-6. 查看提交 SHA、`git status --short`、`git log -3 --oneline` 和 `origin/main` ahead/behind。
-7. 把验收报告写入 `docs/reports/`，但不要自动将报告纳入本次提交。
-8. 不推送 GitHub。
-9. 不重写历史。
-10. 完成后等待用户和独立审核 Agent 审核。
+1. 修正执行入口：§11 由 Phase 2.8 切换到 Phase 3 / 3.0（本节）。
+2. 更新 §3 基线快照到当前实际 `HEAD`，如实记录 ahead/behind。
+3. §12 决策日志：把「会话时长」从「正式认证方式」条目中拆出，独立成一条已确认项，使该口径在文档中只出现一处。
+4. 设计文档与**代码现状**对齐，写入 T7 / T8：
+   - `apps/api/app/main.py` 目前 `allow_headers=["*"]` 与 `allow_credentials=True` 并存 → T8 必须收敛为显式列表。
+   - `resolve_user_context` 当前签名 `(session: Session)` 读不到 Cookie → T7 必须改为可访问 `Request`。
+   - Cookie 名按 `COOKIE_NAME_PREFIX` **只认当前环境对应的一个**，生产不读无前缀名。
+5. 输出验收报告到 `docs/reports/`，**不纳入提交**。
+
+### 完成标准
+- 上述文档改动全部落地，且**没有**任何 `.py` / 依赖 / 迁移 / 配置变更。
+- 后端测试与改动前一致（重跑结果如实记录，不修饰）。
+- 两个提交各自只含预期文件，全程未使用 `git add -A` 或 `git add .`。
+- 未执行 push / force push / reset / rebase / amend。
+- 本轮报告如实记录实际命令、实际测试输出与遗留问题。
+- 完成后等待用户与独立审核方审核，审核通过后才进入 T1。
```

```diff
@@ §12（拆分会话时长）@@
-- [x] 正式认证方式：**服务端有状态会话 + `HttpOnly` Cookie，不使用 JWT**；…… 依据同上 §0、§6、§18；会话时长见同文件 D2（空闲 7 天 / 绝对 30 天）。
+- [x] 正式认证方式：**服务端有状态会话 + `HttpOnly` Cookie，不使用 JWT**；…… 依据同上 §0、§6、§18。
+- [x] 会话时长：**空闲 7 天 / 绝对 30 天**。**2026-10-25 确认**，依据 `docs/design/phase3-auth-design.md` §18 D2。
```

### 5.2 提交 2：`c52efed4a2ab938892ea9ef8401d6454f0601dae`

`docs: record cors and cookie deviations in phase 3 tasks` —— 1 file changed, 23 insertions(+), 7 deletions(-)

```diff
@@ §1 现状表：身份解析入口 @@
-| 身份解析入口 | `resolve_user_context(session)`，唯一 | `app/services/identity.py` | ✅ 只有一处要替换 |
+| 身份解析入口 | `resolve_user_context(session)`，唯一 | `app/services/identity.py` | ⚠️ 只有一处要改，但**签名会变**：它必须能拿到 `Request` 才读得到 Cookie（T7、§17） |
@@ §1 结论段 @@
-只需要：① …；② …；③ 把 `get_user_context` 的内部实现从"读配置"换成"读会话"。
+只需要：① …；② …；③ 把 `get_user_context` 的实现从"读配置"换成"读会话"，**并让它底层的 `resolve_user_context` 能拿到 `Request`**（现签名只有 `session`，取不到 Cookie —— 见 T7、§17）。
@@ §5 方案比较表 @@
-| 与现有代码契合度 | 中 | ★★★ 只换 `get_user_context` | ★★ 同 | …
+| 与现有代码契合度 | 中 | ★★★ 只改 `get_user_context`（其底层签名会变） | ★★ 同 | …
@@ §5 选 A 理由 3 @@
-3. **改动面最小**：…只替换 `get_user_context` 的实现。
+3. **改动面最小**：…只改 `get_user_context` 及其底层 `resolve_user_context`（**后者的签名会变** —— 必须能拿到 `Request` 才读得到 Cookie，见 T7、§17。所以"零签名变更"这个说法不成立，改动仍局限在身份解析一处）。
```

```diff
@@ §9.1 新增 Cookie 名读取规则（+13 行）@@
+**Cookie 名的读取规则（→ T7 必须实现）**
+
+运行时**只认当前环境对应的那一个名字**，由 `COOKIE_NAME_PREFIX` 决定：
+
+| `COOKIE_SECURE` | 只读这个名字 | 只写这个名字 |
+|---|---|---|
+| `false`（开发，`http://localhost`） | `wm_session` | `wm_session` |
+| `true`（生产，HTTPS） | `__Host-wm_session` | `__Host-wm_session` |
+
+**不得同时接受两个名字。** 若生产环境也读无前缀的 `wm_session`，攻击者控制的子域（如 `blog.example.com`）就能用 `Domain=example.com; name=wm_session` 种一个同名 Cookie 覆盖它，服务端照收 —— `__Host-` 前缀的全部收益当场归零。`__Host-` 之所以有效，正是因为浏览器**拒绝**任何带 `Domain` 的同名 Cookie；"两个名字都认"等于把这扇门重新打开，属于把加固措施自我抵消。
+
+> 副作用：环境切换时旧名字的 Cookie 不会被新代码读到（等于强制重新登录一次）。这是正确行为，不是 bug —— 不要为"平滑过渡"去加双名兼容。
```

```diff
@@ §9.2 CORS 表后新增现状偏差块 @@
+> **现状偏差（→ 必须由 T8 处理）**：`apps/api/app/main.py` 目前是 `allow_origins=settings.cors_origin_list` + `allow_credentials=True` + **`allow_headers=["*"]`**。`allow_headers` 用 `*` 时，带凭据的预检会把请求方声明的任意头原样放行，于是"哪些头允许跨源"这条约束形同不存在——将来任何人加一个敏感头（比如某种内部调试头）都自动可跨源发送，而没人会注意到。T8 必须把 `allow_headers` 收敛为显式列表（至少含 `Content-Type` 与 `X-CSRF-Token`），**移除 `["*"]`**；`allow_credentials=True` 保留，但它不能与任何 `*` 形式的通配并存。**本轮不改代码，仅记录为 T8 的强制产出。**
```

```diff
@@ §15 T7 / T8 @@
-| T7 | 身份接入 | 改 `resolve_user_context`：**先会话、后开发身份**（仅"无 Cookie"时回落）；`UserContext` 增可选 `session_id`；`auth_mode` 三值 | T3, T4 |
-| T8 | CSRF 令牌与来源校验 | …；CORS 显式配置（含 `Vary: Origin`、`no-store`） | T3, T4 |
+| T7 | 身份接入 | **`resolve_user_context` 的签名必须改**：现为 `(session: Session)`，**拿不到 `Request`，因此读不到 Cookie**——不改签名这条任务无法实现。改为可访问 `Request`（如 `(request: Request, session: Session)`），由它取 `Cookie`；Cookie 名按 `COOKIE_NAME_PREFIX` **只认当前环境一个**（§9.1，生产不读无前缀名）；**先会话、后开发身份**（仅"无 Cookie"时回落）；`UserContext` 增可选 `session_id`；`auth_mode` 三值 | T3, T4 |
+| T8 | CSRF 令牌与来源校验 | …；**CORS 收敛（强制项）**：把 `apps/api/app/main.py` 的 `allow_headers=["*"]` 改为显式列表（至少 `Content-Type`、`X-CSRF-Token`），`allow_credentials=True` 保留但不得与任何 `*` 通配并存；补 `Vary: Origin` 与 `no-store`（§9.2 现状偏差） | T3, T4 |
```

```diff
@@ §17 兼容性表（新增一行）@@
+| `app/services/identity.py::resolve_user_context` | ✅ **签名会变**（不是"只换实现"） | 现签名 `(session: Session)` 读不到 Cookie，T7 必须改为可访问 `Request`；`app/api/deps.py::get_user_context` 需同步传参。**本行修正了此前"只替换实现"的说法**——签名不变就取不到 Cookie，任务不可实现 |
```

---

## 6. 文档质量校验

| 校验 | 方法 | 结果 |
|---|---|---|
| 表格列数一致 | 逐行比对 `|` 数量（跳过代码块） | 两份文档均 **0 处错行** |
| 交叉引用有效 | 提取全部 `§x.y`，与实际 `## x.y` 标题集合求差 | 设计文档 **0 悬空引用** |
| 行尾空白 | `git diff --check` | `NO_WS`，无问题 |
| 残留旧口径 | `grep "只替换\|只换实现"` | 仅 1 处，且是**故意保留**的「不是"只换实现"」纠正说明 |
| 会话时长口径 | `grep "空闲 7 天"` | 路线图 **1 处**（单点化达成） |
| 行数变化 | `wc -l` | 设计文档 1099 → **1116**（+17）；路线图 +19 |

---

## 7. 测试结果（如实记录）

```
$ .venv/Scripts/python.exe -m pytest -o addopts="" -q
........................................................................ [ 69%]
................................                                         [100%]
104 passed in 9.35s
exit=0
```

- 收集用例数：**104**（`--co -q` 按文件分布合计一致）
- 通过：**104**，失败 0，错误 0，跳过 0
- 与改动前基线**完全一致**（本轮未触碰任何 `.py`，符合预期）
- 解释器：`.venv/Scripts/python.exe` = Python 3.13.14
- **连接真实开发库**（见 §4.1 ①）
- **未运行** `ruff`：本轮无 `.py` 改动，跑它不产生任何关于本次改动的信息。若需要，可在 T1 开工前单独跑一次基线。

---

## 8. 最终 git status

```
$ git status --porcelain=v1 --untracked-files=all
?? docs/reports/2026-10-25-phase3-doc-closeout.md
?? docs/reports/2026-10-25-phase3-pre-push-audit.md

$ git diff --cached --name-only
（空）

$ git log --oneline -4
c52efed docs: record cors and cookie deviations in phase 3 tasks
841bd80 docs: update phase 3 execution entry in roadmap
57850c9 docs: update project baseline and decision log in roadmap
d6d9e98 docs: clarify follow-up status of phase 2.8 audit

$ git rev-list --left-right --count origin/main...HEAD
0	3
```

- 暂存区：**空**
- 已跟踪文件的未提交修改：**无**
- 未跟踪：**2 个，均为报告，按裁决不纳入提交**
- ahead / behind：**3 / 0**（`origin/main` 仍为 `d6d9e98`，未推送）
- 两个提交各只含 1 个文件，无意外暂存

---

## 9. 遗留问题

按严重度排列。**这些都不是本轮引入的**，但都卡在 T1 前面。

### 9.1 【阻断】滑动续期的 UPDATE 会被事务回滚

`apps/api/app/api/deps.py` 的 `get_db_session` 在 `finally` 里只 `session.close()`，**从不 commit**。因此依赖层发出的 `UPDATE sessions SET last_seen_at = now()` 会在请求结束被静默回滚，而 `Set-Cookie` 已经发出——正是设计文档自己判为**「真空洞」**的方向（服务端认为会话已过期，浏览器还在送 Cookie）。

**影响**：T3 的 `renew()` 与 T7 的解析路径都建立在这个前提上。**本轮未修**（属代码改动，未获授权），必须作为 T1 的第一件事解决——要么在依赖层显式提交续期，要么把续期写成独立短事务。**未解决前 T3 不能开工。**

### 9.2 【高】401 响应带不了清 Cookie 的指令

`app/core/errors.py` 的 `AppError` 没有 `headers` 参数，`_app_error_handler` 直接构造 `JSONResponse`，因此 401 无法同时 `Set-Cookie` 清掉失效 Cookie。而 §17 表格仍写着「`errors.py` 异常处理器 ❌ 不改」。

**本轮未改**（§17 那一行也原样保留，因为它与现状描述一致；但「不改」这个结论在 S1/S2 修完后**会变成错的**）。需在 T5 之前决定：给 `AppError` 加 `headers`，还是新增一个专用于认证失败的异常分支。

### 9.3 【高】「逐字节一致」的断言不可实现

`errors.py` 的 `_body()` 每次生成**随机** `request_id`。文档三处（§10、§16）要求「错误密码与不存在邮箱的响应逐字节相同」，在该实现下**必然失败**，连响应头都不可能一致。

**本轮未改**。修法有两条：断言改为「除 `request_id` 外逐字段相等」，或让两条路径共用同一个 `request_id`（本请求内本就该一致）。这是一句话的表述修订 + 一处测试写法，T5 阶段处理。

### 9.4 【高】`auth_mode` 三值在现结构下不可达

`config.py` 的 `auth_mode` 是 `Settings` 上的**两值** property，`/health` 原理上无法显示 `session`（那要依赖请求上下文）。而 T7 仍写着「`auth_mode` 三值」、§17 又写 `config.py ❌ 不改`。

**本轮未改**（未获授权，且属设计表述问题）。需拆成「进程级 `auth_mode`（development_identity / unauthenticated）」+「请求级身份来源」，或者改掉 T7 的措辞。

### 9.5 【中】`AppEnv` 无 `test`，矩阵缺 staging 行

`AppEnv` 只有 `development` / `staging` / `production`，设 `APP_ENV=test` 会直接启动失败；而 §13.1 的环境矩阵未覆盖 `staging + DEV_USER_ENABLED=true`（实际行为：能启动，但请求 401）。**本轮未改**。

### 9.6 【中】§9.6 来源校验矩阵的规则 2 需加限定

「带会话的写请求一律要 `X-CSRF-Token`」若不限定为「**已成功解析出会话**时」，则「Cookie 还在但会话已过期，用户重新登录」这一场景会被 403 卡死（自锁）。**本轮未改**。

### 9.7 【中】旧的复审报告与独立复审结论不一致

`docs/planning/phase3-auth-design-review.md`（`96990c3`，已推送）自述「五个主要问题均已解决」，但独立复审发现其中三项的**落地前提在代码里不成立**（即 §9.1–9.4）。该报告**未加任何状态说明**。

**本轮未改**（不在四项裁决范围内）。建议在 T1 前追加一节「独立复审后的状态更正」，或在报告顶端加一行指向独立复审报告——**但独立复审报告目前仍未入库**（在 `.workbuddy/audit/`，被 gitignore）。若要引用，必须先决定是否归档到 `docs/reports/`。

### 9.8 【低】§3 基线在本轮提交后再次过期

§3 写的是 `HEAD = 57850c9 / ahead=1`，而本轮产生 2 个新提交后实际为 `c52efed / ahead=3`。这是**快照的固有性质**（§3 已声明「任何后续提交都会使本节过期，不得反过来以本节为准去否认 `git log`」），不是新引入的错误。若希望它长期准确，应改为不写具体 SHA、只写「见 `git log`」。

### 9.9 【低】两份报告未入库

`docs/reports/2026-10-25-phase3-pre-push-audit.md` 与本报告均保持未跟踪，符合本轮约束。

---

## 10. T1 开工前置条件清单

按顺序，前 5 项为**硬前置**（不解决则 T1 会返工或写出错误的测试）：

| # | 条件 | 状态 | 归属 |
|---|---|---|---|
| 1 | **解决续期 UPDATE 被回滚**（§9.1）—— 明确「谁提交、在哪个事务边界提交」 | ❌ 未解决 | 代码（deps/session_service） |
| 2 | **`AppError` 支持 `headers`**，使 401 能清 Cookie（§9.2） | ❌ 未解决 | 代码（errors.py）+ §17 表述 |
| 3 | **一致性断言改为可实现形式**（§9.3） | ❌ 未解决 | 文档 §10/§16 + T5 |
| 4 | **`auth_mode` 拆进程级/请求级**，或改 T7 措辞（§9.4） | ❌ 未解决 | 文档 + 代码（config.py 或 health） |
| 5 | **环境矩阵补齐 staging 行，并注明无 `test` 值**（§9.5） | ❌ 未解决 | 文档 §13.1 |
| 6 | §9.6 规则 2 加「已解析出会话」限定 | ❌ 未解决 | 文档 §9.6 |
| 7 | 旧复审报告加状态更正，或决定其处置（§9.7） | ❌ 未解决 | 文档（需授权） |
| 8 | 是否推送当前 `ahead=3`（`841bd80` / `c52efed` / `57850c9`） | ⏸ 待你授权 | Git |
| 9 | 确认 Phase 3 按**单实例、单 worker** 验收（影响 T6 实现深度） | ⏸ 待你确认 | 决策 |
| 10 | `argon2-cffi` 未安装；T1 第一步需实测**中位耗时 + 并发峰值 RSS** 后定参 | 未开始 | T1 |

**结论：T1 现在还不能开工。** 前置条件 1–6 都是一两段文字 + 一两处小改，不推翻方案；但若跳过，T3 会基于错误的事务假设实现，T10 会写出一条必然红灯的测试。

---

## 11. 本轮未做（明确声明）

- 未修改任何 `.py` 文件（含 `apps/api/app/main.py` 的 CORS 配置）。
- 未安装或升级任何依赖（`argon2-cffi` 仍未安装）。
- 未创建迁移、未建表、未修改数据库结构。
- 未读取或输出 `.env`、密码、令牌、私钥、带凭据连接串。
- 未 push、未 fetch、未 pull、未 reset、未 rebase、未 merge、未 amend、未 clean、未强制推送。
- 未使用 `git add -A` 或 `git add .`。
- 未把本报告纳入任何提交。

---

## 12. ROUND 2 补记（2026-10-25 16:52）

本节为同一份报告的后续补记，不修改上文任何历史记录（§1–§11 保持 ROUND 1 结束时的原样）。

### 12.1 事实更正：本文件并非「未创建」

独立审核 ROUND 1 意见 **M-1** 称 `docs/reports/2026-10-25-phase3-doc-closeout.md`「尚不存在」。**该判断不成立**：本文件在 ROUND 1 结束时已写入磁盘（当时 440 行），只因按裁决**从未 `git add`** 而处于未跟踪状态。

审核方自述「只读解析 `.git`（本机无 `git` 命令）」，而**未跟踪文件不存在于任何 `.git` 对象中**，解析 refs/tree 永远看不到它 —— 这是取证方法的盲区，不是文件缺失。

复现方式（无需 git 命令，直接看工作区）：

```
$ git status --porcelain=v1 --untracked-files=all
?? docs/reports/2026-10-25-phase3-doc-closeout.md
?? docs/reports/2026-10-25-phase3-pre-push-audit.md
```

不过 M-1 的**实质要求（内容完整性核对）是成立的** —— 原报告缺 ruff 实测输出与「过程性断言」声明，故在本节补齐 §12.2、§12.4。

### 12.2 ruff 实测输出（ROUND 2 补测）

原 §7 末尾写「未运行 ruff：本轮无 `.py` 改动」。为满足验收要求，ROUND 2 补测。**两轮均未修改任何 `.py`**，因此以下输出与本报告描述的那个代码状态等价。

```
$ .venv/Scripts/python.exe -m ruff check apps/api
All checks passed!
exit=0
```

```
$ .venv/Scripts/python.exe -m ruff format --check apps/api
unformatted: File would be reformatted
   --> apps\api\app\core\config.py:115:30
unformatted: File would be reformatted
   --> apps\api\app\core\errors.py:94:25
unformatted: File would be reformatted
  --> apps\api\app\core\middleware.py:30:30
unformatted: File would be reformatted
  --> apps\api\app\db\session.py:59:21
unformatted: File would be reformatted
  --> apps\api\app\main.py:30:17
unformatted: File would be reformatted
   --> apps\api\app\repositories\item_repository.py:147:25
unformatted: File would be reformatted
  --> apps\api\migrations\versions\6efff137cb6c_create_users_and_items_tables.py:19:1
unformatted: File would be reformatted
   --> apps\api\tests\test_items_api.py:85:31
8 files would be reformatted, 32 files already formatted
exit=1
```

- 上面摘录了**每个文件的路径行与末行总结**；命令实际还逐文件打印了建议 diff（约 150 行），此处省略以免淹没结论，**完整文本可由同一命令原样复现**。
- 与独立审核 **M-2** 的实测（`8 files would be reformatted, 32 files already formatted`）**完全一致**。
- `ruff format`（真正改写文件）**本轮仍未执行**：它属路线图 §12 未决项，不阻塞本阶段；执行它会改动 8 个 `.py`，超出本轮「只改文档」的边界。

### 12.3 ROUND 2 实际执行的命令

```bash
git rev-parse HEAD                                                     # → c52efed...
git status --porcelain=v1 --untracked-files=all                         # → 2 条未跟踪
git rev-list --count 6c16eeb..HEAD                                      # → 11   ← 必修 2 的实测依据
git rev-list --oneline 6c16eeb..HEAD                                     # → 11 行
git rev-list --left-right --count origin/main...HEAD                    # → 0	3
git rev-parse origin/main                                                # → d6d9e98...
# 编辑 docs/planning/WearMind-Project-Roadmap.md（§3 三处 + §3 末尾一处）
git status --porcelain=v1 --untracked-files=all                         # → 1 M + 2 ??
git diff --check                                                        # → 无输出（无空白错误）
git diff -- docs/planning/WearMind-Project-Roadmap.md                   # → +5 / −5，人工核对
git add -- docs/planning/WearMind-Project-Roadmap.md                    # 显式路径
git diff --cached --name-only                                           # → 仅该文件
git diff --name-only                                                    # → 空（无遗漏的未暂存改动）
git commit -m "docs: fix baseline arithmetic and snapshot wording"       # → 06726f8
git show --stat --format="%H%n%s" HEAD                                  # → 1 file changed, 5 insertions(+), 5 deletions(-)
./.venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=short   # → 104 passed in 11.77s, exit=0
./.venv/Scripts/python.exe -m ruff check apps/api                       # → All checks passed!, exit=0
./.venv/Scripts/python.exe -m ruff format --check apps/api              # → 8 files would be reformatted, exit=1
```

**本轮没有执行**：`git push`、`git fetch`、`git pull`、`git reset`、`git rebase`、`git merge`、`git checkout`、`git cherry-pick`、`git commit --amend`、`git clean`、`git add -A`、`git add .`、`ruff format`（改写）、`pip install`/`uv add`、任何 Alembic 命令、任何 `.env` 读写。

### 12.4 哪些断言属「过程性、事后不可复现」

独立审核 **L-1** 要求标注。以下断言**没有留痕证据**，只能靠当轮自述，任何后续审计都无法独立复核：

| 断言 | 为何不可复现 |
|---|---|
| 「`git add` 只暂存了这一个文件」 | 暂存区是瞬时状态；事后只能以 `git show --name-only <sha>` 的**结果层**证据代替，过程不可回溯 |
| 「`git add` 之前完整看过 diff」 | 时序性动作，无日志；仓库状态无法反证我是否真的看过 |
| 「`git diff --check` 当时无空白错误」 | 只对运行时刻的工作区有效；现在复跑反映的是当前文件内容 |
| pytest / ruff 的输出 | 绑定当时工作区与服务状态；pytest **连接真实开发库**，若有并发写入则分布可能不同 |
| 时间戳（16:37 / 16:52 等） | 取自本机时钟，无外部时间源校验；仅作相对顺序参考 |
| 「未读取 `.env` 真实值」 | 否定性断言，无痕迹可证明 |

可复现的（结果层）证据：提交 SHA、`git show` 的 tree/diff、`git rev-list` 的计数、`git status` 的未跟踪列表。

### 12.5 ROUND 2 的修正内容（H-1 / H-2）

单个文档提交 **`06726f8bc4182742a97233f12b775e3d8001bf50`**（`docs: fix baseline arithmetic and snapshot wording`），1 file changed, +5 / −5，只含 `docs/planning/WearMind-Project-Roadmap.md`。

| 缺陷 | 改法 |
|---|---|
| **H-1** §3 把未来态写进快照 | line 109 改为只记录**书写时刻实测**的 `ahead=3 / behind=0`，并补「ahead/behind 一律以 `git rev-list --left-right --count origin/main...HEAD` 实测为准，**本节不预测后续提交数量**」 |
| **H-2** 提交计数写错 8（实为 11） | line 116 改为「已有若干提交，**数量以 `git rev-list --count 6c16eeb..HEAD` 实测为准**」，实测值 11 仅作参考并显式声明「写入本行的这次提交会使它再 +1」 |

**一处超出字面要求的连带修改（说明理由）**：H-1 只要求改 ahead 那一行，但它上面两行仍写着 `HEAD = 57850c9`。若只改 ahead=3 而不动 HEAD，本节会得到「HEAD 是 57850c9，同时领先 3 个提交」这种**新增的自相矛盾**（`57850c9` 只领先 1 个）。故一并把 §3 标题行、快照声明行、`当前 HEAD` 行更新到书写时刻的实测值（`c52efed`、3 个未推送提交），并加一句「不包含『写入本节这一行』的这次提交本身」以切断递归过期。

**本节刻意不做的事**：没有把 §3 改成「不写具体 SHA、只写见 `git log`」—— 那会牺牲快照的可读性，且审核意见明确要求保留实测值。
