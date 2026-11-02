"""业务枚举。

为什么用「VARCHAR + CHECK 约束 + Python StrEnum」而不是 PostgreSQL 原生 ENUM：

| 方案 | 优点 | 缺点 |
|---|---|---|
| 原生 ENUM | 类型安全最强 | 增删枚举值要 `ALTER TYPE`，Alembic **不会**自动生成；回滚困难；改一次疼一次 |
| VARCHAR + CHECK | 迁移只需改 CHECK 约束；Alembic 可正常表达；值集合单一事实来源在 Python | 需要约束才能保证值合法 |

衣物类别是最可能演化的字段（后续要加「内衣」「运动」等），
因此选择可演化方案，同时用 CHECK 保证数据库层面不会写入非法值。
"""

from __future__ import annotations

from enum import StrEnum


class ItemCategory(StrEnum):
    """衣物类别（第一版）。

    刻意不细分到「T恤/衬衫/卫衣」这一层 —— 那是 `item_attributes` 与标签系统的职责，
    第一版只需要能支撑「上装/下装/外套/连衣裙/鞋/配饰/其他」的搭配逻辑。
    """

    top = "top"
    bottom = "bottom"
    outerwear = "outerwear"
    dress = "dress"
    shoes = "shoes"
    accessory = "accessory"
    other = "other"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class ImageContentType(StrEnum):
    """Phase 4 允许保存的图片类型（**解码后**的真实类型，不是客户端声明的 MIME）。

    只放 JPEG 与 PNG：两者都能被 Pillow 可靠解码并重编码，且覆盖了手机相册的
    绝大多数场景。GIF / WebP / HEIC 一律拒绝 —— 不是"懒得支持"，而是每多一种
    解码器就多一片攻击面，而这一版并不需要它们。
    """

    jpeg = "image/jpeg"
    png = "image/png"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class PreferenceKind(StrEnum):
    """显式偏好的两类：喜欢的风格 vs 要避开的东西。

    刻意只有两类。更细的维度（版型、材质、场景权重）现在没有消费方，
    先建出来只会变成"看起来能填、实际没人读"的字段。
    """

    style = "style"
    avoid = "avoid"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class PreferenceSource(StrEnum):
    """偏好条目的来源。

    Phase 6 只写 `user_explicit`；`model_inferred` 是给 Phase 11（历史学习）
    预留的**存储位**，本轮没有任何代码会产出它，也不存在置信度字段 ——
    不造"推断"就不会有假的推断置信度。
    """

    user_explicit = "user_explicit"
    model_inferred = "model_inferred"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class FeedbackVerdict(StrEnum):
    """对某套候选的态度。**只有两种** —— "一般"这种中间态没有消费方。"""

    like = "like"
    dislike = "dislike"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class FeedbackReason(StrEnum):
    """有界的可选原因。

    为什么是枚举而不是自由文本：原因要能用来做**可解释**的调整与统计，
    自由文本既没法聚合，也容易变成一段用户隐私的侧写。真需要补充说明时，
    那是另一个功能（带审核与保留策略），不是这一轮。
    """

    fit = "fit"
    not_my_style = "not_my_style"
    color_mismatch = "color_mismatch"
    wrong_occasion = "wrong_occasion"
    uncomfortable = "uncomfortable"
    other = "other"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class OutfitOccasion(StrEnum):
    """穿搭场合。第一版够用即可，后续增补只需要改 CHECK 约束。"""

    work = "work"
    casual = "casual"
    date = "date"
    party = "party"
    sport = "sport"
    travel = "travel"
    formal = "formal"
    other = "other"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class CleanupKind(StrEnum):
    """待删文件的来源（Phase 12 的清理队列）。

    眼下只有识别草稿。多一列 `kind` 而不是靠 storage_key 猜语义：将来若有
    别的表产出待删文件，队列不必改结构，也不必在应用层维护"这条键属于哪张表"。
    """

    draft_image = "draft_image"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class CleanupState(StrEnum):
    """墓碑状态。只有两态，**没有** `done` —— 删成功就直接删行。

    多留一个 `done` 只会让表无限增长，而"删完了"这件事没有查询方。
    `dead` 是显式的停手：有界重试用完，等运维看，不再自动重试。
    """

    pending = "pending"
    dead = "dead"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class WorkerRunStatus(StrEnum):
    """一次清理任务的结果。

    - `ok`：跑完且没有剩余（或剩余只因批量上限，且已记数）
    - `partial`：被总耗时/批量上限/停止信号截断，或**提交结果未知**，下一轮继续
    - `stopped`：收到停止信号后主动收尾
    - `failed`：出现不可继续的错误（数据库不可用等）

    `partial` 不是失败：清理本来就是"每次做一点"的任务，把它报成失败只会让人
    每天看到一次红色。
    """

    ok = "ok"
    partial = "partial"
    stopped = "stopped"
    failed = "failed"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class WorkerTaskName(StrEnum):
    """Worker 里实际存在的任务。**只有三个** —— 没有模型任务、邮件或推送。"""

    draft_images = "draft_images"
    receipts = "receipts"
    #: Phase 14：清自己的执行记录（观测数据，不是业务数据）
    worker_runs = "worker_runs"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)
