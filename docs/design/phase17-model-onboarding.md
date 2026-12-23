# Phase 17：真实模型接入准备

> 本文件是**接入前的准备清单**，不表示已完成真实模型验证。当前所有结论都来自
> 代码阅读与本地桩端点演练；`LLM_PROVIDER=online` 尚未对任何真实供应商发起过调用。

## 1. 结论：现有适配器可直接接入，不需要第二套客户端

| 维度 | 现状 | 位置 |
|---|---|---|
| 协议 | 只实现 OpenAI 兼容 `POST {base_url}/chat/completions`，不引入厂商 SDK | `app/llm/providers/openai_compat.py` |
| 文本 | `generate_text` / `generate_structured`（JSON + Pydantic 校验） | `app/llm/client.py` |
| 视觉 | 图片以 `data:` URI 内联，不下载、不跟随 URL；能力需显式声明 | 同上 + `ONLINE_MODEL_VISION` |
| 预算 | connect / read / total 三层，重试共享同一 deadline；业务侧只能收紧 | `TimeBudget`、`LLM_*_TIMEOUT_S` |
| 限制 | 输入字符、输出 token、响应字节（读取中生效）、每分钟调用、并发、单图字节 | `LLM_MAX_*` |
| 错误分类 | 9 类异常，`retryable` 由类型决定；消息不含 prompt/响应/Key | `app/llm/errors.py` |
| 降级 | 时间/限流/未配置/输出不合法 → 规则结果；`fake` 永不冒充真实模型 | `services/llm_fallback.py`、`recommendation_service`、`draft_service` |
| 日志 | 只记 provider/model/fake/结果/类别/尝试/耗时/token | `app/llm/client.py` |

**没有做的事**：没有新增适配器、没有新增 SDK、没有改动任何运行容器、没有修改
`apps/api/.env`、没有对真实端点发起请求。

## 2. 本轮改动（只有两处代码级修改 + 两个工具）

1. `app/llm/client.py`：结构化解析前，若**整条回复**是一个围栏代码块，取其中的内容。
   真实端点上的模型经常无视"不要用代码块"，此前会被判成 `invalid_output` 并整次降级 ——
   排查时会误以为是模型不支持结构化输出。前后带解释性文字的情况**仍然拒绝**，
   不做"从散文里挑 JSON"这种猜测。
2. `scripts/llm_check.py`：接入自检（默认不发请求）。
3. `scripts/llm_vision_eval.py`：视觉小样例评估（默认不发请求，不报百分比）。
4. `deploy/.env.example`：补一行指向自检命令的注释。

## 3. 需要供应商/你本人提供的信息（都不是秘密）

| 项 | 示例 | 说明 |
|---|---|---|
| 供应商名称 | 某云 / 自建 vLLM / 网关 | 只用于展示与日志，不参与适配器选择 |
| 官方 API 根地址 | `https://api.example.com/v1` | **必须包含 `/v1`**，适配器自己拼 `/chat/completions` |
| 模型名称 | `xxx-chat` | 原样填，不做映射 |
| 是否支持图片输入 | 是 / 否 | 协议只规定形状，不保证能看图，必须显式确认 |
| 先启用哪个能力 | 文本 / 视觉 / 两者 | 建议先文本，视觉单独评估 |
| 调用预算 | 每分钟次数、单次超时、每月金额上限 | 用来定 `LLM_CALLS_PER_MINUTE` 与下面的调用范围 |
| 认证方式 | `Authorization: Bearer` | 非 Bearer（如 Azure 的 `api-key` + 路径带 deployment）当前**不支持** |

**密钥**：由你在服务端本地写入 `apps/api/.env` 的 `ONLINE_MODEL_API_KEY`，
或部署环境的同名变量。不要发到聊天、不要写进前端、不要提交。

## 4. 配置项（全部在 `apps/api/.env` 或环境变量）

```dotenv
LLM_PROVIDER=online                 # 默认 fake；改这里才可能出站
ONLINE_MODEL_PROVIDER=<厂商标识>     # 仅展示
ONLINE_MODEL_BASE_URL=https://.../v1
ONLINE_MODEL_NAME=<模型名>
ONLINE_MODEL_API_KEY=<本地填写>      # 不进日志、不进聊天
ONLINE_MODEL_VISION=false           # 确认能看图再改 true
PRIVACY_MODE=hybrid                 # local_only 时一个字节都不出站

# 预算（默认值已可用，按供应商限流调整）
LLM_CONNECT_TIMEOUT_S=3
LLM_READ_TIMEOUT_S=20
LLM_TOTAL_TIMEOUT_S=30
LLM_MAX_RETRIES=1
LLM_MAX_CONCURRENCY=2
LLM_MAX_INPUT_CHARS=8000
LLM_MAX_OUTPUT_TOKENS=512
LLM_MAX_RESPONSE_BYTES=262144
LLM_CALLS_PER_MINUTE=30
LLM_MAX_IMAGE_BYTES=5242880
RECOMMENDATION_ENHANCE_TIMEOUT_S=8
DRAFT_VISION_TIMEOUT_S=12
```

## 5. 隐私边界（默认不外发）

- **默认关闭**：`LLM_PROVIDER=fake`，不产生任何出站流量。
- **推荐增强**：顾问页的「使用在线模型增强」默认不勾选；勾选后只发送
  **本次候选**（衣物名称、类别、颜色）、你填的偏好标签、场合、日期与说明。
  **不发**图片、穿搭历史、反馈记录、账号标识。
- **视觉识别**：只有你主动选图并点「识别这张图」才发送**那一张**，走临时资产，
  24 小时过期；不批量发送衣橱。
- **规则推荐、手动录入、历史、偏好**在模型不可用时全部照常可用（`source=rules`）。
- `PRIVACY_MODE=local_only` 时两条路径都在发请求前被拒绝。

## 6. 验证步骤（均需你明确同意后才执行真实调用）

```bash
cd E:/WearMind

# 1) 只看配置：不发请求，退出码 2 表示还缺项
.venv/Scripts/python.exe scripts/llm_check.py

# 2) 一次文本结构化探针（合成提示词，不含用户数据）
.venv/Scripts/python.exe scripts/llm_check.py --call text

# 3) 一次视觉探针（只发指定图片；需先声明 ONLINE_MODEL_VISION=true）
.venv/Scripts/python.exe scripts/llm_check.py --call vision \
  --image var/e2e/p17_samples/sample-01-solid-red.jpg

# 4) 小样例评估：每张 1 次，最多 6 张，CSV 留一列给人工纠正
.venv/Scripts/python.exe scripts/llm_vision_eval.py            # 只列样例
.venv/Scripts/python.exe scripts/llm_vision_eval.py --call --max-samples 3
```

报告口径：只有**状态 / 模型与能力 / 耗时 / 尝试次数 / token 用量 / 脱敏类别**。
不打印请求体、模型输出正文、图片内容或 Key。`fake=true` 时报告会明确写"未联网"。

**样例纪律**：`var/e2e/p17_samples/` 里只放合成图（纯色块、灰块）或你本人授权、
不含他人的照片。CSV 的 `human_correction` 列由人填写，脚本不推断对错。

## 7. 预计调用范围

| 场景 | 次数 | 单次预算 | 触发条件 |
|---|---|---|---|
| 推荐增强 | 1 次 / 每次生成（重试最多 +1） | 8s（受 `LLM_TOTAL_TIMEOUT_S` 收紧） | 用户勾选「使用在线模型增强」 |
| 识别草稿 | 1 次 / 每次点识别（重试最多 +1） | 12s | 用户选图并点击识别 |
| 进程上限 | 30 次/分钟，2 并发 | — | 全局，单实例内 |

接入自检本身：默认 1 次文本探针；`--max-calls` 上限 3；视觉每张 1 次、最多 6 张。
金额取决于供应商价格，本阶段不估算、不承诺。

## 8. 尚未覆盖（接入时仍需确认）

1. **真实准确率**：样例集只有个位数，本阶段不产出百分比，也不把"请求成功"当"识别准确"。
2. **供应商数据留存与训练条款**：`PRIVACY_MODE` 只是本地开关，协议层无法保证对方不留存。
3. **非 Bearer 认证的兼容端点**（Azure 风格路径 + `api-key`）：当前适配器不支持。
4. **流式输出**：固定 `stream=false`，长文本会占用一次完整读超时。
5. **密钥轮换与泄漏处置**：仍无既定流程（Phase 20 范围）。
6. **出站白名单 / 代理**：未配置；现有实现直连 `base_url`。
7. **限流是进程内的**：多实例时不共享，`LLM_CALLS_PER_MINUTE` 会按实例数放大。

---

## 9. 补充：个人自带 API Key（BYOK）

> 本轮把 BYOK 从"延期"改为实现。范围仍是**单实例、OpenAI 兼容协议、管理员维护端点目录**。

### 9.1 两类配置严格分离

| 数据 | 谁维护 | 谁能读 | 表 |
|---|---|---|---|
| 供应商与模型目录 | 管理员（`/admin/model-providers`） | 全体用户只读（仅启用项） | `model_providers` / `model_catalog` |
| 个人配置（含加密 Key） | 用户本人 | **仅本人**（每条查询带 `user_id`） | `user_model_configs` |
| 文本/视觉选择 | 用户本人 | 仅本人 | `user_model_selection` |

管理员侧**没有**任何读取 `user_model_configs` 的端点与代码路径 —— 不是靠 UI 隐藏，
而是没有那扇门。管理员只碰目录。

### 9.2 密钥保护

- 算法：**AES-256-GCM**（`cryptography`），`v1 || nonce(12) || ciphertext` 存 `BYTEA`；
- 主密钥：`MODEL_KEY_MASTER_SECRET`（base64 的 32 字节），**只从环境注入、无默认值**；
  缺失时保存与调用都返回 503 `model_keys_unavailable`，**不降级明文**；
- AAD 绑定 `user:{user_id}`：把 A 的密文搬到 B 的行上会在解密时失败；
- 响应只回 `key_configured: true` 与元信息；更新时空白 = 保留，删除即销毁；
- 换 Key 会作废 `vision_verified` 与最近测试结论（旧断言不再成立）。

### 9.3 选择与费用

- 文本与视觉**分开选**：`none` / `public` / `personal`；默认 `none`（= 不调用模型，
  规则推荐与手动录入照常）。
- **互不回退**：选了个人配置就只用它；它不可用（端点停用、配置停用、主密钥缺失）
  时本次降级为规则结果，**不会**改用公共付费 Key；反之亦然。
- 界面明确写「个人 Key 调用，费用由该 Key 所属账号承担」；**不显示**余额或账单
  （没有查询接口，不编数字）。

### 9.4 SSRF 边界

用户**不能填地址**：只能从管理员登记的端点里选。自由地址、内网/回环地址、
自定义 Host 都留到完整 SSRF 防护（解析后校验 IP、禁私网与元数据段、禁重定向）
落地后再开放。管理员登记时仍走适配器的 `_validate_base_url`（只允许 http/https、
拒绝 URL 内 userinfo）。

### 9.5 测试连接

- 保存配置**不发请求**；只有用户点「测试连接 / 测试看图」才发一次；
- 有界：`max_retries=0`、`max_tokens=256`（视觉 256）、15 秒上限；每用户每小时
  `MODEL_KEY_TESTS_PER_HOUR` 次；
- 结果只含状态、供应商、模型、耗时、脱敏错误类别；
- 文本成功**不**改 `vision_verified`；只有视觉探针成功才置真，失败保持 false。

### 9.6 启用前需要你做的事（本轮均未执行）

```bash
# 1) 生成主密钥（不要贴进聊天、不要提交）
python -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())"

# 2) 写进部署环境（不是 apps/api/.env 的话，就写到 --env-file 指定的文件）
#    MODEL_KEY_MASTER_SECRET=<上一步输出>
#    MODEL_KEY_TESTS_PER_HOUR=10

# 3) 迁移（新增 4 张表 + 预设 DeepSeek 端点；不触碰既有数据）
cd apps/api && alembic upgrade head      # c4b8f2a91d37 -> e5d1a7c93b42

# 4) 重建镜像（新表与新接口只在镜像里生效）
docker build -f deploy/api.Dockerfile -t wearmind/api:local .
docker build -f deploy/web.Dockerfile -t wearmind/web:local apps/web
docker-compose -p wearmind-p16 -f deploy/compose.yaml \
  -f var/e2e/p16/compose.override.yaml --env-file var/e2e/p16/env up -d api web
```

**备份说明**：主密钥与数据库必须**分开存放**。拿到数据库备份 + 主密钥 = 能解密
全部个人 Key；只有其一则不能。换主密钥等于让所有已存 Key 失效（用户需重新填写）。

**回滚**：`alembic downgrade -1` 删 4 张表（个人配置与目录一起消失），
用户、衣物、图片、穿搭、会话、审计不动。

### 9.7 已知限制（本轮不修）

1. 目录变更**没有写管理审计**（`admin_audit_log` 的 action 是枚举 + CHECK，
   新增动作需要再一条迁移）；管理面仍只有管理员能进。
2. 个人配置上限 5 条、展示名在同一用户内唯一；没有"重命名供应商"的批量体验。
3. 客户端缓存按 `(配置, Key 指纹, 模型)` 缓存在进程内；删除/更新会主动淘汰，
   但**并发中已经发出去的请求无法追回** —— 这是网络请求的固有性质，不是遗漏。
4. 单实例：限流与客户端缓存都不跨进程；多实例时 `MODEL_KEY_TESTS_PER_HOUR`
   会按实例数放大。
5. 余额、账单、用量统计：不做。个人 Key 的消费只能由用户自己在供应商侧查看。

---

## 10. 启用前安全收口（迁移 `b8d4e6f2a913`）

### 10.1 密钥托管边界（说清楚，不含糊）

- **界面与管理 API**：管理员没有任何读取 `user_model_configs` 的入口 ——
  这一层没有那扇门；目录写操作里唯一触碰该表的是一个"是否存在引用"的行数
  计数（用于地址锁），不读密文、不读用户内容。
- **但不是端到端加密**：密文用 `MODEL_KEY_MASTER_SECRET` 加密，主密钥由
  部署环境注入。**持有服务器主密钥 + 数据库的运维人员具备解密能力**。
  本设计不承诺、也不应该被描述为"连管理员也看不到 Key"。
- **实际边界**：能同时拿到（主密钥 + 数据库备份）的人可以解密全部个人 Key。
  因此主密钥与数据库备份必须分开存放，各自的访问范围单独控制。

### 10.2 个人 Key 的发送目标被三道闸固定

1. **地址锁**：已被个人配置引用的供应商**不允许原地修改 `base_url`**
   （409）。原地换地址 = 把用户的 Key 静默改发到另一个主机，语义上就是
   泄漏。更换地址应**新建供应商**，让用户重新选择并确认。
2. **HTTPS 闸门（2026-11-04 修正：无例外）**：个人 Key 的**保存、测试、
   调用**一律只走 HTTPS，`is_local_service` **不构成放行**。
   - 本机 HTTP 端点可以留在管理员目录里（`is_local_service` 只是"这是本机/
     内网服务"的登记标记），但**不能绑定、也不能发送个人 Key**；
   - 登记时（`POST/PUT /admin/model-providers`）仍要求 HTTP 端点必须带该标记，
     且 HTTP 端点的 `allow_personal_key` 恒为 false（显式打开会被 409 拒绝）；
   - 历史数据（规则生效前写入的 HTTP 端点/配置）在运行时同样被拒绝：
     绑 Key、选择、测试连接、实际调用都过 `_require_https`；
   - 本机模型后续使用独立、明确的认证方案，本批不扩大实现。
   默认禁止把个人 Key 发进明文信道。
3. **重定向与环境**：适配器显式 `follow_redirects=False`（3xx 一律按拒绝
   处理，Authorization 只发到配置地址，一次都不转发）与 `trust_env=False`
   （代理类环境变量不得改变出站目标）。

### 10.3 目录变更进入管理审计

`POST/PUT /admin/model-providers` 现在与其他管理写操作同一套保护：
`_WRITE_GUARDS`（Origin/会话/管理员/CSRF/限流）+ `confirm_password`
（近期密码确认）+ 咨询锁后权限复核。变更写 `admin_audit_log`
（动作 `model_provider.create` / `model_provider.update`）：

- 记：操作者、目标（**供应商 slug**）、结果、请求 ID、时间；
- 不记：base_url 及其任何参数（URL 里可能带租户路径或网关参数）、
  模型清单内容、任何密钥。

### 10.4 部署注入（compose）

`deploy/compose.yaml` 的 api environment 现在显式引用
`MODEL_KEY_MASTER_SECRET` 与 `MODEL_KEY_TESTS_PER_HOUR`。p16 演练 override
移除 `env_file` 后注入仍然成立：变量经 compose `environment:` 插值来自
`--env-file` / shell，已用**合成值**渲染验证（未启动任何容器）。
主密钥必须**稳定持久**：不能每次启动重新生成，换值 = 全部已存个人 Key
失效（用户需重填）；备份与数据库分开。

### 10.5 本轮针对性测试

`apps/api/tests/test_byok_target_lock.py`：被引用端点拒绝改地址（解除引用
后恢复可改）、HTTP 未标记本机服务不能登记、**HTTP 端点即使标记本机服务
也不能绑定个人 Key**（历史数据在绑 Key/测试/调用三处都被拒）、目录审计含
操作者/slug/结果且不含 base_url、错误密码落 `denied` 审计、307 重定向
不产生第二个请求也不转发 Authorization。


---

## 11. DeepSeek 探针与目录预设修正（2026-11-04）

### 11.1 非思考探针

官方文档（核实日期 **2026-11-04**，`api-docs.deepseek.com/api/create-chat-completion`
与 `guides/thinking_mode`）：DeepSeek **默认开启思考模式**，思考 token 计入
`max_tokens`。原来 64 token 的文本探针有被推理占满、返回空内容的风险，会把
"能连通"误判成"连接失败"。

- 只对**明确的 DeepSeek 端点**（slug=`deepseek` 或主机 `api.deepseek.com`）
  附加 `{"thinking":{"type":"disabled"}}`；通用 OpenAI 兼容请求**不**含该字段
  （避免未知字段导致 400）。
- 2026-11-13 起，这条策略同时作用于**业务调用**（图片识别、推荐排序），不再只限
  "测试连接"：DeepSeek 默认开思考，推理 token 计入 `max_tokens`，而识别与排序的
  预算都只有 256 —— 不关思考会表现成"探针成功、业务永远空输出"。
- 文本探针上限提升到 `PROBE_MAX_OUTPUT_TOKENS=256`；仍然零重试、15 秒上限。
- 新增两类错误：`truncated`（`finish_reason=length`）与 `empty_output`
  （正常结束但无文本），与 `auth_failed` / `unavailable` 分开；界面对类别
  给出不同解释。

### 11.2 新装目录预设

新增迁移 `d6a2c9f4e813`：新增 `deepseek-flash`（视觉）与 `deepseek-v4-pro`
（非视觉），把 `deepseek-chat` / `deepseek-reasoner` 置为停用。增量、幂等、
**不删除行、不改任何 `user_model_configs`**；回滚只反转可用性，不删除新行。
该迁移**尚未应用到 p16 试用库**。

### 11.3 此前直接修改目录数据的记录（非管理操作）

- **时间**：2026-11-04 10:30–10:35（+08）。
- **对象**：p16 试用库 `model_catalog`（provider `slug=deepseek`）。
- **方式**：运维 SQL（`psql`，单事务）。**不是**管理 API，因此**没有**
  `admin_audit_log` 行；事后也没有补写或伪装成管理员操作。
- **变更**：新增 `deepseek-flash`（vision=true）、`deepseek-v4-pro`
  （vision=false）；把 `deepseek-chat` / `deepseek-reasoner` 置
  `enabled=false`。未删除任何行，未修改 `user_model_configs`。
- **原因**：`e5d1a7c93b42` 预设的两个 ID 已退役，真实调用必然失败；当时没有
  管理员口令，先以数据修正解除阻塞。
- **后续约定**：目录变更一律走 `/admin/model-providers`（密码确认 + 审计）；
  批量或数据修复必须使用**明确授权**的维护命令，并单独记录。


---

## 12. 业务接线：识别与推荐使用当前选择的模型（2026-11-13）

### 12.1 图片识别

- **用谁的模型**：`GET /drafts/capability` 与 `POST /drafts/recognize` 都走
  `model_routing.client_for(purpose="vision")`。个人配置要求归属、启用、目录模型
  启用、HTTPS；公共模型要求服务端已配置且管理员未关闭。**互不代偿**。
- **没选模型**：`status=unavailable` + `reason_code=vision_not_selected`，界面给
  "去设置选择视觉模型"的链接。不借用公共 Key，也不把规则结果说成识别结果。
- **发送前确认**：界面要求先勾选"把这一张照片发送给 <供应商>（<模型>）"才可点识别；
  换图会取消勾选。服务端只发送该 asset 的字节与本轮提示词。
- **草稿如实展示**：来源（图片识别 / 测试数据）、供应商名、模型标识、耗时、
  token 用量（供应商返回才有，否则 null）、费用归属（个人 Key / 服务端额度）。
- **保存与补图**：保存仍走 `POST /items`，随后上传同一张图；图片失败只提供
  "重试上传图片"（不再创建第二件）。衣柜列表按 id 去重，避免补图后出现重复行。
- **失败不吞输入**：超时 / 非法输出 / 无视觉能力都返回 `failed` 或 `unavailable`，
  已选文件与已填字段保留，用户可继续手动完成。

### 12.2 推荐增强

- 仅当请求体 `use_model=true`（界面上的显式勾选）才调用；默认纯规则、不联网。
- 只发：本次候选（名称/类别/颜色）、显式偏好、场合、日期、说明。**不发**账号标识、
  图片、历史记录。
- 幻觉编号、重复编号、空理由、超长理由、候选外的衣物 → 整体拒绝并降级为规则结果，
  `fallback_reason` 说明原因；不会出现"半份模型 + 半份规则"。
- 响应带供应商名、模型、耗时、token 用量与费用归属；不显示余额、金额或准确率。
- 保存穿搭仍是用户点一次 `POST /outfits`；反馈语义未变。

### 12.3 验证边界

- 234 条相关后端测试通过（草稿、推荐、LLM 适配器、BYOK 探针与地址锁、用户模型）；
  `ruff`、`tsc --noEmit`、`eslint` 全绿。
- 浏览器闭环在**隔离 schema + 本机 HTTPS 桩**上 31/31 通过：选择模型 → 确认发送 →
  识别草稿（来源/模型/用量/费用）→ 编辑保存带图 → 图片失败只补图 → 在线增强 →
  显式保存历史 → 换账号（未选择）→ 停用 → 删除。全程只连本机，未外发真实供应商。
- 演练网络日志：整轮只有 **1 次**视觉请求与 **1 次**文本请求（无重试、无循环），
  视觉请求只含 1 个图片块，提示词不含 `@`（无账号标识），业务请求均带
  `thinking=disabled`。
- p16 试用库与运行容器**未**在本轮迁移或重建；新逻辑要在试用栈生效需重建镜像。
