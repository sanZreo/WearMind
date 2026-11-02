# Phase 3 / T7 验收证据补齐（仅补测试）

**日期**：2026-10-27
**HEAD**：`2990624491a3969da6fba80b445f6c6a9a2d320c`（未变）
**范围**：只新增/修改测试文件。业务代码、设计文档、配置、迁移、依赖、辅助状态一律未改。

---

## 1. 本轮要补的五项（来自 T7 验收审计 §三）

| # | 缺口 | 补齐前的事实 |
|---|---|---|
| 1 | `list_active_sessions` 的 `LIMIT 50` | 删掉 `.limit()`、把默认值改成 1000，全量测试仍全绿 |
| 2 | `(last_seen_at DESC, id DESC)` 的 tie-breaker | 已有排序用例的两条会话时间戳**不同**，`id` 从未参与比较；`id.desc()` → `asc()` 仍绿 |
| 3 | `limit < 1` 守卫 | 完全无测试 |
| 4 | 5 分钟续期窗口的边界 | 有"刚写过"与"10 分钟前"两点，没有贴着阈值的两侧；"一个窗口只续一次"无用例 |
| 5 | 临近绝对过期的 `Max-Age` 收缩 | 只有 2 天的纯函数用例；接线（`deps` 把哪个时间交给 `refresh_session_cookie`）无端到端覆盖 |

---

## 2. 改了哪些测试文件、每条用例防什么

### 2.1 `apps/api/tests/test_session_service.py`（+90 行，新增一节 §21）

放在服务层而不是 `test_auth_sessions.py`，原因写在节首注释里：`GET /auth/sessions` 在进入路由**之前**会先走 `resolve_user_context`，当前会话一旦陈旧就会被续期把 `last_seen_at` 写成 `now()` —— "两条会话时间戳完全相同"这个前提在 HTTP 层构造不出来，那样测出来的顺序来自续期副作用，而不是排序规则。任务要求也正是"调用列表函数"。

| 用例 | 断言 | 防的回归 |
|---|---|---|
| `test_list_active_sessions_is_capped_at_fifty` | 造 56 条活跃会话（同一用户）；`len(rows) == 50`、最新一条在首位、**最早一条必须不在结果里**、整体按 `(last_seen_at, id)` 单调不增 | 删掉 `.limit()` / 改大默认值 → 56 条直接红；把截断方向写反（取最旧 50 条）→ "最早一条必须不在结果里"红；排序被破坏 → 单调性红 |
| `test_list_active_sessions_breaks_ties_by_id_desc` | 两条会话用**一条 UPDATE** 钉到同一 `last_seen_at`（同一事务 `now()` 恒定）；先断言两者时间戳逐微秒相同（前置），再断言顺序为 `[newer, older]` | 去掉 `Session.id.desc()` → 顺序翻转为 `[older, newer]`，红（见 §4 的实测探针） |
| `test_list_active_sessions_rejects_a_non_positive_limit[0/-1/-50]` | `pytest.raises(ValueError)` 且信息含 `limit` | 删掉守卫 → 函数返回空列表，红。空列表是最坏的失败模式：调用方会把"参数错了"读成"这个账号没有活跃设备" |

三条用例的数量断言都刻意写"恰好等于"而不是"≤"：`≤ 50` 在"函数只返回 3 条"时也会通过。

### 2.2 `apps/api/tests/test_session_renewal.py`（+98 行，新增一节）

放在这个文件是因为它用 `join_transaction_mode="control_fully"` 的**独立连接**，`commit()` 是货真价实的提交，`now()` 每个事务都不同 —— 只有这样，"这一行到底有没有被写"才是可观测的（见 §5 的局限说明）。

| 用例 | 断言 | 防的回归 |
|---|---|---|
| `test_just_inside_the_window_is_not_renewed` | `last_seen_at = now() - 4m59s` → `renew_last_seen` 返回 `False`，且 `last_seen_at` **逐字节不变** | 阈值被改成 4 分钟、或条件写成 `<=` 之外的方向性错误 |
| `test_just_outside_the_window_is_renewed` | `now() - 5m1s` → 返回 `True` 且该行变成"新鲜" | 阈值被改成 6 分钟、或比较方向写反 |

两条必须**成对**存在：只测一侧时，把 `IDLE_RENEWAL_MINUTES` 从 5 改成 3 仍然全绿。两侧各留 1 秒而不是断言"恰好 5 分整"：`now()` 在 UPDATE 与断言之间会漂移几毫秒，测"恰好"等于测时钟抖动。

### 2.3 `apps/api/tests/test_cookie_max_age.py`（+1 例）

| 用例 | 断言 | 防的回归 |
|---|---|---|
| `test_max_age_at_twelve_hours_remaining_is_not_the_seven_day_cap` | 签发 29.5 天前、绝对期只剩 12 小时 → `max_age == 43200`、`!= 604800`、`0 <= max_age <= 604800` | 退回"用签发时刻算差值"（`min()` 失效）。**实测对照**：当前实现 43200，旧实现等价 604800（见 §4） |

### 2.4 `apps/api/tests/test_auth_identity.py`（+2 例）

| 用例 | 断言 | 防的回归 |
|---|---|---|
| `test_renewal_writes_once_per_window_across_many_requests` | 把会话推到 10 分钟前 → 首个请求必须带 `Set-Cookie`；随后的 5 个请求状态码 200 且**都不得带** `Set-Cookie` | 续期判定没接到响应上（库续了浏览器没续，用户 7 天后"随机掉线"）；或每个请求都发 Cookie（浏览器侧被无限续期） |
| `test_near_absolute_expiry_shrinks_the_reissued_max_age` | 把 `absolute_expires_at` 改成 `now() + 12h`、`last_seen_at` 推到 10 分钟前 → 响应 `Max-Age ∈ [43190, 43200]` 且 `!= 604800` | **接线**错误：`deps` 若把签发时刻的 30 天差值（而不是库里的 `absolute_expires_at`）交给 `refresh_session_cookie`，纯函数测试仍全绿，线上会发出比会话长 29 天的 Cookie |

---

## 3. 执行结果

### 3.1 新增用例单独执行

```
tests\test_session_service.py::test_list_active_sessions_is_capped_at_fifty PASSED
tests\test_session_service.py::test_list_active_sessions_breaks_ties_by_id_desc PASSED
tests\test_session_service.py::test_list_active_sessions_rejects_a_non_positive_limit[0] PASSED
tests\test_session_service.py::test_list_active_sessions_rejects_a_non_positive_limit[-1] PASSED
tests\test_session_service.py::test_list_active_sessions_rejects_a_non_positive_limit[-50] PASSED
tests\test_session_renewal.py::test_just_inside_the_window_is_not_renewed PASSED
tests\test_session_renewal.py::test_just_outside_the_window_is_renewed PASSED
tests\test_cookie_max_age.py::test_max_age_at_twelve_hours_remaining_is_not_the_seven_day_cap PASSED
tests\test_auth_identity.py::test_renewal_writes_once_per_window_across_many_requests PASSED
tests\test_auth_identity.py::test_near_absolute_expiry_shrinks_the_reissued_max_age PASSED
```

10 条（9 个函数，守卫那条参数化出 3 项）。

### 3.2 全量

| 检查 | 结果 |
|---|---|
| `pytest`（全量） | **389 passed**，exit 0（基线 379 + 新增 10） |
| `ruff check apps/api` | `All checks passed!`，exit 0 |
| `ruff format --check`（本轮 4 个文件） | `4 files already formatted` |
| `git diff --check` | exit 0 |

---

## 4. "这些测试真的能红吗"—— 可执行证据（未改任何源码）

本轮**没有**做变异实验（任务要求业务代码只读）。下面三条是不改文件、只做计算的对照与探针，其余用例的红线依据写在 §2 的"防的回归"列里（推理而非实测，已标注）。

**① `Max-Age` 的对照（纯计算，无数据库）**

```
当前实现  : 43200
旧实现等价: 604800
7 天上限  : 604800
```

→ 2.3 那条用例在旧实现上必然是红的。

**② tie-breaker 的只读探针（一个最终 rollback 的事务，未改文件）**

插两条 `last_seen_at` 完全相同的会话，再分别按两种 `ORDER BY` 取回：

```
插入的两条会话 id（升序）: [10066, 10067]
只按 last_seen_at DESC   : [10066, 10067]
加 id DESC（实现所用）   : [10067, 10066]
去掉 tie-breaker 时顺序翻转 → True
```

→ 去掉 `id DESC` 后返回 `[older, newer]`，与用例断言的 `[newer, older]` 相反，必然红。探针事务已 rollback，复查 `users` 中 `probe-tiebreak` 残留 **0 行**。

**③ 关于"是否可以用 `xmin` 检查写放大"（一次被证伪的假设，留档避免后来者重走）**

最初给 2.4 的第一条用例加了 `xmin` 断言（想证明后续请求没有 UPDATE）。实测：

```
初始      : last_seen_at=2026-10-27 17:05:32.057113, xmin=10076
写一次    : last_seen_at=2026-10-27 17:15:32.057113, xmin=10076
再写一次  : last_seen_at=2026-10-27 17:15:32.057113, xmin=10076
值是否相同: False        ← 第一次写了（now() 从 10 分钟前变成当前）
xmin 每次都在变 → False  ← 但 xmin 全程不变
```

结论：**同一事务内的所有写入共享同一个 `xmin`（等于本事务的 xid）**，所以 `xmin` 只能检测"别的（已提交）事务改过这行"。因此该断言是空的，已删除，改为在用例 docstring 里写明这条局限，并把写放大的守护交给 §2.2 的两条服务层用例。

---

## 5. 发现的问题

### 5.1 需要业务代码裁决（未改，按任务要求停下来报告）

**`limit < 1` 守卫抛的是 `ValueError`，不是 `ConfigurationError`。**

- 位置：`apps/api/app/services/session_service.py:366-367`
- 任务第 3 项要求"断言抛出设计约定的 `ConfigurationError`"，但**设计文档里没有任何关于这个守卫的约定**（全文 `grep`：`limit` 只出现在限流 API 与日志字段两处，`ConfigurationError` 零命中）。
- 代码库内同类守卫目前**不一致**：`app/core/security.py:124-133` 的闸门守卫抛 `ConfigurationError`（T5 的 C-2 方案 a），`session_service` 的这个抛 `ValueError`。
- 本轮处置：**断言实际契约 `ValueError`**，并在用例 docstring 里写清差异。没有为了贴合任务描述去改业务代码。
- 需要裁决：**a**) 认为 `ValueError` 正确（这是函数入参，不是配置项），把差异留在测试注释里；**b**) 统一为 `ConfigurationError`，那时改实现 1 处 + 改期望类型 1 行，必须同时改。
- 补充判断依据：`ConfigurationError` 是 `AppError` 子类，会被异常处理器渲染成 500 `configuration_error` 响应；`limit` 永远只由内部调用方传入（默认 50，路由不暴露该参数），把它当"服务端配置错误"对外报 500 并不比 `ValueError` 更准确。

### 5.2 未发现其他与设计约定不符的实现

补测过程中没有出现"为了让测试通过而想改业务代码"的情形：五处行为的实现都与设计文档 §7.2 / §16.3 / 裁决 B-1~B-4 一致。

---

## 6. 未解决的测试缺口（本轮范围外，建议登记）

| 缺口 | 为什么本轮没补 | 建议 |
|---|---|---|
| 并发续期（6 个并发请求只应有一次写）、撤销与续期并发 | 需要两条真实连接 + 线程/屏障同步，属独立加固轮次；`db_session` 单事务结构下无法测 | T8a 前做一次"并发与竞态"专项 |
| 端点级的 50 条上限（`GET /auth/sessions` 直接打到截断） | 需要 51 次真实登录才有 51 条会话；服务层已覆盖同一函数 | 若要端到端，需要先有一个"批量签发"的测试夹具 |
| "恰好 5 分整"的阈值语义 | `now()` 在断言与 UPDATE 之间漂移，不可确定性复现；两侧留 1 秒已能锁住阈值位置 | 不改 |
| `GET /auth/sessions` 的 `current` 在"超过 50 条且当前会话被截断"时的表现 | 需要 51 条会话；且当前的设计允许"自己的会话不在前 50"（静默截断，不返回 truncated） | 若要改语义，属产品决策 |
| T6 限流 | 仍未实现（`app/services/` 无 rate-limit 模块，`TooManyAttempts` 只有类定义） | 独立任务 |

---

## 7. 工作区状态（修改前 → 修改后）

| 项 | 修改前 | 修改后 |
|---|---|---|
| HEAD | `2990624` | `2990624`（未变） |
| 暂存区 | 空 | **空**（未 `git add`） |
| 已跟踪 `M` | 14 | **15**（新增 `apps/api/tests/test_session_service.py`） |
| 未跟踪 | 含 T4/T5/T7 的 4 个 py + 6 个测试 + 15 项历史报告 | 同上 **+ 本报告** |
| 本轮改动的文件 | — | `test_session_service.py`(+90) / `test_session_renewal.py`(+98) / `test_cookie_max_age.py` / `test_auth_identity.py` |
| 业务代码 mtime | 10-26 19:53–20:16 | 同左（**未改**） |
| 设计文档 | 161576 字节 | 未触碰 |

---

## 8. 声明

- 未修改任何业务代码（`app/` 下文件的 mtime 全部停留在 10-26）、测试以外的文件、配置、迁移、依赖。
- 未修改审计报告、设计文档、`state.txt` 之外的辅助状态；未 `git add` / `commit` / `push` / `reset` / `clean` / `amend`。
- 未执行需要临时修改业务源码的变异实验；§4 的三项证据均为只读（纯计算 / 最终 rollback 的事务探针）。
- 未启动 T6 / T8。
