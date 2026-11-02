"""图片校验与重编码（`app/services/image_pipeline.py`）的单元测试。

API 层的用例证明"端到端行为"，这里固定**每一类拒绝的具体原因**
（`details.reason`）—— 因为对外错误码只有三个，成因却必须可区分，
否则排障时只能靠猜。
"""

from __future__ import annotations

import io

import pytest
from app.core.errors import InvalidImage, PayloadTooLarge, UnsupportedMediaType
from app.services.image_pipeline import normalize_image
from PIL import Image

MAX_BYTES = 5 * 1024 * 1024
MAX_SIDE = 6000
MAX_PIXELS = 16_000_000


def _run(data: bytes, *, max_bytes=MAX_BYTES, max_side=MAX_SIDE, max_pixels=MAX_PIXELS):
    return normalize_image(data, max_bytes=max_bytes, max_side=max_side, max_pixels=max_pixels)


def _png(size=(8, 8)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (10, 20, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


def _jpeg(size=(8, 8), exif: bytes | None = None) -> bytes:
    buffer = io.BytesIO()
    image = Image.new("RGB", size, (200, 100, 50))
    params = {"format": "JPEG"}
    if exif is not None:
        params["exif"] = exif
    image.save(buffer, **params)
    return buffer.getvalue()


def _reason(exc: BaseException) -> str:
    return (exc.details or {}).get("reason", "")


# ---------------------------------------------------------------------------
# 通过
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "builder,fmt,ext,ctype",
    [
        (_png, "PNG", ".png", "image/png"),
        (_jpeg, "JPEG", ".jpg", "image/jpeg"),
    ],
)
def test_accepts_jpeg_and_png_and_reports_decoded_type(builder, fmt, ext, ctype):
    result = _run(builder())

    assert result.source_format == fmt
    assert result.extension == ext
    assert result.content_type == ctype
    assert result.byte_size == len(result.data)
    # 输出必须是**可再次解码**的完整图片，不是原字节
    with Image.open(io.BytesIO(result.data)) as image:
        assert image.size == (8, 8)


def test_reencoded_output_carries_no_metadata():
    exif = Image.Exif()
    exif[0x010E] = "shot-at-home"
    result = _run(_jpeg(exif=exif.tobytes()))

    assert b"shot-at-home" not in result.data
    with Image.open(io.BytesIO(result.data)) as image:
        assert not image.getexif()


def test_png_transparency_survives_reencode():
    buffer = io.BytesIO()
    Image.new("RGBA", (4, 4), (0, 0, 0, 0)).save(buffer, format="PNG")
    result = _run(buffer.getvalue())

    with Image.open(io.BytesIO(result.data)) as image:
        assert image.mode in ("RGBA", "LA", "P")
        assert image.convert("RGBA").getpixel((0, 0))[3] == 0


# ---------------------------------------------------------------------------
# 拒绝
# ---------------------------------------------------------------------------


def test_empty_payload():
    with pytest.raises(InvalidImage) as excinfo:
        _run(b"")
    assert _reason(excinfo.value) == "empty_file"


def test_request_byte_limit():
    with pytest.raises(PayloadTooLarge) as excinfo:
        _run(_png(), max_bytes=10)
    assert _reason(excinfo.value) == "request_too_large"


def test_unidentified_payload():
    with pytest.raises(InvalidImage) as excinfo:
        _run(b"\x00\x01\x02 not an image")
    assert _reason(excinfo.value) == "unidentified"


def test_gif_is_unsupported_even_though_it_decodes():
    buffer = io.BytesIO()
    Image.new("P", (4, 4)).save(buffer, format="GIF")
    with pytest.raises(UnsupportedMediaType) as excinfo:
        _run(buffer.getvalue())
    assert _reason(excinfo.value) == "unsupported_format"


def test_side_limit_checked_before_decoding():
    """单边超限在"读头"阶段就拒 —— 不能先把 6001×6001 解出来再判断。"""
    with pytest.raises(InvalidImage) as excinfo:
        _run(_png((32, 8)), max_side=16)
    assert _reason(excinfo.value) == "side_too_large"


def test_pixel_limit():
    with pytest.raises(InvalidImage) as excinfo:
        _run(_png((16, 16)), max_pixels=100)
    assert _reason(excinfo.value) == "too_many_pixels"


def test_truncated_jpeg_fails_verification():
    broken = _jpeg(size=(64, 64))[:-200]
    with pytest.raises(InvalidImage) as excinfo:
        _run(broken)
    assert _reason(excinfo.value) in {"verify_failed", "decode_failed", "malformed_header"}


def test_png_that_cannot_shrink_below_limit_is_rejected():
    """PNG 是无损格式：压不下去就只能拒绝，不能偷偷存一个超限文件。

    直接测 `_encode`：从公开入口造这个场景要先让"输入 ≤ 上限、输出 > 上限"同时成立，
    而 Pillow 重编码 PNG 通常只会更小 —— 那种构造又脆又假。这里断言的是
    **分支本身**：超过上限且无降质空间 → `PayloadTooLarge`。
    """
    from app.services.image_pipeline import _encode

    image = Image.new("RGB", (64, 64), (1, 2, 3))
    with pytest.raises(PayloadTooLarge) as excinfo:
        _encode(image, fmt="PNG", max_bytes=16)
    assert _reason(excinfo.value) == "encoded_too_large"


def test_jpeg_is_recompressed_to_fit_the_limit():
    """JPEG 允许降质量：产物必须**真的**落在上限内（而不是"大约没问题"）。"""
    from app.services.image_pipeline import _encode

    noisy = Image.effect_noise((96, 96), 150).convert("RGB")

    relaxed = _encode(noisy, fmt="JPEG", max_bytes=1_000_000)
    # 上限设在"默认质量刚好放不下"的位置：必须再降一级才可能满足。
    # 用相对值而不是写死的字节数 —— 写死会让这条用例随 Pillow 版本漂移。
    limit = len(relaxed) - 1
    squeezed = _encode(noisy, fmt="JPEG", max_bytes=limit)

    assert len(squeezed) <= limit, "降质后仍未落到上限内"
    assert len(squeezed) < len(relaxed), "上限收紧后应当真的降质，而不是原样输出"

    with pytest.raises(PayloadTooLarge) as excinfo:
        _encode(noisy, fmt="JPEG", max_bytes=16)
    assert _reason(excinfo.value) == "encoded_too_large"
