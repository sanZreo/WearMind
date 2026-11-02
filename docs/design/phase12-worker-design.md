# Phase 12 — 定时清理 Worker（最小闭环）

2026-10-30

## 1. 目标与非目标

**目标**：把已经存在的两类过期数据清理，从"谁碰巧上传了图片/生成了推荐就顺手做一点"
移到一个可独立运行、幂等、有资源上限的 Worker 里。它必须在崩溃、重复启动、
文件删不掉的情况下都不制造数据损坏。

**非目标**（本轮明确不做）：

- 不做模型任务（不做每日推荐生成、不做后台识别）、不发邮件、不做主动推荐或外部通知。
- 不引入 Redis / Celery / APScheduler。需求是"每几分钟做一点清理"，
  一个 `Event.wait(interval)` 足够；多一个调度框架就多一套配置、注册表和
  "为什么它没触发"的另一套排障方式。
- 不清理正式衣物图片、不清理上传目录里的未知文件、不动其他业务数据。
- 不实施 `D20`（会话过期记账裁决），不改变任何既有裁决。

## 2. 两类任务

> Phase 14 追加了第三个任务 `worker_runs`（清自己的执行记录，见
> [`phase14-deployment.md`](phase14-deployment.md) §2.4）。本节描述的
> 草稿与凭据两类任务不变；"两任务共享一条时间线"现在是三个任务共享。

| 任务 | 做什么 | 判定条件（唯一来源） |
|---|---|---|
| `draft_images` | 删过期草稿行 → 按墓碑删对应文件 | `expires_at <= now`（`app/db/retention.py: expired_draft_ids`） |
| `receipts` | 删过期推荐凭据，反馈随外键 CASCADE | ① `created_at < now - FEEDBACK_RETENTION_DAYS`；② `expires_at <= now` 且**没有**反馈（`due_receipt_ids`） |

判定条件是**一份 SQL**，三处共用：`DraftImageRepository`（上传时顺手清自己的）、
`ReceiptRepository`（生成推荐时顺手清一小批）、Worker（跨用户全库清理）。
三份各写一遍的话，"接口说没过期、Worker 说该删"这种分歧只会以"用户的凭据突然
不能打分"的形式出现。

时间基准：Worker 每批取一次 `datetime.now(UTC)`，同批内所有比较共用它。
不写 SQL 的 `now()` —— 那会让"现在几点"取决于数据库时钟，而 `expires_at`
是应用时钟写的。两者只差秒级偏移，对 24h / 90d 的策略没有影响，但边界测试
必须可复现。

## 3. 数据与文件的一致性

### 3.1 墓碑（`cleanup_tombstones`）

删一个临时资产要动两处：数据库行、磁盘文件。两者不在一个事务里，所以
"删行成功、删文件前进程没了"随时可能发生。墓碑就是那条**持久线索**：

```
删除一行草稿的完整动作
┌─────────────────────────────── 事务 A（一个 COMMIT）───────────────┐
│ DELETE FROM draft_images ... RETURNING storage_key                  │
│ INSERT INTO cleanup_tombstones (kind, storage_key) ON CONFLICT ...  │
└─────────────────────────────────────────────────────────────────────┘
        ↓ 提交成功之后
   删文件（可能失败）→ 成功则 DELETE FROM cleanup_tombstones WHERE storage_key = ...
```

| 提交结果 | 墓碑 | 文件 | 后果 |
|---|---|---|---|
| 成功 | 有 | 还在 | 下一轮按墓碑删文件；全程可重放 |
| 失败 | 没有 | 还在 | 行还在、文件仍被引用 —— 什么都没发生 |
| **未知** | 可能有、可能没有 | **这一轮不删** | 有墓碑则下轮删；没墓碑则行还在。两种都安全 |

**提交结果未知时这一轮直接结束**（`status=partial`, `error_class=CommitOutcomeUnknown`）。
真实数据库里"墓碑可见"只可能来自已提交的事务，所以继续处理原则上也安全；
但"未知"就该按未知处理 —— 让下一轮去看已提交的状态，比在这里推理更可靠，
代价只是延后一轮（默认 5 分钟）。

接口侧的删除路径（`DraftImageRepository._delete_returning`）同样写墓碑，
文件删掉后由 `DraftService._delete_files` 清墓碑。于是"临时文件删不掉"不再
产生**没人知道**的孤儿：它变成一条待重试记录。

### 3.2 文件删除规则

1. **只按队列删**。Worker 从不扫目录：目录里的未知文件（历史孤儿、写到一半的
   `.tmp-*`）一律不动。"清理"不是"清空"。
2. **键必须合法**。路径只由 `LocalImageStorage.path_for()` 拼：32 位小写十六进制 +
   `.jpg`/`.png` 的正则，加上"解析后父目录必须等于存储根"的第二道检查。
   数据库 CHECK 也钉死同一形态，于是队列里根本写不进路径。
3. **有效引用优先**。删文件前先查 `draft_images` / `item_images` 是否仍有行指向这个键；
   有就丢掉墓碑、文件留着。正常路径命不中（删行与墓碑同事务），它挡的是
   "手工改库"与"重放"这两类真实场景。
4. **文件本就不存在 = 成功**（`unlink(missing_ok=True)`），可以清墓碑。
5. **失败退避 + 有界重试**：`attempts+1`、`last_error_class=<异常类名>`、
   `next_attempt_at = now + min(base·2^(n-1), max)`。用完 `WORKER_FILE_MAX_ATTEMPTS`
   或遇到**永久**错误（键非法）→ `state=dead`，不再自动重试，等人工看。
6. **孤儿**：有文件、没有任何行、也没有墓碑的文件**不会被删**（保守）。
   本轮不提供"扫孤儿"的功能 —— 那需要先证明"哪些文件确实没人要"，而这正是
   本设计拒绝用目录扫描回答的问题。

### 3.3 为什么一条一条提交

文件删除的失败必须精确落到某一行上（`attempts`、`next_attempt_at`、`last_error_class`）。
攒一批提交会让"提交失败时谁的账记错了"变得不可知，也让"进程在第 3 个文件处被 kill"
变成一个需要推理的状态。一条一提交，代价是每条一次事务 —— 数量级是"过期资产"，
不是"全部资产"。

## 4. 互斥：数据库锁，不是进程内锁

`threading.Lock` 挡不住"运维多起了一个进程"、"systemd 与手动命令同时跑"。
因此用 PostgreSQL **会话级咨询锁**（`pg_try_advisory_lock(0x574D4C4B)`）：

- 抢不到 → 本轮跳过（日志一行，退出码 0）。**不排队**：排队会让两个进程串行做
  同一件事，那正是要避免的。
- 锁挂在一条专用连接上，抢到后立刻 `commit()` 结束隐式事务 —— 否则这条连接会停在
  `idle in transaction`，挡住 autovacuum（而清理任务本来就依赖 autovacuum 让表保持小）。
- 进程被 kill：连接断开，锁由数据库自动释放。不会出现"死锁导致永远没人清理"。
- **锁连接丢了就不再假定互斥**（Phase 13 补）：`AdvisoryLock` 记住持锁的
  `pg_backend_pid()`，每批之前 `check()` 比对一次。连接断开或被换掉 → 抛
  `LockLost`，任务立刻 `failed` 收尾（`error_class=LockLost`）。会话级锁随连接
  断开由数据库释放，那一刻很可能已有第二个 Worker 在跑 —— 继续删文件就不再是
  "有人保证互斥"，而是"两个进程同时改同一批数据"。

连接池固定 2 条（一条锁、一条业务）：Worker 是可并行的安全阀，不是吞吐主力，
池子开大只会让"到底占了几条连接"变得不可预测。

## 5. 边界与停止

| 边界 | 配置 | 行为 |
|---|---|---|
| 单条 SQL 批量 | `WORKER_BATCH_SIZE`（默认 100） | 每批一次事务 |
| 每任务单轮条数 | `WORKER_MAX_ITEMS_PER_RUN`（默认 500） | 按**任务总量**算（行 + 文件）；每批取 `min(批量, 剩余额度)`（Phase 13 补） |
| 单轮总耗时 | `WORKER_RUN_DEADLINE_S`（默认 60） | 一次 run 内两个任务共享同一条时间线；到点收尾 |
| 文件重试次数 | `WORKER_FILE_MAX_ATTEMPTS`（默认 5） | 用完 `dead` |
| 失败退避 | `WORKER_FILE_BACKOFF_*` | 30s → 60s → … 封顶 3600s；写在库里，重启仍生效 |

停止信号（SIGINT / SIGTERM / SIGBREAK）只做一件事：置位停止标志。
任务循环在**每一条**之间检查它 —— 不再开始新工作，做完手上这一条、记账、返回
`stopped`。不在信号处理里 `sys.exit()`：那会把"删了文件但没清墓碑"留得更频繁。

`status` 的取值以"还剩不剩"为准，而不是以"循环怎么退出"为准：达到条数上限退出后
多一次 EXISTS 查询，才知道究竟做完了还是还剩一大堆。`partial` 不是失败 ——
清理本来就是"每次做一点"。

## 6. 运行与观测

```bash
uv run python -m wearmind_worker run                 # 单次
uv run python -m wearmind_worker run --dry-run       # 只读计数
uv run python -m wearmind_worker run --daemon        # 常驻
uv run python -m wearmind_worker status --limit 10   # 最近执行结果
```

- `--dry-run` **零写入**：不删行、不删文件、不写墓碑，**也不写 `worker_runs`**
  （写执行记录也是副作用）。它也不抢锁 —— 抢锁会让"人工看一眼"挡住真正的清理；
  代价是数字可能与随后的真实 run 略有出入。
- 每次任务写一行 `worker_runs`（`run_id` 把同一轮的两行串起来）：
  `task`、`status`、`started_at`/`finished_at`、`duration_ms`、`counts`（纯整数）、
  `error_class`。写失败只记 warning —— 观测不该把一次成功的清理变成失败。
- 日志字段固定为：`run_id`、`task`、`status`、`duration_ms`、`counts`、`error_class`。
  **不写**用户 id、文件名、完整路径、异常消息或异常链。
- 没有公开管理端点：执行历史属于运维面，不需要经过 HTTP。
- 配置缺失/不安全 → 退出码 2，并说出**缺哪个配置项**（只给字段名，不给值）。
  不安全的 `UPLOAD_DIR`（文件系统根、仓库根、家目录）同样拒绝启动。

## 7. 配置（`apps/api/.env`）

```
WORKER_BATCH_SIZE=100
WORKER_MAX_ITEMS_PER_RUN=500     # 不能小于 BATCH_SIZE
WORKER_RUN_DEADLINE_S=60
WORKER_INTERVAL_S=300
WORKER_FILE_MAX_ATTEMPTS=5
WORKER_FILE_BACKOFF_BASE_S=30
WORKER_FILE_BACKOFF_MAX_S=3600
```

Worker 复用 `apps/api/.env`（`WEARMIND_ENV_FILE` 可覆盖；**环境变量始终最优先**）。
不复用 `get_settings()` 的默认行为：它的 `env_file=".env"` 相对 CWD，Worker 从仓库根
启动时会读到不存在的文件，于是 `DATABASE_URL` 变空，人只会以为"环境没配好"。

## 8. 验证

### 8.1 测试（`apps/api/tests/test_worker_cleanup.py`、`test_worker_cli.py`，共 43 项）

- dry-run 无副作用（计数正确、行/文件/墓碑/执行记录全不变）
- 到期边界：草稿 `expires_at <= now` 闭区间；凭据保留期 `created_at < cutoff` 严格小于
- 保留规则：过期但有反馈→留；超过保留期→删（反馈一起走）
- 重复执行幂等（第二次全 0）
- 双 Worker 争用（第二个 `pg_try_advisory_lock` 返回 false；释放后可再拿）
- 文件删除失败：`attempts=1`、`pending`、退避前移、`last_error_class=PermissionError`；
  退避期内不重试；到点重试成功
- 重试用完 → `dead`，之后不再被选中
- 提交结果未知（真实提交后再抛 `OperationalError`）：`partial`、文件一个没删、墓碑在；
  下一轮删掉
- 中断恢复：条数上限截断后 `partial` + 墓碑保留，下一轮做完
- 停止信号：做完当前一条即 `stopped`，未完成的那条仍有墓碑，下一轮补完
- 不删未过期草稿、不删正式衣物图片（即使有指向它的墓碑）、不删别的用户的未过期数据
- 路径穿越：`path_for` 拒绝非法键；数据库 CHECK 拒绝把路径写进队列
- 接口侧删行与写墓碑同事务；上传路径删文件后清墓碑
- 日志不含文件名、完整路径、用户名

### 8.2 隔离环境实测（schema `wm_p12` + `var/e2e/p12_uploads`，不碰 `public` 与 `var/uploads`）

| 步骤 | 结果 |
|---|---|
| 迁移 `upgrade → downgrade -1 → upgrade` | 两次 upgrade 都到 `b7e4c2a9d1f6`；回滚后两张表消失 |
| seed | 草稿 6（过期 4）、正式图片 1、凭据 4、反馈 2、墓碑 1、磁盘文件 7 |
| `run --dry-run` | `rows_expired=4`、`files_due=1`、`receipts_due=3`；计数前后完全一致，`worker_runs=0` |
| 限量运行（`BATCH_SIZE=1 MAX_ITEMS=1`） | `rows_deleted=1`、`files_deleted=0`（预算用完）、`receipts=1`、`feedback=1`、墓碑 2 条 |
| 完整运行 | `rows_deleted=3`、`files_deleted=5`、`receipts_deleted=2`；剩草稿 2（未过期）、文件 3（2 + 正式图片）、凭据 1（有反馈） |
| 再跑一次 | 两个任务全 0，`status=ok` |
| 另一个进程持有咨询锁 | 本轮跳过、退出码 0、没有新增执行记录 |
| 另一个进程打开着某个待删文件 | `files_retry=1`；文件仍在，墓碑 `pending/attempts=1/OSError`，`next_attempt_at` 已前移 |
| 释放文件后重试 | `files_deleted=1`，文件消失，墓碑清零 |

### 8.3 全量回归

`uv run pytest -o addopts="" -q`：**987 passed, 1 skipped**（skip 是既有的
Windows 权限位用例），`uv run ruff check apps/api apps/worker` 通过。

## 9. 已知限制与剩余风险

1. **孤儿文件仍然不会被清理**：没有墓碑的历史孤儿（例如本轮之前删行失败留下的文件、
   写到一半的 `.tmp-*`）会一直占磁盘。这是刻意的取舍 —— 用目录扫描换来的"更干净"
   无法证明"这些文件确实没人要"。
2. `dead` 的墓碑只会在日志/`counts.files_dead` 里出现，**没有告警**。运维要看
   `status` 或按 `state='dead'` 查表；本轮没有接告警通道（也不该由清理任务自己发通知）。
3. 咨询锁是**实例级**的：将来要是分库/分片，锁键必须跟着数据分片走，否则不同库的
   Worker 会互相视而不见。
4. `receipts` 任务删的是**全局**数据。它不越权读用户内容（只按时间与"有无反馈"判断），
   但"跨用户批量删除"这件事本身需要一个可信的运行环境：谁能启动 Worker，谁就能
   清空全库的过期凭据。部署时按运维身份控制启动权限。
5. 单轮耗时上限是**协作式**的：一批 100 行的删除、或一次卡住的 `unlink`，不会被强行打断。
6. `worker_runs` 只增不删，本阶段没有自身的保留策略。量级是"每任务每轮一行"
   （每天 288 行 / 5 分钟一轮），先观察再决定。
7. 文件删除的失败类别来自 `type(exc).__name__`，在某些 Windows 错误上会退化成
   `OSError`（实测共享冲突即如此），不足以区分具体原因 —— 这是"不记消息"的代价。
8. 迁移已应用到本机开发库（纯增量两张新表）。真实数据的清理只在隔离 schema 验证过，
   **没有**对开发库执行过清理运行。
