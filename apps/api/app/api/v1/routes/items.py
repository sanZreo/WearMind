"""衣物 CRUD 路由。

安全要点：
- 归属永远来自 `get_user_context`，路由体里没有任何 user_id 入参；
- **写操作**（POST/PATCH/DELETE）按 §9.6 要求 `Origin`（缺失/不在白名单 → 403）
  与 `X-CSRF-Token`（**仅当解析出有效会话时**；开发身份没有会话，令牌无从绑定），
  由 `app/api/deps.py` 的两个依赖统一施加，不落到每个路由体里。2026-10-27（T8a）
  起这层才存在 —— 在此之前是 §19.2 记录的「T4→T8a 无保护窗口」；
- 查询他人衣物与查询不存在的衣物返回**完全相同**的 404，不泄露资源存在性；
- 不把异常、SQL 或连接串写进响应（由 `app/core/errors.py` 统一兜底）。
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, File, Path, Query, Response, UploadFile, status
from fastapi.responses import FileResponse

from app.api.deps import (
    ImageStorageDep,
    ItemRepositoryDep,
    require_csrf,
    require_origin,
)
from app.api.v1.schemas.item import (
    ItemCreate,
    ItemImageRead,
    ItemListResponse,
    ItemRead,
    ItemUpdate,
)
from app.core.config import get_settings
from app.core.errors import NotFoundError
from app.db.session import CommitOutcomeUnknown
from app.services.image_pipeline import normalize_image

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/items", tags=["items"])

# 统一的"衣物不存在"错误：越权访问与真的不存在走同一个错误对象。
# 不区分二者是刻意的 —— 区分就等于告诉攻击者"这个 id 存在，只是不属于你"。
_ITEM_NOT_FOUND_CODE = "item_not_found"
_ITEM_NOT_FOUND_MESSAGE = "衣物不存在"

ItemIdPath = Annotated[int, Path(ge=1, description="衣物 ID")]


def _not_found() -> NotFoundError:
    return NotFoundError(_ITEM_NOT_FOUND_MESSAGE, code=_ITEM_NOT_FOUND_CODE)


@router.post(
    "",
    response_model=ItemRead,
    status_code=status.HTTP_201_CREATED,
    summary="新增衣物",
    description=(
        "为**当前用户**创建衣物。归属由服务端身份上下文决定，"
        "请求体中出现 user_id / id 等未声明字段会被 422 拒绝。"
    ),
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
def create_item(payload: ItemCreate, repo: ItemRepositoryDep) -> ItemRead:
    item = repo.create_item(
        name=payload.name,
        category=payload.category.value,
        color=payload.color,
        image_ref=payload.image_ref,
        season=payload.season.value if payload.season is not None else None,
        thickness=payload.thickness.value if payload.thickness is not None else None,
        material=payload.material,
        occasion=payload.occasion.value if payload.occasion is not None else None,
        brand=payload.brand,
        size=payload.size,
    )
    return ItemRead.model_validate(item)


@router.get(
    "",
    response_model=ItemListResponse,
    summary="列出我的衣物",
    description="只返回当前用户的衣物，按创建时间倒序。",
)
def list_items(
    repo: ItemRepositoryDep,
    limit: Annotated[int, Query(ge=1, le=100, description="每页数量")] = 50,
    offset: Annotated[int, Query(ge=0, description="跳过条数")] = 0,
) -> ItemListResponse:
    items = repo.list_items(limit=limit, offset=offset)
    return ItemListResponse(
        items=[ItemRead.model_validate(item) for item in items],
        total=repo.count_items(),
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{item_id}",
    response_model=ItemRead,
    summary="查看单件衣物",
    responses={404: {"description": "衣物不存在或不属于当前用户"}},
)
def get_item(item_id: ItemIdPath, repo: ItemRepositoryDep) -> ItemRead:
    item = repo.get_item(item_id)
    if item is None:
        raise _not_found()
    return ItemRead.model_validate(item)


@router.patch(
    "/{item_id}",
    response_model=ItemRead,
    summary="修改衣物",
    description=(
        "局部更新，只改传入的字段。"
        "`color` / `image_ref` 传 `null` 表示清空；`name` / `category` 不允许显式 null。"
    ),
    responses={404: {"description": "衣物不存在或不属于当前用户"}},
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
def update_item(payload: ItemUpdate, item_id: ItemIdPath, repo: ItemRepositoryDep) -> ItemRead:
    data = payload.model_dump(exclude_unset=True)
    category = data.get("category")
    if category is not None:
        data["category"] = category.value

    # 新属性的枚举值转成数据库里的字符串；显式 null 保留（= 清空该属性）。
    for key in ("season", "thickness", "occasion"):
        value = data.get(key)
        if value is not None:
            data[key] = value.value

    item = repo.update_item(item_id, **data)
    if item is None:
        raise _not_found()
    return ItemRead.model_validate(item)


@router.delete(
    "/{item_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除衣物",
    description="删除成功返回 204 且无响应体；衣物不存在或不属于当前用户返回 404。",
    responses={404: {"description": "衣物不存在或不属于当前用户"}},
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
def delete_item(item_id: ItemIdPath, repo: ItemRepositoryDep, storage: ImageStorageDep) -> Response:
    """删衣物连带删图（Phase 4）。

    顺序是刻意的：**锁定父行 → 记下图片键 → 删数据库行（子表 CASCADE）→ 提交 →
    删文件**。反过来会留下"行还在、文件没了"的状态 —— 那比孤儿文件严重：
    孤儿文件只是占空间，缺文件是**读图 404 但数据看起来正常**。

    提交结果未知（`CommitOutcomeUnknown`）时**不删文件**：这一刻"行删没删"没有答案，
    删文件就可能删掉仍被引用的那一张。让它成为孤儿，是这里唯一安全的选择。
    """
    deleted, image_key = repo.delete_item_with_image(item_id)
    if not deleted:
        raise _not_found()

    if image_key is not None:
        storage.delete(image_key)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# 图片（Phase 4）
# ---------------------------------------------------------------------------
#
# 三个端点共用一条授权链：`ItemRepositoryDep` 里已经绑定了当前 `UserContext`，
# 所有查询天然带 `user_id` 过滤。因此"跨用户读图/换图/删图"在 SQL 层就是 0 行，
# 对外与"不存在"完全同形 —— 不需要在路由里再写一次归属判断。
#
# 写操作（POST / DELETE）额外要求 `Origin` 与 CSRF 令牌，与其它写端点一致；
# GET 不加，只读请求不改变状态（CSRF 针对的是"借浏览器身份改数据"）。

_ITEM_IMAGE_NOT_FOUND_CODE = "item_image_not_found"
_ITEM_IMAGE_NOT_FOUND_MESSAGE = "图片不存在"


def _image_not_found() -> NotFoundError:
    return NotFoundError(_ITEM_IMAGE_NOT_FOUND_MESSAGE, code=_ITEM_IMAGE_NOT_FOUND_CODE)


#: 取图响应头。三条各有明确目的：
#: - `Cache-Control: private, no-store`：图片是私人内容，不能被共享缓存留存；
#:   `private` 也不足以表达"别存"，因此直接 `no-store`。
#: - `nosniff`：即使有人把 SVG 之类的字节塞进来（本版不会），也不让浏览器猜类型。
#: - `Content-Disposition: inline`：允许直接展示，但**不给**客户端可写的文件名。
_IMAGE_HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Disposition": 'inline; filename="image"',
}


@router.post(
    "/{item_id}/image",
    response_model=ItemImageRead,
    status_code=status.HTTP_201_CREATED,
    summary="上传/替换衣物图片",
    description=(
        "上传当前用户某件衣物的图片。**每件衣物最多一张**：再次上传即替换，"
        "旧文件在数据库提交成功后才删除。仅接受 JPEG / PNG，且以解码结果为准 —— "
        "声明的 Content-Type 与文件名后缀都会被忽略。"
    ),
    responses={
        404: {"description": "衣物不存在或不属于当前用户"},
        413: {"description": "文件过大"},
        415: {"description": "不是 JPEG / PNG"},
        422: {"description": "图片无法解码，或尺寸/像素数越界"},
    },
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
async def upload_item_image(
    item_id: ItemIdPath,
    file: Annotated[UploadFile, File(description="图片文件（JPEG / PNG）")],
    repo: ItemRepositoryDep,
    storage: ImageStorageDep,
) -> ItemImageRead:
    """先确认衣物归属，再碰字节 —— 越权请求不消耗解码与写盘。"""
    if repo.get_item(item_id) is None:
        raise _image_not_found()

    settings = get_settings()
    # 多读 1 字节就能判断"超没超"，不必把整个请求体塞进内存再量
    data = await file.read(settings.max_upload_bytes + 1)
    await file.close()

    normalized = normalize_image(
        data,
        max_bytes=settings.max_upload_bytes,
        max_side=settings.max_image_side,
        max_pixels=settings.max_image_pixels,
    )

    storage_key = storage.save(normalized.data, extension=normalized.extension)
    try:
        result = repo.replace_image(
            item_id,
            storage_key=storage_key,
            content_type=normalized.content_type,
            byte_size=normalized.byte_size,
            width=normalized.width,
            height=normalized.height,
        )
    except CommitOutcomeUnknown:
        # **提交结果未知：文件必须留着。** 这一刻 COMMIT 可能已经在服务端生效，
        # 库里那条 `item_images` 正指着这个文件 —— 删掉它就是"有行、无文件"，
        # 也就是数据损坏。宁可留下一个待清理的孤儿（它只占空间）。
        logger.warning(
            "item image commit outcome unknown; keeping the new file: item_id=%s", item_id
        )
        raise
    except BaseException:
        # 到这里说明失败发生在**提交之前**（解码后的写库/flush）：事务确定没提交，
        # 刚写的文件没有任何行引用它，必须当场清掉，否则就是孤儿文件。
        # 原始异常照旧上抛，由统一处理器给 500。
        storage.delete(storage_key)
        raise

    if result is None:  # pragma: no cover - 上面已确认过归属，并发删除才会走到
        storage.delete(storage_key)
        raise _image_not_found()

    image, replaced_key = result
    if replaced_key is not None:
        # 旧图**只在提交成功之后**删：反过来（先删文件后提交）一旦提交失败，
        # 库里还指着旧图，磁盘上却没有了 —— 那是真正的数据损坏。
        storage.delete(replaced_key)

    return ItemImageRead.model_validate(image)


@router.get(
    "/{item_id}/image",
    response_class=FileResponse,
    summary="读取衣物图片",
    description="只返回当前用户自己衣物的图片；他人衣物与不存在的衣物同为 404。",
    responses={
        200: {"content": {"image/jpeg": {}, "image/png": {}}},
        404: {"description": "衣物或图片不存在，或不属于当前用户"},
    },
)
def read_item_image(item_id: ItemIdPath, repo: ItemRepositoryDep, storage: ImageStorageDep):
    image = repo.get_image(item_id)
    if image is None:
        raise _image_not_found()

    try:
        path = storage.path_for(image.storage_key)
    except ValueError:
        # 键不合法只可能来自"数据库被直接改过"。对外 404，不解释原因，
        # 也不把键写进日志（它就是定位文件的信息）。
        raise _image_not_found() from None
    if not path.is_file():
        # 行在、文件不在：数据不一致。对外仍是 404（客户端无从修复），
        # 但服务端要知道 —— 这是需要人工介入的那种状态。
        logger.warning("item image file missing on disk: item_id=%s", item_id)
        raise _image_not_found()

    return FileResponse(
        path,
        media_type=image.content_type,
        headers=_IMAGE_HEADERS,
    )


@router.delete(
    "/{item_id}/image",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除衣物图片",
    description="删除当前用户某件衣物的图片；没有图片或不属于当前用户都返回 404。",
    responses={404: {"description": "衣物或图片不存在，或不属于当前用户"}},
    dependencies=[Depends(require_origin), Depends(require_csrf)],
)
def delete_item_image(
    item_id: ItemIdPath, repo: ItemRepositoryDep, storage: ImageStorageDep
) -> Response:
    result = repo.remove_image(item_id)
    if result is None or not result[0]:
        raise _image_not_found()

    _removed, storage_key = result
    if storage_key is not None:
        # 只有 `remove_image` **成功返回**才删文件；它在提交结果未知时抛
        # `CommitOutcomeUnknown`，根本走不到这里 —— 那时行可能还在，删文件就是
        # 制造"有行、无文件"。
        storage.delete(storage_key)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
