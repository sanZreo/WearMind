"""管理员维护的供应商/模型目录（BYOK）。

## 边界

这一层只碰目录：`model_providers` 与 `model_catalog`。它**不读取**任何
`user_model_configs` 的内容 —— "管理员看不到别人的 Key"在这里是一条结构性
约束，而不是某个 if。唯一的例外是 `provider_is_referenced` 的**存在性计数**：
锁定被引用端点的地址必须知道"有没有人绑在上面"，这个查询只数行数，
不碰密文、不碰用户内容。

## 地址校验复用运行时那一份

`_validate_base_url` 直接来自 OpenAI 兼容适配器：管理员登记端点时若允许
`http://user:pass@host` 或非 http(s) 协议，运行时也一定会拒；与其两处各写一套
让它们慢慢分叉，不如让"保存时报错"与"调用时报错"是同一句话。

## 地址一旦被引用就锁定

端点的 `base_url` 决定用户的 Key 发到哪里。一个用户绑了 Key 之后管理员原地
改地址，等于把用户的 Key 静默改发到另一个主机 —— 这在语义上就是密钥外泄。
所以：**被个人配置引用的端点不允许原地换地址**；要换地址就新建端点，让用户
重新选择并确认。改地址被拒时连"新地址"都不进日志（调用方拿到的消息里没有它）。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DbSession

from app.core.errors import AdminOperationConflict, NotFoundError
from app.llm.providers.openai_compat import _validate_base_url
from app.models.model_catalog import ModelCatalogEntry, ModelProvider
from app.models.user_model import UserModelConfig

#: 目录规模上限。这是"防手滑把一份 CSV 灌进来"，不是产品限制。
MAX_PROVIDERS = 20
MAX_MODELS_PER_PROVIDER = 50


@dataclass(frozen=True)
class ProviderWithModels:
    provider: ModelProvider
    models: tuple[ModelCatalogEntry, ...]


def provider_is_referenced(db: DbSession, provider_id: int) -> bool:
    """该端点是否已有个人配置绑在上面。**只数行数**，不读配置的任何内容。"""
    count = db.execute(
        select(func.count())
        .select_from(UserModelConfig)
        .where(UserModelConfig.provider_id == provider_id)
    ).scalar_one()
    return count > 0


def models_of(db: DbSession, provider_id: int) -> tuple[ModelCatalogEntry, ...]:
    rows = db.execute(
        select(ModelCatalogEntry)
        .where(ModelCatalogEntry.provider_id == provider_id)
        .order_by(ModelCatalogEntry.id)
    ).scalars()
    return tuple(rows)


def list_providers(db: DbSession) -> list[ProviderWithModels]:
    providers = db.execute(select(ModelProvider).order_by(ModelProvider.id)).scalars().all()
    return [ProviderWithModels(provider=row, models=models_of(db, row.id)) for row in providers]


def list_selectable(db: DbSession) -> list[ProviderWithModels]:
    """用户能看到的端点：端点启用 + 允许个人 Key + 模型启用。

    管理员把某个端点关掉，用户侧就看不到它；已经绑在上面的个人配置不会被删，
    但解析时会被拒绝（见 `model_routing`）—— 停用与删除是两件事。
    """
    providers = (
        db.execute(
            select(ModelProvider)
            .where(ModelProvider.enabled.is_(True), ModelProvider.allow_personal_key.is_(True))
            .order_by(ModelProvider.id)
        )
        .scalars()
        .all()
    )
    result: list[ProviderWithModels] = []
    for provider in providers:
        models = tuple(entry for entry in models_of(db, provider.id) if entry.enabled)
        if models:
            result.append(ProviderWithModels(provider=provider, models=models))
    return result


def get_provider(db: DbSession, provider_id: int) -> ModelProvider:
    provider = db.get(ModelProvider, provider_id)
    if provider is None:
        raise NotFoundError("供应商不存在")
    return provider


def create_provider(
    db: DbSession,
    *,
    slug: str,
    display_name: str,
    base_url: str,
    note: str | None = None,
    is_local_service: bool = False,
) -> ModelProvider:
    slug = slug.strip().lower()
    if not slug or not slug.replace("-", "").isalnum():
        raise AdminOperationConflict("slug 只能包含小写字母、数字与连字符")
    if db.execute(select(ModelProvider.id).where(ModelProvider.slug == slug)).scalar() is not None:
        raise AdminOperationConflict("slug 已存在")
    if len(list_providers(db)) >= MAX_PROVIDERS:
        raise AdminOperationConflict(f"供应商数量已达上限 {MAX_PROVIDERS}")

    try:
        clean_url = _validate_base_url(base_url)
    except ValueError as exc:
        # 消息本身不含配置值
        raise AdminOperationConflict(f"端点地址不合法：{exc}") from exc
    _reject_cloud_http(clean_url, is_local_service)
    # HTTP 端点只能留在目录里（本机服务/未来独立认证），**永远不能**接受个人 Key。
    # 这里的 False 不是默认值巧合，而是与运行时闸门同一条不变量。
    personal_allowed = not clean_url.startswith("http://")

    provider = ModelProvider(
        slug=slug,
        display_name=display_name.strip() or slug,
        base_url=clean_url,
        is_local_service=is_local_service,
        allow_personal_key=personal_allowed,
        note=note,
    )
    db.add(provider)
    try:
        db.flush()
    except IntegrityError as exc:  # pragma: no cover - 上面的存在性检查已经覆盖
        raise AdminOperationConflict("slug 已存在") from exc
    return provider


def _reject_cloud_http(base_url: str, is_local_service: bool) -> None:
    """HTTP 端点必须被显式标记为本地服务，否则不能登记。

    这条规则只决定"能不能进目录"，**不是**"能不能带个人 Key 的开关"：
    个人 Key 一律只走 HTTPS，`is_local_service` 不构成例外
    （见 `user_model_service._require_https`）。登记时就拒绝未标记的
    HTTP 端点，是为了让"这是本机/内网服务"这个事实由管理员显式确认，
    而不是靠地址长得像不像来判断。
    """
    if base_url.startswith("https://"):
        return
    if not is_local_service:
        raise AdminOperationConflict(
            "HTTP 端点必须标记为「本机服务」才能登记；个人 Key 只支持 HTTPS"
        )


def update_provider(
    db: DbSession,
    provider_id: int,
    *,
    display_name: str | None = None,
    base_url: str | None = None,
    enabled: bool | None = None,
    allow_personal_key: bool | None = None,
    is_local_service: bool | None = None,
    note: str | None = None,
) -> ModelProvider:
    provider = get_provider(db, provider_id)
    if display_name is not None:
        provider.display_name = display_name.strip() or provider.slug

    final_url = provider.base_url
    url_changed = False
    if base_url is not None:
        try:
            candidate = _validate_base_url(base_url)
        except ValueError as exc:
            raise AdminOperationConflict(f"端点地址不合法：{exc}") from exc
        if candidate != provider.base_url:
            # 地址锁：已有个人配置引用的端点不允许原地换地址 —— 那等于把
            # 用户的 Key 静默改发到另一个主机。换地址 = 新建端点 + 用户重选。
            if provider_is_referenced(db, provider.id):
                raise AdminOperationConflict(
                    "该端点已被个人模型配置引用，不能原地更换地址；"
                    "请新建端点，并让用户重新选择"
                )
            final_url = candidate
            url_changed = True

    final_local = provider.is_local_service if is_local_service is None else is_local_service
    # 历史行的改名/启停不该被"登记规则"卡住；只有涉及地址或本机标记的写入才复核它，
    # 否则管理员连一个坏掉的 HTTP 行都停不掉。
    if url_changed or is_local_service is not None:
        _reject_cloud_http(final_url, final_local)
    final_personal = (
        provider.allow_personal_key if allow_personal_key is None else allow_personal_key
    )
    # HTTP 端点永远不能带个人 Key。只在"想把 HTTP 变成能带 Key"的两种写操作上拒绝：
    # 显式打开开关，或把地址改成 HTTP。运行时闸门（`_require_https`）兜住历史行。
    if (
        final_url.startswith("http://")
        and final_personal
        and (allow_personal_key is True or url_changed)
    ):
        raise AdminOperationConflict(
            "HTTP 端点不能允许个人 Key；请同时关闭「允许个人 Key」后再提交"
        )

    if base_url is not None:
        provider.base_url = final_url
    if is_local_service is not None:
        provider.is_local_service = is_local_service
    if enabled is not None:
        provider.enabled = enabled
    if allow_personal_key is not None:
        provider.allow_personal_key = allow_personal_key
    if note is not None:
        provider.note = note
    db.flush()
    return provider


def replace_models(
    db: DbSession,
    provider_id: int,
    models: list[tuple[str, str, bool, bool]],
) -> tuple[ModelCatalogEntry, ...]:
    """用一份清单覆盖该端点的模型（`(model_key, display_name, vision, enabled)`）。

    `model_key` 落库后不建议改（用户配置里存的就是它）；这里按 key 做 upsert，
    清单里没有的条目转成"停用"而不是删除 —— 删除会让指向它的个人配置悬空。
    """
    provider = get_provider(db, provider_id)
    if len(models) > MAX_MODELS_PER_PROVIDER:
        raise AdminOperationConflict(f"单个端点最多 {MAX_MODELS_PER_PROVIDER} 个模型")

    existing = {entry.model_key: entry for entry in models_of(db, provider.id)}
    for model_key, display_name, vision, enabled in models:
        key = model_key.strip()
        if not key:
            raise AdminOperationConflict("模型标识不能为空")
        entry = existing.get(key)
        if entry is None:
            db.add(
                ModelCatalogEntry(
                    provider_id=provider.id,
                    model_key=key,
                    display_name=display_name.strip() or key,
                    supports_vision=vision,
                    enabled=enabled,
                )
            )
        else:
            entry.display_name = display_name.strip() or key
            entry.supports_vision = vision
            entry.enabled = enabled
    keep = {model_key.strip() for model_key, _, _, _ in models}
    for key, entry in existing.items():
        if key not in keep:
            entry.enabled = False
    db.flush()
    return models_of(db, provider.id)


def find_entry(db: DbSession, provider_id: int, model_key: str) -> ModelCatalogEntry | None:
    return db.execute(
        select(ModelCatalogEntry).where(
            ModelCatalogEntry.provider_id == provider_id,
            ModelCatalogEntry.model_key == model_key,
        )
    ).scalar_one_or_none()
