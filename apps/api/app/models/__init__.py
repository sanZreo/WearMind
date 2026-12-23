"""模型注册中心 —— **唯一**的模型导入入口。

为什么必须集中管理：
Alembic 的 `target_metadata` 只包含「已经被 import 过的」模型类。
如果某个模型文件从未被导入，自动生成的迁移会**静默漏掉这张表**，
而且不会有任何报错。因此：

- 新增模型 → 必须在下面 import 一次；
- `migrations/env.py` 只 import 本模块，不逐个 import 模型文件；
- 单测 `test_model_registry.py` 会断言注册表里包含全部预期表名，
  防止「加了模型但忘了注册」这一类静默失效。
"""

from __future__ import annotations

from app.db.base import Base, TimestampMixin
from app.models.admin_audit import AdminAuditLog
from app.models.auth_identity import AuthIdentity
from app.models.auth_session import Session
from app.models.cleanup_tombstone import CleanupTombstone
from app.models.data_lifecycle import AccountDeletionJob, AuthToken, DataExportJob
from app.models.draft_image import DraftImage
from app.models.enums import (
    AdminAction,
    AdminAuditResult,
    AuthTokenPurpose,
    CleanupKind,
    CleanupState,
    DeletionState,
    ExportState,
    FeedbackReason,
    FeedbackVerdict,
    ImageContentType,
    ItemCategory,
    OutfitOccasion,
    PreferenceKind,
    PreferenceSource,
    UserRole,
    UserStatus,
    WorkerRunStatus,
    WorkerTaskName,
)
from app.models.item import Item
from app.models.item_image import ItemImage
from app.models.model_catalog import ModelCatalogEntry, ModelProvider
from app.models.outfit import Outfit, OutfitItem
from app.models.preference import PreferenceTag
from app.models.recommendation import RecommendationFeedback, RecommendationReceipt
from app.models.shopping_favorite import ShoppingFavorite
from app.models.shopping_preference import ShoppingPreference
from app.models.system_setting import REGISTRATION_OPEN_KEY, SystemSetting
from app.models.user import User
from app.models.user_model import UserModelConfig, UserModelSelection
from app.models.worker_run import WorkerRun

#: ⚠️ `Session` 这个名字与 `sqlalchemy.orm.Session` 同名（表名 `sessions`，
#: 类名按设计文档 §15 就叫 `Session`）。同时需要两者的模块必须显式重命名其中一个，
#: 例如 `from sqlalchemy.orm import Session as DbSession`。
#: 这里不改成 `AuthSession`：类名是设计的一部分，改名字会让文档与代码对不上。
__all__ = [
    "REGISTRATION_OPEN_KEY",
    "AccountDeletionJob",
    "AdminAction",
    "AdminAuditLog",
    "AdminAuditResult",
    "AuthIdentity",
    "AuthToken",
    "AuthTokenPurpose",
    "Base",
    "CleanupKind",
    "CleanupState",
    "CleanupTombstone",
    "DataExportJob",
    "DeletionState",
    "DraftImage",
    "ExportState",
    "FeedbackReason",
    "FeedbackVerdict",
    "ImageContentType",
    "Item",
    "ItemCategory",
    "ItemImage",
    "ModelCatalogEntry",
    "ModelProtocol",
    "ModelProvider",
    "ModelSource",
    "ModelTestStatus",
    "Outfit",
    "OutfitItem",
    "OutfitOccasion",
    "PreferenceKind",
    "PreferenceSource",
    "PreferenceTag",
    "RecommendationFeedback",
    "RecommendationReceipt",
    "Session",
    "ShoppingFavorite",
    "ShoppingPreference",
    "SystemSetting",
    "TimestampMixin",
    "User",
    "UserModelConfig",
    "UserModelSelection",
    "UserRole",
    "UserStatus",
    "WorkerRun",
    "WorkerRunStatus",
    "WorkerTaskName",
]
