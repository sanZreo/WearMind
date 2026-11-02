"""工作流能碰到的工具（Phase 10）：固定白名单、结构化参数、全部只读。

## 为什么只给两个工具

工作流要完成的事情只有一件：把"当前用户的衣物 + 显式偏好"交给规则算候选。
所以工具就是这两次读取。**没有**写工具 —— 生成推荐不建衣物、不改偏好、不删数据，
"保存为穿搭记录"永远是用户点按钮后走 `POST /outfits`，不在这条链路里。

## 为什么不是"通用工具调用"

三个拒绝：

- **不接受任意函数名**：名字必须命中 `ToolName` 枚举，否则 `UnknownTool`。
  没有 `getattr(module, name)` 这种写法 —— 那等于把整个模块的方法表暴露给调用方。
- **不接受任意参数**：参数用 pydantic 校验且 `extra="forbid"`，多传一个字段就是
  `ToolParamsInvalid`。因此**传 `user_id` 只会失败**，不会改变归属：仓储在构造时
  就绑定了 `UserContext`，工具的参数里根本没有"以谁的身份读"这个概念。
- **不接受 URL / SQL / 路径**：参数里只有 `limit` 这样的标量；没有字符串能被当成
  地址或查询。

## 本轮模型不调用工具

模型没有工具调用能力（Phase 7 只实现了文本与结构化输出），它看到的是已经算好的
候选编号。这个注册表由**工作流的固定顺序**调用，不由模型调用。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.services.recommendation_service import RecommendationService


class ToolName(StrEnum):
    wardrobe_read = "wardrobe.read"
    preferences_read = "preferences.read"
    #: 最近反馈的组合签名。**只有签名**，没有"这个人是什么口味"的结论。
    feedback_read = "feedback.read"


class UnknownTool(Exception):
    """调用了一个不在白名单里的工具。"""


class ToolParamsInvalid(Exception):
    """参数不合契约。消息里只有**字段名**，不含字段值（值可能是用户内容）。"""


class _Params(BaseModel):
    #: `strict=True`：`True` 不会被悄悄当成 1。工具参数由内部代码构造，
    #: 没有"宽容一点更好用"的理由 —— 宽松只会让错误在上游更晚被发现。
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ReadWardrobeParams(_Params):
    #: 参与组合的衣物上限。上限本身由配置决定，工具只接受一个正数。
    limit: int = Field(default=60, ge=1, le=500)


class ReadPreferencesParams(_Params):
    """没有参数 —— 但保留一个空模型，好让"多传字段即拒绝"这条规则对所有工具一致。"""


class ReadFeedbackParams(_Params):
    """同样没有参数：窗口（14 天）与条数（40）是**服务端策略**，不是调用方可选项。"""


@dataclass(frozen=True)
class ToolSpec:
    name: ToolName
    params: type[BaseModel]
    #: 第一版所有工具都是只读的。这个字段是给将来的审计与测试用的显式声明，
    #: 不是装饰 —— 测试会断言它为 True。
    read_only: bool = True


class ToolRegistry:
    """一次工作流运行内的工具表。构造时就把处理器写死，没有运行时注册入口。"""

    __slots__ = ("_handlers", "_specs")

    def __init__(self, service: RecommendationService) -> None:
        # 处理器的类型是"某种参数模型 → 某个结果"，注册表内部用 Any 抹掉差异；
        # 对外只经 `invoke()`，参数在校验之后才进处理器。
        self._handlers: dict[ToolName, Callable[[Any], Any]] = {
            ToolName.wardrobe_read: lambda params: service.load_wardrobe(limit=params.limit),
            ToolName.preferences_read: lambda _params: service.load_preferences(),
            ToolName.feedback_read: lambda _params: service.load_feedback_signals(),
        }
        self._specs: dict[ToolName, ToolSpec] = {
            ToolName.wardrobe_read: ToolSpec(ToolName.wardrobe_read, ReadWardrobeParams),
            ToolName.preferences_read: ToolSpec(ToolName.preferences_read, ReadPreferencesParams),
            ToolName.feedback_read: ToolSpec(ToolName.feedback_read, ReadFeedbackParams),
        }

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        return tuple(self._specs.values())

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(spec.name.value for spec in self._specs.values())

    def invoke(self, name: str, params: dict[str, Any] | None = None) -> Any:
        """按名字调用工具。

        `name` 来自调用方（工作流自己写死），但仍然走枚举校验：这个入口是
        "唯一能操作数据的地方"，多一道检查比省一行代码重要。
        """
        try:
            tool = ToolName(name)
        except ValueError:
            raise UnknownTool(f"unknown tool: {name!r}") from None

        spec = self._specs[tool]
        try:
            parsed = spec.params.model_validate(params or {})
        except ValidationError as exc:
            # 只取字段路径。`str(exc)` 会带上用户输入的值，绝不能进异常消息。
            fields = sorted(
                {".".join(str(part) for part in error["loc"]) or "body" for error in exc.errors()}
            )
            raise ToolParamsInvalid(
                f"invalid parameters for {tool.value}: {','.join(fields)}"
            ) from None

        return self._handlers[tool](parsed)


__all__ = [
    "ReadFeedbackParams",
    "ReadPreferencesParams",
    "ReadWardrobeParams",
    "ToolName",
    "ToolParamsInvalid",
    "ToolRegistry",
    "ToolSpec",
    "UnknownTool",
]
