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


class ItemSeason(StrEnum):
    """衣物适穿的季节（Phase 23）。`None` 表示未填写，不是"四季通用"。

    刻意不设一个 `all` 值：未填写与"四季都可穿"是两件事，前者是"不知道"，
    后者是用户的明确判断；把两者混成一个值会让后续筛选/推荐无法区分。
    """

    spring = "spring"
    summer = "summer"
    autumn = "autumn"
    winter = "winter"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class ItemThickness(StrEnum):
    """衣物厚薄（Phase 23）。同样用 `None` 表示未填写。"""

    thin = "thin"
    medium = "medium"
    thick = "thick"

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

    多一列 `kind` 而不是靠 storage_key 猜语义：不同来源的删除路径与存储根不同
    （图片 vs 导出 JSON），队列不必改结构，也不必在应用层维护"这条键属于哪张表"。
    """

    draft_image = "draft_image"
    #: Phase 19：账号删除时收集的正式衣物图片
    item_image = "item_image"
    #: Phase 19：过期或被账号删除的导出文件
    export_file = "export_file"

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


class UserRole(StrEnum):
    """最小角色集合（Phase 16）。**只有两个**：普通用户与管理员。

    刻意不做权限点表 / 角色树：本阶段能被"角色"门控的只有 `/admin` 一组端点，
    多一层模型只会多一份将来要迁移的结构。角色**只能**由受控 CLI 修改，
    没有任何 HTTP 端点接受角色字段（注册、资料更新都不接受）。
    """

    user = "user"
    admin = "admin"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class UserStatus(StrEnum):
    """账号状态。`disabled` 的语义是"拒绝访问"，**不是删除**。

    停用不删任何业务数据；它只让该用户既有的会话立即失效、后续登录被拒。
    恢复（→ `active`）不会复活已撤销的会话 —— `revoked_at` 是一次性的。

    `deletion_pending` 是 Phase 19 的自助删除：账号已被锁定（不能登录、不能
    再用旧会话），数据由 Worker 异步清理。它与 `disabled` 分开，是为了让
    "管理员停用"和"本人要求删除"在排查时不会混为一谈。
    """

    active = "active"
    disabled = "disabled"
    deletion_pending = "deletion_pending"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class AdminAction(StrEnum):
    """会被写进 `admin_audit_log` 的动作名。新增动作 = 改 CHECK 约束的迁移。"""

    user_create = "user.create"
    user_disable = "user.disable"
    user_enable = "user.enable"
    user_revoke_sessions = "user.revoke_sessions"
    registration_close = "registration.close"
    registration_open = "registration.open"
    role_grant = "role.grant"
    role_revoke = "role.revoke"
    # BYOK 目录（Phase 17 收口）：目标 `target_public_id` 存供应商 slug
    model_provider_create = "model_provider.create"
    model_provider_update = "model_provider.update"
    #: Phase 19 自助删号。只记目标 `public_id` 快照与结果，不记邮箱或内容；
    #: 外键在用户行删除后置空，快照仍可读。
    account_delete = "account.delete"
    #: Phase 22 管理员离线重置口令（CLI）：改密 + 撤销全部会话。
    #: 只记目标快照与结果，绝不记新口令或 `secret_hash`。
    user_reset_password = "user.reset_password"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class AdminAuditResult(StrEnum):
    """审计结果。`denied` 是"权限/守卫拒绝"（403/409），`failed` 是服务端异常。"""

    ok = "ok"
    denied = "denied"
    failed = "failed"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class ModelSource(StrEnum):
    """一次模型调用用的是哪一类配置。

    `personal` 与 `public` **互不回退**：选了个人配置就在个人配置上失败，
    不会"悄悄改用公共付费 Key"。这条约束靠取值本身表达，而不是靠调用方自觉。
    """

    none = "none"
    public = "public"
    personal = "personal"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class ModelProtocol(StrEnum):
    """支持的协议。**只有一种** —— 未实现的协议不写在这里，免得看起来"通用兼容"。"""

    openai_compatible = "openai_compatible"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class ModelTestStatus(StrEnum):
    """最近一次"测试连接"的结果。**不含"视觉能力"** —— 那是单独一列。"""

    ok = "ok"
    failed = "failed"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class WorkerTaskName(StrEnum):
    """Worker 里实际存在的任务。**没有模型任务、邮件或推送。**

    Phase 19 增加了两个：过期导出文件、账号删除。两者都只做数据库/文件清理，
    不发起任何网络请求。Phase 20 增加 `maintenance`：过期会话与一次性令牌。
    """

    draft_images = "draft_images"
    receipts = "receipts"
    #: Phase 14：清自己的执行记录（观测数据，不是业务数据）
    worker_runs = "worker_runs"
    #: Phase 19：过期导出文件（行 + 文件）
    exports = "exports"
    #: Phase 19：已受理的账号删除（行 + 图片/导出文件墓碑）
    account_deletions = "account_deletions"
    #: Phase 20：过期会话与一次性令牌（纯数据库清理，不碰文件）
    maintenance = "maintenance"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class ExportState(StrEnum):
    """本人数据导出的状态。

    只有 `ready` 的行可以下载；`expired` 是**读时计算**的展示态（文件已过有效期），
    Worker 会删掉行与文件。`failed` 可以重试（重新发起一次导出）。
    """

    ready = "ready"
    failed = "failed"
    expired = "expired"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class DeletionState(StrEnum):
    """账号删除任务的状态。

    **没有 `failed` 终态**：删除失败时回到 `pending` 并退避重试 —— 把账号留在
    "已锁定 + 数据未删"是可恢复的安全状态；标成 failed 反而会让它永远卡在那儿。
    失败原因记在 `last_error_class`（只记类名）。
    """

    pending = "pending"
    completed = "completed"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)


class AuthTokenPurpose(StrEnum):
    """一次性令牌的用途。"""

    password_reset = "password_reset"
    email_verify = "email_verify"

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(member.value for member in cls)
