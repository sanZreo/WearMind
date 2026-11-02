"""显式偏好标签（Phase 6）。

## 为什么是"标签子表"而不是一个 JSON 大字段

需求是"有界、结构化、限制数量与文本长度"。JSONB 数组能存，但：
- 元素长度与数量只能靠应用层自觉，数据库管不了；
- 想按标签查（"有多少人避开荧光色"）要写 `jsonb_array_elements`，索引也不自然；
- 未来模型推断要共存时，每条要有自己的 `source`，JSON 里再塞一层对象就更难受。

拆成行之后，`UNIQUE (user_id, kind, label)`、`length(label) <= 32`、
`kind IN (...)` 全都能写成约束，非法数据进不来。

## 数量上限（每类 8 条）为什么在应用层

PostgreSQL 的 CHECK **不允许子查询**，"同一 user 同一 kind 不超过 8 行"没法写成
列约束。用触发器能做到，但为一条产品规则引入触发器，会让所有写入路径都背上它。
折中：应用层在同一个事务里先删后插（替换语义），上限在写入前判定；
数据库仍保留唯一约束与长度约束兜底。

## 显式与推断

`source` 逐条记录，而不是整表一个值：将来同一位用户可能既有自己写的
"简约"，也有模型推断的"偏冷色"。替换与清除**只作用于 `user_explicit`**，
推断条目不会被一次保存悄悄覆盖（路线图 Phase 6 的验收项）。
"""

from __future__ import annotations

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Identity, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.models.enums import PreferenceKind, PreferenceSource

#: 每类偏好的条数上限（应用层判定；见模块注释）
MAX_TAGS_PER_KIND = 8

#: 单个标签的最大字符数。32 足够写"日系通勤""不要荧光色"，又不至于变成一段话。
MAX_TAG_LENGTH = 32

_KINDS_IN = ", ".join(f"'{value}'" for value in PreferenceKind.values())
_SOURCES_IN = ", ".join(f"'{value}'" for value in PreferenceSource.values())


class PreferenceTag(Base, TimestampMixin):
    __tablename__ = "preference_tags"

    __table_args__ = (
        # 同一用户、同一类别下不允许重复标签 —— 重复保存是客户端 bug，不是数据
        UniqueConstraint("user_id", "kind", "label"),
        CheckConstraint(f"kind IN ({_KINDS_IN})", name="kind_valid"),
        CheckConstraint(f"source IN ({_SOURCES_IN})", name="source_valid"),
        # 空标签、全空白标签都没有意义（应用层已 strip，这里兜底）
        CheckConstraint("length(btrim(label)) > 0", name="label_not_blank"),
        CheckConstraint(f"length(label) <= {MAX_TAG_LENGTH}", name="label_length"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    label: Mapped[str] = mapped_column(String(MAX_TAG_LENGTH), nullable=False)
    source: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=PreferenceSource.user_explicit.value,
        server_default=PreferenceSource.user_explicit.value,
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<PreferenceTag user_id={self.user_id} kind={self.kind!r} label={self.label!r}>"
