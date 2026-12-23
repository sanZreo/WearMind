# 维护手册（受控试用 · 单机 Compose）

> 适用对象：当前 `wearmind-p16` 试用栈（入口 **https://app.localhost:18443**，HTTP 18080 仅跳转）。
> 所有命令都先在 `cd /e/WearMind` 下执行；`$COMPOSE` 是下面这一行，**不是**默认的
> `docker compose -f deploy/compose.yaml`（那套走 80/443，与当前环境不同）。

```bash
COMPOSE='docker compose -p wearmind-p16 -f deploy/compose.yaml \
  -f var/e2e/p16/compose.override.yaml --env-file var/e2e/p16/env'
```

## 1. 启动 / 停止 / 健康

```bash
# 启动（顺序：db → [迁移] → api/web/worker）
$COMPOSE up -d db
$COMPOSE run --rm migrate          # 迁移版本变化时必须先跑（当前 head 见下）
$COMPOSE up -d api web worker
$COMPOSE ps                        # 期望 api/web/worker/db 均 healthy

# 停止（保留数据与卷）
$COMPOSE stop api web worker       # 停业务，数据库与代理仍在
$COMPOSE stop                      # 全停（含 db / proxy）
# 绝不使用：down -v（会删 db_data / uploads / exports）
```

迁移版本以 `alembic heads` 为准（Phase 19 是 `c19e5a7b4d21`，Phase 20 起是
`f4a9c2e71b63`）。`migrate` 只改结构，**不会**恢复已删除的数据。

健康检查（三项都要看）：

```bash
curl -sk -o /dev/null -w '%{http_code}\n' https://app.localhost:18443/health/ready   # 200
curl -sk https://app.localhost:18443/api/v1/auth/capabilities                       # 两个 false
$COMPOSE exec -T worker python -m wearmind_worker status --check --limit 10          # 退出码 0
```

## 2. Worker 异常

先看日志与状态，不要重启了事：

```bash
$COMPOSE logs --tail=100 worker
$COMPOSE exec -T worker python -m wearmind_worker status --limit 10
```

- `status --check` 返回 **3**：有 `dead` 墓碑、某任务最近一次 `failed`，或卷使用率
  达到 `WORKER_DISK_WARN_PERCENT`（默认 85%）。`dead` = 文件重试次数用完
  （`WORKER_FILE_MAX_ATTEMPTS`），**不会自愈**；先确认磁盘与权限，再决定是否人工
  处理 —— 不要直接删库里的墓碑行。
- 输出的 `disk_uploads=` / `disk_exports=` 是各卷所在文件系统的已用百分比；
  目录不存在时整项省略（在容器外跑 `status` 时属正常）。
- 只想看"下一轮会做什么"：`$COMPOSE exec -T worker python -m wearmind_worker run --dry-run`。
- 删除链路需要临时停：`ACCOUNT_DELETION_ENABLED=false $COMPOSE up -d api worker`
  （已受理任务原样保留；详见 `docs/design/phase19-data-lifecycle.md` §10）。

## 3. 磁盘容量

```bash
docker system df -v                         # 镜像 / 卷 / 构建缓存各占多少
$COMPOSE exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c \
  "select pg_size_pretty(pg_database_size(current_database()))"'
$COMPOSE exec -T api sh -c 'du -sh /data/uploads /data/exports; df -h /data'
```

- 容器日志已按 `max-size=10m`、`max-file=5` 轮转（每服务上限约 50 MiB），不需要额外清理。
- `exports` 有 TTL（默认 24h），过期由 Worker 删行删文件；**不要**手工删卷里的文件，
  否则数据库行与文件会不一致。
- 会话与一次性令牌也由 Worker 的 `maintenance` 任务按保留期清理（见 §8）。
- 告警线已内置：`status --check` 在任一私有卷使用率达到
  `WORKER_DISK_WARN_PERCENT`（默认 85%）时返回 3。它只告警，**不自动删任何东西**。

## 4. 备份（范围 / 保留 / 恢复）

**范围（三份，缺一不可）**

| 对象 | 内容 | 命令 |
|---|---|---|
| 数据库 | 全部业务数据（含导出/删除任务与审计） | §4.1 |
| `uploads` 卷 | 衣物图片、草稿图（可能有孤儿文件） | §4.2 |
| `exports` 卷 | 尚未过期的导出 JSON（可重建，但含用户数据） | §4.2 |

**主密钥不在以上任何一份里**（见 §5）。

`scripts/backup.sh` 能把「库 + uploads（+ 可选 exports）」一次做完，并生成带
sha256 的 MANIFEST；它要求本机有 `pg_dump` 且 DSN 可达。当前 Compose **不发布**
数据库端口，所以在试用栈里仍用下面 §4.1 / §4.2 的容器内命令；脚本用于运维机直连
或迁移前的整机备份。两种方式的范围必须一致 —— 用脚本时若也要 exports，显式设
`EXPORT_DIR`，否则 MANIFEST 会写 `exports_file=skipped`。

### 4.1 数据库

```bash
mkdir -p var/backup; STAMP=$(date -u +%Y%m%dT%H%M%SZ)
$COMPOSE exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -F c -f /tmp/wm.dump'
docker cp wearmind-p16-db-1:/tmp/wm.dump "var/backup/db-$STAMP.dump"
$COMPOSE exec -T db rm -f /tmp/wm.dump
```

### 4.2 私有卷

```bash
docker run --rm -v wearmind-p16_uploads:/src:ro -v "$PWD/var/backup:/out" alpine \
  tar czf "/out/uploads-$STAMP.tgz" -C /src .
docker run --rm -v wearmind-p16_exports:/src:ro -v "$PWD/var/backup:/out" alpine \
  tar czf "/out/exports-$STAMP.tgz" -C /src .
```

**保留期**：由运维策略决定，本仓库**不自动删除任何备份**。建议基线：每日一份保留 7 天、
每月一份保留 6 个月；删除旧备份必须逐文件确认路径与时间，禁止按通配符批量删。

### 4.3 恢复（先恢复到一个新环境）

1. `pg_restore` 到**新库或新 schema**，先不要覆盖现有库。
2. 在新环境解包两个卷（解包前确认目标卷名，清空动作只针对新卷）。
3. 起一套临时 api/web，验证：登录、衣物列表、打开一张图、一次推荐、历史、导出。
4. 确认无误后再决定是否切换；**覆盖现有数据必须单独授权**。

`exports` 卷可以不恢复：里面的文件 24h 过期、内容可由用户重新导出；只恢复数据库
不会让已过期的导出"复活"（行与文件仍由 Worker 按 TTL 清理）。反过来，只恢复文件
不恢复行也没有意义 —— 下载接口按行授权。

```bash
# 示例：恢复数据库（目标为空库）
$COMPOSE exec -T db sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner' \
  < var/backup/db-<STAMP>.dump
```

## 5. 主密钥（独立管理）

- `MODEL_KEY_MASTER_SECRET` 只在 `var/e2e/p16/env`（或部署环境的变量源）里，**不读取、不回显**。
- 备份时**单独**存放（密码管理器/离线介质），**禁止**与数据库 dump 或卷归档打包在一起：
  两者同时拿到 = 能解密所有用户的个人 API Key。
- 换值 = 所有已存的个人 Key 永久解不开，用户只能重填；恢复数据库但丢了主密钥，
  个人模型配置等于作废。
- 本轮只核对注入方式（compose `environment` 插值）与稳定性（未变更），未读取其值。

## 6. 邮件关闭时的账号恢复

当前 `MAIL_BACKEND=disabled`：**没有自助找回密码**，服务端也不生成令牌。

**忘记密码且没有已登录设备**：管理员用 CLI 离线重置（校验新口令策略 → 改密 →
撤销该用户全部会话 → 写 `admin_audit_log`，`action=user.reset_password, actor=cli`）：

```bash
# 新口令两次输入、不回显；脚本不打印口令，请通过你自己的渠道交给对方
uv run python scripts/admin_cli.py reset-password --email <用户邮箱> --yes
# 或按 public_id：reset-password --public-id <uuid> --yes
```

- 只对本地密码账号有效；开发身份/第三方身份会以 `admin_operation_conflict` 拒绝。
- 重置后该用户所有设备立即下线（会话 `revoked_reason=password_reset`），需用新口令重新登录。
- 用户仍能在已登录设备上操作时，也可到「设置 → 修改密码」用**当前密码**改密（只踢其它设备）。
- 不要直接改 `auth_identities.secret_hash`：那会产生一次无审计的凭据变更。
- 仍建议接入 SMTP 后走自助找回（需要单独授权与发件域名配置）。
- **容器部署**：把 `uv run python scripts/admin_cli.py ...` 换成
  `docker compose exec -it api python scripts/admin_cli.py ...`（`-it` 用于交互输入新口令）。

## 7. 管理员交接

```bash
# 1) 先确认现有管理员（有效数量必须 ≥ 1）
uv run python scripts/admin_cli.py list-admins

# 2) 把新管理员提上来（按邮箱或 public_id）
uv run python scripts/admin_cli.py grant --email <新管理员邮箱>

# 3) 让对方登录验证 /admin 可见，再撤销旧管理员
uv run python scripts/admin_cli.py revoke --email <旧管理员邮箱>
```

- `revoke` 不允许撤掉**最后一个**有效管理员；删号同样受此保护（409）。
- 交接期间不要同时做删号或改注册开关；先完成交接，再变更策略。
- 管理写操作都需要再次输入本人密码并写审计；审计保留 `ADMIN_AUDIT_RETENTION_DAYS`（默认 180 天）。

## 8. 过期会话与一次性令牌

`sessions` / `auth_tokens` 过去只增不减（Phase 20 盘点发现）。现在由 Worker 的
`maintenance` 任务在每轮清理中按保留期分批删除：

| 表 | 判据 | 配置 |
|---|---|---|
| `sessions` | `absolute_expires_at <= now - N 天` | `SESSION_RETENTION_DAYS`（默认 7） |
| `auth_tokens` | `expires_at <= now - N 天` | `AUTH_TOKEN_RETENTION_DAYS`（默认 7） |

- 只删**已越过绝对到期**的会话。已撤销 / 空闲过期的行仍保留 `revoked_reason` 与
  `last_seen_at` —— 那是回答"这个用户为什么被登出"的唯一线索。
- 每批 `WORKER_BATCH_SIZE` 条、每轮上限 `WORKER_MAX_ITEMS_PER_RUN`；跑不完的
  下一轮继续，不会一次锁住整表。
- 看效果：`$COMPOSE exec -T worker python -m wearmind_worker status --limit 5`，
  `maintenance` 行的 `counts` 里是 `sessions_deleted` / `tokens_deleted`。
- **不要**手工 `DELETE FROM sessions`：批量删会长时间锁表，而且绕过了保留期判断。
- 两个保留期都不接受 0（配置校验会拒绝）：刚失效就删等于毁掉排障证据。

## 9. 依赖与镜像审计

仓库里已有脚本，**离线部分**可直接跑：

```bash
sh scripts/audit_dependencies.sh          # 只读锁文件与依赖树，不联网
sh scripts/audit_dependencies.sh --print  # 打印含联网的全部命令
```

联网部分（`pip-audit` / `npm audit` / 镜像扫描）会访问 PyPI、npm registry 与
容器镜像仓库，**必须先获得一次集中授权**再执行；不要在排查故障时顺手跑。
审计报告写到 `var/audit/`（已被 `.gitignore` 排除），结论按"可利用性 × 暴露面"
分级，不要把所有扫描提示都当发布阻塞。
