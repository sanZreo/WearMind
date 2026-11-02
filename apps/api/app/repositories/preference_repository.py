"""显式偏好仓储（Phase 6）。

隔离方式与 `ItemRepository` 完全一致：构造时绑定 `UserContext`，
没有任何接收 `user_id` 的公开方法。

## 为什么"替换"要分两步 flush

SQLAlchemy 的 unit of work 在同一张表上默认**先 INSERT 后 DELETE**。
如果只是 `execute(delete(...))` 之后 `add()` 再统一 flush，DELETE 会晚于 INSERT，
新旧标签撞 `uq_preference_tags_user_id_kind_label`，用户看到的是 500。

因此这里先执行 DELETE 语句（`execute` 会**立刻**发 SQL），再 `add()` 新行。
顺序由代码固定，不依赖 flush 的默认优先级。

## 只动 `user_explicit`

替换与清除的 WHERE 都带 `source = 'user_explicit'`。将来的推断条目不会被用户
点一次"保存"就抹掉 —— 这是路线图 Phase 6 的验收项"模型推断不会静默覆盖显式偏好"
在存储层的落点。
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.user_context import UserContext
from app.db.session import CommitOutcomeUnknown
from app.models.enums import PreferenceSource
from app.models.preference import PreferenceTag

_EXPLICIT = PreferenceSource.user_explicit.value


class PreferenceRepository:
    __slots__ = ("_ctx", "_session")

    def __init__(self, session: Session, ctx: UserContext) -> None:
        if not isinstance(ctx, UserContext):
            raise TypeError("PreferenceRepository 必须接收 UserContext 实例")
        self._ctx = ctx
        self._session = session

    @property
    def ctx(self) -> UserContext:
        return self._ctx

    @property
    def _user_id(self) -> int:
        return self._ctx.user_id

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_tags(self) -> list[PreferenceTag]:
        """当前用户的全部标签（含未来的推断条目），按类别与写入顺序排列。"""
        stmt = (
            select(PreferenceTag)
            .where(PreferenceTag.user_id == self._user_id)
            .order_by(PreferenceTag.kind, PreferenceTag.created_at, PreferenceTag.id)
        )
        return list(self._session.execute(stmt).scalars().all())

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def replace_explicit(self, *, style: Iterable[str], avoid: Iterable[str]) -> list[PreferenceTag]:
        """用给定内容**整体替换**该用户的显式标签，返回替换后的全部标签。

        调用方负责去重与上限判定（见 `schemas/preference.py`）；这里只保证
        "要么整组生效，要么一条都不变"。
        """
        try:
            # 先删后插：必须让 DELETE 先落地，否则撞唯一约束（见模块注释）
            self._session.execute(
                delete(PreferenceTag).where(
                    PreferenceTag.user_id == self._user_id,
                    PreferenceTag.source == _EXPLICIT,
                )
            )
            for kind, labels in (("style", style), ("avoid", avoid)):
                for label in labels:
                    self._session.add(
                        PreferenceTag(
                            user_id=self._user_id,
                            kind=kind,
                            label=label,
                            source=_EXPLICIT,
                        )
                    )
            self._session.flush()
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        self._commit()
        return self.list_tags()

    def clear_explicit(self) -> int:
        """删除该用户的全部显式标签，返回删除行数。推断条目不受影响。"""
        try:
            result = self._session.execute(
                delete(PreferenceTag).where(
                    PreferenceTag.user_id == self._user_id,
                    PreferenceTag.source == _EXPLICIT,
                )
            )
            deleted = int(result.rowcount or 0)
        except SQLAlchemyError:
            self._rollback_quietly()
            raise
        self._commit()
        return deleted

    # ------------------------------------------------------------------
    def _commit(self) -> None:
        """提交阶段的失败翻译成 `CommitOutcomeUnknown`（与 `ItemRepository` 同义）。"""
        try:
            self._session.commit()
        except SQLAlchemyError as exc:
            self._rollback_quietly()
            raise CommitOutcomeUnknown() from exc

    def _rollback_quietly(self) -> None:
        try:
            self._session.rollback()
        except SQLAlchemyError:  # 回滚失败不得覆盖原始异常
            pass
