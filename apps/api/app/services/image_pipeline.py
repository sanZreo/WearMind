"""图片校验与重编码（Phase 4）。

**输入是不可信字节，输出是本系统自己生成的干净图片。**

## 为什么必须"解码后再重编码"，而不是"校验后原样存"

1. **原始字节里带什么，我们无法逐字段审完**：EXIF（含 GPS 坐标）、XMP、ICC、
   PNG 的 `tEXt` 分块、JPEG 的注释段……其中任何一段都可能包含拍摄地点、设备
   序列号，甚至是"看起来像图片"的另一段可执行内容（多格式夹带）。
   重编码只搬运像素，元数据天然消失 —— 这是**结构性**的移除，不是黑名单式的清理。
2. **只验不转**会让"解码器能过、下游不能过"的畸形文件留在盘上；重编码等于把
   不可信字节换成我们亲手产出的字节。
3. 顺带解决方向问题：`exif_transpose` 把 EXIF 里的旋转直接烘进像素，
   之后即使 EXIF 被清掉，图片也不会躺倒。

## 不信任的三样东西

客户端声明的 **MIME**、**文件名后缀**、**Content-Length**。类型一律以
`Image.open()` 识别出的 `format` 为准；大小一律以实际读到的字节与解码后的
像素为准。声明与实际不符时按实际处理，绝不通融。
"""

from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

from app.core.errors import InvalidImage, PayloadTooLarge, UnsupportedMediaType
from app.models.enums import ImageContentType

#: 解码格式 → (对外 content-type, 存储后缀)。**只有这两项**能落到磁盘。
_FORMATS: dict[str, tuple[str, str]] = {
    "JPEG": (ImageContentType.jpeg.value, ".jpg"),
    "PNG": (ImageContentType.png.value, ".png"),
}

#: JPEG 重编码的起始质量与下限。逐级降质只为"压到上限以内"，
#: 下限兜住"降到底也压不下来"的情况（那时按超限处理，而不是无限循环）。
_JPEG_QUALITY_START = 85
_JPEG_QUALITY_STEP = 15
_JPEG_QUALITY_FLOOR = 40


@dataclass(frozen=True)
class NormalizedImage:
    """重编码后的产物。`data` 是**唯一**允许写盘的内容。"""

    data: bytes
    content_type: str
    extension: str
    width: int
    height: int
    source_format: str

    @property
    def byte_size(self) -> int:
        return len(self.data)


def normalize_image(
    data: bytes,
    *,
    max_bytes: int,
    max_side: int,
    max_pixels: int,
) -> NormalizedImage:
    """校验 + 重编码。任何不满足条件的输入都以 4xx `AppError` 结束。

    顺序刻意是"先便宜后昂贵"：字节数 → 头部尺寸 → `verify()` → 真正 `load()`。
    这样"声明 50000×50000 的 PNG"在解码前就被拒，不会先把内存吃光再报错。
    """
    if not data:
        raise InvalidImage("empty_file")
    if len(data) > max_bytes:
        raise PayloadTooLarge("request_too_large")

    fmt, declared_size = _probe(data, max_side=max_side, max_pixels=max_pixels)

    # `verify()` 只做结构校验（CRC / 分块完整性），不保留解码结果，
    # 因此必须重新 open 一次才能取像素。
    _verify(data)

    return _decode_and_reencode(
        data, fmt=fmt, declared_size=declared_size, max_bytes=max_bytes, max_pixels=max_pixels
    )


def _probe(data: bytes, *, max_side: int, max_pixels: int) -> tuple[str, tuple[int, int]]:
    """只读文件头：拿到真实格式与声明尺寸，并在这里挡掉"巨大尺寸"。"""
    try:
        with Image.open(io.BytesIO(data)) as probe:
            fmt = probe.format or ""
            size = probe.size
    except UnidentifiedImageError as exc:
        # 不是任何已知图片格式（可能是文本、压缩包、被截断的文件）
        raise InvalidImage("unidentified") from exc
    except Image.DecompressionBombError as exc:
        # Pillow 自己的炸弹阈值（远高于我们的上限）先炸了 —— 结论同样是"太大"
        raise InvalidImage("too_many_pixels") from exc
    except OSError as exc:
        # 头部可读但结构损坏
        raise InvalidImage("malformed_header") from exc

    if fmt not in _FORMATS:
        # GIF / WebP / HEIC / BMP …… 能解码但不在允许集合内
        raise UnsupportedMediaType("unsupported_format")

    width, height = size
    if width <= 0 or height <= 0:
        raise InvalidImage("bad_dimensions")
    if width > max_side or height > max_side:
        raise InvalidImage("side_too_large")
    if width * height > max_pixels:
        raise InvalidImage("too_many_pixels")
    return fmt, size


def _verify(data: bytes) -> None:
    """结构完整性校验（CRC、分块、扫描段）。

    单独一步而不是并进 `_probe`：`verify()` 会把对象置为不可再用（Pillow 的约定），
    和"读头拿尺寸"混在一起写，后来者很容易在 verify 之后继续调用 `size` 而踩空。
    """
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise InvalidImage("verify_failed") from exc


def _decode_and_reencode(
    data: bytes,
    *,
    fmt: str,
    declared_size: tuple[int, int],
    max_bytes: int,
    max_pixels: int,
) -> NormalizedImage:
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()  # 真正解码；截断文件在这里才会暴露
            # 头里写的尺寸与实际解码出的尺寸必须一致 —— 不一致说明文件被拼接过
            if image.size != declared_size:
                raise InvalidImage("size_mismatch")
            if image.size[0] * image.size[1] > max_pixels:  # pragma: no cover - 防御性
                raise InvalidImage("too_many_pixels")

            # 把 EXIF 的方向烘进像素，之后的剥离不会让图片躺倒
            upright = ImageOps.exif_transpose(image)
            # `.copy()` + 清空 `info`：即便某个 Pillow 版本把 `info` 里的
            # `exif` / `icc_profile` 当作保存时的默认值，这里也已经没有可带的东西
            clean = upright.copy()
            clean.info = {}
            width, height = clean.size
            payload = _encode(clean, fmt=fmt, max_bytes=max_bytes)
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise InvalidImage("decode_failed") from exc

    content_type, extension = _FORMATS[fmt]
    return NormalizedImage(
        data=payload,
        content_type=content_type,
        extension=extension,
        width=width,
        height=height,
        source_format=fmt,
    )


def _encode(image: Image.Image, *, fmt: str, max_bytes: int) -> bytes:
    """只写像素，不写任何元数据。"""
    buffer = io.BytesIO()
    if fmt == "JPEG":
        # JPEG 没有 alpha 通道；调色板/灰度/CJK 等模式统一转 RGB
        if image.mode != "RGB":
            image = image.convert("RGB")
        quality = _JPEG_QUALITY_START
        while True:
            buffer.seek(0)
            buffer.truncate()
            image.save(buffer, format="JPEG", quality=quality, optimize=True)
            if buffer.tell() <= max_bytes:
                return buffer.getvalue()
            if quality <= _JPEG_QUALITY_FLOOR:
                # 降到底仍超限：按"太大"拒绝，而不是偷偷存一个超限文件
                raise PayloadTooLarge("encoded_too_large")
            quality -= _JPEG_QUALITY_STEP
    else:  # PNG：无损，压不下去就是压不下去
        if image.mode not in ("RGB", "RGBA", "L", "LA", "P"):
            image = image.convert("RGBA")
        image.save(buffer, format="PNG", optimize=True)
        if buffer.tell() > max_bytes:
            raise PayloadTooLarge("encoded_too_large")
        return buffer.getvalue()
