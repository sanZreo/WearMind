# ROUND 4 —— S1=A 落地、S4 文档确认、补齐剩余前置

- 日期：2026-10-25
- 起点 `HEAD`：`2657b90`（ahead=6）
- 终点 `HEAD`：`5b8b57c`（ahead=9，**未推送**）
- 测试：**113 passed**（原 107 + 新增 6）
- 范围：新增 1 个服务模块 + 1 个测试文件（6 用例）+ 设计文档 10 处修订；**未装 argon2、未建迁移、未改 `.env`**

---

## 1. 结论摘要

| 项 | 结果 |
|---|---|
| **S1 = A** 续期机制 | ✅ 已落地 `app/services/session_renewal.py`，6 个用例 + 3 次变异实验（每次都能红） |
| **S1 接线到 `resolve_user_context`** | ⚠️ **未接线**，原因见 §2（`sessions` 表不存在、Cookie 解析不存在、签名拿不到 `Request`） |
| **S4** `auth_mode` 两值 + `ctx.origin` | ✅ 文档已改（实际改了 **7 处**，比要求的 2 处多，见 §6） |
| **§9.5** 环境矩阵补 staging / 无 `test` | ✅ 新增 §13.1.1 |
| **§9.6** 规则 2 加"已解析出会话"限定 | ✅ 已改（并把"自锁"的说法纠正为更准确的描述，见 §7） |
| 测试基线 | ✅ 113 passed，104/107 一个没少、没有一个被 skip |
| `ruff check` | ✅ All checks passed! |
| `ruff format --check` | 7 files would be reformatted（与 ROUND 3 相同，新增文件都是格式化的） |
| push / amend / reset / rebase / `git add -A` | ❌ 全部没有 |

---

## 2. 必须先说清：S1 的机制落地了，但**没有挂到 `resolve_user_context` 上**

你的要求是「在 `resolve_user_context` 内：解析 Cookie 得到会话后，对 `last_seen_at` 执行条件 UPDATE」。**这一步现在做不了**，三个事实挡在前面（都是实测，不是推测）：

| # | 事实 | 证据 |
|---|---|---|
| 1 | **`sessions` 表不存在** | `information_schema.tables` 实测只有 `alembic_version` / `items` / `users`；`migrations/versions/` 只有一个 revision `6efff137cb6c`。`sessions` 属于 **T2**，而本轮禁止建迁移 |
| 2 | **Cookie 解析不存在** | `resolve_user_context(session: Session)` 签名里没有 `Request`，代码里也没有任何 `Cookie` / `request.cookies` 读取。那是 **T7** |
| 3 | 因此没有"解析 Cookie 得到会话"这一步可插 | 上一轮报告 §5 已把这条写成 T7 的强制产出 |

如果我硬写，只会得到一段**任何测试都走不到的代码**（没有表 → 一旦执行就 `UndefinedTable`；没有 Cookie → 分支永远不进入）。那种"看起来做完了"的假完成，比明确留空更危险 —— 审核方和后续 Agent 都会误判进度。

**所以本轮交付的是：可独立验证的机制 + 事务语义测试 + T3 的逐项验收清单 + T7 的接线要求。** 真正的接线点有三处，留给 T3/T7：

| 步骤 | 归属 | 说明 |
|---|---|---|
| `sessions` 表 + 迁移 | **T2** | 机制已经按最终表结构写 SQL（`id` / `last_seen_at`） |
| `session_service.resolve` 拿到 `session_id` | **T3** | 复用 `renew_last_seen`，不得另写一份 commit |
| `resolve_user_context` 拿到 `Request`、读 Cookie、调用续期、把结果交给响应层 | **T7** | §15.1 已列为强制项 |

> 这条与你的提示词 §1.1 冲突（提示词预设 T7 已完成）。按"以事实为准并指出冲突"，我按事实执行，并在 §15.1 把你的顺序纪律原样写进设计文档，避免 T7 时丢掉。

---

## 3. S1 的实现（`app/services/session_renewal.py`，77 行）

```python
IDLE_RENEWAL_MINUTES = 5

_RENEW_STATEMENT = text("""
    UPDATE sessions
       SET last_seen_at = now()
     WHERE id = :session_id
       AND last_seen_at < now() - (:threshold_minutes * interval '1 minute')
""")

def renew_last_seen(session: Session, session_id: int) -> bool:
    result = session.execute(_RENEW_STATEMENT, {...})
    if result.rowcount != 1:
        return False
    session.commit()
    return True
```

四个刻意的选择：

| 选择 | 理由 |
|---|---|
| 判据与写入都用 `now()`（**数据库时间**） | 多实例之间进程时钟有漂移，用应用时间会出现"这台续了、那台认为没续"，线上表现为随机掉线 |
| `rowcount != 1` 一律返回 `False` | `0`（未到阈值/不存在/已撤销）与 `>1`（主键重复，理论上不可能）都不该发 `Set-Cookie`，也不该报错 —— 对客户端三者无区别 |
| 只有 `rowcount == 1` 才 `commit()` | 这是 A 方案的全部要点；无条件提交会把解析阶段的第二个写入顺带提交（§5 变异 2 验证） |
| 不吞异常 | `commit()` 失败必须向上抛。吞掉后继续发 `Set-Cookie`，就是 §7.2 判定的"真空洞" |

**docstring 里写死了三件事**：顺序纪律（commit 成功才是允许发 Cookie 的前提）、禁止把 commit 放进 `finally` 的理由、A 方案的失效条件。

---

## 4. 六个用例与它们各自守什么

| # | 用例 | 守什么 | 对应你的要求 |
|---|---|---|---|
| 1 | `test_renews_and_commits_when_stale` | 命中后**真的提交了**（`conn.rollback()` 之后仍然有效） | 1.2「命中后 `last_seen_at` 前移」 |
| 2 | `test_set_cookie_is_emitted_only_when_renewal_hit` | 连续两次请求：第一次有 `Set-Cookie`，第二次**必须没有** | 1.2「未命中必须没有 `Set-Cookie`」 |
| 3 | `test_skips_within_threshold` | 5 分钟内重复调用不改 `last_seen_at` | 1.2「续期未命中」 |
| 4 | `test_unknown_session_is_not_an_error` | 会话不存在 → `False`，不抛 | §3 的"三者对客户端无区别" |
| 5 | `test_unrelated_pending_write_survives_only_if_we_commit` | **未命中绝不能提交**（用待提交的探针写入检测） | A 方案的失效条件守门 |
| 6 | `test_route_failure_keeps_renewal_but_discards_route_writes` | 路由抛异常时**续期在、路由写入没了** | 1.2「异常路径」（核心） |

第 6 个用例的时序是真实复刻的：依赖（解析阶段）续期并提交 → 路由写库 → 路由抛 `AppError` → 请求结束丢弃未提交内容。两条断言各钉一种错误：续期没提交 → `_is_fresh` 为 False；续期把路由写入一起提交 → `_probe_count` 为 1。

---

## 5. 变异实验：证明这 6 个用例**真的能红**（三次实测）

只跑绿不算证据。我把实现故意改坏三次，每次都确认对应的用例会失败，然后恢复（`md5sum` 校验回到 `7b6b992d…`）。

### 变异 1：删掉 `session.commit()`（= 原来的缺陷）

```
FAILED test_renews_and_commits_when_stale
FAILED test_route_failure_keeps_renewal_but_discards_route_writes
2 failed, 3 passed
E   AssertionError: 解析阶段的续期必须已经落库
```

### 变异 2：无条件 `commit()`

```
FAILED test_unrelated_pending_write_survives_only_if_we_commit
1 failed, 4 passed
assert 1 == 0        # 探针写入被顺带提交了
```

### 变异 3：永远 `return True`

```
FAILED test_set_cookie_is_emitted_only_when_renewal_hit
{'renewed': True} != {'renewed': False}     # 第二次请求又续了一次
```

三次变异分别被 2 / 1 / 1 个用例杀死，覆盖了"不提交""乱提交""假续期"三种失败模式。

---

## 6. S4：文档改了 7 处（要求 2 处 + 同一缺陷的 5 处）

| # | 位置 | 改动 |
|---|---|---|
| 1 | **T7 行** | 按你给的措辞：进程级 `auth_mode` 两值 + 请求级 `ctx.origin`（T7 起出现 `authenticated`）+ 审计日志 `identity_source`；并补"续期必须调用 `renew_last_seen`" |
| 2 | **§17 `config.py` 行** | 补「`auth_mode` 仍两值，**不得**为展示 `session` 而改造它」 |
| 3 | §13「输出层」行 | 原文写 `auth_mode`（`session`/`development_identity`/`unauthenticated`）—— **同样是三值错误**，改成进程级两值 + 请求级 `origin` |
| 4 | §13.2 矩阵列头 | `auth_mode` → 「请求级身份来源（`ctx.origin`）」，3 个 `session` 单元格改为 `authenticated` |
| 5 | §13.4 回归测试行 | 「三种 `auth_mode` 都能被读到」→ 明确只有两值，并写「不要断言 `session`」 |
| 6 | §15 T3 行 | 补：`renew` 必须复用 `session_renewal.renew_last_seen`，不得另写 commit |
| 7 | §18.4 新增 **D8 / D9** | D8 = 续期采用 A；D9 = `auth_mode` 不拆三值 |

**第 3–5 处是我主动扩的**：它们是同一个范畴错误的其它实例。只改 T7 与 §17，文档里仍会有三处写着"三种 `auth_mode`"，下一位读者照样会被误导 —— 那等于没修。

---

## 7. §9.5 / §9.6 的落地，以及一处我纠正了你的理由

### 7.1 §9.5 → 新增 §13.1.1

按你给的表格落地，并补了两句必要的事实：

- `AppEnv` 只有三个值（`config.py:19-22`），**没有 `test`**；设 `APP_ENV=test` 会在 `Settings` 构造期失败，进程起不来。
- §13.2 矩阵里的 **"T（pytest 测试环境）"不是第四个 `APP_ENV` 值** —— pytest 跑的是 `APP_ENV=development` + `DEV_USER_ENABLED=false`（`conftest._clean_env`），等价于环境 N。这条不写清，T10 写测试时很可能去设 `APP_ENV=test`，然后得到一个"连进程都没有"的失败。

### 7.2 §9.6 → 规则 2 已改，但"自锁"的理由不准确

你给的限定语「**已成功解析出有效会话时**，写请求才要求 `X-CSRF-Token`」——**已原样采纳**。

但你给的理由「否则用户无法重新登录（自锁）」**不成立**：登录接口 `/auth/login` 本身不需要 CSRF 令牌（§9.6 矩阵第 2 行），所以重新登录不会被 403 挡住。真实后果是**错误码误导**：

> Cookie 残留但会话已过期时，写请求若要求 CSRF，客户端拿到 **403 `csrf_token_missing`** 而不是 **401**；
> 前端按 403 去"重取令牌"，而 `/auth/csrf` 需要会话、同样 401 →
> 陷入"重取令牌 → 再写 → 又 403"的循环，**永远看不到"该重新登录"这个信号**。

我把这段写进了 §9.6。结论不变（限定语必须加），但理由改成真实的那一个 —— 理由写错，将来有人按错理由做取舍时就会改错地方。

---

## 8. 一个工程发现：`join_transaction_mode` 会让"commit"悄悄失效

第一版测试是红的，原因不是实现错，而是**测试的提交语义不对**：

- `Session(bind=connection)` 默认 `join_transaction_mode="conditional_savepoint"`；
- 一旦**连接上已有一个隐式事务**（测试里随便读一次就会产生），`session.commit()` 会**降级成 SAVEPOINT 释放**，紧接着的 `conn.rollback()` 就把"已提交"的续期一起撤了；
- 于是"续期提交了"与"路由写入没提交"在同一事务里**无法区分** —— 测试会给出假绿/假红。

实测四种取值：

| `join_transaction_mode` | 连接干净时 | 连接已有事务时 |
|---|---|---|
| `conditional_savepoint`（默认） | 真提交 | **降级为 SAVEPOINT**（rollback 后被撤） |
| `control_fully` | 真提交 | **真提交** |

所以测试夹具用 `control_fully`，与生产里 `sessionmaker` 产生的 Session 语义一致。这个坑如果不写下来，下一个人写续期测试会踩同一个。

---

## 9. 实际执行的命令

```bash
# 事实核对（只读）
ls apps/api/migrations/versions/                      # → 只有 6efff137cb6c
python -c "information_schema.tables ..."             # → alembic_version / items / users（无 sessions）
grep -n "auth_mode" apps/api/app/core/config.py       # → 两值 property
sed -n '112,130p' apps/api/app/core/config.py         # → _guard_development_identity
# 事务语义实验（三次 scratch，均只读 + 临时表）
python - <<< "临时表 + Session commit/rollback 组合实验"      # → 发现 control_fully 才是真提交
# 写实现 + 测试
pytest apps/api/tests/test_session_renewal.py        # → 首轮 2 failed（harness 语义错）→ 修夹具
pytest apps/api/tests/test_session_renewal.py        # → 5 passed
# 变异 1/2/3：改坏实现 → 跑 → 恢复（cp + md5sum 校验）
md5sum apps/api/app/services/session_renewal.py      # → 7b6b992d62282953e7a07b7aa1af0809（恢复后一致）
ruff check apps/api                                  # → F401 / ISC004（修掉）
ruff format --check <两文件>                          # → 已格式化
pytest apps/api -p no:cacheprovider --tb=short       # → 113 passed
# 提交
git add -- apps/api/app/services/session_renewal.py apps/api/tests/test_session_renewal.py   # → 61f0774
git add -- docs/design/phase3-auth-design.md                                                  # → 9f7d9f9
git add -- apps/api/tests/test_session_renewal.py                                             # → 5b8b57c
git rev-list --left-right --count origin/main...HEAD  # → 0	9
```

---

## 10. 测试与静态检查原始输出（提交后最终状态）

```
$ .venv/Scripts/python.exe -m pytest apps/api -p no:cacheprovider --tb=short
........................................................................ [ 63%]
.........................................                                [100%]
113 passed in 10.42s
exit=0
```

```
$ .venv/Scripts/python.exe -m ruff check apps/api
All checks passed!
exit=0
```

```
$ .venv/Scripts/python.exe -m ruff format --check apps/api
7 files would be reformatted, 36 files already formatted
exit=1
```

- **113 = 107 + 6**，无 skip、无用例被改。三个新增文件（`session_renewal.py` / `test_session_renewal.py`）都通过了 format 检查。
- 待格式化的 7 个文件与 ROUND 3 完全一致（`errors.py` 已在上轮修好，新增文件无需格式化）。

---

## 11. 提交（ahead 6 → 9，未推送）

| SHA | 标题 | 文件 | 行数 |
|---|---|---|---|
| `61f077419cfd60933553695e954d7bce9575c193` | `feat(api): add conditionally-committing session renewal` | `session_renewal.py`(77) + `test_session_renewal.py`(201) | +278 |
| `9f7d9f9e26322052d4a9a11d5940764eae991b60` | `docs: record session renewal choice and split auth_mode scope` | `phase3-auth-design.md` | +65 / −11 |
| `5b8b57c9275fe7235514eac0a84cb2ee22618d53` | `test(api): pin set-cookie emission to actual renewal hits` | `test_session_renewal.py` | +49 / −1 |

第三个提交单独存在的原因：`Set-Cookie` 用例是在前两个提交之后才想到的补强（它直接对应你 1.2 的第一条），而 `amend` 是红线，所以另起一个 `test:` 提交，没有把代码与文档混在一起。

---

## 12. 未执行的操作（逐项）

- ❌ push / fetch / pull / reset / rebase / merge / revert / cherry-pick / clean
- ❌ `commit --amend` / 任何历史重写 / force
- ❌ `git add -A` / `git add .`（三次都是显式路径）
- ❌ 安装 `argon2-cffi` 或任何依赖
- ❌ 创建**任何**迁移、改表结构、`alembic upgrade/downgrade`
- ❌ 改 `.env` / `.env.example` / `pyproject.toml` / `uv.lock` / `.gitignore`
- ❌ 修改 `deps.py` 的 `get_db_session`（`finally: session.close()` 语义一字未动）
- ❌ 修改 `identity.py` / `config.py` / `health.py` / `main.py` / `user_context.py`
- ❌ 读取或输出任何 `.env` 真实值、密码、令牌
- ❌ 把本报告纳入提交（保持未跟踪）
- ❌ 执行 `ruff format`（真改写 7 个无关文件）

---

## 13. 过程性、事后不可复现的断言

| 断言 | 可复现性 |
|---|---|
| 三次变异实验的"红" | **可重放**：把 `session_renewal.py` 的三处改动重做一遍即可得到相同失败；本文给出了每次的失败用例名与断言摘要 |
| 首轮 2 failed（harness 语义错） | 已修，无法回滚复现；但成因（`conditional_savepoint` 降级）写进了 §8，可用 5 行脚本复现 |
| 「`git add` 前看过完整 diff」 | 时序动作，无痕迹 |
| pytest 的 `113 passed` | 绑定当时工作区与真实开发库；耗时每次不同（本轮 9.75 / 10.31 / 10.42 / 10.69 / 10.71s） |
| 时间戳 | 本机时钟，无外部校验 |
| `ruff format` 的 7/36 | 绑定当前文件集 |

**可复现的结果层证据**：3 个提交 SHA、`git show --stat`、113 用例清单、`md5sum` 校验的实现文件。

---

## 14. 与你的要求逐条对照

| 你的要求 | 状态 | 说明 |
|---|---|---|
| 1.1 在 `resolve_user_context` 内做条件 UPDATE | ⚠️ **未照做** | 见 §2：表不存在 + 无 Cookie 解析 + 签名拿不到 `Request`；机制已落在独立模块，T3/T7 接线 |
| 1.1 条件 `WHERE id = :sid AND last_seen_at < now() - 5min` | ✅ | SQL 与之一致，用 `make_interval` 的等价写法（`(:m * interval '1 minute')`） |
| 1.1 `rowcount == 1` 才 `commit()` | ✅ | 变异实验 2 证明无条件提交会被测出 |
| 1.1 顺序纪律写进 docstring | ✅ | 模块 docstring 三节，明确"commit 成功是发 Cookie 的前提" |
| 1.1 禁止 commit 放进 `finally` | ✅ | 只写在 docstring 里（`deps.py` 未改），并说明理由 |
| 1.2 命中 → 有 Cookie；未命中 → 无 Cookie | ✅ | `test_set_cookie_is_emitted_only_when_renewal_hit`（两次请求） |
| 1.2 5 分钟内不触发 | ✅ | `test_skips_within_threshold` |
| 1.2 异常路径：续期已提交、路由写入未提交 | ✅ | `test_route_failure_keeps_renewal_but_discards_route_writes` |
| 1.3 A 方案失效条件写进 T3 验收项 | ✅ | §15.1 独立小节 + **5 条可勾选清单**（不是注释） |
| 2. #6 T7 行 | ✅ | 原样采纳你的措辞 |
| 2. #7 §17 `config.py` 行 | ✅ | 已补 |
| 3.1 §13.1 补 staging / 无 `test` | ✅ | 新增 §13.1.1，另注明矩阵里的 "T" 不是 `APP_ENV` 值 |
| 3.2 §9.6 规则 2 加限定 | ✅ | 限定语原样采纳；**理由改成准确的**（见 §7.2） |
| 约束：不引入 argon2 / 不建迁移 / 不改 `.env` | ✅ | 全部遵守；测试用**临时表**承载 `sessions`（§15） |
| 约束：107 基线全绿 + 用例增加 | ✅ | 113 passed |
| 约束：`get_db_session` 的 `finally` 语义不变 | ✅ | `deps.py` 零改动 |

---

## 15. 测试为什么用临时表，这不违反"不建迁移"

- 临时表是 `CREATE TEMPORARY TABLE`，只存在于**当前连接**（`pg_temp`），其它会话看不见、连接关闭即消失；
- 它**不进 schema**、不进 `information_schema.tables` 的 `public` 列表、不会被 `alembic` 记录 —— 与"建表/迁移"是两件事；
- 临时表在 `search_path` 中优先于 `public`，因此生产 SQL（未限定 schema 的 `UPDATE sessions`）**不需要为测试改一个字符**；将来 `sessions` 真表存在时，这套测试仍然有效（临时表照样遮住它）；
- 按现有约定，数据库不可达时这些用例会自动 skip（`db_engine` 夹具行为），不会伪装成通过。

**如果审核认为临时表也不可接受**，替代方案是：把 `_RENEW_STATEMENT` 抽成可注入参数，用 `items` 表做等价载体 —— 但那样测的就不是"真实的 SQL 字符串"了，我倾向于保持现状。

---

## 16. 剩余前置与待决

| # | 项 | 状态 |
|---|---|---|
| 1 | 续期 UPDATE 被回滚（S1） | ✅ **机制已解决**；接线属 T2/T3/T7 |
| 2 | `AppError` 支持 headers（S2） | ✅ 已完成（ROUND 3） |
| 3 | 一致性断言可实现（S3） | ✅ 已完成（ROUND 3） |
| 4 | `auth_mode` 拆分（S4） | ✅ 文档已改；代码按结论**不需要改** |
| 5 | 环境矩阵 staging / 无 `test`（§9.5） | ✅ 已完成 |
| 6 | §9.6 规则 2 限定（§9.6） | ✅ 已完成 |
| 7 | 旧复审报告 `phase3-auth-design-review.md` 状态更正 | ❌ **仍未做**（`96990c3` 已推送，自称"五问全解"，与复审结论冲突；需要你授权才动） |
| 8 | 推送当前 ahead=9 | ⏸ 待授权 |
| 9 | Phase 3 按单实例单 worker 验收 | ⏸ 待确认 |
| 10 | `argon2-cffi` + 实测 Argon2id 定参 | 未开始（T1，**本轮未动**） |

**T1 的硬前置现在只剩 #7 与决策类项（#8/#9）。** 代码层面不再有"写出来的测试必然红灯"的已知缺陷。
