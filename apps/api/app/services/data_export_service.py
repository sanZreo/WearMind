"""本人数据导出（Phase 19）。

## 导出什么、不导出什么

**包含**：账号基本信息（含本人邮箱）、显式偏好、衣物（不含图片字节）、穿搭历史
（含当时的衣物快照）、推荐反馈、个人模型配置的**非秘密元信息**。

**不包含**：密码哈希、会话与令牌、个人 API Key 明文与密文、主密钥、管理审计、
他人数据、图片文件本身。`scope` 字段把这条边界写进文件里 —— 用户拿到 JSON 时
不需要猜"为什么没有照片"。

## 边界

- 条数上限 + 字节上限 + 总耗时预算，任一命中整份失败（不产生半截文件）。
- 文件写在独立的私有目录，键是随机 32 位十六进制 + `.json`；
  下载必须经过 `GET /me/export/{id}/download`（会话 + 归属 + 未过期）。
- 有效期 `EXPORT_TTL_HOURS`；过期后下载 410，Worker 删行删文件。
- 同步生成：这是"点一下、等几秒"的操作，不引入队列；失败可直接重试。

## 为什么不在响应里内联 JSON

导出可能到几 MB，内联会让浏览器把它当页面内容；而且没有"有效期"可言。
落盘 + 一次性授权下载才能表达"这是一份会过期的副本"。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from sqlalchemy import exists, select
from sqlalchemy.orm import Session as DbSession

from app.core.config import Settings
from app.core.errors import ExportTooLarge, ExportUnavailable, NotFoundError
from app.core.user_context import UserContext
from app.models.auth_identity import AuthIdentity
from app.models.data_lifecycle import DataExportJob
from app.models.enums import ExportState, PreferenceSource
from app.models.item import Item
from app.models.item_image import ItemImage
from app.models.model_catalog import ModelProvider
from app.models.outfit import Outfit
from app.models.preference import PreferenceTag
from app.models.recommendation import RecommendationFeedback, RecommendationReceipt
from app.models.shopping_favorite import ShoppingFavorite
from app.models.shopping_preference import ShoppingPreference
from app.models.user import User
from app.models.user_model import UserModelConfig
from app.services.export_storage import ExportStorage

FORMAT: Final = "wearmind.personal-export"
VERSION: Final = 1

#: 文件里明确写出的边界，避免用户以为"导出=连照片一起"。
INCLUDED_SCOPES: Final = (
    "profile",
    "preferences",
    "shopping_preferences",
    "shopping_favorites",
    "items",
    "outfits",
    "feedback",
    "personal_models",
)
EXCLUDED_SCOPES: Final = (
    "image_files",
    "password_hash",
    "session_tokens",
    "api_key_plaintext_or_ciphertext",
    "master_key",
    "admin_audit_log",
    "other_users",
)


@dataclass(frozen=True)
class ExportBundle:
    payload: bytes
    counts: dict[str, int]
    generated_at: datetime


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _deadline(settings: Settings) -> float:
    return time.monotonic() + settings.export_deadline_s


def _check_deadline(deadline: float) -> None:
    if time.monotonic() > deadline:
        raise ExportTooLarge("deadline")


def _bounded(rows: list[Any], limit: int, *, reason: str) -> list[Any]:
    """多取一条来判断"是否超过上限"，避免 COUNT(*) 与取数之间的漂移。"""
    if len(rows) > limit:
        raise ExportTooLarge(reason)
    return rows


def build_bundle(
    db: DbSession,
    *,
    user: User,
    settings: Settings,
    generated_at: datetime | None = None,
) -> ExportBundle:
    """组装导出内容。只读，不写库。"""
    now = generated_at or datetime.now(UTC)
    deadline = _deadline(settings)
    user_id = user.id

    identity = db.execute(
        select(AuthIdentity)
        .where(AuthIdentity.user_id == user_id, AuthIdentity.provider == "password")
        .order_by(AuthIdentity.id)
        .limit(1)
    ).scalar_one_or_none()

    preferences = list(
        db.execute(
            select(PreferenceTag)
            .where(
                PreferenceTag.user_id == user_id,
                PreferenceTag.source == PreferenceSource.user_explicit.value,
            )
            .order_by(PreferenceTag.kind.asc(), PreferenceTag.label.asc())
        ).scalars()
    )
    _check_deadline(deadline)

    has_image = exists(select(ItemImage.id).where(ItemImage.item_id == Item.id))
    item_rows = list(
        db.execute(
            select(
                Item.id,
                Item.name,
                Item.category,
                Item.color,
                Item.season,
                Item.thickness,
                Item.material,
                Item.occasion,
                Item.brand,
                Item.size,
                Item.created_at,
                has_image.label("has_image"),
            )
            .where(Item.user_id == user_id)
            .order_by(Item.created_at.desc(), Item.id.desc())
            .limit(settings.export_max_items + 1)
        ).all()
    )
    _bounded(item_rows, settings.export_max_items, reason="items")
    _check_deadline(deadline)

    outfits = list(
        db.execute(
            select(Outfit)
            .where(Outfit.user_id == user_id)
            .order_by(Outfit.worn_on.desc(), Outfit.id.desc())
            .limit(settings.export_max_outfits + 1)
        ).scalars()
    )
    _bounded(outfits, settings.export_max_outfits, reason="outfits")
    _check_deadline(deadline)

    feedback_rows = list(
        db.execute(
            select(RecommendationFeedback, RecommendationReceipt)
            .join(
                RecommendationReceipt,
                RecommendationReceipt.id == RecommendationFeedback.receipt_id,
            )
            .where(RecommendationFeedback.user_id == user_id)
            .order_by(RecommendationFeedback.updated_at.desc())
            .limit(settings.export_max_feedback + 1)
        ).all()
    )
    _bounded(feedback_rows, settings.export_max_feedback, reason="feedback")
    _check_deadline(deadline)

    model_rows = list(
        db.execute(
            select(UserModelConfig, ModelProvider)
            .join(ModelProvider, ModelProvider.id == UserModelConfig.provider_id)
            .where(UserModelConfig.user_id == user_id)
            .order_by(UserModelConfig.id.asc())
        ).all()
    )
    shopping_preference = db.get(ShoppingPreference, user_id)
    favorite_rows = list(
        db.execute(
            select(ShoppingFavorite)
            .where(ShoppingFavorite.user_id == user_id)
            .order_by(ShoppingFavorite.created_at.desc(), ShoppingFavorite.offer_id.asc())
        ).scalars()
    )

    payload: dict[str, Any] = {
        "format": FORMAT,
        "version": VERSION,
        "generated_at": now.isoformat(),
        "scope": {
            "included": list(INCLUDED_SCOPES),
            "excluded": list(EXCLUDED_SCOPES),
            #: 明确写 false：图片字节不在导出里，只有"有没有图"的标记。
            "images_included": False,
        },
        "account": {
            "public_id": str(user.public_id),
            "display_name": user.display_name,
            "email": identity.subject if identity is not None else None,
            "email_verified": bool(identity.email_verified) if identity is not None else False,
            "created_at": _iso(user.created_at),
        },
        "preferences": [
            {
                "kind": row.kind,
                "label": row.label,
                "source": row.source,
                "created_at": _iso(row.created_at),
            }
            for row in preferences
        ],
        "shopping_preferences": (
            {
                "min_price_cents": shopping_preference.min_price_cents,
                "max_price_cents": shopping_preference.max_price_cents,
                "style": shopping_preference.style,
                "platform": shopping_preference.platform,
                "updated_at": _iso(shopping_preference.updated_at),
            }
            if shopping_preference is not None
            else None
        ),
        "shopping_favorites": [
            {
                "offer_id": row.offer_id,
                "title": row.title,
                "category": row.category,
                "color": row.color,
                "price_cents": row.price_cents,
                "currency": row.currency,
                "platform": row.platform,
                "platform_name": row.platform_name,
                "shop": row.shop,
                "url": row.url,
                "created_at": _iso(row.created_at),
            }
            for row in favorite_rows
        ],
        "items": [
            {
                "id": int(row.id),
                "name": row.name,
                "category": row.category,
                "color": row.color,
                "season": row.season,
                "thickness": row.thickness,
                "material": row.material,
                "occasion": row.occasion,
                "brand": row.brand,
                "size": row.size,
                "has_image": bool(row.has_image),
                "created_at": _iso(row.created_at),
            }
            for row in item_rows
        ],
        "outfits": [
            {
                "id": int(outfit.id),
                "worn_on": outfit.worn_on.isoformat(),
                "occasion": outfit.occasion,
                "source": outfit.source,
                "note": outfit.note,
                "created_at": _iso(outfit.created_at),
                "items": [
                    {
                        "item_id": int(entry.item_id) if entry.item_id is not None else None,
                        "name": entry.item_name,
                        "category": entry.item_category,
                        "color": entry.item_color,
                    }
                    for entry in outfit.items
                ],
            }
            for outfit in outfits
        ],
        "feedback": [
            {
                "verdict": feedback.verdict,
                "reason": feedback.reason,
                "signature": feedback.signature,
                "source": feedback.source,
                "rules_version": feedback.rules_version,
                "worn_on": receipt.worn_on.isoformat(),
                "occasion": receipt.occasion,
                "candidate_snapshot": feedback.candidate_snapshot,
                "created_at": _iso(feedback.created_at),
                "updated_at": _iso(feedback.updated_at),
            }
            for feedback, receipt in feedback_rows
        ],
        "personal_models": [
            {
                "provider": provider.slug,
                "provider_name": provider.display_name,
                "model_key": config.model_key,
                "display_name": config.display_name,
                "enabled": config.enabled,
                "vision_verified": config.vision_verified,
                "last_test_at": _iso(config.last_test_at),
                "last_test_status": config.last_test_status,
                # 密钥本身（明文/密文）与主密钥**绝不出现**在这里。
            }
            for config, provider in model_rows
        ],
    }

    encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    if len(encoded) > settings.export_max_bytes:
        raise ExportTooLarge("bytes")

    counts = {
        "preferences": len(preferences),
        "shopping_preferences": 0 if shopping_preference is None else 1,
        "shopping_favorites": len(favorite_rows),
        "items": len(item_rows),
        "outfits": len(outfits),
        "feedback": len(feedback_rows),
        "personal_models": len(model_rows),
    }
    return ExportBundle(payload=encoded, counts=counts, generated_at=now)


def create_export(
    db: DbSession,
    *,
    ctx: UserContext,
    user: User,
    storage: ExportStorage,
    settings: Settings,
) -> DataExportJob:
    """生成并落盘一份导出；成功/失败都落一行任务记录。**会 commit**。"""
    now = datetime.now(UTC)
    # 失败行也带 `expires_at`：否则一条"生成失败"的任务会永久留在表里。
    job = DataExportJob(
        user_id=user.id,
        state=ExportState.failed.value,
        expires_at=now + timedelta(hours=settings.export_ttl_hours),
    )
    try:
        bundle = build_bundle(db, user=user, settings=settings, generated_at=now)
        key = storage.save(bundle.payload)
        job.state = ExportState.ready.value
        job.storage_key = key
        job.size_bytes = len(bundle.payload)
        job.counts = bundle.counts
        job.expires_at = now + timedelta(hours=settings.export_ttl_hours)
    except ExportTooLarge as error:
        # 失败也留一行：界面能显示"上次为什么没成"，而不是静默回到初始态。
        job.state = ExportState.failed.value
        job.error_class = type(error).__name__
        job.counts = {}
        db.add(job)
        db.commit()
        raise
    except Exception as error:
        job.state = ExportState.failed.value
        job.error_class = type(error).__name__
        db.add(job)
        db.commit()
        raise

    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def latest_for_user(db: DbSession, *, user_id: int) -> DataExportJob | None:
    return db.execute(
        select(DataExportJob)
        .where(DataExportJob.user_id == user_id)
        .order_by(DataExportJob.created_at.desc(), DataExportJob.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def get_owned(db: DbSession, *, ctx: UserContext, export_id: int) -> DataExportJob:
    """取本人的一份导出。别人的 id 与不存在的 id 返回**同一个** 404。"""
    job = db.execute(
        select(DataExportJob).where(
            DataExportJob.id == export_id,
            DataExportJob.user_id == ctx.user_id,
        )
    ).scalar_one_or_none()
    if job is None:
        raise NotFoundError("找不到这份导出")
    return job


def effective_state(job: DataExportJob, *, now: datetime | None = None) -> str:
    """读时计算 `expired`：文件过期不需要有人跑批处理才"生效"。"""
    if job.state != ExportState.ready.value:
        return job.state
    if job.expires_at is None or job.expires_at <= (now or datetime.now(UTC)):
        return ExportState.expired.value
    return ExportState.ready.value


def download_path(
    job: DataExportJob, *, storage: ExportStorage, now: datetime | None = None
) -> tuple[Path, str]:
    """返回 `(文件路径, 下载文件名)`。不可下载时抛 410。"""
    if effective_state(job, now=now) != ExportState.ready.value:
        raise ExportUnavailable()
    if job.storage_key is None:
        raise ExportUnavailable()
    path = storage.path_for(job.storage_key)
    if not path.is_file():
        # 行还在、文件没了：这是"曾经有但现在没了"，与"不是你的"区分开
        raise ExportUnavailable()
    stamp = (job.created_at or datetime.now(UTC)).strftime("%Y%m%d-%H%M%S")
    return path, f"wearmind-export-{stamp}.json"


def download_filename(job: DataExportJob) -> str:
    stamp = (job.created_at or datetime.now(UTC)).strftime("%Y%m%d-%H%M%S")
    return f"wearmind-export-{stamp}.json"


__all__ = [
    "EXCLUDED_SCOPES",
    "INCLUDED_SCOPES",
    "ExportBundle",
    "build_bundle",
    "create_export",
    "download_filename",
    "download_path",
    "effective_state",
    "get_owned",
    "latest_for_user",
]
