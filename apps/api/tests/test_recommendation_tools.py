"""工具白名单的测试（Phase 10）。

工具层是"工作流能碰到用户数据的唯一入口"，所以这里测的不是"能不能读"，而是
**不能做什么**：

- 不能按名字调用任意东西（没有 `getattr`，名字必须命中枚举）；
- 不能带额外参数（`extra="forbid"`），因此 `user_id` 只会让请求失败；
- 参数错误时消息里只有字段名，不回显字段值（值可能是用户输入）。
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from app.core.config import Settings
from app.llm import LlmClient
from app.llm.providers import FakeProvider
from app.services.recommendation_service import RecommendationService
from app.services.recommendation_tools import (
    ToolName,
    ToolParamsInvalid,
    ToolRegistry,
    UnknownTool,
)


@dataclass
class _Row:
    id: int
    name: str
    category: str
    color: str | None


class _ItemRepo:
    def __init__(self, rows: list[tuple[_Row, bool]]) -> None:
        self._rows = rows
        self.limit: int | None = None

    def list_items_with_image(self, *, limit: int) -> list[tuple[_Row, bool]]:
        self.limit = limit
        return self._rows[:limit]

    def count_items(self) -> int:
        return len(self._rows)


class _PrefRepo:
    def __init__(self, tags: list[SimpleNamespace]) -> None:
        self._tags = tags

    def list_tags(self) -> list[SimpleNamespace]:
        return list(self._tags)


ROWS = [
    (_Row(1, "白衬衫", "top", "白色"), False),
    (_Row(2, "牛仔裤", "bottom", "蓝色"), True),
]


def make_registry(*, rows=None, tags=None) -> tuple[ToolRegistry, _ItemRepo]:
    settings = Settings(_env_file=None, llm_provider="fake")
    items = _ItemRepo(ROWS if rows is None else rows)
    tags = tags if tags is not None else [
        SimpleNamespace(kind="style", label="简约", source="user_explicit"),
        SimpleNamespace(kind="style", label="复古", source="model_inferred"),
    ]
    service = RecommendationService(
        items=items,
        preferences=_PrefRepo(tags),
        llm=LlmClient(settings, provider=FakeProvider(), sleep=lambda _s: None),
        settings=settings,
    )
    return ToolRegistry(service), items


# ---------------------------------------------------------------------------
# 白名单
# ---------------------------------------------------------------------------


def test_only_read_tools_are_exposed():
    registry, _items = make_registry()

    assert registry.names == ("wardrobe.read", "preferences.read", "feedback.read")
    assert [spec.name for spec in registry.specs] == [
        ToolName.wardrobe_read,
        ToolName.preferences_read,
        ToolName.feedback_read,
    ]
    assert all(spec.read_only is True for spec in registry.specs)


def test_there_is_no_runtime_registration_entry_point():
    """没有 `register()`：工具表在构造时写死，运行期无法往里加东西。"""
    registry, _items = make_registry()

    for forbidden in ("register", "add", "update", "extend"):
        assert not hasattr(registry, forbidden)


@pytest.mark.parametrize(
    "name",
    ["delete_item", "items.delete", "os.system", "__import__", "wardrobe.read ", ""],
)
def test_unknown_tool_names_are_rejected(name):
    registry, _items = make_registry()

    with pytest.raises(UnknownTool):
        registry.invoke(name)


def test_a_callable_cannot_be_smuggled_in_as_a_tool_name():
    registry, _items = make_registry()

    with pytest.raises(UnknownTool):
        registry.invoke(print)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------


def test_parameters_cannot_carry_a_user_id():
    """工具参数里没有"以谁的身份读"这个概念：多传就失败，而不是被忽略。"""
    registry, _items = make_registry()

    with pytest.raises(ToolParamsInvalid) as caught:
        registry.invoke("wardrobe.read", {"limit": 10, "user_id": 2})

    message = str(caught.value)
    assert "user_id" in message
    # 只报字段名，不回显字段值
    assert "2" not in message


def test_preferences_tool_rejects_any_parameter():
    registry, _items = make_registry()

    with pytest.raises(ToolParamsInvalid):
        registry.invoke("preferences.read", {"user_id": 1})


@pytest.mark.parametrize("limit", [0, -1, 501, "abc", None, True])
def test_limit_is_bounded(limit):
    registry, _items = make_registry()

    with pytest.raises(ToolParamsInvalid):
        registry.invoke("wardrobe.read", {"limit": limit})


def test_parameter_error_does_not_echo_user_input():
    registry, _items = make_registry()

    with pytest.raises(ToolParamsInvalid) as caught:
        registry.invoke("wardrobe.read", {"limit": "SECRET-VALUE-42"})

    assert "limit" in str(caught.value)
    assert "SECRET-VALUE-42" not in str(caught.value)


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------


def test_wardrobe_read_returns_items_and_the_total():
    registry, items = make_registry()

    wardrobe, total = registry.invoke("wardrobe.read", {"limit": 1})

    assert items.limit == 1
    assert total == 2
    assert len(wardrobe) == 1
    assert wardrobe[0].name == "白衬衫"


def test_wardrobe_read_honours_the_default_limit():
    registry, items = make_registry()

    registry.invoke("wardrobe.read")

    assert items.limit == 60


def test_preferences_read_returns_only_explicit_tags():
    registry, _items = make_registry()

    style, avoid = registry.invoke("preferences.read", {})

    assert style == ["简约"]
    assert avoid == []
