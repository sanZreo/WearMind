# Phase 15 — 发布候选报告（不公开部署）

日期：2026-11-02　基线提交：`b82d6a1`（**不代表当前功能版本**）

## 0. 一句话结论

代码与部署材料足以进入**候选**，但**受控试用尚不可用**：容器没跑过、代理链路没通、
访问边界没配。公开注册、在线模型、多实例各有独立门槛，与试用不共享结论。

## 1. 工作区状态（测试证据对应的是这个状态，不是 `b82d6a1`）

| 项 | 值 |
|---|---|
| HEAD | `b82d6a1` |
| 未提交改动（文件级） | **207** 项（`git status --porcelain -uall`，含本报告） |
| 其中已跟踪修改 | 40 项 |
| 其中未跟踪新增 | 167 项 |
| 已暂存 | 0（本轮未执行 `add`） |

**`b82d6a1` 只有 Phase 0–3 的能力。** 下面所有"通过"的证据（1041 passed、
`next build` 成功、隔离演练 21 项）都对应**当前工作区**的状态；把 `b82d6a1`
称作"当前全部功能版本"是错的。

## 2. 只读核对（未启动容器、未联网）

### 2.1 API / Worker 模块加载

- API：`app.main`、`config`、`proxy`、`runtime`、`redact`、`db.retention`、
  `db.cleanup_queue`、`services.workflow`、`services.recommendation_workflow`、
  `llm.client`、`models` —— 11 个入口全部可导入（不连数据库）。
- Worker：`__main__`、`cleanup`、`runner`、`runs`、`config`、`db` —— 6 个全部可导入。
- 结论："少一个模块导致启动即崩"的风险在**当前工作区**已排除；镜像内的实际导入未验证。

### 2.2 迁移入口

- `alembic heads` = `a7c9e4f1b2d8`，**唯一 head**，链为
  `6efff137cb6c → af37d9912ee1 → 9f4c2b71ad30 → c3a71f8e2d04 → d81c4f0a6b27
  → f2b90c4d7a15 → b7e4c2a9d1f6 → a7c9e4f1b2d8`。
- `alembic.ini` 的 `script_location = %(here)s/migrations` 与 `prepend_sys_path = .`：
  容器里 `working_dir: /app/apps/api`，且 `alembic.ini` 已 COPY，路径成立。
- `alembic check`：`No new upgrade operations detected`（模型与开发库一致）。
- 结论：入口与链无缺口；**在容器内执行**未验证。

### 2.3 非 root / 只读文件系统 / 上传卷

| 检查 | 结果 |
|---|---|
| 镜像最后 `USER app`（uid 10001） | Dockerfile 明确；`/opt/venv` 与 `/data/uploads` 均已 chown |
| 应用写盘位置 | 只有 `image_storage.save()` 写 `UPLOAD_DIR`（临时文件也建在**同一目录**，`.tmp-*` 后 `os.replace`） |
| 其它写文件 | 全仓库只有 `logging.StreamHandler(stream=sys.stdout)`，无文件日志 |
| 只读根文件系统 | 需要写的只有 `UPLOAD_DIR`（卷）与 `/tmp`（multipart spool，已给 tmpfs）；`PYTHONDONTWRITEBYTECODE=1` 防 `.pyc` |
| 上传卷共享 | `api` 与 `worker` 都挂 `uploads`；`web` 与 `proxy` 不挂 |
| 卷属主 | 命名卷首次挂载继承镜像目录属主 10001；**恢复时必须用 root 解包**才能保留属主 |

结论：**静态核对成立**，容器内实际写入未验证。

### 2.4 健康检查

- `/health`（进程 + 依赖）与 `/health/ready`（就绪；DB 不可用时 503）均存在。
- compose 的 api 探针用 `urllib.request.urlopen(.../health/ready)`；探针片段实跑
  （对未监听端口）得到退出码 1，非 0 语义正确。
- worker 探针 = `python -m wearmind_worker status --check`：`dead` 墓碑 > 0 或最近
  一次任务失败 → 退出码 **3**（Phase 14 起；本次演练中返回 0）。
- 结论：命令与退出码语义正确；容器内 `docker compose ps` 的 healthy 判定未验证。

### 2.5 前端相对 API 路径（本轮发现一个真实陷阱）

第一次验证是失败的：产物里出现
`"E:/workbudd/WorkBuddy/resources/vendor/PortableGit/api/v1"`。
原因不是应用，而是 **Windows Git Bash（MSYS）把 `NEXT_PUBLIC_API_BASE_URL=/api/v1`
当作 POSIX 路径改写成了 Windows 路径**。加 `MSYS_NO_PATHCONV=1` 重建后：

- 客户端 chunk：`let n="/api/v1".replace(/\/+$/,"")`
- 服务端 chunk：`let d="/api/v1".replace(/\/+$/,"")`
- `.next` 内 `localhost:8000/api/v1` **已无残留**（`--include=*.js`）

结论：**相对路径确实进入产物**，前提是构建环境不做路径改写。Docker 构建（Linux）
不受影响；但**在本机（Windows/Git Bash）做前端构建验证必须设
`MSYS_NO_PATHCONV=1`**，否则会得到"看起来成功、实际把 `/api/v1` 变成绝对路径"的产物。

### 2.6 代理链路（静态核对，未运行）

| 项 | 静态结论 | 验证状态 |
|---|---|---|
| Caddy 版本兼容 | 用到的 `request_body { max_size }` 需 Caddy **≥ 2.7**；`header_up` / `transport http` / `encode` / `admin off` / `log` 都是 v2 常规指令；`caddy:2-alpine` 是浮动 tag | ❌ 无二进制、未拉镜像，`caddy validate` 未跑 |
| 请求体上限 | 代理 `6MiB` > 应用 `5MiB + 256KiB`，应用会先给出结构化 413 | ❌ 未实测 |
| 转发 IP | `header_up X-Forwarded-For {remote_host}` **覆盖**；应用只在 `TRUSTED_PROXIES=172.28.0.0/16` 内采信 | ❌ 未跑真实链路 |
| uvicorn 代理头 | 已显式 `--no-proxy-headers`（默认是开且信任 127.0.0.1，会抹掉真实对端） | ❌ 容器内未验证 |
| Secure Cookie | 生产强制 `COOKIE_SECURE=true` → `__Host-wm_session` + `Secure` / `Path=/` / `HttpOnly` / `SameSite=Lax`、无 Domain；代码无 `url.scheme` 依赖，TLS 在代理终止不影响 | ❌ 未在浏览器实测 |
| Origin 白名单 | `Origin` 必须逐字等于 `SITE_ORIGIN`，且两者都是 https；同源请求才会带 Cookie | ❌ 未实测 |

## 3. 真正阻塞受控试用的事项

1. **容器没跑过**：Docker 守护进程未启动，镜像未拉取、未构建、未启动。
   `compose config` 只证明语法与插值，**不等于运行通过**。
2. **代理没通过**：Caddyfile 未做语法校验，TLS 证书未签发，413 / 超时 / XFF 未实测；
   Secure Cookie 与 Origin 也没有经过一次真实浏览器链路。
3. **访问边界没配**：`/auth/register` 对任何可达客户端开放，且**没有注册开关**
   （代码里没有 `REGISTRATION_ENABLED` 之类配置）。试用必须先做 VPN / IP 白名单
   （`deploy/README.md` §8 给了 Caddy `remote_ip` 示例），否则等于公开注册。
4. **依赖漏洞未审计**（联网）：离线锁文件一致性已过，但 `pip-audit` / `npm audit` /
   镜像扫描未执行 —— 试用前应至少跑一次并留档。

非阻塞但需知：试用还会暴露"页脚硬编码 `localhost:8000/docs` + `Phase 11` 标签"
这类内部文案（见 §7），不影响功能。

## 4. 分别判断：公开注册 / 在线模型 / 多实例

### 4.1 仅阻塞**公开注册**

| 缺什么 | 现状 |
|---|---|
| 邮箱验证 | 无（注册即生效） |
| 口令找回 / 改密 | 无 |
| MFA | 无（**仅公开注册需要**，受控试用不要求） |
| 开放注册的滥用防护 | 只有进程内"每 IP 每小时 5 次" |
| 删号 / 数据导出通道 | 无 |
| 会话异常告警、批量撤销 | 无 |

### 4.2 仅阻塞**在线模型启用**（`LLM_PROVIDER=online` 之前）

| 缺什么 | 现状 |
|---|---|
| 真实供应商端到端（错误链、限流、超时） | 只有 `MockTransport`，**从未真实调用** |
| 真实视觉能力验证 | `FAKE_VISION_RESPONSE` 与草稿 Schema 耦合；`ONLINE_MODEL_VISION` 靠人工声明 —— **只影响需要"看图"的场景**，纯文本推荐不受此限 |
| 数据处理协议 / 供应商留存 | 未确认 |
| 密钥轮换与泄漏处置 | 未定义 |
| 出站白名单 / 代理 | 未配置 |

### 4.3 仅阻塞**多实例扩容**

| 缺什么 | 现状 |
|---|---|
| 共享限流 | 进程内 `MemoryRateLimiter`（换实现只需改一个 `Depends`） |
| 跨实例进行中工作流 | 进程内 `LiveRuns` |
| 共享图片存储 | 本地卷 |
| Worker 跨分片互斥 | 单库会话级咨询锁 |
| 会话与实例无关 | ✅ 已满足（服务端有状态会话） |

## 5. 建议提交批次与文件清单

### 5.0 提交消息与待排除项（Phase 15 收尾核对后）

本轮只改了两个前端文件（`app/layout.tsx`、`app/page.tsx`），二者本来就在 B2 清单内，
**三批文件数不变**：B1 114 + `uv.lock`、B2 27、B3 65，合计 207。

| 批次 | 提交消息（首行 + 正文要点） |
|---|---|
| B1 | `feat(api): 会话认证、衣柜与图片、识别草稿、规则推荐、反馈、受控工作流与清理 Worker`<br>正文：四个增量迁移（`9f4c2b71ad30`…`a7c9e4f1b2d8`）；服务端有状态会话 + CSRF 三层；仓储以 `UserContext` 为唯一边界；清理任务与墓碑队列；日志脱敏覆盖堆栈 |
| B2 | `feat(web): 衣柜/顾问/历史/设置四个页面、登录态与推荐反馈界面`<br>正文：与 B1 的接口契约一一对应；相对 API 基地址；页脚仅开发期显示接口文档入口 |
| B3 | `chore(deploy): 单机 Compose 部署材料、备份与依赖审计脚本、阶段设计与候选报告`<br>正文：单 API/单 Worker 固定；`TRUSTED_PROXIES` 可信链；生产配置失败即关；**脚本与容器均未运行验证** |

暂存方式：**不使用** `git add -A`、`git add .` 或目录通配。按 §5.2–§5.4 的路径逐条
`git add -- <path> ...`，每批暂存后立即 `git diff --cached --name-status` 与清单逐行对照，
再看一眼 `git status --porcelain` 里是否还有该批应有的文件未暂存（防漏模块）。

待排除（**不提交**）：`apps/api/.env`、`deploy/.env`（`.gitignore:48` 已命中）、
`var/**`（`var/uploads` 真实上传、`var/e2e` 演练产物/日志/截图/`build` 副本）、
`apps/web/node_modules`、`apps/web/.next`、`**/__pycache__`、`WearMind_设计方法框架与全流程步骤.md`
（来源不明）。B3 的 `deploy/**`、`scripts/*.sh` **仍属"需运行验证"** —— 进仓库不等于
已证明可运行，`compose config` / `sh -n` 只是静态检查。

### 5.1 批次设计（为什么只有 3 批）

按阶段（4–14）拆更"好看"，但会制造**缺模块的中间树**：

- `apps/api/tests/conftest.py` 是**一份**文件，里面写着全部表的清单；
- `app/api/v1/router.py` 一次性聚合 8 个路由模块；
- `apps/web/lib/api.ts` 一次性声明全部接口类型；
- `app/models/enums.py` 被前后多个阶段同时修改。

这些共享文件无法按阶段切分而不改写内容。因此建议：

| 批次 | 内容 | 能否独立成立 |
|---|---|---|
| **B1 后端（含 Worker 与测试）** | `apps/api/**`、`apps/worker/**`、`uv.lock` | ✅ 已验证（1041 passed）；模块闭包完整 |
| **B2 前端** | `apps/web/**` | ✅ 与后端测试无关；需 `npm ci && npm run build` 验证 |
| **B3 部署、脚本与文档** | `deploy/**`、`scripts/*.sh`、`.dockerignore`、`.env.example`、`README.md`、`docs/**` | ✅ 纯配置/文档，不影响测试 |

**只有 B1 有当前证据**（全量回归 1041 passed）。B2 的构建本轮跑过，但当时没有提交
边界；B3 无代码。若必须按阶段拆分，需要先拆分上面 4 个共享文件 —— 本轮没做、
也没有证据，不建议。

### 5.2 B1 — 后端 + Worker（114 个文件 + `uv.lock`）

backend（69）：
    apps/api/app/api/deps.py
    apps/api/app/api/v1/router.py
    apps/api/app/api/v1/routes/drafts.py
    apps/api/app/api/v1/routes/feedback.py
    apps/api/app/api/v1/routes/items.py
    apps/api/app/api/v1/routes/outfits.py
    apps/api/app/api/v1/routes/preferences.py
    apps/api/app/api/v1/routes/recommendations.py
    apps/api/app/api/v1/schemas/feedback.py
    apps/api/app/api/v1/schemas/item.py
    apps/api/app/api/v1/schemas/item_draft.py
    apps/api/app/api/v1/schemas/outfit.py
    apps/api/app/api/v1/schemas/preference.py
    apps/api/app/api/v1/schemas/recommendation.py
    apps/api/app/core/body_limit.py
    apps/api/app/core/config.py
    apps/api/app/core/errors.py
    apps/api/app/core/logging.py
    apps/api/app/core/proxy.py
    apps/api/app/core/redact.py
    apps/api/app/core/runtime.py
    apps/api/app/db/cleanup_queue.py
    apps/api/app/db/retention.py
    apps/api/app/db/session.py
    apps/api/app/llm/__init__.py
    apps/api/app/llm/client.py
    apps/api/app/llm/errors.py
    apps/api/app/llm/providers/__init__.py
    apps/api/app/llm/providers/base.py
    apps/api/app/llm/providers/fake.py
    apps/api/app/llm/providers/openai_compat.py
    apps/api/app/llm/types.py
    apps/api/app/main.py
    apps/api/app/models/__init__.py
    apps/api/app/models/cleanup_tombstone.py
    apps/api/app/models/draft_image.py
    apps/api/app/models/enums.py
    apps/api/app/models/item.py
    apps/api/app/models/item_image.py
    apps/api/app/models/outfit.py
    apps/api/app/models/preference.py
    apps/api/app/models/recommendation.py
    apps/api/app/models/worker_run.py
    apps/api/app/repositories/draft_image_repository.py
    apps/api/app/repositories/feedback_repository.py
    apps/api/app/repositories/item_repository.py
    apps/api/app/repositories/outfit_repository.py
    apps/api/app/repositories/preference_repository.py
    apps/api/app/repositories/receipt_repository.py
    apps/api/app/services/auth_service.py
    apps/api/app/services/draft_service.py
    apps/api/app/services/feedback_service.py
    apps/api/app/services/image_pipeline.py
    apps/api/app/services/image_storage.py
    apps/api/app/services/item_draft.py
    apps/api/app/services/llm_fallback.py
    apps/api/app/services/rate_limit.py
    apps/api/app/services/recommendation_rules.py
    apps/api/app/services/recommendation_service.py
    apps/api/app/services/recommendation_tools.py
    apps/api/app/services/recommendation_workflow.py
    apps/api/app/services/workflow.py
    apps/api/migrations/versions/9f4c2b71ad30_create_item_images.py
    apps/api/migrations/versions/a7c9e4f1b2d8_widen_worker_runs_task_check.py
    apps/api/migrations/versions/b7e4c2a9d1f6_create_cleanup_tombstones_and_worker_runs.py
    apps/api/migrations/versions/c3a71f8e2d04_create_preferences_and_outfits.py
    apps/api/migrations/versions/d81c4f0a6b27_create_draft_images.py
    apps/api/migrations/versions/f2b90c4d7a15_create_recommendation_feedback.py
    apps/api/pyproject.toml

worker（7）：
    apps/worker/pyproject.toml
    apps/worker/wearmind_worker/__main__.py
    apps/worker/wearmind_worker/cleanup.py
    apps/worker/wearmind_worker/config.py
    apps/worker/wearmind_worker/db.py
    apps/worker/wearmind_worker/runner.py
    apps/worker/wearmind_worker/runs.py

tests（38）：
    apps/api/tests/conftest.py
    apps/api/tests/llm_stubs.py
    apps/api/tests/test_auth_api.py
    apps/api/tests/test_auth_identity.py
    apps/api/tests/test_auth_sessions.py
    apps/api/tests/test_cleanup_race.py
    apps/api/tests/test_config.py
    apps/api/tests/test_deployment_config.py
    apps/api/tests/test_draft_service.py
    apps/api/tests/test_drafts_api.py
    apps/api/tests/test_feedback_api.py
    apps/api/tests/test_feedback_concurrency.py
    apps/api/tests/test_health.py
    apps/api/tests/test_image_pipeline.py
    apps/api/tests/test_image_storage.py
    apps/api/tests/test_item_draft.py
    apps/api/tests/test_item_image_concurrency.py
    apps/api/tests/test_item_image_transaction.py
    apps/api/tests/test_item_images_api.py
    apps/api/tests/test_items_api.py
    apps/api/tests/test_llm_client.py
    apps/api/tests/test_llm_openai_compat.py
    apps/api/tests/test_log_redaction.py
    apps/api/tests/test_model_registry.py
    apps/api/tests/test_outfits_api.py
    apps/api/tests/test_preferences_api.py
    apps/api/tests/test_recommendation_rules.py
    apps/api/tests/test_recommendation_service.py
    apps/api/tests/test_recommendation_tools.py
    apps/api/tests/test_recommendation_workflow.py
    apps/api/tests/test_recommendations_api.py
    apps/api/tests/test_register_transaction.py
    apps/api/tests/test_request_body_limit.py
    apps/api/tests/test_security_regression.py
    apps/api/tests/test_user_context.py
    apps/api/tests/test_worker_cleanup.py
    apps/api/tests/test_worker_cli.py
    apps/api/tests/test_workflow.py

另加：`uv.lock`

> 顺序提示：若非要再拆 B1，必须按 `core/db → models+migrations → llm →
> repositories → services → api → worker → tests` 的顺序提交，且**每批之后跑一次
> pytest**；共享文件（conftest / router / enums）放到最后一批，否则中间树必然红。

### 5.3 B2 — 前端（27 个文件）

    apps/web/.dockerignore
    apps/web/app/advisor/page.tsx
    apps/web/app/history/page.tsx
    apps/web/app/layout.tsx
    apps/web/app/login/page.tsx
    apps/web/app/page.tsx
    apps/web/app/settings/page.tsx
    apps/web/app/wardrobe/page.tsx
    apps/web/components/advisor/advisor-screen.tsx
    apps/web/components/advisor/execution-trace.tsx
    apps/web/components/advisor/feedback-bar.tsx
    apps/web/components/advisor/preference-promote.tsx
    apps/web/components/history/history-screen.tsx
    apps/web/components/history/item-picker.tsx
    apps/web/components/login-form.tsx
    apps/web/components/settings/feedback-history.tsx
    apps/web/components/settings/settings-screen.tsx
    apps/web/components/settings/tag-editor.tsx
    apps/web/components/site-header.tsx
    apps/web/components/wardrobe/item-draft-panel.tsx
    apps/web/components/wardrobe/item-editor.tsx
    apps/web/components/wardrobe/item-image.tsx
    apps/web/components/wardrobe/wardrobe-screen.tsx
    apps/web/lib/api.ts
    apps/web/lib/auth.tsx
    apps/web/lib/nav.ts
    apps/web/lib/today.ts

### 5.4 B3 — 部署、脚本与文档（65 个文件）

deploy / scripts（8）：
    deploy/.env.example
    deploy/Caddyfile
    deploy/README.md
    deploy/api.Dockerfile
    deploy/compose.yaml
    deploy/web.Dockerfile
    scripts/audit_dependencies.sh
    scripts/backup.sh

docs（53）：
    docs/design/phase10-workflow.md
    docs/design/phase11-feedback.md
    docs/design/phase12-worker-design.md
    docs/design/phase13-security-hardening.md
    docs/design/phase14-deployment.md
    docs/design/phase3-auth-design.md
    docs/design/phase7-llm-service.md
    docs/design/phase8-recommendation.md
    docs/design/phase9-item-draft.md
    docs/reports/2026-10-25-phase3-doc-closeout.md
    docs/reports/2026-10-25-phase3-pre-push-audit.md
    docs/reports/2026-10-25-phase3-s1-renewal-and-decisions.md
    docs/reports/2026-10-25-phase3-t1-prereq-fixes.md
    docs/reports/2026-10-25-phase3-t1-security.md
    docs/reports/2026-10-26-phase3-t1-decision-closeout.md
    docs/reports/2026-10-26-phase3-t1-email-closeout.md
    docs/reports/2026-10-26-phase3-t1-email-commit.md
    docs/reports/2026-10-26-phase3-t2-models-and-migration.md
    docs/reports/2026-10-26-phase3-t3-session-service.md
    docs/reports/2026-10-26-phase3-t4-contract-audit.md
    docs/reports/2026-10-26-phase3-t4-register-and-login.md
    docs/reports/2026-10-26-phase3-t5-errors-and-hash-gate.md
    docs/reports/2026-10-26-phase3-t7-identity-and-sessions.md
    docs/reports/2026-10-27-phase3-t6-t8a-rate-limit-and-csrf.md
    docs/reports/2026-10-27-phase3-t7-acceptance-audit.md
    docs/reports/2026-10-27-phase3-t7-test-evidence.md
    docs/reports/2026-10-27-phase3-t8b-write-endpoints.md
    docs/reports/2026-10-28-phase3-commit-split.md
    docs/reports/2026-10-28-phase3-round25-closeout.md
    docs/reports/2026-10-28-phase3-t10-test-matrix.md
    docs/reports/2026-10-28-phase3-t9-audit-and-redaction.md
    docs/reports/2026-10-29-phase3-d23-docsync-and-evidence.md
    docs/reports/2026-10-29-phase3-pre-push-closeout.md
    docs/reports/2026-10-29-phase3-t4-register-transaction-fix.md
    docs/reports/2026-11-02-phase15-release-candidate.md
    docs/reports/audit/2026-10-26-round-1-to-5-summary.md
    docs/reports/audit/2026-10-26-round-12-t4-admission.md
    docs/reports/audit/2026-10-26-round-13-scope-violation.md
    docs/reports/audit/2026-10-26-round-13-t4-implementation-review.md
    docs/reports/audit/2026-10-26-round-15-dah-doc-landing.md
    docs/reports/audit/2026-10-26-round-16-t4-contract-audit.md
    docs/reports/audit/2026-10-26-round-17-batch-t5-t6.md
    docs/reports/audit/2026-10-26-round-8-t2-models-and-migration.md
    docs/reports/audit/2026-10-26-round-9-11-t3-session-service.md
    docs/reports/audit/2026-10-26-t4-preflight-design-decisions.md
    docs/reports/audit/2026-10-27-round-20-t7-test-evidence.md
    docs/reports/audit/2026-10-27-round-21-t6-t8a.md
    docs/reports/audit/2026-10-27-round-22-t8b.md
    docs/reports/audit/2026-10-28-round-23-t9-audit.md
    docs/reports/audit/2026-10-28-round-24-t10-final.md
    docs/reports/audit/2026-10-28-round-25-closeout.md
    docs/reports/audit/2026-10-28-round-26-commit.md
    docs/reports/audit/README.md

根目录（4）：
    "WearMind_\350\256\276\350\256\241\346\226\271\346\263\225\346\241\206\346\236\266\344\270\216\345\205\250\346\265\201\347\250\213\346\255\245\351\252\244.md"
    .dockerignore
    .env.example
    README.md

> 本文档（`docs/reports/2026-11-02-phase15-release-candidate.md`）本身也属于 B3。
>
> `WearMind_设计方法框架与全流程步骤.md` 来源不明（2026-10-30 落盘、未被跟踪）。
> 提交前请确认是否属于本仓库；不确定就**不要**放进 B3。

### 5.5 提交前必须再做一次

1. `git status --porcelain -uall` 与本文 §5 清单逐项对照（确认没有 `var/`、`.env`、
   截图、依赖目录混入）；
2. 全量 `pytest` + `ruff check`（证据要对应**同一棵树**）；
3. 前端 `tsc --noEmit` / `eslint` / `npm run build`（记得 `MSYS_NO_PATHCONV=1`）。

## 6. 待授权操作（本轮一律未执行）

| # | 操作 | 具体命令 | 用途 | 风险/代价 |
|---|---|---|---|---|
| 1 | 启动 Docker 守护进程 | 打开 Docker Desktop（或 `dockerd`） | 后续容器验证的前提 | 本机资源占用；不涉及外网 |
| 2 | 拉取基础镜像 | `docker pull python:3.13-slim node:22-slim postgres:17-alpine caddy:2-alpine ghcr.io/astral-sh/uv:0.12.9` | 构建需要 | **联网**；约 1–2 GB |
| 3 | 构建镜像 | `docker compose -f deploy/compose.yaml build` | 验证 Dockerfile 真能构建 | 联网（依赖包）；CPU 数分钟 |
| 4 | 启动隔离栈 | `docker compose -f deploy/compose.yaml --env-file deploy/.env.trial up -d db` 等 | 验证迁移、启动、健康检查、非 root、只读根、卷 | 本机 443 占用 |
| 5 | Caddy 语法校验 | `docker run --rm -v "$PWD/deploy/Caddyfile:/etc/caddy/Caddyfile:ro" caddy:2-alpine caddy validate --config /etc/caddy/Caddyfile` | 确认指令与版本兼容 | 需先完成 #2 |
| 6 | 浏览器链路验证 | 起 proxy + api + web，用 Playwright 走登录/上传/推荐 | 验证 Secure Cookie、Origin、XFF、413 | 本机自签证书；不碰外部服务 |
| 7 | 依赖漏洞审计 | `sh scripts/audit_dependencies.sh --print` 后逐条执行 | 试用前的已知漏洞基线 | **联网**；下载 advisory 数据库 |
| 8 | 真实证书与对外端口 | 域名解析、80/443 放行、ACME 签发 | 只有真要上线才需要 | **对外暴露**，须单独批准 |

本轮**没有**执行上述任何一项；`compose config` 之外没有任何容器动作。

## 7. 已知缺陷与未验证

| 类型 | 内容 | 建议 |
|---|---|---|
| 已修（最小 UI 修正） | `apps/web/app/layout.tsx` 页脚硬编码 `http://localhost:8000/docs` 与 "Phase 11 显式反馈"；`app/page.tsx` 的"后端接口文档"按钮指向同一地址；首页徽标另有 "Phase 8 · 推荐闭环"。生产 `/docs` 已关闭，这些入口点了就是连接失败 | 已改：两处链接按 `process.env.NODE_ENV !== "production"` 条件渲染（构建期静态替换，生产产物中被摇掉）；页脚改为 "WearMind · 数字衣柜与每日穿搭建议"；首页徽标改为 "数字衣柜 · 每日穿搭"。**只改展示，未动业务逻辑** |
| 仍未处理（非阻塞） | `app/page.tsx` "关于当前阶段" 段落仍是"骨架版本"的开发期自述，`STATUS` 里"前端骨架/后端骨架"等条目也是工程口径 | 属产品文案重写，超出本轮范围；试用前如需对外，需单独一轮文案修改 |
| 未验证 | 容器内启动、Caddy 语法、TLS、413、XFF、Secure Cookie 实链路 | 见 §6 |
| 未验证 | 镜像内 `uv sync --frozen` 是否一次成功（源码 COPY 顺序已按 workspace 打包要求调整，但没构建过） | #3 |
| 未验证 | 依赖漏洞基线 | #7 |
| 债务 | 注册无开关；限流/工作流为进程内；图片只本地卷；`worker_runs` 30 天后清理 | 已登记，不在本轮扩展 |
| 注意 | 前端构建在 Windows/Git Bash 下需 `MSYS_NO_PATHCONV=1` | 写进验证步骤 |
