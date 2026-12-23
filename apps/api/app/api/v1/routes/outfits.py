"""手动穿搭记录路由（Phase 6）。

边界：

- 归属只来自 `UserContext`；请求体里出现 `user_id` 会 422（`extra="forbid"`）；
- 他人的 / 不存在的记录一律 **同一个 404**，不泄露存在性；
- 详情返回**快照**，删除衣物后仍可读；本轮不产出任何"推荐/反馈"字段；
- 写操作要求 `Origin` + CSRF。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Response, status

from app.api.deps import OutfitRepositoryDep, require_csrf, require_origin
from app.api.v1.schemas.outfit import (
    InspirationCreate,
    OutfitCreate,
    OutfitItemSnapshot,
    OutfitListResponse,
    OutfitRead,
    OutfitSummary,
)
from app.core.errors import NotFoundError
from app.models.enums import ItemCategory, OutfitOccasion
from app.models.outfit import Outfit, OutfitItem

router = APIRouter(prefix="/outfits", tags=["outfits"])

_OUTFIT_NOT_FOUND_CODE = "outfit_not_found"
_OUTFIT_NOT_FOUND_MESSAGE = "穿搭记录不存在"

#: 与衣物路由同形：越权与不存在共用一个错误对象
_ITEM_NOT_FOUND_CODE = "item_not_found"
_ITEM_NOT_FOUND_MESSAGE = "衣物不存在"

OutfitIdPath = Annotated[int, Path(ge=1, description="穿搭记录 ID")]


def _not_found() -> NotFoundError:
    return NotFoundError(_OUTFIT_NOT_FOUND_MESSAGE, code=_OUTFIT_NOT_FOUND_CODE)


def _snapshot(item: OutfitItem) -> OutfitItemSnapshot:
    return OutfitItemSnapshot(
        item_id=item.item_id,
        name=item.item_name,
        category=ItemCategory(item.item_category),
        color=item.item_color,
        position=item.position,
        item_available=item.item_id is not None,
    )


def _to_read(outfit: Outfit) -> OutfitRead:
    return OutfitRead(
        id=outfit.id,
        worn_on=outfit.worn_on,
        occasion=OutfitOccasion(outfit.occasion),
        note=outfit.note,
        items=[_snapshot(item) for item in outfit.items],
        created_at=outfit.created_at,
        updated_at=outfit.updated_at,
        source=outfit.source,
    )


def _to_summary(outfit: Outfit) -> OutfitSummary:
    ordered = sorted(outfit.items, key=lambda item: item.position)
    return OutfitSummary(
        id=outfit.id,
        worn_on=outfit.worn_on,
        occasion=OutfitOccasion(outfit.occasion),
        note=outfit.note,
        item_count=len(ordered),
        preview=[item.item_name for item in ordered[:3]],
        created_at=outfit.created_at,
        source=outfit.source,
    )


@router.post(
    "/inspiration",
    response_model=OutfitRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
def create_inspiration(payload: InspirationCreate, repo: OutfitRepositoryDep) -> OutfitRead:
    outfit = repo.create_inspiration(
        worn_on=payload.worn_on, occasion=payload.occasion.value, note=payload.note,
        items=[(item.name, item.category.value) for item in payload.items],
    )
    return _to_read(outfit)


@router.post(
    "",
    response_model=OutfitRead,
    status_code=status.HTTP_201_CREATED,
    summary="记录一次穿搭",
    description=(
        "从自己的衣柜里选 1–10 件衣物，加上穿搭日期与场合，保存为一条记录。\n\n"
        "**保存的是当时的快照**（名称/类别/颜色）：之后改衣物或删衣物都不影响这条记录。\n\n"
        "所选衣物必须全部属于当前用户；有任何一件不属于（或不存在）→ 整条记录都不保存，"
        "返回 `404 item_not_found` —— 不做部分写入。\n\n"
        "`worn_on` 是穿搭日期，与系统写入时间 `created_at` 是两件事。"
    ),
    responses={
        404: {"description": "所选衣物中有不存在或不属于当前用户的"},
        422: {"description": "日期越界、件数越界或字段不合法"},
    },
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
def create_outfit(payload: OutfitCreate, repo: OutfitRepositoryDep) -> OutfitRead:
    outfit = repo.create(
        worn_on=payload.worn_on,
        occasion=payload.occasion.value,
        note=payload.note,
        item_ids=payload.item_ids,
    )
    if outfit is None:
        raise NotFoundError(_ITEM_NOT_FOUND_MESSAGE, code=_ITEM_NOT_FOUND_CODE)
    return _to_read(outfit)


@router.get(
    "",
    response_model=OutfitListResponse,
    summary="列出我的穿搭记录",
    description="按穿搭日期倒序（同日按创建顺序倒序）。只返回当前用户的记录。",
)
def list_outfits(
    repo: OutfitRepositoryDep,
    limit: Annotated[int, Query(ge=1, le=100, description="每页数量")] = 20,
    offset: Annotated[int, Query(ge=0, description="跳过条数")] = 0,
) -> OutfitListResponse:
    rows = repo.list_outfits(limit=limit, offset=offset)
    return OutfitListResponse(
        items=[_to_summary(row) for row in rows],
        total=repo.count_outfits(),
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{outfit_id}",
    response_model=OutfitRead,
    summary="查看一次穿搭",
    description="返回完整快照。衣物已删除的条目 `item_id` 为 null、`item_available` 为 false。",
    responses={404: {"description": "记录不存在或不属于当前用户"}},
)
def read_outfit(outfit_id: OutfitIdPath, repo: OutfitRepositoryDep) -> OutfitRead:
    outfit = repo.get_outfit(outfit_id)
    if outfit is None:
        raise _not_found()
    return _to_read(outfit)


@router.delete(
    "/{outfit_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除一次穿搭记录",
    description=(
        "删除记录本身（连带其快照行）。**不影响衣物**：删记录不等于把衣服从衣柜删掉。\n\n"
        "他人记录与不存在记录同样返回 404。"
    ),
    responses={404: {"description": "记录不存在或不属于当前用户"}},
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
def delete_outfit(outfit_id: OutfitIdPath, repo: OutfitRepositoryDep) -> Response:
    if not repo.delete(outfit_id):
        raise _not_found()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
