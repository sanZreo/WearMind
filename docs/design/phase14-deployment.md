# Phase 14 — 单实例部署准备与隔离演练

日期：2026-11-01　范围：部署材料、配置失败即关、隔离演练、发布门槛

## 0. 结论摘要（先说清楚边界）

- 交付**一套**部署方案：`deploy/` 下的 Docker Compose（proxy + api + web + worker + db）。
  不维护 systemd / k8s 的第二套。
- 隔离演练在本机**真实执行**：21 项检查全部通过，包含"迁移 → 启动 → 注册 → 建衣物 →
  上传 → 推荐 → 保存 → Worker → 备份 → 恢复到另一环境 → 业务复验"。
- **没有构建过镜像、没有启动过容器**：本机 Docker CLI（29.7.2 / Compose v5.5.0）存在，
  但守护进程未运行；`docker compose config` 已通过（纯客户端解析），镜像构建需要先启动
  Docker Desktop 并联网拉取基础镜像 —— 按约定需要单独授权，本轮未做。
- 因此：**"部署已完成"不成立**，**"受控试用可用"同样不成立** —— 它取决于容器、
  代理与访问限制三项都验过（Phase 15 已把这条口径写进门槛表）。
  可以说的只有："部署材料备好、应用侧边界已实现并验证、容器内运行路径未验证"。
- **口径更正**：D20 已于 2026-10-26 裁决为**方案①（保持纯读）**，**不是**未决项；
  **①+ 未批准**（需要把过期记账移进清理任务，属另一件事）。上一轮把它写成"发布阻塞"
  是错的，见 §6 的门槛表。

## 1. 为什么选 Compose（以及为什么不选另外两套）

| 候选 | 结论 | 理由 |
|---|---|---|
| Docker Compose | **采用** | 单机能表达"四个进程 + 一个反代 + 持久卷 + 健康检查 + 日志驱动"；不需要额外基础设施；与仓库现有的 Docker 安装一致 |
| systemd + Caddy（裸机） | 不采用 | 也能做，但会与 Compose 形成两套"启动顺序 / 环境注入 / 卷权限"的答案，长期必然漂移 |
| Kubernetes | 不采用 | 当前是单实例且限流是进程内的；上编排只会掩盖"多实例不成立"这件事 |

代价（已记入未验证项）：镜像构建依赖拉取基础镜像；本机未执行。

## 2. 应用侧的四处"失败即关"（本轮的代码改动）

### 2.1 生产基线校验

`Settings` 在 `APP_ENV=production` 下新增两条硬性检查（`app/core/config.py`）：

| 缺什么 | 后果（如果不检查） |
|---|---|
| `DATABASE_URL` | 应用能起来、`/health` 报 `not_configured`，所有业务接口 500 —— "看起来在线" |
| `CORS_ORIGINS` 不是 https 公网地址 | 写操作要过 `Origin` 白名单：真实域名不在表里 → 全站写操作 403；开发默认值 `http://localhost:3000` 留着 → 本机页面可以跨站写 |

已有检查仍在前：生产禁止开发身份、生产强制 `COOKIE_SECURE=true`。
另外 `/docs` 与 `/openapi.json` 在生产**关闭**（未认证的接口清单就是攻击面地图）。

### 2.2 单进程守卫

`app/core/runtime.py`：`WEB_CONCURRENCY` / `UVICORN_WORKERS` / `GUNICORN_WORKERS` > 1
时**拒绝启动**。原因：限流计数与进行中的推荐工作流都在进程内，多 worker 会让
"每分钟 300 次"变成"300 × worker 数"，而所有监控看起来正常。

**挡不住的**：手工 `uvicorn --workers 4`（命令行参数对应用不可见）与多实例。
所以 `deploy/compose.yaml` 固定 `--workers 1`，并在 `deploy/README.md` 给出一条
"数 uvicorn 进程数"的核对命令。这不是扩容支持，是把不支持的形态挡在启动之前。

### 2.3 可信代理链（限流来源）

原先 `client_ip()` **只认 `request.client.host`**，注释写着"反向代理是部署阶段的事"。
本轮补上（`app/core/proxy.py`）：

- 只有 TCP 对端落在 `TRUSTED_PROXIES`（IP/CIDR 列表）里时，才采信 `X-Forwarded-For`；
- 从**右往左**取第一个不在白名单里的地址 —— 左边多出来的条目一律当噪声；
- 头里有非 IP 内容 / 空项 → 整条头不采信，退回对端；
- 整条链都是可信代理 → 退回对端（没有可归因的客户端）；
- 只读最右 8 跳。

| 情形 | 结果 | 为什么要这样 |
|---|---|---|
| 默认（未配置） | 用 TCP 对端 | 直连部署下采信 XFF 等于让客户端自选身份 |
| 对端不在白名单 | 忽略 XFF | "忘了配白名单"必须是安全的默认 |
| 可信代理 + 单值 XFF | 该值 | 正常代理部署 |
| 两跳可信代理 | 跳过可信跳 | 内层代理不是客户端 |
| 头里混入域名 / `unknown` | 退回对端 | 不猜 |

代理侧配套（`deploy/Caddyfile`）：`header_up X-Forwarded-For {remote_host}`
**覆盖**而不是追加 —— 这样头里永远只有一个地址，连"伪造值存在"都不成立。

`uvicorn` 必须显式 **`--no-proxy-headers`**（compose 与 Dockerfile 都已加）：
实测 uvicorn 0.54 的 `proxy_headers` 默认是 **True**、`forwarded_allow_ips`
默认 `127.0.0.1,::1`。也就是说，只要对端是回环地址（代理与 API 同机、宿主网络），
uvicorn 就会**先把 `request.client` 改写成 X-Forwarded-For 里的值** ——
应用再也拿不到真实对端，"该不该信这个头"的判断就失效了，伪造头直接生效。
（本地 `uvicorn --reload` 同样如此；开发机上对端只能是自己，不构成风险，
但**不要**据此认为生产配置也安全。）

### 2.4 观测数据的保留与告警入口

- Worker 新增第三个任务 `worker_runs`：只删 `started_at` 早于
  `WORKER_RUN_RETENTION_DAYS`（默认 30 天）的**执行记录**。它是观测数据，不碰草稿、
  凭据、衣物、图片、墓碑。迁移 `a7c9e4f1b2d8` 放宽了 `worker_runs.task` 的 CHECK
  （Phase 12 只允许两个任务名）；`downgrade` 会先删掉 `task='worker_runs'` 的观测行
  再收回约束，不动业务数据。
- `status --check`：`dead` 墓碑 > 0 或某任务最近一次失败 → 退出码 **3**。
  compose 的 worker healthcheck 就是它，所以"有文件删不掉"会直接体现在
  `docker compose ps` 的 `unhealthy` 上，不需要新增 HTTP 管理端点。
- 日志轮转交给 Docker：`json-file` + `max-size=10m` + `max-file=5`（每服务约 50 MiB 上限）。
  Worker 自身继续只输出任务名、状态、计数、耗时、错误**类名**。

## 3. 秘密与构建产物

| 关注点 | 做法 |
|---|---|
| 秘密注入 | 只从 `deploy/.env`（`chmod 600`，已被 `.gitignore` 忽略）注入；镜像里没有任何 `.env` |
| 模板 | `deploy/.env.example` 全是占位符，无真实凭据；`deploy/.env.example` 未被忽略（`.gitignore` 的 `!.env.example` 生效），`deploy/.env` 被忽略 |
| 构建上下文 | 根 `.dockerignore` 排除 `var/`（含 `var/e2e`、上传图片、日志）、`**/.env*`、`apps/web`、`docs`、`tests`、`*.dump`；`apps/web/.dockerignore` 排除 `node_modules`、`.next`、`.env*` |
| 镜像内容 | api 镜像只 `COPY` `pyproject.toml` / `uv.lock` / `apps/api/{app,migrations,alembic.ini}` / `apps/worker/wearmind_worker`；不含 tests、docs、var |
| 私有图片 | 命名卷 `uploads` 只挂给 `api` 与 `worker`；`web` / `proxy` 都不挂，代理只转发 `/api/*` 与页面 —— 不存在静态目录直出路径 |
| 权限 | 容器内非 root（api/worker uid 10001、web `node`），`cap_drop: ALL`，`no-new-privileges`，api/worker/web 根文件系统只读 + `/tmp` tmpfs |

## 4. 隔离演练（真实执行）

脚本：`var/e2e/p14_drill.py`（`var/` 已被忽略，属一次性验证产物，按要求保留未删）。

隔离边界：全新 schema `wm_p14`（`search_path` 不含 `public`）+ `var/e2e/p14_uploads`；
恢复目标是同一实例里的**副本**（原名先改名为 `wm_p14_src` 作为对照），图片解包到
`var/e2e/p14_restore/`。全程未碰 `public`、未碰 `var/uploads`、未删任何既有 `var/e2e` 产物。

为什么用 `APP_ENV=staging` 跑业务流程：生产强制 `COOKIE_SECURE=true`，而本地没有 TLS，
`Secure` Cookie 在 http 上不会被回传 —— 登录"成功"但下一个请求 401。生产独有的差异
（Secure Cookie、`/docs` 关闭、CORS 必须 https）由
`apps/api/tests/test_deployment_config.py` 断言，不靠这条演练覆盖。

```
uv run python var/e2e/p14_drill.py
```

| # | 检查 | 结果 |
|---|---|---|
| 1 | 准备隔离 schema 与目录 | 通过 |
| 2 | `alembic upgrade head` | 通过（→ `a7c9e4f1b2d8`） |
| 3 | 迁移版本落在隔离 schema | 通过（14 张表） |
| 4 | API 启动并就绪（`--workers 1`） | 通过 |
| 5 | 注册（写会话 Cookie + 返回 CSRF 令牌） | 201 |
| 6 | 建 4 件衣物 | 4×201 |
| 7 | 上传衣物图片 | 201 |
| 8 | 读取图片字节（PNG 魔数） | 200，115 B |
| 9 | 生成推荐（规则模式，`use_model=false`） | 200，1 套候选，`source=rules` |
| 10 | 保存穿搭记录 | 201 |
| 11 | Worker 单次运行（三个任务） | 退出码 0 |
| 12 | `status --check` | 退出码 0 |
| 13 | 备份（`pg_dump --schema` + 图片归档） | 47.5 KB + 368 B |
| 14 | 恢复到另一 schema 与目录 | 退出码 0 |
| 15 | 恢复环境：登录 | 200 |
| 16 | 恢复环境：衣物列表 | 4 件 |
| 17 | 恢复环境：图片字节与源**逐字节一致** | 通过 |
| 18 | 恢复环境：推荐可生成 | 200 |
| 19 | 恢复环境：穿搭记录 | 1 条 |
| 20 | 恢复后外键引用完整（`item_images` 无孤儿） | 0 孤儿 |
| 21 | 恢复行数与源一致 | `items=4 outfits=1 worker_runs=3 users=1` |

**这不是"只比行数"**：15–19 是在恢复后的库 + 恢复后的图片目录上重新起一个 API，
用真实会话走完登录、列表、读图、推荐、穿搭查询。行数比对只是附加证据。

### 备份脚本也单独跑通了

`scripts/backup.sh` 在同一隔离环境上执行一次（`PG_DUMP` 指向本机
`pg_dump.exe`，连接串以 `PG*` 环境变量传入、不上命令行）：

```
db-<ts>.dump            239 173 B
uploads-<ts>.tar.gz         298 B
MANIFEST-<ts>.txt      含 sha256 与文件数
```

注意两处**刻意不同**：演练里的 dump 用 `--schema wm_p14` 只备份隔离 schema；
而 `scripts/backup.sh` 备份**整库** —— 真实部署里没有"多 schema"这回事，
按 schema 限定反而会漏数据。

### 备份的一致性窗口

`scripts/backup.sh`（以及 README 里的容器版命令）是"先库、后文件"，中间有秒级窗口：

- 库里有行、文件未打包 → 恢复后该图 404；
- 文件已打包、行未写 → 恢复后多一个孤儿文件（任何接口都不会返回它）。

两者都不会造成越权或数据损坏；彻底消除窗口需要停写备份，本轮不做。

### 其它验证（本轮实际执行）

| 项 | 结果 |
|---|---|
| 后端全量回归 | **1041 passed, 1 skipped**（skip 是既有的 Windows 权限位用例） |
| `ruff check apps/api apps/worker` | 通过 |
| 前端 `tsc --noEmit` / `eslint` | 各 0 问题 |
| 生产构建（隔离副本 `var/e2e/build`） | `next build` 成功，9 个静态页 |
| 构建产物内容 | `.next` 内无 `var/e2e` / 上传目录 / `.env` 引用；构建目录无 `.env`/dump/tar |
| `docker compose config` | 通过（5 个服务；api/db/web 均无发布端口） |
| 生产配置失败即关（运行期） | 缺 `DATABASE_URL` → 启动失败；`WEB_CONCURRENCY=2` → 启动失败 |
| `scripts/backup.sh` | 跑通（见上） |
| `scripts/audit_dependencies.sh` | 离线段通过；联网段未执行 |

构建过程有一次失败：本机 npm 的 `safe-delete` shim 拦了 `next build` 清理旧
`.next`（一次要删 300+ 文件）。处理方式是**把旧目录改名**（`mv .next .next-pre-p14`）
而不删除，再重建成功 —— 没有绕过该保护。

## 5. 迁移失败 / 应用回退 / 不可逆变更

| 场景 | 处理 |
|---|---|
| 迁移失败 | PostgreSQL 事务性 DDL：该条迁移整体回滚，库停在迁移前状态；**不要**启动新版本，旧容器继续服务 |
| 应用回退 | 镜像 tag 换回上一版再 `up -d`；若新版跑过不可逆迁移（删列/改类型），旧镜像会因结构不匹配报错 —— 这类迁移必须先备份并在维护窗口执行 |
| 当前迁移集 | 全部为增量（建表 / 加约束 / 放宽 CHECK），`downgrade -1` 可回退；`a7c9e4f1b2d8` 的回退会删除 `worker_runs` 中 `task='worker_runs'` 的**观测**行 |
| 恢复演练 | 只在隔离 schema 与临时目录做；**未**对开发库或真实上传目录执行清理、回滚或恢复 |

## 6. 发布门槛表

四类条件**不重叠**：受控试用的门槛已经满足；公开注册、在线模型、多实例各自还缺东西，
不能因为"测试全绿"就合并成一句"可以发布"。

### A. 受控试用（内部账号，当前目标）—— **尚未可用**

先说结论：**受控试用现在还不能开始**。材料齐了、应用侧边界验过，但"容器跑起来、
代理链路通、访问被限制住"这三件事一次都没做过。上一版写"可以做受控试用"是错的
口径，已按 Phase 15 修正为"待容器、代理与访问限制验证"。

#### A0. 访问边界（必须先定，再谈部署）

试用阶段**不允许**互联网上任何人都能到达注册接口。两条路，任选其一：

| 路径 | 做法 | 代价 |
|---|---|---|
| **优先：网络层限制** | 只允许 VPN 网段或固定 IP 访问；Caddy 侧加 `remote_ip` 允许列表（示例见 `deploy/README.md`） | 用户需要先连 VPN；不依赖应用代码 |
| 人工发账号 | 关闭注册（或仅管理员可达），账号由运维创建 | **当前没有注册开关**：`/auth/register` 对任何可达客户端开放，只有"每 IP 每小时 5 次"的限额 |

第二种路径当前**无法满足**：应用里没有 `REGISTRATION_ENABLED` 之类的开关，
关掉注册需要改代码（约 10 行 + 测试），属新增功能，本轮不做。因此试用阶段的
可行组合只有：

1. 网络层限制（VPN / IP 白名单）—— 注册接口对外不可达；
2. 若一定要暴露到公网，则必须先实现注册开关（需单独授权）。

#### A1. 已验证 / 未验证

| 项 | 状态 |
|---|---|
| 单实例部署材料（Compose + Caddy + 备份脚本） | ✅ 已交付（容器内运行未验证） |
| 生产配置失败即关（DB / CORS / Cookie / 开发身份 / 文档端点） | ✅ 已实现并测试 |
| 单 worker 固定 + 多 worker 拒绝启动 | ✅ 已实现并测试 |
| 反代后限流按真实 IP 计（可信链） | ✅ 已实现并单测覆盖；**代理实链路未验证** |
| 数据库迁移、备份、恢复 | ✅ 隔离演练 21/21 |
| 日志脱敏（含堆栈）、日志轮转 | ✅ 脱敏已测；轮转在 compose 配置层 |
| HTTPS（反代终止） | ⚠️ 模板已给；证书签发未验证 |
| 依赖漏洞审计 | ⚠️ 离线检查已跑；**联网审计未执行**（需授权） |
| 访问边界（VPN / IP 白名单 / 注册关闭） | ❌ 未配置、未验证；且**没有注册开关** |
| 容器内实际启动（api/worker/web/proxy） | ❌ 未验证（守护进程未启动、未拉镜像） |
| 代理实链路（TLS、XFF、413、超时、Secure Cookie） | ❌ 未验证 |

结论：**受控试用尚未可用**，待"容器 + 代理 + 访问限制"三项验证完成后再判定。

### B. 公开注册才必需（不满足就不能开放注册）

| 缺什么 | 现状 |
|---|---|
| 邮箱验证 | 没有（注册即生效） |
| 口令找回 / 改密 | 没有 |
| MFA | 没有 |
| 开放注册的滥用防护（IP 限额是进程内、单实例） | 只有"每 IP 每小时 5 次"的进程内计数 |
| 会话管理的运维面（批量撤销 / 异常登录告警） | 只有"本人查看并撤销自己的会话" |
| 隐私政策 / 数据删除请求通道 | 没有（有删除衣物与退订标签，但没有删号） |
| D20 | ✅ **已裁决（① 保持纯读）**，**不是**阻塞项；①+ 未批准，也不阻塞 |

### C. 在线模型启用前必需（`LLM_PROVIDER=online` 之前）

| 缺什么 | 现状 |
|---|---|
| 真实供应商端到端验证（错误链、限流、超时） | 只有 `MockTransport`；**从未对真实端点调用** |
| 真实视觉能力验证 | `FAKE_VISION_RESPONSE` 与草稿 Schema 耦合；`ONLINE_MODEL_VISION` 靠人工声明 |
| 数据处理协议 / 供应商留存策略确认 | 未做（`PRIVACY_MODE` 只是本地开关） |
| 密钥轮换与泄漏处置流程 | 未定义 |
| 出站流量白名单 / 代理 | 未配置 |

### D. 多实例扩容前必需

| 缺什么 | 现状 |
|---|---|
| 共享限流（Redis 等） | 进程内 `MemoryRateLimiter`，换实现只需改一个 `Depends` |
| 跨实例的进行中工作流（`LiveRuns`） | 进程内字典 |
| 图片存储换共享/对象存储 | 本地卷，单机 |
| Worker 互斥跨分片 | 单库会话级咨询锁；分库要换锁键 |
| 会话与 Cookie 的实例无关性 | ✅ 已满足（服务端有状态会话，库里只有令牌哈希） |

## 7. 未验证与已知限制（不得当作已完成）

1. **镜像构建与容器运行未验证**：Docker 守护进程未运行；构建需要联网拉
   `python:3.13-slim` / `node:22-slim` / `postgres:17-alpine` / `caddy:2-alpine` /
   `ghcr.io/astral-sh/uv`。`docker compose config` 通过只说明**语法与插值**正确。
2. **Caddyfile 未做语法校验**（没有 `caddy` 二进制，拉镜像需联网）。HTTPS 签发、
   `request_body` 上限、超时行为都未实测。
3. **真实代理链路未跑过**：可信链只有单元测试与代码审查；没有"浏览器 → Caddy → API"
   的端到端限流验证。
4. **依赖漏洞未审计**：`scripts/audit_dependencies.sh` 的离线部分已执行
   （`uv lock --check`、依赖树、锁文件摘要）；`pip-audit` / `npm audit` / 镜像扫描
   需要联网，未执行。
5. **备份/恢复只在隔离 schema 验证**：没有演练过"从卷恢复图片到新主机"、
   没有验证 `pg_restore --clean` 在生产规模下的耗时与锁。
6. **发布流程本身未演练**：没有 CI、没有镜像仓库、没有 `--workers` 之外的进程管理。
7. **`worker_runs` 保留会删历史**：30 天前的执行记录会被清掉，事后追溯超过 30 天不可能
   （业务数据不受影响）。
8. **`status --check` 的 `pending` 不告警**：只有 `dead` 与 `failed` 触发不健康；
   持续积压但没到 `dead` 时不报警。
9. **单机单点**：数据库、图片、Worker 都在一台机器上；机器故障 = 服务中断，
   恢复依赖备份。

## 8. 最短复现路径（部署者视角）

```bash
cp deploy/.env.example deploy/.env && chmod 600 deploy/.env   # 填 4 个值
docker compose -f deploy/compose.yaml build
docker compose -f deploy/compose.yaml run --rm migrate
docker compose -f deploy/compose.yaml up -d
curl -fsS https://<域名>/health
docker compose -f deploy/compose.yaml exec worker python -m wearmind_worker status --check
```

细节（含本地无域名演练、备份/恢复、升级回退）见 [`deploy/README.md`](../../deploy/README.md)。
