"""显式偏好路由（Phase 6）。

三个端点，语义各自明确：

| 端点 | 语义 | 清除范围 |
|---|---|---|
| `GET /preferences` | 读取当前用户的全部偏好标签 | — |
| `PUT /preferences` | **整体替换**显式偏好（缺省类别等于清空该类） | 只替换 `user_explicit` |
| `DELETE /preferences` | 清除全部显式偏好 | 只清 `user_explicit`，不动 `model_inferred` |

为什么"清除"单独给一个 DELETE，而不是让客户端 PUT 两个空数组：
两者效果相同，但 DELETE 把"我要清空"表达成一次幂等操作 —— 客户端不需要
先 GET 再回写空列表，也就不会出现"读到的版本已经过期"的覆盖问题。

写操作按 §9.6 要求 `Origin` + CSRF，由依赖统一施加。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response, status

from app.api.deps import PreferenceRepositoryDep, require_csrf, require_origin
from app.api.v1.schemas.preference import (
    PreferenceLimitOut,
    PreferencesOut,
    PreferencesUpdate,
    PreferenceTagOut,
)
from app.models.enums import PreferenceSource
from app.models.preference import MAX_TAG_LENGTH, MAX_TAGS_PER_KIND, PreferenceTag

router = APIRouter(prefix="/preferences", tags=["preferences"])

#: 写操作统一要求的两个依赖。顺序即执行顺序：先 Origin（403 或放行），
#: 再 CSRF（仅当解析出有效会话）。
_WRITE_DEPENDENCIES = [Depends(require_origin), Depends(require_csrf)]

_EXPLICIT = PreferenceSource.user_explicit.value


def _to_out(tags: list[PreferenceTag]) -> PreferencesOut:
    """把标签行组装成响应。

    `updated_at` 只统计**显式**条目：推断条目的时间戳不代表"用户上次改偏好"。
    """
    style: list[PreferenceTagOut] = []
    avoid: list[PreferenceTagOut] = []
    for tag in tags:
        entry = PreferenceTagOut(label=tag.label, source=PreferenceSource(tag.source))
        if tag.kind == "style":
            style.append(entry)
        elif tag.kind == "avoid":
            avoid.append(entry)

    explicit_times = [tag.updated_at for tag in tags if tag.source == _EXPLICIT]
    return PreferencesOut(
        style=style,
        avoid=avoid,
        updated_at=max(explicit_times) if explicit_times else None,
        limits=PreferenceLimitOut(
            max_per_kind=MAX_TAGS_PER_KIND,
            max_tag_length=MAX_TAG_LENGTH,
        ),
    )


@router.get(
    "",
    response_model=PreferencesOut,
    summary="读取我的偏好",
    description=(
        "返回风格偏好与避免事项。从未设置过时两个列表都为空、`updated_at` 为 null。\n\n"
        "`limits` 一并返回数量与长度上限，客户端不必抄一份常量。"
    ),
)
def read_preferences(repo: PreferenceRepositoryDep) -> PreferencesOut:
    return _to_out(repo.list_tags())


@router.put(
    "",
    response_model=PreferencesOut,
    summary="设置/替换我的偏好",
    description=(
        "整体替换显式偏好：`style` 与 `avoid` 都按提交内容覆盖，缺省即清空该类。\n\n"
        f"每类最多 {MAX_TAGS_PER_KIND} 条、每条最多 {MAX_TAG_LENGTH} 字；重复项自动去重。\n\n"
        "只覆盖 `user_explicit` 来源的条目，不会改动模型推断的条目。"
    ),
    responses={
        403: {"description": "Origin 缺失/不在白名单，或 CSRF 令牌无效"},
        422: {"description": "超过数量/长度上限，或字段不合法"},
    },
    dependencies=_WRITE_DEPENDENCIES,
)
def update_preferences(payload: PreferencesUpdate, repo: PreferenceRepositoryDep) -> PreferencesOut:
    tags = repo.replace_explicit(style=payload.style, avoid=payload.avoid)
    return _to_out(tags)


@router.delete(
    "",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="清除我的偏好",
    description=(
        "删除当前用户全部**显式**偏好。返回 204 且无响应体；"
        "本来就没有偏好时同样 204（幂等）。"
    ),
    responses={403: {"description": "Origin 缺失/不在白名单，或 CSRF 令牌无效"}},
    dependencies=_WRITE_DEPENDENCIES,
)
def clear_preferences(repo: PreferenceRepositoryDep) -> Response:
    repo.clear_explicit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
