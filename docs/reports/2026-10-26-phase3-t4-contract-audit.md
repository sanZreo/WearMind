# Phase 3 / T4：代码与设计文档契约的一致性审核（Round 16）

- 日期：2026-10-26
- 类型：**只读核对**（唯一写入：设计文档 §20 的 T4 状态行）
- 审核对象：T4 的四个新增文件（工作区，19:07 创建，未提交）
- 对照基准：`docs/design/phase3-auth-design.md`（161329 字节，Round 15 修订后）的 D-A~D-H

## 1. 基线

| 项 | 实测值 |
|---|---|
| 分支 | `main` |
| HEAD | `2990624491a3969da6fba80b445f6c6a9a2d320c`（`2990624`，未变） |
| ahead / behind | 16 / 0（`origin/main = d6d9e98`） |
| 暂存区 | 空 |
| 设计文档 | 161329 字节 → 修 §20 后 **161576** 字节（+247） |
| pytest | **321 passed**，exit 0（`apps/api` 下运行） |
| ruff | `All checks passed!`，exit 0 |

> 注：本轮 `wc -l` 为 1517 行；审核方记录为 1132 行。字节数逐字节一致，说明是同一文件，行数差异来自计数口径（文件为 CRLF，`wc -l` 与部分编辑器/工具的换行计数不同）。本轮不作改动。

## 2. 代码 vs 文档契约逐条核对

| 裁决 | 文档要求 | 代码事实 | 结论 | 证据 |
|---|---|---|---|---|
| **D-A** | T4 的注册/登录响应**只有** `{ user }`，无 `csrf_token`；`user` 仅 `public_id` + `display_name` | `AuthResponse` 只有 `user: UserOut`；`UserOut` 只有两个字段；无令牌字段 | **符合** | `app/api/v1/schemas/auth.py:98-106`、`:86-95`；测试 `test_auth_api.py:125-126`（`set(body) == {"user"}`、`set(body["user"]) == {"public_id","display_name"}`）、`:130`（序列化结果不含 `csrf`）、`:464-465` |
| **D-B** | 路由不提交；`auth_service` 是**唯一**提交点；构件级不提交；冲突先回滚再转换 | 路由 0 处 `commit`/`rollback`；`register` 成功路径仅 `db.commit()` 一次、`IntegrityError` 分支先 `db.rollback()`；`login` 一次 `commit()`；`session_service` 无提交；`session_renewal` 仅 `rowcount==1` 时提交（D8 例外） | **符合** | `routes/auth.py`（grep `commit\|rollback` 无匹配）；`auth_service.py:132`（rollback）、`:147`、`:197`（commit）；`session_service.py:9`（docstring 声明，代码无 commit）；`session_renewal.py:76` |
| **D-C** | `display_name` ≤64、空串归一 `null`、未提供即 `null`；**schema 与 service 两层**都要看 | **schema**：`MAX_DISPLAY_NAME_LENGTH=64` + `Field(max_length=64)`；`mode="before"` 先 strip 再判长度，空白串 → `None`；默认 `None`。**service**：`normalize_display_name()` 再收一次（同样 strip → `None`）；**不做长度校验**（由 schema 与 DB `VARCHAR(64)` 承担） | **符合**（长度归属符合 D27；服务层无长度校验列为偏离 3） | `schemas/auth.py:24`、`:35-38`、`:55-68`；`auth_service.py:116`、`:208-217`；测试 `:194-206`（归一与显式 null）、`:209-225`（schema 层直接构造）、`:312-313`（65 字符 → 422） |
| **D-D** | T4 **不应有** CSRF 相关代码（令牌生成/校验、`GET /auth/csrf` 均归 T8a） | 全 `apps/api/app/` 内 `csrf` 仅出现在注释与 docstring，**无任何实现**：无 `X-CSRF-Token` 读取、无 HMAC、无 `/auth/csrf` 路由 | **符合** | `grep -rn "csrf\|X-CSRF" apps/api/app/` → 5 处，全部为 `routes/auth.py:4,75`、`schemas/auth.py:5,101`、`router.py:5` 的说明性文字 |
| **D-E** | 不适用（会话列表归 T7） | 无 `/auth/sessions` 路由 | **符合（不适用）** | `routes/auth.py` 仅两个端点（`:68`、`:104`） |
| **D-F** | Cookie 名由 `cookie_secure` **单字段**派生；生产守卫在 `Settings` **构造期**失败；固定属性只在一处 | `session_cookie_name(secure=...)` 单参派生；`set_session_cookie` 内 `secure = get_settings().cookie_secure`，`httponly=True` / `path="/"` / `samesite="lax"` / 无 `domain` / 无 `expires` 全固定；`_guard_cookie_security` 为 `model_validator(mode="after")` → `ValueError` | **符合**（`Max-Age` 取 `issued_at` 而非 `now` 列为偏离 1） | `api/cookies.py:38-44`、`:58-74`；`core/config.py:67`、`:136-147`；测试 `test_config.py` +3 项 |
| **D-G** | `SESSION_IDLE_TIMEOUT` / `SESSION_ABSOLUTE_TIMEOUT` **当前不应存在** | `app/` 与 `tests/` 下 grep 两名称与蛇形变体：**0 匹配**；超时仍为 `session_service` 模块常量 | **符合** | `grep -rn "SESSION_IDLE\|SESSION_ABSOLUTE\|session_idle_timeout\|session_absolute_timeout" apps/api/app/ apps/api/tests/` → 无输出 |
| **D-H** | Origin 校验**只对** `register`/`login` 生效；白名单取自 `cors_origin_list`；缺失/不在 → 403 `origin_not_allowed` | `require_origin` 只挂在两个路由的 `dependencies`；白名单 `get_settings().cors_origin_list`（与 CORS 同源）；`not origin or origin not in list` → 403 `origin_not_allowed`；不 trim、不改大小写、不特判 `null` | **符合** | `routes/auth.py:45-61`、`:85`、`:119`；`items.py` 无 `origin`/`csrf` 依赖（grep 无匹配）；测试 `:334-343`（含"被拦下的请求不得产生任何写入"）、`:346-354`（外来源/`null`/空串）、`:357` |

**结论：8 条中 8 条符合，0 条明确违反；另有 3 项低/中严重度偏离（实现细节与文档字面或注释承诺不一致），均待人工裁决。**

> 之所以要单独做这张表：321 项测试通过只证明"行为符合测试的期望"，不证明"实现符合设计意图"。本轮确实发现了测试没覆盖的两处（偏离 1、2）。

## 3. §20 T4 行的修改

唯一写入。前后对比：

```diff
-| T4（注册与登录路由） | ⬜ **未启动，范围已定**：只做 `POST /auth/register`、`POST /auth/login`（+ 最小 `Origin`）；不含 `/auth/csrf`、不含 `csrf_token`、不含 CSRF 校验/限流/哈希信号量。**范围确定 ≠ 获准开工**，仍按下方准入规则单独判定 |
+| T4（注册与登录路由） | ⚠️ **代码已写、未提交、未获提交授权**：四个产出文件存在于工作区（19:07），321 项测试通过；**Round 16 已完成 D-A～D-H 逐条契约核对**（结论见审核报告：5 条符合、3 项低严重度偏离待人工确认），但**尚无人工复核、未 `commit`、未 `push`**。范围仍为 `POST /auth/register` + `POST /auth/login`（+ 最小 `Origin`）。**代码存在与自动化核对通过均不等同于已验收，也不等于获准进入 T5**；对照见 §18.9 |
```

未写"已完成"、未写"已获准开工"、未写"已验收"。

> 与审核方给的模板有一处措辞差异：模板写"契约一致性尚未审核"，但本轮**就是**在做这件事且已得出结论。若按模板写"尚未审核"，会让下一个读者误以为无人核对过。故改为"核对已完成、但**尚无人工复核**"，三个事实（代码已写/未提交/未授权、四文件+321 通过、尚待人工确认）全部保留。

## 4. 偏离清单（按严重度）

### 偏离 1（中）`Max-Age` 用 `issued_at` 计算，注释承诺的"续期时收缩"无法兑现

- 位置：`apps/api/app/api/cookies.py:47-55`
- 文档：§9.1 属性表写 `Max-Age` 来自 `min(7 天, absolute_expires_at - now)`。
- 代码：`remaining = int((issued.absolute_expires_at - issued.issued_at).total_seconds())`，用 **`issued_at`** 而非 `now`。
- 现状影响：**当前无影响**。`issued_at` 与 `now()` 取自同一条 `INSERT … RETURNING`，签发瞬间差值恒为 30 天，`min(604800, 2592000)` 恒为 `604800`，与文档一致。
- 潜在影响：该函数 docstring 明确写着"写成 `min(...)` 是给 T7 的续期路径用的：当绝对期只剩 2 天时，续期不得再发一个 7 天有效期的 Cookie"。但按 `issued_at` 计算，**无论何时调用都得到 30 天** → 这条承诺在 T7 续期场景下**不可能成立**，`min` 退化为常量。若 T7 直接复用本函数，会在绝对期只剩数天时仍下发 7 天 Cookie，出现"Cookie 比会话活得久"。
- 建议（不本轮实施）：改为接收 `now` 参数，或以 `absolute_expires_at - utcnow()` 计算；并补一条"绝对期只剩 2 天时 `max_age <= 2 天秒数`"的测试。归 **T7** 落地前必须处理。

### 偏离 2（低）`issue()` 不在 `try` 内，其失败不会触发 `rollback()`

- 位置：`apps/api/app/services/auth_service.py:117-147`
- 文档：D23/§6.4「任一步失败（含唯一约束冲突）**先 `rollback()`**」。
- 代码：`try` 块只包住 `users` 与 `auth_identities` 的插入；第 146 行 `issue(db, ...)` 在 `try` 之外。若签发会话时抛 `IntegrityError`（`sessions.token_hash` UNIQUE 撞车，32 字节随机值，概率可忽略），`register` 不会显式回滚。
- 现状影响：**数据不会脏** —— 此时尚未 `commit()`，FastAPI 依赖在请求结束时关闭 Session，未提交事务被丢弃。差别只在于"谁负责回滚"与文档表述不一致。
- 建议：把 `issue()` 一并纳入 `try`，或在文档里把"任一步"限定为"插入阶段的两步"。二选一，属表述精度问题。

### 偏离 3（低）服务层不校验 `display_name` 长度

- 位置：`apps/api/app/services/auth_service.py:208-217`
- 文档：D27「最大长度为 64 个字符」，长度校验归属 Pydantic schema。
- 代码：`normalize_display_name()` 只做 strip 归一，**不判长度**。经路由调用时 schema 已拦（65 字符 → 422，测试 `:312`）；但脚本/内部工具直接调用 `register(display_name="x"*100)` 会走到 DB，由 `VARCHAR(64)` 抛 `StringDataRightTruncation`（500，而非 422）。
- 判断：**不构成 D27 违反**（长度归属本来就是 schema），属纵深不足。与 `validate_email_shape` 那种"纯函数必须自身完整"的要求不同——文档没有对 `display_name` 提出同样的自洽要求。
- 建议：要么在函数里加一行 `if len(stripped) > MAX_DISPLAY_NAME_LENGTH: raise ValueError`，要么在文档里明确"该字段的长度只在 schema 层保证"。归 T5 或提交前修。

### 提示（不计入偏离）

`require_origin` 是同步函数，FastAPI 会放到线程池执行，每个写请求多一次线程切换。非契约问题，与 T8a 抽取时一并考虑是否改 `async def`。

## 5. 其他发现的文档不一致（只报告，不修改）

| # | 位置 | 现象 | 建议 |
|---|---|---|---|
| 1 | §9.1 属性表 vs `cookies.py:54` | 文档写 `- now`，代码用 `- issued_at` | 见偏离 1，随 T7 一起收口 |
| 2 | §20 T8a/T8b 行 | 写"⬜ 未启动"，与事实一致（确未启动） | 无需改 |
| 3 | 设计文档行数记录 | 审核方 1132 行 / 本轮 `wc -l` 1517 行 | 口径差异（CRLF），建议以后统一用字节数核对 |
| 4 | §15 T4 行"产出"清单 | 与工作区四文件逐一对应（路由/schema/service + `cookies.py` 未在该行列出） | `cookies.py` 属 §9.1 的"唯一构造入口"，§15 T4 行未点名；是否补一句由你定 |

## 6. 声明

- 本轮**未修改**任何 `.py`、测试、配置、迁移、依赖；T4 四文件 mtime 仍为 `19:07:11`（`schemas/auth.py` 为 `19:07:47`）。
- 唯一写入：`docs/design/phase3-auth-design.md` 的 §20 T4 行（+247 字节）。
- 运行了 `pytest`（321 passed，exit 0）与 `ruff check`（exit 0），均为只读验证。
- **未 `commit`、未 `push`**，暂存区为空。
- 未开始 T5。
