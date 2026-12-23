"""用户的个人模型配置（BYOK）：增删改、选择、测试连接。

## 每一条查询都带 user_id

`_get_owned()` 是唯一取配置的入口，签名里必须给 `ctx`。没有"按 id 取配置"的
公开方法 —— 那种方法一旦存在，某个路由迟早会忘记加 `user_id` 条件。
别人的配置与不存在的配置返回**同一个 404**，不提供"这个 id 存在但不属于你"的信息。

## 密钥只在三个瞬间存在

1. 请求体进来时（写入）；
2. 加密前的一瞬（`secret_ciphertext` 只存密文）；
3. 调用供应商前解密出来交给适配器（不落任何变量超过一次调用）。

响应、日志、异常里都没有它：`UserModelConfig` 永远不会被直接序列化，
schema 只挑白名单字段。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlparse

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DbSession

from app.core.config import Settings
from app.core.errors import (
    ModelConfigConflict,
    ModelKeyRequired,
    ModelKeysUnavailable,
    NotFoundError,
)
from app.core.model_key_crypto import ModelKeyBox
from app.core.user_context import UserContext
from app.llm import LlmClient, LlmError, TextRequest, VisionRequest
from app.llm.providers.openai_compat import OpenAiCompatibleProvider
from app.models.enums import ModelSource, ModelTestStatus
from app.models.model_catalog import ModelCatalogEntry, ModelProvider
from app.models.user_model import UserModelConfig, UserModelSelection
from app.services import model_catalog_service, settings_service

logger = logging.getLogger(__name__)

#: 每人最多几条个人配置。够"一个文本 + 一个视觉 + 备用"，又不至于变成密钥仓库。
MAX_CONFIGS_PER_USER = 5
MAX_DISPLAY_NAME = 64
MAX_MODEL_KEY = 100


class _TestProbe(BaseModel):
    """测试连接的最小结构：只验"能不能按 JSON 回话"。"""

    answer: str


@dataclass(frozen=True)
class ResolvedConfig:
    """解析结果：调用需要的全部字段（含解密后的 Key，只活到这次调用结束）。"""

    config: UserModelConfig
    provider: ModelProvider
    entry: ModelCatalogEntry
    api_key: str


#: 文本探针的输出上限。够一个严格 JSON 对象，又不会因为供应商忽略
#: "关闭思考"而无限生成；**仍然是有界的一次数百 token 以内调用**。
PROBE_MAX_OUTPUT_TOKENS = 256


def is_deepseek_endpoint(provider: ModelProvider) -> bool:
    """只有**明确的** DeepSeek 端点才附加 DeepSeek 专有参数。

    判据是登记的 slug 或官方主机名；不按模型名猜，也不把这个键发给
    其它 OpenAI 兼容供应商（它们可能因未知字段直接 400）。
    """
    if (provider.slug or "").strip().lower() == "deepseek":
        return True
    host = (urlparse(provider.base_url).hostname or "").strip().lower()
    return host == "api.deepseek.com"


def _box(settings: Settings) -> ModelKeyBox:
    if not settings.personal_model_keys_enabled:
        raise ModelKeysUnavailable()
    try:
        return ModelKeyBox(settings.model_key_master_secret)
    except ModelKeysUnavailable as exc:  # pragma: no cover - 已被上面的开关挡住
        raise ModelKeysUnavailable(str(exc)) from exc


def _get_owned(db: DbSession, ctx: UserContext, config_id: int) -> UserModelConfig:
    config = db.execute(
        select(UserModelConfig).where(
            UserModelConfig.id == config_id,
            UserModelConfig.user_id == ctx.user_id,
        )
    ).scalar_one_or_none()
    if config is None:
        raise NotFoundError("模型配置不存在")
    return config


def _require_https(provider: ModelProvider) -> None:
    """个人 Key 只能发往 HTTPS 端点 —— **没有例外**。

    `is_local_service` 只表示"管理员登记的是本机/内网服务"，不构成
    "可以把个人 Key 发进明文信道"的许可。本机模型的认证方案后续单独提供，
    本批不扩大实现。历史数据（登记规则生效前写入的 HTTP 端点）在运行时
    同样被这里挡住：保存、选择、测试、调用都过这一关。
    """
    if not provider.base_url.startswith("https://"):
        raise ModelConfigConflict("个人 Key 只能用于 HTTPS 端点；本机 HTTP 端点不支持个人 Key")


def _validate_target(
    db: DbSession, *, provider_id: int, model_key: str
) -> tuple[ModelProvider, ModelCatalogEntry]:
    """端点与模型都必须存在、启用，且端点允许个人 Key。

    ## HTTPS 闸门

    个人 Key 一律只走 HTTPS。HTTP 端点可以留在管理员目录里（本机服务、
    未来独立认证），但**不能绑定、也不能发送个人 Key**。
    """
    provider = db.get(ModelProvider, provider_id)
    if provider is None or not provider.enabled:
        raise ModelConfigConflict("该供应商当前不可用")
    if not provider.allow_personal_key:
        raise ModelConfigConflict("该供应商不允许使用个人 Key")
    _require_https(provider)
    entry = model_catalog_service.find_entry(db, provider_id, model_key)
    if entry is None or not entry.enabled:
        raise ModelConfigConflict("该模型不在供应商目录中，或已被停用")
    return provider, entry


def list_configs(db: DbSession, ctx: UserContext) -> list[UserModelConfig]:
    rows = db.execute(
        select(UserModelConfig)
        .where(UserModelConfig.user_id == ctx.user_id)
        .order_by(UserModelConfig.id)
    ).scalars()
    return list(rows)


def create_config(
    db: DbSession,
    ctx: UserContext,
    *,
    settings: Settings,
    provider_id: int,
    model_key: str,
    display_name: str,
    api_key: str,
) -> UserModelConfig:
    box = _box(settings)
    key = (api_key or "").strip()
    if not key:
        raise ModelKeyRequired()
    name = (display_name or "").strip()
    if not name:
        raise ModelConfigConflict("请填写展示名称")
    if len(name) > MAX_DISPLAY_NAME or len(model_key) > MAX_MODEL_KEY:
        raise ModelConfigConflict("展示名称或模型标识过长")

    _validate_target(db, provider_id=provider_id, model_key=model_key)

    if len(list_configs(db, ctx)) >= MAX_CONFIGS_PER_USER:
        raise ModelConfigConflict(f"个人模型最多 {MAX_CONFIGS_PER_USER} 个，请先删除不用的")

    config = UserModelConfig(
        user_id=ctx.user_id,
        provider_id=provider_id,
        model_key=model_key,
        display_name=name,
        secret_ciphertext=box.encrypt(key, user_id=ctx.user_id),
    )
    db.add(config)
    try:
        db.flush()
    except IntegrityError as exc:
        raise ModelConfigConflict("同名配置已存在，请换一个展示名称") from exc
    return config


def update_config(
    db: DbSession,
    ctx: UserContext,
    config_id: int,
    *,
    settings: Settings,
    display_name: str | None = None,
    model_key: str | None = None,
    api_key: str | None = None,
    enabled: bool | None = None,
) -> UserModelConfig:
    config = _get_owned(db, ctx, config_id)

    if model_key is not None and model_key != config.model_key:
        _validate_target(db, provider_id=config.provider_id, model_key=model_key)
        config.model_key = model_key

    if display_name is not None:
        name = display_name.strip()
        if not name:
            raise ModelConfigConflict("展示名称不能为空")
        config.display_name = name

    # 空白 = 保留原密钥。要清空密钥只有删除配置这一条路（并要求明确确认）。
    if api_key is not None and api_key.strip():
        config.secret_ciphertext = _box(settings).encrypt(api_key.strip(), user_id=ctx.user_id)
        # 换 Key 后旧结论全部作废：断言"这个 Key 能看图"必须重新验证
        config.vision_verified = False
        config.last_test_at = None
        config.last_test_status = None
        config.last_test_error_class = None

    if enabled is not None:
        config.enabled = enabled

    try:
        db.flush()
    except IntegrityError as exc:
        raise ModelConfigConflict("同名配置已存在，请换一个展示名称") from exc
    return config


def delete_config(db: DbSession, ctx: UserContext, config_id: int) -> None:
    config = _get_owned(db, ctx, config_id)
    selection = get_selection(db, ctx)
    if selection is not None:
        # 先把引用清掉，再删行：外键是 SET NULL，但 selection 的 CHECK 不允许
        # "personal + 空引用"，所以顺序不能倒。
        if selection.text_config_id == config.id:
            selection.text_source = ModelSource.none.value
            selection.text_config_id = None
        if selection.vision_config_id == config.id:
            selection.vision_source = ModelSource.none.value
            selection.vision_config_id = None
    db.delete(config)
    db.flush()


def get_selection(db: DbSession, ctx: UserContext) -> UserModelSelection | None:
    return db.execute(
        select(UserModelSelection).where(UserModelSelection.user_id == ctx.user_id)
    ).scalar_one_or_none()


def _ensure_selection(db: DbSession, ctx: UserContext) -> UserModelSelection:
    selection = get_selection(db, ctx)
    if selection is not None:
        return selection
    selection = UserModelSelection(user_id=ctx.user_id)
    db.add(selection)
    db.flush()
    return selection


def _validate_source(
    db: DbSession,
    ctx: UserContext,
    *,
    settings: Settings,
    source: str,
    config_id: int | None,
) -> None:
    if source == ModelSource.personal.value:
        if config_id is None:
            raise ModelConfigConflict("选择个人模型时必须指定配置")
        config = _get_owned(db, ctx, config_id)
        if not config.enabled:
            raise ModelConfigConflict("该配置已停用，启用后才能选择")
        _validate_target(db, provider_id=config.provider_id, model_key=config.model_key)
        return
    if config_id is not None:
        raise ModelConfigConflict("只有个人模型才需要指定配置")
    if source == ModelSource.public.value:
        if not settings.online_model_configured:
            raise ModelConfigConflict("服务端未配置公共模型")
        if not settings_service.is_public_model_enabled(db):
            raise ModelConfigConflict("管理员已关闭公共模型")


def set_selection(
    db: DbSession,
    ctx: UserContext,
    *,
    settings: Settings,
    text_source: str,
    text_config_id: int | None,
    vision_source: str,
    vision_config_id: int | None,
) -> UserModelSelection:
    _validate_source(
        db, ctx, settings=settings, source=text_source, config_id=text_config_id
    )
    _validate_source(
        db, ctx, settings=settings, source=vision_source, config_id=vision_config_id
    )
    selection = _ensure_selection(db, ctx)
    selection.text_source = text_source
    selection.text_config_id = text_config_id if text_source == "personal" else None
    selection.vision_source = vision_source
    selection.vision_config_id = vision_config_id if vision_source == "personal" else None
    db.flush()
    return selection


# ---------------------------------------------------------------------------
# 解析：把"用户选了什么"变成"这一次调用用哪个 Key"
# ---------------------------------------------------------------------------


def resolve_personal(
    db: DbSession, ctx: UserContext, config_id: int, *, settings: Settings
) -> ResolvedConfig:
    config = _get_owned(db, ctx, config_id)
    if not config.enabled:
        raise ModelConfigConflict("该配置已停用")
    provider, entry = _validate_target(
        db, provider_id=config.provider_id, model_key=config.model_key
    )
    return ResolvedConfig(
        config=config,
        provider=provider,
        entry=entry,
        api_key=decrypt_key(settings, config),
    )


def decrypt_key(settings: Settings, config: UserModelConfig) -> str:
    return _box(settings).decrypt(config.secret_ciphertext, user_id=config.user_id)


# ---------------------------------------------------------------------------
# 测试连接（用户显式触发，有界、限流、只记类别）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TestOutcome:
    status: str
    provider_label: str
    model: str
    latency_ms: int | None
    error_class: str | None
    vision_verified: bool


def _record_test(
    db: DbSession,
    config: UserModelConfig,
    *,
    ok: bool,
    error_class: str | None,
    latency_ms: int | None,
    vision_ok: bool | None = None,
) -> None:
    config.last_test_at = datetime.now(UTC)
    config.last_test_status = ModelTestStatus.ok.value if ok else ModelTestStatus.failed.value
    config.last_test_error_class = None if ok else error_class
    if vision_ok is not None:
        # 只有真正跑过视觉探针并成功，才把"能看图"记为已验证。
        # 文本测试成功**不**改变这一列 —— 这正是"Key 有效 ≠ 视觉已验证"。
        config.vision_verified = bool(vision_ok)
    db.flush()


def test_text(
    db: DbSession, ctx: UserContext, config_id: int, *, settings: Settings
) -> TestOutcome:
    config = _get_owned(db, ctx, config_id)
    provider = db.get(ModelProvider, config.provider_id)
    entry = model_catalog_service.find_entry(db, config.provider_id, config.model_key)
    if provider is None or entry is None or not provider.enabled or not entry.enabled:
        raise ModelConfigConflict("该供应商或模型当前不可用")
    # 历史 HTTP 配置也不能借"测试连接"把 Key 发出去
    _require_https(provider)

    api_key = decrypt_key(settings, config)
    client = LlmClient(
        # 测试连接只发一次：重试会把"偶发失败"演成"看起来慢但可用"
        settings.model_copy(
            update={
                "llm_max_retries": 0,
                "llm_max_output_tokens": PROBE_MAX_OUTPUT_TOKENS,
            }
        ),
        provider=OpenAiCompatibleProvider(
            base_url=provider.base_url,
            api_key=api_key,
            model=entry.model_key,
            max_response_bytes=settings.llm_max_response_bytes,
            vision=False,
            # DeepSeek 默认开思考；探针必须显式关掉，否则 64/256 token 可能
            # 全被推理吃掉，把"能连通"误判成"输出不可用"。
            thinking_disabled=is_deepseek_endpoint(provider),
        ),
    )
    probe_prompt = '只输出一个 JSON 对象，形如 {"answer":"ok"}，不要输出任何其他内容。'

    try:
        result = client.generate_structured(
            TextRequest(
                prompt=probe_prompt,
                temperature=0.0,
                max_output_tokens=PROBE_MAX_OUTPUT_TOKENS,
            ),
            _TestProbe,
            total_timeout_s=min(15.0, settings.llm_total_timeout_s),
        )
    except LlmError as exc:
        _record_test(db, config, ok=False, error_class=type(exc).__name__, latency_ms=None)
        return TestOutcome(
            status=ModelTestStatus.failed.value,
            provider_label=provider.display_name,
            model=entry.model_key,
            latency_ms=None,
            error_class=exc.category.value,
            vision_verified=config.vision_verified,
        )
    finally:
        client.close()

    _record_test(db, config, ok=True, error_class=None, latency_ms=result.latency_ms)
    return TestOutcome(
        status=ModelTestStatus.ok.value,
        provider_label=provider.display_name,
        model=entry.model_key,
        latency_ms=result.latency_ms,
        error_class=None,
        vision_verified=config.vision_verified,
    )


def test_vision(
    db: DbSession,
    ctx: UserContext,
    config_id: int,
    *,
    settings: Settings,
    image: bytes,
    media_type: str,
) -> TestOutcome:
    """视觉探针：用户上传一张自己的图，跑一次同款识别请求。

    这不是"验证 Key 有效"，而是验证"这个模型在这个端点上真的能看图" ——
    后者只能靠真的发一张图。失败时不会把 `vision_verified` 置真。
    """
    from app.services.item_draft import (
        VISION_SYSTEM_PROMPT,
        VISION_USER_PROMPT,
        VisionDraftResult,
    )

    config = _get_owned(db, ctx, config_id)
    provider = db.get(ModelProvider, config.provider_id)
    entry = model_catalog_service.find_entry(db, config.provider_id, config.model_key)
    if provider is None or entry is None or not provider.enabled or not entry.enabled:
        raise ModelConfigConflict("该供应商或模型当前不可用")
    if not entry.supports_vision:
        raise ModelConfigConflict("该模型在目录中未声明支持图片输入")
    if len(image) > settings.llm_max_image_bytes:
        raise ModelConfigConflict("图片超过大小上限")
    # 与文本测试同一条闸门：视觉探针也绝不把 Key 发往 HTTP
    _require_https(provider)

    client = LlmClient(
        settings.model_copy(update={"llm_max_retries": 0, "llm_max_output_tokens": 256}),
        provider=OpenAiCompatibleProvider(
            base_url=provider.base_url,
            api_key=decrypt_key(settings, config),
            model=entry.model_key,
            max_response_bytes=settings.llm_max_response_bytes,
            vision=True,
            thinking_disabled=is_deepseek_endpoint(provider),
        ),
    )
    try:
        result = client.generate_structured_vision(
            VisionRequest(
                image=image,
                media_type=media_type,
                prompt=VISION_USER_PROMPT,
                system=VISION_SYSTEM_PROMPT,
                max_output_tokens=min(256, settings.llm_max_output_tokens),
            ),
            VisionDraftResult,
            total_timeout_s=settings.draft_vision_timeout_s,
        )
    except LlmError as exc:
        _record_test(
            db, config, ok=False, error_class=type(exc).__name__, latency_ms=None, vision_ok=False
        )
        return TestOutcome(
            status=ModelTestStatus.failed.value,
            provider_label=provider.display_name,
            model=entry.model_key,
            latency_ms=None,
            error_class=exc.category.value,
            vision_verified=False,
        )
    finally:
        client.close()

    _record_test(
        db, config, ok=True, error_class=None, latency_ms=result.latency_ms, vision_ok=True
    )
    return TestOutcome(
        status=ModelTestStatus.ok.value,
        provider_label=provider.display_name,
        model=entry.model_key,
        latency_ms=result.latency_ms,
        error_class=None,
        vision_verified=True,
    )
