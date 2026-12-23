# Phase 3：正式身份认证与授权 —— 方案比较与威胁模型

- 日期：2026-10-25
- 版本：**v2（安全复审修订）**。v1 → v2 的主要变化：CSRF 令牌从「跨源 double-submit Cookie」改为「初始化接口下发 + 会话绑定 HMAC 令牌」；会话滑动续期补齐并发与 Cookie 同步规则；开发身份与认证测试矩阵分环境明确；限流补齐部署假设；新增接口级来源校验矩阵。完整差异见 `docs/planning/phase3-auth-design-review.md`。
- 状态：**设计稿，等待审核。尚未编写任何认证代码，未新增依赖，未建表，未改接口，未改配置。**
- 依据：`docs/planning/WearMind-Project-Roadmap.md` §Phase 3、`docs/planning/00-architecture-plan.md` B.7 Q1 与 G.1 第 5 项
- 前置阶段：Phase 2（`UserContext` / `ItemRepository` / 开发身份注入 / 衣物 CRUD，104 项测试）

---

## 0. 一句话结论

> **推荐：服务端有状态会话（不可伪造的随机令牌，放 `HttpOnly` Cookie）+ 邮箱密码（Argon2id）+ 数据库会话表 + 服务端可验证的 CSRF 令牌（`Origin` 校验 + 会话绑定 HMAC 令牌两层）。**
>
> 不使用 JWT 作为浏览器侧会话载体。理由是：本项目的第一个硬需求是**撤销**（退出登录、改密后踢掉旧会话、账号删除），而 JWT 的自包含特性让撤销必须借助额外的黑名单表 —— 那就等于既写了一张会话表、又保留了令牌泄漏无法撤回的风险，复杂度换不到收益。
>
> CSRF 令牌**不再放在可被前端 JavaScript 读取的 Cookie 里**（跨源时前端根本读不到 API 子域的 Cookie，见 §1.1），改为由初始化接口在响应体中下发、前端存内存、请求时回填 `X-CSRF-Token`；令牌用**会话令牌的哈希作为 HMAC 密钥**生成，因此天然绑定会话、无需新增数据库列、也无需新增配置密钥。
>
> 第三阶段只做「邮箱 + 密码 + 会话」，**不做**找回密码、邮箱验证、OAuth 登录。这些留到有邮件通道或明确需求之后。

---

## 1. 现状基线（实测，非推测）

改代码前必须先承认现状，否则容易把「已有」当成「已够用」。

| 项 | 现状 | 位置 | 判定 |
|---|---|---|---|
| 身份载体 | `UserContext`（`frozen=True, slots=True`），含 `user_id` / `public_id` / `origin` | `apps/api/app/core/user_context.py` | ✅ 可直接复用，认证只需换解析来源 |
| 身份来源 | 只有 `development_identity`，需 `APP_ENV=development` + `DEV_USER_ENABLED` + `DEV_USER_PUBLIC_ID` 三者同时成立 | `app/core/config.py::development_identity_allowed` | ⚠️ **不是认证** |
| 生产环境防护 | `APP_ENV=production` 且 `DEV_USER_ENABLED=true` → `Settings` 构造期抛 `ValueError`，启动即失败 | `app/core/config.py::_guard_development_identity` | ✅ 已有，Phase 3 应保留并加回归测试 |
| 身份解析入口 | `resolve_user_context(session)`，唯一 | `app/services/identity.py` | ⚠️ 只有一处要改，但**签名会变**：它必须能拿到 `Request` 才读得到 Cookie（T7、§17） |
| 依赖注入 | `get_user_context` → `UserContextDep`；仓储 `get_item_repository` | `app/api/deps.py` | ✅ 替换点已隔离 |
| 数据隔离 | `ItemRepository` 所有查询强制带 `user_id`；跨用户访问返回 404 而非 403 | `app/repositories/item_repository.py` | ✅ Phase 2 已建好第一道防线 |
| `users` 表 | `id` / `public_id` / `display_name` / 时间戳。**无 email、无密码、无令牌字段** | `app/models/user.py` | ❌ 需扩表或新增子表 |
| 认证相关依赖 | **零**。`pyproject.toml` 只有 fastapi / uvicorn / pydantic / pydantic-settings / sqlalchemy / alembic / psycopg | `apps/api/pyproject.toml` | ❌ 需引入密码哈希库 |
| 错误响应 | 统一 `AppError` → `{code, message, details}`；已有 `AuthenticationRequired`(401, `authentication_required`) | `app/core/errors.py` | ✅ 复用，补 `invalid_credentials` |
| 未认证行为 | `development_identity_allowed=False` 时抛 `AuthenticationRequired` → 401，**不会退化成默认用户** | `app/services/identity.py` | ✅ 已符合"未登录不能访问" |

**结论：Phase 3 不需要动 `ItemRepository`、不需要动 `items` 路由、不需要动 `UserContext` 的语义。**
只需要：① 新增凭据与会话表；② 新增认证路由；③ 把 `get_user_context` 的实现从"读配置"换成"读会话"，**并让它底层的 `resolve_user_context` 能拿到 `Request`**（现签名只有 `session`，取不到 Cookie —— 见 T7、§17）。

### 1.1 当前部署形态对 Cookie 的影响（容易踩）

| 环境 | 前端 | 后端 | 站点关系 | Cookie 可用性 |
|---|---|---|---|---|
| 本地开发 | `http://localhost:3000` | `http://localhost:8000` | **同站**（`localhost`），**跨源**（端口不同） | Cookie 可写；但必须 `credentials: 'include'` + CORS `allow_credentials=True` + 精确 origin（不能用 `*`） |
| 生产（建议） | `https://www.example.com` | `https://api.example.com` | **同站**（eTLD+1 相同），**跨源** | 同上，且必须 HTTPS + `Secure` |

> 关键判断：**"跨源"不等于"跨站"**。`SameSite=Lax` 依赖的是"站"（eTLD+1），所以当前 localhost:3000→8000 与未来的 www↔api 都能正常工作。
> 但这同时意味着：**同一 eTLD+1 下的兄弟子域（例如被攻陷的 `blog.example.com`）属于"同站"**，`SameSite=Lax` 拦不住它发起的 CSRF。因此不能只靠 `SameSite` 防 CSRF，必须叠加 `Origin` 校验 —— 见 §9。

**这条部署形态直接否决了 v1 的 CSRF 方案（复审问题 1）**：

| 事实 | 后果 |
|---|---|
| `document.cookie` 只能读到**当前源**可见的 Cookie | `www.example.com` 的 JS 读不到 `api.example.com` 设置的 Cookie，**无论是否 `HttpOnly`** |
| v1 的 `wm_csrf` 是 `api` 域下的 host-only Cookie，且要求前端读取 | 在生产形态下**根本读不到** → double-submit 无法成立 |
| 唯一能让前端读到的方式：把 `Domain` 设为父域 `.example.com` | 这会让该 Cookie 对**所有子域**可写可读，等于把 CSRF 令牌暴露给同站任意子域（正是 §3.2 T3 假设的失陷面），并让"子域种 Cookie 覆盖"成为现实攻击 |

> 结论：**不采用父域 Cookie。** CSRF 令牌改走响应体下发（§9.3）。本地开发（同站不同端口）下 v1 能跑通，这正是"本地测试通过、上线即失效"的典型陷阱 —— 复审要求以生产形态为准设计，本地只作为验证环境。

---

## 2. 攻击面与信任边界

```
┌──────────────┐  ①  浏览器  ┌────────────────┐  ②   HTTP   ┌─────────────────┐
│  用户浏览器   │ ─────────→ │ Next.js 前端    │ ──────────→ │ FastAPI 后端     │
│ (可能被 XSS)  │            │ (不可信渲染层)   │  Cookie+TLS │ (唯一权威)       │
└──────────────┘            └────────────────┘             └────────┬────────┘
       ▲                                                              │ ③
       │ ⓪ 攻击者控制的页面 / 恶意扩展 / 同站子域                      │
       │                                                              ▼
       │                                                    ┌─────────────────┐
       └────────── 伪造请求（CSRF）──────────────────────────│ PostgreSQL      │
                                                            │ users / sessions│
                                                            └─────────────────┘
```

| 边界 | 信任假设 | 违反后果 |
|---|---|---|
| ⓪ → ① 浏览器环境 | **不可信**。可能被 XSS、恶意扩展、同站子域污染 | 能读到的令牌即被盗 |
| ① → ② 网络 | 生产必须 TLS；本地可降级 | 中间人窃取 Cookie |
| ② 前端 | **只做渲染，不做授权判断**。前端隐藏按钮不算权限控制 | 隐藏 UI 后直接调 API 即可越权 |
| ② → ③ 数据库 | 可信。会话与凭据的**唯一**权威 | 库被读 = 全部会话失效（因此令牌只存哈希） |

**铁律（延续 Phase 2 的三条硬性架构规则）**：`UserContext` 只能由后端从**服务端可验证的凭据**构造；任何来自请求体、查询参数、普通请求头的用户标识一律不采信。

---

## 3. 威胁模型

### 3.1 资产

| 编号 | 资产 | 敏感度 | 落在哪 |
|---|---|---|---|
| A1 | 用户衣物数据（名称、品类、颜色、将来的图片） | 高（个人生活信息） | `items` 表 + 将来的文件存储 |
| A2 | 用户身份（邮箱、`public_id`、展示名） | 中高（可用于撞库/社工） | `users` / `auth_identities` |
| A3 | 密码 | **最高**（用户往往复用） | 只以 Argon2id 哈希存在 |
| A4 | 会话令牌 | 高（持有即等于登录态） | Cookie（明文仅存于客户端）+ 数据库（只存哈希） |
| A5 | 数据库连接串、模型 API Key | 高 | `apps/api/.env`（已忽略，不入库） |
| A6 | 服务可用性 | 中 | 后端进程 / PostgreSQL |

### 3.2 攻击者

| 编号 | 攻击者 | 能力 | 最关心的目标 |
|---|---|---|---|
| T1 | 未认证的互联网用户 | 可任意调用公开接口 | 枚举账号、撞库、抢注 |
| T2 | 已注册的普通用户 | 有合法会话 | **横向越权**：读别人的衣物（最高优先级） |
| T3 | 同站子域/供应链被攻陷 | 能发起同站请求 | CSRF、窃取 Cookie |
| T4 | 能执行 XSS 的攻击者 | 能在页面内跑 JS | 读 `localStorage`、伪造请求 |
| T5 | 拿到数据库快照的人 | 离线读全库 | 还原密码、复用会话 |
| T6 | 本机其他进程/误配置 | 读 `.env`、改环境变量 | 用开发身份绕过认证 |
| T7 | 日志/报错泄漏 | 读日志、看错误页 | 从日志里捞令牌或密码 |

### 3.3 STRIDE 分解

| 类别 | 本项目的具体形态 | 对策（编号对应 §15 任务） |
|---|---|---|
| **S**poofing 冒充 | 伪造 Cookie；猜令牌；用开发身份冒充 | 256-bit 随机令牌；只存哈希；开发身份三重环境门禁（T2, T8a） |
| **T**ampering 篡改 | 改 `user_id` / `public_id` / `item_id` 提权 | 身份只从会话推导；仓储强制 `WHERE user_id=?`（已实现）；越权返回 404（T7） |
| **R**epudiation 抵赖 | 说不清"谁在什么时候登录/退出" | 结构化审计事件，只记事件与 `public_id`，不记凭据（T9） |
| **I**nformation disclosure 信息泄漏 | 登录报错区分"账号不存在/密码错"；日志打印令牌；响应体回显密码 | 统一 `401 invalid_credentials`；日志脱敏（已有 `***` 掩码实践）；Pydantic `extra="forbid"` + 响应模型不含敏感字段（T5, T9） |
| **D**enial of service 拒绝服务 | 暴力破解登录；超长密码打爆 Argon2 | 登录限流 + 指数退避；密码长度上限 128 字符（T6） |
| **E**levation of privilege 提权 | 会话固定；改密后旧会话仍有效；`origin` 被伪造成 `authenticated` | 登录时**换发新令牌**；改密撤销其他会话；`origin` 由服务端赋值（T3, T8b） |

### 3.4 关键滥用场景（逐条给结论）

| # | 场景 | 若不做会怎样 | 对策 | 残余风险 |
|---|---|---|---|---|
| U1 | 攻击者拿 A 的 `item_id` 调 `GET /items/{id}` | 读到 A 的衣物 | 仓储 `WHERE id=? AND user_id=?`，0 行 → 404。**已实现** | 无（除非仓储被绕过） |
| U2 | 攻击者在请求体里塞 `user_id` 指定别人 | 直接写进别人的衣柜 | `ItemCreate` `extra="forbid"` + 仓储签名不收 `user_id`。**已实现** | 无 |
| U3 | 攻击者构造 `Cookie: wm_session=<猜的>` | 猜中即登录 | 32 字节 `secrets.token_bytes` + 只存 SHA-256；猜中概率可忽略 | 无 |
| U4 | 攻击者从库里拿到 `sessions` 表 | 直接当令牌用 | 库存的是 **SHA-256 哈希**，不是令牌本身 | 库被读仍需穷举原像，不可行 |
| U5 | 恶意站点诱导用户点击，发起 `POST /items` | 以用户身份建数据 | `SameSite=Lax`（跨站 POST 不带 Cookie）+ `Origin` 精确白名单 + 会话绑定的 `X-CSRF-Token` + 写接口强制 `Content-Type: application/json`（触发预检） | 老浏览器忽略 `SameSite` → 靠 `Origin` 兜住；因此 `Origin` 是**必需**而非可选 |
| U6 | 同站子域（`blog.example.com`）发起 CSRF | `SameSite` 不管用（同站） | `Origin` 必须精确匹配白名单；不带 `Origin` 的写请求直接拒绝。该子域也无法**读取** `api.example.com` 的 `/auth/csrf` 响应（CORS 白名单不含它），因此拿不到有效令牌 | 若攻击者能控制 `Origin`（浏览器强制，不能） |
| U6b | **Login CSRF**：诱导受害者用攻击者的凭据登录 | 受害者后续上传的私密照片进了攻击者的账号；或诱导注册 | 登录/注册同样强制 `Origin` 校验 + 强制 `Content-Type: application/json`；注册不返回受害者账号信息 | 无（见 §9.6 为何此处不要求 CSRF 令牌） |
| U7 | XSS 读走令牌 | 长期冒充 | `HttpOnly` 让 JS 读不到会话 Cookie；`HttpOnly` 是**本方案的核心收益** | XSS 仍可"代用户发请求"，且**能读到内存中的 CSRF 令牌**（它本来就在 JS 侧）—— 但拿到 CSRF 令牌并不比"直接发请求"更强，故不构成额外损失。防线是 CSP 与不引入不可信脚本，属 Phase 6 硬化 |
| U8 | 撞库：拿别的站泄露的邮箱密码来试 | 账号被接管 | Argon2id 慢哈希 + 登录限流 + 统一错误（不告诉攻击者"这个邮箱存在"） | 无法根除，只能降速 |
| U9 | 攻击者遍历邮箱判断谁注册过 | 拿到用户名单 | 登录失败统一 `401`；注册冲突返回 `409 email_taken`（**已知并接受**，见 §10 末尾） | 注册接口天然会泄漏存在性，用 5 次/小时/IP 限流压制，不做假的 202 |
| U10 | 登录前先在受害者浏览器里塞一个固定会话 ID | 会话固定攻击 | 登录成功一律**新建**会话、不沿用任何客户端提供的会话 ID | 无 |
| U11 | 改密后旧设备仍在线 | 被盗账号无法收回 | 改密时撤销该用户**其他所有**会话 | 当前设备保留，需在响应里明确告知 |
| U12 | 误把 `APP_ENV` 配成 `development` 就上线 | 开发身份直接放行 | `Settings` 构造期拒绝 + 启动日志打印 `auth_mode` + 生产检查清单 | 人为配错仍可能，靠部署检查兜 |
| U13 | 日志里打出 `Authorization` / Cookie / 密码 | 日志成为凭据仓库 | 只记 `public_id` 与会话 `id`（整数），永不记令牌；请求日志中间件显式跳过 `cookie` / `set-cookie` | 无 |
| U14 | 账号删除后数据残留 | 违反"删除账号即清除衣物"的设计承诺 | `users` → `items` `ON DELETE CASCADE`（已实现）；`sessions` / `auth_identities` 同样 `CASCADE` | 文件存储需在 Phase 4 单独处理 |
| U15 | 用户上传的衣物图片被发到第三方视觉模型 | 隐私外泄 | 属 Phase 4/6 范围；本阶段只在文档立规：**未经用户明示同意不得外传** | — |

---

## 4. 方案比较

### 4.1 候选

| 代号 | 方案 | 令牌形态 | 状态存放 |
|---|---|---|---|
| **A** | 服务端会话 + 不透明随机令牌（Cookie） | 256-bit 随机串 | 数据库 `sessions` 表 |
| **B** | JWT 放 `HttpOnly` Cookie | 自包含签名令牌 | 无状态（可选黑名单） |
| **C** | JWT 放 `Authorization: Bearer`（前端存 `localStorage`） | 自包含签名令牌 | 无状态 |
| **D** | 第三方 OAuth / OIDC（GitHub、Google） | 由 IdP 签发 | 无状态或会话 |
| **E** | Passkey / WebAuthn（无密码） | 挑战-响应 | 公钥存库 |

### 4.2 评分表

评分：★★★ 优 / ★★ 可接受 / ★ 差。「权重」按本项目实际需求给定（撤销与 XSS 权重最高）。

| 维度 | 权重 | A 服务端会话 | B JWT-Cookie | C JWT-localStorage | D OAuth | E Passkey |
|---|---|---|---|---|---|---|
| 即时撤销（退出/改密/删号） | **高** | ★★★ 删一行即可 | ★ 需黑名单表，且要额外查询 | ★ 同 B | ★★ 依赖 IdP，本地仍需会话 | ★★★ |
| XSS 下令牌可被 JS 读取 | **高** | ★★★ `HttpOnly` 读不到 | ★★★ `HttpOnly` | ★ `localStorage` 直接可读 | ★★ | ★★★ |
| CSRF 风险 | 高 | ★★ 需 `SameSite`+`Origin`+token | ★★ 同 A | ★★★ 无（不用 Cookie） | ★★ | ★★ |
| 实现复杂度 | 中 | ★★★ 一张表 + 一次 SELECT | ★★ 要管签名/算法/时钟/刷新 | ★★ 同 B + 前端存储决策 | ★ 要接 IdP、回调、账号绑定 | ★ 挑战流程 + 设备兼容 |
| 依赖与密钥管理 | 中 | ★★★ **零密钥**（随机串不需签名） | ★★ 要管 `JWT_SECRET` 轮换 | ★★ 同 B | ★★ client_secret | ★★ |
| 多设备/多端管理 | 中 | ★★★ 天然按会话行管理 | ★ 只能靠 `jti` 黑名单曲线实现 | ★ 同 B | ★★ | ★★ |
| 水平扩展（无状态） | 低 | ★★ 每次请求 1 次索引查询 | ★★★ | ★★★ | ★★ | ★★ |
| 离线/断网可用 | 低 | ★ 需查库 | ★★★ | ★★★ | ★ | ★ |
| 与现有代码契合度 | 中 | ★★★ 只改 `get_user_context`（其底层签名会变） | ★★ 同 | ★★ | ★ 需新增账号绑定表 | ★ 需 HTTPS 强制 |
| 用户可用性（本地单机） | 低 | ★★★ 邮箱密码即可 | ★★★ | ★★★ | ★★ 要跳转外部 | ★ 要生物识别设备 |
| **加权结论** | | **✅ 选 A** | 次选 | ❌ 排除 | 后续可选 | 后续可选 |

### 4.3 逐项分析（只写决定性理由）

**为什么不用 JWT（B/C）**

1. **第一个硬需求就是撤销。** 路线图验收项明确要求「登录、退出、过期、撤销」都有测试。JWT 一旦签发，在 `exp` 前始终有效。要支持"退出即失效""改密踢掉旧会话""账号删除立即生效"，就必须维护一张 `revoked_jti` 表或 `token_version` 字段 —— **照样要查库**，那 JWT 唯一的优势（无状态）就消失了，反而多背一套签名/算法/时钟偏移的坑。
2. **多一个密钥就多一个泄漏面。** `JWT_SECRET` 要生成、要轮换、要保证所有实例一致；轮换时旧令牌全废。方案 A **压根没有签名密钥** —— 令牌本身就是高熵随机数，安全性来自"不可猜"而非"不可伪造"。
3. **`alg: none` / 算法混淆**是 JWT 的经典事故源，虽然成熟库已默认规避，但少一个可踩的坑就是收益。
4. **C 方案直接排除**：`localStorage` 里的令牌任何 XSS 都能读走，且无法用 `HttpOnly` 保护。对"存用户私密衣物照片"的应用，这是不可接受的基线。

**为什么不用 OAuth/OIDC（D）**

技术上更"现代"，但本项目当前是**小规模多用户应用**（开放注册，但用户量预期在几十人以内）：引入 GitHub/Google 登录意味着要注册 OAuth App、处理回调域名、做账号绑定与解绑、处理 IdP 不可用时的降级 —— 全是当前不需要的复杂度，且**没有解决授权问题**（OAuth 只回答"你是谁"，不回答"这件衣服是不是你的"，后者仍靠仓储隔离）。

保留扩展位：数据模型上用 `auth_identities(provider, subject)` 多行设计，将来加 `github` / `google` 只是插入新行，不动 `users` 与 `items`。

**为什么不用 Passkey（E）**

体验最好、抗钓鱼最强，但要求 HTTPS（本地开发要绕）、要求设备支持、且丢失设备后的恢复流程复杂。适合作为**后续增强**，不适合作为第一个认证实现。

---

## 5. 推荐方案（方案 A 的具体形态）

```
登录 POST /auth/login          （无 Cookie 可用，见 §9.6 预认证规则）
  ├─ 校验 Origin 在白名单；要求 Content-Type: application/json
  ├─ 限流（IP + 账号）+ 并发哈希上限（§8.1）
  ├─ 查 auth_identities(provider='password', subject=normalize_email(email))
  ├─ 不存在 → 仍执行一次等参数的假哈希校验（§10.3），返回统一 401
  ├─ Argon2id 校验失败 → 统一 401（不区分"无此账号"与"密码错"）
  ├─ 成功 → 新建 session（32B 随机令牌），存 SHA-256 哈希
  └─ 200 { user }                        ← T4 阶段响应只有 user（D21）
       + Set-Cookie: wm_session=<raw>; HttpOnly; Path=/; SameSite=Lax; Max-Age=604800; [Secure]

首次进入 / 刷新页面 / 令牌过期后重新取（**T8a 起才存在该端点**）
GET /auth/csrf                  （需有效会话）
  └─ 200 { csrf_token, expires_in }     Cache-Control: no-store

写请求 POST/PATCH/DELETE /items
  ├─ 1. Origin 校验（缺失即拒绝）
  ├─ 2. 解析会话：Cookie → SHA-256 → 查 sessions.token_hash
  │     └─ 无此哈希 / 已撤销 / 过绝对期 / 过空闲期 → 401 + Set-Cookie 清除
  ├─ 3. 校验 X-CSRF-Token：HMAC 以 session_token_hash 为密钥，覆盖 nonce+ts
  │     └─ 缺失 / 不匹配 / 过 TTL → 403 csrf_token_missing | csrf_token_invalid | csrf_token_expired
  │        （§10 的三个码；**不合成一个** `csrf_validation_failed` —— v1 的名称已废弃）
  ├─ 4. 节流滑动续期：条件 UPDATE 命中时，同一响应里重发 Set-Cookie（§7.2）
  └─ 5. 构造 UserContext(origin=authenticated, session_id=...) → 仓储
```

> **阶段标注（2026-10-26 裁决 D21/D26）**：上图是**目标态**，不是"一个阶段全部落地"。
> T4 只落 `POST /auth/register` + `POST /auth/login`（响应体 `{ user }`，**不含 `csrf_token`**，
> 另加最小 `Origin` 校验）；`/auth/csrf` 与响应体里的 `csrf_token` 归 **T8a**；
> `GET /auth/me` / `GET /auth/sessions` 归 **T7**；`logout` / `DELETE /auth/sessions/{id}` /
> `POST /auth/password` 归 **T8b**。端点级归属见 §14 的脚注，任务级见 §15。

**选它的三条决定性理由**

1. **撤销是一行 `UPDATE ... SET revoked_at = now()`**，没有"令牌还在有效期内但我已踢人"的窗口。
2. **没有签名密钥**，少一个必须轮换、必须保密的配置项。
3. **改动面最小**：`UserContext` / `ItemRepository` / `items` 路由全部不动，只改 `get_user_context` 及其底层 `resolve_user_context`（**后者的签名会变** —— 必须能拿到 `Request` 才读得到 Cookie，见 T7、§17。所以"零签名变更"这个说法不成立，改动仍局限在身份解析一处）。

> 第 2 条的连带好处：会话一被撤销，CSRF 令牌的 HMAC 密钥（= 会话令牌哈希）就随会话失效，**不需要单独维护 CSRF 撤销列表** —— 见 §9.3。

---

## 6. 数据模型（设计，未迁移）

### 6.1 为什么不把 `email` / `password_hash` 直接加到 `users`

| 方案 | 优点 | 缺点 |
|---|---|---|
| 直接加列到 `users` | 少一张表、少一次 JOIN | `users` 变成"账号 + 凭据"混合体；将来加 OAuth 时 `password_hash` 对本就用不上密码的用户只能为 `NULL`，语义含糊；一个用户想绑多种登录方式时无处可放 |
| **独立 `auth_identities`（推荐）** | 一个用户可挂多条身份（密码 + GitHub + Google）；`secret_hash` 只在 `provider='password'` 时有值；加 provider 只加 CHECK 值 | 多一张表、登录多一次 JOIN（可忽略） |

选独立表。理由与 Phase 1 拒绝把颜色做成枚举一致：**给最可能演化的维度留出结构**。

### 6.2 `auth_identities`

> **已迁移（2026-10-26 / T2）：revision `af37d9912ee1`。** 实现见 `apps/api/app/models/auth_identity.py`。数据库里的约束名与本表逐字一致：`uq_auth_identities_provider_subject`、`ck_auth_identities_provider_valid`、`ck_auth_identities_secret_required`、`ix_auth_identities_user_id`、`fk_auth_identities_user_id_users`（`ON DELETE CASCADE`）。`alembic check` exit 0 证明模型元数据与库结构零漂移。**`UNIQUE (user_id, provider)` 没有加**（决策 D15，§18.6）。

| 字段 | 类型 | 约束 | 理由 |
|---|---|---|---|
| `id` | `BIGINT` | PK, `IDENTITY` | 与 `users` / `items` 一致 |
| `user_id` | `BIGINT` | `NOT NULL`，FK → `users.id` `ON DELETE CASCADE` | 删号即清凭据 |
| `provider` | `VARCHAR(32)` | `NOT NULL`，`CHECK IN ('password','github','google')` | 用 VARCHAR+CHECK 而非原生 ENUM（同 Phase 1 §4 的理由：加值只需改 CHECK） |
| `subject` | `VARCHAR(255)` | `NOT NULL` | provider 内的唯一标识。`password` 时为**规范化后的邮箱**（小写、去空格） |
| `secret_hash` | `VARCHAR(255)` | `NULL` | 仅 `password` 用，存 Argon2id 的 PHC 字符串（自带参数与盐）。其他 provider 为 `NULL` |
| `email_verified` | `BOOLEAN` | `NOT NULL DEFAULT false` | 预留。当前无邮件通道，注册后直接为 `false` 但**不阻塞登录**（决策 D3） |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `NOT NULL` | 同现有表 |

约束与索引：

| 名称 | 定义 | 作用 |
|---|---|---|
| `uq_auth_identities_provider_subject` | `UNIQUE (provider, subject)` | 同一 provider 下标识唯一 = 不能重复注册同一邮箱 |
| `ck_auth_identities_provider_valid` | `provider IN (...)` | 挡住拼写错误 |
| `ck_auth_identities_secret_required` | `provider <> 'password' OR secret_hash IS NOT NULL` | **密码身份必须有哈希**，防止建出"有账号没密码"的不可登录孤儿行 |
| `ix_auth_identities_user_id` | `(user_id)` | 改密时撤销该用户所有会话/查其所有身份 |

> 邮箱是否 `CITEXT`：不引入扩展。统一在应用层 `normalize_email()`（`strip().lower()`）后再写入 `subject`，并把该函数作为唯一入口 —— 否则 `A@x.com` 与 `a@x.com` 会变成两个账号。

### 6.3 `sessions`

> **已迁移（2026-10-26 / T2）：revision `af37d9912ee1`。** 实现见 `apps/api/app/models/auth_session.py`。下表的字段清单之外有三处**已裁决**的落地细节，不属于"擅自扩展"（决策 D13 / D14 / D15，见 §18.6）：
>
> 1. **不继承 `TimestampMixin`**，因此没有 `created_at` / `updated_at`。理由不是"少两列更简洁"：`TimestampMixin` 的 `onupdate=now()` 只在 **ORM UPDATE** 里写入（见 `app/db/base.py`），而滑动续期走原生条件 UPDATE（`app/services/session_renewal.py`）。多这两列会让 `updated_at` 长期停在签发时刻、`last_seen_at` 却每天前进 —— 排障时看到"三十天没更新"会得出完全错误的结论。
> 2. 增加 `ck_sessions_revocation_fields_consistent`：`(revoked_at IS NULL) = (revoked_reason IS NULL)`。只写一个字段时最危险的一侧是"有 `revoked_reason` 但没有 `revoked_at`" —— 四判据里的 `revoked_at IS NULL` 仍成立，会话**看起来还是活的**。
> 3. 不加 `UNIQUE (user_id, provider)`：本表的结构意图是一个用户挂多条身份，加了会堵死将来"换邮箱 / 绑第二个密码"。
>
> **本表未规定 `server_default` 的三列**（`issued_at` / `last_seen_at` / `absolute_expires_at`）刻意**不设默认值**：文档只写了 `NOT NULL`。T3 签发时显式赋值，漏赋值会被 `NOT NULL` 直接拦住，而不是被默认值悄悄填成某个"看起来合理"的时间。

| 字段 | 类型 | 约束 | 理由 |
|---|---|---|---|
| `id` | `BIGINT` | PK, `IDENTITY` | 审计与日志里用整数 id，不暴露令牌 |
| `user_id` | `BIGINT` | `NOT NULL`，FK → `users.id` `ON DELETE CASCADE` | 删号即踢下线 |
| `token_hash` | `BYTEA` | `NOT NULL`，**`UNIQUE`** | `SHA-256(原始令牌)`。唯一索引让校验是 O(1)，且库泄漏也拿不到可用令牌 |
| `issued_at` | `TIMESTAMPTZ` | `NOT NULL` | 审计 |
| `last_seen_at` | `TIMESTAMPTZ` | `NOT NULL` | 空闲超时的判据；滑动续期时更新（节流，见 §7） |
| `absolute_expires_at` | `TIMESTAMPTZ` | `NOT NULL` | 硬上限，不因活跃而延长 |
| `revoked_at` | `TIMESTAMPTZ` | `NULL` | 非空即失效。**不做物理删除**，保留作审计 |
| `revoked_reason` | `VARCHAR(32)` | `NULL`，`CHECK IN ('logout','password_change','admin','superseded','idle_expired','absolute_expired')` | 区分"用户主动退出"与"被踢/自然过期"，排障必需（v2 补两个过期值，见 §7.1） |
| `user_agent` | `VARCHAR(255)` | `NULL` | 截断存储，供"我的登录设备"列表。**不存 IP**（隐私：IP 属个人数据，且 IPv6 前缀即可定位到户） |

索引：

| 名称 | 列 | 用途 |
|---|---|---|
| `uq_sessions_token_hash` | `token_hash` UNIQUE | 每次请求的校验路径 |
| `ix_sessions_user_id_revoked_at` | `(user_id, revoked_at)` | "列出我的活跃会话" / "踢掉该用户所有会话" |

**为什么 `token_hash` 用 `BYTEA` 而非 `VARCHAR`**：`SHA-256` 天然是 32 字节二进制，`BYTEA` 定长、比较更快、也不会出现大小写/编码不一致。用 `hex` 字符串存也可行，但等于把体积翻倍且引入编码歧义。

> **`revoked_reason` 的六个取值是封闭集合**（Medium-1 收口，2026-10-26）：`logout` / `password_change` / `admin` / `superseded` / `idle_expired` / `absolute_expired`，与 `apps/api/app/models/auth_session.py::REVOKED_REASONS` 及迁移 `af37d9912ee1` 的 `ck_sessions_revoked_reason_valid` **逐字一致**，任何一处新增取值都必须三处同步。
>
> 后两个值不是"顺手多写的"：排障时第一个要回答的问题是"人是怎么掉线的"，而主动侧已有三个互斥答案 —— `logout` 自己点了退出、`password_change` 改密后被其它设备挤掉、`admin` 被管理员踢掉。**自然过期同样要分两种**：`idle_expired`（7 天没来，用户可以靠"多来几次"避免）与 `absolute_expired`（30 天硬上限，来得多勤都快不过它）。合成一个 `expired` 会让"我是不是太久没登录"与"我是不是必须重新登录了"这两个完全不同的问题共用一条日志，而区分它们只需要多一个枚举值。
>
> 写入分工：三个主动值由业务流程指定；两个过期值 `idle_expired` / `absolute_expired` **在 D20 = ① 下不由服务端写入** —— 会话解析分支保持纯读，过期行不落 `revoked_at` / `revoked_reason`，审计缺口用查询发现（§7.2 的"过期后的收尾"行、§18.7 D20）。**六个取值仍全部保留在 CHECK 里**：它们是对外契约的一部分，将来若批准"①+"（两阶段记账，见 §19）即可用上，现在删掉反而要多改一次迁移。
>
> **`DELETE /auth/sessions/{id}` 的取值（2026-10-27 裁决，Round 23 落地）**：用户在自己的设备列表里删掉**自己的一台**设备，记 **`logout`**，不记 `admin` —— `admin` 的语义是"**被管理员踢掉**"，写错会把"用户自己收回了旧设备"误导成"管理员介入过"，而审计日志里这个值会被当事实读。代价是"退出当前设备"与"删掉其他设备"目前在审计里**无法区分**；**将来如需区分，须新增枚举值（如 `device_deleted`）并配一个 CHECK 约束迁移**（`REVOKED_REASONS` + 迁移 + 本节三处同步）。本阶段不建迁移，因此统一记 `logout`。实现上收在 `auth_service.SESSION_DELETE_REASON` 一个常量里。

> **v2 说明：CSRF 令牌不建列。** 令牌由 `HMAC-SHA256(key = token_hash, msg = "wm-csrf-v1" || nonce || ts)` 现场生成与校验（§9.3），因此不需要存储、不需要轮换表，会话一撤销令牌自动失效。这是把"CSRF 状态"折叠进"会话状态"的直接收益。

### 6.4 邮箱：规范化、格式校验与并发唯一性

这三件事必须当成**一条链**来设计，否则会出现"校验过了但库里两条"的经典事故。

| 环节 | 规则 | 归属 | 为什么不能放到别处 |
|---|---|---|---|
| 1. 传入 | 请求体 `email` 为 `str`，`extra="forbid"`；长度先做粗筛（≤254） | Pydantic schema（`app/api/v1/schemas/auth.py`） | 防止超长输入进入 SQL 参数与日志 |
| 2. 规范化 | `normalize_email(raw) = raw.strip().lower()` —— **唯一入口**，注册 / 登录 / 改密 / 将来找回密码全部调用 | `app/core/security.py` 或 `app/services/email.py` | 分散实现必然出现 `A@x.com` 与 `a@x.com` 两个账号 |
| 3. 格式校验 | 单个 `@`；本地部分 1–64 字符且**不以点开头/结尾**、无连续点；域名含 `.`、仅 `[a-z0-9.-]`、无前后点；总长 ≤254。**不追求 RFC 5322 全集** | 同上，纯函数 | 用"严格 RFC 正则"既不可读也仍然会拒绝合法地址，收益为负 |
| 4. 唯一性 | **只由数据库约束 `uq_auth_identities_provider_subject` 裁决** | 数据库 | 应用层 `SELECT ... WHERE subject=?` 再 `INSERT` 在并发下是 TOCTOU 漏洞 |
| 5. 冲突处理 | 捕获该唯一约束的 `IntegrityError` → **先 `rollback()`、再**返回 `409 email_taken`；**识别依据是约束名** `uq_auth_identities_provider_subject`，不是"凡 `23505` 即邮箱重复"（`users.public_id` 也有 UNIQUE）；**同一个事务内整体回滚**，不留孤儿 `users` 行 | `app/services/auth_service.py`（**用例级服务**，拥有注册事务，D23） | 先建 `users` 再建身份若失败不回滚，会留下"没有登录方式的空账号" |

**约束名从哪里读（实现时必须核对的字段，2026-10-26 补）**

「按约束名判定」在文档里是一句话，落到 psycopg 3 上是一个具体字段 —— 写错位置就会静默失效：

| 要求 | 具体做法 |
|---|---|
| 读 `exc.orig.diag.constraint_name` | SQLAlchemy 的 `IntegrityError.orig` 是 DBAPI 异常；psycopg 3 在同名 `diag`（`Diagnostic`）上提供 `constraint_name` / `table_name` / `sqlstate`。**判定顺序是：先断言 `sqlstate == "23505"`，再比对 `constraint_name == "uq_auth_identities_provider_subject"`** |
| 不得从异常消息文本里匹配 | 消息随 PG 版本、`lc_messages`、locale 变化，还可能被日志脱敏改写；按文本分支会在换环境后**静默失效** —— 表现是 409 变成 500，或更糟：别的约束冲突被当成"邮箱重复" |
| `constraint_name` 为空 → **不得**当作邮箱冲突 | 某些失败路径（手工 `RAISE`、其他驱动、嵌套事务重抛）可能不给约束名。此时按"未知完整性错误"上抛，**绝不**降级为 `409 email_taken`。误判会把"其他唯一约束炸了"伪装成"邮箱重复"，掩盖真实故障 |
| 两条分支都必须有测试锁死 | T4 至少要一对用例：**约束名匹配 → 409**；**同事务内制造另一个唯一冲突（如重复的 `users.public_id`）→ 不是 409**。只测前者只验证了"能判对"，没验证"不会判错" |
| 换驱动时的复核点 | `diag` 是 psycopg 3 的属性（psycopg2 同为 `e.diag.constraint_name`）；若将来换驱动或改 async 版本，这一处是**必须重跑上述两条测试**的检查点 |

**并发注册的具体时序**（必须写进测试）：

```
请求 A ──┐
         ├─ 同时 normalize → 同为 "a@x.com" → 同时 INSERT auth_identities
请求 B ──┘
         ├─ 数据库唯一索引串行化：一个成功，另一个抛 IntegrityError(23505)
         └─ 失败方：ROLLBACK → 409 email_taken（不是 500，也不是 201）
```

**事务所有权与提交/回滚点（2026-10-26 裁决 D23 —— 本文档唯一权威表述，其他章节不得另立一套）**

| 层 | 拥有事务？ | 说明 |
|---|---|---|
| 路由（`app/api/v1/routes/auth.py`） | **否** | 只做 HTTP 输入输出、调用用例服务；**不** `commit()`、**不** `rollback()` |
| 用例级服务（`app/services/auth_service.py`） | **是（唯一）** | `register()` 依次写 `users` → `auth_identities` → `sessions`，**全部成功后一次性 `commit()`**；任一步失败（含唯一约束冲突）**先 `rollback()`**、再转换或上抛错误。**2026-10-29 补（T4 事务边界修复）**：异常边界覆盖**整段写入**（两次 `flush` + `issue()` + `commit()`），不只是唯一约束那一步。`commit()` **自身**失败时同样先尽力回滚再上抛原件，但**此时提交结果未知**（COMMIT 可能已到达服务端而应答在回程丢失）—— 回滚**不能**证明未落库，对外仍是 500。**重试的结果两种都可能**：那次 COMMIT 若实际已落库，重试会撞唯一约束得 409；若实际未提交，重试可能正常成功（201）—— 因此**不能**写"重试一定 409"，也**不能**把"第一次 500"读成"没建号"。回滚自身失败时只记一行 warning、**不得**覆盖原始异常（`_safe_rollback`） |
| 构件级服务（`session_service` / `session_renewal`） | **否**（`session_renewal` 是 D8 的唯一例外） | 见 D17 与 §15.1：`session_service` 的五个函数一律不提交；`renew_last_seen` 按其自身裁决在 `rowcount==1` 时提交，**不得**借此把提交权扩张到任何其他写入 |

**为什么提交点必须落在"用例级"而不是路由或构件级**：注册要三张表同生共死，任何一处提前提交都会留下半成品（`users` 有了、`auth_identities` 没有 = 一个永远登不进去的空账号）；反过来，让每个路由自己记得回滚，漏一次就是脏数据。只有**知道整个用例边界**的那一层能稳定地承担这件事。

**注册事务的失败点（2026-10-29，T4 事务边界修复后的准确口径）** —— 四个写入点（两次 `flush` / `issue()` / `commit()`）+ 回滚自身：

| 失败点 | 异常 | 回滚 | 对外 | 库状态 |
|---|---|---|---|---|
| 第 1 次 `flush`（`users`） | `IntegrityError`（如 `public_id` 撞车） | ✅ 先回滚再判 | 500（**不**映射成 409） | 未提交 → 丢弃 |
| 第 2 次 `flush`（`auth_identities`） | `IntegrityError`（邮箱唯一约束） | ✅ 先回滚再转换 | 409 `email_taken` | 未提交 → 丢弃 |
| 上述任一次 `flush` | 其它 `SQLAlchemyError`（断连、超时、`DataError`） | ✅ 尽力回滚 | 500 | 未提交 → 丢弃 |
| `issue()` 的 INSERT | 任何 DB 异常 | ✅ 尽力回滚 | 500 | 未提交 → 丢弃 |
| `db.commit()` | 任何 DB 异常 | ✅ 尽力回滚 | 500 | **未知**：可能已提交 |
| `db.rollback()` 自身 | 任何异常 | —— | 仍抛**原始**异常 | 未知（依赖连接回收） |

`commit()` 失败这一步的契约写成四条，缺一条都会被读成"更强的保证"：

1. **异常后执行尽力回滚** —— 调用 `_safe_rollback(db)`，不跳过；
2. **原始异常继续上抛** —— 回滚只清理状态，**不转译**成 `AppError`、不转成 409/422，对外仍是 500；
3. **`commit()` 的结果可能未知** —— COMMIT 可能已到达服务端而应答在回程丢失，"抛了异常"不等于"没提交"；
4. **不承诺"异常 ⇒ 数据一定未落库"** —— 回滚只对"确实没提交"的事务有效，对结果未知的情形无事可做。

对照来看，**"未提交的事务可以回滚"**（前四行，可断言库中无记录）与**"提交结果未知"**（最后两行，只能断言异常原样上抛）是两种不同的结论，不许混用。测试证据见 §16.1 的注册行（`test_register_transaction.py` 的 6 项，其中"应答丢失"那条**故意不断言库状态**）。

**不做的**：不做"邮箱变更"功能（Phase 3 范围外）；不做大小写敏感登录（现实中只会造成"我明明注册过"的困惑）；不引入 `citext` 扩展（多一个部署依赖，换不到任何安全性）。

> 明确承认：`lower()` 只处理 ASCII 大小写，对含非 ASCII 的国际化邮箱可能产生歧义。Phase 3 的格式校验只接受 ASCII 域名与常规字符集，国际邮箱暂不支持 —— 这比"看起来支持但唯一性不可靠"要好。

#### 6.4.1 邮箱规则的逐条裁决（2026-10-26，决策 D10）

上表第 3 行只给了主干规则（单个 `@`、本地 1–64、域名含点且仅 `[a-z0-9.-]`、无前后点、总长 ≤254）。T1 实现 `validate_email_shape()` 时，下列边界**必须有确定答案**但文档原先没写，于是一条条提出并已裁决。**以下内容是产品规则的正式口径，不是"实现细节"**；T5（注册/登录）、T6（限流与错误映射）、T7（身份解析）一律以此为准，不得在路由层另立一套。

本地部分允许的字符集（G1）明确为：ASCII 字母、数字、点 `.`，以及 RFC 5322 atext 定义的这些标点 —— `!#$%&'*+-/=?^_{|}~` 与反引号（**这一串里没有空格，空格不在允许集内**）。空格、引号、控制字符、非 ASCII 一律拒绝。

| # | 事项 | 裁决 | 落地含义 |
|---|---|---|---|
| **G0** | 规范化与校验的接口契约 | **保持现状**：`normalize_email()` 只做 `strip().lower()`；`validate_email_shape()` **只接受规范化后的入参**，入参未规范化（含大写、首尾空白）→ 抛 `not_normalized` | T5/T6 固定写两行：先 `normalize_email` 再 `validate_email_shape`；**写库与身份匹配一律用规范化后的值**，禁止把原始输入写进 `subject`（否则 `A@x.com` 与 `a@x.com` 会变成两个账号且不报错） |
| **G1** | 本地部分字符集 | **保留现有 RFC 5322 atext 风格字符集**（见上段）；**不改成**更窄的 `a-z0-9._%+-` | `o'brien@x.com` 接受；`用户@x.com` 拒绝（国际邮箱暂不支持，见本节末段） |
| **G2** | 域名标签首尾连字符 | **保持现状：拒绝**（DNS 的 LDH 规则） | `alice@-.com`、`alice@example-.com` 非法 |
| **G3** | 域名连续点（空标签） | **保持现状：拒绝** | `alice@exa..mple.com` 非法；原因码 `domain_empty_label` 与"前后点"分开，便于排障 |
| **G4** | 单个域名标签长度 | **保持现状：≤ 63**（DNS 硬上限） | 64 字符的标签会被拒；总长上限仍为 254 |
| **G5** | 最短邮箱形态 | **保持现状：不额外设总长度下限**；空串仍拒绝（`blank`） | `a@b.c` 合法；**不得**新增"至少 6 字符"之类的产品限制 |
| **G6** | TLD 长度与字母要求 | **暂不增加**"TLD ≥ 2 字符"或"TLD 必须含字母" | `a@x.c`、`a@1.2` 当前**会通过**。这是**有意的产品选择，不是遗漏**：文档没有依据，加规则等于替产品定义"什么样的域名算真实域名"。将来收紧只改纯函数两行，不影响 `auth_identities` 表结构 |
| **G7** | 总长度检查的位置 | **两处都要有**（纵深，不是重复）：Pydantic schema 提前粗筛 + `validate_email_shape()` 内部总长 ≤ 254 | 纯函数侧 T1 已落地；**schema 侧目前尚不存在**（现有 `apps/api/app/api/v1/schemas/` 只有 `item.py`，没有认证 schema），T4 新增 `schemas/auth.py` 时**不得省略**这条粗筛。理由：纯函数必须自身完整——任何不经 schema 的调用路径（脚本、内部工具、将来的批量导入）都不能绕过上限 |

> **G0 是被刻意变严的一处**。让 `validate_email_shape()` 自己 `strip().lower()` 看起来更"好用"，但它会让调用方自然写出 `validate(raw)` 然后**把 `raw` 写进 `subject`** —— 正是本节开头警告的双账号事故，而且不会有任何报错。代价只是调用方多写一行。

### 6.5 `email_verified=false` 且允许登录：这不是"小瑕疵"，是三条硬限制

| 风险 | 具体后果 | 为什么本轮接受 | 缓解 |
|---|---|---|---|
| **邮箱可能不属于注册者** | 任何人可以用 `someone@example.com` 注册。真正的邮箱主人永远无法用该地址注册（`409 email_taken`），也**无法找回** | 修它需要邮件通道（发验证信），本轮明确没有 | 文档与 UI 文案措辞为"登录邮箱"而非"已验证邮箱"；不做任何"邮箱可信"的推断 |
| **打错一个字即永久失联** | `a@gmial.com` 注册成功且能登录（自己记得住），但一旦忘记密码就再无救 | 同上（无找回密码） | **必须在界面上明说**："忘记密码将无法找回，请自行妥善保管"；注册页不做"记住我"以外的邮箱用途承诺 |
| **邮箱不能作为身份凭证扩展** | 将来的"邀请""通知""跨设备找回"都不能基于它 | 功能未做 | `email_verified` 列先留着，**将来只在验证通过后才置 true**；任何依赖"邮箱可信"的功能必须先做验证 |

**由此得出的最硬的一条限制**（必须让用户知道，而不是藏在设计文档里）：

> **本阶段没有自助找回密码，也没有邮箱验证。账号一旦忘记密码，即等于永久丢失；注册时填错邮箱也无法更正。**

这不是"以后补"就能抹平的 —— 它决定了 Phase 3 的产品定位是"可用但有明确失联风险"。路线图里的"找回密码"应视为**与认证同等优先**的后续项，而不是可选增强。

---

## 7. 令牌与会话生命周期

### 7.1 令牌形态与解码规则（精确到字节）

| 项 | 取值 | 理由 |
|---|---|---|
| 令牌熵 | **256 bit**（`secrets.token_bytes(32)`） | 远超暴力破解可行范围 |
| 传输形态 | `base64url` **无填充**（43 字符，字符集 `A-Za-z0-9-_`） | URL/Cookie 安全、无歧义字符 |
| 是否加值前缀 | **否**。`wm_` 之类前缀**不放进 Cookie 值** | 前缀一旦进入值域，就必须在哈希前后严格区分"剥不剥"，是极易出错的地方；且自定义前缀对 GitHub secret scanning 无效（它只认已登记的合作方格式）。识别与脱敏靠 **Cookie 名**（`wm_session` / `__Host-wm_session`）与日志正则，不靠值前缀 |
| 解码步骤（服务端，严格顺序） | ① 取 Cookie `wm_session` 原值 → ② 若长度 ≠ 43 或含非 base64url 字符 → 直接视为无效（**不做 trim、不做大小写纠正**）→ ③ 按 ASCII 字节计算 `SHA-256` → ④ 用 32 字节结果查 `sessions.token_hash` 唯一索引 | 任何"宽容处理"（trim、补 padding、忽略大小写）都会扩大等价令牌集合，等于降低有效熵 |
| 哈希输入的精确定义 | `SHA-256( 43 个 base64url 字符的 ASCII 字节 )`。**不含** Cookie 名、**不含** `wm_session=`、**不含**引号、**不含** base64 解码后的 32 字节原始随机数 | 这是最容易在实现与测试之间产生分歧的一处，必须钉死：**哈希的是"传输形态的字符串"，不是"随机源字节"** |
| 服务端存储 | `SHA-256(raw)` | 令牌本身是高熵随机数，**不需要** Argon2（那是给低熵密码用的；对 256-bit 随机值用慢哈希只会让每次请求多花几十毫秒，纯浪费） |
| 校验方式 | 唯一索引命中即通过；**不做字符串比较**，也无需常量时间比较（比较的是索引键，不是秘密） | — |
| 空闲超时 | **7 天**（`last_seen_at` 起算） | 一周不用才要求重新登录，符合预期 |
| 绝对超时 | **30 天**（`absolute_expires_at`，签发时写死） | 硬上限，防止"一直用就一直有效"的无限会话 |
| 登录时 | **必定新建会话**，绝不复用客户端送来的任何值 | 防会话固定（U10） |
| 令牌轮换 | **不做**每请求轮换 | 会引入并发请求互相踢掉的经典 bug（同一页面的并行请求拿着新旧两个令牌，谁先到谁后到不确定），收益不抵成本 |
| 退出 | `revoked_at = now()`, `revoked_reason='logout'` + 清 Cookie | 立即失效 |
| 改密 | 撤销该用户**其他**所有会话（`revoked_reason='password_change'`），当前会话保留 | 被盗后用户能自行收回（U11） |

**有效性的四个判据（任一命中即无效）**：

```
revoked_at IS NOT NULL                       → 无效（退出 / 改密被踢 / 管理员）
now() >= absolute_expires_at                 → 无效（绝对过期）
now() - last_seen_at >= interval '7 days'    → 无效（空闲过期）
token_hash 查不到                             → 无效（伪造 / 已被清理）
```

前三条是**查询条件**，不是应用层 `if`。也就是校验 SQL 长这样（`token_hash` 唯一索引命中后立刻判四件事）：

```sql
SELECT id, user_id, issued_at, last_seen_at, absolute_expires_at
  FROM sessions
 WHERE token_hash = :hash
   AND revoked_at IS NULL
   AND absolute_expires_at > now()
   AND last_seen_at > now() - interval '7 days';
```

> 为什么把时间条件放进 SQL 而不是取出来再判断：避免"查到了但判断写漏一个分支"这类错误；也让并发撤销（另一事务刚 `UPDATE revoked_at`）在 READ COMMITTED 下被正确排除 —— 校验发生在同一条语句的快照里。

### 7.2 滑动续期：数据库时间与浏览器 Cookie 必须同步演进

这是复审问题 2 的核心。**最容易出的错是：以为更新了 `last_seen_at` 就等于浏览器 Cookie 也续上了。**

**两条独立的时钟**

| 时钟 | 由谁维护 | 判据 | 如何前进 |
|---|---|---|---|
| 服务端空闲窗口 | `sessions.last_seen_at` | `now() - last_seen_at < 7d` | 节流写库 |
| 浏览器 Cookie 寿命 | 浏览器 | `Set-Cookie` 里的 `Max-Age` | **只在该响应携带 `Set-Cookie` 时才前进** |

如果只写库不发 `Set-Cookie`：浏览器在最初 7 天后就丢弃 Cookie → 用户在"服务端认为还活着"的状态下被踢出（体验 bug，但方向安全）。
如果只发 `Set-Cookie` 不写库：浏览器比服务端活得久 → **真空洞**（服务端已判定空闲过期，浏览器却继续送 Cookie，用户看到"随机掉线"）。

因此定一条不可拆分的规则：

> **续期是"一个动作、两个效果"：`last_seen_at` 的条件 UPDATE 与 `Set-Cookie` 的发出，由同一个布尔量控制。`rowcount == 1` 才发 `Set-Cookie`；`rowcount == 0` 一定不发。**

**具体规则**

| 项 | 规则 |
|---|---|
| 何时尝试写 `last_seen_at` | 每个**通过身份解析**的请求都尝试（含 GET；读也算活跃）。**排除**：`/health`、身份解析失败的请求（401）、CSRF 校验失败的请求（403）—— 攻击流量不应该延长受害者会话 |
| 节流阈值 | `5 分钟`。即「距上次记录 ≥5 分钟」才真正写库 |
| 写入语句（条件更新，无读-改-写） | `UPDATE sessions SET last_seen_at = now() WHERE id = :sid AND revoked_at IS NULL AND absolute_expires_at > now() AND last_seen_at < now() - interval '5 minutes'` |
| 为何不先 SELECT 再 UPDATE | 读-改-写在并发下会丢失更新，且要额外锁；条件更新是幂等的，多个并发请求只有一个 `rowcount=1`，其余为 0，天然正确 |
| 何时重发 `Set-Cookie` | **仅当** ① 登录/注册签发新会话（**T4**）；② 上述条件更新 `rowcount=1`（**T7**）；③ 401 清除路径（**T7**）；④ 退出清除路径（**T8b**）。其余情况一律不发 |
| `Max-Age` 取值 | `Max-Age = min(7 天, absolute_expires_at - now)`（秒）。正常情况恒为 `604800`；当会话接近 30 天绝对上限时自动缩短，保证 Cookie 不会比会话活得久 |
| 绝对过期如何检查 | 每次校验都在 SQL 里比 `absolute_expires_at > now()`（§7.1），**与 `Max-Age` 无关**。不依赖浏览器"记得"过期时间 —— 客户端时钟、休眠唤醒、手动改系统时间都会让本地过期不可信 |
| 过期后的收尾 | **（2026-10-26 裁决 D20 = ①，本行的写入部分不实现，见 §18.7）** 读到"存在但已过期"的行时返回 401 + 清 Cookie；**不写** `revoked_at` / `revoked_reason` —— 解析阶段保持纯读，续期是唯一的会话写入点，审计缺口改由查询发现。原表述"best-effort 写 `revoked_at` + `revoked_reason`"与 §15.1 的 A 方案互斥，已按后者取舍 |
| 已撤销/已过期时的 Cookie | 401 响应附 `Set-Cookie: wm_session=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax; [Secure]`，让前端下一次请求就是干净的未登录态 |
| 并发请求 | 见 §7.4 |

**允许的偏差（明确写出来，避免过度设计）**

- 并发请求各自计算出的 `Max-Age` 可能相差几毫秒，浏览器取最后一次到的值。可忽略。
- 若响应在网络上丢失（用户断网），库已续期、Cookie 未续 → 下次请求若 Cookie 还在（未到 7 天）则继续，若已丢则重新登录。方向安全。
- 若反向代理缓存了 `Set-Cookie` 响应 → **必须禁止**：所有认证相关响应统一 `Cache-Control: no-store`（§9.5）。

### 7.3 一个请求内的事件顺序（决定续期与 CSRF 的先后）

```
1. Origin 校验（写请求）
2. 解析会话（SQL 四判据）           ← 失败：401，不续期
3. 校验 CSRF 令牌（写请求）         ← 失败：403，不续期
4. 触发节流续期（条件 UPDATE）      ← 只有到这里才可能续期
5. 构造 UserContext → 路由处理
```

顺序理由：CSRF 失败说明请求可能来自攻击者，**不能让它延长受害者会话**（否则攻击者可以用无效 CSRF 请求把会话"钉"在活跃状态，抵消空闲超时的保护）。GET 无第 3 步，直接到第 4 步。

### 7.4 并发与撤销的边界（说清楚"做不到什么"）

| 情形 | 行为 | 说明 |
|---|---|---|
| 同一页面 6 个并行请求 | 全部读到同一 `last_seen_at`；最多一个 `rowcount=1` | 无锁，无丢失更新，因为写入是"设为 `now()`"而非"加一" |
| 续期与撤销并发 | 撤销先提交则续期 `rowcount=0`（`revoked_at IS NULL` 不满足） | 撤销优先，符合直觉 |
| 已发出、尚未完成的请求 | **可能仍成功** | 撤销不是"秒断连接"，它只保证**后续请求**被拒。残余风险的上界 = 单个请求的处理时长 |
| 多个 worker / 多实例 | 上述规则与实例数无关（状态在库里，不在进程内存） | 这是把会话放数据库的连带收益；**限流**则不是，见 §11 |
| 会话表无限增长 | 过期行不删（保留审计），需 `purge_expired` 定期把超绝对期 N 天后的行物理删除或归档 | Phase 3 先留接口与文档，不建定时任务 |

---

## 8. 密码存储

| 项 | 决策 | 理由 |
|---|---|---|
| 算法 | **Argon2id**（`argon2-cffi`） | 密码哈希当前最优选（OWASP 推荐）。同时抗 GPU 与侧信道 |
| 参数（起步值） | `time_cost=3`, `memory_cost=64 MiB`, `parallelism=4`, `hash_len=32`, `salt_len=16` | OWASP 的 Argon2id 基线之一。**需在目标机器实测单次耗时**，落在 50–200 ms 之间最合适（太快不安全，太慢则登录接口可被用来打 DoS） |
| 参数可变 | 参数存在 PHC 字符串里，天然自描述 | 将来调参不需要迁移数据：登录成功发现参数过期 → 用新参数重算并更新 |
| 备选（若 `argon2-cffi` 在 Python 3.13 上装不上） | `hashlib.scrypt(n=2**15, r=8, p=1)`，**标准库、零依赖** | 功能上可接受（内存硬），只是调参不如 Argon2id 灵活 |
| 密码策略 | 长度 **≥8**、**≤128**；不做大小写/符号强制；拒绝纯空白 | 2026-11-02 用户裁决：最低 8 位；上限防 DoS（Argon2 对超长输入也要吃 CPU） |
| 常见弱密码 | 内置一个小型黑名单（如 `password123456`）拒绝 | 不引入几 MB 的字典依赖，只挡最离谱的 |
| 盐 | 由 `argon2-cffi` 自动生成并写入 PHC 串 | 不自己造盐 |
| 明文密码的出现范围 | **只在请求体里出现一次**，不落库、不落日志、不回显、不进异常信息 | 与 Phase 2.5 的凭据纪律一致 |
| 时间侧信道 | 账号不存在时也执行一次**参数完全相同**的假哈希校验（对固定的 dummy PHC 串） | 否则"响应快 = 账号不存在"（U9）。**可测试的表述见 §10.3，不承诺"耗时绝对一致"** |

### 8.1 Argon2id 的成本必须按"并发"评估，不能只看单次耗时

`memory_cost=64 MiB` 是**每个正在计算的哈希**占 64 MiB，不是总共 64 MiB。40 个并发登录 = 2.5 GiB 瞬时占用，足以让 4 GiB 的机器 OOM —— 攻击者不需要破解密码，只要并发打登录接口就能把服务打死（§3.3 的 D）。

| 量 | 取值方式 | 验收标准 |
|---|---|---|
| 单次耗时 | T1 在**目标机器**上实测 `verify` 的中位数（不是 `timeit` 的最小值） | 落在 **50–200 ms**；低于 50 调高 `time_cost`，高于 200 调低 `memory_cost` 或换 `parallelism` |
| 单次峰值内存 | 实测进程 RSS 增量 | 与 `memory_cost` 同量级（±20%） |
| 并发上限 | **信号量限流**：同时进行的哈希计算 ≤ `AUTH_HASH_CONCURRENCY`（默认 **4**，即 256 MiB 峰值） | 超出者排队等待；排队时间也计入 §10.3 的等时预算 |
| 机器余量 | 记录目标机器可用内存，确保 `并发上限 × memory_cost` ≤ 可用内存的 25% | 写进 T1 的实测报告 |
| 队列本身的风险 | 排队意味着攻击者可以占满槽位，让**合法登录变慢**（低成本的 DoS） | 靠 §11 的登录限流把"能占到槽位"的请求数量压下去；两者必须同时存在 |

> 这一条是 v2 新增的：v1 只写了"实测单次耗时"，没有写并发内存，等于漏掉了最容易打崩服务的那一面。

### 8.2 T1 实测结果（2026-10-25，本机）

环境：Windows 11 / Python 3.13.14 / `argon2-cffi==25.1.0`。参数：`t=3, m=65536 KiB, p=4, hash_len=32, salt_len=16`。

| 量 | 实测值 | 与 §8.1 的验收标准对照 |
|---|---|---|
| `hash` 中位数（5 次） | **72.2 ms**（样本 74.4 / 69.6 / 72.8 / 69.6 / 72.2） | — |
| `verify` 中位数（9 次） | **72.2 ms**（样本 63.6–75.0） | ✅ 落在 50–200 ms |
| 单次峰值 RSS 增量 | **+64.1 MiB** | ✅ 与 `memory_cost` 同量级（+0.2%） |
| `dummy_verify` 与真实 `verify` 的耗时比 | **1.02**（67.3 / 65.8 ms） | ✅ 同量级，见 §10.3 |
| 结论 | **沿用起步值，不调参** | 无需改 `time_cost` / `memory_cost` / `parallelism` |

**一处必须纠正的常见误解：`memory_cost` 不随 `parallelism` 倍增。** 它是一次哈希计算的**总**内存，`parallelism` 只决定这 64 MiB 分成几条车道。实测同一台机器上 `p=4` 的峰值增量为 64.1 MiB、`p=1` 为 64.0 MiB —— 完全相同（但 `p=1` 更慢，`verify` 中位数 154.9 ms，因为没有并行车道）。所以并发内存预算按 **`并发数 × 64 MiB`** 算，而不是 `并发数 × 64 MiB × parallelism`。

**机器余量（实测，不是估计）**：本机总内存 15.3 GiB，可用内存连续采样为 **1.14 / 1.17 / 1.18 / 1.30 GiB**（Windows 上"空闲"波动大，取最紧的一档更保守）。`AUTH_HASH_CONCURRENCY=4` → 256 MiB，占最紧可用内存的 **≈ 22%**，**刚好卡在 §8.1 的 25% 上限之内**，没有余量再加：

| 并发上限 | 峰值内存 | 占最紧可用内存（1.14 GiB） | 结论 |
|---|---|---|---|
| 2 | 128 MiB | 11% | 安全但吞吐偏低 |
| **4** | **256 MiB** | **≈ 22%** | ✅ **采用**（§8.1 默认值） |
| 8 | 512 MiB | 44% | ❌ 超过 25% 上限，会把机器打到换页 |

也就是说并发上限**不是**可以随手调大的参数：在这台机器上把它提到 8 就会突破 §8.1 自己的验收标准。

**测量方法的坑（记下来，否则下次还会踩）**：第一次测量用了后台线程每 2 ms 采样 `WorkingSetSize` 以取峰值内存，结果同参数的 `verify` 中位数被抬高到 103.1 ms（vs 干净测量的 72.2 ms，+43%）。采样线程本身在抢 GIL 与调度。**耗时与内存必须分两次进程测**：测耗时不挂采样线程，测内存时再挂。定参只用干净的那次。

### 8.3 `AUTH_HASH_CONCURRENCY` 的落地时点与边界校验（2026-10-26，决策 D11／T1 收尾编号 R1）

T1 只完成"**量出来 + 定下值**"，**没有**落地配置字段与信号量：T1 结束时 `config.py` 里并不存在 `AUTH_HASH_CONCURRENCY`，`app/core/security.py` 也没有任何并发控制。这是**已裁决的时点安排，不是遗漏**：

| 项 | 裁决 |
|---|---|
| 本轮（T1 收尾）是否补配置字段 | **不补**。T1 的范围锁定在密码哈希与邮箱纯函数，避免把"限流/并发"这类需要路由层才能验证的东西混进来 |
| 何时落地 | **T5**（统一错误与防枚举）时，把 `Settings.auth_hash_concurrency` 与真实的密码哈希并发信号量**一起**落地，两者必须同时生效，不允许只加配置不接线 |
| 默认值 | **4**。这是 §8.1/§8.2 的实测结论（256 MiB ≈ 最紧可用内存的 22%，卡在 25% 上限内） |
| 边界校验 | 必须是可配置的 `Settings` 字段并做范围校验：`1 ≤ N ≤ 4`，超出范围在**启动期**就报 `ValidationError`（不是运行期才发现） |
| 能否上调 | **不得**上调到 4 以上。上调必须同时满足三条：重新做一次本机可用内存与峰值 RSS 实测、重算 25% 上限、由用户显式授权。在这台机器上取 8 就是 512 MiB / 44%，直接突破 §8.1 自定的验收标准 |

> 换句话说：**这个上限是测量出来的资源约束，不是一个可以随手调的调优参数。** 把它写成可配置项的目的是"在更小的机器上能调低"，而不是"在更大的机器上随手调高"。

---


## 9. Cookie / CORS / CSRF

### 9.1 Cookie（v2：只剩一个 Cookie）

> v1 有两个 Cookie（`wm_session` + `wm_csrf`）。v2 **删掉 `wm_csrf`**，原因见 §1.1：跨源时前端读不到它。CSRF 令牌改走响应体（§9.3）。

| 属性 | 会话 Cookie |
|---|---|
| 名称（开发，`cookie_secure=false`） | `wm_session` |
| 名称（生产，`cookie_secure=true`） | `__Host-wm_session` |
| `HttpOnly` | ✅ **是**（核心收益：XSS 读不到，也就无法把令牌外带） |
| `Secure` | 生产 ✅；开发（`http://localhost`）关闭 |
| `SameSite` | `Lax` |
| `Path` | `/` |
| `Domain` | **不设置**（host-only） |
| `Max-Age` | `min(7 天, absolute_expires_at - now)`，正常恒为 `604800` |
| `Expires` | 不设置（只发 `Max-Age`，避免两者冲突） |

> `__Host-` 前缀强制 `Secure` + `Path=/` + 无 `Domain`，浏览器会拒绝不合规的同名 Cookie —— 这是防"子域种 Cookie 覆盖"的低成本加固。开发环境因走 http，使用普通名 `wm_session`。

> **属性来源（2026-10-26 裁决 D24）**：`HttpOnly=true` / `Path=/` / `SameSite=Lax` / 不设 `Domain` / 不设 `Expires` 是**固定值**，只写在一个 Cookie 工具函数里；`Secure` 与名字来自 `cookie_secure`；`Max-Age` 来自 `min(7 天, absolute_expires_at - now)`（§7.2）。**路由层不得自行拼 `Set-Cookie` 字符串** —— 拼一次就可能漏掉 `HttpOnly`、或把 `Max-Age` 写成与 §7.2 不一致的值。

**Cookie 名的派生规则（→ T4 写、T7 读，必须调用同一个函数）**

运行时**只认当前环境对应的那一个名字**，由**唯一一个**配置项 `cookie_secure`（环境变量 `COOKIE_SECURE`）派生：

| `cookie_secure` | 名字（读与写都用它） |
|---|---|
| `False`（开发，`http://localhost`） | `wm_session` |
| `True`（生产，HTTPS） | `__Host-wm_session` |

**刻意不再单独配"名字前缀"**（2026-10-26 裁决 D24）：v1 设想的 `COOKIE_NAME_PREFIX` 已废弃。名字与 `Secure` 是两个必须始终一致的事实，配成两个字段就会出现 `__Host-` + `Secure=False` 这种**浏览器直接拒绝**的组合，而失败现象是"登录看起来成功、下一个请求又 401"——极难定位。派生一个属性即可让这对事实**无法不一致**。

**生产守卫（D24）**：`app_env=production` 且 `cookie_secure=False` → `Settings` 构造期抛 `ValueError`，与现有 `_guard_development_identity`（生产禁用开发身份）同款写法。**不允许只打警告**：警告在生产日志里等于没发生。

**不得同时接受两个名字。** 若生产环境也读无前缀的 `wm_session`，攻击者控制的子域（如 `blog.example.com`）就能用 `Domain=example.com; name=wm_session` 种一个同名 Cookie 覆盖它，服务端照收 —— `__Host-` 前缀的全部收益当场归零。`__Host-` 之所以有效，正是因为浏览器**拒绝**任何带 `Domain` 的同名 Cookie；"两个名字都认"等于把这扇门重新打开，属于把加固措施自我抵消。

> 副作用：环境切换时旧名字的 Cookie 不会被新代码读到（等于强制重新登录一次）。这是正确行为，不是 bug —— 不要为"平滑过渡"去加双名兼容。

> **为什么不再需要第二个 Cookie**：CSRF 令牌不进 Cookie，就不存在"该不该 `HttpOnly`"的两难，也不存在父域暴露问题。少一个 Cookie 也少一处 `Max-Age` 需要与库同步的地方（§7.2 的两时钟问题只剩一个时钟）。

### 9.2 CORS

| 项 | 取值 | 理由 |
|---|---|---|
| `allow_origins` | **精确白名单**（来自 `CORS_ORIGINS`，已是逗号分隔配置） | 带凭据的请求**禁止** `*`（浏览器也会拒绝） |
| `allow_credentials` | `True` | 否则浏览器不发送/不接收 Cookie |
| `allow_methods` / `allow_headers` | 显式列出（需含 `X-CSRF-Token`） | 不用 `*`，避免放宽过头 |
| `expose_headers` | 不需要（令牌在响应体里，不在自定义响应头里） | 少一项要维护的白名单 |
| `Vary: Origin` | **必须存在**（认证相关响应） | 否则共享缓存可能把带 `Access-Control-Allow-Origin: 合法源` 的响应返回给另一个源 |
| `Cache-Control` | `no-store`（所有认证/会话相关响应） | 令牌与会话态绝不能进任何缓存 |
| 前端 | `fetch(..., { credentials: 'include' })` | 缺失则 Cookie 不会跨源携带 |

> **CORS 配好了只说明"别的源读不到响应"，不说明"别的源发不出请求"** —— 这一点单独在 §9.7 展开，因为它是本项目最容易误判的地方。

> **现状偏差（→ 必须由 T8a 处理）**：`apps/api/app/main.py` 目前是 `allow_origins=settings.cors_origin_list` + `allow_credentials=True` + **`allow_headers=["*"]`**。`allow_headers` 用 `*` 时，带凭据的预检会把请求方声明的任意头原样放行，于是"哪些头允许跨源"这条约束形同不存在——将来任何人加一个敏感头（比如某种内部调试头）都自动可跨源发送，而没人会注意到。T8a 必须把 `allow_headers` 收敛为显式列表（至少含 `Content-Type` 与 `X-CSRF-Token`），**移除 `["*"]`**；`allow_credentials=True` 保留，但它不能与任何 `*` 形式的通配并存。**本轮不改代码，仅记录为 T8a 的强制产出。**

### 9.3 CSRF：`Origin` 校验 + 会话绑定令牌（v2 重写）

| 层 | 机制 | 挡住什么 | 挡不住什么 |
|---|---|---|---|
| 1 | `SameSite=Lax` | 跨**站** `POST`/`PUT`/`DELETE` 根本不带 Cookie（连"以谁的身份"都不成立） | 同站子域（U6）；老浏览器；**登录/注册这类本来就没 Cookie 的请求完全不适用** |
| 2 | **`Origin` 精确校验**（所有写请求强制，缺失即拒绝） | 跨站与同站子域的伪造请求；来源不明的请求；Login CSRF（U6b） | 精确白名单内被攻陷的前端（那时攻击者已在源内，属 XSS 而非 CSRF） |
| 3 | **`X-CSRF-Token` 校验**（仅对"带会话 Cookie 的写请求"） | 白名单配错时的兜底（配错的源也读不到本会话的令牌）；代理/中间件改写请求；跨会话重放 | 源内 XSS（它可以直接读令牌） |

> 为什么不只用 `SameSite=Strict`：`Strict` 会让"从外部链接点进来"的首次请求不带 Cookie，用户会看到"已登录却被弹回登录页"，体验明显变差；且它只解决"站"的粒度，对同站子域完全无效。`Lax` + `Origin` + 令牌是更好的组合。

**第 3 层为什么必须"会话绑定"而不是"随机串比对"**

随机串比对（含 double-submit）的本质是"客户端能证明自己拿到过某个串"。若这个串由服务端下发且**不与身份绑定**，那么任何能拿到串的人都能把它用在任何会话上；同时对**匿名接口**更是形同虚设（谁都能取一个）。会话绑定把"拿到串"升级为"必须是这个会话的持有者才推导得出串"。

**令牌构造（无需新密钥、无需新增列）**

```
key      = session_token_hash                       # 32B，服务端由 Cookie 推出，客户端不可知（HttpOnly）
nonce    = secrets.token_bytes(16)
ts       = int(utc_now().timestamp()).to_bytes(4, 'big')
mac      = HMAC-SHA256(key, b"wm-csrf-v1" + nonce + ts)[:16]
token    = b64u(nonce) + "." + b64u(ts) + "." + b64u(mac)      # ≈52 字符
```

校验（服务端）：

```
1. 结构：恰两个 "."，三段都能 base64url 解码，nonce=16B / ts=4B / mac=16B，否则 403
2. 时效：0 <= now - ts <= 12h，否则 403 csrf_token_expired
3. 密钥：key 来自**刚刚校验通过的会话行**的 token_hash（不是客户端传的）
4. 比对：hmac.compare_digest(收到 mac, 重算 mac)，不等则 403 csrf_token_invalid
```

| 为什么这样设计 | 说明 |
|---|---|
| **不新增配置密钥** | 密钥是会话令牌哈希，本来就在库里；§4.3 的"零签名密钥"结论仍然成立 |
| **天然会话绑定** | 不同会话 → 不同 `token_hash` → 同一 `mac` 必然验不过。攻击者拿到 A 的令牌，配 B 的 Cookie 使用 → 403 |
| **天然随撤销失效** | 会话被撤销/过期 → 第 2 步（会话解析）就 401，根本走不到 CSRF 校验。**不需要 CSRF 撤销表** |
| **多标签页友好** | 令牌**无状态、可并存**：任意多个 nonce 同时有效。这正是不采用"每次取令牌就轮换"的原因（轮换会让先开的标签页立刻失效） |
| **泄库影响有限** | 库里有 `token_hash`，能算出 `mac`，但没有原始令牌 → 无法通过会话认证 → 单有 CSRF 令牌毫无用处 |
| **令牌不泄漏会话** | HMAC 输出不可逆推 key，令牌本身不含会话任何片段 |

**关键顺序：先认证，后 CSRF。** CSRF 校验依赖"已解析出的会话"，所以顺序不可颠倒。反过来说，401 的优先级高于 403 —— 未登录时不给"你的 CSRF 令牌错了"这种无意义反馈。

### 9.4 令牌的六个生命周期问题（逐个回答）

| # | 问题 | 结论 |
|---|---|---|
| 1 | **如何生成** | 上节公式。`nonce` 每次新取，**不复用**；同一个会话可以有无限多个有效令牌 |
| 2 | **如何与会话绑定** | 以 `sessions.token_hash` 为 HMAC 密钥。服务端用的 key 来自数据库校验通过的那一行，**绝不取请求里任何自报字段** |
| 3 | **未登录时的登录/注册如何保护** | **不要求 CSRF 令牌**，改由 `Origin` 严格校验 + 强制 `Content-Type: application/json`（触发预检）来保护。理由与反例见 §9.5 —— 给匿名接口发"谁都能领"的令牌是安全表演 |
| 4 | **登录成功后如何建立新状态** | 登录/注册的 200/201 响应体**直接带上新会话的 `csrf_token`**（省一次往返，也避免"前端先写请求后取令牌"的竞态）。**该字段自 T8a 起才存在**（D21）：T4 阶段没有任何端点校验令牌，故 T4 的响应只有 `{ user }`；T8a 补字段时**不得改变其余结构**。前端同时丢弃旧令牌（旧令牌属于旧会话/匿名状态，本来就验不过） |
| 5 | **退出/撤销/过期如何失效** | 令牌无存储，失效靠"会话先失效"：退出 → 会话 `revoked_at` 有值 → 后续请求 401；改密踢其他会话 → 那些会话 401；空闲/绝对过期 → 401。前端在退出成功回调里清空内存中的令牌 |
| 6 | **如何防止跨用户/跨会话复用** | 见下节对照表 |

**跨用户/跨会话复用为什么不可能**

| 攻击尝试 | 结果 | 原因 |
|---|---|---|
| 用 A 的令牌 + B 的 Cookie | 403 | key 是 B 的 `token_hash`，A 的 mac 用 A 的 key 生成 |
| 用自己会话的令牌打别人接口 | 403（先在 CSRF 一步失败）；即便绕过也是 404 | 令牌只证明"同源且同一会话"，**不是身份**；越权仍由仓储 `WHERE user_id=?` 挡 |
| 把令牌当认证凭据（不带 Cookie 只带 `X-CSRF-Token`） | 401 | 身份只来自会话 Cookie；**CSRF 令牌永远不作为身份载体** |
| 复用 12 小时前的旧令牌 | 403 `csrf_token_expired` | 时间窗校验 |
| 复用已退出会话的令牌 | 401（不是 403） | 会话解析先行 |

### 9.5 为什么登录/注册不发 CSRF 令牌（含被否决的备选）

直觉上"所有写接口都要令牌"更整齐，但对**匿名**接口必须算一笔账：令牌由 `GET /auth/csrf` 下发，而该接口在匿名场景下必须对任何人开放（否则没法登录）。攻击者只要能取到令牌，令牌就挡不住他 —— 问题变成"攻击者的浏览器能否读到那个响应体"：

| 攻击位置 | 能否读到 `/auth/csrf` 响应体 | 结论 |
|---|---|---|
| 恶意页面（浏览器内） | ❌ 跨源读取被 CORS 阻断（`allow_origins` 不含它） | 看起来能挡 |
| 攻击者自己的服务器（先取令牌，再把令牌塞进发往受害者的表单） | ✅ 能取到 —— 且因为令牌不绑会话，它**在受害者浏览器里同样有效** | **挡不住** |

第二行是决定性的：匿名令牌无法绑定"是谁的浏览器"，服务端也无从区分"这个令牌是给受害者发的还是攻击者自己领的"。要补上这个洞只能把 `Origin` 编进 MAC，但服务端调用时可以任意伪造 `Origin` 头 —— 又绕回去了。**结论：对匿名接口，`Origin` 是唯一有效的那一层，加令牌只会制造"已防护"的错觉。**

| 备选 | 为什么否决 |
|---|---|
| 匿名 double-submit（服务端种 Cookie，前端读来回填） | 生产中前端读不到 API 子域的 Cookie（§1.1），本问题就是要修掉它 |
| 把 Cookie `Domain` 设为父域让前端可读 | 令牌对所有子域可读可写，等于把 CSRF 防护交给"所有子域都不失陷"这个假设（§3.2 T3 明确假设它会失陷） |
| 匿名令牌绑 `Origin` 进 MAC | 服务端到服务端调用可伪造 `Origin`，绑定失效 |
| 要求登录请求带一次性 nonce（服务端缓存） | 需要跨请求状态（Redis 或表），与"不提前引入外部存储"冲突，收益仍被第二行抵消 |

**因此登录/注册的防护是**：`Origin` 严格校验（缺失即拒绝）+ `Content-Type: application/json` 强制（非简单请求 → 预检 → 恶意源拿不到 `Access-Control-Allow-Origin`）+ `SameSite=Lax`。三条都是浏览器强制的，攻击者无法伪造。

> 顺带说明：登录接口即便被 CSRF 成功（Login CSRF），攻击者得到的也只是"受害者以攻击者身份操作"，**不能**读取受害者已有数据（那些数据属于另一个 `user_id`，仓储隔离仍生效）。真正的危害是"受害者新上传的内容进了攻击者账号"（U6b）—— 已由 `Origin` 校验阻断。

### 9.6 接口级：`Origin` 与 CSRF 规则矩阵（复审问题 5）

| 接口 | 方法 | 需要 `Origin` | 需要 `X-CSRF-Token` | 需要会期 | 依据 |
|---|---|---|---|---|---|
| `/auth/register` | POST | ✅ 强制 | ❌ 否 | ❌ | 匿名接口，§9.5 |
| `/auth/login` | POST | ✅ 强制 | ❌ 否 | ❌ | 同上；Login CSRF 由 `Origin` 挡 |
| `/auth/logout` | POST | ✅ 强制 | **仅当携带有效会话时** | 可选 | 无有效会话 → 204（无可撤销之物，也无状态变更）；有会话 → 令牌必需 |
| `/auth/password`（改密） | POST | ✅ 强制 | ✅ 必需 | ✅ | 高危操作：改密 + 踢其他会话 |
| `/auth/sessions/{id}` | DELETE | ✅ 强制 | ✅ 必需 | ✅ | 撤销他人设备 = 账号接管后的常见动作，必须防护 |
| `/auth/csrf` | GET | ❌ 不要求 | ❌ | ✅ | 无状态变更；响应受 CORS 保护，跨源读不到；`no-store` |
| `/auth/me`、`/auth/sessions` | GET | ❌ 不要求 | ❌ | ✅ | 安全方法，无副作用（读取仍受 CORS 限制） |
| `/items` 系列写操作 | POST/PATCH/DELETE | ✅ 强制 | ✅ 必需 | ✅ | 用户数据的实际写入点 |
| `/items` 系列读操作 | GET | ❌ 不要求 | ❌ | ✅ | 同上 |
| `/health` | GET | ❌ | ❌ | ❌ | 运维探针，不含用户数据 |

**阶段挂载（2026-10-26 裁决 D25/D26）**

| 阶段 | 本矩阵落到哪一步 | 说明 |
|---|---|---|
| **T4** | 只对 `POST /auth/register`、`POST /auth/login` 施加**最小 `Origin` 校验** | 缺失 `Origin` 或不在 `settings.cors_origin_list` → **403 `origin_not_allowed`**；白名单来源与 §9.2 的 CORS 配置**同源**，不得另建一份。**不允许**出现"T4 到 T8a 之间的写操作无保护窗口"（D25） |
| **T8a** | 抽取通用 `require_origin` / `require_csrf`，按本矩阵**全量挂载**（含 `items` 写操作） | 抽取时**行为、错误码、白名单规则必须与 T4 的最小实现逐字一致**；`GET /auth/csrf` 也在 T8a 落地 |
| **T7** | `GET /auth/me`、`GET /auth/sessions` | 只读，不需要 CSRF，但**需要会话**（§16.2） |
| **T8b** | `POST /auth/logout`、`DELETE /auth/sessions/{id}`、`POST /auth/password` | 写操作，按本矩阵要求 `Origin`（有会话时还要 `X-CSRF-Token`） |

> **T4 的最小实现不是"临时方案"**：它就是 T8a 通用实现的第一版，T8a 只做**抽取与扩展**，不做行为修改。任何"先在 T4 放宽、等 T8a 再收紧"的做法都属于留下真空窗，禁止。

**三条通用规则（写在依赖里，不在每个路由里重复判断）**

1. **写方法（除 `GET`/`HEAD`/`OPTIONS`）一律要求 `Origin`，缺失即 403。** 不存在"没有 `Origin` 就放行"的分支。
2. **已成功解析出有效会话时，写请求才要求 `X-CSRF-Token`。** 限定语是"已解析出"而不是"带了 Cookie"：
   若 Cookie 残留但会话已过期/已撤销，解析结果是"无身份"，此时若仍要求 CSRF 头，客户端会拿到
   **403 `csrf_token_missing`** 而不是 **401** —— 前端按 403 去"重取令牌"，而 `/auth/csrf` 本身需要会话、
   同样返回 401，于是陷入"重取令牌 → 再写 → 又 403"的循环，**永远看不到"该重新登录"这个信号**。
   （登录接口本身不需要 CSRF 令牌，所以不是硬锁死，而是让客户端在错误的错误码上打转。）
   解析出有效会话之后没有任何豁免：无"内部调用"、无"同源就放过"。
3. **`X-Requested-With`、`Referer`、自定义 `X-Client-*` 头都不作为防护依据** —— 都能被非浏览器客户端自由设置，把它们当防护等于没有防护。

**非浏览器客户端（`curl` / 脚本 / 未来的 CLI）的安全边界**

| 问题 | 结论 |
|---|---|
| 能否靠"缺 `Origin` + 带某个特殊头"放行 | **不能**。这会把"可伪造的请求头"变成身份凭证，是复审明确禁止的 |
| 那这些客户端怎么调试 | 用**开发身份**（`APP_ENV=development` + 三重门禁），或写测试时直接注入会话记录；生产环境不接受无 `Origin` 的写请求 |
| 将来真需要 API 客户端 | 另起一条**独立认证面**（`Authorization: Bearer <API token>`，令牌单独签发、单独撤销、不与 Cookie 混用），届时 Cookie 路径的 CSRF 规则完全不变。本轮不做 |

### 9.7 CORS 不是 CSRF 防护（必须写在文档里，防止误判）

| 概念 | 管什么 | 不管什么 |
|---|---|---|
| CORS | 控制**跨源读取响应**（浏览器是否把响应体交给 JS） | **不管请求是否发出、是否被执行** |
| CSRF | 防止**跨站伪造请求被执行** | 不控制响应可读性 |

攻击者可以构造**简单请求**（`Content-Type: text/plain` / `application/x-www-form-urlencoded` / `multipart/form-data`）绕过预检，请求照常到达服务端并被执行，只是响应读不到 —— 对"删掉一条数据"这类副作用足够用了。

**因此**：① 写接口必须校验 `Origin` 与令牌；② 认证接口显式要求 `Content-Type: application/json`（非简单类型 → 强制预检 → 恶意源拿不到许可）；③ 不要把"我们配了 CORS"当成 CSRF 已解决。

### 9.8 令牌在传输与日志中的约束

| 约束 | 做法 |
|---|---|
| 只走请求头 | `X-CSRF-Token`。**永不**放进 URL / 查询参数（会进访问日志、浏览器历史、`Referer`） |
| 响应体不下发到日志 | `/auth/csrf` 与登录/注册响应体中的令牌属"可重放但需配合会话"的敏感值，按凭据同级处理 |
| 日志过滤清单 | `cookie`、`set-cookie`、`authorization`、**`x-csrf-token`**（v2 新增）四者一律在请求日志中间件里剔除 |
| 缓存 | 所有认证相关响应 `Cache-Control: no-store`；`Vary: Origin` 必须存在，否则共享缓存可能把带 `Access-Control-Allow-Origin` 的响应喂给别的源 |
| 错误信息 | 403 的响应体只有 `{code, message, details: null}`，**不回显收到的令牌、不回显期望值** |

### 9.9 前端接入约定（Phase 5 实施，此处先定契约）

| 约定 | 说明 |
|---|---|
| 存储位置 | **内存变量**（模块级），不放 `localStorage` / `sessionStorage`：两者都会把令牌持久化到磁盘并跨标签页共享，XSS 之外还多一个"本机取证"的面 |
| 取令牌时机 | ① 应用启动后首次需要写操作前；② 登录/注册成功后直接用响应体里的令牌（**T8a 起响应体才有该字段**；此前只能走 ①）；③ 收到 `csrf_token_expired`/`invalid` 时 |
| 失败重试 | 收到 403 且 `code in (csrf_token_missing, csrf_token_invalid, csrf_token_expired)` → **最多重取一次令牌并重试一次原请求**，仍失败则上报用户。**禁止无限重试**（会变成自我 DoS） |
| 多标签页 | 各标签页独立取令牌，互不影响（令牌无状态，多个并存有效） |
| 并发写 | 同一标签页内的并发写共用同一令牌即可，无需串行化 |

---

## 10. 错误语义与防用户枚举

| 场景 | HTTP | `code` | 响应体是否区分原因 |
|---|---|---|---|
| 未登录访问受保护接口 | 401 | `authentication_required` | 不区分（沿用现有）。**四种成因完全同形**：无 Cookie / 令牌伪造 / 空闲过期 / 绝对过期 / 已撤销 |
| 登录：邮箱不存在 | 401 | `invalid_credentials` | **除 `request_id` 外逐字段相等**（状态码、`code`、`message`、`details`、其余响应头）；精确断言见 §10.5 |
| 登录：密码错 | 401 | `invalid_credentials` | 同上 |
| 登录：账号被禁用（将来） | 401 | `invalid_credentials` | 同上（对外不暴露"你被禁用"） |
| 会话过期/已撤销 | 401 | `authentication_required` | 一致；差异只写服务端日志 |
| `Origin` 缺失或不在白名单 | 403 | `origin_not_allowed` | 可区分（这不是账号信息） |
| 缺 `X-CSRF-Token` | 403 | `csrf_token_missing` | 可区分 |
| 令牌结构/签名不符 | 403 | `csrf_token_invalid` | 可区分 |
| 令牌超过 12h 窗口 | 403 | `csrf_token_expired` | 可区分（前端据此重取令牌） |
| 登录限流 | 429 | `too_many_attempts` | 可区分，且带 `Retry-After` |
| 注册：邮箱已存在 | 409 | `email_taken` | **明确告知"该邮箱已注册"**（决策 D3：这是刻意的取舍，见下） |
| 密码不合规 | 422 | `validation_error` | 可区分（属表单校验，不泄漏账号信息）；**响应体不回显用户输入**，见 §10.2 |

**实现要点**：`AppError` → `{code, message, details, request_id}` 的响应结构已经统一（`app/core/errors.py`），新增错误类直接继承即可。**唯一的例外是 `headers`**：401 需要同时下发清除 Cookie 的 `Set-Cookie`，因此 `AppError` 已增加可选 `headers` 字段、异常处理器透传（v3 修正，见 §17 与 §10.5）。**新增的 `invalid_credentials` 必须写成与 `authentication_required` 结构完全同形**，避免"响应形状不同"成为侧信道。

**T4 阶段如何承载这两个码（2026-10-26 裁决 D22）**：T4 **不新增错误类**，直接用 `AppError(message, code=..., status_code=...)` —— 构造器支持实例级覆盖 `code` / `status_code` / `headers`，异常处理器只补 `request_id` 并透传 `headers`，因此响应形状与本表逐字段一致。T5 再把它们抽成 `InvalidCredentials` / `EmailTaken`，**抽类时 `code` / 状态码 / `message` 必须逐字不变**，否则 §10.5 的 A2/A3 断言与前端映射会静默漂移。

**禁止复用 `AuthenticationRequired` 表达登录失败**：它是"会话失效"语义（§13.3，四种成因同形），且按 §7.2 需附清除 Cookie 的 `Set-Cookie`。两者混用会让"没登录"与"密码错"在日志与前端分支上同时失真。

### 10.1 三个 403/401 的取舍：为什么 CSRF 错误可以"说得清楚"

`Origin` / CSRF 错误可以给出具体原因，因为它们**与账号是否存在无关**。反过来，凡是"原因"能反推出账号信息的（登录失败、找回密码、注册冲突），才必须统一或接受已知泄漏。这条界线比"所有错误都模糊化"更实用：前端需要区分"重取令牌"与"回登录页"，模糊化只会让用户卡住。

### 10.2 422 不能回显输入（容易漏的一处）

FastAPI 默认的 `RequestValidationError` 会把**出错字段的原值**放进 `errors[].input`。对一个"密码太短"的 422，这就把明文密码写进了响应体（进而可能进浏览器控制台、监控上报、错误日志）。

| 要求 | 做法 |
|---|---|
| ~~认证相关路由注册专用校验异常处理器~~ | **已由全局处理器满足（2026-10-26 实测 + 裁决 D22）**：`app/core/errors.py::_validation_error_handler` 只输出 `loc` / `msg` / `type`，**不含 `input`、不含 `ctx`**。因此 T4 **不再新增**专用处理器 —— 重复造一个只会带来"两处结构将来不一致"的风险 |
| `details` 里不出现任何请求值 | 沿用全局实现的白名单：只输出字段名与"为什么不合法"（如 `min_length`）；新增的业务 422（如 `PasswordPolicyError`）只在 `details` 放 `reason` 与静态策略值 |
| 断言测试（**T4 的验收项**） | 发送 `{"password": "short"}` → 422，断言响应全文**不包含** `short`；同时断言 `set(error) == {code, message, details, request_id}` |

### 10.3 "响应时间防枚举"的可测试表述（v2 修正）

v1 写的是"响应耗时都一致"—— **这是无法验收的承诺**。JIT 预热、GC、数据库缓存、CPU 调度都会让两次请求差出几毫秒，任何基于"耗时相等"的断言在 CI 上必然抖动，最后只能被删掉或被 `sleep` 掩盖。

改为两条**确定性**要求 + 一条**信息性**观测：

| 编号 | 要求 | 验收方式 | 性质 |
|---|---|---|---|
| E1 | 登录路径对"邮箱不存在"与"密码错"都**恰好调用一次** Argon2 校验（不存在时对固定的 dummy PHC 串校验） | 单元测试用 spy 统计 `verify_password` 调用次数与参数（断言 `dummy=True` 分支被走到） | **确定性，阻塞** |
| E2 | 两条路径的**代码路径深度一致**：不做"存在则查库、不存在则提前 return"的短路 | 分支覆盖：两条路径都覆盖到"生成 401"的同一函数 | **确定性，阻塞** |
| E3 | 抽样 30 次取**中位数**，两者差值 ≤ 10 ms | `@pytest.mark.timing`，**默认不跑**，只作为手动诊断 | 信息性，不阻塞 CI |

> 说明：E1/E2 保证"攻击者无法通过结构差异区分"，E3 只是"没有明显反常"的体检。把不可靠的统计断言留在默认测试里，只会训练团队忽略红灯。

### 10.4 为什么注册冲突选择"明确告知"（决策 D3）

| 方案 | 好处 | 代价 | 是否采用 |
|---|---|---|---|
| `409 email_taken` | 用户知道"该去登录/找回密码"，不会被卡在"注册没反应" | 泄漏"该邮箱注册过" | ✅ **采用** |
| 统一 `202 已发送邮件` | 不泄漏存在性 | 没有邮件通道 → 只能**假装**发了信，用户永远等不到邮件，等于骗人 | ❌ |
| 静默 `201` 但什么也不做 | 不泄漏 | 更糟：用户以为自己注册成功，下次登录必然失败 | ❌ |

代价的补偿措施：① 注册限流 5 次/小时/IP，把枚举成本抬高；② `email_taken` 的响应**不区分**"邮箱存在但账号被禁用"等内部状态；③ 该泄漏面已在 §3.4 U9 与本节显式记录，属于**知情接受**而非疏漏。真正的根治是等有邮件通道后改成"注册即发验证邮件 + 统一 202"，届时只需换这一处的返回。

### 10.5 "除 `request_id` 外逐字段相等"的精确含义与测试写法（v3 修正）

**为什么"逐字节相同"不可实现。** `_body()` 的 `request_id` 来自 `get_request_id()`，而它由 `RequestContextMiddleware` 按**每个请求**生成（`uuid.uuid4().hex[:16]`，或沿用客户端传的 `X-Request-ID`）。于是"错误密码"与"邮箱不存在"是两次独立请求，`request_id` 必然不同 —— 要求响应体逐字节相同，等于要求两条路径在同一个请求里发生，**这种测试必然红灯**。v2 的写法是把不可验收的断言写进了验收表。

**改为可验收的形态**：

| 断言 | 内容 | 属排除项 |
|---|---|---|
| A1 | 两次请求都返回 `401`，且 `code` 都是 `invalid_credentials` | — |
| A2 | 两次响应的 JSON **删掉 `error.request_id` 后完全相等**（`code` / `message` / `details` 逐字段比对，含 `details` 为 `null` 这一事实） | `error.request_id` |
| A3 | 信封结构未被改变：`set(error) == {"code", "message", "details", "request_id"}`，两处相同 | — |
| A4 | **同一请求内三处一致**：`error.request_id` == 该响应头 `X-Request-ID` == 该请求**日志实际格式化输出**里的 `request_id`。取证必须走**生产** `setup_logging()`（过滤器与 formatter 都是生产那套，`text` / `json` 各一遍），**两条失败路径都测**（未知账号、错密码）；**不得**用测试自建的 handler + 手工 `addFilter(RequestIdFilter())` 代替 —— 那只能证明"自挂的过滤器能写出 id"，证明不了生产链路会输出它 | — |
| A5 | 响应头除 `Date` / `Content-Length` / `X-Request-ID` 外，**名称与值逐对相同**，且**同名多值各自保留**（重复头不得被合并成 `a, b`）；**不比对 `Set-Cookie`**（§13.3 已说明差异合法） | `Date`、`Content-Length`、`X-Request-ID`、`Set-Cookie` |

**关于"两条路径在同一请求内共用同一个 `request_id`"这句（审核原文）**：两条登录路径是**两次独立请求**，结构上不可能共享 `request_id`，这句按字面无法实现。其实际要保障的语义是 A4 —— **一次请求内**响应体、响应头、日志三处的 `request_id` 必须是同一个值。本节按 A4 落地；若确实需要"两次请求可比"，做法是让测试显式发送相同 `X-Request-ID`（中间件会沿用客户端值），但**生产环境不应依赖这一点**（客户端可任意伪造该头，它只用于串联日志，不是安全边界）。

**测试写法（示例，T5 落地）**：

```python
def _comparable(resp) -> dict:
    body = resp.json()["error"]
    return {k: v for k, v in body.items() if k != "request_id"}

def test_login_failures_are_indistinguishable(api_client):
    wrong_pw = api_client.post("/api/v1/auth/login", json={"email": E, "password": "bad"})
    unknown = api_client.post("/api/v1/auth/login", json={"email": "nobody@example.com", "password": "bad"})
    assert wrong_pw.status_code == unknown.status_code == 401
    assert _comparable(wrong_pw) == _comparable(unknown)      # A2
    assert set(wrong_pw.json()["error"]) == {"code", "message", "details", "request_id"}  # A3
    assert wrong_pw.json()["error"]["request_id"] == wrong_pw.headers["x-request-id"]     # A4
```

> 注意 A4 依赖 `RequestContextMiddleware` 在响应上写 `X-Request-ID`（`app/core/middleware.py` 现状已如此）。若将来该中间件被移除，A4 要同步删掉，否则会变成"测试断言了一个不存在的头"。

---

## 11. 限流与暴力破解

### 11.1 部署假设（先承认边界，再谈策略）

> **已确认的验收前提（2026-10-26，决策 D12）**：Phase 3 **按单实例、单 worker 验收**。下表因此不是"暂定假设"，而是本阶段的正式验收口径 —— 进程内限流的保证范围**只到下表中"单实例、单 worker"这一行为止**，任何文字都不得把它写成多实例通用保证。

| 项 | 本阶段假设 | 含义 |
|---|---|---|
| 部署形态 | **单实例、单 worker**（`uvicorn --workers 1`） | 进程内计数器是**唯一**计数源，此时"全局一致"恰好等价于"进程内一致" |
| 计数存放 | 进程内字典（按 key 的滑动窗口） | 重启即清零；进程崩溃丢计数（可接受：崩溃本身已经中断了攻击） |
| 多 worker（`--workers 4`） | ⚠️ **每个 worker 各有一份计数** | 实际允许次数 = 配置值 × worker 数；失败退避也各自独立，攻击者可轮换连接命中不同 worker |
| 多实例 / 反向代理后的多副本 | ⚠️ **完全不共享** | 上述倍数进一步放大，且**没有**任何跨实例协调 |
| 验收标准 | **以单实例、单 worker 跑通全部限流测试** | 不得声称"多实例下限流有效" |

> 这不是"以后再说"的免责声明，而是**验收边界**：Phase 3 的"限流有测试"只对单进程成立。文档里必须写清，避免未来有人看到"限流已实现"就以为可以直接横向扩容。

### 11.2 为将来换存储留缝（现在不实现 Redis）

```
RateLimiter (Protocol)
  ├─ hit(key: str, *, limit: int, window: timedelta) -> Decision   # 允许/拒绝 + 剩余配额 + 重试秒数
  └─ reset(key: str) -> None                                       # 登录成功后清零失败计数

MemoryRateLimiter   ← 本阶段实现，进程内
RedisRateLimiter    ← 将来：只换依赖注入的一行，路由与服务代码不改
```

| 约束 | 理由 |
|---|---|
| 路由不直接 import 具体实现，只依赖 `RateLimiter` 协议（FastAPI `Depends` 注入） | 换后端时不动业务代码 |
| `Decision` 是纯数据（`allowed` / `retry_after` / `remaining`） | 测试可直接断言，不需要真正 sleep |
| 时钟从外部注入（`clock: Callable[[], float]`） | 退避与窗口都能用假时钟测试，避免测试里 sleep |
| key 的构造集中在一个函数（`login:acct:<email_hash>`、`login:ip:<ip>`、`register:ip:<ip>`、`global:ip:<ip>`） | 避免每个路由自己拼 key 导致口径不一致 |

### 11.3 策略

| 维度 | 策略 | 说明 |
|---|---|---|
| 登录：按账号 | 连续失败 5 次 → 指数退避（1s, 2s, 4s… 上限 5 分钟），15 分钟无失败则清零 | 计数 key 用**邮箱哈希**，不存明文邮箱 |
| 登录：按 IP | 10 次/分钟 | 防"同一 IP 撞很多账号" |
| 注册 | 5 次/小时/IP | 防批量抢注（开放注册的直接后果，见 §18.3） |
| `/auth/csrf` | 60 次/小时/会话 | 该接口计算量小，但它是"取令牌"入口，需防脚本刷日志 |
| 全局 | 每 IP 300 请求/分钟 | 基础保护，挡住明显的脚本 |
| 响应 | 429 + `Retry-After`（秒） | 明确告知何时可重试，避免客户端疯狂重试 |
| 失败路径 | 在**同一时间预算**内返回 | 不退避反而更快响应会变成"账号存在"的信号；与 §10.3 的 E1/E2 配合 |

**明确不做的**：不做"失败 N 次永久锁定账号" —— 那会变成攻击者用来锁死他人账号的武器（DoS 转向用户）。也不做"按 IP 封禁"，理由相同（NAT / 运营商级 NAT 下会误伤整片用户）。

> **阶段归属**：T6 只提供 `RateLimiter` 协议 + `MemoryRateLimiter` + `Depends` 注入，并挂到 **T4 已存在的两个端点**（`register` / `login`）上；`/auth/csrf` 的 60 次/小时在 **T8a 端点落地时**再挂 —— 现在还没有这个端点，给它写限流测试等于测一个不存在的路由。

### 11.4 限流必须有的测试（否则等于没做）

| 用例 | 断言 |
|---|---|
| 同账号连续 5 次密码错 → 第 6 次 | 429 + `Retry-After` ∈ (0, 301]；且 5 次错误的响应体完全一致（不漏"还剩几次"） |
| 退避序列 | 假时钟推进，断言允许重试的时刻依次为 +1s / +2s / +4s，封顶 300s |
| 15 分钟无失败后清零 | 假时钟推进 901s，第 6 次恢复为 401（不是 429） |
| 同 IP 不同账号 | 第 11 次/分钟内 → 429（按 IP 维度独立生效） |
| 注册 5 次/小时后第 6 次 | 429（即使邮箱都不同） |
| 登录成功 | 清零该账号的失败计数（否则"改对密码后仍被退避"） |
| 429 是否泄漏账号存在性 | 未注册邮箱同样会触发 429（按 IP 维度），不因账号不存在而豁免 |
| 多 worker 行为 | **不做断言**，但在测试注释与文档里标注"本测试仅对单 worker 有效" |

**"登录成功清零"这条的落地（2026-10-27 复核）**：本条与 §11.2 的 `reset(key)` 协议注释是**同一个口径**（成功即清零），实现按此对齐 —— `routes/auth.py` 的 `login` 在 `auth_service.login()` 返回后调用 `attempt.reset()`，用例 `tests/test_rate_limit_api.py::test_successful_login_clears_the_failure_count` 锁死它（断言"成功后再错一次是 401 而不是 429"，并直接读 `consecutive_failures == 0`）。⚠️ Round 21 的任务说明曾写"不清零"，与本节冲突；**以本节为准**，Round 22 更正实现。

**仍然存在的风险**：攻击者用大量分布式 IP（僵尸网络）时，按 IP 的限流失效；按账号的退避仍有效。这是本项目能接受的上限（无 CAPTCHA、无设备指纹，均超出 Phase 3 范围）。

---

## 12. 审计日志

只记**事件**，不记**凭据**。

| 事件 | 记录字段 | 禁止记录 |
|---|---|---|
| 登录成功 | `event=auth.login.success`, `user.public_id`, `session.id`, `user_agent` | 密码、令牌原文、令牌哈希 |
| 登录失败 | `event=auth.login.failure`, `reason`（`no_identity` / `bad_password` / `rate_limited`）, 邮箱的**哈希前 8 位**（可关联同一账号的尝试，又不落明文邮箱） | 用户输入的密码、完整邮箱 |
| 退出 | `event=auth.logout`, `session.id` | — |
| 会话撤销 | `event=auth.session.revoked`, `session.id`, `reason` | — |
| 改密 | `event=auth.password.changed`, `user.public_id`, 撤销的会话数 | 新旧密码 |
| 开发身份生效 | 沿用现有 `WARNING` 日志 | — |
| 删号（将来） | `event=user.deleted`, `user.public_id`, 级联删除的行数 | 邮箱、密码哈希 |

**落地（2026-10-28，T9）** —— 六个事件与实现的对应关系，全部集中在 `apps/api/app/core/audit.py`（logger 名 `app.audit`）：

| 事件 | 实现函数 | 生产者 | 备注 |
|---|---|---|---|
| `auth.login.success` | `login_succeeded()` | `auth_service.login()` | `user_agent` 先经 `safe_text()`（去控制字符 + 截 255，D18）再入日志 |
| `auth.login.failure` | `login_failed()` / `login_rate_limited()` | `auth_service.login()` 的两条失败路径；`deps.guard_login_attempt()` 的 429 分支 | `reason` 用 `LOGIN_FAILURE_REASONS` 白名单校验，写错直接抛 `ValueError`；`rate_limited` 必须由**依赖**记（路由不会被执行） |
| `auth.logout` | `logged_out()` | `auth_service.logout()` | **仅当 `rowcount == 1`** 才记：幂等退出没有状态变更，记了会让退出次数多于会话数 |
| `auth.session.revoked` | `session_revoked()` | `auth_service.revoke_session()`；`change_password()` 的批量撤销 | 单条记 `session_id`；批量只拿得到条数（`revoke_others` 不回 id），因此记 `count` 而**不伪造** `session_id` |
| `auth.password.changed` | `password_changed()` | `auth_service.change_password()` | 只记 `public_id` + 撤销条数 |
| `user.deleted` | `user_deleted()` | **无**（Phase 3 没有 `/auth/delete-account`，§19） | 函数按 §12 表格落位并有形状测试，但**不假装已被某个端点触发** |

**没有发明的两个事件**：① 注册（`auth.register.success`）—— 表里没有，且注册后紧跟自动登录，已由 `auth.login.success` 覆盖，因此仍是普通业务日志 `account registered: user_public_id=…`；② 改密被拒（`reason=bad_current_password`）—— 表里没有，仍是 `logger.warning`，且不含任何凭据。

**结构性保证**：`test_audit_helpers_cannot_accept_raw_credentials` 用 `get_type_hints` 断言这 9 个函数的签名里**没有** `password` / `token` / `raw_token` / `secret_hash` 这类参数 —— 收不了的参数写不进日志，这比"记得别写"可靠。

**中间件要求**：请求日志必须显式排除 `cookie` / `set-cookie` / `authorization` / **`x-csrf-token`** 四个头。Phase 2.7 已实测应用日志会把 DSN 密码段掩码成 `***`，这条纪律要延续到请求头。

> **落地（2026-10-28）**：`core/middleware.py` 的访问日志**只记**方法 / 路径 / 状态码 / 耗时 —— **不记请求头、不记请求体、不记查询串**。这不是"暂时没写"：`test_access_log_never_contains_sensitive_header_values` 会发一个带齐四个头（加一个自定义头作对照）的请求，断言四个值一个都没进日志、同时访问日志确实写了这次请求（阳性对照）—— 也就是说，"顺手把 headers 打出来方便排障"这种退化会被 CI 直接拦下。

### 12.1 禁止进入日志 / 错误响应 / 审计事件的清单（复审问题 6）

| 类别 | 具体值 | 为什么连"哈希后 8 位"都不行 |
|---|---|---|
| 密码 | 明文、任何形式的截断、`repr` | 用户常复用密码，截断片段也会削弱撞库防护 |
| 会话令牌 | 原始 43 字符串、其 SHA-256、Cookie 原始头 | 原始串 = 直接登录；哈希 = 可离线比对 |
| CSRF 令牌 | `X-CSRF-Token` 值、响应体中的 `csrf_token` | 与有效会话 Cookie 配合即可发起写请求；日志往往比库更容易被读到 |
| Cookie | 整个 `Cookie` / `Set-Cookie` 头 | 里面就是会话令牌 |
| 邮箱 | 完整地址 | 属个人数据；用 `SHA-256(email)[:8]` 关联同账号尝试即可 |
| 密码哈希 | PHC 串 | 可离线爆破（虽是慢哈希，但没必要给） |

**统一做法**：日志与错误都过同一个 `redact()`；`redact()` 的单元测试用**真实的字段名与真实长度的假值**断言输出中不出现这些子串。测试里用 `caplog` 全量抓取，断言 `assert "wm_" not in text` 之类**基于值**的检查（而不是"检查代码里有没有 print"）。

**落地（2026-10-28，T9）** —— `apps/api/app/core/redact.py` 是**唯一**的规则表，三层防线：

| 层 | 位置 | 覆盖什么 | 测什么 |
|---|---|---|---|
| ① 源头不写 | `app/core/audit.py` 的函数签名 | 根本收不到凭据（见 §12 的"结构性保证"） | `caplog` 看到的是**未脱敏**的 record，因此这层测的是真行为 |
| ② 出站过滤 | `RedactionFilter`（挂在 `setup_logging` 的 handler 上） | `record.msg` / `args` / `extra_fields` 全过一遍 `redact_text` | `test_redact.py` 直接调过滤器断言改写结果 |
| ③ 键名屏蔽 | `redact_value(key, value)` | 键名命中四个头 → 整个值变 `<redacted>`（值本身"不像"令牌也不放过） | `test_sensitive_header_names_mask_the_whole_value` |

四类形态与处置：

| 类别 | 形态判据 | 处置 |
|---|---|---|
| 四个头 | 键名（`cookie` / `set-cookie` / `authorization` / `x-csrf-token`） | 整个值 → `<redacted>` |
| 会话令牌 | **恰好** 43 个 base64url 字符，且两侧不得再接同类字符 | → `<token>` |
| 邮箱 | `local@domain.tld`（比 `validate_email_shape()` 宽，宁可多杀） | → `<email:fp=前 8 位哈希>` |
| PHC 串 | `$argon2id$v=…$m=…,t=…,p=…$salt$hash` | → `<phc>` |

**两条容易写错的细节**（都有用例锁）：
- **顺序**：PHC 必须先于令牌。反过来会让 43 字符规则把 PHC 切成 `<token>` + 一截残渣，而残渣里带着精确的 `m=65536,t=3,p=4` —— 足以让人按同一套参数离线爆破。
- **邮箱正则刻意不含 `/` 与 `:`**：RFC 5322 的 atext 含 `/`，但放进来会让 `https://x.test/user@example.com` 整体被当成邮箱吃掉协议与主机名，日志里只剩 `https:<email:fp=…>` —— 安全上无害，排障时却丢了唯一有用的部分。
- **过滤器覆盖不到异常堆栈**（`exc_info` 在过滤器之后才渲染）。**只要异常消息里没有凭据，就不构成泄漏面**（本项目不把凭据放进异常消息，`IssuedSession` / `AuthIdentity` 的 `repr` 也从源头排除了），所以第 ① 层才是真正的保证 —— 这一点写在 `redact.py` 的 docstring 里，不假装"过滤器兜住一切"。

  > **2026-10-30 实测（只读探针，未改日志基础设施）**：向 `logger.warning(..., exc_info=True)` 注入一段含 43 字符令牌 / PHC / 邮箱 / 带口令 DSN 的异常消息，**普通消息四处全部被脱敏**，而**异常堆栈四处原样输出**（`text` 与 `json` 两种 formatter 都一样）—— 机制层面的泄漏面**已确认存在**。本仓库当前会走这条路径的调用点是 `auth_service._safe_rollback` 的 `logger.warning("register rollback failed...", exc_info=True)`。风险是否兑现取决于异常消息里有没有凭据：实测 psycopg 的两类连接失败（连接超时、DNS 解析失败）的消息里**不含口令**，因此目前是"机制敞着、但未见实际泄漏"。**最小修复方案（未实施）**：在 `app/core/logging.py` 里给 formatter 加一个 mixin —— `def formatException(self, ei): return redact_text(super().formatException(ei))`，让 `TextFormatter` 与 `JsonFormatter` 都继承它（约 8 行、单文件、不动 `redact.py` 的规则表）；并单独评估是否给 `redact_text` 增加一条 URI/DSN 规则（现在带口令 DSN 只是被邮箱规则**碰巧**盖住一部分）。

**阶段归属**：`redact()` 统一入口与结构化事件属 **T9**；**T4 只承担最小纪律** —— 不把密码、原始令牌、`csrf_token`、邮箱、PHC 串写进日志与错误响应（§12.1 的清单对 T4 全部适用），且登录失败只记 `reason` 与邮箱哈希前 8 位。**不得**以"审计还没做"为由在 T4 里临时拼日志字段。

### 12.2 账号删除、会话级联与日志保留（复审问题 III.4）

这三者的目标互相冲突，必须显式取舍：

| 对象 | 删号时的行为 | 理由 |
|---|---|---|
| `items` | `ON DELETE CASCADE` 物理删除 | 用户数据必须真的消失 |
| `auth_identities` | `ON DELETE CASCADE` 物理删除 | 删凭据 |
| `sessions` | `ON DELETE CASCADE` 物理删除 | 删号即全端下线 |
| 结构化审计日志（stdout / 将来的日志系统） | **不删除**，且**无法**删除 | 日志是追加写的，且已离开进程；承诺"删号即抹掉日志"是做不到的 |
| 日志里的标识 | 只有 `public_id`（随机 UUID）与邮箱哈希前 8 位 | 无 `public_id` → 用户映射时，日志不可反查到人 |

**因此必须承认**：删号 ≠ "所有痕迹消失"。可承诺的是"**业务数据与凭据立即物理删除；日志中的伪匿名标识按保留期（建议 30 天）自然滚掉**"。这个表述要写进用户可见的说明，不要写成"彻底删除所有数据"。

> 本阶段**不实现**删号接口（§19），此处只定语义。将来实现时必须同时做到：① 单事务级联；② 删除前撤销所有会话；③ 记录 `user.deleted` 事件但**不含**邮箱。

### 12.3 401 / 403 的成因：只进日志，响应保持统一（2026-10-28 T9 新增）

§10 要求 401 的四种成因**完全同形**，403 的三个 CSRF 码**可以区分**。这条在 T9 之前只有前半句落地：响应确实同形，但日志里也没有成因，排障只能猜。T9 把它补成"**响应不变，日志可辨**"。

| HTTP | 日志事件 | `reason` 取值 | 记录位置 |
|---|---|---|---|
| 401 | `auth.session.rejected` | `unknown`（格式不对 / 查不到）、`revoked`、`absolute_expired`、`idle_expired`、`not_rejected`（**判据不一致的警报**，出现在这里即有 bug） | `identity._context_from_session()`，经 `session_service.describe_rejection()` 得出 |
| 401 | `auth.context.missing` | `no_cookie`（无 Cookie 且不允许开发身份）、`user_missing` | `identity.resolve_user_context()` |
| 403 | `http.origin.rejected` | `missing`、`not_in_whitelist` | `deps.require_origin()` |
| 403 | `http.csrf.rejected` | `missing`、`invalid`、`expired` | `deps._verify_csrf_if_session()`（捕获三个异常后**原样重抛**） |
| 429 | `auth.login.failure` | `rate_limited` | `deps.guard_login_attempt()` |

**三条实现约束**：
1. **`describe_rejection` 是失败路径上的第二条查询**。`resolve` 的四个判据全在 SQL 里，`None` 表达不出是哪一条；改 `resolve` 的返回值会动 T3 已定稿的构件级契约，因此改为在**已经要返回 401** 的路径上多一次按唯一索引的点查询（由 T6 的限流兜住开销），成功路径一次都不付。
2. **两份判据必须互为补集**：`resolve` 用 `> now()`，`describe_rejection` 用 `<= now()`。方向或常量任一处改错，都不会让任何行为测试红掉，只会**让日志说谎** —— 由 `test_describe_rejection_agrees_with_resolve` 对四种构造状态逐一验证"resolve 拒绝 ⟺ 成因不是 `not_rejected`"。
3. **响应体一个字段都不改**。成因只出现在 `app.audit` 流；`test_401_cause_is_logged_but_response_stays_uniform` 同时断言"日志里有 `reason=revoked`"与"响应仍是 `authentication_required` / 固定 `message` / `details=null`"。

`Origin` 的**值**刻意不进日志（客户端可控，写进去等于给日志注入开口子），只记分类。

---

## 13. 开发身份与认证：分环境的行为矩阵（v2 重写）

现状已有一层保护（`Settings` 构造期拒绝 `production + dev_user_enabled`），Phase 3 要再加两道：

| 层 | 措施 |
|---|---|
| 配置层 | **保持现状**：`APP_ENV=production` + `DEV_USER_ENABLED=true` → 启动即失败（`ValueError`），补回归测试锁死 |
| 解析层 | **先解析会话；只有在"完全没有会话 Cookie"时，才允许回落到开发身份**（且仍需三重环境门禁） |
| 输出层 | `/health` 与启动日志暴露**进程级** `auth_mode`（`development_identity` / `unauthenticated` 两值），让"这个实例允许什么身份来源"永远可见；**单次请求**用了哪种身份记在 `UserContext.origin`（`development_identity` / `authenticated`），由审计日志输出为 `identity_source`。**不要**把 `session` 塞进 `auth_mode` —— 那是范畴错误（§15.1） |
| 测试层 | 见下表；`APP_ENV=test` 下开发身份**默认关闭**，需要时用显式 fixture 打开 |

> 设计取舍：**保留**开发身份而不是删掉。理由：Phase 4/5 要写上传与前端，每次调试都真登录一遍会显著拖慢；而它的风险已被三重门禁压到"配置写错才可能触发"，且 `production` 下启动即失败，不是静默放行。

### 13.1 必须修正的一个错误结论

v1 的测试矩阵第一行写的是「无 Cookie 调 `/items` → 全部 401」，并把它当成普遍结论。**这在开发身份开启时不成立**：

| 配置 | 无 Cookie 的 `GET /items` | v1 的说法 |
|---|---|---|
| `APP_ENV=development` + `DEV_USER_ENABLED=true` + `DEV_USER_PUBLIC_ID` 有效 | **200**（以开发身份返回该用户的衣物） | ❌ 说成 401 |
| 其他任何配置 | 401 | ✅ |

所以断言必须**按环境分开写**，不能写成一句"没有 Cookie 必然 401"。

#### 13.1.1 `APP_ENV` 的实际取值域，以及 `DEV_USER_ENABLED=true` 时的真实行为

`AppEnv`（`apps/api/app/core/config.py:19-22`）**只有三个值**：`development` / `staging` / `production`。
**不存在 `test`** —— 设 `APP_ENV=test` 会让 `Settings` 在构造期就失败，进程起不来（不会静默降级成 development）。
这一点必须写清，否则测试里"用 `APP_ENV=test` 表示测试环境"会得到一个连进程都没有的场景。

| 环境 | `DEV_USER_ENABLED=true` 时的实际行为 |
|---|---|
| `development` | 开发身份生效（三条件满足时） |
| `staging` | **能启动**，但 `app_env is AppEnv.development` 为假 → 开发身份**不生效**，需要身份的接口一律 401 |
| `production` | **启动即失败**（`_guard_development_identity` 抛 `ValueError`） |
| `test` | **不存在此枚举值**；设 `APP_ENV=test` 会导致启动失败 |

> 因此 §13.2 矩阵里的 "T（pytest 测试环境）"**不是第四个 `APP_ENV` 值**：pytest 运行时用的是
> `APP_ENV=development` + `DEV_USER_ENABLED=false`（`conftest._clean_env` 就是这么设的），
> 等价于矩阵里的环境 N。写测试时不要发明 `APP_ENV=test`。

### 13.2 环境 × 凭据 完整矩阵

四种环境：**D**（development + 开发身份启用）、**N**（development/test 但开发身份关闭）、**T**（pytest 测试环境）、**P**（production）。

| # | 环境 | 请求携带 | 受保护接口（`/items`）期望 | 请求级身份来源（`ctx.origin`） | 关键理由 |
|---|---|---|---|---|---|
| 1 | D | 无 Cookie | **200**，`user_id` = `DEV_USER_PUBLIC_ID` 对应者 | `development_identity` | 开发便利，唯一允许"无凭据即身份"的分支 |
| 2 | D | 合法会话 Cookie | **200**，按该会话的用户 | `authenticated` | 会话优先于开发身份（不能让开发身份覆盖真实登录） |
| 3 | D | **无效** Cookie（伪造/过期/已撤销） | **401**，并附清除 Cookie | `unauthenticated` | **不回落**到开发身份：回落会让"带坏 Cookie"变成"静默换身份"，掩盖真实故障 |
| 4 | D | 有效 Cookie，但 CSRF 缺失（写请求） | **403**（先 401 才轮到 403 的判断也成立，见 §7.3） | `authenticated` | 开发身份不能豁免 CSRF |
| 5 | N | 无 Cookie | **401** `authentication_required` | `unauthenticated` | 这就是 v1 那条结论真正适用的范围 |
| 6 | N | 合法会话 Cookie | **200** | `authenticated` | 认证路径在开发环境同样要能测 |
| 7 | T（pytest 默认，**不是 `APP_ENV=test`**，见 §13.1.1） | 任意 | 由 fixture 显式注入会话或开关开发身份；**默认等价于 N** | — | 避免测试"碰巧因为开发身份而通过" |
| 8 | P + `DEV_USER_ENABLED=true` | 任意 | **进程启动失败**（`ValueError`），请求永远到不了路由 | — | 配置层拦截，不是请求层 |
| 9 | P | 无 Cookie | 401 | `unauthenticated` | — |
| 10 | P | 伪造/过期/已撤销 Cookie | 401 | `unauthenticated` | 四种成因同形（§10） |
| 11 | P | 携带任何"开发身份相关"的请求头 / 查询参数 | 401（**完全不读取**） | — | 身份只从会话来；请求里自报的标识一律不采信（§2 铁律） |

### 13.3 Cookie 状态细分（都应是 401，且响应除 `request_id` 外逐字段一致）

| Cookie 状态 | HTTP | 清除 Cookie | 服务端日志 |
|---|---|---|---|
| 缺失 | 401 | 否（本来就没有） | `auth.session.absent` |
| 格式非法（长度≠43、含非法字符） | 401 | ✅ | `auth.session.malformed` |
| 未知令牌（哈希查不到） | 401 | ✅ | `auth.session.unknown` |
| 空闲过期（`now - last_seen_at ≥ 7d`） | 401 | ✅ | `auth.session.idle_expired` |
| 绝对过期（`now ≥ absolute_expires_at`） | 401 | ✅ | `auth.session.absolute_expired` |
| 已撤销（退出） | 401 | ✅ | `auth.session.revoked(logout)` |
| 已撤销（改密被踢） | 401 | ✅ | `auth.session.revoked(password_change)` |

> "逐字段一致"指**响应体（`request_id` 除外）**与状态码，断言写法与排除项见 §10.5；`Set-Cookie` 是否存在会有差异（缺失时不必发清除指令）。这不算侧信道：攻击者本来就不知道对方的 Cookie 状态。

### 13.4 必须有的回归测试（锁死行为，防止将来"顺手"放宽）

| 用例 | 断言 |
|---|---|
| `Settings(app_env="production", dev_user_enabled=True)` | 抛 `ValueError`（构造期） |
| 环境 D 无 Cookie | 200（**明确断言这是有意为之**，与第 5 行形成对照） |
| 环境 D 带坏 Cookie | 401，**不是** 200 |
| 环境 N 无 Cookie | 401 |
| 生产环境 + 任意 Cookie | 401，且日志 `auth_mode=unauthenticated` |
| `/health` | 始终 200；**进程级 `auth_mode` 只有两种取值**（`development_identity` / `unauthenticated`），三种情况（D / N / P）都必须能被如实读到。**不要**断言第三种取值 `session` —— 它不存在（§13.1.1、§15.1） |

---

## 14. 接口清单（设计）

| 方法 | 路径 | 认证 | `Origin` | CSRF 令牌 | 说明 |
|---|---|---|---|---|---|
| `POST` | `/api/v1/auth/register` | 否 | ✅ | ❌（§9.5） | 建 `users` + `auth_identities` + `sessions`（**同一事务**，D23），**自动登录**（D5）；请求可带 `display_name`（≤64，空串归一 `null`，D27）；冲突 → `409 email_taken`（D3）；5 次/小时/IP（T6）；响应 `201 { user: {public_id, display_name} }`，**`csrf_token` 自 T8a 起加入**（D21） |
| `POST` | `/api/v1/auth/login` | 否 | ✅ | ❌（§9.5） | 统一 `401 invalid_credentials`；响应 `200 { user }`，**`csrf_token` 自 T8a 起加入**（D21）；10 次/分/IP + 账号退避（T6） |
| `GET` | `/api/v1/auth/csrf` | 是 | — | — | 返回 `{csrf_token, expires_in}`；`no-store`；60 次/小时/会话 |
| `POST` | `/api/v1/auth/logout` | 可选 | ✅ | 有会话时 ✅ | 撤销当前会话 + 清 Cookie。**幂等**：无有效会话也返回 204 |
| `GET` | `/api/v1/auth/me` | 是 | — | — | `{public_id, display_name, email}`；**邮箱为完整值、不脱敏**（2026-10-26 裁决 B-5：本人看自己，脱敏只对"给别人看"有意义）；开发身份无注册记录 → `email=null` |
| `GET` | `/api/v1/auth/sessions` | 是 | — | — | 本人活跃会话（`id` / `issued_at` / `last_seen_at` / `user_agent` / `current`）；排序、上限与"活跃"判据见下方"已裁决"表 |
| `DELETE` | `/api/v1/auth/sessions/{id}` | 是 | ✅ | ✅ | 只能撤自己的，别人的 → 404（不 403，避免泄漏 id 存在性）；撤销原因记 `logout`（2026-10-27 裁决，见 §6.3 末段） |
| `POST` | `/api/v1/auth/password` | 是 | ✅ | ✅ | 改密（需当前密码）→ 撤销其他会话，当前会话保留。**响应 `200 {revoked_sessions: N}`**（§13 U11 要求"需在响应里明确告知"；204 无法告知，故用响应体） |

> 完整的"哪个接口要什么"以 §9.6 的矩阵为准，本表只是索引；两处若冲突，以 §9.6 为准并修正本表。

**阶段归属（2026-10-26 裁决 D21/D26 —— 与 §15 的任务表必须一致）**

| 端点 | 阶段 | 备注 |
|---|---|---|
| `POST /auth/register`、`POST /auth/login` | **T4** | 含最小 `Origin` 校验（D25）；响应不含 `csrf_token` |
| `GET /auth/me`、`GET /auth/sessions` | **T7** | 只读、无需 CSRF；`GET /auth/sessions` 需要新增会话列表查询能力（T3 没有，**T7 已新增 `list_active_sessions`**，见 §15 的 T7 行） |
| `GET /auth/csrf` | **T8a** | 需要会话 + 令牌函数，两者都不在 T4 |
| `POST /auth/logout`、`DELETE /auth/sessions/{id}`、`POST /auth/password` | **T8b** | 写操作，按 §9.6 要求 `Origin`（有会话时还要 `X-CSRF-Token`） |

> **`GET /auth/sessions` 与 `DELETE /auth/sessions/{id}` 分属两个阶段**：前者只读、后者是写操作，不要合并成一个任务。**T4 的端点范围到此为止** —— 上面"不负责"的四个端点归后续阶段，不得以"反正都在 auth.py 里"为由提前实现。

**`GET /auth/sessions` 的四项与 `GET /auth/me` 的邮箱口径（2026-10-26 已裁决，T7 按此实现）**

上表此前只定了"返回什么字段"，下列四项标为"待人工决定"。2026-10-26 已逐项裁决（编号沿用 T7 开工前的 B-1～B-5，见 `docs/reports/2026-10-26-phase3-t7-identity-and-sessions.md` 与 `docs/reports/2026-10-27-phase3-t7-acceptance-audit.md`）：

| 原未定项 | 裁决 | 实现要点 |
|---|---|---|
| 排序规则与是否分页/上限 | **B-1**：`ORDER BY last_seen_at DESC, id DESC` + `LIMIT 50`，不做分页，超额静默截断（不返回 `truncated` 标志） | `id` 是 tie-breaker，不是可选：同一秒内的多次续期会让 `last_seen_at` 完全相同，只按它排序时 PG 顺序不稳定，列表会"自己跳"。`(last_seen_at, id)` 也正好是将来 keyset 分页的游标 |
| "活跃"的确切判据 | **B-2**：与鉴权**同一口径** —— `revoked_at IS NULL` **且** `absolute_expires_at > now()` **且** `last_seen_at > now() - 7d`；由 `session_service._active_session_predicates()` 提供**唯一一份**定义，`resolve` 与列表共用 | 只查 `revoked_at IS NULL` 会把"其实已过期、只是还没被 `purge_expired` 删掉"的行列出来，用户会看到 3 个活跃设备、其中 2 个一用就 401 |
| 是否包含当前会话的标记 | **B-3**：返回 `current: bool`，**由服务端计算**（服务层收 `current_session_id` 参数，路由从 `ctx.session_id` 传入） | 客户端读不到 `HttpOnly` Cookie，无法自己判断；没有这个标记，"别删错设备"这个 UX 无法实现 |
| 是否返回 `revoked_reason` | **B-4**：**不返回** | ① 按 B-2 判据列表里所有行 `revoked_at IS NULL`，该字段恒为 `NULL`；② 将来若放宽判据，它会告诉一个已控制会话的攻击者"管理员刚做了什么" —— 反向信息泄漏。需要这个信息时另开"登录历史"端点，独立授权 |
| （本轮补问）`/auth/me` 是否返回邮箱 | **B-5**：返回**完整**邮箱 | 本人看自己不需要脱敏；担心日志/截屏带出应靠 §12.1 的日志过滤，而不是对本人打码 |

**已知取舍（B-3 的连带）**：`sessions.id` 是自增 `BigInteger`，暴露它等于泄漏"该用户累计签发过多少会话"（≈ 注册时长 × 登录频率）。要彻底消除需给 `sessions` 加 `public_id` 列 —— **需要迁移，本阶段不做**；`DELETE /auth/sessions/{id}` 本来就必须暴露该 id，且只能枚举自己的、越权一律 404。

**两个只读端点共同要求**：`Cache-Control: no-store`（§9.5）；`user_agent` 是客户端完全可控的字符串，服务端只做 255 字符截断（D18），**前端渲染前必须转义**。

**不新增的**：`/auth/forgot-password`、`/auth/reset-password`、`/auth/verify-email` —— 都需要邮件通道，当前没有。**也没有** `/auth/delete-account`（§19）。

**现有接口的变化**：`/api/v1/items/*` **零改动**。它们已通过 `UserContextDep` 取身份，认证接入后自动受保护；CSRF 与 `Origin` 校验在**依赖层**统一施加，不落到每个路由上。

---

## 15. 实施任务拆分（审核通过后才动手）

| 编号 | 任务 | 主要产出 | 依赖 |
|---|---|---|---|
| T1 | 依赖与密码哈希工具 | `argon2-cffi`；`app/core/security.py`：`hash_password` / `verify_password` / `needs_rehash` / `dummy_verify`；**实测单次耗时 + 并发峰值内存**，据此定参并**定下** `AUTH_HASH_CONCURRENCY`（§8.1，实测见 §8.2）；`normalize_email()` / `validate_email_shape()`（规则口径见 §6.4.1）。**配置字段与并发信号量不在 T1，移到 T5**（§8.3，决策 D11） | — |
| T2 | 数据模型 | **2026-10-26 已完成**（revision `af37d9912ee1`，`down_revision=6efff137cb6c`）：`apps/api/app/models/auth_identity.py`（`AuthIdentity`）、`apps/api/app/models/auth_session.py`（`Session`，表 `sessions`）+ 一次迁移建两表（`revoked_reason` 六个取值、`UNIQUE(provider,subject)`、`UNIQUE(token_hash)`、`ck_sessions_revocation_fields_consistent`；含 `upgrade`/`downgrade`）；`upgrade → downgrade -1 → upgrade` 往返与 `alembic check` 均通过；新增 34 项测试（模型契约 14 + 数据库行为 20）。**未做真实双连接并发测试**（D16） | T1 |
| T3 | 会话服务 | **2026-10-26 已完成**（提交 `2990624`）：**签发、解析、撤销、撤销其它会话、过期清理**五件事 —— `apps/api/app/services/session_service.py` 的 `issue` / `resolve` / `revoke` / `revoke_others` / `purge_expired`，配 `tests/test_session_service.py`（58 项）+ 改造后的 `tests/test_session_renewal.py`（6 项，合计 64）。令牌 `secrets.token_bytes(32)` → base64url 43 字符；摘要 `SHA-256(传输形态的字符串)`；四判据与时间比较**全部在 SQL 里**、用数据库 `now()`；五个函数**都不 commit**（D17）。**`session_service.renew` 包装函数不属于 T3**：按 **P-1 裁决（2026-10-26）移至 T7**，T3 既不补该函数，也不补"为转发而写"的测试（见 §15.1 与 D8） | T2 |
| T4 | 注册与登录路由 | **范围（2026-10-26 裁决 D21/D26）：只做 `POST /auth/register`、`POST /auth/login`。** 产出：`app/api/v1/routes/auth.py`；`app/api/v1/schemas/auth.py`（`extra="forbid"`、邮箱 ≤254 粗筛、`display_name` ≤64 且空串归一 `null`）；`app/services/auth_service.py`（**用例级服务，拥有注册事务**：三表同事务、全部成功才 `commit`、失败或冲突先 `rollback`、**按约束名**判 `IntegrityError` → `409 email_taken`）；登录走 `dummy_verify` 等时路径；**最小 `Origin` 校验**（缺失/不在 `cors_origin_list` → 403 `origin_not_allowed`）。错误码用 `AppError` 内联（D22），不新增错误类；**422 不需要专用处理器**（全局已去 `input`），只加"不回显输入"断言。**不含**：`GET /auth/csrf`、响应体 `csrf_token`、CSRF 令牌校验、限流、哈希并发信号量、`renew` 接线 | T3 |
| T5 | 统一错误与防枚举 | **把 T4 已内联的 `invalid_credentials` / `email_taken` 抽成 `InvalidCredentials` / `EmailTaken`，`code` / 状态码 / `message` 逐字保留（D22）**；`OriginNotAllowed` / `CsrfTokenMissing` / `CsrfTokenInvalid` / `CsrfTokenExpired` / `TooManyAttempts`；登录两条路径的 E1/E2 可测化（T4 已按"两条路径都走完、恰好一次 `verify_password`、不存在时 `dummy_verify`"实现**行为**，T5 只补 spy 断言）；§10.5 的 A1–A5 断言；**`Settings.auth_hash_concurrency`（默认 4，范围 1–4，启动期校验）+ 密码哈希并发信号量**（§8.3，决策 D11：两者必须同时落地，不得只加配置不接线）。⚠️ `IntegrityError → 409` 已在 T4 落地，T5 **不重复实现**，只做抽类与约束名判定的测试加固 | T4 |
| T6 | 限流 | **✅ 已完成并已提交（2026-10-27 实现；**`2c32ef3` 提交** —— `b82d6a1` 是最终集成基线，未再改动 `rate_limit.py`）**：`apps/api/app/services/rate_limit.py`（`RateLimiter` 协议 + `MemoryRateLimiter`：滑动窗口 + 指数退避，**时钟可注入**，`threading.Lock` 而非协程锁）+ `app/api/deps.py` 的 `Depends` 注入（`enforce_global_ip_limit` / `enforce_register_ip_limit` / `guard_login_attempt` / `enforce_csrf_issue_limit`）+ `rate_limit_key()` **唯一** key 构造入口（邮箱先 SHA-256，计数表不留明文）。挂载点：`/api/v1` 整组 300/分钟/IP（`/health` 例外）、注册 5/小时/IP、登录 10/分钟/IP + 账号连续失败 5 次后 1s→2s→4s… 封顶 300s、15 分钟无失败清零（**登录成功亦清零**，§11.4 第 6 行）。新增 **26** 项测试（`tests/test_rate_limit.py` 15 + `tests/test_rate_limit_api.py` 11）。**边界：单实例、单 worker**（D12）—— 进程内计数，多 worker / 多实例**不共享**，不得声称多实例下限流有效。证据：`docs/reports/2026-10-27-phase3-t6-t8a-rate-limit-and-csrf.md` | T4 |
| T7 | 身份接入 | **`resolve_user_context` 的签名必须改**：现为 `(session: Session)`，**拿不到 `Request`，因此读不到 Cookie**——不改签名这条任务无法实现。改为可访问 `Request`（如 `(request: Request, session: Session)`），由它取 `Cookie`；Cookie 名由 `cookie_secure` 派生（§9.1，生产只认 `__Host-wm_session`，**不读**无前缀名）；**先会话、后开发身份**（仅"无 Cookie"时回落）；`UserContext` 增可选 `session_id`，会话分支用 `origin=UserOrigin.authenticated`；**进程级 `auth_mode` 保持两值**（`session` 不是进程级事实，它是单请求的身份来源），请求级来源记入 `UserContext.origin`（T7 起出现 `authenticated`），审计日志输出 `identity_source`；**续期必须调用 `session_renewal.renew_last_seen`**（§15.1）。**P-1 裁决（2026-10-26）：`session_service.renew` 包装函数由 T3 移交 T7** —— T7 必须补上这个委托函数（**不得复制一套独立的条件更新与提交逻辑**），并逐项勾选 §15.1 的 T7 五项验收清单；**并落地两个只读端点** `GET /auth/me`、`GET /auth/sessions` —— 后者需要**新增会话列表能力**：T3 的 `session_service` **没有任何列表/查询多行的函数**（只有 `issue` / `resolve` / `revoke` / `revoke_others` / `purge_expired`），T7 必须新增 `list_active_sessions(user_id)` 或经审查的等价实现，且**只返回本人、只返回未撤销**；字段集见 §14，**其余未定项**（排序 / 分页与上限 / "活跃"的确切判据 / 是否含 `revoked_reason`）见 §14 的**"已裁决"表**（2026-10-26 以 B-1～B-4 补齐）。**2026-10-27 实现，2026-10-28 提交（`b82d6a1`）** —— `resolve_user_context(request, session)` 会话优先、Cookie 名由 `cookie_secure` 派生且只认当前环境一个、`UserContext.session_id`、`renew` 纯委托、`GET /auth/me`、`GET /auth/sessions` 均已落地；`auth_mode` 仍两值；全量 **389 项通过**。**未 `commit`、未 `push`**；验收结论见 §20（**有条件接受，仍有专项测试缺口**） | T3, T4 |
| T8a | CSRF 令牌与来源基础设施 | **✅ 已完成并已提交（2026-10-27 实现；`b82d6a1` 提交）**。产出：`app/core/csrf.py`（HMAC-SHA256，key = 会话 `token_hash`，`b64u(nonce).b64u(ts).b64u(mac)`，TTL 12h，校验顺序＝结构→时效→`compare_digest`，`now` 可注入）；`app/api/deps.py` 的 `require_origin`（T4 那份的**逐字搬迁**，D25）与 `require_csrf`；`GET /auth/csrf`（需会话、`no-store`、60 次/小时/会话）；register/login 响应补 `csrf_token`（D21，其余结构不变）；**`/items` 三个写路由挂 `[require_origin, require_csrf]`**；`main.py` 的 `allow_headers=["*"]` → 显式五项（含 `Content-Type`、`X-CSRF-Token`），`allow_credentials=True` 保留、无任何 `*` 并存，`Vary: Origin` 实测存在。新增 **42** 项测试（`tests/test_csrf_token.py` 25 + `tests/test_csrf_api.py` 17）。**D25 的抽取零行为变化已证**：先只搬迁 `require_origin`、立刻全量 **389 passed 且 T4 测试一行未改**，之后才追加 `csrf_token` 字段。§19.2 的 `/items` 无保护窗口由此关闭。⚠️ 本任务是 T8 拆分出的**前半段**：只做基础设施与只读端点，不含受保护写端点 | T3, T4, T7 |
| T8b | 受保护写端点 | **✅ 已完成并已提交（2026-10-27 实现；`b82d6a1` 提交）**。产出：`POST /auth/logout`（撤当前会话 `reason='logout'` + 清 Cookie，**幂等 204**，`Origin` 强制、`X-CSRF-Token` 仅在有会话时必需）、`DELETE /auth/sessions/{id}`（撤自己的，他人/不存在/已撤销一律 **404**）、`POST /auth/password`（校验当前密码 → 更新 `secret_hash` → `revoke_others(keep_session_id=当前)` 保留当前会话，响应 `{revoked_sessions}`，§13 U11「需明确告知」）。事务全部由 `auth_service` 提交（D23），路由零 `commit`；Cookie 清除走 `app/api/cookies.py::delete_session_cookie` 唯一入口（`Max-Age=0`）。新增 **19** 项测试（`tests/test_auth_write_endpoints.py`）。**语义待复核**：`DELETE` 的撤销原因按本轮任务说明用 `admin`（`SESSION_DELETE_REASON`），而 §6.3 对 `admin` 的定义是"被管理员踢掉"，用户自删设备更贴切的值是 `logout` —— 一行可改，未擅自变更 | T7, T8a |
| T9 | 审计与日志脱敏 | **✅ 已完成并已提交（2026-10-28 实现；`b82d6a1` 提交）**：`app/core/redact.py`（**唯一**规则表：四个头按名整体屏蔽、43 字符 base64url 令牌、邮箱→哈希前 8 位、PHC 串；`RedactionFilter` 挂在 handler 上做**出站**过滤）、`app/core/audit.py`（`app.audit` logger：§12 的六个事件 + 五个成因事件，签名不收凭据）、`core/logging.py` 接线过滤器、`core/middleware.py` 明确"只记方法/路径/状态码/耗时"、`session_service.describe_rejection()`（401 成因，与 `resolve` 互为补集）、`deps.require_origin` / `_verify_csrf_if_session` / `guard_login_attempt` 记录 403/429 成因。新增 **36** 项测试（`tests/test_redact.py` 15 + `tests/test_audit_log.py` 19 + `tests/test_session_service.py` 2），**每条"无泄漏"断言都配阳性对照**。⚠️ 实际依赖是 **{T7, T8a}**：403 成因落在 T8a 引入的依赖里；`user.deleted` **无生产者**（Phase 3 无删号端点），只落位不假装被触发 | T7, T8a |
| T10 | 测试 | 见 §16；含限流、CSRF、矩阵、脱敏四组 | 全部 |

**顺序理由**：T1 先做是因为要先量出哈希的**耗时与并发内存**在目标机器上的实际值（机器的 CPU/内存决定参数），否则参数是拍脑袋的。T7 放后面是为了让认证逻辑先独立可测，再接进现有依赖链 —— 避免一上来就改动现有全部测试都依赖的入口。

**依赖图必须无环（2026-10-26 裁决 D21/D25/D26）**：`T1 → T2 → T3 → T4`；`T5 ← T4`、`T6 ← T4`；`T7 ← {T3, T4}`；`T8a ← {T3, T4, T7}`；`T8b ← {T7, T8a}`；`T9 ← T7`；`T10 ← 全部`。

修订前有三处**隐性倒置**（任务表没画出来，但代码需求上真实存在），本轮逐一消除：

| 原倒置 | 表现 | 消除方式 |
|---|---|---|
| `T4 → T5 → T4` | T4 需要 401 `invalid_credentials` / 409 `email_taken`，而这两个**类**原本写在 T5 | T4 用 `AppError` 内联（D22），T5 只抽类并逐字保留契约 |
| `T4 → T7 → T4` | T4 的 `GET /auth/csrf` 需要"已解析会话"，读 Cookie 归 T7 | `/auth/csrf` 移交 **T8a**（D21/D26） |
| `T4 → T8a → T4` | T4 的响应体要 `csrf_token`，令牌函数原归 T8（拆分前的编号） | `csrf_token` 一并移交 **T8a**：T4 阶段没有任何端点校验令牌，该字段在 T4 无消费者 |

> 由此 T4 **不再依赖 T5 / T7 / T8a 的任何产出**，`T5`、`T6` 也不会反向成为 T4 的前置。若将来有人想"顺手在 T4 加个令牌函数"，先看这张表：那等于把无环改回有环。

### 15.1 T3/T7 的强制验收项：续期采用 A 方案（依赖层条件式 commit）及其失效条件

2026-10-25 裁决：续期的提交放在**解析阶段**，而不是独立短事务。已落地的实现是
`app/services/session_renewal.py::renew_last_seen(session, session_id) -> bool`：

```
rowcount == 1  →  commit()  →  True   →  上层才允许下发 Set-Cookie
rowcount != 1  →  不提交     →  False  →  上层不发 Set-Cookie
```

> **A 方案的失效条件**：解析阶段只允许「续期」这一处写入。
> 若将来新增任何第二个解析期写入（登录失败计数、`last_used_ip`、设备信息回填等），
> 本方案会静默变成「连带提交」，**届时必须改用 B（独立短事务）**。
> 此项须在验收清单中逐项核对，不得只写注释。
>
> **P-1 裁决（2026-10-26）**：`session_service.renew` 包装函数**从 T3 移至 T7**。
> 这是**阶段划分的修订，不是对续期功能的取消或降级** —— 续期本身已在 `renew_last_seen`
> 落地并有 6 个用例，T7 仍须完成接线与全部验收。因此清单拆成两段：
> T3 只对"解析阶段不写库"负责，`renew` 相关的五项一律归 T7，**且未实现的不得勾选**。

**T3 已勾选的（本阶段可验证的部分）**：

- [x] 解析阶段（`resolve`）**除续期外没有任何 INSERT/UPDATE/DELETE** —— T3 的 `resolve` 是**纯读**，一个字节都不写。`tests/test_session_service.py::test_resolve_does_not_write_anything` 用三层断言钉死：`last_seen_at` 不变、ORM 的 `new` / `dirty` 为空、`xmin` 系统列不变（任何 UPDATE 都会改它，比逐字段比对更难糊弄）。
- [x] 冒烟断言：解析结束后 `session.dirty` / `session.new` 为空 —— 同上用例。
- [x] `renew_last_seen` 的 **6** 个用例在 T3 之后**仍全绿**；且它们承载会话的临时表已从手写的 **2 列** 改为 `LIKE public.sessions INCLUDING ALL`（列名/类型/NOT NULL/CHECK/唯一约束全部照抄真实表），"临时表与真实 schema 脱节"在结构上不再可能。真实表那半边另由 `test_renew_last_seen_works_against_the_real_table` 覆盖。

> **2026-10-27 附注（证据强度，防止高估）**：第一条里 `xmin` 那一层的效力此前被说高了 —— 实测确认**同一事务内的所有写入共享同一个 `xmin`**（等于本事务的 xid），而 `db_session` 用例整跑在一个事务里，所以"`xmin` 不变"不能单独证明"没有发生过 UPDATE"（它只排除"别的已提交事务改过这一行"）。该用例真正有区分力的是前两层（`last_seen_at` 值不变、`new` / `dirty` 为空）；"真的没写"这类断言应放在 `test_session_renewal.py` 那种**真实提交**的连接上。这条附注不改变 T3 的结论（`resolve` 仍是纯读），只是把论据的强弱写准。

**T7 必须逐项勾选的（P-1 裁决后新增，五项缺一不可）** —— 2026-10-27 按下列状态登记，**没有代码与证据支持的不得勾选**：

- [x] **复用而非重写**：`session_service.renew` 只做委托 —— 直接调用 `renew_last_seen`，**不得**复制一套条件 UPDATE 或另写提交逻辑。
  → 已核对（2026-10-27）：`session_service.renew()` 的函数体只有 `return renew_last_seen(db, session_id)`；条件 UPDATE 全库只有 `session_renewal._RENEW_STATEMENT` 一份。
- [x] **提交条件**：只有条件更新命中 `rowcount == 1` 才 `commit()`，也**只有**这种情况才允许下发 `Set-Cookie`；`rowcount != 1` 一律不提交、不下发。
  → 已核对（2026-10-27）：`renew_last_seen` 在 `rowcount != 1` 时直接返回 `False`（不 `commit`）；`deps.get_user_context` 只在返回 `True` 后才调 `refresh_session_cookie`。测试：`test_set_cookie_is_emitted_only_when_renewal_hit`、`test_renewal_writes_once_per_window_across_many_requests`。
- [x] **解析阶段白名单（口径于 2026-10-27 精确化，原文为"`resolve_user_context` 全路径绝对零写入"）**：**会话身份解析分支**不执行续期之外的任何会话写入（`resolve` 与续期后的再解析都是纯读）；**开发身份分支**在首次初始化固定开发用户时有一次幂等 `INSERT`（`ensure_development_user` 的 `ON CONFLICT DO NOTHING` + 立即 `commit`）—— 它只发生在**完全没有会话 Cookie**的回落路径上，那一刻事务里只有这一条 INSERT、没有续期、也没有路由写入（依赖阶段先于路由体），因此**不与续期提交混在同一条事务里**，不属于生产会话续期路径的写入。**会话分支若出现第二个写入，仍必须改用 B。**
- [x] **异常不得吞**：`commit()` 失败必须向上抛，调用方**不得**吞掉异常后继续下发 `Set-Cookie`（§7.2 的"真空洞"）。
  → 已核对（2026-10-27）：`renew_last_seen` 不捕获任何异常；`get_user_context` 的 `try/except` 只针对 `AuthenticationRequired`（用于挂清除 Cookie 的头），不包住续期调用。测试：`test_route_failure_keeps_renewal_but_discards_route_writes`。
- [x] **前提被打破就重估方案**（**过程性要求，不是可跑的代码行为**）：上述任一前提若被后续改动打破，必须**重新评估 B 方案并重写对应测试**，不能只补一句注释了事。
  → 截至 2026-10-27 **未触发**：D20 裁决 ① 保住了"解析阶段只有续期一处会话写入"这个前提。若将来把过期收尾、登录失败计数之类放进解析阶段，本条立即生效（§15.1 开头的失效条件段）。

> 第三项的口径修订与 D20 同源：**不是**放宽验收，而是原文把"会话分支"写成了"全路径"。改动前的表述仍可在 §18.7 D20 行的引文里看到，**不得**据"五项已勾选"推断开发身份分支也零写入。

> T3 **新增**一条由 T7 继承的约束：`session_service` 的五个函数都只执行、不提交。注册/登录/改密会往同一个事务里写更多东西（`users`、`auth_identities`、`secret_hash`），
> 服务层一旦自己提交，就把调用方的半成品一起交出去了 —— 那正是本节警告的"连坐"。见 §18.7 **D17**。

**为什么不做 B（备查）**：B 每个请求额外占一条池连接（现状 `pool_size=5 + max_overflow=5 = 10`，单请求变 2 条，并发 6 就撞上限）；且 `conftest` 把 `DATABASE_URL` 置空，B 在测试里会直接 `RuntimeError`；独立连接是真提交，会让测试的事务回滚隔离失效。

> **已知特性（2026-10-28，T10 实测；Round 25 裁决：只写文档、不改代码）—— 续期落败方的锁持有**：
>
> `renew_last_seen` 命中 0 行时按契约「什么都不做」，**既不 `commit()` 也不 `rollback()`**。
> PostgreSQL 中一个**曾排队等待并发更新**的 `UPDATE` 会把该行的 tuple lock 持有到**事务结束**，
> 因此**同一会话的 n 个并发请求会在解析阶段按请求时长串行** —— 第 2 个请求要等第 1 个
> 整个请求结束才拿到锁，第 3 个等第 2 个，以此类推。
>
> **生产路径不会挂死**：`get_db_session` 的 `finally` 是 `session.close()`（→ `ROLLBACK`），
> 锁在请求结束时释放。但这是**真实可观测的行为**，不是理论推演 —— 证据见
> `docs/reports/2026-10-28-phase3-t10-test-matrix.md` §8 F2：落败方若不结束事务，
> 6 个线程里 4 个**永久**阻塞；补上 `ROLLBACK` 后 6 个全部在 0.603s 内完成。
>
> **若将来需要并发化**：评估在落败分支加 `rollback()`。它在 A 方案下是安全的
> （解析阶段此刻没有别的待提交写入），但**会改变 D8 / 本节"`rowcount != 1` → 不提交 →
> 什么都不做"的契约**，并让 `test_session_renewal.py` 的 6 条既有用例语义变化，
> 因此**本轮不做**，等裁决。
>
> 同一原因解释了 T10 并发用例为什么要显式复刻请求生命周期
> （`_renew_in_request` 的 `finally` 里 `session.close()`）—— 不关事务，测的就是
> "测试忘了关事务"，而不是并发语义。

---

## 16. 测试矩阵（对应路线图验收项，v2 重写）

### 16.1 认证与身份

| 路线图验收项 | 测试用例 |
|---|---|
| 未登录不能访问受保护接口 | **分环境**（§13.2）：环境 N / P 无 Cookie → 401；**环境 D 无 Cookie → 200**（有意为之，必须显式断言，避免将来被误改成 401 或反之）；`/health` 始终 200 |
| 篡改 `user_id` / `public_id` 不能跨用户 | 请求体塞 `user_id`/`public_id` → 422（`extra="forbid"`）；A 的会话拿 B 的 `item_id` → 404；A 的会话 `PATCH`/`DELETE` B 的 item → 404 |
| 篡改 Cookie 不能越权 | 随机令牌 / 改一个字符 / 空值 / 长度 42 或 44 / 含 `=` 填充 → 全部 401 且响应体一致 |
| 令牌四种失效 | 空闲过期 / 绝对过期 / 退出撤销 / 改密撤销 → 均 401；**日志中的成因不同、响应中相同** |
| 登录有测试（**T4**） | 正确凭据 → 200 + `Set-Cookie`（`HttpOnly` 断言用 `Set-Cookie` 原文，客户端读不到）+ **响应体 `{ user: {public_id, display_name} }`**（**不含** `csrf_token`，D21）；错误密码 → 401；不存在邮箱 → 与错误密码**除 `request_id` 外逐字段相等**（断言写法与排除项见 §10.5，**不要写"逐字节相同"** —— 那必然红灯） |
| 注册有测试（**T4**） | 201 + `Set-Cookie` + `{ user: {public_id, display_name} }`；`display_name` 未提供 → `null`、空串/全空白 → `null`、超 64 → 422；重复邮箱 → 409 `email_taken` **且 `users` 不新增**（D23 的回滚断言）；响应**不含**邮箱、`secret_hash`、`session_id` 等内部字段。**事务边界的正面证据（2026-10-29 补）**：`apps/api/tests/test_register_transaction.py` 6 项 —— 真提交（独立连接看到三表各一行）、非邮箱完整性错误（`ck_auth_identities_secret_required` → 上抛而非 409）、`issue()` 失败后不残留、`commit()` 失败后恰好回滚一次且上抛原件、回滚自身失败不覆盖原异常、**提交应答丢失只断言"未翻译成业务错误"、不断言库状态**。该文件用独立连接 + `NullPool` 断言"库里真有什么"；`api_client`（依赖覆盖成事务内 Session）**不能**用于这类断言，见该文件 docstring |
| 登录响应带令牌（**T8a**） | 同一请求的响应体在 T8a 之后**多出 `csrf_token`**，`user` 结构不变；该令牌能通过与 `/auth/csrf` 下发的令牌相同的校验 |
| 退出有测试（**T8b**） | 退出后同一 Cookie 再请求 → 401；重复退出 → 204（幂等）；**无会话退出 → 204 且不需要 CSRF** |
| 过期/撤销有测试（**T8b**） | 改密后其他会话 401、当前会话 200；`DELETE /auth/sessions/{id}` 只能撤自己的；撤别人的 → 404 |
| 会话固定 | 登录前手工塞一个 Cookie → 登录后返回的是**不同**令牌；登录流程不读取任何客户端提供的会话标识 |
| 密码不落日志 | `caplog` 全量抓取，断言不含明文密码、不含令牌原文、不含 `csrf_token` 值 |
| 开发快捷方式不在生产生效 | `Settings(app_env="production", dev_user_enabled=True)` → `ValueError`；且该情形下**进程根本没起来**，不存在"请求级兜底" |

> **`GET /auth/me` 与 `GET /auth/sessions`（T7）的验收项**：四个"未定项"已于 2026-10-26 按 **B-1～B-4** 裁决、B-5 补定邮箱口径（见 §14 的"已裁决"表），2026-10-27 已实现并有测试。**已覆盖**：字段集与"不多带字段"、`current` 由服务端计算、按 `(last_seen_at DESC, id DESC)` 排序、同一时间戳时的 `id` tie-breaker、`LIMIT 50` 截断、三条件"活跃"判据（撤销 / 绝对过期 / 空闲过期各一条）、用户隔离、`revoked_reason` 不出现、`Cache-Control: no-store`、无会话 401、开发身份 `email=null`。**未覆盖**：~~并发续期、撤销与续期竞态、以及**端点级**的 50 条上限~~ —— **三项已于 2026-10-28（T10）补齐**：`test_session_concurrency.py` 的 5 项（并发 / 竞态，含触发器精确计数）与 `test_sessions_endpoint_returns_exactly_fifty_when_more_are_active`（60 条真实会话 → 恰好 50）。**仍未覆盖**：**同一时间戳**下的排序在端点级仍不可直接构造（端点级只能靠"60 条同时间戳 + 只断言 50 条与 id 降序"间接覆盖，tie-breaker 的正面证据仍在服务层 `test_list_active_sessions_breaks_ties_by_id_desc`）。见 §16.3 与 `docs/reports/2026-10-28-phase3-t10-test-matrix.md`。

### 16.2 CSRF 与来源

| 场景 | 断言 |
|---|---|
| 写请求缺 `Origin` | 403 `origin_not_allowed`（**T4**：只对 `register`/`login` 生效；**T8a**：按矩阵全量生效，含 `items` 写操作） |
| `Origin` 在白名单外（含同站子域） | 403 `origin_not_allowed` |
| 有会话、写请求缺 `X-CSRF-Token` | 403 `csrf_token_missing` |
| 令牌结构损坏（少一段、非 base64url、长度不符） | 403 `csrf_token_invalid` |
| 令牌签名不符（拿别的会话的令牌） | 403 `csrf_token_invalid` |
| 令牌超过 12h（假时钟） | 403 `csrf_token_expired` |
| 用 A 的令牌 + B 的 Cookie | 403 `csrf_token_invalid` |
| 只带令牌、不带 Cookie | 401（**不是** 403，也不是 200） |
| 令牌放查询参数而非头 | 服务端不读取（写请求仍 403 `csrf_token_missing`） |
| `GET /auth/csrf` 无会话（**T8a**） | 401 |
| `GET /auth/csrf` 有会话（**T8a**） | 200，`Cache-Control: no-store`，`Vary: Origin` 存在；连续两次调用返回**不同**令牌但**都有效**（多标签页前提） |
| 登录/注册不带 CSRF 令牌 | 成功（这是设计，不是漏洞），但缺 `Origin` → 403 |
| `Content-Type: text/plain` 的登录请求 | 415 或 422（明确拒绝非 JSON），不执行认证逻辑 |
| 401 与 403 的先后 | 无会话 + 无令牌 → 401；有会话 + 无令牌 → 403 |

### 16.3 滑动续期（§7.2 的逐条验收）

**三个测试层级，能力不同，不能互相顶替**（2026-10-27 标注）：

| 层级 | 事务形态 | 能观测什么 |
|---|---|---|
| **单元**（纯函数，无数据库） | — | `Max-Age` 的算式本身 |
| **服务层**（`test_session_renewal.py` 的 `join_transaction_mode="control_fully"` 独立连接） | `commit()` 是**真提交**，每个事务 `now()` 不同、`xmin` 不同 | "这一行到底有没有被写" —— **写放大只能在这一层测** |
| **端点级**（`TestClient` + 共享 `db_session`） | 整个用例一个事务，`now()` 恒定、`xmin` 恒定 | "续期判定有没有接到响应上"（`Set-Cookie` 的有无）；**测不出写放大** |

| 场景 | 断言 | 覆盖状态（2026-10-28 更新，含测试名） |
|---|---|---|
| 5 分钟内连发 10 个请求 | `last_seen_at` **只变一次**；`Set-Cookie` **只出现一次** | ⚠️ **部分覆盖**。`Set-Cookie` 只出现一次：端点级 `test_renewal_writes_once_per_window_across_many_requests`（首个越阈请求发、之后 5 个都不发）。**"`last_seen_at` 只变一次"在端点级不可观测**（同一事务，值与 `xmin` 都不变），由服务层承担：`test_skips_within_threshold`、`test_just_inside_the_window_is_not_renewed`；**并发形态**另由 `test_six_concurrent_renewals_write_the_row_exactly_once` 用触发器计数钉住（6 个真实事务 → 恰好写 1 次） |
| 超过 5 分钟再发请求 | `last_seen_at` 前移，且**该响应**带 `Set-Cookie`，`Max-Age=604800` | ✅ **已覆盖**（三层都有）：端点级 `test_stale_session_is_renewed_and_cookie_reissued`（同一令牌 + `Max-Age=604800`）、服务层 `test_renews_and_commits_when_stale` / `test_just_outside_the_window_is_renewed` |
| 条件更新未命中（`rowcount=0`） | **一定没有** `Set-Cookie`（"两个时钟同步"的核心断言） | ✅ **已覆盖**：端点级 `test_fresh_session_does_not_reissue_cookie`；服务层 `test_skips_within_threshold` 与 `test_set_cookie_is_emitted_only_when_renewal_hit`（连发两次，第二次无 `Set-Cookie`） |
| 会话临近绝对过期（第 29.5 天） | `Max-Age ≈ 43200`（半天），而不是 604800 | ✅ **已覆盖**，但**不用假时钟**：单元 `test_max_age_at_twelve_hours_remaining_is_not_the_seven_day_cap`（注入 `now`，精确 43200）+ 端点级 `test_near_absolute_expiry_shrinks_the_reissued_max_age`（把库里的 `absolute_expires_at` 改成 `now() + 12h`，断言 `Max-Age ∈ [43190, 43200]`，允许秒级误差）。端点级那条同时守住**接线**：依赖层必须把库里的绝对期交给 `refresh_session_cookie`，而不是复用签发时的 30 天差值 |
| CSRF 校验失败的写请求 | CSRF 失败时**仍续期**（§7.2 优先：每个通过身份解析的请求都尝试续期），但**不下发 `Set-Cookie`**。原因：续期在身份解析阶段（`get_user_context`），早于 CSRF 校验（`require_csrf` 依赖 `ctx`）；403 的异常响应会丢弃续期头，但库中 `last_seen_at` 已推进。此行为由 `test_a_csrf_rejected_write_still_renews_the_session` 钉住。 | ✅ **已覆盖（2026-10-28，Round 25 / F1 裁决 = A）**：端点级 `test_a_csrf_rejected_write_still_renews_the_session`（阳性：`DELETE /auth/sessions/{id}` 缺令牌 → 403、无 `Set-Cookie`、`last_seen_at` 前进）+ `test_a_csrf_rejected_logout_does_not_renew_the_session`（阴性对照：`POST /auth/logout` 走 `OptionalContextDep`，同样 403 但 `last_seen_at` 不变）。**本行原文"不续期"与实现相反，已按裁决改写**（详见本节末 F1 说明与 `docs/reports/2026-10-28-phase3-t10-test-matrix.md` §8 F1） |
| 401 请求 | 不续期，且带清除 Cookie | ✅ **已覆盖（2026-10-29 补齐直接证据）**。清 Cookie：`test_invalid_cookie_is_cleared_on_401`、`test_401_without_cookie_does_not_send_a_clear_header`（没带 Cookie 的 401 不得附带清除头）。**不续期**此前只有间接证据（`test_renewal_does_not_reissue_for_a_revoked_session` 断言 401 且无 `Max-Age=604800` —— 但它只能证明"没发头"，而头可以丢、库里的写却已经发生，见 F1）；现有三条显式断言：`test_a_401_does_not_advance_last_seen_at` 对 **已撤销 / 绝对过期 / 空闲过期** 三种形态分别读库比对 `last_seen_at` 逐字节不变，并把前两种的时间戳先拨到 30 分钟前（否则"不续期"与"续期了但被 5 分钟节流"同结果，断言会恒真） |
| 并发 6 个请求（线程或 `asyncio.gather`） | `last_seen_at` 最多前移一次；无死锁；无 500 | ✅ **已覆盖（2026-10-28，T10）**：`test_session_concurrency.py` 的 `test_six_concurrent_renewals_write_the_row_exactly_once`（6 个**真实事务** + 人为行锁窗口：结果恰为 `[False]×5+[True]`、触发器计数 `== 1`、每个线程都等过锁）+ `test_concurrent_renewals_do_not_deadlock_or_leak_commits`（去掉锁窗口，真实竞争：无异常、恰 1 个命中、计数 1）。**写入次数用触发器精确计数**（`xmin` 只能证明"写过"、证明不了"写了几次"） |
| 撤销与续期并发 | 撤销后 `rowcount=0`，会话不再续期 | ✅ **已覆盖（2026-10-28，T10）**：`test_revocation_after_a_successful_renewal_still_revokes`（续期先提交 → 撤销仍生效、撤销后不再续命）、`test_revocation_before_renewal_blocks_the_renewal`（撤销先提交 → 陈旧行上命中 0 行、`last_seen_at` 逐微秒不变、计数 0）、`test_concurrent_revocation_and_renewal_never_resurrects_a_session`（5 轮真实交错，顺序无关不变量：撤销必命中、`writes == (1 if 续期赢 else 0)`、尘埃落定后不再前进）。串行版本 `test_revoked_session_is_never_renewed` 仍在 |

> **一句话结论（2026-10-29 更新）**：§7.2 的核心承诺（"`rowcount==1` 才发 Cookie"）与 `Max-Age` 收缩早已钉住；并发、竞态、端点级 50 条上限三格于 2026-10-28 补齐，CSRF 那一格按 F1 裁决改为 ✅（结论与原文相反，改的是文档）。**原"唯一在证据之外"的 401 不续期已于 2026-10-29 补上显式断言**（`test_a_401_does_not_advance_last_seen_at`，三种失效形态各读库比对 `last_seen_at`，并先把时间戳拨到 5 分钟节流窗口之外以避免假绿）；§10.5 的 A4/A5 与 §10.3 的 E1/E2 同轮补齐（A1–A3 早已存在）。**实现看起来正确不等于已验证** —— 验收结论见 §20。

> **F1（2026-10-28，Round 25 裁决 = A：只改文档、不改代码）—— 为什么 CSRF 失败仍会续期**：
> 续期发生在 `deps.get_user_context`，而 `deps.require_csrf(request, ctx: UserContextDep)` 的
> `ctx` 正是 `get_user_context` 的产物 —— **身份解析（含续期）必然先于 CSRF 校验执行**，
> 这是依赖图的顺序，不是漏写了一个判断。403 响应不带 `Set-Cookie`，是因为
> `AppError` 的异常处理器另造了一个 `JSONResponse`，依赖里写进 `Response` 的续期头随
> 那个对象一起被丢弃：**副作用已落库，只是没告诉浏览器**。
>
> 要满足本行**原文**（"`last_seen_at` 不变"）就得把续期挪到 CSRF 之后，那会同时打破
> §7.2（"每个通过身份解析的请求都尝试续期（含 GET）"）与 §15.1 的 A 方案
> （续期是解析阶段唯一的会话写入点，位置不能拆）。因此 Round 25 裁决为 **A：改本行措辞**，
> 实现保持不动。**已承认的后果**：能发出"带 Cookie 但 CSRF 必然失败"的跨站请求的一方可
> 借此把空闲计时器一直推后；绝对上限 30 天不受影响，且 `SameSite=Lax` 下这类请求本就
> 不携带 Cookie（同站子域除外），因此按"低风险、可接受"记录，不引入额外机制。

### 16.4 限流（§11.4）

见 §11.4 的表格，用例一一对应；全部用**假时钟**，测试里不出现 `sleep`。

### 16.5 其他

| 项 | 断言 |
|---|---|
| 422 不回显输入 | `{"password":"short"}` → 响应全文不含 `short` |
| CORS | 预检请求（`OPTIONS`）对白名单外来源不返回 `Access-Control-Allow-Origin`；带凭据时不返回 `*` |
| 迁移往返 | ✅ **T2 已验证**（2026-10-26）：`alembic upgrade head` → `downgrade -1` → `upgrade head` 均成功，且 `users` / `items` 的结构指纹在往返前后逐字节相同（列、类型、可空、默认、约束、索引） |
| 现有测试 | 全部保持通过。**基线沿革（每次均为实测，不是估算）**：T2 完成 **214**（T1 的 180 + T2 新增 34：模型契约 14、数据库行为 20；同时 `test_model_registry` 由 5 扩到 19）→ T3 阶段 **272**（= 214 + 58）→ T4/T5 轮 **321 → 354** → T7 验收轮 **389** → T8b 轮 **476** → T9 轮 **512** → T10 轮 **520**（+8：并发续期 2、撤销 × 续期 3、端点级 50 条上限 1、CSRF 失败 × 续期 2）→ **2026-10-29 注册事务 526**（+6：真提交 / 非邮箱完整性错误 / `issue()` 失败 / `commit()` 失败 / 回滚失败 / 应答丢失）→ **2026-10-29 证据补齐 535**（+9：E1 两条、E2 两条、A4、A5、401 不续期 ×3）。见 `docs/reports/2026-10-28-phase3-t10-test-matrix.md` §0 与 §13、`docs/reports/2026-10-29-phase3-t4-register-transaction-fix.md` |

**测试隔离**：沿用 Phase 2 的外层事务 + `Session(bind=connection)` 方案（`join_transaction_mode=conditional_savepoint`），保证测试零残留。**新表不需要任何清理机制**：隔离靠"外层事务最终 rollback"，`auth_identities` / `sessions` 与 `users` / `items` 走的是同一条路径，仓库里**没有**也不该有 `TRUNCATE`（此前本节写成"新增表加入 TRUNCATE 顺序"与实现不符，2026-10-26 T2 更正）；`conftest.REQUIRED_TABLES` 只负责"迁移没跑就 skip"，不负责清数据。**唯一约束相关的测试必须真的走到 `IntegrityError`**（不能只测应用层分支），否则唯一性那条结论没被验证。注意这只证明"约束有效"，**不证明并发安全**（D16）。

**测试环境变量**：`APP_ENV=test` 且 `DEV_USER_ENABLED` **默认 false**；需要开发身份的用例用显式 fixture 打开。这一点是 v2 修正的重点 —— 若测试默认开着开发身份，几乎所有"未登录 → 401"的断言都会因为走错分支而变成假通过。

---

## 17. 兼容性 / 明确不改动的部分

| 对象 | 是否改动 | 说明 |
|---|---|---|
| `UserContext` | **仅加一个可选字段** `session_id: int \| None = None` | 现有构造调用（含测试）不受影响 |
| `ItemRepository` | ❌ 不改 | 隔离逻辑已正确，认证只是让 `UserContext` 来源变了 |
| `items` 路由与 schemas | ❌ 不改 | 自动受保护 |
| `app/services/identity.py::resolve_user_context` | ✅ **签名会变**（不是"只换实现"） | 现签名 `(session: Session)` 读不到 Cookie，T7 必须改为可访问 `Request`；`app/api/deps.py::get_user_context` 需同步传参。**本行修正了此前"只替换实现"的说法**——签名不变就取不到 Cookie，任务不可实现 |
| `errors.py` 异常处理器 | ✅ **需要改**（2026-10-25 已完成） | 原判断"❌ 不改"是**错的**：`AuthenticationRequired` 是 401 的唯一出口，而会话 Cookie 是 `HttpOnly`、前端 JS 删不掉，只能由服务端在 401 上下发 `Set-Cookie: ...; Max-Age=0`。已给 `AppError` 增加可选 `headers`（默认 `None`，现有调用零改动），`_app_error_handler` 透传给 `JSONResponse`；回归测试 `apps/api/tests/test_error_headers.py`（3 例，改动前必红）。响应信封形状不变 |
| `config.py` 开发身份门禁 | ❌ 不改 | 保留，补测试。**`auth_mode` 仍两值**（`development_identity` / `unauthenticated`），**不得**为展示 `session` 而改造它 —— `session` 是单请求事实，属于请求级的 `UserContext.origin`，不是进程配置（§13、§15.1） |
| 配置项（**当前实现**） | ✅ 已新增 **2** 项 | ① `cookie_secure: bool = False`，由它派生 Cookie 名；`production + False` → `Settings` 构造期 `ValueError`（D24）。`COOKIE_NAME_PREFIX` **已废弃**，不要再加。其余 Cookie 属性是固定值、不做配置。② `auth_hash_concurrency: int = 4`（**T5 已落地**，2026-10-27 核对）：合法范围 **1–4**（`AUTH_HASH_CONCURRENCY_MIN/MAX`），由 `@field_validator` 在**构造期**校验，越界时 `Settings(...)` 抛 pydantic `ValidationError`（`ValueError` 的子类）；此外 `security._hash_gate_semaphore()` 还有第二道守卫：容量 `< 1` 时抛 `ConfigurationError`（防 `model_construct` 之类绕过校验、得到一个永久阻塞的闸门）。该闸门是**进程内**限制，N 个 worker 即 N × 上限（§8.3）。**无新增必填密钥**（CSRF 复用会话令牌哈希作 key），现有 `.env` 无需修改即可启动 |
| 配置项（**规划，尚未实现**） | ❌ 本轮不改 | **只剩** `SESSION_IDLE_TIMEOUT` / `SESSION_ABSOLUTE_TIMEOUT` 两个字段**当前不存在**：超时值现为 `session_service` 的模块常量 `7` / `30`（本轮明确：不改代码、不制造"常量 + 配置"双源，D28）。⚠️ 本行此前还列了 `auth_hash_concurrency` 为"不存在"，与代码不符（它按 D11 已在 T5 与信号量一起落地），2026-10-27 更正 |
| `app/services/auth_service.py`、`app/api/v1/schemas/auth.py`、`app/api/v1/routes/auth.py` | ✅ 新增（T4） | 三者**目前都不存在**。`auth_service` 是**唯一**拥有注册事务的层（D23）。`session_service` 保持不提交（D17）。**2026-10-27 更正：三者均已存在**（T4 落地，T5 抽类后仍在此三处），另有 `app/api/cookies.py`；**2026-10-29 更正：四个文件已于 2026-10-28 随 `35a5100` 提交**，此后只有 `auth_service.register()` 的事务边界修复仍在工作区（未提交） |
| `sessions` / `auth_identities` | ✅ 新增（2026-10-26 已迁移） | 一次迁移，revision `af37d9912ee1` |
| 迁移 | ✅ 新增 1 个 revision | `upgrade` → `downgrade` → `upgrade` 往返已通过，`alembic check` exit 0 |

---

## 18. 决策记录（**已于 2026-10-25 / 2026-10-26 两轮确认，不再阻塞**）

### 18.1 你已明确拍板的（D1–D3）

| # | 决策 | 结论 | 对实现的影响 |
|---|---|---|---|
| **D1** | 用户模型 | **多用户**，**开放注册**（无邀请码、无首用户锁定） | 注册接口对公网开放；`users` 表不再假设"只有一行"；不需要 bootstrap 首个账号的特殊逻辑 |
| **D2** | 会话时长 | **空闲 7 天 / 绝对 30 天** | `idle_expires_at = last_seen_at + 7d`；`absolute_expires_at = issued_at + 30d`；Cookie `Max-Age` 取 7 天，靠滑动续期延长 |
| **D3** | 注册时邮箱已存在 | **`409 email_taken`，明确告知**（+ 限流补偿） | 见 §10 末尾的取舍表；`email_verified` 保持 `false` 且不阻塞登录 |

### 18.2 未单独回复的项（按建议默认落地，如需改现在说）

| # | 问题 | 默认取值 | 改起来的成本 |
|---|---|---|---|
| D4 | 密码策略 | **≥8 字符**（2026-11-02 用户修订），不强制大小写/符号组合；拒绝常见弱口令与"与邮箱相同" | 低（一个校验函数） |
| D5 | 注册后是否自动登录 | **自动登录**（直接下发会话 Cookie） | 低 |
| D6 | 设备管理页面 | 本阶段**只做后端接口**（`GET/DELETE /auth/sessions`），UI 留到 Phase 5 | 低 |
| D7 | 生产域名与 HTTPS | **暂不部署生产**。**`cookie_secure` 一个布尔项即可**：开发（`http://localhost`）→ `False` + `wm_session`；上线 → `True` + `__Host-wm_session`（名字**派生**，不单独配前缀）。⚠️ 2026-10-26 修订（D24）：原文的 `COOKIE_SECURE` / `COOKIE_NAME_PREFIX` 两个配置位会导致"名字与 `Secure` 不一致"（例如 `__Host-` + 非 Secure 被浏览器直接拒收），已改为单字段派生 + 生产守卫 | 低（T4 落地字段与守卫，见 §9.1） |

> D7 的隐含结论：Phase 3 交付物只在 `localhost` 验证，**不能**把它当成"已在公网安全运行"。真正上线前必须补：固定域名、TLS 证书、`COOKIE_SECURE=true`、CORS 白名单换真实域名、限流从进程内换 Redis（多实例）。这些已写进 §19 与本表，不会被遗忘。

### 18.3 开放注册带来的三条额外要求（D1 的直接后果）

1. **注册必须比登录更严地限流**（5 次/小时/IP）：登录爆破只害一个账号，批量注册会灌爆 `users` 表。
2. **邮箱规范化必须是唯一入口**：`normalize_email()` = `strip().lower()`，注册、登录、改密三处都走它，否则 `A@x.com` 与 `a@x.com` 会绕过唯一约束变成两个账号。
3. **唯一冲突要映射成业务错误而不是 500**：`uq_auth_identities_provider_subject` 触发的 `IntegrityError` 必须在服务层捕获并转 `409 email_taken`；**不能**先 `SELECT` 再 `INSERT`（并发下会双写成功，靠数据库约束兜底才是对的）。

### 18.4 2026-10-25 第二轮裁决（D8、D9）

| # | 决策 | 结论 | 对实现的影响 |
|---|---|---|---|
| **D8** | 滑动续期的事务边界 | **A：依赖层条件式 commit**（`rowcount==1` 才 `commit()`），**不采用**独立短事务（B） | 已落地 `app/services/session_renewal.py::renew_last_seen` + **6** 个用例。**P-1 裁决（2026-10-26）：包装函数 `session_service.renew` 由 T3 移至 T7** —— T3 不含它；**T7 必须复用 `renew_last_seen`，不得复制一套独立的条件更新与提交逻辑**。失效条件与验收清单见 **§15.1** |
| **D9** | `auth_mode` 是否三值 | **不拆成三值**：进程级 `auth_mode` 保持两值，请求级来源用 `UserContext.origin`（已有 `authenticated`），审计日志输出 `identity_source` | `config.py` / `health.py` **都不用改**；只影响 T7 构造 `UserContext` 与 T9 的日志字段（§13、§17） |

### 18.5 2026-10-26 第三轮裁决（D10、D11、D12）

T1 实现 `validate_email_shape()` 时暴露出 §6.4 未写明的 8 处边界，`AUTH_HASH_CONCURRENCY` 的落地时点需要明确，Phase 3 的部署验收前提也需要定稿。**全部已裁决，逐条规则写在 §6.4.1、§8.3 与 §11.1，此处只做决策索引**（避免同一条规则在两处各写一份、将来改一处忘另一处）。

| # | 决策 | 结论 | 规则原文位置 / 对实现的影响 |
|---|---|---|---|
| **D10** | 邮箱边界规则（G0–G7） | **全部按现有实现口径冻结**：G0 校验只接受规范化入参；G1 本地部分保留 RFC 5322 atext 风格；G2 拒绝标签首尾 `-`；G3 拒绝空标签；G4 单标签 ≤63；G5 不设最短下限；G6 **暂不加** TLD 长度/字母规则（有意选择）；G7 schema 与纯函数**两处都查** 254 | 规则原文见 **§6.4.1**。T5/T6 必须写成"先 `normalize_email` 再 `validate_email_shape`"，且写库/匹配一律用规范化后的值；G6 的宽松口子属知情接受，将来收紧不影响表结构 |
| **D11** | `AUTH_HASH_CONCURRENCY` 的落地时点 | **本轮不加配置字段、不加信号量**；默认值 **4** 与真实信号量一起放到 **T5** 落地；实现时必须是 `Settings` 字段（默认 4、范围 1–4、启动期校验）；**不得上调 4**，除非重新实测内存并获得显式授权 | 见 **§8.3** 与 §15 的 T1/T5 两行。T1 只承担"实测并定值"，不承担"接线" |
| **D12** | Phase 3 的部署验收前提 | **按单实例、单 worker 验收**（`uvicorn --workers 1`）。进程内限流与进程内并发上限的保证范围只到该前提为止 | 见 **§11.1**。T6 的限流测试以单 worker 跑通为准，不得声称"多实例下限流有效"；`AUTH_HASH_CONCURRENCY` 的取值不受此项影响（那是内存约束，§8.3）。若将来要上多 worker，T6 必须改为外部存储限流 |

### 18.6 2026-10-26 第四轮裁决（D13–D16，T2 的四项口径）

T2 落地两张表时出现了四处设计文档没写、但必须当场定的口径。逐条仲裁后写入下表，规则原文见 §6.2 / §6.3 / §15 的 T2 行。

| # | 决策 | 结论 | 影响 / 原文位置 |
|---|---|---|---|
| **D13** | `sessions` 是否继承 `TimestampMixin` | **不继承**。表里只有 `issued_at` / `last_seen_at` / `absolute_expires_at` / `revoked_at` 四个时间点，**没有** `created_at` / `updated_at` | 关键理由不是省列：`updated_at` 的 `onupdate` 只在 ORM UPDATE 生效，而续期走原生条件 UPDATE，该列会长期停在签发时刻、误导排障。见 §6.3 第 1 条 |
| **D14** | `revoked_at` 与 `revoked_reason` 的一致性 | **加 CHECK** `ck_sessions_revocation_fields_consistent`：`(revoked_at IS NULL) = (revoked_reason IS NULL)` | 见 §6.3 第 2 条。只写其一时，`revoked_at IS NULL` 仍成立 → 会话"看起来还活着"却已有撤销原因 |
| **D15** | 是否限制"每个用户只能有一条 password 身份" | **不加** `UNIQUE (user_id, provider)` 或任何等效约束 | §6.1 的结构意图是一个用户挂多条身份；加了会堵死"换邮箱 / 绑第二个密码"。见 §6.2 末段、§6.3 第 3 条 |
| **D16** | 并发唯一性的测试强度 | **T2 不要求真实双连接并发测试**。T2 只证明"约束存在且真的会拒绝重复"（单连接 + `SAVEPOINT` 触发真实 `IntegrityError`） | ⚠️ **不得**把单连接测试描述为"已证明并发安全"。真并发需要独立测试库（当前隔离策略是外层事务 + 统一 rollback，开两个连接就会往开发库写数据），留给 T10 或专门的并发方案 |

---

### 18.7 2026-10-26 第五轮裁决（D17–D20，T3 的四项口径）

T3 落地会话服务时遇到四处文档没写死、或文档自相矛盾的地方。前三项已当场定下，
**第四项是真正的冲突，已于 2026-10-26 裁决为方案①「保持纯读」**（下表 D20）。

| # | 决策 | 结论 | 影响 / 原文位置 |
|---|---|---|---|
| **D17** | 会话服务是否拥有事务边界 | **不拥有**：`issue` / `resolve` / `revoke` / `revoke_others` / `purge_expired` **五个函数都不 `commit()`** | 与 `ItemRepository`（写方法内部 commit）**刻意相反**：会话写入永远与别的东西同属一个工作单元（注册要同时建 `users` + `auth_identities` + `sessions`；改密要同时写 `secret_hash` 并撤销其它会话）。服务层自己提交会把调用方尚未写完的半成品一起交出去 —— 正是 §15.1 那个"连坐"。反过来"忘了 commit"不会静默：解析侧查不到刚签发的会话，登录测试立刻红。**2026-10-26 扩展（D23）**：提交权按层划分 —— **用例级服务**（`auth_service`）拥有并提交注册事务；**构件级服务**（`session_service`）不提交；**路由不提交**；`session_renewal` 按 D8 是唯一例外。完整表述见 §6.4 的"事务所有权与提交/回滚点"表（该表为唯一权威） |
| **D18** | `user_agent` 的截断语义（§6.3 只写了"截断存储"） | **按字符截断到 255**、去首尾空白、空串归一为 `NULL`、**超长不拒绝** | 列是 `VARCHAR(255)`，PostgreSQL 按字符计长：按字节截会让中文 UA 在 85 个字符左右就被砍掉，白扔一半空间。截断而非拒绝，是因为 UA 完全由客户端控制 —— 为它返回 400 等于让任何人用一个超长 UA 把别人挡在门外 |
| **D19** | `purge_expired` 的保留期 **N**（§7.4 只写了"超绝对期 N 天后"） | **N 仍未定 → 不设默认值**，实现为必填参数 `retention_days` | 给默认值就等于在一行常量里替产品定策略，而且以后没人会回来核对它。删除判据只有一条 `absolute_expires_at <= now() - N 天`：绝对到期是不可挽回的硬上限，越过它的行**不可能**再通过 §7.1 的四判据，因此这条 DELETE 删不掉活会话。空闲过期与"已撤销但未到绝对期"都**不**构成删除理由 |
| **D20** | §7.2「读到存在但已过期的行时，best-effort 写 `revoked_at` + `revoked_reason`」与 §15.1 A 方案的冲突 | ✅ **已裁决（2026-10-26）= 方案①「保持纯读」** | 三条结论：① **`resolve` 与会话身份解析分支零写入**（解析失败只返回 `None`）；② **续期是会话解析过程中唯一允许的会话写入点**（`renew_last_seen`）；③ **过期会话的审计缺口用查询发现**，不靠写字段 —— `absolute_expires_at < now() AND revoked_at IS NULL` = 绝对过期；`last_seen_at < now() - 7d AND absolute_expires_at > now() AND revoked_at IS NULL` = 空闲过期（语义等价、零写入）。**方案①+（把过期记账移进清理任务：先标记 `revoked_at`、再由 `purge_expired` 删除）未批准**：它需要调度器/定时编排，§7.4 明确"引入调度器不在本阶段范围"，且"标记点"与"删除点"会把 D19 的单个 `N` 拆成两个时间 —— 已作为待办记在 §19。**方案②（允许 `resolve` 写入）被否决**：它在最容易发生的一格里会静默失效 —— 活跃用户撞 30 天上限时 `last_seen_at` 是新的，`renew_last_seen` 的 `rowcount` 为 0（不 `commit`），`resolve` 写下的 `revoked_at` 会随 Session 关闭被回滚，于是"审计已完整"只是错觉；同时它把手持过期 Cookie 的重放变成写放大器。**开发身份首次初始化用户的那一次幂等 `INSERT` 不在此列**（那是无 Cookie 回落路径的初始化行为，不与会话续期同事务，见 §15.1 第三项）。**连带未决**：§13.3 的日志成因区分（`auth.session.idle_expired` / `absolute_expired`）在纯读实现下无法靠写入产生，需 T9 决定"加一次额外查询"还是"放弃区分" |

---

### 18.8 2026-10-26 第六轮裁决（D21–D27，T4 开工前的阶段边界）

T4 开工前审查暴露出三处**阶段倒置**（`T4↔T5`、`T4↔T7`、`T4↔T8`）和四处**文档与代码不符**。下列七项已裁决，逐条落在正文，本节只做索引（避免同一规则两处各写一份）。

| # | 决策 | 结论 | 原文位置 |
|---|---|---|---|
| **D21** | `csrf_token` 的时点 | **T4 的注册/登录响应只有 `{ user }`，不含 `csrf_token`**；令牌生成/校验、`GET /auth/csrf`、响应体补字段一律归 **T8a**。理由：T4 阶段没有任何端点会校验令牌（`items` 写操作到 T8a 才挂载），字段没有消费者；提前造一套令牌实现 = §9.5 批评的"安全表演"。T8a 补字段时**不得改变 `user` 结构** | §5 流程图脚注、§9.4 第 4 行、§9.9、§14 行与阶段表、§15 T4/T8a、§16.1 |
| **D22** | 错误码的承载方式 | **T4 不新增错误类**，用 `AppError(message, code=..., status_code=...)` 内联 `invalid_credentials`(401) / `email_taken`(409)。**T5 抽类时必须逐字保留 `code`/状态码/`message`**。**禁止**用 `AuthenticationRequired` 表达登录失败（那是会话失效语义，还要附带清 Cookie 的头）。**422 不再需要专用处理器**：全局处理器已只输出 `loc`/`msg`/`type`，T4 只加"不回显输入"断言 | §10 实现要点、§10.2、§15 T4/T5 |
| **D23** | 事务所有权 | **用例级服务可提交、构件级服务不提交、路由不提交**：`auth_service.register()` 拥有 `users`+`auth_identities`+`sessions` 的单一事务（成功才 `commit`，失败先 `rollback`）；`session_service` 保持 D17；`session_renewal` 按 D8 是唯一例外。**唯一权威表述在 §6.4 的表**，其他章节只引用不复述。**2026-10-29 补**：异常边界已覆盖 `issue()` 与 `commit()` 本身（此前只包两次 `flush`）；`commit()` 自身失败时**提交结果未知**，回滚不构成"未落库"的证明 —— 该边界写在 §6.4 的四个失败点表里，本节不另立一套 | §6.4 事务表、§15 T4/T7/T8b、§18.7 D17 |
| **D24** | Cookie 配置 | 只加 **`cookie_secure: bool = False`**，Cookie 名由它派生（`__Host-wm_session` / `wm_session`）；**`COOKIE_NAME_PREFIX` 废弃**（两个字段会让"名字与 `Secure`"不一致，而该失败现象极难定位）。`production + cookie_secure=False` → **`Settings` 构造期 `ValueError`**，不允许只警告。`HttpOnly`/`Path=/`/`SameSite=Lax`/无 `Domain`/无 `Expires` 是固定值，只写在一个工具函数里 | §9.1 属性来源与派生规则、§17 配置项、§18 D7 |
| **D25** | T4 的最小 `Origin` | T4 对 `register`/`login` **先实现最小 `Origin` 校验**（缺失或不在 `settings.cors_origin_list` → 403 `origin_not_allowed`，白名单与 CORS 配置同源）；**T8a 只抽取不改行为**。**不允许"T4 先放宽、T8a 再收紧"**——那就是真空窗 | §9.6 阶段挂载表、§15 T4/T8a、§16.2 |
| **D26** | 端点阶段归属 | `register`/`login` → **T4**；`/auth/me`、`GET /auth/sessions` → **T7**；`/auth/csrf` → **T8a**；`logout`、`DELETE /auth/sessions/{id}`、`POST /auth/password` → **T8b**。`GET` 与 `DELETE` 的 `/auth/sessions` **分属两个阶段**，不得合并 | §14 阶段表、§9.6、§15 |
| **D27** | 注册请求的 `display_name` | **允许提供、可选**：`max_length=64`（与 `users.display_name VARCHAR(64)` 一致）、**空串归一为 `NULL`**（不是空字符串）、**未提供即 `NULL`**；`str_strip_whitespace` 后判空。响应里的 `user` 只有 `public_id` + `display_name`，**不含邮箱**。**不得**顺带改变其他用户资料字段的语义（本阶段没有别的资料字段） | §14 register 行、§15 T4、§16.1 |

**本轮同时更正的三处文档与代码不符**（不是新规则，是纠错）：① §10.2 的"认证路由专用 422 处理器"——全局已满足；② §17 的"已新增 3 个配置项"——三个字段都不存在；③ §6.4.1 G7 的"仓库里还没有 `app/schemas/`"——实际是 `app/api/v1/schemas/`，缺的是认证 schema。

**本轮不改动的**：§15.1（D20 与 T7 的五项清单原文保留）、T3 的任何代码与测试、`config.py`、迁移。**本节的裁决不构成 T4 的开工授权**，准入仍按 §20 的独立判定。

---

### 18.9 2026-10-26 第七轮：`D-A`～`D-H` 的落盘对照与本轮补齐

`D-A`～`D-H` 是 T4 开工前下发的八条裁决；§18.8 的 **D21–D27** 是它们按"一条规则只写一处"编号后的正式条目。**两批是同一组决策的两种记法**（不是两组独立裁决）—— 但当时没有保留 `D-A` 字面标记，导致按 `D-A` 检索时零命中、看起来像"从未执行"。本节建立显式对照，并补掉三处真实缺口。

| 原裁决 | 正式条目 | 主题 | 核对结果 |
|---|---|---|---|
| **D-A** | **D21** | `csrf_token` 的时点：T4 响应只有 `{ user }`，字段与校验归 T8a | ✅ 已完整（§5 / §9.4 / §9.9 / §14 / §15 / §16.1 六处一致，无旧条款残留） |
| **D-B** | **D23** | 事务所有权：路由不提交、用例级服务唯一提交、构件级不提交 | ✅ 已完整（§6.4 表为唯一权威，§15 T4/T7/T8b 均引用不复述） |
| **D-C** | **D27** | 注册 `display_name`：≤64、空串归一 `NULL`、未提供即 `NULL` | ✅ 已完整（请求 Schema / 响应 Schema / 流程 / 验收四处对齐） |
| **D-D** | **D26** + §15 `T8a` / `T8b` 两行 | T8 拆为 T8a（令牌与来源基础设施）/ T8b（受保护写端点） | ✅ 已完整（§9.6 矩阵、§14 阶段表、§16.1/§16.2 均已按拆分标注） |
| **D-E** | **D26** + §15 `T7` 行 + §14 未定项表 | `GET /auth/sessions` 归 T7；明确 T3 无列表函数 | ✅ 已完整（该轮把未定四项标为"待人工决定"、未编造字段；**2026-10-26 已按 B-1～B-4 裁决、2026-10-27 已实现，见 §14 的"已裁决"表**） |
| **D-F** | **D24** | `cookie_secure` 单字段派生 + 生产构造期守卫 | ⚠️ **本轮补 §9.1 残留旧名**（详见下表第 1 条） |
| **D-G** | **D28**（本节补编号） | `SESSION_*` 属规划、当前未实现 | ⚠️ **本轮补编号**：此前只有 §17 一行，没有决策条目 |
| **D-H** | **D25** | T4 最小 `Origin`；T8a 只抽取不改行为、行为逐字一致 | ⚠️ **本轮补 §19.2**（`/items` 窗口此前无人记录） |

**D28（补编号，内容不变）**：`SESSION_IDLE_TIMEOUT` / `SESSION_ABSOLUTE_TIMEOUT` 是**规划中的配置，当前不存在**；T3 使用 `session_service` 的模块常量 **7 天 / 30 天**。本轮**不引入**"常量 + 配置"双源，也不把规划写成已实现能力。规则原文见 §17 的"规划，尚未实现"行。

**本轮补齐的三处缺口**（均为 `D-A`～`D-H` 已裁决、但正文没落到位的点）：

| # | 位置 | 原状 | 修正 |
|---|---|---|---|
| 1 | §9.1 Cookie 属性表 | 名称行写 `COOKIE_SECURE=true` —— 这是 v1 的**旧配置名**，与实际字段 `cookie_secure` 不符；读者会以为要新增一个叫 `COOKIE_SECURE` 的配置位 | 改为 `cookie_secure=false` / `cookie_secure=true`；环境变量名 `COOKIE_SECURE` 只在派生规则段说明一次（配置项名与环境变量名不再混用） |
| 2 | §19 | 只有"本轮不做"清单，**没有**记录 T7→T8a 之间 `/items` 写操作没有 CSRF 保护 | 新增 **§19.2**：写明窗口的起止阶段、成因（拆分顺序的必然产物）、三项接受前提与关闭条件 |
| 3 | §6.4 | 只写"识别依据是约束名"，**没写**约束名从哪个字段读 | 增补 `exc.orig.diag.constraint_name` 的读取顺序（先 `sqlstate` 后 `constraint_name`）、禁止按消息文本匹配、空值不得降级为 409、两条分支的测试要求 |

> 第 3 条不是"补一句实现细节"：`diag.constraint_name` 为空或按旧方式（匹配 `23505` / 消息文本）判定时，**其他唯一约束的冲突会被误报成 `email_taken`** —— `users.public_id` 恰好也有 UNIQUE。这正是 D-B/D-C 里"按约束名判"那条口径唯一能被静默破坏的方式。

**本轮不改动的**：§18.1–§18.8 的任何结论、§15.1（D20 与 T7 五项清单原文保留）、T3/T4 的任何代码与测试、`config.py`、迁移、`.env`。**本节同样不构成 T4 的开工或提交授权。**

---

### 18.10 2026-10-27 第八轮：T7 验收后的口径补充（D29–D30）

T7 实现完成、验收审计与测试补齐之后，有两处口径需要落定、一处债务需要登记。本节**不改任何代码**，只记录结论与待决项。

| # | 主题 | 结论 |
|---|---|---|
| **D29** | `list_active_sessions(limit < 1)` 的异常类型 | **抛内建 `ValueError`**（2026-10-27 确认，保持现状）。理由：这是**内部函数的参数校验**，不是配置加载错误；`limit` 只由内部调用方传入（默认 `ACTIVE_SESSION_LIMIT = 50`，路由不暴露该参数），把它当"服务端配置错误"渲染成 500 `configuration_error` 并不比 `ValueError` 更准确。**与 `security._hash_gate_semaphore()` 的 `ConfigurationError` 并存、不统一** —— 那一处防的是"配置被绕过"，属配置层。⚠️ 本行为在此前**没有任何文档规定**，D29 是第一个明确口径，不是"文档早已规定"；测试 `test_list_active_sessions_rejects_a_non_positive_limit`（`limit=0` / `-1` / `-50`）断言的就是它。**不得**为"类型统一"去改业务代码 |
| **D30** | `app/services/identity.py` 依赖 `app/api/cookies.py` | **记录为分层债务，待人工决策，本轮不重构、不改导入路径、不建新模块**。事实：`services`（内层）导入 `api`（HTTP 层）的 `session_cookie_name`，是一次**反向依赖**。**核查结论（2026-10-27）**：① **无循环导入** —— `import app.services.identity` / `app.api.deps` / `app.api.cookies` 三种首导入顺序均成功；② 目前**只有一份** Cookie 名派生逻辑（`api/cookies.py::session_cookie_name`），无第二份副本；③ **未发现**由该依赖造成的功能或安全问题。**可选方向（未批准）**：把 `DEV_SESSION_COOKIE_NAME` / `SECURE_SESSION_COOKIE_NAME` 与 `session_cookie_name()` 下沉到 `app/core/`（core 不依赖 services/api），`api/cookies.py` 保留同名兼容导出；影响面 = 1 个新模块 + 2 处导入 + 既有测试的导入路径，需单独立项 |

> **D30 的取舍点**：眼下"重复一份常量"比"反向依赖"更危险 —— 两个 Cookie 名都好使会让 `__Host-` 加固当场归零（§9.1）。当初选反向依赖不是因为它"正确"，而是因为它是当时更小的恶。**这一条不构成重构授权。**

---

## 19. 本轮明确不做

- 找回密码 / 重置密码 / 邮箱验证（缺邮件通道）—— 注意这是**硬限制**，见 §6.5
- OAuth / OIDC / Passkey（已在 §4 说明为后续增强）
- 双因素认证（TOTP / WebAuthn）
- 多实例共享限流（换 Redis）
- 非浏览器 API 客户端认证面（`Authorization: Bearer`）—— 见 §9.6
- 账号删除接口（只定语义，见 §12.2）
- 用户资料（身高、体型、风格偏好）
- 任何前端登录页 —— 本阶段只做后端，Phase 5 接 UI
- 图片上传与隐私外发策略（Phase 4）
- 审计日志的持久化与查询界面（先写结构化日志）
- 生产部署、域名与 TLS 配置（D7：本阶段只在 `localhost` 验证，`Secure` / `__Host-` 前缀留配置位、不启用）
- 会话表的历史清理定时任务（只留 `purge_expired` 接口）
- **过期会话的两阶段记账（先标记 `revoked_at`、再由 `purge_expired` 删除）—— 即 D20 的"①+"备选**：**仍未批准**，需要调度器等定时编排机制（§7.4 明确"引入调度器不在本阶段范围"），**不属于当前 T7 的实现范围** —— T7 按方案① 保持纯读（§18.7 D20）。**不得**据本行开工

### 19.1 计划中的 runbook（**本轮不创建文件**）

拟新增 `docs/runbooks/auth-cookie-policy.md`，内容规划：

| 章节 | 内容 |
|---|---|
| 1. Cookie 清单 | 只有一个 `wm_session` / `__Host-wm_session`；各属性取值与理由；为什么没有 CSRF Cookie |
| 2. 双时钟 | `last_seen_at` 与 `Max-Age` 的同步规则（§7.2 的运维视角版本）、排障时的三个检查点 |
| 3. 环境差异 | `localhost` 双端口 vs 生产双子域；`Secure` / `__Host-` 切换步骤；CORS 白名单怎么填 |
| 4. CSRF 客户端接入 | 取令牌时机、内存存储、403 后只重试一次、多标签页行为 |
| 5. 故障对照表 | 401/403 各 `code` 的含义、前端该做什么、服务端日志该看哪条 |
| 6. 上线检查清单 | TLS、`COOKIE_SECURE=true`、`Origin` 白名单用真实域名、`Vary: Origin`、`no-store`、限流形态（单实例假设是否仍成立） |
| 7. 禁止事项 | 不要给 Cookie 设 `Domain`；不要把令牌放 URL；不要用 `X-Requested-With` 当防护；不要在多 worker 下声称限流有效 |

### 19.2 已知风险：`/items` 写操作在 T7 → T8a 之间没有 CSRF 保护（**已于 2026-10-27 关闭**）

> **状态：已关闭**（2026-10-27，T8a / Round 21）。关闭动作＝给 `/items` 的 `POST` / `PATCH` / `DELETE` 挂上 `Depends(require_origin)` 与 `Depends(require_csrf)`（`apps/api/app/api/v1/routes/items.py`）。当时代码**未提交**（HEAD 仍 `2990624`），因此本条记录的"关闭"指**工作区实现 + 自动化证据**，不是某个提交号。**2026-10-29 追记**：该实现后来随 **`b82d6a1`** 入库；上面那句"未提交"是**当时**的状态，不改写。
>
> **关闭的证据**（两条缺一不可，否则 403 也可能只是"所有写都坏了"）：
> - `tests/test_csrf_api.py::test_items_write_without_csrf_header_is_forbidden` —— 有会话、有合法 `Origin`、缺令牌 → **403 `csrf_token_missing`**，且随后 `GET /items` 为空（被拦下的请求零写入）；
> - `tests/test_csrf_api.py::test_items_write_with_valid_csrf_succeeds` —— 带合法令牌 → **201**。
>
> 补充证据：`test_items_mutations_also_require_csrf` 逐项覆盖 `PATCH` / `DELETE`；`test_origin_is_checked_before_csrf` 证明来源先于令牌（§7.3 的顺序）。报告见 `docs/reports/2026-10-27-phase3-t6-t8a-rate-limit-and-csrf.md`。
>
> **本条按原约定保留，不删除** —— 下面的成因与三个接受前提是"拆分顺序为什么会造出窗口"的原始记录，删掉它就等于把这次教训一起删掉。T10 仍需按第 3 条前提做一次显式复验。

§9.6 的矩阵要求 `/items` 写操作（`POST` / `PATCH` / `DELETE`）同时具备 `Origin` 校验与会话绑定的 `X-CSRF-Token`，而**这两个依赖都归 T8a**。D25 只保证了 `register` / `login` 在 T4 就有最小 `Origin` 保护，**没有**覆盖 `items`：

| 阶段 | `/items` 写操作的实际防护 | 浏览器是否持有真实会话 | 风险 |
|---|---|---|---|
| T4 及以前 | 无 `Origin`、无 CSRF；`UserContext` 来自开发身份或直接 401 | 否 | 无（没有可借用的身份） |
| **T7 起（窗口打开）** | **仍无 `Origin`、仍无 CSRF** —— T7 只改 `resolve_user_context` 让它读 Cookie | **是** | ⚠️ 跨站伪造的写请求会以受害者身份被执行，直到 T8a 挂载依赖 |
| T8a 起（窗口关闭，**2026-10-27 已实现**） | 按 §9.6 全量生效 | 是 | 无 |

**为什么会存在**：T7 的职责是"把会话接进身份解析"，T8a 的职责才是"挂 CSRF / Origin 依赖"。两者在 §15 的依赖图上是相邻任务（`T8a ← {T3, T4, T7}`），**中间必然有一段时间会话已生效、而依赖尚未挂载**。这不是配置疏漏，是拆分顺序的直接后果 —— 因此必须写下来，而不是等它被"发现"。

**接受这个窗口的三个前提（缺一不可）**：

1. **不对外提供真实用户数据**。D7 明确本阶段只在 `localhost` 验证；若有人要在 T7 之后、T8a 之前部署，`/items` 写操作必须暂时下线（返回 501），**不允许**"先上线再补防护"。
2. **不把它当成零风险**。`SameSite=Lax` 只挡跨**站**；同站子域（§3.2 T3 假设会失陷的 `blog.example.com`）仍可发起同站请求，此时 Cookie 照常携带。
3. **T10 必须显式验收窗口已关闭**。§16.2 的「写请求缺 `Origin` → 403」在 T8a 之后必须覆盖 `items` 写操作；只测 `register` / `login` 等于没有关闭这条风险。

> 这是 D25「不允许 T4→T8a 之间出现写操作无保护窗口」的**唯一例外**，且例外范围被严格限定在 `/items`。**本条目必须留在文档里直到 T8a 完成**；关闭后改为"已关闭"，并写明关闭它的提交号，不得直接删除本条。

---

## 20. 决策状态与下一步

| 事项 | 状态 |
|---|---|
| 方案 A（服务端会话 + `HttpOnly` Cookie，不用 JWT） | ✅ 未提异议，且 D2 的"空闲/绝对双超时 + 可撤销"只有在服务端会话下才成立 → **按此实施** |
| §18 D1–D3（多用户开放注册 / 7 天+30 天 / 409 `email_taken`） | ✅ **已拍板**（2026-10-25） |
| §18 D4–D7（密码策略 / 自动登录 / 设备页 / 生产 HTTPS） | 🟡 按默认值实施，可随时推翻（成本都低） |
| CSRF 承载方式（v2 修订） | ✅ **已改**：响应体下发 + 会话绑定 HMAC；删除 `wm_csrf` Cookie；新增 `GET /auth/csrf` |
| 接口形状 | ✅ 已随 v2 更新（§14 / §9.6） |
| 安全复审 | ✅ v2 已完成五类问题的修订，见 `docs/planning/phase3-auth-design-review.md` |
| §18 D8–D9（续期用 A 方案 / `auth_mode` 不拆三值） | ✅ **已拍板**（2026-10-25） |
| §18 **D10**（邮箱边界 G0–G7） | ✅ **已拍板**（2026-10-26），规则原文见 **§6.4.1** |
| §18 **D11**（`AUTH_HASH_CONCURRENCY` 落地时点） | ✅ **已拍板**（2026-10-26），见 **§8.3** |
| §18 **D12**（单实例、单 worker 验收前提） | ✅ **已拍板**（2026-10-26），见 **§11.1** |
| T1（依赖 + 密码哈希 + 邮箱工具） | ✅ **已完成并已提交**：`argon2-cffi 25.1.0`、`app/core/security.py`、`tests/test_security.py`、`tests/test_email.py`；实测数据见 §8.2，邮箱规则口径见 §6.4.1 |
| §18 **D13–D16**（T2 的四项口径） | ✅ **已拍板**（2026-10-26）：不继承 `TimestampMixin` / 加撤销字段一致性 CHECK / 不加 `UNIQUE(user_id, provider)` / 不要求真并发测试。见 **§18.6** |
| T2（身份与会话模型 + 迁移） | ✅ **已完成并已迁移**：`af37d9912ee1`（`down_revision=6efff137cb6c`）。两张表已建在开发库，`upgrade → downgrade -1 → upgrade` 往返通过，`alembic check` exit 0。**不包含任何业务逻辑** |
| §18 **D17–D19**（T3 的三项口径） | ✅ **已定**（2026-10-26）：会话服务不拥有事务边界 / `user_agent` 按字符截断到 255 / `purge_expired` 的保留期必填无默认值。见 **§18.7** |
| §18 **D20**（§7.2 过期收尾 vs §15.1 A 方案） | ✅ **已裁决（2026-10-26）= 方案①「保持纯读」**：`resolve` 与会话身份解析分支零写入；续期是会话解析中唯一的会话写入点；过期会话的审计缺口**用查询发现**（不写 `revoked_at`）。**方案①+ 未批准**（需调度器，见 §19 与 §18.7）。代码自 T3 起即按此实现，T7 未改变这一点 |
| **P-1**（`session_service.renew` 的阶段归属） | ✅ **已裁决**（2026-10-26）：**移至 T7**。T3 不补该函数，也不补用于转发包装的测试。属**阶段划分的修订**，不是取消或降级续期功能 |
| T3（会话服务） | ✅ **已完成并已提交（`2990624`）**：`app/services/session_service.py` 的 `issue` / `resolve` / `revoke` / `revoke_others` / `purge_expired` + `tests/test_session_service.py`。令牌 43 字符 base64url、库里只存 32 字节 `SHA-256`、四判据在 SQL 里、`resolve` 纯读不续期。**`renew` 包装函数按 P-1 裁决移交 T7**：T3 既无该函数，也无转发测试（§15.1 的 T7 五项清单） |
| **D21–D27**（T4 开工前的阶段边界） | ✅ **已裁决**（2026-10-26）：`csrf_token` 归 T8a / 错误码用 `AppError` 内联 / 事务归用例级服务 / Cookie 单字段派生 + 生产守卫 / T4 最小 `Origin` / 端点阶段归属 / `display_name` 口径。见 **§18.8** |
| **D28**（`SESSION_*` 属规划未实现） | ✅ **已确认**（2026-10-26 第七轮补编号，内容不变）：`SESSION_IDLE_TIMEOUT` / `SESSION_ABSOLUTE_TIMEOUT` **当前都不存在**，超时取值为 `session_service` 模块常量 7 天 / 30 天；本轮不制造"常量 + 配置"双源。见 **§17** 与 **§18.9** |
| `D-A`～`D-H` 的落盘对照 | ✅ **已建立**（2026-10-26 第七轮）：八条原裁决与 D21–D28 的对应关系、以及本轮补齐的三处缺口（§9.1 旧配置名 / §19.2 `/items` 窗口 / §6.4 `diag.constraint_name`）。见 **§18.9** |
| **D29–D30**（2026-10-27 第八轮） | ✅ **D29 已定**：`list_active_sessions(limit < 1)` 抛 `ValueError`（内部入参校验，与 `security` 闸门的 `ConfigurationError` **并存、不统一**；此前文档无任何规定，D29 是首个口径）。🟡 **D30 仅登记、未裁决**：`app/services/identity.py → app/api/cookies.py` 的分层债务，**待人工决策**，本轮不重构、不改导入路径。见 **§18.10** |
| T4（注册与登录路由） | ✅ **已提交（`35a5100`）；事务边界修复另行落地（未提交）**：范围 `POST /auth/register` + `POST /auth/login`（+ 最小 `Origin`）。四个产出文件 + `app/api/cookies.py` 已于 2026-10-28 随 `35a5100` 提交；Round 16 的 D-A～D-H 契约核对结论为 5 条符合、3 项低严重度偏离（**仍未逐条销项**）。**2026-10-29 追加（未提交，工作区）**：`register()` 的异常边界由"只包两次 `flush`"扩到"两次 `flush` + `issue()` + `commit()`"，新增 `_safe_rollback`；配套 `tests/test_register_transaction.py` 6 项（真提交 / 非邮箱完整性错误 / `issue()` 失败 / `commit()` 失败 / 回滚失败 / 应答丢失），全量 **526 → 535**。**"已提交"与"已验收"仍是两件事**：T4 尚无人工复核结论；对照见 §18.9、证据见 `docs/reports/2026-10-29-phase3-t4-register-transaction-fix.md` |
| T5（统一错误类 + 哈希并发闸门） | ✅ **已提交（`b82d6a1`）**：7 个错误类（`InvalidCredentials` / `EmailTaken` / `OriginNotAllowed` + 4 个**只定义**的 CSRF/限流类），`code` / 状态码 / `message` 与 T4 内联**逐字一致**；`auth_hash_concurrency`（默认 4、范围 1–4、**构造期**校验）+ 进程内 `threading.BoundedSemaphore` **已接线**到 `hash_password` / `verify_password` / `dummy_verify`；`max_age_for` 的 `- issued_at` 改为 `- now`（修掉使 `min()` 失效的缺陷）。测试 **354 passed**（321 + 33），提交为 `b82d6a1`。~~§15 的 T5 行所列 E1/E2 spy 与 §10.5 的 A1–A5 未做~~ —— **2026-10-29 已补齐**：E1 两条（spy 到 `PasswordHasher.verify` 这一层，证明一次尝试恰好一次 Argon2、不存在时校验固定 dummy PHC）、E2 两条（两条路径各恰好一次经过 `_invalid_credentials()`）、A4（响应体 / `X-Request-ID` / **生产 `setup_logging()` 的实际格式化输出**三处 `request_id` 同值；`text` 与 `json` 各一遍、未知账号与错密码两条路径都覆盖，含阳性对照 —— 2026-10-30 由"测试自挂 handler + 手工 `addFilter(RequestIdFilter())`"改为生产链路取证）、A5（失败路径响应头**名称与值逐对**相同、**同名多值各自保留**，排除 `Date`/`Content-Length`/`X-Request-ID`/`Set-Cookie` —— 2026-10-30 由"只比名字集合"收紧：`items()` 会把重复头合并成 `a, b`，用它会看不见重复头） |
| T6（限流） | ✅ **已提交（`2c32ef3`；Round 21 实现；`b82d6a1` 为最终集成基线，未再改 `rate_limit.py`）**：`app/services/rate_limit.py`（`RateLimiter` 协议 + `MemoryRateLimiter`，滑动窗口 + 指数退避，**时钟注入**）、`deps` 的四个限流依赖（全局 IP / 注册 IP / 登录 IP+账号 / `/auth/csrf` 会话）、`rate_limit_key()` 唯一 key 构造；策略与 §11.3 逐条一致。新增 **26** 项测试。**登录成功清零**已按 §11.4 第 6 行对齐（Round 22 更正 Round 21 的相反实现）。⚠️ **边界：单实例、单 worker**（D12），多 worker 下计数不共享，**不得声称多实例有效**。见 §15 的 T6 行与 `docs/reports/2026-10-27-phase3-t6-t8a-rate-limit-and-csrf.md` |
| T7（身份接入 + 两个只读端点） | ⚠️ **已提交（`b82d6a1`）；验收仍"有条件接受"**：① **主要实现已完成** —— `resolve_user_context(request, session)` 会话优先（有 Cookie 但无效 → 401，**不回落**开发身份；空值也算"带了"）、Cookie 名由 `cookie_secure` 派生且**只认当前环境那一个**、`UserContext.session_id`（`authenticated` 必须有、开发身份不得有，构造期校验）、`session_service.renew` 纯委托、`GET /auth/me`（完整邮箱）、`GET /auth/sessions`（B-1～B-4），两个端点均 `Cache-Control: no-store`；`auth_mode` 仍两值、请求级来源记入 `ctx.origin`。② **自动化测试**：全量 **389 passed**；`ruff check` 通过、本轮触及文件的 `ruff format --check` 通过、`git diff --check` 退出码 0。③ **验收结论：有条件接受** —— 当时列的四项缺口已全部补齐：并发续期（6 请求）与撤销 × 续期竞态于 2026-10-28（T10）、端点级 50 条于 T10、**"401 时 `last_seen_at` 不变"于 2026-10-29 补上显式读库断言**（`test_a_401_does_not_advance_last_seen_at` ×3）。**但"测试已覆盖"仍不等于"人工复核通过"** —— T7 的验收结论本身没有被复审过。④ **已提交（`2c32ef3`）**。⑤ T6 / T8a / T8b 均已在其后落地并提交（见下三行）。证据：`docs/reports/2026-10-26-phase3-t7-identity-and-sessions.md`（实现）、`2026-10-27-phase3-t7-acceptance-audit.md`（审计）、`2026-10-27-phase3-t7-test-evidence.md`（补测） |
| T8a（CSRF 基础设施） | ✅ **已提交（`b82d6a1`；Round 21 实现）**：`app/core/csrf.py`（HMAC-SHA256 / 12h TTL / 时钟可注入）、`deps.require_origin`（T4 那份逐字搬迁，D25）+ `require_csrf`、`GET /auth/csrf`、register/login 响应补 `csrf_token`、`/items` 写路由挂载、CORS `allow_headers` 收敛 + `Vary: Origin`。新增 **42** 项测试。**§19.2 的 `/items` 无保护窗口由此关闭**。见 §15 的 T8a 行与 §19.2 |
| T8b（受保护写端点） | ✅ **已提交（`b82d6a1`；Round 22 实现）**：`POST /auth/logout`（幂等 204 + 清 Cookie）、`DELETE /auth/sessions/{id}`（他人/不存在/已撤销 → 404）、`POST /auth/password`（校验当前密码 → 更新 `secret_hash` → `revoke_others` 保留当前会话，响应 `{revoked_sessions}`）。三者事务均由 `auth_service` 提交（D23），路由零 `commit`。新增 **19** 项测试；全量 **476 项通过**，`ruff check` / 触及文件 `format --check` / `git diff --check` 均通过。**一处语义待复核**：`DELETE` 的撤销原因用 `admin`（沿用本轮任务说明），而 §6.3 对 `admin` 的定义是"被管理员踢掉"，自删设备更贴切的值是 `logout` |
| T9（审计与日志脱敏） | ✅ **已提交（`b82d6a1`；Round 23 实现）**：`app/core/redact.py`（唯一规则表 + 出站过滤器）、`app/core/audit.py`（§12 六事件 + 五个成因事件、签名不收凭据）、`core/logging.py` 接线、`core/middleware.py` 明确不记头、`session_service.describe_rejection()`（401 成因，与 `resolve` 互补集）、403/429 成因落在 `deps`。新增 **36** 项测试，全量 **512 项通过**。⚠️ `user.deleted` 无生产者（Phase 3 无删号端点）。见 §12 / §12.1 / §12.3 |
| **T10（测试矩阵补全）** | ✅ **已提交（`b82d6a1`；Round 24 实现）**：新增 `apps/api/tests/test_session_concurrency.py`（537 行 / 5 项 —— 并发续期 2、撤销 × 续期 3），`test_auth_sessions.py` +1（端点级 60 条真实会话 → 恰好 50），`test_auth_write_endpoints.py` +2（CSRF 失败 × 续期：阳性 + 阴性对照）。**业务代码一行未改**；全量 **520 项通过**；变异 **6/6 KILLED**、sha256 逐字节还原。并发夹具 = 独立 schema + `LIKE public.sessions INCLUDING ALL` + `search_path` + 触发器精确计数（见 §16.3）。Round 25 又按 F1/F2/F3 落地了"文档两条 + 测试一行"（§16.3 措辞、§15.1 已知特性、上限断言改字面量 50）。见 `docs/reports/2026-10-28-phase3-t10-test-matrix.md` |

**准入规则（T4 与 T7 曾分开判定；两项前置现均已满足）**：

- **T4 准入**：需**单独确认**实施范围、权限与安全边界、测试要求及其他必要前置条件。**D20 已于 2026-10-26 裁决为方案①，本就不构成 T4 的阻塞项** —— T4 的实现范围不依赖它（只用 `issue` / `hash_session_token` / 纯读的 `resolve`，不碰 `renew`、不写 `last_seen_at`、不写 `revoked_at`）。
- **T7 准入**：原本要求"D20 的最终决策 + `renew` 包装接线一并收口"。**两项均已完成** —— D20 = ①（2026-10-26）、`renew` 委托与 §15.1 五项（2026-10-27 逐项登记），因此准入条件已满足，T7 已实现并已提交（`2c32ef3`，见上表；**验收结论仍是"有条件接受"**，别把这里的"已提交"读成"已验收"）。
- **T4 的"未获准开工"是 Round 16 之前的准入状态**：**2026-10-27 更正** —— T4 已实现并有契约核对记录，T5、T7 也已在其之上落地。**2026-10-29 追记**：T4–T10 已于 2026-10-28 全部提交（`35a5100` / `2c32ef3` / `b82d6a1`），本文档现在把"已提交"与"已验收"分开记：T7 仍记"有条件接受"（上表③）。**§18.8 的设计裁决只消除阶段倒置，不构成任何开工或提交授权。**

**下一步（2026-10-29 更新）**：实际执行顺序是 **T4 → T5 → T7 → T6 → T8a → T8b → T9 → T10**（T6 曾被跳过，Round 21 补齐；T10 于 Round 24 完成）。**§15 列出的十个任务已全部落地并已提交**（`2990624` 之前为 T1–T3；T4–T10 见 `35a5100` / `2c32ef3` / `b82d6a1`，HEAD `b82d6a1`，ahead 19 / behind 0，**未 push**）。当前基线 **535 项**（2026-10-29 实测；沿革见 §16.5）。**剩下的动作只有三件**：① 提交工作区里尚未入库的 T4 事务边界修复 + 9 项新测试 + 本轮文档修订（**需用户单独授权**）；② 人工复核 T4（3 项低严重度偏离）与 T7（"有条件接受"）—— 二者至今**没有**验收结论；③ 推送前审核。**已提交 / 未验收的分界见本文档末尾的「Phase 3 最终状态」表**。

**本次（2026-10-26 第六轮）修订只改文档口径**：① `renew` 从 T3 移到 T7（P-1）；② T4 缩为注册/登录，`/auth/csrf` 与 `csrf_token` 移入 T8a，T8 拆成 T8a/T8b；③ 事务所有权、Cookie 配置、`Origin` 时序与端点归属按 D21–D27 统一。**不改变 T3 的代码与测试**（提交 `2990624` 保持原样），**不改 `config.py`**。**该轮结束时 D20 仍未裁决**；后续轮次已于 2026-10-26 裁决为方案①，见 §18.7 与上表。

**D20 的影响面只到 T7**（**已裁决，2026-10-27 追记**）：它决定"过期的会话由谁写成 `revoked_at`"以及 T7 的 `resolve_user_context` 里能不能有第二个会话写入；裁决结果是①，因此**没有**这第二个写入（§18.7）。

**本次（2026-10-26 第七轮）修订同样只改文档**：按 `D-A`～`D-H` 逐条复核，补齐三处缺口（§9.1 的 `COOKIE_SECURE` → `cookie_secure`、§19.2 的 `/items` 无 CSRF 保护窗口、§6.4 的 `diag.constraint_name` 读取要求），并在 §18.9 建立 `D-A`～`D-H` 与 D21–D28 的对照。**未修改**任何代码、测试、配置、迁移或依赖；**未** `commit`、**未** `push`。该轮末尾写的"D20 仍未裁决"同样是当时状态，现已被 2026-10-26 的裁决取代（§18.7）。

**本次（2026-10-27 第八轮）修订：T7 验收后的文档同步** —— 只改本文档；未改任何代码 / 测试 / 配置 / 迁移 / 依赖，未 `commit`、未 `push`，未更新 `state.txt`。六组改动：① §7.2 的"过期后的收尾"行按 **D20 = ①** 改为"不写 `revoked_at` / `revoked_reason`"；② §14 的 `/auth/me`、`/auth/sessions` 字段与四项未定项改为"**已裁决（B-1～B-5）**"并保留裁决来源；③ §15 的 T7 行、§15.1 的五项清单登记实现状态（**第三项按"会话分支 / 开发身份分支"精确化**，开发身份首次初始化的幂等 `INSERT` 明确不属会话续期写入）；④ §16.1 的"待补"注改为已覆盖/未覆盖清单，§16.3 的 8 个场景逐项标注覆盖状态并区分**单元 / 服务层 / 端点级**；⑤ §17 的配置项改为"**已实现 2 项**（`cookie_secure`、`auth_hash_concurrency`）、**规划 2 项**（`SESSION_*`）"；⑥ §18.7 的 **D20 改为已裁决**、新增 **§18.10** 记录 **D29**（`limit < 1` → `ValueError`）与 **D30**（`services → api` 分层债务，待人工决策）、§19 追加"**①+ 未批准**"待办、§20 的 D20 与 T5/T6/T7 状态、准入规则与基线同步。

**本次（2026-10-27 第九轮，Round 22）修订：T6 / T8a / T8b 落地后的状态同步** —— 只改本文档；未改任何代码 / 测试 / 配置 / 迁移 / 依赖，未 `commit`、未 `push`，未更新 `state.txt`。五组改动：

1. **§15 的 T6 / T8a / T8b 三行**：从"待做"改为"✅ 已完成（2026-10-27，**已实现、未提交**）"，逐项写清产出文件、挂载点与新增测试数（26 / 42 / 19）。
2. **§19.2**：`/items` 写操作的无保护窗口标注为**已关闭**，写明关闭动作、两条互补证据（403 与 201）、以及"当时代码未提交、HEAD 仍 `2990624`"这一事实 —— 原文与三个接受前提**保留不删**。
3. **§11.4**：确认"登录成功清零"是文档口径，并记录实现已对齐（`attempt.reset()` + 对应用例），同时说明 Round 21 的任务说明曾与本节冲突、以本节为准。
4. **§20 状态表**：T6 与 T8a/T8b 两行更新为已实现未提交；"下一步"改为 **T9 → T10**，基线改 **476 项**，并注明 T4–T8b **全部仍未 `commit`**。
5. **§11.4 的风险段与 §16 的缺口清单**保持不变 —— 本文档**不把"测试通过"写成"所有验收场景已覆盖"**。

**本轮新增的两处"不擅自拍板"记录**：`DELETE /auth/sessions/{id}` 的 `revoked_reason='admin'` 按任务说明实现，但语义更贴切的值是 `logout`（`SESSION_DELETE_REASON` 常量，一行可改）；`POST /auth/password` 的响应体定为 `{revoked_sessions}`（§13 U11「需在响应里明确告知」），此前 §14 表未规定其形状。

**本次（2026-10-28 第十轮，Round 23）修订：T9 落地 + 两项裁决落盘** —— 只改本文档；未改任何代码 / 测试 / 配置 / 迁移 / 依赖，未 `commit`、未 `push`，未更新 `state.txt`。五组改动：

1. **§6.3**：`DELETE /auth/sessions/{id}` 的撤销原因定为 **`logout`**（`admin` 的语义是“被管理员踢掉”），并写明“将来如需区分『退出当前设备』与『删掉其他设备』，须新增枚举值（如 `device_deleted`）并配 CHECK 约束迁移”。
2. **§14**：`POST /auth/password` 补响应形状 **`200 {revoked_sessions: N}`** 与理由（§13 U11「需在响应里明确告知」，204 无法告知）；`DELETE /auth/sessions/{id}` 补“撤销原因记 `logout`”。
3. **§12**：六个事件与 `app/core/audit.py` 的逐条对应表、两个“没有发明的事件”（注册 / 改密被拒），以及“签名里根本没有凭据参数”这条结构性保证。
4. **§12.1**：`redact()` 的三层防线、四类形态、三条容易写错的细节（PHC 必须排在令牌规则之前、邮箱正则刻意不含 `/` 与 `:`、过滤器覆盖不到异常堆栈）—— **不假装过滤器兜住一切**。
5. **新增 §12.3**：401/403/429 的成因事件表（`auth.session.rejected` / `auth.context.missing` / `http.origin.rejected` / `http.csrf.rejected` / `rate_limited`）与三条实现约束（失败路径上的第二条查询、两份判据必须互为补集、响应体一个字段都不改）。**§15 的 T9 行**改为已完成并注明实际依赖是 `{T7, T8a}`；**§20** 新增 T9 行、“下一步”改为 **T10**、基线改 **512**。

**关于上一轮那项待裁决**：Round 22 报告里挂起的“`DELETE` 用 `admin` 是否合适”，本轮按裁决改为 `logout` 并落进 §6.3 —— 这是对 §15 T8b 行的**修正**，不是新决策。另一项裁决（`password` 的响应形状）按“保持 200 + 响应体”写进 §14，未改实现。

**本次（2026-10-28 第十一轮，Round 25）修订：F1 / F2 / F3 裁决落地 + 收尾同步** —— 只改本文档与**一行测试断言**；未改业务代码、未建迁移、未改 `.env`、未加依赖，未 `commit`、未 `push`。五组改动：

1. **§16.3 的 CSRF 行**（**F1 裁决 = A：改文档、不改代码**）：断言列由"不续期（`last_seen_at` 不变、无 `Set-Cookie`）"改写为"**仍续期、但不下发 `Set-Cookie`**"，覆盖状态 ⏸ → ✅，并在本节末补 F1 说明（依赖顺序是成因、为什么改代码不能满足原文、以及已承认的后果）。
2. **§15.1 新增「已知特性」**（**F2 裁决 = 写文档、不改代码**）：续期落败方把该行 tuple lock 持有到事务结束 → 同一会话的 n 个并发请求在解析阶段按请求时长串行；生产靠 `get_db_session.finally` 的 `close()` 释放；若将来要并发化，评估在落败分支加 `rollback()`（会改 D8 / §15.1 的"命中 0 行 → 什么都不做"契约）。
3. **§16.3 的并发行与竞态行**：❌ → ✅，写明用例名与判据（真实事务 + 人为行锁窗口 + 触发器精确计数）；"一句话结论"同步改写，并**明确唯一剩下的间接证据是"401 时 `last_seen_at` 不变"**。
4. **§16.1 的"未覆盖"注**、**§16.5 的基线沿革**（214 → 272 → 321 → 354 → 389 → 476 → 512 → **520**）、**§20 的 T10 行与"下一步"**同步；**F3** 把 `test_session_service.py::test_list_active_sessions_is_capped_at_fifty` 的期望值从 `ACTIVE_SESSION_LIMIT` 改为**字面量 50**（原先的断言自指：把常量改成 100 它照样绿）。改后 M3 变异**同时打红**服务层与端点级两条。
5. **新增本文档末尾的「Phase 3 最终状态」**，把"已提交"与"已实现、未提交、未验收"分开列 —— **不写"Phase 3 已完成"**。

**剩余缺口（2026-10-29 更新）**：~~并发续期（6 请求）~~、~~撤销与续期竞态~~、~~端点级 50 条上限~~（T10 已补，见 §16.3）；~~**401 时"`last_seen_at` 逐字节不变"仍是间接证据**~~ → **2026-10-29 已补直接证据**（`test_a_401_does_not_advance_last_seen_at` ×3，读库比对，三种失效形态）；~~§15 的 T5 行所列 E1/E2 spy 断言与 §10.5 的 A1–A5 未做~~ → **2026-10-29 已补齐**（E1×2、E2×2、A4、A5，见 §20 的 T5 行）；~~**T6 限流未启动**~~（Round 21 已落地，见 §15 的 T6 行）。

**仍未闭环（截至 2026-10-29，全部已登记、不阻塞提交）**：`services → api` 分层债务（**D30**）待人工决策；D20 的"**①+**"未批准（需调度器，§19）；`user.deleted` 事件无生产者（Phase 3 无删号端点）；`get_db_session` 的 `finally: close()` 兜底**无直接测试**（`api_client` 的依赖覆盖绕开了它）；**端点级**"同一时间戳排序"仍只有间接证据（正面证据在服务层）；`login()` 的失败路径**未包异常边界**（与已修的 `register()` 同类，属独立事项，见 §20 的 T4 行）。

---

## Phase 3 最终状态（2026-10-29 更新）

> **这句必须放在表格前面**：Phase 3 的**十项任务全部落地并已进入 git 历史**（HEAD `b82d6a1`，
> ahead 19 / behind 0，**未 push**），但**没有一项可以记为"已验收"** —— T4 的三项低严重度偏离、
> T7 的"有条件接受"至今没有人工复核结论。
> **"测试全绿"、"已提交"、"已验收"是三件不同的事**，本表刻意分开写。

### A. 已提交（进入 git 历史）

| 任务 | 内容 | 提交 |
|---|---|---|
| **T1** | 依赖、密码哈希（`app/core/security.py`）、邮箱工具与对应测试 | 早于 `2990624` |
| **T2** | `auth_identities` / `sessions` 模型 + 迁移 `af37d9912ee1`（往返已验证） | 早于 `2990624` |
| **T3** | 会话服务 `issue` / `resolve` / `revoke` / `revoke_others` / `purge_expired` + `test_session_service.py` | **`2990624`** |
| **T4 + T5** | `auth_service` / `schemas/auth` / `routes/auth` / `cookies.py`（注册、登录 + 最小 `Origin`）；7 个错误类、`AUTH_HASH_CONCURRENCY`(1–4) + 进程内信号量 | **`35a5100`** |
| **T6 + T7** | `rate_limit.py` + 4 个限流依赖；`resolve_user_context`、`UserContext.session_id`、`/auth/me`、`/auth/sessions` | **`2c32ef3`** |
| **T8a + T8b + T9 + T10** | `csrf.py`、`redact.py`、`audit.py`、三个写端点、`/items` 写路由挂载、并发/竞态/上限/CSRF×续期四组测试 | **`b82d6a1`** |

### B. 已提交但**验收结论仍未闭合**

| 任务 | 已提交状态 | 未闭合的点 |
|---|---|---|
| **T4** | ✅ `35a5100` | Round 16 的 3 项低严重度偏离**未逐条销项**；事务边界修复（2026-10-29）**尚未提交**（工作区） |
| **T7** | ✅ `2c32ef3` | 验收记为"**有条件接受**"，四项测试缺口已补齐，但**结论本身未复审** |
| **T5** | ✅ `b82d6a1` | E1/E2 spy 与 A1–A5 已于 2026-10-29 补齐（见 §20 T5 行） |
| **T6** | ✅ `2c32ef3` | **单实例单 worker**（D12），多 worker 下计数不共享 |
| **T9** | ✅ `b82d6a1` | `user.deleted` 事件**无生产者**（Phase 3 无删号端点） |
| **T10** | ✅ `b82d6a1` | 端点级"同一时间戳排序"仍只有间接证据（见 §16.1 注） |

### C. 工作区里尚未提交的部分（2026-10-29）

| 内容 | 说明 |
|---|---|
| `apps/api/app/services/auth_service.py` | `register()` 异常边界扩到 `issue()` + `commit()`，新增 `_safe_rollback` |
| `apps/api/tests/test_register_transaction.py` | 6 项真提交 / 真回滚证据（+6） |
| `apps/api/tests/test_auth_api.py`、`test_auth_sessions.py` | E1/E2 ×4、A4、A5、401 不续期 ×3（+9） |
| `docs/design/phase3-auth-design.md` | 本轮（2026-10-29）文档同步 |

### D. 进入"已验收"之前必须做的事

1. **提交**（需用户**单独授权**）：把上表 C 的改动入库；HEAD 前移之前，它们只存在于工作区。
2. **人工复核**：T4 的 3 项偏离、T7 的"有条件接受"、D30 的分层债务、D20 的"①+"（未批准）。
3. **仍缺的证据**：`user.deleted` 的生产者；`get_db_session` 的 `finally: close()` 兜底仍无直接测试（`api_client` 覆盖绕开了它）；提交结果未知场景**不可能**有"未落库"的证据，只能保持"不作保证"。
4. **上线前**（§19 / D7）：固定域名 + TLS + `COOKIE_SECURE=true` + CORS 换真实域名 + 限流换 Redis（多实例）。Phase 3 只在 `localhost` 验证过，**不是**"已在公网安全运行"。

### E. 随本文档入库的验收报告（时点快照，2026-10-29 补）

本文档引用的 Phase 3 报告**只纳入被正文实际引用的 5 份**（`docs/reports/audit/` 整目录与其余 Phase 3 报告**不入库**，保持未跟踪）。这 5 份是**写它们那天的快照**，里面的"未提交""HEAD 仍是 `2990624`""基线 512/520"等说法**反映当时状态**，与本文档当前的"已提交（`b82d6a1`）/ 基线 535"**不矛盾**——它们是证据的时间戳，不是对当前状态的断言。**读报告时以报告日期为准，读当前状态时以本表与 §20 为准。**

| 报告 | 它证明什么 | 快照时点 | 会读着"过期"的字段 |
|---|---|---|---|
| `docs/reports/2026-10-26-phase3-t7-identity-and-sessions.md` | T7 实现范围、D20 = ①/B-1～B-5 的落地、9 项变异 | 2026-10-26 | HEAD/基线（当时 379 量级） |
| `docs/reports/2026-10-27-phase3-t7-acceptance-audit.md` | T7 的**验收结论**：明确写"有条件接受，不视为无保留通过" | 2026-10-27 | "工作区未提交"（后续 `2c32ef3` 入库） |
| `docs/reports/2026-10-27-phase3-t6-t8a-rate-limit-and-csrf.md` | 限流的 5 条策略、`Origin`+CSRF 的挂载点、11 条变异、457 项基线 | 2026-10-27 | HEAD（`2990624`）与"未提交" |
| `docs/reports/2026-10-28-phase3-t10-test-matrix.md` | 并发续期 / 撤销 × 续期 / 端点级上限 / CSRF × 续期四组证据、6/6 变异、F1/F2/F3 三项发现 | 2026-10-28 | "T4–T10 已实现、未提交"（次日 `b82d6a1` 入库；F1/F2 已按裁决改文档） |
| `docs/reports/2026-10-29-phase3-t4-register-transaction-fix.md` | D23 事务边界的 6 项真提交 / 真回滚证据、5/5 变异 | 2026-10-29 | "未 `commit`"（该轮确实未提交） |

**其余 19 份**没入库的 Phase 3 报告（`t1`×5、`t2`、`t3`、`t4` 两份、`t5`、`t7-test-evidence`、`t8b`、`t9`、`commit-split`、`round25-closeout`、`d23-docsync` 等）**不是被判定为不可信**，只是正文没引用、按"最小闭环"原则不入库；`docs/reports/audit/` 是 round 级过程记录，粒度更细，本轮明确不纳入。

---

**因此：不得写"Phase 3 已验收"或"Phase 3 已交付"。** 当前准确的说法是：
**功能面（T1–T9）与矩阵面（T10）均已落地并已提交（未 push），T4 的事务边界修复与 9 项新证据在工作区待提交，全项目仍待人工验收。**

---

## 修订记录（按轮次）

**本次（2026-10-29 第十二轮）修订：D23 事务边界落地后的文档同步 + 证据补齐** —— 改了两处代码/测试（`auth_service.register` 与 3 个测试文件）并同步本文档，**未 `commit`、未 `push`**。六组改动：

1. **§6.4**：事务表的用例级服务行补上"`commit()` 自身失败时提交结果未知"的边界；表后新增「注册事务的四个失败点」表（每个失败点的异常、是否回滚、对外响应、库状态），并明确区分"未提交事务可回滚"与"提交结果未知"。
2. **§18.8 D23**：决策摘要加一句限定，指向 §6.4 的失败点表，不另立一套。
3. **§16.1**：注册行登记 `test_register_transaction.py` 的 6 项证据，并写明 `api_client` 不能用于真提交断言。
4. **§16.5**：基线沿革补 `520 → 526（+6）→ 535（+9）`。
5. **§16.3**：把"401 时 `last_seen_at` 逐字节不变"从"间接证据"改为已补显式断言（三种失效形态 × 读库比对）；A1–A5 / E1–E2 的缺口标注为已补齐。
6. **§15 / §20 / 末尾状态表**：T4–T10 的状态由"已实现、未提交"改为"已提交（`35a5100` / `2c32ef3` / `b82d6a1`）"，但仍**不**记为"已验收"；末尾新增「工作区里尚未提交的部分」一节。

**本轮不做**：不改 `login()`（同一类失败路径未包异常边界，属**独立事项**，需单独授权）；不改设计文档以外的任何文档；不补 `get_db_session` 兜底测试。

**本次（2026-10-29 第十三轮，推送前收口）修订：只改本文档** —— 三处，均为"同一份文档里两处说法不一致"的消歧，**不改代码、不改测试、不 `commit`、不 `push`**：

1. **§20 的「剩余缺口」段**：原句仍写"401 时 `last_seen_at` 仍是间接证据""§15 T5 行的 E1/E2 spy 与 §10.5 的 A1–A5 未做"，与同一份文档 §16.3 与 §20 T5 行的"已补齐"自相矛盾（该段是 Round 25 写的，第十二轮漏改）。现按真实证据改写，并把"仍未闭环"的六项单列一段。
2. **§6.4 的 `commit()` 失败契约**：由一句话展开为四条（尽力回滚 / 原始异常上抛 / 结果未知 / 不承诺未落库），因为这些点此前散落在表行与 §18.8，容易被读成"回滚成功即未落库"。
3. **§19.2 的关闭说明**：保留"当时代码未提交（HEAD 仍 `2990624`）"的当时语境，只追加一句"该实现后来随 `b82d6a1` 入库"。**不改写历史判断**。

**仍未闭环（本轮新增登记）**：`get_db_session` 的 `finally: close()` 兜底无直接测试；`login()` 的失败路径未包异常边界。两者都**不阻塞提交**，但都不该被读成"已覆盖"。

**本次（2026-10-29 第十四轮，推送前收口 · 第二批）修订：只改本文档** —— 本轮另做了 `git fetch`（远端未前进，`origin/main` 仍 `d6d9e98`，ahead 19 / behind 0，可快进）与 5 份候选报告的内容审查，但**未 `commit`、未 `push`、未暂存任何文件**。三处改动：

1. **§20 的 T7 准入条目**：原文"T7 已实现（**未提交**，见上表）"是 Round 19 的口径，与同一节的状态表（`2c32ef3` 已提交）冲突 —— 改为"已实现并已提交（`2c32ef3`）"，并补一句"验收结论仍是『有条件接受』，别把已提交读成已验收"。这是本轮唯一一处**当前状态类**的旧表述（§19.2 里那处"当时代码未提交、HEAD 仍 `2990624`"属历史语境，继续保留）。
2. **新增「Phase 3 最终状态 §E：随本文档入库的验收报告」**：把 5 份被正文引用、拟随 `docs(reports):` 一起入库的报告逐份列出"它证明什么 / 快照时点 / 哪几个字段会读着过期"，并显式声明**报告是写它们那天的快照**。不写这一段，入库后必然有人拿报告里的"未提交、基线 512"与本表的"已提交、基线 535"当成互相矛盾。
3. **范围边界**：`docs/reports/audit/` 整目录与其余 19 份 Phase 3 报告**明确不纳入**（正文未引用，按最小闭环处理），并在 §E 写明它们**不是**被判定为不可信。

**本轮不做的**：不改代码 / 测试 / 配置 / 迁移 / 依赖；不改 `login()`；不改任何报告文件（报告是历史快照，改了就不再是证据）；不改 D30、①+ 与其他未裁决事项的既有状态。

**本次（2026-10-30 第十五轮）修订：只改本文档 + 两个测试文件 + `auth_service.py` 的说明文字** —— 未改注册事务控制逻辑、未改任何业务代码，未 `commit`、未 `push`、未暂存。六组改动：

1. **§10.5 的 A4 行收紧**：取证必须走**生产** `setup_logging()` 的实际格式化输出（`text` / `json` 各一遍、未知账号与错密码两条路径都覆盖），并显式写明**不得**用测试自建的 handler + 手工 `addFilter(RequestIdFilter())` 代替。
2. **§10.5 的 A5 行收紧**：由"响应头集合相同"改为"**名称与值逐对相同、同名多值各自保留**"。原因不是措辞洁癖：`httpx2.Headers.items()` 会把重复头合并成 `a, b`（本仓库实测），用它做比较时"多一个重复头"看不见；只比名字时"同名不同值"也看不见。
3. **§20 的 T5 行**同步这两条的落地口径与改动日期。
4. **§6.4 的重试表述更正**：原文"客户端重试会得到 409（账号可能已建）"把两种结果写死成一种。实测逻辑是：那次 COMMIT **若已落库**，重试撞唯一约束得 409；**若未提交**，重试可能正常成功（201）。因此既不能断言"重试一定 409"，也不能把"第一次 500"读成"没建号"。
5. **T6 的提交归属更正**（三处：§15 的 T6 行、§20 的 T6 行、末尾 §B 表）：`rate_limit.py` 由 **`2c32ef3`** 引入，`b82d6a1` 是最终集成基线且**未再改动**该文件。原写法把主实现记在 `b82d6a1` 上，与 `git log --format=%h 2990624..HEAD -- apps/api/app/services/rate_limit.py` 的输出不符。
6. **§12.1 增加异常堆栈的实测记录与最小修复方案（未实施）**：见该节引用块 —— 机制层面 `exc_info` 确实绕过脱敏，但当前未观测到实际泄漏。

**本轮未做（明确保留）**：`login()` 的异常边界、`_safe_rollback` 之外任何日志基础设施改动、`redact_text` 新增 DSN 规则。另发现 **T5 / T7 在 §15 / §20 / §B 表里的提交 SHA 与实际不符**（`errors.py` / `security.py` / `config.py` 在 `35a5100`；`identity.py` / `deps.py` / `session_service.py` 在 `2c32ef3`），**本轮未改**，等授权后一并更正。
