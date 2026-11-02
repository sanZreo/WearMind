# Phase 3 / T1 收尾：邮箱工具函数与只读验收

- 日期：2026-10-26
- 范围：补齐 T1 的 `normalize_email()` / `validate_email_shape()`，全量回归
- 设计依据：`docs/design/phase3-auth-design.md` §6.4（唯一权威）、§15 的 T1 行、§10.2
- 前置报告：`docs/reports/2026-10-25-phase3-t1-security.md` §9.3（本轮补的正是它列出的缺口）
- 本报告状态：**未跟踪，不纳入任何提交**（本轮不允许 `git add`）

---

## 1. 本轮实际修改的文件

| 文件 | 性质 | 变更量 | 目的 |
|---|---|---|---|
| `apps/api/app/core/security.py` | 已跟踪，**未暂存** | +120 / −3（162 → 275 行） | 追加邮箱工具段；模块 docstring 从"密码哈希与密码策略"扩为含邮箱 |
| `apps/api/tests/test_email.py` | **新建，未跟踪** | 229 行 | 邮箱工具的独立单测，53 项 |

没有第三个文件。`errors.py` / `config.py` / `deps.py` / `identity.py` / 迁移 / `pyproject.toml` / `uv.lock` **零改动**（第 4 节有逐项验证）。

`git diff --stat`：

```
 apps/api/app/core/security.py | 123 ++++++++++++++++++++++++++++++++++++++++--
 1 file changed, 120 insertions(+), 3 deletions(-)
```

那 3 行删除全在**模块 docstring 头部**（"密码哈希与密码策略（T1）" → "密码哈希、密码策略与邮箱工具（T1）" 及其后两段），没有任何既有代码被改写。

---

## 2. 两个函数的语义与设计依据

### 2.1 `normalize_email(raw: str) -> str`

```python
return raw.strip().lower()
```

- **依据**：§6.4 第 2 行原文写死 `normalize_email(raw) = raw.strip().lower()`，并标注"**唯一入口**"。
- **职责边界**：只规范化，**不校验、不拒绝、不修正内部内容**。`" a b@x.com "` → `"a b@x.com"`（内部空格保留，交给格式校验去拒绝）。若在这里顺手"修理"内部内容，会把两个不同输入折叠成同一个账号。
- **为什么必须独立成函数**：§6.4 与 §18.3 第 2 条都点到同一件事——分散实现必然出现 `A@x.com` 与 `a@x.com` 两行，而 `UNIQUE (provider, subject)` 拦不住它们（两条 subject 本来就不同）。
- **已知边界（照抄文档）**：`lower()` 只处理 ASCII 大小写。国际邮箱 Phase 3 不支持（§6.4 末尾），由 `validate_email_shape` 拒绝。

### 2.2 `validate_email_shape(email: str) -> None`

不抛异常即合规；不合规抛 `EmailFormatError`。

**前置条件：入参必须是 `normalize_email()` 的输出。** 这是本轮唯一一个"文档没有明说、我做了决定"的接口选择，理由与代价写在 §5 的 G0。

规则逐条对应 §6.4 第 3 行：

| 检查 | 原因码 | 文档出处 |
|---|---|---|
| 空串 | `blank` | §6.4 第 3 行"本地部分 1–64"的必然前提 |
| 入参未规范化 | `not_normalized` | 本轮接口决定（§5 G0） |
| 总长 > 254 | `too_long` | §6.4 第 3 行"总长 ≤254" |
| 无 `@` | `missing_at` | "单个 `@`" |
| 多个 `@` | `multiple_at` | "单个 `@`" |
| 本地部分为空 | `empty_local` | "本地部分 1–64" |
| 本地部分 > 64 | `local_too_long` | "本地部分 1–64" |
| 本地部分以点开头/结尾 | `local_edge_dot` | "不以点开头/结尾" |
| 本地部分连续点 | `local_double_dot` | "无连续点" |
| 本地部分字符集 | `local_char` | **§5 G1（文档未规定）** |
| 域名为空（`a@`） | `empty_domain` | "域名含 `.`"的必然前提 |
| 域名含 `[a-z0-9.-]` 以外字符 | `domain_char` | "仅 `[a-z0-9.-]`" |
| 域名不含 `.` | `domain_no_dot` | "域名含 `.`" |
| 域名以点开头/结尾 | `domain_edge_dot` | "无前后点" |
| 域名有连续点（空标签） | `domain_empty_label` | **§5 G3（文档未规定）** |
| 单标签 > 63 | `domain_label_too_long` | **§5 G4（文档未规定）** |
| 标签以 `-` 开头/结尾 | `domain_label_edge_hyphen` | **§5 G2（文档未规定）** |

**故意不做的事**（与 §6.4 第 4 行保持一致）：不查库、不判断邮箱是否已注册。唯一性只由 `uq_auth_identities_provider_subject` 裁决；在纯函数里 `SELECT ... WHERE subject=?` 是 TOCTOU 漏洞。

**错误形态**：`EmailFormatError(AppError)`，`status_code=422` / `code="validation_error"` / `message="邮箱格式不正确"`，`details = {"reason": ..., 静态边界常量}`。与既有 `PasswordPolicyError` 完全同形，也符合 §10 错误表最后一行。

**不回显**：`details` 只放原因码与静态常量（`max_length=254` 这类），**永不包含用户输入的邮箱**（§10.2）。有一条专门的用例守着（下面 3.3）。

---

## 3. 新增测试清单

文件：`apps/api/tests/test_email.py`（229 行，53 项）。

### 3.1 组成

| 测试函数 | 项数 | 覆盖 |
|---|---|---|
| `test_normalize_strips_and_lowercases` | 1 | `strip()` + `lower()` |
| `test_normalize_is_idempotent` | 1 | 二次规范化不变 |
| `test_normalize_does_not_repair_inner_content` | 1 | 内部空格 / `a@x .com` 不被"修理" |
| `test_normalize_of_blank_is_empty_string_not_an_exception` | 1 | `""` 与 `"   "` 都返回 `""`，不抛异常 |
| `test_accepted_shapes` | 12 | 合法形态，含 `+` 别名、`'`、`_`、`-`、纯数字、64/63/254 三个边界值 |
| `test_rejected_shapes` | 29 | 全部 17 个原因码，逐个钉死 |
| `test_local_length_boundary_is_exactly_64` | 1 | 64 过 / 65 拒 |
| `test_total_length_boundary_is_exactly_254` | 1 | 先断言 `len()==254/255`，再验 254 过 / 255 拒 |
| `test_domain_label_length_boundary_is_exactly_63` | 1 | 63 过 / 64 拒 |
| `test_empty_domain_and_no_dot_are_distinguished` | 1 | `a@` 与 `a@example` 报不同原因码 |
| `test_error_never_echoes_the_email` | 3 | `str` / `repr` / `args` / `message` / `details`(JSON) 五处都不含邮箱片段 |
| `test_email_format_error_maps_to_422_without_echo` | 1 | 端到端：真跑 FastAPI，断言 422 + `validation_error` + 响应全文不含邮箱 |

### 3.2 边界取值是真实顶格，不是"差不多"

- 总长 254 = 本地 64 + `@` + 域名 189（`63 + 1 + 63 + 1 + 61`）；
- 总长 255 = 只把最后一个标签由 61 加宽到 62，其它一个字符不动。

这样能保证"254 过、255 拒"的失败只可能来自总长判断，不会因为别的规则先炸而变成假绿。

### 3.3 先红后绿——两次红都有原始输出

**第一次红（实现前的真实形态）**：把 `security.py` 截回只有密码部分的形态再跑：

```
exit: 2
!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!
E   ImportError: cannot import name 'MAX_EMAIL_LENGTH' from 'app.core.security'
```

**承认**：这只是收集期错误，只能证明"函数不存在"，**不能证明任何一条断言有效**——和 T1 密码那轮一样，这种红是弱证据。所以补了变异实验。

**变异实验（强证据）**：20 次，每次只破坏一处实现，跑对应用例：

| # | 变异 | 结果 |
|---|---|---|
| M1 | `normalize` 不再 `strip/lower` | KILLED |
| M2 | 删掉 `not_normalized` 契约检查 | KILLED |
| M3 | 删掉 `blank` 检查 | KILLED |
| M4 | 总长上限放宽到 255 | KILLED |
| M5 | 删掉 `missing_at` | KILLED |
| M6 | 删掉 `multiple_at` | KILLED |
| M7 | 删掉 `empty_local` | KILLED |
| M8 | 本地部分上限放宽到 65 | KILLED |
| M9 | 删掉 `local_edge_dot` | KILLED |
| M10 | 删掉 `local_double_dot` | KILLED |
| M11 | 删掉 `local_char` 字符集 | KILLED |
| M12 | 删掉 `empty_domain` | KILLED |
| M13 | 删掉 `domain_char` 字符集 | KILLED |
| M14 | 删掉 `domain_no_dot` | KILLED |
| M15 | 删掉 `domain_edge_dot` | KILLED |
| M16 | 删掉 `domain_empty_label` | KILLED |
| M17 | 标签上限放宽到 64 | KILLED |
| M18 | 删掉标签前后连字符检查 | KILLED |
| M19 | `local_char` 的 `details` 里带上 `local`（回显） | KILLED |
| M20 | `EmailFormatError.status_code` 改成 400 | KILLED |

**20/20 KILLED，survivors: none。** 还原后 md5 逐字节一致：`29b9482d2231cc00507477ffc8df2ca2`。

> 说明：M19 之后我又跑了 `ruff format`（合并了两处被拆开的行），所以当前文件 md5 是 `3df0bae7ff5ec9c7f9d2b987a9d57695`。**"恢复后一致"这个事实只存在于变异实验的那一刻**，事后不可复现，属于过程性证据。

---

## 4. 检查项与真实结果

全部在本轮实际执行，退出码照抄。

### 4.1 测试

| 命令 | 结果 |
|---|---|
| `./.venv/Scripts/python.exe -m pytest apps/api/tests/test_email.py -p no:cacheprovider --tb=short` | **53 passed in 3.30s**，exit 0 |
| `./.venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=short`（格式化前） | **180 passed in 9.44s**，exit 0 |
| 同上（`ruff format` 之后复跑） | **180 passed in 8.03s**，exit 0 |

`180 = 127（本轮前基线）+ 53（新增）`。既有 127 项**一项没坏**，其中包含 14 项 Argon2id 密码测试（4.6 单列）。

### 4.2 静态检查

| 命令 | 结果 |
|---|---|
| `ruff check apps/api` | `All checks passed!`，exit 0 |

### 4.3 格式检查

| 命令 | 结果 |
|---|---|
| `ruff format --check apps/api/app/core/security.py apps/api/tests/test_email.py`（初次） | exit 1，`1 file would be reformatted, 1 file already formatted` |
| 同上（`ruff format` 只作用于这两个文件后） | `2 files already formatted`，exit 0 |

初次那处是**我自己的代码风格问题**：`_LOCAL_ALLOWED` 与 `domain_label_too_long` 两处被我一厢情愿地拆成多行，而合并后分别是 97 与 96 字符，都在 `line-length = 100` 之内，ruff 要求合并。

**只对这两个文件执行了 `ruff format`**，没有批量格式化（约束四）。另有一个诚实的记录：格式化后 `apps/api/app/core/security.py` 的既有部分**一个字节都没变**，diff 里除了 docstring 头 3 行外全部是新增。

### 4.4 全仓格式欠账（不是本轮引入，仅记录）

`ruff format --check apps/api` → `7 files would be reformatted, 39 files already formatted`，exit 1。逐文件确认，7 个都是历史欠账，**没有一个属于本轮**：

```
apps/api/app/core/config.py
apps/api/app/core/middleware.py
apps/api/app/db/session.py
apps/api/app/main.py
apps/api/app/repositories/item_repository.py
apps/api/migrations/versions/6efff137cb6c_create_users_and_items_tables.py
apps/api/tests/test_items_api.py
```

（这两个文件在上一轮结束时的欠账数是 7，本轮没有增加。）

### 4.5 依赖与锁文件

| 命令 | 结果 |
|---|---|
| `uv lock --check` | `Resolved 46 packages in 1ms`，exit 0 |

没有执行 `uv add` / `uv remove` / `uv sync` / 任何重新解析。`pyproject.toml` 与 `uv.lock` 的 `git status` 均为空。

### 4.6 既有 Argon2id 测试

`apps/api/tests/test_security.py` 的 14 项在本轮 180 passed 中全部包含且通过。为免"总数通过=个别被跳过"的疑虑，本轮没有加任何 skip/xfail 标记，也没有动 `security.py` 的密码段（diff 里密码部分只有 docstring 头 3 行）。

### 4.7 迁移与数据库 schema

| 检查 | 结果 |
|---|---|
| `git status --porcelain -- apps/api/migrations` | 空（无变更） |
| 迁移文件清单 | 只有 `6efff137cb6c_create_users_and_items_tables.py`；`revision: str = '6efff137cb6c'`，`down_revision = None` |
| 只读查询 `information_schema.tables` | `public.alembic_version` / `public.items` / `public.users` —— 与本轮前完全一致 |
| 只读查询 `alembic_version.version_num` | `6efff137cb6c` |

没有 `sessions` 表（属 T2，本轮未建）。上述查询只读，未写库、未建表、未改 `.env`。

### 4.8 秘密与机器路径扫描

对本轮两个文件扫 `C:\Users` / `/c/Users` / `DESKTOP-` / `DATABASE_URL` / `postgresql+` / `password =` / `secret` / `token =`：

- 唯一命中是 `apps/api/tests/test_email.py:39` 的 `_MARKER = "zzmailsecretzz"`，那是"不回显"用例里的**人造标记串**，不含任何真实凭据。
- `security.py` 里 `password` 一词只出现在**已有的**密码策略代码与 docstring 中，无值。
- 两个文件都不含个人目录路径与计算机名。

### 4.9 `git diff --check`

```
(no whitespace errors)
```

附带一条既有警告（不是本轮引入）：`warning: in the working copy of 'apps/api/app/core/security.py', LF will be replaced by CRLF the next time Git touches it`。仓库现状是工作区 LF、检出时转 CRLF，全仓一致，本轮不处理。

---

## 5. 设计文档的缺口（**必须由你确认，我不认为我有权默默决定**）

§6.4 第 3 行是 T1 唯一的规则来源。下面每一条都是"文档没说、但函数必须有返回值"的地方。我做了选择，但没有一项是显然正确的，请逐条裁决。

### G0 —— `validate_email_shape` 是否接受未规范化的入参？（接口决定，非文档缺口）

- **我的选择**：不接受。入参若 `normalize_email(email) != email`（含大写、首尾空白），直接抛 `not_normalized`。
- **理由**：如果它自己 `strip().lower()`，调用方很容易写成 `validate_email_shape(raw)` 然后**把 `raw` 写进 `subject`**——那正是 §6.4 反复警告的双账号事故，而且不会有任何报错。
- **代价**：T5/T6 必须写成两行（先 `normalize_email` 再 `validate_email_shape`）。若你更希望它"自己吞掉脏输入"，我可以改成内部规范化并返回规范化结果，但那会把"谁负责规范化"这条纪律模糊掉。

### G1 —— 本地部分允许哪些字符？（**影响账户身份**）

文档只规定了**域名**的字符集（`[a-z0-9.-]`），对本地部分**一个字都没说**。§6.4 末尾"只接受 ASCII 域名与常规字符集"是唯一线索，"常规"未定义。

- **我的选择**：RFC 5322 的 atext 集合 —— `a-z0-9` + `!#$%&'*+-/=?^_`{|}~` + `.`。空格、引号、控制字符、非 ASCII 一律拒绝。
- **后果**：`o'brien@x.com`（合法）被接受；`用户@x.com`（合法但不常见）被拒绝。
- **另一种可能**：只允许 `a-z0-9._%+-`（更窄，会拒掉 `'`）。这纯粹是产品口径，我按"少拒合法地址"选了宽的一侧。

### G2 —— 域名标签不能以 `-` 开头/结尾？

文档写了"无前后点"，但 `alice@-.com`、`alice@example-.com` 按字面是**能通过**的。

- **我的选择**：拒绝（DNS 的 LDH 规则，`-` 不能出现在标签首尾）。

### G3 —— 域名不能有连续点？

"无前后点"只挡住首尾，`alice@exa..mple.com` 的字面检查是过的。

- **我的选择**：拒绝（原因码与 G2 分开：`domain_empty_label`）。

### G4 —— 单个域名标签有长度上限吗？

文档只给了总长 254。

- **我的选择**：单标签 ≤ 63（DNS 硬上限）。这条会改变"哪些邮箱能注册"，例如 64 字符的标签会被拒。

### G5 —— 最短形态？

文档由 Pydantic 做 ≤254 的粗筛，没定下界。

- **我的选择**：空串 → `blank`；其余交给规则自然收敛，**没有**额外规定"至少 6 字符"之类的下限。因此 `a@b.c` 是合法的。这与文档"不追求 RFC 5322 全集"一致。

### G6 —— TLD 必须 ≥2 字符、必须含字母？（**明知保留的宽松点**）

- **我的选择**：**不加**。所以 `a@x.c`、`a@1.2` 会被接受。
- **为什么不加**：文档没有任何依据；加了等于我替产品决定"什么样的域名算真实域名"。但这是一个真实存在的宽松口子——如果你想收紧，现在改只要两行。

### G7 —— 254 的检查放在 schema 还是纯函数里？

§6.4 第 1 行把粗筛放在 Pydantic schema，第 3 行又把"总长 ≤254"写进格式校验。

- **我的处理**：两处都保留。纯函数必须自身完整（否则任何不经 schema 的调用都绕过了上限），schema 那层属于"尽早拒绝，别让超长串进到后续步骤"。这不是矛盾，是纵深。

---

## 6. 本轮前后的仓库状态

### 6.1 之前（本轮第一条命令的实测）

| 项 | 值 |
|---|---|
| 分支 | `main` |
| `HEAD` | `f03c4dada9e26332a2bce375394b2418bcea86d2`（`docs: correct memory headroom in T1 measurements`） |
| 暂存区 | 空 |
| 已跟踪文件改动 | 无 |
| 未跟踪 | 5 份既有报告：`2026-10-25-phase3-doc-closeout.md` / `...-pre-push-audit.md` / `...-s1-renewal-and-decisions.md` / `...-t1-prereq-fixes.md` / `...-t1-security.md` |
| ahead / behind | **13 / 0** |

### 6.2 之后（本轮结束时）

| 项 | 值 |
|---|---|
| `HEAD` | **未变**，仍是 `f03c4dada9e26332a2bce375394b2418bcea86d2`（本轮无提交） |
| 暂存区 | **空**（`git diff --cached --name-only` 无输出） |
| 已跟踪文件改动 | ` M apps/api/app/core/security.py` |
| 未跟踪 | 上述 5 份 + **新增** `apps/api/tests/test_email.py` + **本报告** |
| ahead / behind | **13 / 0**（未变） |

5 份既有报告**未被删除、未被移动、未被覆盖**（仍是 `??` 状态，mtime 未动）。

### 6.3 本轮明确未执行的 Git 写操作

`git add` / `commit` / `push` / `fetch` / `pull` / `reset` / `rebase` / `amend` / `merge` / `checkout` / `clean` —— **一条都没执行**。本轮执行过的 git 命令全部是只读：`rev-parse` / `status` / `log` / `rev-list --left-right --count` / `diff` / `diff --cached --name-only` / `diff --check` / `ls-remote`。

---

## 7. 远程 `main` 实测与本地关系

```
$ git ls-remote --heads origin main
d6d9e98185c3b6ba1d3bb1b2f1c1f4e7b9a2e54f    refs/heads/main
```

- 远程实际 `main` = `d6d9e98`，与本地跟踪引用 `origin/main`（`d6d9e98185c3b6ba1d3bb1b2f1c1f4e7b9a2e54f`）**完全一致**，跟踪引用没有过期。
- 本地 `HEAD` = `f03c4da`，**ahead 13 / behind 0**：本地是远程的严格快进后代，无分叉、无需合并。
- **关于任务书里"此前记录远程基线为 `94cc3c8`"**：那是 2026-10-25 首次推送**之前**的记录。首次推送把 `94cc3c8..d6d9e98` 共 7 个提交快进推上去了，`94cc3c8` 现在是 `d6d9e98` 的祖先。所以 `94cc3c8` 与 `d6d9e98` 不是"不同状态"，而是"同一个线性历史的不同时点"。差异已记录，**未做任何同步或历史修改**。

---

## 8. `uv.lock` 的镜像来源遗留问题

- `uv.lock` 里所有 wheel URL 指向 `https://pypi.tuna.tsinghua.edu.cn/simple`，是历史遗留（首次生成锁文件时环境里配了镜像）。
- 这与根 `pyproject.toml` 里"不把镜像固化进项目配置"的约定**不一致**。
- **本轮按要求不处理**：没有改 `uv.lock`、没有改任何镜像配置、没有重新解析。`uv lock --check` 在当前状态下 exit 0，说明锁文件与 `pyproject.toml` 自洽。
- 遗留的后果：任何人 clone 后 `uv sync` 都会从 tuna 拉包。换源需要重新生成锁文件（会产生整份 `uv.lock` 的 diff），那是独立的一次改动，需要你单独授权。

---

## 9. 尚未解决的问题与进入 T2 前的阻塞项

### 9.1 阻塞项（必须先有决定）

| # | 问题 | 性质 | 影响 |
|---|---|---|---|
| B1 | §5 的 **G1 / G2 / G3 / G4 / G6** 五条规则缺口 | **产品规则，需你裁决** | 每一条都直接决定"某个邮箱能不能注册"。现在这 5 条是我按最保守的工程惯例定的，不是你定的 |
| B2 | §5 的 **G0**（`validate_email_shape` 是否接受原始输入） | 接口契约 | 决定 T5/T6 的调用写法。若你要改，现在改一行；T5 落地后再改要动两个服务 |
| B3 | `AUTH_HASH_CONCURRENCY` 仍未落地 | T1 残留 | 见 9.2 |

### 9.2 T1 的两个真实残留（都不是本轮引入的）

**R1 —— `AUTH_HASH_CONCURRENCY` 只有"决定值"，没有"配置项"。**

`grep -rn AUTH_HASH_CONCURRENCY` 只在设计文档里命中（§8.1 限流表、§8.2 实测、§15 T1 行、§17 配置项表），`config.py` 与 `security.py` 里**都没有**这个字段，也没有信号量实现。

- 数值已经实测决定（**4**，256 MiB ≈ 最紧可用内存的 22%，不得上调）。
- 但 §15 的 T1 行写的是"据此定参并**定** `AUTH_HASH_CONCURRENCY`"，§17 又把它列进"新增 3 个有默认值的配置项"。
- **本轮没有实现**，因为本轮范围被限定为两个邮箱函数，加配置字段属于扩大范围。
- 建议：在 T5（登录路由）真正用信号量时一起落地，那时"默认 4"才有执行点。若你认为 T1 必须自洽，我下一轮补 `Settings.auth_hash_concurrency: int = 4` 加一条边界测试。

**R2 —— 设计文档 §15 的 T1 行与实现的分工要写明。**

T1 行现在把 `normalize_email()` / `validate_email_shape()` 与密码函数并列，但没说它们落在哪个文件（§6.4 第 2/3 行给的是"`app/core/security.py` **或** `app/services/email.py`"）。本轮落在 `security.py`，与 T1 行的列举方式一致。**这是我的选择，若要改成独立模块 `app/services/email.py`，现在搬成本最低。**

### 9.3 非阻塞、但值得记一笔

- 全仓 `ruff format` 欠账 7 个文件（4.4 列了清单），属历史遗留，未处理。
- 工作区 LF / 检出 CRLF 的仓库配置（4.9 的 warning），全仓一致，未处理。
- `EmailFormatError` 与 `PasswordPolicyError` 共用 `code="validation_error"`，前端只能靠 `details.reason` 区分。这是 §10 错误表的既定设计（两者都是表单校验），不是缺陷；但如果 T5 想给两字段不同文案，需要在路由层把 `reason` 映射成 `loc`。

---

## 10. 结论

### T1 是否完整

**功能上完整，口径上留 5 个待你拍板的规则缺口。**

- §15 T1 行列举的密码四项（`hash_password` / `verify_password` / `needs_rehash` / `dummy_verify`）在 `70d59d3` 已落地并带 14 项测试；
- T1 行列举的邮箱两项（`normalize_email` / `validate_email_shape`）在本轮落地，带 53 项测试；
- 实测定参（72.2 ms / +64.1 MiB）与并发上限（4）已完成并写入 §8.2；
- 但 `AUTH_HASH_CONCURRENCY` 这个**配置项**不存在（R1），且 5 条格式规则缺口（B1）没有你的签字。

### 是否允许进入 T2

**技术上可以，建议先花两分钟裁决 B1。**

T2 是建 `auth_identities` / `sessions` 两张表。`auth_identities.subject` 的写入路径依赖 `normalize_email`，但**不依赖格式校验的具体口径**——表结构不会因为 G1~G6 变。所以 B1 不阻塞 T2 动工；但 B1 拖到 T5（注册路由）还没定，就会出现"表建好了、注册接口不敢写"的状态。

### 仍需人工决定的事项（共 7 项）

1. **G1** 本地部分字符集：`atext` 全集（现状）还是更窄的 `a-z0-9._%+-`？
2. **G2** 域名标签首尾 `-`：拒绝（现状）还是放行？
3. **G3** 域名连续点：拒绝（现状）还是放行？
4. **G4** 单标签 ≤63：保留（现状）还是删掉？
5. **G6** TLD 至少 2 字符 / 至少含一个字母：加还是不加（现状=不加）？
6. **G0** `validate_email_shape` 是否接受未规范化入参：不接受（现状，抛 `not_normalized`）还是内部规范化？
7. **R1** `AUTH_HASH_CONCURRENCY`：本轮补 `Settings` 字段，还是留到 T5 与信号量一起落地？

**本轮到此停止。未推送、未提交、未进入 T2。**
