# Phase 3 推送前 Git 审计报告

- 日期：2026-10-25
- 审计类型：**只读**预推送审计（未 push / commit / reset / rebase / cherry-pick / clean / add）
- 审计对象：`E:/WearMind`，分支 `main`，远程 `origin`
- 结论：**PASS WITH WARNINGS**（无阻断项，但有 1 项需在推送前决策、1 项历史遗留风险需知情接受）

---

## 1. 审计结论

| 维度 | 结果 | 说明 |
|---|---|---|
| 待推送提交是否含秘密 | ✅ 通过 | 6 个文件全部为 Markdown + `.gitignore`，模式扫描 0 命中 |
| 是否含机器特定信息 | ✅ 通过 | 待推送内容中真实用户名 / 计算机名 **0 次**；9 处 `C:\Users\` 全部为 `<YOUR_USERNAME>` 占位符 |
| Phase 2.8 脱敏是否仍有效 | ✅ 有效 | `docs/runbooks/postgresql-17-install.md:27` 已是 `C:\Users\<YOUR_USERNAME>\...` |
| 设计文档是否混入实现 | ✅ 通过 | `docs/design/phase3-auth-design.md` @HEAD 为 520 行纯设计；全文 4 个代码围栏 = 2 个 ASCII 框图 + 1 段伪代码流程，无 Python/TS 实现 |
| 工作区 / 暂存区 | ⚠️ 有未提交改动 | 设计文档 v2 修订在工作区（未提交）；2 个未跟踪报告 |
| 历史异常 | ✅ 无 | 线性历史、0 个 merge、无 reset/rebase 痕迹、非浅克隆、无 tag |
| 远程可达 | ✅ 可用 | `git ls-remote` 成功；远端 `main` = `94cc3c8`，与本地 tracking ref 一致 |
| 推送方式 | ✅ 快进 | `origin/main` 是 `HEAD` 的祖先，**不需要 force push** |

**唯一需要决策的事**：**待推送的 4 个提交里，设计文档是 v1（已被本轮复审判定 CSRF 方案不成立），而 v2 修订还在工作区未提交。** 直接推送会让远程短暂只有 v1。见 §7-W1。

---

## 2. 实际 Git 状态

| 项 | 实测值 |
|---|---|
| 工作目录 | `E:/WearMind` |
| 当前分支 | `main` |
| HEAD 完整哈希 | `fa6d1d3de6aaad087d3f357722f08cc9ec47dd5d` |
| HEAD 提交信息 | `docs: add phase 3 authentication design and threat model` |
| 作者 / 时间 | `sanZreo`（邮箱为提交元数据，按脱敏口径记为 `2*********@qq.com`），2026-10-25 15:16:54 +0800 |
| `origin` | `https://github.com/sanZreo/WearMind.git`（fetch/push 同址） |
| `origin/main` 是否存在 | ✅ 存在，`94cc3c8`（本地 tracking ref 与远端实际一致） |
| `origin/main` 与 `HEAD` 关系 | `origin/main` **是** `HEAD` 的祖先（线性，可直接快进） |
| 领先 / 落后 | **领先 4，落后 0** |
| 工作区 | 1 个文件被修改：`docs/design/phase3-auth-design.md`（v1 → v2 复审修订，未提交） |
| 暂存区 | **空**（无 staged 变更） |
| 未跟踪文件 | 2 个（见 §5） |
| merge 提交数 | 0 |
| 浅克隆 | 否 |
| tag | 无 |

### 2.1 历史完整性

`reflog` 记录完整、连续，六条记录依次为 `e52e0ba` → `6c16eeb` → `94cc3c8` → `5d6bdd0` → `e90b8f6` → `91db427` → `fa6d1d3`，**没有任何 reset / rebase / amend 痕迹**。本地配置中无 `sslVerify=false`、无 `insteadOf` URL 重写、无自定义 proxy 覆盖；`credential.helper=manager`（GCM）。

> 说明：`94cc3c8` 已在远端，说明本机到 `origin` 的推送通道**此前验证过可用**，本次 `ls-remote` 亦成功。

---

## 3. 待推送提交清单（实际 4 个，与旧报告一致）

| # | 提交 | 类型 | 变更文件 | 行数 |
|---|---|---|---|---|
| 1 | `5d6bdd0` docs: add phase 2.6-2.8 verification reports (redacted) | 文档 | 3 个报告 | +760 |
| 2 | `e90b8f6` docs: add project roadmap and agent review guide | 文档 | 路线图 1 个 | +818 |
| 3 | `91db427` chore: ignore local ACL recovery artifacts | 配置 | `.gitignore` | +1 |
| 4 | `fa6d1d3` docs: add phase 3 authentication design and threat model | 文档 | 设计文档 1 个 | +520 |

合计：**6 个文件、+2099 行、0 行删除**；全部为文本，**无二进制**。

| 文件 | 状态 |
|---|---|
| `.gitignore` | 仅新增 `.dsh-acl-recovery/`（本地 ACL 备份目录），不改变任何既有忽略规则 |
| `docs/design/phase3-auth-design.md` | 520 行设计稿（v1） |
| `docs/planning/WearMind-Project-Roadmap.md` | 818 行路线图（由 `任务md文件/` 移入，逐字保留） |
| `docs/reports/2026-10-25-phase2.6-*.md` | 277 行 |
| `docs/reports/2026-10-25-phase2.7-*.md` | 300 行 |
| `docs/reports/2026-10-25-phase2.8-*.md` | 183 行 |

**没有任何 `apps/` / 依赖 / 迁移 / 配置文件进入这 4 个提交** —— 换言之，这批提交不含任何行为变更。

---

## 4. 提交内容与敏感信息检查结果

### 4.1 扫描方法与口径

对待推送的 6 个文件逐个取 `HEAD:<path>` 全文，按类别做正则匹配；**命中项只记录文件、行号、类别与掩码形态，不输出原值**。另用环境变量的**真实值**（`USERNAME` / `COMPUTERNAME`）做全树反向比对 —— 只看正则容易漏掉"看起来不像路径的用户名"。

### 4.2 结果

| 类别 | 命中 | 判定 |
|---|---|---|
| 私钥块（`BEGIN ... PRIVATE KEY`） | 0 | ✅ |
| AWS / GitHub / Slack 令牌 | 0 | ✅ |
| 带凭据的 DSN（`scheme://user:pass@`） | 0 | ✅ |
| `password=` / `secret=` / `token=` 等赋值 | 0 | ✅ |
| `.env` 形态的行（`KEY=VALUE`） | 2 处 | ✅ **误报**：均为报告中 `git log` 输出的 `HEAD <hash>` 行，值为短哈希 |
| `C:\Users\<本机账号>` 真实路径 | 0 | ✅ 9 处全部为 `<YOUR_USERNAME>` 占位符 |
| 其他盘符绝对路径 | 12 处 | 🟡 见 §4.3 |
| 计算机名（`DESKTOP-*` / `COMPUTERNAME`） | 0 | ✅ 全树比对为 0 |
| 邮箱地址 | 8 处 | 🟡 见 §4.4 |
| IPv4 | 8 处 | ✅ 均为 GitHub 公开服务地址（`20.205.*.166`），非内网/非本机 |
| 明显调试残留（TODO/FIXME/console.log/pdb） | 0 | ✅ |

### 4.3 关于 12 处盘符路径（不构成阻断）

集中在 3 份 Phase 2 报告中，均为**排障时需要照抄的安装路径**（如数据库安装目录、便携版 git 路径），不含用户名段。这些是"环境说明"，不是"本机指纹"：同一路径在任何一台按 runbook 部署的机器上都成立。判定：**可发布**。

### 4.4 关于 8 处邮箱（低风险，建议知情接受）

- 代码/设计文档内 1 处为占位符 `a@x.com`；
- 报告中 2 处出现 Git 提交作者邮箱 `***@qq.com`。

后者本质上**已经公开**（它就是 6 个提交元数据里的 `author email`，GitHub 上可见）。因此把它从文档正文里删掉并不会降低暴露面，判定：**不阻断**；若你希望文档里不出现，可在后续提交中统一替换为 `<AUTHOR_EMAIL>`。

### 4.5 Phase 2.8 脱敏是否仍然有效

✅ 有效。`docs/runbooks/postgresql-17-install.md:27` 当前内容为 `C:\Users\<YOUR_USERNAME>\AppData\Local\Microsoft\WindowsApps\winget.exe`。同文件在 `6c16eeb` 中曾是真实用户名（见 §4.6），自 `94cc3c8` 起已修正，`HEAD` 全树比对真实用户名为 **0**。

### 4.6 已推送历史中的既有风险（**非本次新增**）

| 项 | 内容 |
|---|---|
| 位置 | `docs/runbooks/postgresql-17-install.md`，出现于提交 `6c16eeb` |
| 内容类别 | 本机 Windows 账号名（1 处），嵌在绝对路径中 |
| 现状 | 自 `94cc3c8` 起已脱敏；**但它仍可从 `6c16eeb` 的历史版本中检出** |
| 影响 | 泄漏的是"本机用户名"，不是凭据。风险等级：**低** |
| 为何不在本轮修 | 需要改写历史（`filter-repo` / `rebase`），本轮明令禁止，且会破坏他人已克隆的仓库 |
| 建议 | **知情接受**，并在项目 README/路线图 §12 的"历史暴露"条目中留档：该账号名与 GitHub 账号名不同，且不与任何密码、令牌关联 |

> 这是"早期提交已存在、当前提交未新增"的风险，与 §4.2–4.4 的待推送风险分开记录，不应被混为一谈。

### 4.7 Phase 3 设计文档：是否只有设计、没有实现

| 检查项 | 结果 |
|---|---|
| 文件类型 | 纯 Markdown（520 行） |
| 代码围栏 | 4 个（2 个代码块）：一个信任边界 ASCII 图、一段登录/校验伪代码流程 |
| 是否可执行代码 | 无 Python / TS / SQL 文件；无 import、无函数定义 |
| 是否声明"未实现" | 文档第 4 行明确写"尚未编写任何认证代码，未新增依赖，未建表，未改接口" |
| 是否与仓库实际一致 | 一致：`git ls-tree` 中无 `auth` 路由、无 `AuthIdentity`/`Session` 模型、`alembic/versions/` 无新增 |

判定：**设计内容，无未批准的实现**。

---

## 5. 未跟踪文件处理建议

当前仅 2 个未跟踪文件（`git ls-files --others --exclude-standard`）：

| 文件 | 大小 | 内容性质 | 敏感信息扫描 | 建议 |
|---|---|---|---|---|
| `docs/planning/phase3-auth-design-review.md` | 19.9 KB / 299 行 | 本轮安全复审报告，与本轮 v2 修订成对 | 真实用户名 0、计算机名 0、私钥 0、DSN 0、邮箱 0；2 处 `ASSIGN_SECRET` 命中经核实为 HMAC 公式与 `<token>` 占位符 | **建议纳入版本控制**，且**与设计文档 v2 放在相邻提交**（单独一个提交亦可） |
| `docs/reports/2026-10-25-phase2.8-independent-audit.md` | 19.0 KB / 351 行 | Phase 2.8 的独立 Agent 审核报告，含 Blocker/High/Medium 问题清单 | 真实用户名 0、计算机名 0、私钥 0、DSN 0；5 处 `C:\Users\` 均为占位符；1 处作者邮箱（同 §4.4） | **可以纳入，但需你先定调**：它提出的 H-1/H-2（"验收报告与仓库现状不符""出现 3 个未授权提交"）与当前实际状态已不同（那 3 个提交现已明确为本轮批准的文档提交）。建议**归档而不追认其结论**，或先在文件头加一段"后续状态更新"再提交 |

**明确不建议做的事**：不要用 `git add -A` 或 `git add docs/` 一次收走。这两份文件性质不同 —— 一份是本轮的正式交付物，另一份是历史时点的第三方审核意见，混在一个提交里会让后续 review 无法分辨。

**关于"其他审计报告"**：`docs/reports/` 下已有 3 份（2.6/2.7/2.8）在待推送提交中，彼此口径一致（都以"实测 + 证据"为结构），可以一起发布。本报告（`2026-10-25-phase3-pre-push-audit.md`）创建后同样会进入未跟踪列表，处理方式建议与本轮 v2 修订同批提交。

---

## 6. 远程连接检查结果

| 检查 | 命令 | 结果 |
|---|---|---|
| GitHub HTTPS 可达 | `curl -I https://github.com`（12s 超时） | **HTTP 200**，耗时 0.74s |
| 出口路径 | 继承环境中的 `HTTPS_PROXY`（本机回环端口） | 未修改任何代理/DNS/防火墙配置；未安装任何软件 |
| 远端分支可读 | `git ls-remote --heads origin` | ✅ 返回 `94cc3c8... refs/heads/main` |
| 凭据可用性 | `git config --get-all credential.helper` | `manager`（GCM），**未读取、未输出任何凭据** |
| 远端与本地 tracking 是否一致 | 比对 `ls-remote` 与 `refs/remotes/origin/main` | 一致（都是 `94cc3c8`），说明本地"领先 4"的判断基于**实时远端**，不是过期的缓存 ref |

**失败类型记录**：本轮未出现连接失败。若下次出现，按以下三类归因（供后续排查）：① TLS/证书类（`SSL certificate problem`）→ 代理中间人；② 握手/传输类（`Recv failure`、`Could not connect`）→ IP 不可达；③ 认证类（`Authentication failed`、`403`）→ GCM 凭据失效。三者处置完全不同，不要混为一谈。

---

## 7. 推送前必须处理的问题

### W1（**需你决策**）：待推送的设计文档是 v1，v2 尚未提交

| 事实 | 推送后远程会看到什么 |
|---|---|
| `fa6d1d3` 里的 `phase3-auth-design.md` 是 **v1（520 行）** | 一份把 CSRF 设计成"可读 Cookie + double-submit"的方案 |
| 本轮复审已判定该方案在生产形态下不成立（跨源读不到 API 子域 Cookie） | 而修正版 v2（1099 行）**还在工作区，没有提交** |

**风险**：远程仓库会存在一段"只看到已知有缺陷的设计"的时间窗；若此时有人 clone 或引用，会按 v1 实施。

| 方案 | 做法 | 代价 |
|---|---|---|
| **A（推荐）** | 先提交 v2 设计文档 + 复审报告（2 个提交），再一次性推 6 个提交 | 需要你先授权这 2 次 commit |
| B | 直接推 4 个，再补 v2 | 远程短暂只有 v1；且这批提交的"设计文档"和"复审结论"分两次到达，历史读起来别扭 |
| C | 推 4 个，v2 一直留在工作区 | ❌ 不建议：工作区长期挂着 700+ 行未提交改动，后续任何 diff 都会被污染 |

### W2（**建议**）：`phase2.8-independent-audit.md` 的结论已过时

该报告的 H-2 指出"Phase 2.8 之后出现 3 个未经本阶段授权的提交"。事实上那 3 个提交（`e90b8f6` / `91db427` / `fa6d1d3`）是后续阶段批准的文档提交，**不是越权**。若原样提交，会给未来读者留下"仓库里有一段违规历史"的错误印象。建议提交前在文件头加一段状态更新（不改动原结论，只标注后续进展）。

### W3（**知情接受**）：历史中的本机用户名

见 §4.6。不阻断，但应在项目文档里留档，避免将来被当成"新发现的泄漏"再查一遍。

### 无明显问题的项（确认无需处理）

- 无需要 force push 的情形（快进即可）
- 无冲突、无未合并路径
- 无 staged 残留（不存在"误 add 了某个不该提交的文件"）
- 无二进制大文件
- 待推送提交不含任何代码，因此**不存在"测试失败"的可能**——`94cc3c8` 时点的 104 项测试结论对这批提交依然成立（本轮**未运行测试**，以免按约束写入数据库）
- `.gitignore` 对 `.env`、`var/secrets/`、`*.dump`、`*.sql.gz`、`.pgpass`、`id_rsa`、`credentials.json` 等逐一验证为**有效忽略**（`git check-ignore` 全部命中）
- 全历史从未提交过 `.env` / 备份 / 密钥 / 日志文件（`git log --diff-filter=A` 全量核对，0 命中）

---

## 8. 明确结论：是否建议单独推送现有 4 个提交

**建议：可以推送，但建议先补 2 个提交再一起推（方案 A），而不是"就推这 4 个"。**

理由按权重排序：

1. **这 4 个提交本身是干净的** —— 全文档、无秘密、无 PII、无代码、无二进制，脱敏有效，可以直接对外。这一点没有保留。
2. **但"单独推"会把已知有缺陷的设计（v1）作为唯一版本发布出去**，而修正版就在工作区。这是唯一实质性的发布质量缺陷，且修复成本极低（2 次提交）。
3. **复审报告与 v2 是一对**：报告的每一节都在引用 v2 的章节号。只推设计不推报告，或只推 v1 不推 v2，都会让远程文档自相矛盾。

**推荐执行顺序**（需你授权后才做）：

```
① 授权后：提交 docs/design/phase3-auth-design.md（v2）+ 复审报告
② 授权后：处理 W2（在 phase2.8 审计报告加状态说明）并提交
③ 等你确认后：git push origin main（快进 6~7 个提交，无需 force）
④ 推送后：git ls-remote 复核远端 SHA == 本地 HEAD
```

**若你坚持只推现有 4 个提交**：技术上安全（无秘密泄漏风险），可以执行，但请明确接受 W1 的时间窗，并计划在下一轮立刻补 v2。

---

## 附：本次审计未做的事（合规声明）

未执行：`git push` / `git commit` / `git reset` / `git rebase` / `git cherry-pick` / `git clean` / `git add` / `git checkout` / `git stash`；未修改任何应用代码、依赖、数据库、迁移、`.env` 或系统配置；未修改代理、DNS、防火墙；未安装软件；未删除任何文件；未运行测试（避免写入数据库）；未输出任何密钥、密码、令牌、Cookie 或数据库连接串。

本次唯一写入：本报告文件 `docs/reports/2026-10-25-phase3-pre-push-audit.md`（创建前已确认该路径不存在）。
