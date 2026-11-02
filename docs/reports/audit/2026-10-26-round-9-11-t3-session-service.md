# 独立审核报告 · ROUND 9–11（T3 会话服务 + P-1 裁决）

| 项 | 值 |
|---|---|
| **结论** | **Approve with changes** |
| 审核时间 | 2026-10-26 16:20 (GMT+8) |
| 审核对象 | `2990624`（T3 会话服务）+ 工作区未提交的设计文档改动（P-1 收口） |
| 审核时 HEAD | `2990624491a3969da6fba80b445f6c6a9a2d320c` |
| origin/main | `d6d9e98`（ahead 17，**未推送**） |
| state.txt | ROUND=11，`STATUS=ready`，写于 16:14:25 |
| 审核方式 | 只读。文件系统审查 + pytest/ruff 实跑 + reflog 时间线重建 |

---

## 一、结论摘要

| 严重度 | 数量 | 是否阻塞 |
|---|---|---|
| Blocker | 0 | — |
| High | 1 | **是**（报告未落盘） |
| Medium | 2 | 否 |
| Low | 2 | 否 |

T3 会话服务的实现**质量很高**，可进入 T4；但本轮存在**流程问题**需要修正。

---

## 二、重大发现：仓库已被 `git gc` 打包

**这是本次审核最重要的方法学发现。**

### 现象

`.git/objects/` 下**已无任何 loose object**：

```
.git/objects/
├── info/
└── pack/
    ├── pack-5da38d6f...pack   (58 KB)
    ├── pack-7baf7b60...pack   (427 KB)
    ├── multi-pack-index
    └── *.idx / *.rev / *.mtimes
```

时间戳显示打包发生在 **2026-10-26 14:16:38–39**，正好是 `2990624` 提交之后。

### 影响

| 影响 | 说明 |
|---|---|
| **审核方取证方式必须升级** | 我此前一直用「解压 loose object」读取 commit/tree/blob。gc 之后所有对象都在 packfile 内（含 delta 压缩），该方法**彻底失效** |
| 历史仍安全 | `git gc` 是**非破坏性**操作，不改写历史、不改 SHA。`origin/main` 保持 `d6d9e98`，本地 ahead 17 |
| 但**无法再逐提交核对变更清单** | 本次只能依赖 reflog 时间线 + 工作区现状做审查 |

**这不是 WorkBuddy 的违规操作**（gc 由 git 自动或手动触发，属正常维护），但它让审核方的历史取证能力受限。**后续审核必须以工作区 + 测试结果为主要证据来源。**

---

## 三、通过项（实测证据）

### 3.1 T3 会话服务（`2990624`）

| 检查点 | 证据 | 判定 |
|---|---|---|
| 文件存在 | `apps/api/app/services/session_service.py`（459 行） | ✅ |
| 五个要求函数齐全 | `issue`(L194) / `resolve`(L246) / `revoke`(L306) / `revoke_others`(L336) / `purge_expired`(L381) | ✅ |
| 令牌生成 | `secrets.token_bytes(32)` → base64url 去填充，43 字符 | ✅ 用 `secrets` 非 `random` |
| 令牌存储 | `SHA-256(raw_token)` 32 字节，**非 Argon2** | ✅ 正确（256-bit 随机值不需慢哈希） |
| **不宽容解析** | `is_well_formed_token` 不 trim、不补 padding、不纠大小写 | ✅ 论证正确：每次宽容都扩大等价令牌集 |
| **四判据写在 SQL 里** | `revoked_at IS NULL` + `absolute_expires_at > now()` + `last_seen_at > now()-7d` | ✅ 避免"查到了但漏判分支" |
| **时间全由数据库决定** | `func.now()`，不接受调用方传 `datetime` | ✅ 消除双时钟漂移 |
| **`issue` 不 commit** | docstring 明确，符合 A 方案 | ✅ |
| **`revoke` 条件更新** | WHERE 含 `revoked_at IS NULL`，并发下只有 1 个 `rowcount==1` | ✅ 保留第一次撤销原因 |
| **`revoke` 必填 `user_id`** | 归属写进 WHERE，拿别人 session_id 命中 0 行 | ✅ 防枚举与越权 |
| 失败不区分原因 | 格式错/查不到/已撤销/已过期对外同一结果 | ✅ 防探测 |
| 用户存在性不单独查 | 依赖 `NOT NULL` 外键 + `ON DELETE CASCADE` | ✅ 论证正确 |

### 3.2 全局基线

| 项 | 实测 |
|---|---|
| pytest | **272 passed in 14.58s**，exit 0（较上次 214 +58） |
| `ruff check apps/api` | **All checks passed!** |
| 迁移文件 | 仍 2 个（`6efff137cb6c`、`af37d9912ee1`），**T3 未建新迁移**（符合要求） |
| `session_renewal.py` 仍独立 | ✅ 未被并入 session_service |

### 3.3 提交时间线（从 reflog 重建）

| 时间 | 提交 | 说明 |
|---|---|---|
| 10-26 13:30:44 | `50d050d` | 邮箱功能（ROUND 8） |
| 10-26 13:58:39 | `95c4edf` | T2 模型（已审） |
| 10-26 14:16:37 | `2990624` | **T3 会话服务** |
| 10-26 14:16:38 | — | **git gc 打包** |
| 10-26 16:14:25 | — | `state.txt` 更新为 ROUND 11 |

---

## 四、问题清单

### Blocker

无。

### High-1　本轮验收报告未落盘

- **现象**：`state.txt` 的 `REPORT=` 字段写的是
  `（本轮报告随对话给出，未落盘；未跟踪报告仍为 10 份 + docs/reports/audit/）`
- **这是对协议的偏离**：`PROTOCOL.md` 规定 `REPORT=<本轮验收报告路径，没有则 none>`。
  写成一段解释性中文，格式上不合法
- **实质影响**：T3 是安全关键模块（会话签发/解析/撤销），**没有书面的验收记录**，
  将来无法追溯"当时是如何验证的"
- **最小修复**：补写 `docs/reports/2026-10-26-phase3-t3-session-service.md`，
  并把 `state.txt` 的 `REPORT` 改为该路径
- **不阻塞代码质量**，但阻塞审计链完整性

### Medium-1　ROUND 9/10 的审核被跳过

- **现象**：`state.txt` 直接从 ROUND 8 跳到 ROUND 11。ROUND 9（T3 实现）与
  ROUND 10（P-1 裁决讨论）**从未请求审核**
- **风险**：T3 已经落地 58 个新测试、进入 ROUND 11，而**审核方第一次看到它是在 P-1 收口之后**
- **建议**：明确约定「每个含代码改动的轮次都必须请求审核」。纯讨论轮（如 P-1 裁决）可以合并

### Medium-2　`state.txt` 的 `SCOPE` 声称"未提交"，但历史显示已有提交

- **现象**：`SCOPE` 写「未改代码/测试/迁移，未提交未推送」
- **核实**：ROUND 11 本身确实只改 Markdown（P-1 文档收口），此描述**准确**
- **但**：`2990624`（T3 代码）在 14:16:37 就已提交，`state.txt` 却把它笼统归入 ROUND 11 之前
- **影响**：低。仅记录，供后续区分"文档轮"与"代码轮"

### Low-1　`.env` 密码仍为 4 位

- 上轮已提，未处理。属环境配置，需用户决定

### Low-2　未跟踪报告累积到 10 份

- `docs/reports/` 下 10 份验收报告未入库 + `docs/reports/audit/` 3 份审核报告（我创建的，也未提交）

---

## 五、P-1 裁决的内容（设计文档改动）

`state.txt` 描述：把 `session_service.renew` 包装从 T3 移至 T7；
§15.1 拆分 T3 三条 `[x]` + T7 五条 `[ ]`；§18 D8 归属；§20 新增 P-1 与 T4「未启动」行。

**待核实项**：因 gc 后无法读取该提交的 tree 差异，**本次未能逐行核对文档改动内容**。
建议 WorkBuddy 在下一轮报告中附上该文档的 diff 摘要。

---

## 六、审核方自身的取证能力说明

本次审核遇到两个技术障碍，均已记录：

1. **PowerShell 解析 git 对象反复失败** —— 已改用 Python 的 `zlib` 方案，更稳定
2. **gc 后 loose object 消失** —— 自写的 packfile 解析器存在 bug（增量 delta 处理），未能完成

**结论**：本次无法提供「逐提交的变更文件清单」这一层证据。所有代码判定基于**工作区当前内容**（gc 不影响工作区），测试结果基于实跑。

---

## 七、进度与下一轮

### Phase 3 完成度

| 编号 | 任务 | 状态 |
|---|---|---|
| T1 | 密码哈希 + 邮箱工具 | ✅ 通过 |
| T2 | 数据模型 + 迁移 | ✅ 通过 |
| T3 | 会话服务 | ✅ **实现通过**（报告待补） |
| T4 | 认证路由 | ⬜ 未启动（§20 已标注） |
| T5 | 统一错误与防枚举 | ⬜ |
| T6 | 限流 | ⬜ |
| T7 | 身份接入（含 `renew` 包装、Cookie 名、`resolve_user_context` 签名） | ⬜ |
| T8 | CSRF 与 CORS | ⬜ |
| T9 | 审计与日志脱敏 | ⬜ |
| T10 | 测试矩阵 | ⬜ |

### 下一轮提示词

详见 `.workbuddy/handoff/review.md`。要点：

1. **先补 T3 验收报告**（High-1），并修正 `state.txt` 的 `REPORT` 字段格式
2. 再启动 T4 认证路由
3. 明确「含代码改动的轮次必须请求审核」

---

## 八、审核边界声明

- 未修改任何项目文件；唯一写入为本报告与 `.workbuddy/handoff/review.md`。
- 未执行 commit / push / rebase / amend / gc。
- **未逐行核对 `2990624` 的 tree 差异**（原因见 §六），标注为「未验证」。
- 未回显任何 `.env` / 密码 / 令牌的真实值。
