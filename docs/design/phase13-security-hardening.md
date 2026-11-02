# Phase 13 — 发布前安全强化

2026-11-01

## 0. 结论先行

本轮**只修真实风险，没有扩功能**：不碰推荐算法、不碰视觉识别、不引入新依赖、
不改变任何既有裁决（含未裁决的 D20）。

修掉 4 处，其中 2 处是长期遗留（异常链从未脱敏、Worker 额度可被批次越过）：

| # | 问题 | 严重性 | 状态 |
|---|---|---|---|
| 1 | Worker 每批按 `BATCH_SIZE` 取，可越过 `MAX_ITEMS` 单轮上限 | 中（"可安全叫停"的前提失效） | 已修 + 4 条测试 |
| 2 | 咨询锁连接丢失后仍假定互斥有效 | 中（两个 Worker 同时改数据） | 已修 + 3 条测试 |
| 3 | `logger.exception` 的堆栈从未经过脱敏（Phase 3 遗留） | 高（DSN/参数/用户内容进日志） | 已修 + 7 条测试 |
| 4 | `/health` 把驱动异常消息原样返回给未认证调用方 | 低-中 | 已修（生产折叠）+ 1 条测试 |

**"可继续开发"≠"可公开发布"**：本轮把发现的实现缺陷修掉了，但认证体系、
真实模型验证、依赖漏洞检查、部署与运维（HTTPS、备份策略、告警）仍未完成，
详见 §7。

## 1. Worker 边界

### 1.1 批次不得越过剩余额度

原实现每批固定取 `WORKER_BATCH_SIZE`（默认 100），而 `WORKER_MAX_ITEMS_PER_RUN`
（默认 500）只在**循环条件**里判断。于是一个配置成 `MAX_ITEMS=5` 的运维会发现
第一轮就删了 100 条 —— 上限形同虚设，而"上限"正是这个任务能被安全叫停的前提。

修法：`Budget.batch_limit(batch_size, processed) = max(1, min(batch_size, max_items - processed))`，
三处取批全部改用它（过期草稿行、墓碑/文件、推荐凭据）。

测试（`test_worker_cleanup.py`）：

- `test_batch_never_exceeds_remaining_quota`：批量 100、上限 3 → 恰 3 条；
- `test_quota_that_is_not_a_multiple_of_batch`：批量 2、上限 5 → 2+2+1，恰 5 条；
- `test_file_phase_respects_remaining_quota`：文件阶段同样受限（5 条待删、上限 3 → 3 个文件）；
- `test_receipts_respect_the_same_quota`：凭据阶段同样受限。

顺带修掉一个**反向**的配置限制：上一版在 `Settings` 里要求
`MAX_ITEMS >= BATCH_SIZE`，而有了 `batch_limit()` 之后，"上限比一批还小"
（想每轮只做一点）是完全有效的用法。该校验已移除，
`test_quota_smaller_than_the_batch_is_a_valid_config` 守住"配置被接受且真的只做 3 条"。

### 1.2 锁必须由同一条物理连接持有

会话级咨询锁绑在**连接**上：换一条连接执行 `pg_advisory_unlock` 只会得到 `false`。
原实现把连接存下来就假定它一直有效 —— 连接被 DBA 杀掉、网络断开、服务端重启之后，
锁已经被数据库释放，而进程还在按"我持有锁"继续删文件。

修法：

- `acquire()` 记住 `pg_backend_pid()`；`check()` 每次重查并比对（既能发现"连接断了"，
  也能发现"连接被换掉了" —— 半死的 TCP 在本地看起来仍然是打开的）；
- 每个批次、每条墓碑之前调用 `guard`（`lock.check`）；`LockLost` → 任务立刻
  `failed` 收尾，`error_class=LockLost`，**不再删任何文件**（已删的行仍留着墓碑，
  下一轮安全重放）；
- `release()` 检查 `pg_advisory_unlock` 的返回值，为 `false` 时记 warning（说明锁
  早已不在）；`check()` 在没持锁时直接抛 `LockLost`，不会静默通过。

测试：

- `test_lock_reports_the_backend_pid_holding_it`（同一条连接，释放后 pid 清空）；
- `test_lock_check_detects_a_lost_connection`（从**另一条连接** `pg_terminate_backend`）；
- `test_run_aborts_when_the_lock_is_lost`（守卫抛错后不再删文件，墓碑保留）；
- `test_check_after_release_is_not_silently_ok`。

### 1.3 API 与 Worker 并发清理

`test_cleanup_race.py`：两条真实连接、同时开跑"上传时顺手清理"与"Worker 批量清理"，
断言两条不变量 ——

1. **还在的行，它的文件必须还在**（"有行无文件"是数据损坏；孤儿只是浪费磁盘）；
2. 两边都处理同一批数据时**不抛异常**（删除是幂等的）。

## 2. 异常链脱敏（关闭 Phase 3 遗留）

### 2.1 问题

`RedactionFilter` 挂在 handler 上，但 `record.exc_info` 是 formatter **之后**渲染的。
因此 `logger.exception(...)`（`errors.py` 的 500 处理器、`middleware.py`、
`identity.py`）打出来的堆栈从来没有经过任何规则。而堆栈恰恰是最容易带出东西的地方：

- SQLAlchemy 的 `[parameters: (...)]`：整段用户输入（衣物名、签名…）；
- psycopg 的 `DETAIL:` 行：**整行待插入的值**；
- 连接异常里的完整 DSN（`postgresql+psycopg://user:password@host/db`）；
- 供应商 SDK 的 request/response 片段。

### 2.2 修法：在**最终输出**上再脱一次

`app/core/logging.py` 新增 `RedactingFormatter` / `RedactingJsonFormatter`：
先 `super().format(record)`（含堆栈），再 `redact_text()` 整段。这是唯一对 text 与
json 都成立、且不依赖每个调用方"记得别写"的位置。JSON 侧在序列化后处理，
所有占位符都不含引号/反斜杠，因此不会破坏 JSON（有专门用例断言能 `json.loads`）。

`app/core/redact.py` 新增规则（顺序有讲究，见函数 docstring）：

| 规则 | 例子 | 结果 |
|---|---|---|
| 带凭据 DSN | `postgresql+psycopg://u:p@h/db` | `postgresql+psycopg://<redacted>@h/db`（主机/库名留给排障） |
| `Bearer` | `Authorization: Bearer eyJ...` | `Authorization: <redacted> <redacted>` |
| 键值对 | `password=…`、`"api_key": "sk-…"` | 值被掩掉，**引号形态保留**（否则 JSON 非法） |
| `sk-` 密钥 | `sk-abc…` | `<redacted>` |
| SQLAlchemy 参数 | `[parameters: ('…', 1)]` | `[parameters: <redacted>]` |
| psycopg `DETAIL:` 行 | `DETAIL: 行包含(…, 用户输入, …)` | `DETAIL: <redacted>`（约束名在上一行，仍在） |

兼容性：`RedactionFilter` 对**带 `%s` 的模板**改用 `redact_template()`（跳过键值规则）。
否则 `logger.info("token=%s", token)` 里的 `%s` 会被当成值掩掉，`getMessage()`
直接抛 `TypeError` —— 脱敏把日志写崩比泄漏更难查。参数替换完成后，最终文本仍会
过 formatter 那一层，不会漏。

### 2.3 验证（全部用合成凭据）

`test_log_redaction.py`（7 条）：

- text 与 json 两种格式下，一条带 DSN / PHC / 令牌 / 邮箱 / `[parameters:]` 的
  `logger.exception` 输出里**一个都不剩**，而 `Traceback`、异常类型、消息仍在（阳性对照）；
- JSON 输出仍是合法 JSON；
- 普通日志行不被改写（阳性对照）；
- `token=%s` 模板不因脱敏而抛格式化错误；
- **真实**的 SQLAlchemy 异常（CHECK 约束失败）：参数标记消失，约束名
  `ck_items_category_valid` 保留。

运行时核验：用本机真实 `apps/api/.env` 的 DSN 启动 API 并打满日志，
再**在脚本内**解析该 DSN、逐项检查日志文件（密码、`user:pass`、整条 DSN、PHC），
结果全为 `False`。真实值从未出现在对话、报告或命令行里。

### 2.4 开销

`redact_text()` 一条典型日志行约 **32 µs**（5000 次 162 ms，本机实测），相对一次
HTTP 请求可以忽略。代价是每条日志多一次全串正则扫描 —— 换来的是"堆栈也不会漏"。

### 2.5 已知边界

这是**输出侧兜底**，不是"源头无敏感"的证明。第 1 层（`audit.py` 的签名不收明文、
`IssuedSession` / `AuthIdentity` 的 `repr` 排除凭据）仍然是真正的保证；
脱敏规则只能覆盖"已知形态"。新增一类凭据（例如新的供应商密钥格式）必须同时
加规则与阳性对照测试。

## 3. `/health` 的错误详情

`check_database()` 原先把 `str(exc)[:200]` 原样返回。`/health` 是**未认证**端点，
这段文本会告诉任何人数据库的主机名、库名与驱动行为。

修法：`_safe_failure_detail()` —— 开发环境返回 `类型: 脱敏后的首行`；
**生产环境只返回 `类型（详情见服务端日志）`**。测试覆盖两种环境。

## 4. 核心安全回归：补的三处缺口

已有矩阵（CSRF/Origin/CORS、Cookie 属性、跨用户 404 同形、反馈凭据伪造/过期、
提交结果未知、图片归属）不重复实现。本轮补的是"没有别的用例能覆盖"的地方：

| 缺口 | 用例 |
|---|---|
| 限流在并发下是否会被绕过 | `test_rate_limiter_has_no_concurrency_bypass`：20 线程、上限 5 → 恰好 5 次通过（守卫 `threading.Lock`） |
| 过期是"到点失效"还是"过了才失效" | 草稿 `expires_at == now` → 不可读；凭据 `expires_at == now` → 不能打分（**独立事务**里断言） |
| 未配置的在线模型是否会偷偷发请求 | `test_unconfigured_online_model_never_touches_the_network`（把 `httpx2.Client.request/send` 换成"一调用就失败"，断言 0 次）＋ `test_unconfigured_model_falls_back_to_rules`（`source=rules`、`model=null`） |
| 生产环境开着开发身份 | `test_production_refuses_development_identity`（构造期失败） |

**顺带发现的一条事实**（不是缺陷，但会误导测试）：PostgreSQL 的 `now()` 是
**事务开始时刻**。在外层事务里插入"此刻过期"的行，同一事务内它看起来仍然有效。
真实请求每个请求一个事务，因此行为正确；但边界测试必须用独立事务写，否则会测出
一个不存在的宽容期。已按此改写，并写进用例注释。

## 5. 数据与运行安全

- **隔离清理**（schema `wm_p12` + `var/e2e/p12_uploads`，不碰 `public` 与 `var/uploads`）：
  清理前草稿 6（过期 4）、正式图 1、凭据 4、反馈 2、墓碑 1、磁盘文件 7；
  清理后草稿 2（仅未过期）、文件 3（2 + 正式图）、凭据 1（过期但有反馈的那条）、
  反馈 1、墓碑 0。删除范围与保留策略都符合预期。
- **备份/恢复**：`pg_dump --schema=wm_p12` → 改写 schema 名 → `psql` 恢复到
  `wm_p13_restore` → 8 张表行数逐项一致 → 删除临时 schema。凭据只经
  `PGPASSWORD` 环境变量传递，不出现在命令行与输出中。
- **配置失败关闭**：生产环境无 `COOKIE_SECURE` → 拒绝启动；生产 + 开发身份 → 拒绝启动；
  未配置 `DATABASE_URL` → 相关接口 503 而非"假装连上"；Worker 的 `UPLOAD_DIR`
  指向根目录/仓库根/家目录 → 拒绝启动。
- **私有文件目录**：`UPLOAD_DIR` 默认锚定 `var/uploads`，`app` 内**没有**任何
  `StaticFiles`/`app.mount`（已 grep 确认），图片只能经授权接口读取；落盘用 `0o600`
  与原子 `os.replace`。

## 6. 验证记录

| 项 | 结果 |
|---|---|
| 后端全量回归 | **1010 passed, 1 skipped**（skip 是既有的 Windows 权限位用例） |
| 静态检查 | `ruff check apps/api apps/worker` 通过 |
| 前端类型 | `npx tsc --noEmit` 通过 |
| 前端 lint | `npx eslint .` 通过（0 warning / 0 error） |
| 生产构建（隔离副本） | `var/e2e/build` 上 `next build` 成功：9 个静态页，TypeScript 检查在构建内通过 |
| 浏览器冒烟（生产产物 + 隔离库） | 5 个页面 200、控制台 0 错误、375px 无横向溢出（`failures: 0`） |
| 隔离清理 | 见 §5 |
| 备份/恢复 | 见 §5 |

> 构建副本第一次失败与代码无关：本机 `npm` 的 `safe-delete` shim 拦截了 Next 清理
> 旧 `.next` 的批量删除（`SAFE_DELETE_BULK_CONFIRM_REQUIRED`）。清掉旧的
> `.next` 后重建即成功，**没有**绕过或关闭该保护。

## 7. 风险表

### 已修复（本轮）

1. Worker 每批可越过单轮上限（3 个阶段）。
2. 咨询锁连接丢失后仍假定互斥有效。
3. `logger.exception` 堆栈/DSN/SQL 参数/驱动 DETAIL 未脱敏。
4. `/health` 向未认证调用方返回驱动异常详情。
5. `token=%s` 这类模板在脱敏时的格式化崩溃（修复过程中发现并加了回归）。

### 发布阻塞（必须解决才能对外）

1. **只有邮箱+密码认证**：无邮箱验证、无找回流程、无多因素；会话过期记账的 D20
   仍未裁决。任何人拿到邮箱即可注册，账号找回只能靠人工。
2. **多实例不可用**：限流、`LiveRuns`、Worker 锁之外的调度状态都是**进程内**。
   一旦开两个 uvicorn worker 或两个实例，配额与"同一用户只跑一个工作流"都会失真。
3. **没有真实模型验证**：`FAKE_VISION_RESPONSE` 与草稿 Schema 耦合，视觉链路只在
   Mock 下跑过；真实供应商的限流、超时、错误码分布未验。默认 `fake`/未配置时能降级，
   但"AI 功能可用"这句话目前没有证据。
4. **部署面缺位**：无 HTTPS/反向代理配置、无备份计划、无日志收集与告警、
   `worker_runs` 与孤儿文件无人盯。`COOKIE_SECURE` 的生产校验只是必要条件。
5. **依赖漏洞未检查**：需要联网（`pip-audit` / `npm audit`），按约定先报告、未自行执行，
   也未升级任何依赖。

### 可接受债务（已知、有边界）

1. 历史孤儿文件不会被清理（拒绝用目录扫描证明"没人要"）。
2. `dead` 墓碑只在 `status`/`files_dead` 里可见，无告警通道。
3. `worker_runs` 自身无保留策略（每天约 288 行 / 5 分钟一轮）。
4. `receipts` 清理是**全库**操作：能启动 Worker 的人就能清空过期凭据，
   需要按运维身份控制启动权限。
5. 上传目录的 `0o600` 只在 POSIX 生效；Windows 上依赖默认 ACL（本机未加固）。
6. 长事务内 `now()` 取事务开始时刻（§4 末尾），对分钟级策略无影响。
7. 脱敏是输出侧兜底，未知形态的凭据不会被识别。

### 未验证

1. 真实 Edge/Chrome 以外的浏览器（Safari、移动端 WebView）。
2. 真实第三方模型端点的端到端行为（含供应商错误链的真实形态）。
3. 多实例/容器编排下的锁与限流。
4. 备份**恢复后**的完整业务流程（只验证了行数一致）。
5. 依赖与镜像漏洞（需要联网）。

## 8. 一句话

**可以继续开发**：实现层面的已知缺陷（额度、锁、日志、健康检查）已修，
回归与构建都是绿的。**还不能公开发布**：认证、部署、模型验证与依赖审计
这四块没有完成，测试全绿不等于发布批准。
