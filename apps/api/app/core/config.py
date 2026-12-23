"""应用配置。

设计要点：
1. 全部配置项集中在 Settings 中，禁止在业务代码里散落 os.getenv。
2. Settings.safe_summary() 只输出"是否已配置"，绝不输出密钥内容，
   因此可以安全地打进启动日志。
3. DATABASE_URL 允许为空 —— 空值表示"尚未配置"，而不是"已连接"。
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import uuid
from enum import StrEnum
from pathlib import Path

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: 仓库根（`apps/api/app/core/config.py` → core → app → api → apps → 根）。
#: 上传目录的默认值用它做锚点，而不是相对当前工作目录：uvicorn 从别的目录启动时，
#: "相对 CWD"会把图片悄悄写到一个谁也找不到的地方。
_REPO_ROOT = Path(__file__).resolve().parents[4]


class AppEnv(StrEnum):
    development = "development"
    staging = "staging"
    production = "production"


class LogFormat(StrEnum):
    text = "text"
    json = "json"


class LLMProviderName(StrEnum):
    """模型适配器选择。

    `fake` 是**确定性**的本地适配器（不联网），用作默认值与测试基线；
    `online` 指 OpenAI 兼容端点（Phase 7 唯一真实适配器）；
    `ollama` 只保留配置位，本阶段任何调用都会得到明确的"未实现"。
    """

    fake = "fake"
    online = "online"
    ollama = "ollama"


class PrivacyMode(StrEnum):
    local_only = "local_only"
    hybrid = "hybrid"
    cloud_ok = "cloud_ok"


class MailBackend(StrEnum):
    """邮件通道（Phase 19）。

    `disabled` = 不发信，找回密码/验证邮箱只受理但不产生可用令牌；
    `fake` = 写到本机 outbox 目录（**仅开发/演练**），用于验证完整闭环。
    真实 SMTP 尚未实现，生产环境也只允许 `disabled` —— 见下方校验器。
    """

    disabled = "disabled"
    fake = "fake"


#: Argon2 并发上限的合法区间（§8.3 / 裁决 D11）。
#: 这不是"调优参数"：每一路约 64 MiB，4 路 ≈ 最紧可用内存的 22%，正好卡在 §8.1
#: 自定的 25% 上限内。上调必须重做本机可用内存与峰值 RSS 实测并由用户显式授权。
AUTH_HASH_CONCURRENCY_MIN = 1
AUTH_HASH_CONCURRENCY_MAX = 4


def _is_production_origin(origin: str) -> bool:
    """判断一个 `CORS_ORIGINS` 项是否像"生产域名"。

    `https://` 是硬要求：同站 Cookie 的 `Secure` 已经在生产强制打开，而浏览器不会
    往 `http://` 页面发 `Secure` Cookie —— 留着 http 源只会让人以为自己配好了。
    回环地址同样拒绝：它正是开发默认值（`http://localhost:3000`）的形态。
    内网主机名与内网 IP **接受** —— 受控试用本来就可能落在一台内网机器上。
    """
    if not origin.startswith("https://"):
        return False

    host = origin[len("https://") :].split("/", 1)[0]
    if host.startswith("["):  # IPv6 字面量：[::1]:443
        closing = host.find("]")
        host = host[1:closing] if closing != -1 else host
    elif ":" in host:
        host = host.rsplit(":", 1)[0]

    host = host.strip().lower()
    # 空主机名与回环地址都不是"生产域名"：它们正是开发默认值的形态
    return bool(host) and host not in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}



class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env",),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---- 应用 ----
    app_env: AppEnv = AppEnv.development
    app_name: str = "WearMind"
    app_version: str = "0.1.0"
    api_v1_prefix: str = "/api/v1"
    log_level: str = "INFO"
    log_format: LogFormat = LogFormat.text
    cors_origins: str = "http://localhost:3000"

    # ---- 数据库 ----
    # 空字符串 = 尚未配置。绝不设默认 DSN，避免"看起来连上了"。
    database_url: str = ""
    db_echo: bool = False

    # ---- 会话 Cookie（§9.1 / 裁决 D24）----
    # **唯一**一个 Cookie 配置项：`Secure` 与 **名字**都由它派生。
    # 刻意不单独配"名字前缀"——两个字段迟早出现 `__Host-` + `Secure=False`
    # 这种浏览器直接拒收的组合，而失败现象是"登录看似成功、下一个请求又 401"。
    cookie_secure: bool = False

    # ---- 认证 / 密码哈希并发（§8.3 / 裁决 D11）----
    # 同时执行的 Argon2 运算数上限。D11 要求"配置与接线必须同时落地"：
    # 只加这个字段而不让 `app/core/security.py` 真正受它约束，等于给了一个
    # 看起来能调、实际不生效的旋钮 —— 那比没有更危险。
    auth_hash_concurrency: int = 4

    # ---- 衣物图片（Phase 4）----
    # 本地私有存储的根目录。**默认值锚定仓库根**（见 `_REPO_ROOT`），不跟随 CWD。
    # 该目录必须在 `var/` 下（`.gitignore` 已忽略 `var/*`），不允许放进静态资源目录 ——
    # 否则图片会绕过授权被直接下载。
    upload_dir: str = str(_REPO_ROOT / "var" / "uploads")
    # 单张图片的字节上限，按"请求体大小"和"重编码后的保存大小"**各判一次**。
    max_upload_bytes: int = 5 * 1024 * 1024
    #: multipart/form-data 的包装开销（boundary、`Content-Disposition`、字段名、结尾分隔符）。
    #: **入口层的请求体上限 = 文件上限 + 这个余量**：直接把 `max_upload_bytes` 当请求体
    #: 上限，会把"图片本身刚好 5 MiB、加上包装就超了"的正常上传全部误杀。
    #: 余量只给包装，不给"多传几个字段"—— 单文件上传的包装通常在 1 KiB 量级。
    multipart_overhead_bytes: int = 256 * 1024
    # 单边像素上限与总像素上限。前者挡"超长条幅"，后者挡解压炸弹
    # （1 亿像素的 PNG 只有几十 KB，但解码要吃几百 MB 内存）。
    max_image_side: int = 6000
    max_image_pixels: int = 16_000_000

    # ---- 模型接入（Phase 7）----
    # 默认 `fake`：开发环境不需要任何外部 API 就能跑通调用链。生产要真实模型
    # 必须显式设 LLM_PROVIDER=online 并配齐 base_url / 模型名 / Key。
    llm_provider: LLMProviderName = LLMProviderName.fake
    #: 厂商标识，仅用于展示与日志；不参与适配器选择（适配器按协议选，不按名字猜）
    online_model_provider: str = ""
    #: OpenAI 兼容端点的根地址，例如 `https://api.example.com/v1`。
    #: 空值 = 未配置。刻意不给官方默认值 —— 避免"以为只是开关，实际已经在往外发"。
    online_model_base_url: str = ""
    online_model_name: str = ""
    online_model_api_key: str = ""
    #: 该端点是否支持**图片输入**（Phase 9 的识别草稿）。
    #:
    #: 必须由运维显式声明：OpenAI 兼容协议只规定"形状"，不保证某个具体部署能看图，
    #: 而"名字里带 vision"完全可能是网关转发到纯文本模型。声明为 true 才在
    #: `ModelInfo.capabilities` 里加上 `vision` —— 能力来自声明，不来自模型名。
    online_model_vision: bool = False
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen3.5:9b"

    #: 连接 / 读取 / 总耗时（秒）。总耗时是所有重试共享的预算。
    llm_connect_timeout_s: float = 3.0
    llm_read_timeout_s: float = 20.0
    llm_total_timeout_s: float = 30.0
    #: 额外尝试次数（0 = 不重试）。只对 retryable 的错误生效。
    llm_max_retries: int = 1
    #: 同时在跑的模型调用上限。Argon2 之外的第二处资源边界：每次调用都占一个
    #: 出站连接与一段线程时间，放开等于把"并发"外包给供应商的限流。
    llm_max_concurrency: int = 2
    #: 输入字符上限（prompt + system 合计）。超限在发请求前就拒绝。
    llm_max_input_chars: int = 8000
    #: 单次输出 token 上限（请求侧的硬顶，调用方只能要得更少）
    llm_max_output_tokens: int = 512
    #: 响应体字节上限。在读取过程中就生效，不把超大 body 读进内存。
    llm_max_response_bytes: int = 256 * 1024
    #: 本进程每分钟最多发起多少次模型调用（粗粒度预算，多进程不共享）
    llm_calls_per_minute: int = 30
    #: 单张图片进模型前的字节上限（识别用）。与 `MAX_UPLOAD_BYTES` 分开：
    #: 上传上限是产品决定，图模型上限是供应商决定，两者不该被同一个值绑死。
    llm_max_image_bytes: int = 5 * 1024 * 1024

    # ---- 个人模型密钥（BYOK，Phase 17 补充）----
    #: 加密个人 API Key 的主密钥：base64 编码的 32 字节，**只能由部署环境注入**。
    #: 空值 = BYOK 不可用（保存与调用都拒绝），绝不退回明文存储。
    model_key_master_secret: str = ""
    #: 单个用户每小时最多做几次"测试连接"。测试会用**真实 Key** 发一次请求，
    #: 不设上限等于给用户一个免费的对外探测工具，也可能烧掉对方额度。
    model_key_tests_per_hour: int = 10

    # ---- 识别草稿的临时图片资产（Phase 9）----
    #: 临时资产的有效期（小时）。过期后既不能被识别，也会在下次上传时被清理。
    #: 它只是"识别用的中转文件"，不是用户的照片库 —— 故默认 24 小时而不是永久。
    draft_image_ttl_hours: int = 24
    #: 每个用户同时保留的临时资产上限。超出时删最早的那几个（行 + 文件）。
    draft_image_max_live: int = 10
    #: 单次识别的总预算（秒）。识别是同步交互，用户不会盯着等半分钟。
    draft_vision_timeout_s: float = 12.0

    # ---- 穿搭推荐（Phase 8）----
    #: 一次推荐最多考虑多少件衣物（按最近添加取）。组合数量是乘法，
    #: 没有上限就等于给"衣柜 500 件"送一个 O(n²) 的同步请求。
    recommendation_max_items: int = 60
    #: 请求模型增强时**这一次**调用的总预算（秒）。推荐是同步接口，用户不会为了
    #: 一句解释等 30 秒，所以默认只有 8 秒。
    #:
    #: 它**不需要**小于 `LLM_TOTAL_TIMEOUT_S`：client 侧用的是
    #: `min(这里, LLM_TOTAL_TIMEOUT_S)`，所以即使运维把全局预算调到 5 秒，
    #: 这里写 8 秒也不会变成后门，只是被全局上限收紧。
    recommendation_enhance_timeout_s: float = 8.0
    #: 一次推荐**工作流**的总预算（秒）。涵盖读库、规则计算、可选模型增强与序列化。
    #:
    #: 它不等于模型那一次调用的预算：模型调用实际拿到的是
    #: `min(RECOMMENDATION_ENHANCE_TIMEOUT_S, 剩余预算)`，所以这里的值只可能**收紧**
    #: 模型调用，不可能放大。取消是协作式的 —— 已经在进行的模型调用不会被强行打断，
    #: 但它的结果不会被采用。
    workflow_deadline_s: float = 15.0

    # ---- 推荐反馈（Phase 11）----
    #: 推荐凭据的有效期（小时）。过期后不能再提交反馈，但**有反馈的**凭据会留到
    #: `FEEDBACK_RETENTION_DAYS` 再清理 —— 否则用户看到推荐变了却找不到原因。
    feedback_receipt_ttl_hours: int = 72
    #: 凭据（连同其反馈）的最长保留天数。到期后由 Worker（或下次生成推荐时）清理。
    feedback_retention_days: int = 90

    # ---- 个人数据导出与账号删除（Phase 19）----
    #: 导出文件的私有目录。**不在任何静态挂载点下**：下载必须经过授权接口。
    #: 与上传目录分开，避免"图片接口读到导出 JSON"或反过来。
    export_dir: str = str(_REPO_ROOT / "var" / "exports")
    #: 导出文件的有效期（小时）。过期后下载返回 410，Worker 删行删文件。
    export_ttl_hours: int = 24
    #: 单份导出的字节上限。超过就**整份失败**（不产生半截文件），提示用户联系支持。
    export_max_bytes: int = 10 * 1024 * 1024
    #: 生成一份导出的总预算（秒）。导出是同步接口，不能因为账号很大就挂住工作进程。
    export_deadline_s: float = 20.0
    #: 单份导出的条数上限（防止一个超大账号把同步请求拖成分钟级）。
    export_max_items: int = 5000
    export_max_outfits: int = 2000
    export_max_feedback: int = 5000
    #: 每个用户每小时的导出次数。导出是同步生成文件，属于低频操作。
    export_rate_per_hour: int = 3
    #: 自助删号的**受理**开关。false 时：`POST /me/deletion` 返回 503，
    #: Worker 跳过 `account_deletions`。只停"新的受理"与"后续处理"，
    #: **不改写已受理的任务行**（不取消、不删除、不标记完成）。
    #: 回退或事故处置时用它把删除停下来评估，而不是停掉整个 API。
    account_deletion_enabled: bool = True
    #: 账号删除任务的重试退避（秒），封顶。失败时账号保持锁定、数据保持完整。
    deletion_retry_base_s: int = 60
    deletion_retry_max_s: int = 3600

    # ---- 邮箱验证 / 找回密码（Phase 19）----
    #: `disabled`（默认）：受理请求但不发信、不产生可用令牌。
    #: `fake`：写本机 outbox，仅用于开发与隔离演练。生产环境禁止。
    mail_backend: MailBackend = MailBackend.disabled
    #: fake 后端的 outbox 目录。文件里含令牌原文，**不得**放到静态目录或日志。
    mail_fake_outbox_dir: str = str(_REPO_ROOT / "var" / "mail_outbox")
    #: 重置令牌有效期（分钟）。短到"拿到邮件就得马上用"。
    password_reset_token_ttl_minutes: int = 30
    #: 邮箱验证令牌有效期（小时）。
    email_verify_token_ttl_hours: int = 24
    #: 每小时最多申请几次找回密码（按 IP 与账号各计一次）。
    password_reset_requests_per_hour: int = 5

    # ---- 定时清理 Worker（Phase 12）----
    #: 单条 SQL 处理多少行。批量太大 = 一次长事务 + 一条长锁；太小 = 空转。
    #: 100 行对一个"每天清理一次"的任务已经足够，且单条语句耗时在毫秒级。
    worker_batch_size: int = 100
    #: 每类任务单轮最多处理多少条。**硬上限**：积压十万条时也不会让一次运行
    #: 变成一场大扫除 —— 剩下的下一轮继续。
    worker_max_items_per_run: int = 500
    #: 单轮总耗时上限（秒）。到点就收尾（已完成的批次保留），下一轮接着做。
    worker_run_deadline_s: float = 60.0
    #: 常驻模式下两轮之间的间隔（秒）。
    worker_interval_s: int = 300
    #: 单个文件的删除最多尝试几次（含首次）。用完置为 `dead`，等人工看。
    worker_file_max_attempts: int = 5
    #: 文件删除失败后的退避基数与上限（秒）：30s → 60s → 120s … 封顶。
    #: 退避写在数据库里（`next_attempt_at`），进程重启后照样生效。
    worker_file_backoff_base_s: int = 30
    worker_file_backoff_max_s: int = 3600
    #: `worker_runs` 执行记录保留多少天（Phase 14）。它是**运维观测**数据，
    #: 不是业务数据：不清理会让表随每轮任务线性增长，清理过猛则刚出事就查不到历史。
    #: 30 天对"每日一次 + 每 5 分钟一次"的两种用法都够。
    worker_run_retention_days: int = 30
    #: 已越过**绝对到期**的会话再保留多少天（Phase 20，`maintenance` 任务）。
    #:
    #: 为什么不是"一过期就删"：`revoked_reason` / `last_seen_at` 是排障的主要线索
    #: （"这个用户为什么被登出"），过期当下抹掉等于毁掉证据。7 天足够回答这个问题，
    #: 又不至于让 `sessions` 随每次登录无限增长。
    session_retention_days: int = 7
    #: 已过期（或已消费）的认证令牌再保留多少天（Phase 20，`maintenance` 任务）。
    #: 令牌只存 SHA-256 摘要，长期保留没有安全价值，但会让表随每次找回密码增长。
    auth_token_retention_days: int = 7
    #: 卷使用率达到该百分比时 `status --check` 判为不健康（Phase 20）。
    #: 只告警、不自动删任何东西：磁盘满不是"多删点用户数据"的理由。
    worker_disk_warn_percent: int = 85


    # ---- 部署 / 反向代理（Phase 14）----
    #: 可信代理的地址或 CIDR（逗号分隔）。**只有**来自这些地址的连接，其
    #: `X-Forwarded-For` 才会被采信；其它来源的该头一律忽略，限流按 TCP 对端 IP 计。
    #:
    #: 默认空 = 谁都不信。这个默认值是对的：一个直连的 API 前面没有代理，
    #: 采信 `X-Forwarded-For` 等于让客户端自己声明身份，按 IP 的限流当场失效。
    #: 反向代理部署时必须显式写上网段（见 `deploy/`），否则所有用户共用代理 IP。
    trusted_proxies: str = ""

    # ---- 购物平台好物推荐（Phase 21）----
    #: 总开关。`false` 时除 `GET /shopping/meta`（返回 enabled=false）外，
    #: 购物相关接口一律 503 `shopping_disabled`；前端据此隐藏入口。
    shopping_enabled: bool = True
    #: 可选：自定义商品目录 JSON 的路径（相对路径按仓库根解释）。
    #: 空值 = 使用打包的内置**示例**目录（data_source=demo_catalog，离线可用）。
    #: 自定义目录必须自带 provider / data_source / disclaimer，不能冒充真实平台库存。
    shopping_catalog_path: str = ""

    # ---- 购物平台联盟接入（真实商品数据）----
    #: 单次平台请求的超时（秒）。多平台是并发扇出，**最慢**的那家决定整体耗时；
    #: 超时的那家会被如实写进 `notes`，而不是让整次搜索失败。
    shopping_affiliate_timeout_s: float = 8.0
    #: 同一组筛选条件的结果在进程内缓存多久（秒）。0 = 关闭缓存。
    #: 穿搭同款推荐会为每件衣物发 1–4 次查询，不缓存等于把联盟接口的限流额度当儿戏。
    shopping_affiliate_cache_ttl_s: int = 60
    #: 一个平台都没配时，是否退回内置**示例**目录。
    #: `true`（默认）保持既有行为；`false` 时页面如实显示"未配置"，没有任何商品。
    #: 注意：只要配了任意一个真实平台，就**不会**再混入示例商品 ——
    #: 真实数据与演示数据同屏出现，等于邀请用户把示例当成库存。
    shopping_demo_fallback: bool = True

    # 淘宝联盟（淘宝客）。三项齐全才算已接入：app_key / app_secret / adzone_id。
    taobao_union_app_key: str = ""
    taobao_union_app_secret: str = ""
    taobao_union_adzone_id: str = ""
    #: 网关。留空用默认的 `https://eco.taobao.com/router/rest`。
    taobao_union_gateway: str = ""
    #: 物料 ID。默认 80309（官方精选/通用物料），按联盟后台给的改。
    taobao_union_material_id: int = 80309

    # 京东联盟（宙斯）。三项齐全才算已接入：app_key / app_secret / access_token。
    #: access_token 需在京东联盟/宙斯后台完成授权后取得；它会过期。
    jd_union_app_key: str = ""
    jd_union_app_secret: str = ""
    jd_union_access_token: str = ""
    #: 推广位 id（`联盟id_应用id_推广位id`）。留空则链接不带推广参数。
    jd_union_pid: str = ""
    #: 网关与协议版本。留空用 `https://router.jd.com/api` 与 `v=1.0`。
    jd_union_gateway: str = ""
    jd_union_version: str = "1.0"

    # 多多进宝。两项齐全才算已接入：client_id / client_secret。
    pdd_ddk_client_id: str = ""
    pdd_ddk_client_secret: str = ""
    #: 推广位 pid。**留空时拿不到官方推广链接**：只有响应里带数字商品 ID 的
    #: 商品才会被保留，其余的会被丢弃并在 `notes` 里说明。
    pdd_ddk_pid: str = ""
    #: 网关。留空用 `https://gw-api.pinduoduo.com/api/router`。
    pdd_ddk_gateway: str = ""

    # ---- 管理后台（Phase 16）----
    #: 管理审计的保留天数。审计太短会在事故后查不到，太长等于长期留痕：
    #: 180 天覆盖"季度复盘"这一档需求，也不至于让表无限增长。
    #: 清理是**显式**动作（`admin_service.purge_audit()`），不接后台任务 ——
    #: 本阶段不扩大 Worker 的职责范围。
    admin_audit_retention_days: int = 180

    # ---- 隐私 ----
    privacy_mode: PrivacyMode = PrivacyMode.hybrid

    # ---- 开发身份（**不是认证**）----
    # 仅当 APP_ENV=development 且 dev_user_enabled=True 时才生效。
    # 生产环境若开启，Settings 会直接拒绝构造（见下方 model_validator），
    # 让"生产环境误用开发身份"变成启动失败，而不是静默放行。
    dev_user_enabled: bool = False
    # 用 UUID 而非自增 ID 作为开发用户标识：不依赖插入顺序，
    # 换机器/重建库后同一个配置仍指向同一个逻辑用户。
    dev_user_public_id: str = ""
    dev_user_display_name: str = "本地开发用户"

    @field_validator("database_url")
    @classmethod
    def _validate_database_url(cls, value: str) -> str:
        value = (value or "").strip()
        if not value:
            return ""
        if not value.startswith(("postgresql+psycopg://", "postgresql://")):
            raise ValueError(
                "DATABASE_URL 必须使用 postgresql+psycopg:// 或 postgresql:// 协议；"
                f"当前值以 {value.split(':', 1)[0]}:// 开头"
            )
        return value

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        allowed = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}
        upper = (value or "INFO").upper()
        if upper not in allowed:
            raise ValueError(f"LOG_LEVEL 必须是 {sorted(allowed)} 之一")
        return upper

    @field_validator("dev_user_public_id")
    @classmethod
    def _validate_dev_user_public_id(cls, value: str) -> str:
        value = (value or "").strip()
        if not value:
            return ""
        try:
            return str(uuid.UUID(value))
        except ValueError as exc:
            raise ValueError(
                "DEV_USER_PUBLIC_ID 必须是合法 UUID（例如 xxxxxxxx-xxxx-4xxx-...）"
            ) from exc

    @model_validator(mode="after")
    def _guard_development_identity(self) -> Settings:
        """把"开发身份被用错环境"变成启动期错误，而不是运行期静默放行。"""
        if self.dev_user_enabled and not self.dev_user_public_id:
            raise ValueError("DEV_USER_ENABLED=true 时必须同时设置 DEV_USER_PUBLIC_ID")

        if self.app_env is AppEnv.production and self.dev_user_enabled:
            raise ValueError(
                "生产环境禁止启用开发身份：请关闭 DEV_USER_ENABLED，"
                "并在接入正式认证后再对外提供服务"
            )
        return self

    @model_validator(mode="after")
    def _guard_cookie_security(self) -> Settings:
        """生产环境的会话 Cookie 必须是 `Secure`（§9.1 / D24）。

        做成**启动期失败**而不是启动期警告：警告在生产日志里等于没发生，
        而后果是会话令牌以明文走 HTTP —— 一次误部署就足够。
        """
        if self.app_env is AppEnv.production and not self.cookie_secure:
            raise ValueError(
                "生产环境必须设置 COOKIE_SECURE=true：会话 Cookie 不允许在明文 HTTP 上传输"
            )
        return self

    @model_validator(mode="after")
    def _validate_model_key_settings(self) -> Settings:
        """主密钥只校验"形状"，不校验"能不能用"。

        这里不做 base64 解码 —— 解码失败要在**用到的那一刻**报 `ModelKeyUnavailable`，
        而不是让整个 API 起不来：主密钥没配好只该让 BYOK 不可用，不该拖垮衣柜与历史。
        但"配了却明显不是 base64/长度不对"属于配置错误，启动时就该说出来。
        """
        if self.model_key_master_secret:
            try:
                raw = base64.b64decode(self.model_key_master_secret, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("MODEL_KEY_MASTER_SECRET 不是合法的 base64") from exc
            if len(raw) != 32:
                raise ValueError("MODEL_KEY_MASTER_SECRET 解码后必须是 32 字节")
        if self.model_key_tests_per_hour < 1:
            raise ValueError("MODEL_KEY_TESTS_PER_HOUR 至少为 1")
        return self

    @model_validator(mode="after")
    def _validate_llm_budget(self) -> Settings:
        """模型调用的时间/规模参数在**构造期**校验。

        这些值写错（比如总超时 0、并发 0）不会在启动时报错，只会在第一次真实
        调用时变成"永远超时"或"永远排队"——那是最难排查的一类故障。
        """
        for name, value in (
            ("LLM_CONNECT_TIMEOUT_S", self.llm_connect_timeout_s),
            ("LLM_READ_TIMEOUT_S", self.llm_read_timeout_s),
            ("LLM_TOTAL_TIMEOUT_S", self.llm_total_timeout_s),
        ):
            if value <= 0:
                raise ValueError(f"{name} 必须大于 0")

        if self.llm_connect_timeout_s > self.llm_total_timeout_s:
            raise ValueError("LLM_CONNECT_TIMEOUT_S 不能大于 LLM_TOTAL_TIMEOUT_S")
        if self.llm_max_retries < 0:
            raise ValueError("LLM_MAX_RETRIES 不能为负（0 表示不重试）")
        if self.llm_max_concurrency < 1:
            raise ValueError("LLM_MAX_CONCURRENCY 至少为 1")
        if self.llm_max_input_chars < 1:
            raise ValueError("LLM_MAX_INPUT_CHARS 至少为 1")
        if self.llm_max_output_tokens < 1:
            raise ValueError("LLM_MAX_OUTPUT_TOKENS 至少为 1")
        if self.llm_max_response_bytes < 1024:
            raise ValueError("LLM_MAX_RESPONSE_BYTES 至少为 1024")
        if self.llm_calls_per_minute < 1:
            raise ValueError("LLM_CALLS_PER_MINUTE 至少为 1")
        if not 64 * 1024 <= self.llm_max_image_bytes <= 20 * 1024 * 1024:
            raise ValueError("LLM_MAX_IMAGE_BYTES 必须在 64 KiB–20 MiB 之间")
        return self

    @model_validator(mode="after")
    def _validate_recommendation_limits(self) -> Settings:
        """推荐相关上限同样在**构造期**校验：这几个值写错只会表现为"推荐总是说衣柜不够"
        或"推荐永远超时"，比启动失败难查得多。"""
        if not 4 <= self.recommendation_max_items <= 500:
            raise ValueError("RECOMMENDATION_MAX_ITEMS 必须在 4–500 之间")
        if not 1 <= self.draft_image_ttl_hours <= 168:
            raise ValueError("DRAFT_IMAGE_TTL_HOURS 必须在 1–168 之间")
        if not 1 <= self.draft_image_max_live <= 50:
            raise ValueError("DRAFT_IMAGE_MAX_LIVE 必须在 1–50 之间")
        if not 0 < self.draft_vision_timeout_s <= 120:
            raise ValueError("DRAFT_VISION_TIMEOUT_S 必须在 0–120 秒之间")
        if not 1 <= self.feedback_receipt_ttl_hours <= 720:
            raise ValueError("FEEDBACK_RECEIPT_TTL_HOURS 必须在 1–720 之间")
        if not 1 <= self.feedback_retention_days <= 3650:
            raise ValueError("FEEDBACK_RETENTION_DAYS 必须在 1–3650 之间")
        if self.feedback_receipt_ttl_hours > self.feedback_retention_days * 24:
            # 否则凭据会在"还没过期"的时候被保留期清理掉，反馈窗口名存实亡。
            raise ValueError("FEEDBACK_RECEIPT_TTL_HOURS 不能超过 FEEDBACK_RETENTION_DAYS")
        if not 1 <= self.workflow_deadline_s <= 120:
            raise ValueError("WORKFLOW_DEADLINE_S 必须在 1–120 秒之间")
        if not 0 < self.recommendation_enhance_timeout_s <= 300:
            # 上限 300 秒只是防呆：写错一个 0 会变成"推荐接口挂 50 分钟"。
            raise ValueError("RECOMMENDATION_ENHANCE_TIMEOUT_S 必须在 0–300 秒之间")
        return self

    @model_validator(mode="after")
    def _validate_data_lifecycle(self) -> Settings:
        """导出/删除/邮件的边界值在构造期校验。

        重点：**生产环境不允许 fake 邮件**。fake 会把令牌写到本机文件，
        在生产里那等于把重置凭据留在磁盘上；真实 SMTP 实现之前，生产只能 disabled。
        """
        if not 1 <= self.export_ttl_hours <= 168:
            raise ValueError("EXPORT_TTL_HOURS 必须在 1–168 之间")
        if not 64 * 1024 <= self.export_max_bytes <= 100 * 1024 * 1024:
            raise ValueError("EXPORT_MAX_BYTES 必须在 64 KiB–100 MiB 之间")
        if not 1 <= self.export_deadline_s <= 120:
            raise ValueError("EXPORT_DEADLINE_S 必须在 1–120 秒之间")
        if not 1 <= self.export_max_items <= 20000:
            raise ValueError("EXPORT_MAX_ITEMS 必须在 1–20000 之间")
        if not 1 <= self.export_max_outfits <= 10000:
            raise ValueError("EXPORT_MAX_OUTFITS 必须在 1–10000 之间")
        if not 1 <= self.export_max_feedback <= 50000:
            raise ValueError("EXPORT_MAX_FEEDBACK 必须在 1–50000 之间")
        if not 1 <= self.export_rate_per_hour <= 60:
            raise ValueError("EXPORT_RATE_PER_HOUR 必须在 1–60 之间")
        if not 1 <= self.deletion_retry_base_s <= self.deletion_retry_max_s <= 86400:
            raise ValueError("删除重试退避必须满足 1 <= base <= max <= 86400")
        if not 5 <= self.password_reset_token_ttl_minutes <= 120:
            raise ValueError("PASSWORD_RESET_TOKEN_TTL_MINUTES 必须在 5–120 之间")
        if not 1 <= self.email_verify_token_ttl_hours <= 72:
            raise ValueError("EMAIL_VERIFY_TOKEN_TTL_HOURS 必须在 1–72 之间")
        if not 1 <= self.password_reset_requests_per_hour <= 60:
            raise ValueError("PASSWORD_RESET_REQUESTS_PER_HOUR 必须在 1–60 之间")
        if self.app_env is AppEnv.production and self.mail_backend is MailBackend.fake:
            raise ValueError("生产环境禁止 MAIL_BACKEND=fake（会留下可用令牌文件）")
        return self

    @model_validator(mode="after")
    def _validate_shopping_affiliate(self) -> Settings:
        """联盟接入的边界值与"配了一半"在**构造期**处理。

        两类问题在这里拦：

        1. **配了一半**（只填了 app_key 没填 secret 之类）。留到运行期的话，
           表现是"这个平台永远查不出东西"，而真实原因是缺一个密钥 ——
           这是最难查的一类故障。宁可启动失败并说清楚缺哪一项。
        2. **网关不是 https**。签名参数会跟着请求一起走，明文 HTTP 等于把
           签名与 app_key 送给链路上的任何人。

        错误消息只写**配置项名**，不回显值：值可能是密钥。
        """
        if not 0 < self.shopping_affiliate_timeout_s <= 60:
            raise ValueError("SHOPPING_AFFILIATE_TIMEOUT_S 必须在 0–60 秒之间")
        if self.shopping_affiliate_cache_ttl_s < 0:
            raise ValueError("SHOPPING_AFFILIATE_CACHE_TTL_S 不能为负（0 表示关闭缓存）")
        if self.taobao_union_material_id < 0:
            raise ValueError("TAOBAO_UNION_MATERIAL_ID 不能为负")

        for name, value in (
            ("TAOBAO_UNION_GATEWAY", self.taobao_union_gateway),
            ("JD_UNION_GATEWAY", self.jd_union_gateway),
            ("PDD_DDK_GATEWAY", self.pdd_ddk_gateway),
        ):
            if value.strip() and not value.strip().startswith("https://"):
                raise ValueError(f"{name} 必须是 https:// 地址")

        self._require_complete(
            "淘宝联盟",
            ("TAOBAO_UNION_APP_KEY", self.taobao_union_app_key),
            ("TAOBAO_UNION_APP_SECRET", self.taobao_union_app_secret),
            ("TAOBAO_UNION_ADZONE_ID", self.taobao_union_adzone_id),
        )
        self._require_complete(
            "京东联盟",
            ("JD_UNION_APP_KEY", self.jd_union_app_key),
            ("JD_UNION_APP_SECRET", self.jd_union_app_secret),
            ("JD_UNION_ACCESS_TOKEN", self.jd_union_access_token),
        )
        self._require_complete(
            "多多进宝",
            ("PDD_DDK_CLIENT_ID", self.pdd_ddk_client_id),
            ("PDD_DDK_CLIENT_SECRET", self.pdd_ddk_client_secret),
        )
        return self

    @staticmethod
    def _require_complete(label: str, *items: tuple[str, str]) -> None:
        """一组密钥要么全填，要么全空；只填一部分视为配置错误。"""
        filled = [name for name, value in items if value.strip()]
        if filled and len(filled) != len(items):
            missing = [name for name, value in items if not value.strip()]
            raise ValueError(f"{label}配置不完整：缺少 {', '.join(missing)}（要么全部填写，要么全部留空）")

    @property
    def taobao_union_configured(self) -> bool:
        return bool(
            self.taobao_union_app_key.strip()
            and self.taobao_union_app_secret.strip()
            and self.taobao_union_adzone_id.strip()
        )

    @property
    def jd_union_configured(self) -> bool:
        return bool(
            self.jd_union_app_key.strip()
            and self.jd_union_app_secret.strip()
            and self.jd_union_access_token.strip()
        )

    @property
    def pdd_ddk_configured(self) -> bool:
        return bool(self.pdd_ddk_client_id.strip() and self.pdd_ddk_client_secret.strip())

    @property
    def shopping_affiliate_platforms(self) -> tuple[str, ...]:
        """已接入的平台 id（按固定的展示顺序）。空元组 = 一个都没接。"""
        platforms: list[str] = []
        if self.taobao_union_configured:
            platforms.extend(("taobao", "tmall"))
        if self.jd_union_configured:
            platforms.append("jd")
        if self.pdd_ddk_configured:
            platforms.append("pdd")
        return tuple(platforms)

    @field_validator("trusted_proxies")
    @classmethod
    def _validate_trusted_proxies(cls, value: str) -> str:
        """在**构造期**把 CIDR 解析一遍。

        写错的网段（`10.0.0.1/33`、`proxy`）如果留到请求期才炸，就是每个请求都
        异常一次；而更糟的一种写法是"解析失败就当作信任所有人"。这里让启动直接失败。
        错误消息只给**位置序号**，不回显值 —— 它可能是不该出现在日志里的内网拓扑。
        """
        raw = (value or "").strip()
        if not raw:
            return ""
        for index, item in enumerate(raw.split(","), start=1):
            entry = item.strip()
            if not entry:
                raise ValueError(f"TRUSTED_PROXIES 第 {index} 项为空（逗号分隔，不要留空项）")
            try:
                ipaddress.ip_network(entry, strict=False)
            except ValueError as exc:
                raise ValueError(
                    f"TRUSTED_PROXIES 第 {index} 项不是合法的 IP 或 CIDR"
                ) from exc
        return ",".join(item.strip() for item in raw.split(","))

    @model_validator(mode="after")
    def _guard_production_baseline(self) -> Settings:
        """生产环境的**底线配置**缺失时拒绝启动（Phase 14）。

        这里不重复 `_guard_development_identity` / `_guard_cookie_security` 的判断，
        只补两件"配错了会静默降级"的事：

        1. 没有 `DATABASE_URL` —— 应用能起来、`/health` 报 `not_configured`，
           然后所有业务接口 500。生产环境带着一个永远不可用的数据库启动，
           不是"降级可用"，是"看起来在线"。
        2. `CORS_ORIGINS` 还是开发默认值（`http://localhost:3000`）——
           写操作要过 `Origin` 白名单，真实域名不在里面就是**全站写操作 403**；
           而如果真实域名恰好被加进去、localhost 又留着，等于允许本机页面跨站写。
           两者都该在启动时暴露，而不是等用户点"保存"。
        """
        if self.app_env is not AppEnv.production:
            return self

        if not self.database_configured:
            raise ValueError("生产环境必须配置 DATABASE_URL：不能以'数据库未配置'状态启动")

        origins = self.cors_origin_list
        if not origins:
            raise ValueError("生产环境必须显式配置 CORS_ORIGINS（写操作的 Origin 白名单）")

        unsafe = [origin for origin in origins if not _is_production_origin(origin)]
        if unsafe:
            # 只报条数与要求，不回显具体值（配置值不进日志是本项目的既有约定）
            raise ValueError(
                f"生产环境的 CORS_ORIGINS 有 {len(unsafe)} 项不是 https 公网地址："
                "必须写成 https://<域名>，不能是 http、localhost 或回环地址"
            )
        return self

    @model_validator(mode="after")
    def _validate_worker_limits(self) -> Settings:
        """清理 Worker 的边界同样在构造期校验。

        这些值写错不会立刻报错，只会表现成"清理永远跑不完"或"每轮什么都不做"：
        `WORKER_MAX_ITEMS_PER_RUN=0` 会让任务看起来成功但永远零清理，
        `WORKER_BATCH_SIZE` 过大则可能一次锁住太多行。静默的错误最难查，
        所以宁可让 Worker 启动即失败。
        """
        if not 1 <= self.worker_batch_size <= 1000:
            raise ValueError("WORKER_BATCH_SIZE 必须在 1–1000 之间")
        if not 1 <= self.worker_max_items_per_run <= 10000:
            raise ValueError("WORKER_MAX_ITEMS_PER_RUN 必须在 1–10000 之间")
        # 刻意**不要求** MAX_ITEMS >= BATCH_SIZE：每批实际取
        # `min(BATCH_SIZE, 剩余额度)`（Phase 13），所以"上限比一批还小"是完全有效的
        # 配置（想每轮只做一点时用它）。上一版在这里报错，等于禁掉了一个正确用法。
        if not 1 <= self.worker_run_deadline_s <= 3600:
            raise ValueError("WORKER_RUN_DEADLINE_S 必须在 1–3600 秒之间")
        if not 10 <= self.worker_interval_s <= 86400:
            raise ValueError("WORKER_INTERVAL_S 必须在 10–86400 秒之间")
        if not 1 <= self.worker_file_max_attempts <= 20:
            raise ValueError("WORKER_FILE_MAX_ATTEMPTS 必须在 1–20 之间")
        if not 1 <= self.worker_file_backoff_base_s <= 86400:
            raise ValueError("WORKER_FILE_BACKOFF_BASE_S 必须在 1–86400 秒之间")
        if self.worker_file_backoff_max_s < self.worker_file_backoff_base_s:
            raise ValueError("WORKER_FILE_BACKOFF_MAX_S 不能小于 WORKER_FILE_BACKOFF_BASE_S")
        if not 1 <= self.worker_run_retention_days <= 365:
            # 下限 1 天：把保留期设成 0 会删掉"刚才还在跑"的记录，
            # 等于把观测手段本身变成故障源。
            raise ValueError("WORKER_RUN_RETENTION_DAYS 必须在 1–365 天之间")
        # 两个保留期同样不接受 0：会话与令牌"刚失效就消失"会让排障失去唯一线索，
        # 而保留一天的代价只是几行记录。
        if not 1 <= self.session_retention_days <= 365:
            raise ValueError("SESSION_RETENTION_DAYS 必须在 1–365 天之间")
        if not 1 <= self.auth_token_retention_days <= 365:
            raise ValueError("AUTH_TOKEN_RETENTION_DAYS 必须在 1–365 天之间")
        # 下限 50%：设成 5% 只会让健康检查永久红，反而没人再看它。
        if not 50 <= self.worker_disk_warn_percent <= 99:
            raise ValueError("WORKER_DISK_WARN_PERCENT 必须在 50–99 之间")
        if not 1 <= self.admin_audit_retention_days <= 3650:
            raise ValueError("ADMIN_AUDIT_RETENTION_DAYS 必须在 1–3650 天之间")
        return self

    @field_validator("auth_hash_concurrency")
    @classmethod
    def _validate_auth_hash_concurrency(cls, value: int) -> int:
        """范围校验必须发生在**构造期**（§8.3）。

        写成启动期失败而不是运行期检查：等第一个登录请求发现"上限是 20"时，
        20 路 Argon2 可能已经把机器压到换页 —— 那时再报错只是记录事故。
        """
        if not AUTH_HASH_CONCURRENCY_MIN <= value <= AUTH_HASH_CONCURRENCY_MAX:
            raise ValueError(
                f"AUTH_HASH_CONCURRENCY 必须在 {AUTH_HASH_CONCURRENCY_MIN}–"
                f"{AUTH_HASH_CONCURRENCY_MAX} 之间（当前 {value}）"
            )
        return value

    @field_validator("max_upload_bytes")
    @classmethod
    def _validate_max_upload_bytes(cls, value: int) -> int:
        """太小会把正常手机照片挡在外面，太大等于给内存放大留了口子。"""
        if not 64 * 1024 <= value <= 20 * 1024 * 1024:
            raise ValueError("MAX_UPLOAD_BYTES 必须在 64 KiB–20 MiB 之间")
        return value

    @field_validator("max_image_side", "max_image_pixels")
    @classmethod
    def _validate_positive_limits(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("图片尺寸/像素上限必须为正整数")
        return value

    @field_validator("multipart_overhead_bytes")
    @classmethod
    def _validate_overhead(cls, value: int) -> int:
        """余量必须为正：为 0 时"刚好 5 MiB 的图片"会被 multipart 包装顶出上限。"""
        if value <= 0:
            raise ValueError("MULTIPART_OVERHEAD_BYTES 必须为正整数")
        return value

    @property
    def upload_root(self) -> Path:
        """上传根目录的绝对路径（相对值一律按仓库根解释，不按 CWD）。"""
        path = Path(self.upload_dir).expanduser()
        return path if path.is_absolute() else (_REPO_ROOT / path)

    @property
    def export_root(self) -> Path:
        """导出文件的私有根目录。与上传根**必须不同**，否则图片/导出混放。"""
        path = Path(self.export_dir).expanduser()
        resolved = path if path.is_absolute() else (_REPO_ROOT / path)
        if resolved.resolve() == self.upload_root.resolve():
            raise ValueError("EXPORT_DIR 不能与 UPLOAD_DIR 相同")
        return resolved

    @property
    def mail_outbox_root(self) -> Path:
        """fake 邮件后端的落盘目录（不是邮箱，别指望它像邮箱）。"""
        path = Path(self.mail_fake_outbox_dir).expanduser()
        return path if path.is_absolute() else (_REPO_ROOT / path)

    @property
    def max_request_bytes(self) -> int:
        """入口层允许的**实际请求体**字节数（不是 `Content-Length` 声明值）。

        由文件上限派生而不是单独配置：两个独立旋钮必然漂移，而漂移的方向通常是
        "入口比端点宽" —— 那时端点级的 413 永远等不到，超大 body 已经落到临时文件。
        """
        return self.max_upload_bytes + self.multipart_overhead_bytes

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    @property
    def trusted_proxy_networks(self) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        """解析后的可信代理网段。构造期已校验过，这里不会抛。"""
        return tuple(
            ipaddress.ip_network(item.strip(), strict=False)
            for item in self.trusted_proxies.split(",")
            if item.strip()
        )

    @property
    def database_configured(self) -> bool:
        return bool(self.database_url)

    @property
    def online_model_configured(self) -> bool:
        """在线模型是否**真的**可以发起请求。

        三个条件缺一不可：端点地址、模型名、API Key。`online_model_provider`
        只是展示用的厂商标识，不参与判定 —— 把"写了 vendor 名字"当成已配置，
        会让一个没有地址的配置看起来可用。
        """
        return bool(
            self.online_model_base_url and self.online_model_name and self.online_model_api_key
        )

    @property
    def personal_model_keys_enabled(self) -> bool:
        """BYOK 是否可用（主密钥是否已配置）。只影响"个人模型"这条能力。"""
        return bool(self.model_key_master_secret)

    @property
    def mail_delivery_enabled(self) -> bool:
        """邮件通道是否**真的**能投递一封带令牌的信。

        只有 fake 且非生产才算可用：生产环境 `build_mailer` 恒返回
        `DisabledMailer`（第二道保险），即使有人绕过配置校验把 fake 带进来，
        这里也必须报 false —— 否则界面会显示"已发送"，而信只落在本机文件里。
        """
        return self.app_env is not AppEnv.production and self.mail_backend is MailBackend.fake

    @property
    def development_identity_allowed(self) -> bool:
        """开发身份是否可用。三个条件同时满足才行，缺一即为"无身份"。"""
        return (
            self.app_env is AppEnv.development
            and self.dev_user_enabled
            and bool(self.dev_user_public_id)
        )

    @property
    def auth_mode(self) -> str:
        """当前的身份来源模式，给日志与 /health 用。

        - `development_identity`：开发注入，**不是认证**
        - `unauthenticated`：未接入认证且开发身份不可用 → 需要身份的接口全部 401
        """
        return "development_identity" if self.development_identity_allowed else "unauthenticated"

    def safe_summary(self) -> dict[str, object]:
        """可安全写入日志的配置概览 —— 只暴露布尔与枚举，不暴露密钥。"""
        return {
            "app_env": self.app_env.value,
            "database_configured": self.database_configured,
            "llm_provider": self.llm_provider.value,
            "online_model_configured": self.online_model_configured,
            "online_model_provider": self.online_model_provider or None,
            "ollama_base_url": self.ollama_base_url,
            "ollama_model": self.ollama_model,
            "privacy_mode": self.privacy_mode.value,
            # 明确写出"当前身份来自开发注入"，避免被误读成已接入认证
            "auth_mode": self.auth_mode,
            # 只报"配了几个网段"，不报网段本身：内网拓扑同样不该进日志
            "trusted_proxies_configured": bool(self.trusted_proxy_networks),
            # 只报是否可用，不报主密钥本身
            "personal_model_keys_enabled": self.personal_model_keys_enabled,
            # 邮件通道是否真的能投递（生产恒 false）。只报布尔，不报后端细节
            "mail_delivery_enabled": self.mail_delivery_enabled,
            "account_deletion_enabled": self.account_deletion_enabled,
            "shopping_enabled": self.shopping_enabled,
            # 只报"接了哪几个平台"，不报任何密钥、pid 或令牌
            "shopping_affiliate_platforms": list(self.shopping_affiliate_platforms),
        }


def get_settings() -> Settings:
    """返回配置单例（uvicorn --reload 下仍能读到最新值，故不做 lru_cache）。"""
    return Settings()
