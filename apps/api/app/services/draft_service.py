"""识别草稿的编排（Phase 9）：资产 → 视觉模型 → 草稿。

## 这一层不做什么

- **不创建衣物**：草稿是返回值。保存必须由用户点"保存"走 `POST /items`。
- **不写偏好**：识别结果不碰 `preference_tags`，也不产生 `model_inferred`。
- **不碰任意路径**：图片字节只能来自"当前用户自己的临时资产"，路径由存储层拼。

## 为什么"不可用"是一种正常结果

未配置视觉模型是**默认状态**，不是故障。所以 `capability()` 与 `recognize()`
都用 `status=unavailable` 表达它，而不是 4xx/5xx —— 前端拿到它就像拿到
"这次没识别出来"一样，继续让用户手动填写。把"没配置"报成错误，
只会让人以为服务坏了。

## 三种来源必须能区分

`ok` 的草稿带 `origin`：`vision`（真实模型）、`fake`（测试适配器）、`text`（文本推测）。
`fake` 一路带到界面显示"测试数据" —— 这是"不把 Fake 标成真实识别"的落地点。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from app.core.config import PrivacyMode, Settings
from app.db.session import CommitOutcomeUnknown
from app.llm import Capability, LlmClient, LlmError, VisionRequest
from app.models.draft_image import DraftImage
from app.repositories.draft_image_repository import DraftImageRepository
from app.services.item_draft import (
    VISION_SYSTEM_PROMPT,
    VISION_USER_PROMPT,
    InvalidVisionDraft,
    ItemDraft,
    VisionDraftResult,
    draft_from_vision,
)
from app.services.llm_fallback import FallbackReason, ModelUsage, fallback_for

logger = logging.getLogger(__name__)

#: 识别状态。`unavailable` 与 `failed` 的区别对用户是有意义的：
#: 前者"这个功能没开"，后者"开了但这次没成"。
STATUS_OK: Final = "ok"
STATUS_UNAVAILABLE: Final = "unavailable"
STATUS_FAILED: Final = "failed"

#: 不可用时给用户看的一句话。**不出现配置值、路径、Key。**
_UNAVAILABLE_VISION: Final = (
    "暂不可识别：当前没有可用的视觉模型。你仍然可以看图手动填写名称、类别与颜色。"
)
_UNAVAILABLE_PRIVACY: Final = "隐私设置为仅本地，不会把图片发送给在线模型。请手动填写。"
#: "还没选视觉模型"是最常见的一种，必须给出**下一步动作**，而不是只说不可用。
_UNAVAILABLE_NOT_SELECTED: Final = (
    "暂不可识别：还没有选择视觉模型。到「设置 → 个人模型」选一条支持图片的配置后再试；"
    "你也可以先手动填写。"
)
_UNAVAILABLE_CONFIG_DISABLED: Final = (
    "暂不可识别：所选的个人模型配置已停用。到「设置 → 个人模型」重新启用或换一条配置；"
    "你也可以先手动填写。"
)
_UNAVAILABLE_CONFIG_BROKEN: Final = (
    "暂不可识别：所选的个人模型当前不可用（端点或模型可能被停用、或服务端缺少密钥主密钥）。"
    "请到「设置 → 个人模型」检查；你也可以先手动填写。"
)

#: 失败原因 → 用户能看懂的一句话。刻意都说"可以手动填写"：识别失败不等于录入失败。
_REASON_MESSAGES: Final[dict[FallbackReason, str]] = {
    FallbackReason.not_configured: _UNAVAILABLE_VISION,
    FallbackReason.fake_provider: "当前是测试用适配器，结果仅供演示。",
    FallbackReason.privacy_local_only: _UNAVAILABLE_PRIVACY,
    FallbackReason.unsupported_capability: "当前模型未声明视觉能力，暂时无法识别。请手动填写。",
    FallbackReason.input_too_long: "图片对模型来说太大了，请换一张更小的照片。",
    FallbackReason.timeout: "识别超时了。可以重试，或直接手动填写。",
    FallbackReason.rate_limited: "识别请求太频繁，请稍后再试，或直接手动填写。",
    FallbackReason.unavailable: "识别服务暂时不可用。请稍后再试，或手动填写。",
    FallbackReason.auth_failed: "识别服务的凭据无效，请联系管理员。你也可以手动填写。",
    FallbackReason.invalid_output: "模型返回的结果不符合约定，已丢弃。请手动填写。",
    FallbackReason.budget_exceeded: "识别次数已达上限，请稍后再试。",
    FallbackReason.unexpected_error: "识别时出现意外错误。请手动填写。",
}


class DraftAssetNotFound(Exception):
    """资产不存在 / 不属于当前用户 / 已过期 / 文件已丢失。对外统一 404。"""


@dataclass(frozen=True)
class VisionSelection:
    """当前用户"视觉那一栏"选了什么。**只用于把不可用的原因说清楚**。

    它不参与"能不能调"的判断 —— 那件事由真正解析出来的客户端决定。这里只回答
    一个界面问题："没有视觉模型"到底是"你还没选"、"你选的那个停用了"，
    还是"服务端压根没配"。这三种情况的下一步动作完全不同。
    """

    source: str = "none"
    label: str | None = None
    model: str | None = None
    enabled: bool = False
    vision_verified: bool | None = None


@dataclass(frozen=True)
class VisionCapability:
    """前端据此决定"识别"按钮是可用、还是显示一句为什么不可用。"""

    available: bool
    provider: str | None
    #: 面向用户的供应商名（个人配置 → 展示名；公共 →「服务端公共模型」）
    provider_label: str | None
    model: str | None
    #: 适配器是否为 Fake —— 界面必须标注"测试数据"
    fake: bool
    reason: str | None
    #: 机器可读的原因码，前端据此决定是否给"去设置选择模型"的链接
    reason_code: str | None = None
    #: `True` 只在视觉探针真的成功过；`None` = 无从判断（不是"已验证"）
    vision_verified: bool | None = None
    #: `personal` / `public` / `none` —— 界面据此写明费用归属
    billing: str = "none"


@dataclass(frozen=True)
class DraftRecognition:
    status: str
    draft: ItemDraft | None
    reason: FallbackReason | None
    model: ModelUsage | None
    message: str | None


class DraftService:
    __slots__ = ("_drafts", "_llm", "_settings", "_storage", "_vision")

    def __init__(
        self,
        *,
        drafts: DraftImageRepository,
        storage,
        llm: LlmClient,
        settings: Settings,
        vision: VisionSelection | None = None,
    ) -> None:
        self._drafts = drafts
        self._storage = storage
        self._llm = llm
        self._settings = settings
        self._vision = vision

    # ------------------------------------------------------------------
    def capability(self) -> VisionCapability:
        """当前能不能识别。**只看声明与配置，不看模型名。**"""
        info = self._llm.info
        label = info.label or (self._vision.label if self._vision else None)
        verified = self._vision.vision_verified if self._vision else None
        billing = info.billing

        def out(
            *,
            available: bool,
            reason: str | None,
            reason_code: str | None,
        ) -> VisionCapability:
            return VisionCapability(
                available=available,
                provider=info.provider,
                provider_label=label,
                model=info.model,
                fake=info.fake,
                reason=reason,
                reason_code=reason_code,
                vision_verified=verified,
                billing=billing,
            )

        if self._settings.privacy_mode is PrivacyMode.local_only:
            return out(
                available=False,
                reason=_UNAVAILABLE_PRIVACY,
                reason_code="privacy_local_only",
            )
        if info.unavailable_reason is not None or not info.capabilities:
            reason, code = self._why_unavailable()
            return out(available=False, reason=reason, reason_code=code)
        if not info.supports(Capability.vision):
            return out(
                available=False,
                reason=_REASON_MESSAGES[FallbackReason.unsupported_capability],
                reason_code="unsupported_capability",
            )
        return out(available=True, reason=None, reason_code=None)

    def _why_unavailable(self) -> tuple[str, str]:
        """把"没有可用的视觉模型"拆成三种下一步动作不同的情况。"""
        selection = self._vision
        if selection is None or selection.source == "none":
            return _UNAVAILABLE_NOT_SELECTED, "vision_not_selected"
        if selection.source == "personal" and not selection.enabled:
            return _UNAVAILABLE_CONFIG_DISABLED, "vision_config_disabled"
        if selection.source == "personal":
            return _UNAVAILABLE_CONFIG_BROKEN, "vision_config_unavailable"
        return _UNAVAILABLE_VISION, "vision_not_configured"

    # ------------------------------------------------------------------
    def store_asset(self, normalized) -> DraftImage:
        """保存一张临时资产。**先清理过期与超量，再写新的。**

        顺序是有意的：先删旧行（提交成功，同事务写墓碑）再删旧文件，最后才写新文件 ——
        任何一步失败都不会让"新资产指向一个已经被删掉的文件"。

        Phase 12 起：文件删掉之后要清墓碑；删不掉就留着，由 Worker 退避重试。
        """
        self._delete_files(self._drafts.purge_expired())

        storage_key = self._storage.save(normalized.data, extension=normalized.extension)
        try:
            asset = self._drafts.create(
                storage_key=storage_key,
                content_type=normalized.content_type,
                byte_size=normalized.byte_size,
                width=normalized.width,
                height=normalized.height,
                ttl_hours=self._settings.draft_image_ttl_hours,
            )
        except CommitOutcomeUnknown:
            # **提交结果未知：文件必须留着。** 这一刻 COMMIT 可能已经生效，
            # 库里那条行正指着这个文件 —— 删掉就是"有行、无文件"。
            logger.warning("draft asset commit outcome unknown; keeping the new file")
            raise
        except BaseException:
            # 到这里说明失败发生在提交之前：没有任何行引用这个文件，必须当场清掉
            self._delete_file(storage_key)
            raise

        self._delete_files(self._drafts.trim_to(self._settings.draft_image_max_live))
        return asset

    # ------------------------------------------------------------------
    def recognize(self, asset_id: int) -> DraftRecognition:
        capability = self.capability()
        if not capability.available:
            # 原因码 → 与推荐接口同一套枚举；界面拿到的 message 仍是人话。
            reason = {
                "privacy_local_only": FallbackReason.privacy_local_only,
                "unsupported_capability": FallbackReason.unsupported_capability,
                "vision_not_selected": FallbackReason.not_configured,
                "vision_not_configured": FallbackReason.not_configured,
                "vision_config_disabled": FallbackReason.not_configured,
                "vision_config_unavailable": FallbackReason.not_configured,
            }.get(capability.reason_code or "", FallbackReason.not_configured)
            return DraftRecognition(
                status=STATUS_UNAVAILABLE,
                draft=None,
                reason=reason,
                model=None,
                message=capability.reason,
            )

        asset = self._drafts.get_live(asset_id)
        if asset is None:
            raise DraftAssetNotFound()

        data = self._read_asset(asset)
        request = VisionRequest(
            image=data,
            media_type=asset.content_type,
            prompt=VISION_USER_PROMPT,
            system=VISION_SYSTEM_PROMPT,
            max_output_tokens=min(256, self._settings.llm_max_output_tokens),
        )

        try:
            structured = self._llm.generate_structured_vision(
                request,
                VisionDraftResult,
                total_timeout_s=self._settings.draft_vision_timeout_s,
            )
        except LlmError as exc:
            reason = fallback_for(exc.category)
            logger.warning("draft.recognize failed category=%s", exc.category.value)
            return DraftRecognition(
                status=STATUS_FAILED,
                draft=None,
                reason=reason,
                model=None,
                message=_REASON_MESSAGES.get(reason, _REASON_MESSAGES[FallbackReason.unavailable]),
            )
        except Exception:  # noqa: BLE001 - 识别层任何意外都不能让手动录入不可用
            # 只记固定文本：异常消息可能带出图片片段或提示词，堆栈脱敏仍是上线前风险。
            logger.warning("draft.recognize failed category=unexpected")
            return DraftRecognition(
                status=STATUS_FAILED,
                draft=None,
                reason=FallbackReason.unexpected_error,
                model=None,
                message=_REASON_MESSAGES[FallbackReason.unexpected_error],
            )

        try:
            draft = draft_from_vision(structured.value, fake=structured.info.fake)
        except InvalidVisionDraft:
            logger.warning("draft.recognize failed category=invalid_output")
            return DraftRecognition(
                status=STATUS_FAILED,
                draft=None,
                reason=FallbackReason.invalid_output,
                model=None,
                message=_REASON_MESSAGES[FallbackReason.invalid_output],
            )

        logger.info(
            "draft.recognize ok fake=%s latency_ms=%d origin=%s",
            structured.info.fake,
            structured.latency_ms,
            draft.origin.value,
        )
        return DraftRecognition(
            status=STATUS_OK,
            draft=draft,
            reason=None,
            model=ModelUsage(
                provider=structured.info.provider,
                model=structured.info.model,
                fake=structured.info.fake,
                latency_ms=structured.latency_ms,
                label=structured.info.label,
                billing=structured.info.billing,
                prompt_tokens=(
                    structured.usage.prompt_tokens if structured.usage is not None else None
                ),
                completion_tokens=(
                    structured.usage.completion_tokens if structured.usage is not None else None
                ),
            ),
            message=_REASON_MESSAGES[FallbackReason.fake_provider] if structured.info.fake else None,
        )

    # ------------------------------------------------------------------
    def _read_asset(self, asset: DraftImage) -> bytes:
        try:
            path: Path = self._storage.path_for(asset.storage_key)
        except ValueError:
            # 键不合法只可能来自"数据库被直接改过"，对外仍是 404
            raise DraftAssetNotFound() from None
        try:
            return path.read_bytes()
        except OSError:
            # 行在、文件不在：数据不一致。对外 404，但服务端要知道。
            logger.warning("draft asset file missing on disk: asset_id=%s", asset.id)
            raise DraftAssetNotFound() from None

    def _delete_file(self, key: str) -> bool:
        """删一个文件；返回是否确实已不存在。**不抛。**

        `LocalImageStorage.delete` 把"文件本就不在"也算成功（幂等），因此这里
        `True` 的含义是"可以清墓碑了"，而不是"这次真的删掉了一个文件"。
        """
        try:
            return bool(self._storage.delete(key))
        except OSError:  # pragma: no cover - 删不掉只占空间，不影响业务
            logger.warning("draft asset file could not be deleted")
            return False

    def _delete_files(self, keys: list[str]) -> None:
        """批量删文件，并**在删除成功之后**清墓碑。

        顺序不可交换：先清墓碑再删文件，一旦在两步之间崩溃，就永久丢失了
        "这个文件该删"的唯一记录（Phase 12 的墓碑就是为此存在）。
        """
        if not keys:
            return
        removed = [key for key in keys if self._delete_file(key)]
        if not removed:
            return
        try:
            self._drafts.clear_cleanup_tombstones(removed)
        except Exception:  # noqa: BLE001 - 清墓碑失败不得影响上传主流程
            logger.warning("cleanup tombstone clear failed; worker will retry")
