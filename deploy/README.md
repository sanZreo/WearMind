# 部署（单机 · 受控试用）

一套方案：**Docker Compose**，五个容器 + 一个反向代理。不维护 systemd / k8s 的第二套。

```
浏览器 ──HTTPS──> proxy(Caddy) ──┬── /api/*、/health* ──> api(FastAPI, 1 worker)
                                 └── 其它 ─────────────> web(Next.js)

worker(清理任务) ──> db(PostgreSQL 17) + uploads 卷
```

`api` / `web` / `db` **都不发布端口**：唯一入口是代理的 80/443。
图片卷只挂给 `api` 与 `worker`，没有"静态目录直接下载"的路径。

## 0.1 当前受控试用环境（与本文的 80/443 不同）

本机正在运行的是**隔离项目**，不是本文默认的 `deploy/compose.yaml` 单文件部署：

```bash
COMPOSE='docker compose -p wearmind-p16 -f deploy/compose.yaml \
  -f var/e2e/p16/compose.override.yaml --env-file var/e2e/p16/env'
```

- 入口固定在 **https://app.localhost:18443**（HTTP 18080 仅作跳转），
  不是 80/443；override 还关闭了自动重启与 `env_file`，变量全部来自 `--env-file`。
- 已实测可用的命令只有：`build api web worker`、`run --rm migrate`、
  `up -d api web worker`、`ps`、`exec`、`logs`。迁移必须指向容器数据库。
- **不要**对这个项目执行 `down -v`：会连同 `db_data` / `uploads` / `exports` 一起删。
- 变量、备份与回退步骤见 `docs/design/phase19-data-lifecycle.md` §9–§10。

## 0. 前置

| 需要 | 说明 |
|---|---|
| Docker Engine 24+ / Docker Compose v2 | 本机验证时守护进程未启动，**镜像构建与运行未在本机验证**（见 `docs/design/phase14-deployment.md` 的未验证项） |
| 一个域名 + 可解析到本机 | 自动签发证书需要；本地演练可省（见文末） |
| 80/443 可达 | ACME 签发要求 80 端口可达 |
| 内存 | 单 API + 单 Worker + PG：建议 ≥ 2 GiB；`AUTH_HASH_CONCURRENCY=4` 已按 1.2 GiB 可用内存实测过 |

## 1. 第一次上线

```bash
cp deploy/.env.example deploy/.env
$EDITOR deploy/.env          # 填 SITE_ADDRESS / SITE_ORIGIN / POSTGRES_PASSWORD / DATABASE_URL
chmod 600 deploy/.env
```

> `deploy/.env` 同时是 compose 的插值源和容器内的应用配置。**不要**把它复制回
> 仓库、贴进聊天或写进文档。`SITE_ORIGIN` 必须与浏览器地址栏逐字一致：它同时是
> CORS 白名单和写操作的 `Origin` 校验表。

```bash
# 构建（需要联网拉基础镜像：python:3.13-slim / node:22-slim / postgres:17-alpine / caddy:2-alpine / uv）
docker compose -f deploy/compose.yaml build

# 迁移（**显式**执行；应用启动不会自动迁移）
docker compose -f deploy/compose.yaml run --rm migrate

# 启动
docker compose -f deploy/compose.yaml up -d

# 检查
docker compose -f deploy/compose.yaml ps
curl -fsS https://<你的域名>/health | head -c 400; echo
```

预期：`db` 与 `api` 显示 `healthy`；`/health` 里 `database.state` 是 `connected`，
`identity.auth_mode` 是 `unauthenticated`（没有开发身份），`llm.provider` 是 `fake`。

### 确认"只有一个 API 进程"

```bash
docker compose -f deploy/compose.yaml exec api python -c \
  "import glob;print(sum(1 for p in glob.glob('/proc/[0-9]*/cmdline') if b'uvicorn' in open(p,'rb').read()))"
```

必须输出 `1`。多进程下进程内限流与进行中的工作流会各自为政（见
`app/services/rate_limit.py` 的表格）；`WEB_CONCURRENCY>1` 时应用会**拒绝启动**，
但 `--workers` 是命令行参数，应用看不见 —— 所以这一项要靠命令核实。

## 2. 监控与日志

| 看什么 | 怎么看 |
|---|---|
| 进程与依赖 | `docker compose ps`（healthcheck：`/health/ready`） |
| API 日志 | `docker compose logs -f api`（JSON，一行一条；`request_id` 可用于串联） |
| 代理日志 | `docker compose logs -f proxy`（JSON） |
| Worker 最近执行 | `docker compose exec worker python -m wearmind_worker status --limit 10` |
| Worker 是否健康 | `docker compose exec worker python -m wearmind_worker status --check`（`dead` 墓碑 > 0 或最近一次失败 → 退出码 **3**） |
| 管理员运维（建号/重置口令） | `docker compose exec -it api python scripts/admin_cli.py --help`（`reset-password` 详见 `docs/ops/maintenance.md` §6） |

- 日志轮转在 compose 里固定为 `json-file` + `max-size=10m` + `max-file=5`
  （每服务约 50 MiB 上限）。**不要**改成无上限：一个反复报错的接口能在几小时内写满磁盘。
- Worker 的 healthcheck 就是 `status --check`，所以 `docker compose ps` 里
  `worker (unhealthy)` 等价于"有文件删不掉"或"上一轮失败"。接外部告警时读这个退出码即可，
  不需要额外的 HTTP 端点（项目**没有**公开管理端点）。
- `worker_runs` 保留 30 天（`WORKER_RUN_RETENTION_DAYS`），由 Worker 自己清。
  它是观测数据，清理不会动任何用户数据。

## 3. 备份

包含**三部分**：数据库 + 私有图片 + 个人数据导出文件。缺一部分都可能让"恢复"变成半份。

```bash
mkdir -p backups
STAMP=$(date -u +%Y%m%dT%H%M%SZ)

# 数据库（自定义格式，可 pg_restore 选择性恢复）
docker compose -f deploy/compose.yaml exec -T db \
  pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc > "backups/db-$STAMP.dump"

# 图片卷（保留 uploads/ 这一层目录名）
docker run --rm -v wearmind_uploads:/data -v "$PWD/backups":/backup alpine \
  tar czf "/backup/uploads-$STAMP.tar.gz" -C /data uploads

# 导出文件卷（Phase 19；卷不存在时这条会失败，说明还没有导出过）
docker run --rm -v wearmind_exports:/data -v "$PWD/backups":/backup alpine \
  tar czf "/backup/exports-$STAMP.tar.gz" -C /data exports
```

非容器环境（或本机演练）用 `scripts/backup.sh`：

```bash
DATABASE_URL=... UPLOAD_DIR=/path/to/uploads EXPORT_DIR=/path/to/exports \
  PG_DUMP=/path/to/pg_dump sh scripts/backup.sh backups
```

`EXPORT_DIR` 可省略：导出文件有 TTL（默认 24h）、内容可由用户重新导出，
所以脚本把它当**可选**项；省略时 MANIFEST 会明确写 `exports_file=skipped`，
不会让人误以为"备过了"。

### 一致性窗口

备份是"先库、后文件"，中间有**秒级**窗口：

- 库里有行、文件还没打包 → 恢复后这张图读不到（404）。
- 文件已打包、行还没写 → 恢复后多一个孤儿文件（不占任何接口的返回值）。

两者都不会造成越权或数据损坏。要彻底消除窗口只能停写后备份（维护模式），本轮不做。

## 4. 恢复

恢复到**另一套环境**（不要在原地覆盖，除非你已确认要丢弃现状）：

```bash
# 1) 只起数据库
docker compose -f deploy/compose.yaml up -d db
docker compose -f deploy/compose.yaml exec -T db \
  pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner < backups/db-....dump

# 2) 恢复图片卷（先清空旧内容，再解包）
docker run --rm -v wearmind_uploads:/data -v "$PWD/backups":/backup alpine \
  sh -c 'rm -rf /data/uploads && tar xzf /backup/uploads-....tar.gz -C /data'

# 3) 起应用
docker compose -f deploy/compose.yaml up -d
curl -fsS https://<域名>/health
```

**恢复后必须做业务验证，不只是比行数**（见 `docs/design/phase14-deployment.md` 的演练记录）：
登录一次、列出衣物、打开一张图、生成一次推荐、看一眼穿搭记录。

## 5. 升级与回滚

```bash
git pull                      # 仅在你确认要升级的提交上
docker compose -f deploy/compose.yaml build
docker compose -f deploy/compose.yaml run --rm migrate   # 先迁移
docker compose -f deploy/compose.yaml up -d              # 再切流量
```

- **迁移失败**：PostgreSQL 支持事务性 DDL，失败的那条迁移整体回滚，数据库保持迁移前状态；
  此时**不要**启动新版本，旧容器可以继续服务。
- **应用回退**：把镜像 tag 换成上一版（`image: wearmind/api:<上一版>`）再 `up -d`。
  若新版本已经跑过不可逆迁移（例如删列），回退旧镜像会因列缺失而报错 —— 这类迁移必须
  先备份、并在维护窗口内执行。当前所有迁移都是**增量**（只加表 / 加约束），可 `downgrade`。
- `down -v` 会删卷，等于删库与图片：**不要**在未经确认的情况下用。
- **删号/导出（Phase 19）相关的回退**：默认先停受理与删除任务——
  `ACCOUNT_DELETION_ENABLED=false docker compose -f deploy/compose.yaml up -d api worker`
  （要长期保持就把它写进对应的变量源），确认已受理任务原样保留、
  备份数据库与私有卷之后再决定修好向前走还是降级。
  数据库降级**不会**恢复已经删除的账号、图片或导出文件。
  完整步骤与降级前置条件见 `docs/design/phase19-data-lifecycle.md` §10。

## 6. 本地演练（无域名）

没有域名时 Caddy 无法签发证书，可改用内部 CA：

1. `deploy/.env`：`SITE_ADDRESS=localhost`、`SITE_ORIGIN=https://localhost`、
   `DATABASE_URL` 指向本地库。
2. `deploy/Caddyfile` 的站点块里加一行 `tls internal`（仅本地）。
3. 访问 `https://localhost`，浏览器会提示证书不受信任（内部 CA 签发）。

不要把这个改动带到正式环境：`tls internal` 签发的证书对外部客户端不可信。

## 7. 安全边界（这套 compose 已经做了什么）

- 只暴露 80/443；数据库、API、前端都不发布端口。
- 容器内非 root（uid 10001 / node），`cap_drop: ALL`，`no-new-privileges`。
- API 与 Worker 根文件系统只读，`/tmp` 用 tmpfs（上传的 multipart 临时文件）。
- 秘密只从 `deploy/.env` 注入；镜像里没有任何 `.env`（`.dockerignore` 排除了）。
- `TRUSTED_PROXIES` 与固定网段绑定；代理**覆盖**而不是追加 `X-Forwarded-For`，
  所以限流按真实客户端 IP 计，且该头无法被伪造。
- 应用侧的 `APP_ENV=production` 会强制：有 `DATABASE_URL`、`COOKIE_SECURE=true`、
  `CORS_ORIGINS` 是 https 公网地址、禁用开发身份、关闭 `/docs` 与 `/openapi.json`。
  任一项不满足就**启动失败**（不是降级运行）。

## 8. 访问限制（试用阶段必做）

试用阶段不能让互联网上任何人都能到注册接口。**优先用网络层限制**，不要依赖
"人工发账号"来兜底 —— 当前代码里**没有**注册开关，`/auth/register` 对任何能连上
服务的人开放（只有每 IP 每小时 5 次的限额）。

两种做法：

**A. VPN / 固定 IP（推荐）**

在 `deploy/Caddyfile` 的站点块顶部加一段允许列表（`remote_ip` 是 Caddy 2 内置匹配器）：

```
	@allowed remote_ip 10.8.0.0/24 203.0.113.7/32
	handle @allowed {
		# 原来的 handle 规则整体缩进进这里
	}
	handle {
		respond "forbidden" 403
	}
```

注意 `remote_ip` 用的是 **TCP 对端地址**（代理自己看到的来源），不是
`X-Forwarded-For`；如果 Caddy 前面还有一层云负载均衡，需要改成
`@allowed remote_ip forwarded <CIDR>`（Caddy 2.7+）。

**B. 只给受邀者账号，但把站点关在内网**：即整站只在内网/VPN 可达，注册仍开放，
但外部无法访问。

若要"公网可达 + 只有管理员能建号"，需要先在应用里加注册开关（属新增功能，
本轮未做）。

## 9. 已知不支持

- **多实例 / 多 API worker**：限流、进行中的推荐工作流都是进程内状态；Worker 的互斥
  依赖单库咨询锁。横向扩容前必须先做共享计数与跨实例工作流表。
- **自动伸缩、健康检查之外的编排**：没有探针以外的编排能力，也没有管理端点。
- **对象存储**：图片落本地卷；多机部署需要先换存储实现。
