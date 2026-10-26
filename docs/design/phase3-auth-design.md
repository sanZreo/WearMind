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
| **S**poofing 冒充 | 伪造 Cookie；猜令牌；用开发身份冒充 | 256-bit 随机令牌；只存哈希；开发身份三重环境门禁（T2, T8） |
| **T**ampering 篡改 | 改 `user_id` / `public_id` / `item_id` 提权 | 身份只从会话推导；仓储强制 `WHERE user_id=?`（已实现）；越权返回 404（T7） |
| **R**epudiation 抵赖 | 说不清"谁在什么时候登录/退出" | 结构化审计事件，只记事件与 `public_id`，不记凭据（T9） |
| **I**nformation disclosure 信息泄漏 | 登录报错区分"账号不存在/密码错"；日志打印令牌；响应体回显密码 | 统一 `401 invalid_credentials`；日志脱敏（已有 `***` 掩码实践）；Pydantic `extra="forbid"` + 响应模型不含敏感字段（T5, T9） |
| **D**enial of service 拒绝服务 | 暴力破解登录；超长密码打爆 Argon2 | 登录限流 + 指数退避；密码长度上限 128 字符（T6） |
| **E**levation of privilege 提权 | 会话固定；改密后旧会话仍有效；`origin` 被伪造成 `authenticated` | 登录时**换发新令牌**；改密撤销其他会话；`origin` 由服务端赋值（T3, T8） |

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
  └─ 200 { user, csrf_token }            ← CSRF 令牌随响应体下发，前端存内存
       + Set-Cookie: wm_session=<raw>; HttpOnly; Path=/; SameSite=Lax; Max-Age=604800; [Secure]

首次进入 / 刷新页面 / 令牌过期后重新取
GET /auth/csrf                  （需有效会话）
  └─ 200 { csrf_token, expires_in }     Cache-Control: no-store

写请求 POST/PATCH/DELETE /items
  ├─ 1. Origin 校验（缺失即拒绝）
  ├─ 2. 解析会话：Cookie → SHA-256 → 查 sessions.token_hash
  │     └─ 无此哈希 / 已撤销 / 过绝对期 / 过空闲期 → 401 + Set-Cookie 清除
  ├─ 3. 校验 X-CSRF-Token：HMAC 以 session_token_hash 为密钥，覆盖 nonce+ts
  │     └─ 缺失 / 不匹配 / 过 TTL → 403 csrf_validation_failed
  ├─ 4. 节流滑动续期：条件 UPDATE 命中时，同一响应里重发 Set-Cookie（§7.2）
  └─ 5. 构造 UserContext(origin=authenticated, session_id=...) → 仓储
```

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
> 写入分工：三个主动值由业务流程指定；两个过期值应在"读到存在但已过期的行"时由收尾逻辑写入 —— 该收尾的落点**尚未裁决**，见 §18.7 的 **D20**（与 §15.1 的 A 方案冲突）。

> **v2 说明：CSRF 令牌不建列。** 令牌由 `HMAC-SHA256(key = token_hash, msg = "wm-csrf-v1" || nonce || ts)` 现场生成与校验（§9.3），因此不需要存储、不需要轮换表，会话一撤销令牌自动失效。这是把"CSRF 状态"折叠进"会话状态"的直接收益。

### 6.4 邮箱：规范化、格式校验与并发唯一性

这三件事必须当成**一条链**来设计，否则会出现"校验过了但库里两条"的经典事故。

| 环节 | 规则 | 归属 | 为什么不能放到别处 |
|---|---|---|---|
| 1. 传入 | 请求体 `email` 为 `str`，`extra="forbid"`；长度先做粗筛（≤254） | Pydantic schema | 防止超长输入进入 SQL 参数与日志 |
| 2. 规范化 | `normalize_email(raw) = raw.strip().lower()` —— **唯一入口**，注册 / 登录 / 改密 / 将来找回密码全部调用 | `app/core/security.py` 或 `app/services/email.py` | 分散实现必然出现 `A@x.com` 与 `a@x.com` 两个账号 |
| 3. 格式校验 | 单个 `@`；本地部分 1–64 字符且**不以点开头/结尾**、无连续点；域名含 `.`、仅 `[a-z0-9.-]`、无前后点；总长 ≤254。**不追求 RFC 5322 全集** | 同上，纯函数 | 用"严格 RFC 正则"既不可读也仍然会拒绝合法地址，收益为负 |
| 4. 唯一性 | **只由数据库约束 `uq_auth_identities_provider_subject` 裁决** | 数据库 | 应用层 `SELECT ... WHERE subject=?` 再 `INSERT` 在并发下是 TOCTOU 漏洞 |
| 5. 冲突处理 | 捕获该唯一约束的 `IntegrityError` → `409 email_taken`；**同一个事务内整体回滚**，不留孤儿 `users` 行 | 服务层 | 先建 `users` 再建身份若失败不回滚，会留下"没有登录方式的空账号" |

**并发注册的具体时序**（必须写进测试）：

```
请求 A ──┐
         ├─ 同时 normalize → 同为 "a@x.com" → 同时 INSERT auth_identities
请求 B ──┘
         ├─ 数据库唯一索引串行化：一个成功，另一个抛 IntegrityError(23505)
         └─ 失败方：ROLLBACK → 409 email_taken（不是 500，也不是 201）
```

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
| **G7** | 总长度检查的位置 | **两处都要有**（纵深，不是重复）：Pydantic schema 提前粗筛 + `validate_email_shape()` 内部总长 ≤ 254 | 纯函数侧 T1 已落地；**schema 侧目前尚不存在**（仓库里还没有 `app/schemas/`），T4/T5 新增认证 schema 时**不得省略**这条粗筛。理由：纯函数必须自身完整——任何不经 schema 的调用路径（脚本、内部工具、将来的批量导入）都不能绕过上限 |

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
| 何时重发 `Set-Cookie` | **仅当** ① 登录/注册签发新会话；② 上述条件更新 `rowcount=1`；③ 401 清除路径；④ 退出清除路径。其余情况一律不发 |
| `Max-Age` 取值 | `Max-Age = min(7 天, absolute_expires_at - now)`（秒）。正常情况恒为 `604800`；当会话接近 30 天绝对上限时自动缩短，保证 Cookie 不会比会话活得久 |
| 绝对过期如何检查 | 每次校验都在 SQL 里比 `absolute_expires_at > now()`（§7.1），**与 `Max-Age` 无关**。不依赖浏览器"记得"过期时间 —— 客户端时钟、休眠唤醒、手动改系统时间都会让本地过期不可信 |
| 过期后的收尾 | 读到"存在但已过期"的行时，best-effort 写 `revoked_at` + `revoked_reason`（`idle_expired` / `absolute_expired`），并返回 401 + 清 Cookie。**写失败不影响 401**（宁可漏记审计，不可漏放行） |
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
| 密码策略 | 长度 **≥12**、**≤128**；不做大小写/符号强制；拒绝纯空白 | NIST SP 800-63B：长度优于复杂度规则；上限防 DoS（Argon2 对超长输入也要吃 CPU） |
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
| 名称（开发） | `wm_session` |
| 名称（生产，`COOKIE_SECURE=true`） | `__Host-wm_session` |
| `HttpOnly` | ✅ **是**（核心收益：XSS 读不到，也就无法把令牌外带） |
| `Secure` | 生产 ✅；开发（`http://localhost`）关闭 |
| `SameSite` | `Lax` |
| `Path` | `/` |
| `Domain` | **不设置**（host-only） |
| `Max-Age` | `min(7 天, absolute_expires_at - now)`，正常恒为 `604800` |
| `Expires` | 不设置（只发 `Max-Age`，避免两者冲突） |

> `__Host-` 前缀强制 `Secure` + `Path=/` + 无 `Domain`，浏览器会拒绝不合规的同名 Cookie —— 这是防"子域种 Cookie 覆盖"的低成本加固。开发环境因走 http，使用普通名 `wm_session`。

**Cookie 名的读取规则（→ T7 必须实现）**

运行时**只认当前环境对应的那一个名字**，由 `COOKIE_NAME_PREFIX` 决定：

| `COOKIE_SECURE` | 只读这个名字 | 只写这个名字 |
|---|---|---|
| `false`（开发，`http://localhost`） | `wm_session` | `wm_session` |
| `true`（生产，HTTPS） | `__Host-wm_session` | `__Host-wm_session` |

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

> **现状偏差（→ 必须由 T8 处理）**：`apps/api/app/main.py` 目前是 `allow_origins=settings.cors_origin_list` + `allow_credentials=True` + **`allow_headers=["*"]`**。`allow_headers` 用 `*` 时，带凭据的预检会把请求方声明的任意头原样放行，于是"哪些头允许跨源"这条约束形同不存在——将来任何人加一个敏感头（比如某种内部调试头）都自动可跨源发送，而没人会注意到。T8 必须把 `allow_headers` 收敛为显式列表（至少含 `Content-Type` 与 `X-CSRF-Token`），**移除 `["*"]`**；`allow_credentials=True` 保留，但它不能与任何 `*` 形式的通配并存。**本轮不改代码，仅记录为 T8 的强制产出。**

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
| 4 | **登录成功后如何建立新状态** | 登录/注册的 200/201 响应体**直接带上新会话的 `csrf_token`**（省一次往返，也避免"前端先写请求后取令牌"的竞态）。前端同时丢弃旧令牌（旧令牌属于旧会话/匿名状态，本来就验不过） |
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
| 取令牌时机 | ① 应用启动后首次需要写操作前；② 登录/注册成功后直接用响应体里的令牌；③ 收到 `csrf_token_expired`/`invalid` 时 |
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

### 10.1 三个 403/401 的取舍：为什么 CSRF 错误可以"说得清楚"

`Origin` / CSRF 错误可以给出具体原因，因为它们**与账号是否存在无关**。反过来，凡是"原因"能反推出账号信息的（登录失败、找回密码、注册冲突），才必须统一或接受已知泄漏。这条界线比"所有错误都模糊化"更实用：前端需要区分"重取令牌"与"回登录页"，模糊化只会让用户卡住。

### 10.2 422 不能回显输入（容易漏的一处）

FastAPI 默认的 `RequestValidationError` 会把**出错字段的原值**放进 `errors[].input`。对一个"密码太短"的 422，这就把明文密码写进了响应体（进而可能进浏览器控制台、监控上报、错误日志）。

| 要求 | 做法 |
|---|---|
| 认证相关路由注册专用校验异常处理器 | 复制标准结构，但**删除 `input` 与 `ctx`**，只保留 `loc` / `type` / `msg` |
| `details` 里不出现任何请求值 | 用白名单构造：只输出字段名与"为什么不合法"（如 `min_length`） |
| 断言测试 | 发送 `{"password": "short"}` → 422，断言响应全文**不包含** `short` |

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
| A4 | **同一请求内三处一致**：`error.request_id` == 该响应头 `X-Request-ID` == 该请求所有日志行里的 `request_id` | — |
| A5 | 响应头集合除 `Date` / `Content-Length` / `X-Request-ID` 外相同；**不比对 `Set-Cookie`**（§13.3 已说明差异合法） | `Date`、`Content-Length`、`X-Request-ID`、`Set-Cookie` |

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

**中间件要求**：请求日志必须显式排除 `cookie` / `set-cookie` / `authorization` / **`x-csrf-token`** 四个头。Phase 2.7 已实测应用日志会把 DSN 密码段掩码成 `***`，这条纪律要延续到请求头。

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
| `POST` | `/api/v1/auth/register` | 否 | ✅ | ❌（§9.5） | 建 `users` + `auth_identities`，**自动登录**（D5）；冲突 → `409 email_taken`（D3）；5 次/小时/IP；**响应体含会话绑定的 `csrf_token`** |
| `POST` | `/api/v1/auth/login` | 否 | ✅ | ❌（§9.5） | 统一 401；**响应体含 `csrf_token`**；10 次/分/IP + 账号退避 |
| `GET` | `/api/v1/auth/csrf` | 是 | — | — | 返回 `{csrf_token, expires_in}`；`no-store`；60 次/小时/会话 |
| `POST` | `/api/v1/auth/logout` | 可选 | ✅ | 有会话时 ✅ | 撤销当前会话 + 清 Cookie。**幂等**：无有效会话也返回 204 |
| `GET` | `/api/v1/auth/me` | 是 | — | — | `public_id` / `display_name` / 邮箱（脱敏显示可选） |
| `GET` | `/api/v1/auth/sessions` | 是 | — | — | 本人活跃会话（`id` / `issued_at` / `last_seen_at` / `user_agent`） |
| `DELETE` | `/api/v1/auth/sessions/{id}` | 是 | ✅ | ✅ | 只能撤自己的，别人的 → 404（不 403，避免泄漏 id 存在性） |
| `POST` | `/api/v1/auth/password` | 是 | ✅ | ✅ | 改密（需当前密码）→ 撤销其他会话，当前会话保留 |

> 完整的"哪个接口要什么"以 §9.6 的矩阵为准，本表只是索引；两处若冲突，以 §9.6 为准并修正本表。

**不新增的**：`/auth/forgot-password`、`/auth/reset-password`、`/auth/verify-email` —— 都需要邮件通道，当前没有。**也没有** `/auth/delete-account`（§19）。

**现有接口的变化**：`/api/v1/items/*` **零改动**。它们已通过 `UserContextDep` 取身份，认证接入后自动受保护；CSRF 与 `Origin` 校验在**依赖层**统一施加，不落到每个路由上。

---

## 15. 实施任务拆分（审核通过后才动手）

| 编号 | 任务 | 主要产出 | 依赖 |
|---|---|---|---|
| T1 | 依赖与密码哈希工具 | `argon2-cffi`；`app/core/security.py`：`hash_password` / `verify_password` / `needs_rehash` / `dummy_verify`；**实测单次耗时 + 并发峰值内存**，据此定参并**定下** `AUTH_HASH_CONCURRENCY`（§8.1，实测见 §8.2）；`normalize_email()` / `validate_email_shape()`（规则口径见 §6.4.1）。**配置字段与并发信号量不在 T1，移到 T5**（§8.3，决策 D11） | — |
| T2 | 数据模型 | **2026-10-26 已完成**（revision `af37d9912ee1`，`down_revision=6efff137cb6c`）：`apps/api/app/models/auth_identity.py`（`AuthIdentity`）、`apps/api/app/models/auth_session.py`（`Session`，表 `sessions`）+ 一次迁移建两表（`revoked_reason` 六个取值、`UNIQUE(provider,subject)`、`UNIQUE(token_hash)`、`ck_sessions_revocation_fields_consistent`；含 `upgrade`/`downgrade`）；`upgrade → downgrade -1 → upgrade` 往返与 `alembic check` 均通过；新增 34 项测试（模型契约 14 + 数据库行为 20）。**未做真实双连接并发测试**（D16） | T1 |
| T3 | 会话服务 | **2026-10-26 已完成**：`apps/api/app/services/session_service.py` 的 `issue` / `resolve` / `revoke` / `revoke_others` / `purge_expired` + `tests/test_session_service.py`（58 项）+ 改造后的 `tests/test_session_renewal.py`（6 项，合计 64）。令牌 `secrets.token_bytes(32)` → base64url 43 字符；摘要 `SHA-256(传输形态的字符串)`；四判据与时间比较**全部在 SQL 里**、用数据库 `now()`；五个函数**都不 commit**（D17）。⚠️ **`renew` 包装函数本轮未写**（本轮范围明确排除续期接线）：`renew_last_seen` 已在 `app/services/session_renewal.py` 落地且全绿，由 **T7** 直接调用，不再包一层，勾选状态见 §15.1 | T2 |
| T4 | 认证路由 | `app/api/v1/routes/auth.py` + schemas（`extra="forbid"`，认证路由专用 422 处理器去掉 `input`）+ **`GET /auth/csrf`**；登录/注册响应体带 `csrf_token` | T3 |
| T5 | 统一错误与防枚举 | `InvalidCredentials` / `EmailTaken`（捕获 `IntegrityError` 转 409，整事务回滚）/ `OriginNotAllowed` / `CsrfTokenMissing` / `CsrfTokenInvalid` / `CsrfTokenExpired` / `TooManyAttempts`；登录两条路径的 E1/E2 可测化；**`Settings.auth_hash_concurrency`（默认 4，范围 1–4，启动期校验）+ 密码哈希并发信号量**（§8.3，决策 D11：两者必须同时落地，不得只加配置不接线） | T4 |
| T6 | 限流 | `RateLimiter` 协议 + `MemoryRateLimiter`（滑动窗口 + 退避，**时钟注入**）+ `Depends` 注入 + key 构造集中 | T4 |
| T7 | 身份接入 | **`resolve_user_context` 的签名必须改**：现为 `(session: Session)`，**拿不到 `Request`，因此读不到 Cookie**——不改签名这条任务无法实现。改为可访问 `Request`（如 `(request: Request, session: Session)`），由它取 `Cookie`；Cookie 名按 `COOKIE_NAME_PREFIX` **只认当前环境一个**（§9.1，生产不读无前缀名）；**先会话、后开发身份**（仅"无 Cookie"时回落）；`UserContext` 增可选 `session_id`，会话分支用 `origin=UserOrigin.authenticated`；**进程级 `auth_mode` 保持两值**（`session` 不是进程级事实，它是单请求的身份来源），请求级来源记入 `UserContext.origin`（T7 起出现 `authenticated`），审计日志输出 `identity_source`；**续期必须调用 `session_renewal.renew_last_seen`**（§15.1） | T3, T4 |
| T8 | CSRF 令牌与来源校验 | 令牌生成/校验纯函数（HMAC，key = `token_hash`）；`require_origin` 依赖；`require_csrf` 依赖；按 §9.6 矩阵挂载；**CORS 收敛（强制项）**：把 `apps/api/app/main.py` 的 `allow_headers=["*"]` 改为显式列表（至少 `Content-Type`、`X-CSRF-Token`），`allow_credentials=True` 保留但不得与任何 `*` 通配并存；补 `Vary: Origin` 与 `no-store`（§9.2 现状偏差） | T3, T4 |
| T9 | 审计与日志脱敏 | `redact()` 统一入口（四个头 + 令牌 + 邮箱）；结构化事件；聚合与 401/403 的成因区分只进日志 | T7 |
| T10 | 测试 | 见 §16；含限流、CSRF、矩阵、脱敏四组 | 全部 |

**顺序理由**：T1 先做是因为要先量出哈希的**耗时与并发内存**在目标机器上的实际值（机器的 CPU/内存决定参数），否则参数是拍脑袋的。T7 放后面是为了让认证逻辑先独立可测，再接进现有依赖链 —— 避免一上来就改动 104 项测试都依赖的入口。**T8 的令牌函数是纯函数，实际编码宜在 T4 之前先落地**（`/auth/csrf` 与登录响应都要用到），但**挂载到全局依赖**必须在 T4 的路由稳定之后，这样"谁需要令牌"由矩阵统一决定，而不是散落在各路由里。

### 15.1 T3 的强制验收项：续期采用 A 方案（依赖层条件式 commit）及其失效条件

2026-10-25 裁决：续期的提交放在**解析阶段**，而不是独立短事务。已落地的实现是
`app/services/session_renewal.py::renew_last_seen(session, session_id) -> bool`：

```
rowcount == 1  →  commit()  →  True   →  上层才允许下发 Set-Cookie
rowcount != 1  →  不提交     →  False  →  上层不发 Set-Cookie
```

> **A 方案的失效条件**：解析阶段只允许「续期」这一处写入。
> 若将来新增任何第二个解析期写入（登录失败计数、`last_used_ip`、设备信息回填等），
> 本方案会静默变成「连带提交」，**届时必须改用 B（独立短事务）**。
> 此项须在 T3 的验收清单中逐项核对，不得只写注释。

**T3 必须逐项勾选的验收清单**（少一项就说明 A 的前提已被破坏）：

- [x] 解析阶段（`resolve`）**除续期外没有任何 INSERT/UPDATE/DELETE** —— T3 的 `resolve` 是**纯读**，一个字节都不写。`tests/test_session_service.py::test_resolve_does_not_write_anything` 用三层断言钉死：`last_seen_at` 不变、ORM 的 `new` / `dirty` 为空、`xmin` 系统列不变（任何 UPDATE 都会改它，比逐字段比对更难糊弄）。
- [x] 冒烟断言：解析结束后 `session.dirty` / `session.new` 为空 —— 同上用例。
- [x] `renew_last_seen` 的 **6** 个用例在 T3 之后**仍全绿**；且它们承载会话的临时表已从手写的 **2 列** 改为 `LIKE public.sessions INCLUDING ALL`（列名/类型/NOT NULL/CHECK/唯一约束全部照抄真实表），"临时表与真实 schema 脱节"在结构上不再可能。真实表那半边另由 `test_renew_last_seen_works_against_the_real_table` 覆盖。
- [ ] `session_service.renew` 直接调用 `renew_last_seen`，**没有**第二处 `session.commit()` —— **未成立，但不是缺陷**：T3 范围明确排除续期接线，`session_service` 里既没有 `renew` 也没有任何 `commit()`（D17）。该项由 **T7** 在 `resolve_user_context` 里勾选。
- [x] 提交失败时异常向上抛，调用方不得吞掉后继续发 `Set-Cookie` —— 会话服务全域无 `commit()`，这条纪律因此完全落在 `renew_last_seen` + T7 的调用点上，服务层不会出现第二个提交者。

> 本轮**新增**一条 T7 必须继承的约束：`session_service` 的五个函数都只执行、不提交。注册/登录/改密会往同一个事务里写更多东西（`users`、`auth_identities`、`secret_hash`），
> 服务层一旦自己提交，就把调用方的半成品一起交出去了 —— 那正是 §15.1 警告的"连坐"。见 §18.7 **D17**。

**为什么不做 B（备查）**：B 每个请求额外占一条池连接（现状 `pool_size=5 + max_overflow=5 = 10`，单请求变 2 条，并发 6 就撞上限）；且 `conftest` 把 `DATABASE_URL` 置空，B 在测试里会直接 `RuntimeError`；独立连接是真提交，会让测试的事务回滚隔离失效。

---

## 16. 测试矩阵（对应路线图验收项，v2 重写）

### 16.1 认证与身份

| 路线图验收项 | 测试用例 |
|---|---|
| 未登录不能访问受保护接口 | **分环境**（§13.2）：环境 N / P 无 Cookie → 401；**环境 D 无 Cookie → 200**（有意为之，必须显式断言，避免将来被误改成 401 或反之）；`/health` 始终 200 |
| 篡改 `user_id` / `public_id` 不能跨用户 | 请求体塞 `user_id`/`public_id` → 422（`extra="forbid"`）；A 的会话拿 B 的 `item_id` → 404；A 的会话 `PATCH`/`DELETE` B 的 item → 404 |
| 篡改 Cookie 不能越权 | 随机令牌 / 改一个字符 / 空值 / 长度 42 或 44 / 含 `=` 填充 → 全部 401 且响应体一致 |
| 令牌四种失效 | 空闲过期 / 绝对过期 / 退出撤销 / 改密撤销 → 均 401；**日志中的成因不同、响应中相同** |
| 登录有测试 | 正确凭据 → 200 + `Set-Cookie`（`HttpOnly` 断言用 `Set-Cookie` 原文，客户端读不到）+ 响应体含 `csrf_token`；错误密码 → 401；不存在邮箱 → 与错误密码**除 `request_id` 外逐字段相等**（断言写法与排除项见 §10.5，**不要写"逐字节相同"** —— 那必然红灯） |
| 退出有测试 | 退出后同一 Cookie 再请求 → 401；重复退出 → 204（幂等）；**无会话退出 → 204 且不需要 CSRF** |
| 过期/撤销有测试 | 改密后其他会话 401、当前会话 200；`DELETE /auth/sessions/{id}` 只能撤自己的；撤别人的 → 404 |
| 会话固定 | 登录前手工塞一个 Cookie → 登录后返回的是**不同**令牌；登录流程不读取任何客户端提供的会话标识 |
| 密码不落日志 | `caplog` 全量抓取，断言不含明文密码、不含令牌原文、不含 `csrf_token` 值 |
| 开发快捷方式不在生产生效 | `Settings(app_env="production", dev_user_enabled=True)` → `ValueError`；且该情形下**进程根本没起来**，不存在"请求级兜底" |

### 16.2 CSRF 与来源

| 场景 | 断言 |
|---|---|
| 写请求缺 `Origin` | 403 `origin_not_allowed` |
| `Origin` 在白名单外（含同站子域） | 403 `origin_not_allowed` |
| 有会话、写请求缺 `X-CSRF-Token` | 403 `csrf_token_missing` |
| 令牌结构损坏（少一段、非 base64url、长度不符） | 403 `csrf_token_invalid` |
| 令牌签名不符（拿别的会话的令牌） | 403 `csrf_token_invalid` |
| 令牌超过 12h（假时钟） | 403 `csrf_token_expired` |
| 用 A 的令牌 + B 的 Cookie | 403 `csrf_token_invalid` |
| 只带令牌、不带 Cookie | 401（**不是** 403，也不是 200） |
| 令牌放查询参数而非头 | 服务端不读取（写请求仍 403 `csrf_token_missing`） |
| `GET /auth/csrf` 无会话 | 401 |
| `GET /auth/csrf` 有会话 | 200，`Cache-Control: no-store`，`Vary: Origin` 存在；连续两次调用返回**不同**令牌但**都有效**（多标签页前提） |
| 登录/注册不带 CSRF 令牌 | 成功（这是设计，不是漏洞），但缺 `Origin` → 403 |
| `Content-Type: text/plain` 的登录请求 | 415 或 422（明确拒绝非 JSON），不执行认证逻辑 |
| 401 与 403 的先后 | 无会话 + 无令牌 → 401；有会话 + 无令牌 → 403 |

### 16.3 滑动续期（§7.2 的逐条验收）

| 场景 | 断言 |
|---|---|
| 5 分钟内连发 10 个请求 | `last_seen_at` **只变一次**；`Set-Cookie` **只出现一次** |
| 超过 5 分钟再发请求 | `last_seen_at` 前移，且**该响应**带 `Set-Cookie`，`Max-Age=604800` |
| 条件更新未命中（`rowcount=0`） | **一定没有** `Set-Cookie`（这是"两个时钟同步"的核心断言） |
| 会话临近绝对过期（假时钟设到第 29.5 天） | `Max-Age ≈ 43200`（半天），而不是 604800 |
| CSRF 校验失败的写请求 | 不续期（`last_seen_at` 不变、无 `Set-Cookie`） |
| 401 请求 | 不续期，且带清除 Cookie |
| 并发 6 个请求（线程或 `asyncio.gather`） | `last_seen_at` 最多前移一次；无死锁；无 500 |
| 撤销与续期并发 | 撤销后 `rowcount=0`，会话不再续期 |

### 16.4 限流（§11.4）

见 §11.4 的表格，用例一一对应；全部用**假时钟**，测试里不出现 `sleep`。

### 16.5 其他

| 项 | 断言 |
|---|---|
| 422 不回显输入 | `{"password":"short"}` → 响应全文不含 `short` |
| CORS | 预检请求（`OPTIONS`）对白名单外来源不返回 `Access-Control-Allow-Origin`；带凭据时不返回 `*` |
| 迁移往返 | ✅ **T2 已验证**（2026-10-26）：`alembic upgrade head` → `downgrade -1` → `upgrade head` 均成功，且 `users` / `items` 的结构指纹在往返前后逐字节相同（列、类型、可空、默认、约束、索引） |
| 现有测试 | 全部保持通过。T2 完成时基线为 **214 项**（T1 的 180 项 + T2 新增 34 项：模型契约 14、数据库行为 20；同时 `test_model_registry` 由 5 项扩到 19 项） |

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
| 配置项 | ✅ 新增 3 个**有默认值**的项：`SESSION_IDLE_TIMEOUT`(7d) / `SESSION_ABSOLUTE_TIMEOUT`(30d) / `AUTH_HASH_CONCURRENCY`(4)；`COOKIE_SECURE` / `COOKIE_NAME_PREFIX` 沿用 D7 的规划。⚠️ `AUTH_HASH_CONCURRENCY` 的字段**当前尚未存在**，按 D11 于 T5 与信号量一起落地（§8.3） | **不新增必须人工填写的密钥**（CSRF 令牌复用会话令牌哈希作 key），因此现有 `.env` 无需修改即可启动 |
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
| D4 | 密码策略 | **≥12 字符**，不强制大小写/符号组合（NIST 基线）；拒绝常见弱口令与"与邮箱相同" | 低（一个校验函数） |
| D5 | 注册后是否自动登录 | **自动登录**（直接下发会话 Cookie） | 低 |
| D6 | 设备管理页面 | 本阶段**只做后端接口**（`GET/DELETE /auth/sessions`），UI 留到 Phase 5 | 低 |
| D7 | 生产域名与 HTTPS | **暂不部署生产**。`COOKIE_SECURE` / `COOKIE_NAME_PREFIX` 做成配置项：开发（`http://localhost`）用 `wm_session` + 非 `Secure`；上线时切 `__Host-wm_session` + `Secure` | 低（配置位已预留，见 §9.1） |

> D7 的隐含结论：Phase 3 交付物只在 `localhost` 验证，**不能**把它当成"已在公网安全运行"。真正上线前必须补：固定域名、TLS 证书、`COOKIE_SECURE=true`、CORS 白名单换真实域名、限流从进程内换 Redis（多实例）。这些已写进 §19 与本表，不会被遗忘。

### 18.3 开放注册带来的三条额外要求（D1 的直接后果）

1. **注册必须比登录更严地限流**（5 次/小时/IP）：登录爆破只害一个账号，批量注册会灌爆 `users` 表。
2. **邮箱规范化必须是唯一入口**：`normalize_email()` = `strip().lower()`，注册、登录、改密三处都走它，否则 `A@x.com` 与 `a@x.com` 会绕过唯一约束变成两个账号。
3. **唯一冲突要映射成业务错误而不是 500**：`uq_auth_identities_provider_subject` 触发的 `IntegrityError` 必须在服务层捕获并转 `409 email_taken`；**不能**先 `SELECT` 再 `INSERT`（并发下会双写成功，靠数据库约束兜底才是对的）。

### 18.4 2026-10-25 第二轮裁决（D8、D9）

| # | 决策 | 结论 | 对实现的影响 |
|---|---|---|---|
| **D8** | 滑动续期的事务边界 | **A：依赖层条件式 commit**（`rowcount==1` 才 `commit()`），**不采用**独立短事务（B） | 已落地 `app/services/session_renewal.py::renew_last_seen` + **6** 个用例；T3 必须复用，失效条件与逐项验收清单见 **§15.1** |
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
**第四项是真正的冲突，未裁决**。

| # | 决策 | 结论 | 影响 / 原文位置 |
|---|---|---|---|
| **D17** | 会话服务是否拥有事务边界 | **不拥有**：`issue` / `resolve` / `revoke` / `revoke_others` / `purge_expired` **五个函数都不 `commit()`** | 与 `ItemRepository`（写方法内部 commit）**刻意相反**：会话写入永远与别的东西同属一个工作单元（注册要同时建 `users` + `auth_identities` + `sessions`；改密要同时写 `secret_hash` 并撤销其它会话）。服务层自己提交会把调用方尚未写完的半成品一起交出去 —— 正是 §15.1 那个"连坐"。反过来"忘了 commit"不会静默：解析侧查不到刚签发的会话，登录测试立刻红 |
| **D18** | `user_agent` 的截断语义（§6.3 只写了"截断存储"） | **按字符截断到 255**、去首尾空白、空串归一为 `NULL`、**超长不拒绝** | 列是 `VARCHAR(255)`，PostgreSQL 按字符计长：按字节截会让中文 UA 在 85 个字符左右就被砍掉，白扔一半空间。截断而非拒绝，是因为 UA 完全由客户端控制 —— 为它返回 400 等于让任何人用一个超长 UA 把别人挡在门外 |
| **D19** | `purge_expired` 的保留期 **N**（§7.4 只写了"超绝对期 N 天后"） | **N 仍未定 → 不设默认值**，实现为必填参数 `retention_days` | 给默认值就等于在一行常量里替产品定策略，而且以后没人会回来核对它。删除判据只有一条 `absolute_expires_at <= now() - N 天`：绝对到期是不可挽回的硬上限，越过它的行**不可能**再通过 §7.1 的四判据，因此这条 DELETE 删不掉活会话。空闲过期与"已撤销但未到绝对期"都**不**构成删除理由 |
| **D20** | §7.2「读到存在但已过期的行时，best-effort 写 `revoked_at` + `revoked_reason`」与 §15.1 A 方案的冲突 | ⚠️ **未裁决**。T3 的取法：`resolve` **纯读**，一个字都不写 | 两者不能同时成立 —— 在 `resolve` 里写 `revoked_at`，`renew_last_seen` 的 `commit()` 会把这一行一起提交，A 方案的边界当场失效。A 方案是后拍板且更严的一条（它决定 `commit()` 放在哪里），所以 T3 按 A 走。**T7 接线前必须二选一**：① 把过期收尾移出解析阶段（交给 `purge_expired` 或一个独立的收尾步骤）；② 整体改用 B（独立短事务）。过期原因 `idle_expired` / `absolute_expired` 的写入路径依赖这个决定（§6.3 末段） |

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
| §18 **D20**（§7.2 过期收尾 vs §15.1 A 方案） | ⚠️ **未裁决，但不阻塞 T3**：T3 的 `resolve` 取"纯读"，与更严的 A 方案一致。**T7 接线前必须二选一**，见 **§18.7** |
| T3（会话服务） | ✅ **已完成**：`app/services/session_service.py`（`issue` / `resolve` / `revoke` / `revoke_others` / `purge_expired`）+ `tests/test_session_service.py`。令牌 43 字符 base64url、库里只存 32 字节 `SHA-256`、四判据在 SQL 里、`resolve` 纯读不续期。⚠️ **`renew` 包装函数按本轮范围未写**，由 T7 直接调用 `renew_last_seen`（§15.1 勾选状态已更新） |

**下一步**：按 §15 的 T1 → T10 顺序实施，每个任务完成后跑全量测试（当前基线 **272 项** = 214 + 58）并**单独提交**，不推送。T3 的实现是一笔独立提交。**T4 可以开工**，但 T7 接线前必须先裁决 **D20** —— 那是唯一一处"文档两节互相矛盾"的地方。

**仍阻塞 T7、但不阻塞 T4 的事项**：**D20**。它决定"过期的会话由谁写成 `revoked_at`"，以及 T7 的 `resolve_user_context` 里能不能有第二个写入。
