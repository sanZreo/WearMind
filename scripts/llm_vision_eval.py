#!/usr/bin/env python
"""视觉识别小样例评估（WearMind Phase 17）。

## 它回答什么问题

不是"准确率是多少"，而是三个能直接拿去做决定的问题：

1. **字段完整性**：类别与颜色有没有给出、是不是变成了 `unknown`；
2. **自曝程度**：模型有没有在 `uncertain` 里说自己不确定（不肯说的模型更危险）；
3. **人工纠正**：人看同一张图时会改成什么 —— 这一列**留空由你填**。

## 为什么不算百分比

样例集只有个位数时，任何百分比都是在给噪声加小数点。所以这里只报计数
（成功/失败/unknown/自报不确定），把"准不准"留给人对着图和结果判断。

## 默认不发请求

不带 `--call` 时只列出样例与将要发送的内容。真实调用要显式写出来，并且：
- 最多 `--max-samples` 张（默认 5，硬上限 6）；
- 只发样例目录里的这些图片，**不发**衣柜、历史、偏好或提示词之外的任何数据；
- 每张都走与线上完全相同的提示词与 `VisionDraftResult` Schema。

## 与线上路径的差别（必须知道）

本脚本直接调用模型层，**不经过**草稿落库、临时资产与 `draft_from_vision` 的二次
归一化。因此：结果能说明"模型回了什么"，不能说明"保存到衣柜后长什么样"。
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from datetime import datetime
from pathlib import Path

# apps/api 必须在 sys.path 上，否则 `import app` 找不到（不依赖安装）
API_ROOT = Path(__file__).resolve().parents[1] / "apps" / "api"
sys.path.insert(0, str(API_ROOT))

from app.core.config import Settings
from app.llm import Capability, LlmClient, LlmError, VisionRequest
from app.services.item_draft import (
    VISION_SYSTEM_PROMPT,
    VISION_USER_PROMPT,
    VisionDraftResult,
)

MAX_SAMPLES_HARD_LIMIT = 6
DEFAULT_SAMPLES = Path(__file__).resolve().parents[1] / "var" / "e2e" / "p17_samples"
SDK_SUFFIXES = {".jpg", ".jpeg", ".png"}

FIELDS = [
    "sample",
    "bytes",
    "media_type",
    "status",
    "category",
    "color",
    "name",
    "uncertain",
    "self_notes",
    "latency_ms",
    "error_category",
    "expected_category",
    "expected_color",
    "human_correction",
]


def _load_settings() -> tuple[Settings, str]:
    """显式指向 apps/api/.env：从仓库根运行时不能静默退化成默认值。"""
    env_file = API_ROOT / ".env"
    if env_file.is_file():
        return Settings(_env_file=env_file), str(env_file)
    return Settings(), "未找到 apps/api/.env（使用默认值 + 进程环境变量）"


def _sniff_image(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    return None


def _sidecar(image: Path) -> dict[str, object]:
    """同名 `.json` 侧车：可写期望值与备注，全部可选。"""
    path = image.with_suffix(".json")
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _collect(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(
        path for path in directory.iterdir() if path.suffix.lower() in SDK_SUFFIXES
    )


def _fmt(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "/".join(str(item) for item in value)
    return str(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="视觉识别小样例评估：默认只列样例，不发请求",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python scripts/llm_vision_eval.py\n"
            "  python scripts/llm_vision_eval.py --call --max-samples 3\n"
        ),
    )
    parser.add_argument("--samples", type=Path, default=DEFAULT_SAMPLES, help="样例目录")
    parser.add_argument("--call", action="store_true", help="显式发起真实调用（默认不调用）")
    parser.add_argument(
        "--max-samples",
        type=int,
        default=5,
        help=f"最多评估几张（默认 5，硬上限 {MAX_SAMPLES_HARD_LIMIT}）",
    )
    parser.add_argument("--out", type=Path, default=None, help="CSV 输出路径")
    args = parser.parse_args(argv)

    if args.max_samples < 1 or args.max_samples > MAX_SAMPLES_HARD_LIMIT:
        print(f"BLOCKED --max-samples 必须在 1–{MAX_SAMPLES_HARD_LIMIT} 之间")
        return 2

    samples = _collect(args.samples)[: args.max_samples]
    if not samples:
        print(f"没有可用样例：{args.samples}（放入 JPEG/PNG 再来）")
        return 2

    settings, source = _load_settings()
    client = LlmClient(settings)
    try:
        info = client.info
        print("\n视觉评估")
        print("=" * 78)
        print(f"配置来源   {source}")
        print(f"模型       {info.provider} / {info.model} fake={info.fake}")
        print(f"视觉声明   {'可用' if info.supports(Capability.vision) else '未声明（识别会被禁用）'}")
        print(f"样例       {len(samples)} 张，来自 {args.samples}")
        print(f"预算       总 {settings.draft_vision_timeout_s}s/张，"
              f"单图 ≤{settings.llm_max_image_bytes // (1024 * 1024)}MiB")
        print("=" * 78)

        if not args.call:
            for image in samples:
                meta = _sidecar(image)
                print(f"  - {image.name}{'  ' + str(meta.get('note')) if meta.get('note') else ''}")
            print("\n未发请求（加 --call 才会调用）。")
            print("注意：样例应是**合成图或你本人授权**的图片，不要放他人照片。")
            return 0

        if info.fake:
            print("\n注意：当前是 fake 适配器，输出是模拟结果，不能作为识别能力证据。")
        if not info.supports(Capability.vision):
            print("\nBLOCKED 模型没有声明 vision（先设 ONLINE_MODEL_VISION=true 并确认能看图）")
            return 2

        rows: list[dict[str, str]] = []
        for image in samples:
            data = image.read_bytes()
            media_type = _sniff_image(data)
            meta = _sidecar(image)
            expect = meta.get("expect") if isinstance(meta.get("expect"), dict) else {}
            row = {key: "" for key in FIELDS}
            row.update(
                sample=image.name,
                bytes=str(len(data)),
                media_type=media_type or "unknown",
                expected_category=_fmt(expect.get("category")),
                expected_color=_fmt(expect.get("color")),
            )

            if media_type is None:
                row.update(status="skipped", error_category="not_jpeg_or_png")
                rows.append(row)
                continue
            if len(data) > settings.llm_max_image_bytes:
                row.update(status="skipped", error_category="image_too_large")
                rows.append(row)
                continue

            started = time.monotonic()
            try:
                result = client.generate_structured_vision(
                    VisionRequest(
                        image=data,
                        media_type=media_type,
                        prompt=VISION_USER_PROMPT,
                        system=VISION_SYSTEM_PROMPT,
                        max_output_tokens=min(256, settings.llm_max_output_tokens),
                    ),
                    VisionDraftResult,
                    total_timeout_s=settings.draft_vision_timeout_s,
                )
            except LlmError as exc:
                row.update(
                    status="failed",
                    latency_ms=str(int((time.monotonic() - started) * 1000)),
                    error_category=exc.category.value,
                    # 不把异常消息写进 CSV：它可能带供应商终端的措辞
                )
                rows.append(row)
                continue

            draft = result.value
            row.update(
                status="ok",
                category=draft.category,
                color=_fmt(draft.color),
                name=_fmt(draft.name),
                uncertain=_fmt(draft.uncertain),
                self_notes=_fmt(draft.notes),
                latency_ms=str(result.latency_ms),
            )
            rows.append(row)

        out_path = args.out or (
            args.samples / f"eval-{datetime.now().strftime('%Y%m%d-%H%M%S')}.csv"
        )
        with out_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)

        ok = [row for row in rows if row["status"] == "ok"]
        unknown = [row for row in ok if row["category"] == "unknown"]
        unsure = [row for row in ok if row["uncertain"]]
        failed = [row for row in rows if row["status"] == "failed"]
        print("\n逐条结果（类别 / 颜色 / 自报不确定 / 耗时）")
        for row in rows:
            print(
                f"  {row['sample']:<22} {row['status']:<7} "
                f"{row['category'] or row['error_category']:<14} "
                f"{row['color'] or '-':<10} {row['uncertain'] or '-':<14} {row['latency_ms']} ms"
            )

        print("\n计数（不是准确率）")
        print(f"  成功 {len(ok)} / 共 {len(rows)}；失败 {len(failed)}")
        print(f"  类别为 unknown {len(unknown)}；自报不确定 {len(unsure)}")
        print(f"  CSV 已写入 {out_path}")
        print("  请人工核对图片与结果，把纠正写进 human_correction 列。")
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
