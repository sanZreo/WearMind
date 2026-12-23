# Phase 16：最小管理员后台（实施设计）

> 本文只写**实施必须钉死的口径**：权限矩阵、账号状态、事务边界、接口与审计。
> 不重复路线图 §Phase 16 的背景说明。路线图该节列出的"不做项"同样有效。

## 1. 两类角色与账号状态

| 概念 | 取值 | 存在形式 | 谁能改 |
|---|---|---|---|
| 角色 | `user` / `admin` | `users.role`（`VARCHAR(16)` + CHECK） | **只有受控 CLI**（`scripts/admin_cli.py`）；没有任何 HTTP 端点可改角色 |
| 状态 | `active` / `disabled` | `users.status`（同上） | 管理员 API（需密码确认）或 CLI |

- 迁移给既有行写默认值 `user` / `active`：**不自动提权**，也不因为"库里第一个用户"而特殊化。
- 角色与状态**每次请求都从数据库读**（`identity._context_from_session` 已按 PK 取 `users` 行）。
  因此授权、撤权和停用都在下一个请求生效，不依赖会话里缓存的副本。
- 停用的语义是"拒绝访问"，**不是删除**：`items` / `images` / `outfits` / 偏好等数据原样保留。
- 恢复（`disabled → active`）**不复活**已撤销会话：停用时已把该用户全部会话置为
  `revoked_reason='admin'`，`revoked_at` 不可回退，恢复后必须重新登录。

## 2. 权限矩阵

| 能力 | 游客 | 普通用户 | 管理员 |
|---|---|---|---|
| 注册（开关 `open`） | 允许 | 允许 | 允许 |
| 注册（开关 `closed`） | 403 `registration_closed` | 同左 | **同左**（管理员不绕过） |
| 本人衣柜 / 推荐 / 历史 / 反馈 / 偏好 | 401 | 允许 | 允许（**仅本人数据**） |
| `GET /admin/overview`、`GET /admin/users`、`GET /admin/audit` | 401 | 403 `admin_required` | 允许 |
| `POST /admin/users/{id}/disable`、`/enable`、`/revoke-sessions` | 401 | 403 | 允许 + 密码确认 |
| `PUT /admin/registration` | 401 | 403 | 允许 + 密码确认 |
| 读他人衣物照片 / 偏好 / 穿搭历史 / 模型输入输出 | 401 | 403 | **无此接口**：管理面只返回列表必要字段，不提供任何"读别人内容"的路由 |
| 硬删除用户 / 批量删除 / 代登录 / 改库 / 执行命令 / 在线改密钥 | — | — | **均不提供** |

顺序：`require_authenticated_session`（401）→ `require_admin`（403）→ `require_csrf`
（有会话即强制）→ `enforce_admin_write_limit`。写路由另挂 `require_origin`。
「未登录先 401、普通用户才 403」是刻意的：403 不能出现在"根本没登录"的响应里，
否则前端会把"没登录"当成"权限不足"。

## 3. 两条不可退让的守卫

| 守卫 | 规则 | 并发下如何成立 |
|---|---|---|
| 不能停用自己 | 目标 `public_id == 操作者 public_id` → 409 `admin_operation_conflict` | 同一事务内比较，读自己必然一致 |
| 不能移除最后一个有效管理员 | 目标是 `admin` 且 `status='active'` 且当前有效管理员数 `<= 1` → 409 | 管理写操作全程持 `pg_advisory_xact_lock(k)`，把"数一遍 + 改一行"串行化 |

`k` 是固定常量（不是每用户一把锁）：受保护的是"管理员集合"这个全局不变量，
按用户加锁会让"A 停用 B、同时 C 停用 A"两条事务各自通过。
`pg_advisory_xact_lock` 随事务自动释放，不需要 `finally` 解锁，也不会因为异常泄漏锁。

## 4. 事务边界

| 层 | 是否 commit | 内容 |
|---|---|---|
| 路由（`api/v1/routes/admin.py`） | **否** | 只取参数、调服务、返回 |
| `admin_service` | **是**（唯一拥有者） | 取锁 → 校验 → 改状态 → 撤销会话 → 写审计 → commit |
| `admin_service.grant_role / revoke_role`（CLI 用） | **是** | 同上（无 HTTP、无请求 ID） |
| `session_service.revoke*` | 否（D17 不变） | 只发 SQL |
| `settings_service.set_registration_open` | **是** | 写 `system_settings` + 审计同事务 |

- 审计与状态变更**同一个事务**：审计写不进去就整体回滚。理由是"操作已发生但没有
  痕迹"比"操作没发生"更难善后。
- 任何异常路径都 `rollback()` 后上抛原件；**不把异常翻译成成功**。
- 撤销会话用 `reason='admin'`（`REVOKED_REASONS` 里已有此值，不需要迁移枚举）。

## 5. 注册开关

- 存储：`system_settings(key TEXT PRIMARY KEY, value TEXT, updated_at, updated_by_user_id)`。
  单行 `key='registration_open'`，值 `'true'` / `'false'`。
- **缺行 = 开**：迁移不写这一行，保证升级后行为与升级前一致（避免"迁移完就没人能注册"）。
- 判定点在 `auth_service.register` 的**最前面**（早于邮箱规范化与 Argon2）：关闭时连
  一次哈希都不做，也不泄露"这个邮箱是否已存在"。
- 变更必须：管理员 + `Origin` + CSRF + 密码确认 + 审计。前端与 API 一致，不靠隐藏按钮。

## 6. 管理接口

前缀 `/api/v1/admin`，全部要求管理员。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/overview` | API/DB 健康（复用 `check_database`）、Worker 最近 5 条任务、`pending`/`dead` 墓碑计数。**不含**日志、SQL、路径、配置值 |
| GET | `/users?q=&limit=&offset=` | 分页 + 有限搜索（`public_id` 前缀 / 展示名包含，均 `ILIKE` 转义）。字段：`public_id, display_name, email_masked, role, status, created_at, last_seen_at` |
| POST | `/users/{public_id}/disable` | 停用 + 撤销全部会话（`admin`）；body `{confirm_password}` |
| POST | `/users/{public_id}/enable` | 恢复；**不**复活会话；body `{confirm_password}` |
| POST | `/users/{public_id}/revoke-sessions` | 只撤会话，返回撤销条数；body `{confirm_password}` |
| GET | `/registration` | `{open: bool}` |
| PUT | `/registration` | `{open: bool, confirm_password}` |
| GET | `/audit?limit=` | 最近审计（默认 50，上限 200），只读 |

列表里邮箱**打码**（`a***@example.com`）：管理员需要"确认是这个人"，不需要拿到完整地址。
展示名由用户自填，渲染时必须转义（与设备列表的 `user_agent` 同一条规则）。

## 7. 审计

表 `admin_audit_log`：

| 列 | 说明 |
|---|---|
| `actor_user_id` / `actor_public_id` | 操作者。`public_id` 另存一份快照，避免将来删号后审计断链 |
| `action` | `user.disable` / `user.enable` / `user.revoke_sessions` / `registration.close` / `registration.open` / `role.grant` / `role.revoke` |
| `target_user_id` / `target_public_id` | 目标（角色变更与账号操作必有；注册开关为空） |
| `result` | `ok` / `denied` / `failed` |
| `error_class` | `failed` 时的异常类名，仅类名 |
| `request_id` | HTTP 请求 ID；CLI 为 `cli` |
| `created_at` | 数据库时钟 |

**不记录**：邮箱、密码、`secret_hash`、令牌、Cookie、UA、IP、被操作对象的内容。
保留期 `ADMIN_AUDIT_RETENTION_DAYS`（默认 180 天），由 `admin_service.purge_audit()`
显式调用（不接后台任务，避免扩大本阶段范围）。

## 8. 引导与事故处理

```bash
# 首位管理员（受控、一次性；口令与角色都不经 HTTP）
uv run python scripts/admin_cli.py grant --email you@example.com
# 或按 public_id 指定（避免在 shell 历史里出现邮箱）
uv run python scripts/admin_cli.py grant --public-id <uuid>

# 查看当前管理员
uv run python scripts/admin_cli.py list-admins
# 撤权（不允许撤掉最后一个有效管理员）
uv run python scripts/admin_cli.py revoke --public-id <uuid>
# 受控建号：口令两次输入、不回显、无默认口令
uv run python scripts/admin_cli.py create-user --email friend@example.com
# 忘记密码：离线重置口令并强制下线（不验旧口令；写 user.reset_password 审计）
uv run python scripts/admin_cli.py reset-password --email friend@example.com
```

事故处理：若管理员账号被误停用但库里仍有另一个管理员，用该管理员在后台恢复；
若一个都不剩，用 `grant` 重新授予（CLI 直连数据库，不需要任何 HTTP 权限），
再用 `list-admins` 复核。

## 9. 受控试用的验收增补（在 Phase 14 门槛表上追加）

| 项 | 要求 | 为什么 |
|---|---|---|
| 注册开关 | 对外受控试用**必须关闭**；关闭后用 curl 直打 `/auth/register` 必须 403 | 试用期的账号应由管理员点对点发放，公开注册意味着无法控制"谁在用" |
| 管理员 | 只给实际负责运维的人；每加一个就多一条可停用别人的会话 | 管理面能踢人下线，等同于"账号可用性的最终裁决权" |
| 审计 | 每周看一眼 `GET /admin/audit`；出现连续 `denied` 要问一句为什么 | 拒绝记录是"有人在试探"的最早信号 |
| 保留期 | `ADMIN_AUDIT_RETENTION_DAYS` 默认 180；如需合规留档，调大并外部归档 | 过期即物理删除，没有回收站 |
| 建号 | 关闭注册后只用 `admin_cli.py create-user`；口令由本人渠道传递 | 口令不进命令行、不进日志、不进聊天记录 |
| 事故 | 管理员被误停用：用另一个管理员恢复；一个不剩：`grant` 重新授予后 `list-admins` 复核 | CLI 直连数据库，不依赖任何 HTTP 权限 |

**仍未具备的（不要在试用中承诺）**：邮箱验证与找回密码、MFA、删除账号、多实例共享限流、
图片异地存储、审计告警。这些在 Phase 14 的门槛表里已列为公开注册/多实例的前置条件，
本阶段没有改变它们的结论。
