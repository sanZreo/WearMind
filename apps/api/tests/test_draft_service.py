"""识别编排的测试（Phase 9）：能力判定、降级、以及"不创建任何东西"。

全部用桩：仓储、存储、模型都不碰真实 IO。打的是最容易自欺的三处：

| 场景 | 必须是 |
|---|---|
| 没配视觉模型 | `unavailable` + 原因，**一次模型调用都不发** |
| 适配器是 Fake | 草稿 `origin=fake`，界面据此标「测试数据」 |
| 模型输出不合法 | `failed` + `invalid_output`，**不返回半份草稿** |
| 资产不是我的 / 过期 / 文件丢了 | 都是同一个 `DraftAssetNotFound` |
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from app.core.config import Settings
from app.llm import LlmClient, TokenUsage
from app.llm.errors import LlmTimeout
from app.llm.providers import FakeProvider, UnconfiguredProvider
from app.models.draft_image import DraftImage
from app.services.draft_service import (
    STATUS_FAILED,
    STATUS_OK,
    STATUS_UNAVAILABLE,
    DraftAssetNotFound,
    DraftService,
    VisionSelection,
)
from app.services.item_draft import DraftOrigin
from app.services.llm_fallback import FallbackReason

from tests.llm_stubs import ScriptedProvider

VALID = (
    '{"name": "白色棉质衬衫", "category": "top", "color": "白色", '
    '"uncertain": ["color"], "notes": ["光线较暗"]}'
)


# ---------------------------------------------------------------------------
# 桩
# ---------------------------------------------------------------------------


class _FakePath:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read_bytes(self) -> bytes:
        return self._data


class _Storage:
    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files = dict(files or {})
        self.deleted: list[str] = []
        self.saved: list[str] = []

    def path_for(self, key: str):
        if key not in self.files:
            raise ValueError("bad key")
        return _FakePath(self.files[key])

    def save(self, data: bytes, *, extension: str) -> str:
        key = "b" * 32 + extension
        self.files[key] = data
        self.saved.append(key)
        return key

    def delete(self, key: str) -> None:
        self.deleted.append(key)
        self.files.pop(key, None)


class _Asset:
    """够用的资产行：只有编排真正读的字段。"""

    def __init__(self, asset_id: int = 1, key: str = "a" * 32 + ".jpg") -> None:
        self.id = asset_id
        self.storage_key = key
        self.content_type = "image/jpeg"


class _DraftRepo:
    def __init__(self, assets: list[_Asset] | None = None) -> None:
        self.assets = {asset.id: asset for asset in (assets or [])}
        self.purged: list[str] = []
        self.trimmed: list[str] = []
        self.created: list[dict] = []
        self.fail_with: Exception | None = None

    def get_live(self, asset_id: int):
        return self.assets.get(asset_id)

    def purge_expired(self) -> list[str]:
        return list(self.purged)

    def trim_to(self, max_live: int) -> list[str]:
        return list(self.trimmed)

    def create(self, **kwargs):
        if self.fail_with is not None:
            raise self.fail_with
        self.created.append(kwargs)
        asset = _Asset(asset_id=999, key=kwargs["storage_key"])
        return asset


class _Normalized:
    def __init__(self) -> None:
        self.data = b"fake-jpeg-bytes"
        self.extension = ".jpg"
        self.content_type = "image/jpeg"
        self.byte_size = len(self.data)
        self.width = 8
        self.height = 8


# ---------------------------------------------------------------------------
# 构造
# ---------------------------------------------------------------------------


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "llm_provider": "fake",
        "llm_total_timeout_s": 30.0,
        "llm_connect_timeout_s": 3.0,
        "llm_read_timeout_s": 20.0,
        "llm_max_retries": 0,
        "draft_vision_timeout_s": 12.0,
        "draft_image_ttl_hours": 24,
        "draft_image_max_live": 10,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def make_service(
    *,
    provider: object | None = None,
    assets: list[_Asset] | None = None,
    files: dict[str, bytes] | None = None,
    vision: VisionSelection | None = None,
    **settings_overrides: object,
):
    settings = make_settings(**settings_overrides)
    llm = LlmClient(settings, provider=provider or ScriptedProvider(vision=True))  # type: ignore[arg-type]
    repo = _DraftRepo(assets if assets is not None else [_Asset()])
    storage = _Storage(files if files is not None else {"a" * 32 + ".jpg": b"jpeg"})
    service = DraftService(  # type: ignore[arg-type]
        drafts=repo, storage=storage, llm=llm, settings=settings, vision=vision
    )
    return service, repo, storage


# ---------------------------------------------------------------------------
# 能力判定
# ---------------------------------------------------------------------------


def test_unconfigured_provider_reports_unavailable_with_a_reason():
    service, _repo, _storage = make_service(
        provider=UnconfiguredProvider(provider="online", model="m", reason="未配置")
    )

    capability = service.capability()

    assert capability.available is False
    assert capability.reason and "暂不可识别" in capability.reason


def test_provider_without_vision_capability_is_not_assumed_to_see():
    """没有声明 `vision` 的适配器不能被当成能看图 —— 哪怕它叫 vision-model。"""
    service, _repo, _storage = make_service(
        provider=ScriptedProvider(vision=False, model="vision-pro-9")
    )

    capability = service.capability()

    assert capability.available is False
    assert capability.reason and "视觉能力" in capability.reason


def test_fake_provider_is_available_but_flagged():
    service, _repo, _storage = make_service(provider=FakeProvider())

    capability = service.capability()

    assert capability.available is True
    assert capability.fake is True, "Fake 必须自曝，界面才能标「测试数据」"
    assert capability.reason is None


def test_privacy_local_only_blocks_recognition():
    service, _repo, _storage = make_service(
        provider=ScriptedProvider(vision=True), privacy_mode="local_only"
    )

    capability = service.capability()

    assert capability.available is False
    assert capability.reason and "隐私" in capability.reason


def test_unavailable_without_a_selection_tells_the_user_where_to_go():
    """没选视觉模型时不能只说"不可用" —— 要说清下一步去哪选。"""
    service, _repo, _storage = make_service(
        provider=UnconfiguredProvider(provider="online", model="m", reason="未配置"),
        vision=VisionSelection(source="none"),
    )

    capability = service.capability()

    assert capability.available is False
    assert capability.reason_code == "vision_not_selected"
    assert capability.reason and "设置" in capability.reason


def test_disabled_personal_config_is_named_as_such():
    service, _repo, _storage = make_service(
        provider=UnconfiguredProvider(provider="online", model="m", reason="未配置"),
        vision=VisionSelection(source="personal", label="我的 DeepSeek", enabled=False),
    )

    capability = service.capability()

    assert capability.reason_code == "vision_config_disabled"
    assert capability.reason and "停用" in capability.reason


def test_vision_verified_is_not_inferred_from_being_configured():
    """配好了 ≠ 验证过。未验证时仍可用，但必须如实标成「未验证」。"""
    service, _repo, _storage = make_service(
        provider=ScriptedProvider(vision=True),
        vision=VisionSelection(
            source="personal", label="我的 DeepSeek", model="deepseek-flash",
            enabled=True, vision_verified=False,
        ),
    )

    capability = service.capability()

    assert capability.available is True
    assert capability.vision_verified is False
    assert capability.provider_label == "我的 DeepSeek"


# ---------------------------------------------------------------------------
# 识别
# ---------------------------------------------------------------------------


def test_unavailable_never_calls_the_model():
    provider = ScriptedProvider(vision=False)
    service, _repo, _storage = make_service(provider=provider)

    outcome = service.recognize(1)

    assert outcome.status == STATUS_UNAVAILABLE
    assert outcome.draft is None
    assert provider.vision_calls == []
    assert provider.calls == []


def test_successful_recognition_returns_a_vision_draft():
    provider = ScriptedProvider(vision=True, vision_responses=[VALID])
    service, _repo, _storage = make_service(provider=provider)

    outcome = service.recognize(1)

    assert outcome.status == STATUS_OK
    assert outcome.draft is not None
    assert outcome.draft.origin is DraftOrigin.vision
    assert outcome.draft.category is not None
    assert outcome.draft.category.value == "top"
    assert outcome.draft.color_confidence.value == "uncertain"
    assert outcome.model is not None and outcome.model.fake is False
    assert len(provider.vision_calls) == 1
    # 发出去的只有字节与提示词，没有路径
    assert provider.vision_calls[0].media_type == "image/jpeg"


def test_recognition_reports_real_usage_and_billing():
    """页面要能写清"谁做的这次识别、花的是谁的额度、用了多少 token"。"""
    provider = ScriptedProvider(
        vision=True,
        vision_responses=[VALID],
        model="deepseek-flash",
        label="DeepSeek",
        billing="personal",
        usage=TokenUsage(prompt_tokens=812, completion_tokens=96, total_tokens=908),
    )
    service, _repo, _storage = make_service(provider=provider)

    outcome = service.recognize(1)

    assert outcome.status == STATUS_OK
    assert outcome.model is not None
    assert outcome.model.label == "DeepSeek"
    assert outcome.model.billing == "personal"
    assert outcome.model.prompt_tokens == 812
    assert outcome.model.completion_tokens == 96


def test_provider_without_usage_reports_null_not_zero():
    """供应商没返回 usage 时写 null —— 0 会被读成"真的用了 0 个 token"。"""
    provider = ScriptedProvider(vision=True, vision_responses=[VALID])
    service, _repo, _storage = make_service(provider=provider)

    outcome = service.recognize(1)

    assert outcome.model is not None
    assert outcome.model.prompt_tokens is None
    assert outcome.model.completion_tokens is None


def test_fake_recognition_is_labelled_and_explained():
    service, _repo, _storage = make_service(provider=FakeProvider())

    outcome = service.recognize(1)

    assert outcome.status == STATUS_OK
    assert outcome.draft is not None
    assert outcome.draft.origin is DraftOrigin.fake
    assert outcome.model is not None and outcome.model.fake is True
    assert outcome.message and "测试" in outcome.message


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ("这不是 JSON", FallbackReason.invalid_output),
        ('{"category": "spacesuit"}', FallbackReason.invalid_output),
        ('{"category": "top", "brand": "某品牌"}', FallbackReason.invalid_output),
        ('{"category": "top", "uncertain": ["brand"]}', FallbackReason.invalid_output),
    ],
)
def test_invalid_model_output_is_rejected_without_a_partial_draft(
    payload: str, expected: FallbackReason
):
    service, _repo, _storage = make_service(
        provider=ScriptedProvider(vision=True, vision_responses=[payload])
    )

    outcome = service.recognize(1)

    assert outcome.status == STATUS_FAILED
    assert outcome.reason is expected
    assert outcome.draft is None, "半份草稿比没有草稿更糟 —— 用户会以为那是识别结果"


def test_timeout_degrades_with_a_clear_message():
    service, _repo, _storage = make_service(
        provider=ScriptedProvider(vision=True, error=LlmTimeout("slow"))
    )

    outcome = service.recognize(1)

    assert outcome.status == STATUS_FAILED
    assert outcome.reason is FallbackReason.timeout
    assert outcome.message and "手动填写" in outcome.message


def test_oversized_image_is_rejected_before_the_call():
    provider = ScriptedProvider(vision=True)
    service, _repo, storage = make_service(provider=provider, llm_max_image_bytes=64 * 1024)
    storage.files["a" * 32 + ".jpg"] = b"x" * (128 * 1024)

    outcome = service.recognize(1)

    assert outcome.status == STATUS_FAILED
    assert outcome.reason is FallbackReason.input_too_long
    assert provider.vision_calls == []


def test_missing_asset_is_not_found():
    service, _repo, _storage = make_service()

    with pytest.raises(DraftAssetNotFound):
        service.recognize(999)


def test_asset_row_without_file_is_not_found():
    service, _repo, storage = make_service()
    storage.files.clear()

    with pytest.raises(DraftAssetNotFound):
        service.recognize(1)


# ---------------------------------------------------------------------------
# 资产写入与清理
# ---------------------------------------------------------------------------


def test_storing_an_asset_purges_first_and_trims_after():
    service, repo, storage = make_service()
    repo.purged = ["c" * 32 + ".jpg"]
    repo.trimmed = ["d" * 32 + ".jpg"]

    service.store_asset(_Normalized())

    assert repo.created, "资产行必须写入"
    assert storage.deleted == repo.purged + repo.trimmed, "过期与被挤掉的文件都要删"


def test_store_keeps_the_file_when_commit_outcome_is_unknown():
    """提交结果未知时删文件 = 制造"有行、无文件"的损坏。"""
    from app.db.session import CommitOutcomeUnknown

    service, repo, storage = make_service()
    repo.fail_with = CommitOutcomeUnknown()

    with pytest.raises(CommitOutcomeUnknown):
        service.store_asset(_Normalized())

    assert storage.deleted == [], "结果未知时不能删刚写的文件"


def test_store_cleans_the_file_when_the_row_fails_before_commit():
    service, repo, storage = make_service()
    repo.fail_with = RuntimeError("boom")

    with pytest.raises(RuntimeError):
        service.store_asset(_Normalized())

    assert storage.deleted == storage.saved, "确定没落库时文件必须当场清掉"


def test_asset_ttl_comes_from_settings():
    service, repo, _storage = make_service(draft_image_ttl_hours=48)

    service.store_asset(_Normalized())

    assert repo.created[0]["ttl_hours"] == 48


# ---------------------------------------------------------------------------
# 时间相关：过期由仓储的 SQL 过滤，这里只验证服务不会自己"猜"
# ---------------------------------------------------------------------------


def test_expired_asset_is_invisible_to_the_service():
    """仓储只返回未过期的行；服务对它和"不存在"一视同仁（都是 404）。"""
    expired = DraftImage(
        id=7,
        user_id=1,
        storage_key="e" * 32 + ".jpg",
        content_type="image/jpeg",
        byte_size=10,
        width=8,
        height=8,
        expires_at=datetime.now(UTC) - timedelta(hours=1),
    )
    service, _repo, _storage = make_service(assets=[])

    assert expired.expires_at < datetime.now(UTC)
    with pytest.raises(DraftAssetNotFound):
        service.recognize(7)
