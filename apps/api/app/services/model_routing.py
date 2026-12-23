"""按用户解析"这一次用哪个模型"（BYOK 的接线点）。

## 三条互不回退的分支

1. `personal`：用户选了自己的配置 → 只用它。失败就把失败交出去，
   **不会**悄悄改用公共付费 Key；
2. `public`：用户选了公共模型 → 只用服务端配置的那一个；
3. `none`：什么都不配 → 返回一个"未配置"客户端，业务侧照常降级到规则结果。

反过来也一样：选了公共模型却因为配额失败，不会去借某个用户自己的 Key。

## 为什么要有缓存

`httpx2.Client` 自带连接池。每次请求都新建一个会在模型调用频繁时留下大量
短命连接。这里按"配置 id + Key 指纹 + 模型"缓存，配置一改（换 Key / 换模型 /
停用 / 删除）就淘汰对应条目 —— 缓存键里带 Key 摘要，换 Key 自然产生新键，
旧客户端由 `invalidate` 主动关闭。
"""

from __future__ import annotations

import hashlib
import logging
import threading

from sqlalchemy.orm import Session as DbSession

from app.core.config import Settings, get_settings
from app.core.errors import ModelConfigConflict, ModelKeysUnavailable
from app.core.user_context import UserContext
from app.llm import LlmClient, get_llm_client
from app.llm.providers.base import UnconfiguredProvider
from app.llm.providers.openai_compat import OpenAiCompatibleProvider
from app.models.enums import ModelSource
from app.services import settings_service, user_model_service

#: 缓存上限。超了就整体清空：这是"防止长时间运行后积累僵尸连接"，
#: 不是精确的 LRU —— 精确淘汰的复杂度不值得。
_MAX_CACHED_CLIENTS = 128


class _ClientCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: dict[tuple[object, ...], LlmClient] = {}

    def get_or_build(self, key: tuple[object, ...], factory) -> LlmClient:
        with self._lock:
            existing = self._clients.get(key)
            if existing is not None:
                return existing
        client = factory()
        with self._lock:
            if len(self._clients) >= _MAX_CACHED_CLIENTS:
                for stale in self._clients.values():
                    stale.close()
                self._clients.clear()
            self._clients[key] = client
        return client

    def invalidate(self, config_id: int) -> None:
        with self._lock:
            for key in [k for k in self._clients if k[0] == config_id]:
                self._clients.pop(key).close()

    def clear(self) -> None:
        with self._lock:
            for client in self._clients.values():
                client.close()
            self._clients.clear()


_cache = _ClientCache()


def invalidate_config(config_id: int) -> None:
    _cache.invalidate(config_id)


def reset() -> None:
    """测试用：丢掉所有缓存客户端。"""
    _cache.clear()


def _unconfigured(settings: Settings, reason: str) -> LlmClient:
    return LlmClient(
        settings,
        provider=UnconfiguredProvider(
            provider="none", model="", reason=reason
        ),
    )


def personal_client(
    db: DbSession, ctx: UserContext, config_id: int, settings: Settings
) -> LlmClient:
    resolved = user_model_service.resolve_personal(db, ctx, config_id, settings=settings)
    fingerprint = hashlib.sha256(resolved.api_key.encode("utf-8")).hexdigest()[:16]
    key = (
        resolved.config.id,
        fingerprint,
        resolved.entry.model_key,
        resolved.provider.base_url,
        resolved.entry.supports_vision,
    )

    def build() -> LlmClient:
        return LlmClient(
            settings,
            provider=OpenAiCompatibleProvider(
                base_url=resolved.provider.base_url,
                api_key=resolved.api_key,
                model=resolved.entry.model_key,
                max_response_bytes=settings.llm_max_response_bytes,
                vision=resolved.entry.supports_vision,
                # 业务调用与"测试连接"走同一套供应商策略：DeepSeek 默认开思考，
                # 推理 token 会吃掉本就不大的输出预算（识别/排序都只有 256），
                # 结果是"能连通但内容为空"。只对明确的 DeepSeek 端点关闭，
                # 其它 OpenAI 兼容端点不会收到这个字段。
                thinking_disabled=user_model_service.is_deepseek_endpoint(resolved.provider),
                # 界面上要写清"这是谁的额度"：个人配置 = 用户自己的 Key
                provider_label=resolved.provider.display_name,
                billing="personal",
            ),
        )

    return _cache.get_or_build(key, build)


def client_for(
    db: DbSession,
    ctx: UserContext,
    *,
    purpose: str,
    settings: Settings | None = None,
) -> LlmClient:
    """解析并返回客户端。`purpose` 只用于选"文本还是视觉的那一栏选择"。"""
    settings = settings or get_settings()
    selection = user_model_service.get_selection(db, ctx)
    if selection is None:
        return _public_or_none(db, settings)

    source = selection.text_source if purpose == "text" else selection.vision_source
    config_id = selection.text_config_id if purpose == "text" else selection.vision_config_id

    if source == ModelSource.personal.value and config_id is not None:
        try:
            return personal_client(db, ctx, config_id, settings)
        except (ModelConfigConflict, ModelKeysUnavailable) as exc:
            # 配置被停用/删除、端点关闭、主密钥缺失：如实"不可用"，
            # **不回退**公共付费 Key。业务侧据此降级到规则结果，
            # 而不是拿别人的额度把这次请求做完。
            logger.warning(
                "model.routing personal_unavailable reason=%s", type(exc).__name__
            )
            return _unconfigured(settings, f"个人模型暂不可用（{type(exc).__name__}）")
    if source == ModelSource.public.value:
        return _public_or_none(db, settings)
    return _public_or_none(db, settings)


def _public_or_none(db: DbSession, settings: Settings) -> LlmClient:
    """公共模型：服务端配置的那一个。未配置或被管理员关闭时返回"未配置"。"""
    if settings.llm_provider.value != "online" or not settings.online_model_configured:
        return _unconfigured(settings, "服务端未配置公共模型")
    if not settings_service.is_public_model_enabled(db):
        return _unconfigured(settings, "管理员已关闭公共模型")
    return get_llm_client()


def describe(db: DbSession, ctx: UserContext, settings: Settings) -> dict[str, object]:
    """给界面的"当前生效模型"摘要。**不含任何密钥**，只含名称与状态。"""
    selection = user_model_service.get_selection(db, ctx)
    configs = {config.id: config for config in user_model_service.list_configs(db, ctx)}

    def side(source: str, config_id: int | None) -> dict[str, object]:
        if source == ModelSource.personal.value and config_id in configs:
            config = configs[config_id]
            return {
                "source": "personal",
                "config_id": config.id,
                "label": config.display_name,
                "model": config.model_key,
                "enabled": config.enabled,
                "vision_verified": config.vision_verified,
            }
        if source == ModelSource.public.value:
            configured = (
                settings.llm_provider.value == "online" and settings.online_model_configured
            )
            return {
                "source": "public",
                "config_id": None,
                "label": settings.online_model_name if configured else None,
                "model": settings.online_model_name if configured else None,
                "enabled": configured and settings_service.is_public_model_enabled(db),
                "vision_verified": settings.online_model_vision if configured else False,
            }
        # none 或悬空引用（配置被删）都按"未选择"呈现
        return {
            "source": "none",
            "config_id": None,
            "label": None,
            "model": None,
            "enabled": False,
            "vision_verified": False,
        }

    return {
        "text": side(selection.text_source if selection else "none", selection.text_config_id if selection else None),
        "vision": side(
            selection.vision_source if selection else "none",
            selection.vision_config_id if selection else None,
        ),
        "public_available": bool(
            settings.llm_provider.value == "online" and settings.online_model_configured
        )
        and settings_service.is_public_model_enabled(db),
        "personal_keys_enabled": settings.personal_model_keys_enabled,
    }


logger = logging.getLogger(__name__)

__all__ = ["client_for", "describe", "invalidate_config", "personal_client", "reset"]
