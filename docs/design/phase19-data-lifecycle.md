# Phase 19：个人数据管理与账号恢复

> 状态：**代码与隔离验证完成，未迁移试用库、未重建运行容器、未提交**。
> 真实邮件通道与真实账号删除均未启用。
>
> 启用前修正（2026-11-13）：镜像预创建 `/data/exports` 并在**全新命名卷**上验证
> 非 root 写入/下载/清理；`MAIL_BACKEND=disabled` 时用 `/auth/capabilities` 控制入口、
> 页面明确"暂未开放"且不生成令牌；补 `ACCOUNT_DELETION_ENABLED` 开关与
> 回退/降级的数据不可恢复说明（§9、§10）。

## 1. 边界

本阶段只做三件事：**本人导出**、**本人删号**、**找回密码/验证邮箱的令牌闭环**。
不做：MFA、管理员代删、跨用户数据查看、真实 SMTP、备份恢复演练、开放注册承诺。

## 2. 数据模型（迁移 `c19e5a7b4d21`）

| 表 | 用途 | 关键约束 |
|---|---|---|
| `data_export_jobs` | 一份导出的元信息 | 随机文件键 `^[0-9a-f]{32}\.json$`、`expires_at`、失败也留行 |
| `account_deletion_jobs` | 已受理的删号 | **不对 `users` 建外键**（用户行删掉后记录仍在）；`user_id` 唯一 |
| `auth_tokens` | 一次性令牌 | `token_hash` 32 字节唯一；`consumed_at` 单次消费 |

同一条迁移还扩展了若干处 CHECK：`users.status`（`deletion_pending`）、
`cleanup_tombstones.kind`（`item_image` / `export_file`）、
`sessions.revoked_reason`（`password_reset` / `account_deletion`）、
`worker_runs.task`（`exports` / `account_deletions`），以及
`admin_audit_log.action`（`account.delete`）。

## 3. 导出

- 端点：`POST /me/export`、`GET /me/export/latest`、`GET /me/export/{id}/download`。
- 门：`Origin` + 有效会话 + CSRF + **近期密码确认** + 每用户每小时 `EXPORT_RATE_PER_HOUR`。
- 内容：账号信息（含本人邮箱）、显式偏好、衣物清单（`has_image` 布尔）、
  穿搭历史、推荐反馈、个人模型的非秘密元信息。
- 明确排除：**图片文件**、密码哈希、会话/令牌、API Key 明文与密文、主密钥、
  管理审计、他人数据。文件里的 `scope.excluded` 会把这条边界写清楚。
- 预算：条数（衣物/穿搭/反馈）、字节数、总耗时，任一超限**整份失败**
  （`413 export_too_large`，不产生半截文件）。
- 存储：独立私有目录（`EXPORT_DIR`，与 `UPLOAD_DIR` 不同根），随机键、`0600`、
  原子落盘；**不在静态目录**，下载必须经授权接口，响应 `no-store`。
- 目录权限：镜像里**预创建** `/data/uploads` 与 `/data/exports`，`chown 10001:10001`
  且 `chmod 0700`。命名卷首次挂载到"镜像中不存在的路径"时，Docker 会建一个
  `root:root` 的目录 —— 容器以 uid 10001 运行，`POST /me/export` 会在 `open()` 处
  EACCES，Worker 删导出文件也会失败。不靠 `chmod 777`：权限由"属主一致"解决，
  容器仍保持只读根文件系统、`cap_drop: ALL`。
- 有效期 `EXPORT_TTL_HOURS`（默认 24h）：过期下载 `410`，Worker 删行删文件。
- 文件名固定 `wearmind-export-<UTC 时间>.json`，不含路径、邮箱或用户标识。

## 4. 删号

受理（`POST /me/deletion`）：

1. 密码确认（403，不触发任何状态变更）；
2. 取 `ADMIN_LOCK_KEY` 咨询锁并**在锁内重读**用户；
3. 若是**最后一个有效管理员** → `409`，并写一条 `account.delete` + `denied`
   审计（只记 public_id 快照）；
4. 同一事务：`status=deletion_pending`、`deletion_requested_at=now`、
   撤销**全部**会话、创建 `account_deletion_jobs`（pending）；
5. 提交后淘汰该用户个人模型的进程内客户端缓存（**不发任何请求、不碰 Key**）。

**受理开关** `ACCOUNT_DELETION_ENABLED`（默认 `true`）：置 `false` 时
`POST /me/deletion` 在密码确认**之前**返回 `503 deletion_paused`，Worker 整体跳过
`account_deletions`（不取行、不加锁、不写墓碑、不记 `worker_runs`）。
它只停"新受理"与"后续处理"：**已受理的任务不取消、不改写**，账号仍是
`deletion_pending`（已锁定、无法登录）；重新打开后这些任务会继续执行。
回退流程用它把删除停下来评估，而不是停掉整个 API。

执行（Worker `account_deletions`）：

1. 取到期的 pending 任务，`FOR UPDATE`；
2. 收集 `item_images` / `draft_images` / `data_export_jobs` 的存储键；
3. **同一事务**写三类墓碑（`item_image` / `draft_image` / `export_file`）+
   写 `account.delete` + `ok` 审计 + 删除 `users` 行（业务表由外键 CASCADE）+
   标任务 completed；
4. 提交后才按墓碑删文件；失败按退避重试，账号保持锁定、数据保持完整；
5. **提交结果未知时一个文件都不删**，下一轮按已提交状态继续。

审计只保留：操作者/目标 `public_id` 快照、动作、结果、时间（按
`ADMIN_AUDIT_RETENTION_DAYS`，默认 180 天清理）；
不含邮箱、衣物、图片、偏好、Key 或任何业务内容。用户行删除后外键置空，
快照仍可读。

## 5. 找回密码 / 邮箱验证

- 端点：`POST /auth/password-reset/request|confirm`、
  `POST /auth/email/verify/request|confirm`。
- 令牌：`secrets.token_urlsafe(32)`；库内只存 SHA-256 的 32 字节；
  重置 30 分钟、验证 24 小时；消费用单条
  `UPDATE ... WHERE consumed_at IS NULL AND expires_at > now RETURNING user_id`，
  并发下只有一个成功。
- 防枚举：申请类端点无论邮箱是否存在、邮件是否发送成功，统一 `202 accepted`；
  确认类端点对无效/过期/重放/用途不符统一 `400 invalid_token`。
- 限流：每 IP 与每邮箱各 `PASSWORD_RESET_REQUESTS_PER_HOUR`（默认 5/小时）。
- 重置成功撤销**全部**会话（`revoked_reason=password_reset`）。
- 令牌绑定用户行本身；接口没有"目标用户"参数，伪造目标无处可传。

邮件通道：

| 配置 | 行为 |
|---|---|
| `MAIL_BACKEND=disabled`（默认/生产唯一允许） | 不发信；`GET /auth/capabilities` 报 `false`；申请仍 202 且**一行令牌都不写**；已登录的"验证邮箱"返回 503 |
| `MAIL_BACKEND=fake`（仅开发/演练） | 写本机 outbox（0o600），供测试读取令牌；能力字段为 `true` |

**能力字段**：`GET /auth/capabilities` 返回
`{"password_reset": bool, "email_verification": bool}`，公开、无账号信息、无配置值、
`Cache-Control: no-store`。它只表达"这个部署现在能不能真的把信送到"：

- 申请端点按防枚举要求对"邮箱存在/不存在"返回**逐字段相同**的 202，客户端无法
  从响应判断信有没有发出去；没有能力字段，界面只能猜。
- `disabled` 时服务端不查身份、不写 `auth_tokens`、不做一次 Argon2 —— 生成再作废
  的令牌既无用，也会在库表里留下"这个邮箱存在"的痕迹。
- 判断放在 `Settings.mail_delivery_enabled`：`fake` **且**非生产才为 true。
  生产即使被绕过校验塞进 fake，`build_mailer` 也只给 `DisabledMailer`（第二道保险）。

配置校验器在 `APP_ENV=production` 时**拒绝 fake**。真实 SMTP 需要另行授权：
供应商、发件域名（SPF/DKIM/DMARC）、额度与费用、退信处理都尚未接入。

## 6. 界面

- 设置页「我的数据」：导出（密码确认、状态、下载、失败重试）与删号
  （范围、不可恢复、备份保留限制、字面量确认 + 勾选 + 密码）。
- 删号受理后文案只说"已受理、账号已锁定、后台清理中"，不写"已删除"；
  随后退出登录、清理本地存储并跳回登录页。
- 登录页的「忘记密码？」入口由能力字段控制（`lib/capabilities.ts`）：
  - 可用 → 显示链接；
  - 不可用 → 不显示链接，改为一句话"密码找回暂未开放，请联系管理员"；
  - 未知（请求失败）→ 不显示入口。**不把"问不到"当成"可用"**，否则会退回
    "显示已发送"的老问题。
- `/forgot-password`：不可用时只显示"密码找回暂未开放，请联系管理员"与返回登录，
  **不渲染发送表单、不出现"已发送/如果这个邮箱已注册"文案**；未知时提示
  "暂时无法确认，请联系管理员"。可用时才显示统一受理文案与令牌/新密码表单。

## 7. 验证结果

- `tests/test_data_lifecycle.py` **25 条**：导出内容/秘密排除/越权 404/
  过期 410/超预算整份失败/最后管理员（含 denied 审计）/受理即锁定并撤会话/
  字面量确认/Worker 删行删文件与审计/提交未知不删文件/过期导出清理/
  统一受理与仅存摘要/单次使用与全量撤会话/过期/跨用户绑定/邮件失败作废/邮箱验证/
  生产拒绝 fake/导出限流；本轮新增 5 条 —— 关闭时能力字段为 false 且**零令牌**、
  开启时（fake）为 true、生产强制 fake 仍报不可用、删号开关只停新受理且不动
  已受理任务、Worker 关闭时整体跳过并在恢复后继续。
  另有 2 条 `test_deployment_config.py` 静态断言守住"镜像预创建 /data/exports"
  与"api/worker 只读根 + 挂 exports 卷"。
- 隔离浏览器（`wm_p19` schema + 本机 API 8018 + 生产前端镜像）**13/13**：
  登录 → 导出并下载（断言无图片、无密钥字段、文件名无路径）→ 忘记密码（Fake outbox
  取令牌）→ 重置 → 新密码登录 → 删号受理 → 跳登录页且本地存储为空；无脚本错误、
  零外发请求。
- 页面能力验证（本机 API 8019 + `next start` 3019）**7/7 + 7/7**：
  `MAIL_BACKEND=disabled` 时登录页无「忘记密码？」链接、写明"暂未开放，请联系管理员"，
  找回密码页无表单、无"已发送"文案；切到 `fake` 后入口与表单出现、无残留文案。
- **全新命名卷权限验证**（真实镜像 `wearmind/api:verify-p19`，`--read-only`
  `--cap-drop ALL` `no-new-privileges`）：非 root（uid 10001）在 `/data/exports`
  写入 0600 文件 → 读回 → `ExportStorage.delete` 删除 → 上传目录写删，全部通过；
  第二个容器复用同一卷再跑一遍同样通过；根文件系统写操作被拒（证明"能写"来自卷）。
  对照实验：旧镜像在同一新卷上目录为 `root:root 0755`，写入 `PermissionError` ——
  说明这个修复针对的是真实缺口，不是纸面配置。
- **全新卷上的端到端闭环**（临时网络 + 临时 PostgreSQL + 新卷，结束后全部删除）：
  临时库迁移到 `c19e5a7b4d21` → API（非 root、只读根）就绪 → 注册 → `POST /me/export`
  → `GET /me/export/{id}/download` 200 且内容为本人导出 → 卷上文件属主 10001/0600
  → 把任务改成过期 → Worker `--tasks exports`：`files_deleted=1, rows_deleted=1`、
  卷清空、行清零、墓碑 drain 干净。
- 随后用 Worker 对同一 schema 执行 `account_deletions`：用户/身份/会话/衣物/
  导出任务全部删除，导出文件删除，任务 `completed`、审计 `account.delete ok`。
- `ruff`、`tsc`、`eslint`、前端生产构建见交付报告。

## 8. 已知限制

1. **没有真实邮件通道**：生产 `MAIL_BACKEND=disabled`，找回密码入口显示
   "暂未开放，请联系管理员"，服务端不生成令牌。用户仍登录在某个设备上时可在
   「设置 → 修改密码」用旧密码改密；**忘记密码且无已登录设备时，本版本没有受支持的
   重置入口**（管理员 CLI 没有该命令，也不要直接改库）。处置与后续计划见
   `docs/ops/maintenance.md` §6。
2. 导出**同步生成**，没有队列；大账号会受条数/字节/耗时预算限制而整份失败。
3. 没有 MFA；最后一个管理员的保护只覆盖"本人删号"，管理员交接仍靠现有 CLI。
4. 限流、导出与 Worker 互斥都是单实例语义；多实例部署需外部共享限流与调度。
5. 备份保留期没有系统内定义；界面只能提示"备份可能仍存在一段时间"，
   具体以运维备份策略为准。
6. 删除任务没有管理端查询页；失败原因只在 `account_deletion_jobs.last_error_class`
   与 Worker 日志里（只记类名）。
7. 删号开关关闭期间，已受理的账号保持锁定（不能登录）但数据不会被清理；
   "关掉开关"不等于"撤销删除"，撤销需要单独的数据处置决定。

## 9. 启用清单（本轮未执行，等待一次集中授权）

顺序不能换：**先备份，再构建，再用新镜像迁移，最后才换 api/web/worker**。
迁移失败时旧容器仍在跑旧代码，数据库也仍有备份可用。

```bash
cd /e/WearMind
COMPOSE='docker compose -p wearmind-p16 -f deploy/compose.yaml -f var/e2e/p16/compose.override.yaml --env-file var/e2e/p16/env'
mkdir -p var/backup
STAMP=$(date -u +%Y%m%dT%H%M%SZ)

# 1) 备份数据库与私有文件（**先做，且不要 down -v**）
#    先落容器内的文件再 docker cp：Windows 上把二进制 dump 直接重定向到宿主文件
#    有被文本模式改写字节的风险。
$COMPOSE exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -F c -f /tmp/p19.dump'
docker cp wearmind-p16-db-1:/tmp/p19.dump "var/backup/db-$STAMP.dump"
$COMPOSE exec -T db rm -f /tmp/p19.dump
docker run --rm -v wearmind-p16_uploads:/src:ro -v "$PWD/var/backup:/out" alpine \
  tar czf "/out/uploads-$STAMP.tgz" -C /src .
# exports 卷在本次启用时才会被创建；若已存在，同样 tar 一份

# 2) 给旧镜像打回滚标签，再构建新镜像（不启动）
docker tag wearmind/api:local wearmind/api:pre-p19 || true
docker tag wearmind/web:local wearmind/web:pre-p19 || true
$COMPOSE build api web worker

# 3) 用新镜像迁移 p16 容器数据库（不是宿主 alembic）
$COMPOSE run --rm migrate            # 到当前 head（Phase 19 时是 d6a2c9f4e813 -> c19e5a7b4d21）

# 4) 换 api/web/worker（保留卷与数据；严禁 down -v）
$COMPOSE up -d api web worker

# 5) 健康与能力检查（端口仍是 18443/18080）
$COMPOSE ps
curl -sk -o /dev/null -w '%{http_code}\n' https://app.localhost:18443/health/ready   # 200
$COMPOSE exec -T api    sh -c 'test -w /data/exports && echo api_exports=writable'
$COMPOSE exec -T worker sh -c 'test -w /data/exports && echo worker_exports=writable'
$COMPOSE exec -T api    sh -c 'ls -ln /data/exports | head -3'   # 属主 10001
curl -sk https://app.localhost:18443/api/v1/auth/capabilities    # 两个 false
```

**邮件**：保持 `MAIL_BACKEND=disabled`（默认）。此时找回密码入口显示"暂未开放，
请联系管理员"，服务端不写令牌。真实发信另需一次授权，届时补 SMTP 实现、发件域名
与退信处理；不要把 `fake` 带进生产。

**主密钥**：`MODEL_KEY_MASTER_SECRET` 保持 `var/e2e/p16/env` 里的现值，不重新生成、
不回显；它与数据库分开备份。

**卷**：`wearmind-p16_exports` 会在本次 `up` 时**首次创建**，属主从新镜像继承
（uid 10001、0700）。若某台机器上该卷是由旧镜像先建出来的（`root:root`），
唯一正确的处理是用一次性 root 容器改属主：

```bash
docker run --rm -u 0 -v wearmind-p16_exports:/data/exports wearmind/api:pre-p19 \
  chown 10001:10001 /data/exports      # 只改属主；不要 chmod 777
```

## 10. 回退与删除（数据不可恢复）

### 10.1 降级**不会**恢复已删除的数据

`alembic downgrade -1` 只改 schema：删掉 `data_export_jobs` / `account_deletion_jobs` /
`auth_tokens` 三张表、去掉 `users.deletion_requested_at`、把几处 CHECK 恢复成旧集合。
它**不会**把已经删掉的用户、衣物、图片、导出文件找回来 —— 那些是业务删除，不是
schema 变更；唯一可能的副本在**你自己的备份**里，且备份时点必须早于删除。

同理，"删号受理"之后即使立刻回退代码，账号也已经是 `deletion_pending`：
回退不会自动解封，除非显式改库（那等于伪造一次未授权的账号恢复）。

### 10.2 默认回退顺序（先停，再评估，最后才动 schema）

1. **停止受理新的删号**：让 `ACCOUNT_DELETION_ENABLED=false` 进入 api/worker 的
   容器环境，再重建这两个容器：

   ```bash
   ACCOUNT_DELETION_ENABLED=false $COMPOSE up -d api worker
   ```

   要长期保持，就把这一行写进 **compose 的变量源**：默认部署是 `deploy/.env`；
   p16 演练栈是 `var/e2e/p16/env`（它的 override 做了 `env_file: !reset`，容器只认
   `environment:` 的插值，写 `deploy/.env` 不会生效）。
   生效后 `POST /me/deletion` 返回 `503 deletion_paused`，Worker 不再处理
   `account_deletions`。**已受理的任务保持原状**：不取消、不改写、不标记完成；
   账号仍锁定。
2. **确认删除真的停了**：`$COMPOSE logs --tail=50 worker` 里应出现
   `task=account_deletions skipped reason=deletion_paused`；
   `$COMPOSE exec -T worker python -m wearmind_worker status --limit 5` 里
   该任务不再新增执行记录（旧记录仍在）。
3. **评估兼容性**：旧代码不认识新表与新状态 ——
   `users.status=deletion_pending` 的账号在旧版本里既不能登录也不会被清理；
   `auth_tokens` / `data_export_jobs` / `account_deletion_jobs` 三张表旧代码完全不碰。
   因此"回退镜像但保留新 schema"在读取上通常可行，但**删除任务会停在半路**。
4. **备份**：先 `pg_dump`，再对 `uploads` / `exports` 卷各做一份归档
   （步骤同 §9 第 1 步）。没有备份就不要做第 5 步。
5. **最后才决定**：修好向前走（推荐，回退镜像即可），或降级 schema。

### 10.3 降级的前置条件（不满足会直接失败）

旧 CHECK 重建时，任何"新值"行都会让 `ALTER TABLE ... ADD CONSTRAINT` 失败：

| 表 | 会挡住降级的行 |
|---|---|
| `users` | `status='deletion_pending'` |
| `sessions` | `revoked_reason in ('password_reset','account_deletion')` |
| `worker_runs` | `task in ('exports','account_deletions')` |
| `cleanup_tombstones` | `kind='export_file'`、键形如 `<32 hex>.json` |
| `admin_audit_log` | `action in ('account.delete','model_provider.create','model_provider.update')` |

这些行**不会被自动清理**。删除它们等于丢掉删除任务与审计线索，必须先明确记录
"哪些账号的删除被中止、它们的数据是否还在"。所以默认建议是**修好向前走**，
而不是降级。

### 10.4 不在试用库上演练

删除与降级都**不在当前试用库**上试跑：本轮的卷权限与端到端验证用的是自建临时网络、
临时 PostgreSQL 和全新卷（脚本退出即全部删除），导出清理也只删这些临时数据；
删号链路只跑在隔离 schema（`wm_p16_q`）的外层事务里，结束即回滚。
要演练降级，先复制一份数据库（`pg_dump` → 新库/新 schema）再在副本上做。
