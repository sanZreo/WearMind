#!/usr/bin/env python
"""在线模型接入自检（WearMind Phase 17）。

## 默认不发请求

不带 `--call` 时它只读配置并给出判断：缺哪个变量、端点形状对不对、声明了哪些能力、
预算多少、`--call` 时**会**把什么数据发出去。这一步是纯本地的，不产生任何出站流量。

真实调用必须显式写出来：

    python scripts/llm_check.py                     # 只看配置
    python scripts/llm_check.py --call text         # 一次文本结构化探针
    python scripts/llm_check.py --call vision --image <授权过的测试图>

## 为什么把"发什么"印在前面

接入在线模型时最容易忽略的不是代码，而是"我这一按会发出去什么"。所以每份报告都
固定包含"将要发送"一节：文本探针发的是**脚本内置的合成句子**；视觉探针只发
`--image` 指定的那一张，不发衣柜、历史、偏好或任何用户数据。

## 报告里出现什么

只用：状态、供应商与模型名、能力、耗时、尝试次数、token 用量、错误**类别**、端点
的主机与路径（不含 query、不含凭据）。**不打印** API Key、请求体、模型输出正文、
图片内容 —— 这些一旦进了终端就会进 shell 历史与截图。

## 退出码

    0 = 配置可用（或调用成功）
    2 = 配置不可用 / 当前供应商在本阶段未实现
    3 = 调用失败（报告里给出脱敏类别）
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

# apps/api 必须在 sys.path 上，否则 `import app` 找不到（不依赖安装）
API_ROOT = Path(__file__).resolve().parents[1] / "apps" / "api"
sys.path.insert(0, str(API_ROOT))

from app.core.config import LLMProviderName, Settings
from app.llm import Capability, LlmClient, LlmError, TextRequest, VisionRequest
from app.llm.providers.openai_compat import _validate_base_url
from app.services.item_draft import (
    VISION_SYSTEM_PROMPT,
    VISION_USER_PROMPT,
    VisionDraftResult,
)
from pydantic import BaseModel, ConfigDict

OK, WARN, BLOCKED = "OK", "WARN", "BLOCKED"

#: 文本探针的固定输入。**不是**用户数据，也不是某件衣物的描述。
PROBE_PROMPT = '只输出一个 JSON 对象，形如 {"answer":"ok"}，不要输出任何其他内容。'

#: 单次运行最多允许几次真实调用。接入自检不需要更多，多了就是"在别人的账单上试"。
MAX_CALLS_HARD_LIMIT = 3


class TextProbe(BaseModel):
    """探针用的最小结构。字段故意只有一个 —— 验的是"能不能按 JSON 说话"。"""

    model_config = ConfigDict(extra="forbid")

    answer: str


def _load_settings() -> tuple[Settings, str]:
    """读配置，**显式指向 apps/api/.env**。

    运行时（uvicorn 从 `apps/api` 启动）与 Alembic 都依赖"当前目录下有 .env"。
    脚本若从仓库根调用，`Settings()` 会静默读到默认值 —— 表现是"明明配了 online，
    自检却说 fake"，这种假绿比报错更难发现。所以这里自己定位文件，并把来源印出来。
    """
    env_file = API_ROOT / ".env"
    if env_file.is_file():
        return Settings(_env_file=env_file), str(env_file)
    return Settings(), "未找到 apps/api/.env（使用默认值 + 进程环境变量）"


def _redact_endpoint(base_url: str) -> str:
    """只保留 scheme://host[:port]/path，去掉 query 与任何 userinfo。"""
    parsed = urlparse(base_url)
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{host}{port}{path}"


def _sniff_image(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    return None


def _rows(settings: Settings, client: LlmClient, source: str) -> list[tuple[str, str, str]]:
    """配置体检。返回 (项, 状态, 说明)。不发任何请求。"""
    rows: list[tuple[str, str, str]] = []
    info = client.info

    rows.append(("配置来源", OK, source))
    rows.append(("LLM_PROVIDER", OK, settings.llm_provider.value))
    if settings.llm_provider is LLMProviderName.fake:
        rows.append(
            (
                "模型来源",
                WARN,
                "fake：确定性假输出，不联网。`--call` 只能验证调用链，不能当接入证据",
            )
        )
    elif settings.llm_provider is LLMProviderName.ollama:
        rows.append(("模型来源", BLOCKED, "ollama 适配器本阶段未实现（只有 OpenAI 兼容）"))
    else:
        rows.append(("端点", OK, f"openai_compatible · {settings.online_model_provider or '未声明厂商名'}"))
        rows.append(("模型名", OK if settings.online_model_name else BLOCKED, settings.online_model_name or "未配置"))

        if not settings.online_model_base_url:
            rows.append(("base_url", BLOCKED, "未配置（形如 https://api.example.com/v1）"))
        else:
            try:
                _validate_base_url(settings.online_model_base_url)
            except ValueError as exc:
                # 消息本身不含配置值（适配器侧就是这么写的），可以直接展示
                rows.append(("base_url", BLOCKED, f"不合法：{exc}"))
            else:
                endpoint = _redact_endpoint(settings.online_model_base_url)
                if endpoint.endswith("/chat/completions"):
                    rows.append(
                        (
                            "base_url",
                            WARN,
                            (
                                f"{endpoint} —— 适配器会再拼一次 /chat/completions，"
                                "这里应该只写到 /v1"
                            ),
                        )
                    )
                elif endpoint.endswith("/v1"):
                    rows.append(("base_url", OK, endpoint))
                else:
                    rows.append(
                        ("base_url", WARN, f"{endpoint} —— 不以 /v1 结尾，确认供应商的兼容根路径")
                    )

        rows.append(
            (
                "API Key",
                OK if settings.online_model_api_key else BLOCKED,
                "已配置（不回显）" if settings.online_model_api_key else "未配置",
            )
        )
        rows.append(
            (
                "视觉声明",
                OK if settings.online_model_vision else WARN,
                "ONLINE_MODEL_VISION=true（自行声明，协议不保证）"
                if settings.online_model_vision
                else "ONLINE_MODEL_VISION=false —— 识别按钮会一直禁用",
            )
        )

    if info.unavailable_reason:
        rows.append(("可用性", BLOCKED, info.unavailable_reason))
    else:
        capabilities = ", ".join(sorted(capability.value for capability in info.capabilities))
        rows.append(("声明能力", OK, capabilities or "无"))

    rows.append(("隐私模式", OK, settings.privacy_mode.value))
    rows.append(
        (
            "预算",
            OK,
            (
                f"connect={settings.llm_connect_timeout_s}s "
                f"read={settings.llm_read_timeout_s}s "
                f"total={settings.llm_total_timeout_s}s retries={settings.llm_max_retries} "
                f"concurrency={settings.llm_max_concurrency}"
            ),
        )
    )
    rows.append(
        (
            "限制",
            OK,
            (
                f"input<={settings.llm_max_input_chars}字符 "
                f"output<={settings.llm_max_output_tokens}tokens "
                f"response<={settings.llm_max_response_bytes // 1024}KiB "
                f"image<={settings.llm_max_image_bytes // (1024 * 1024)}MiB "
                f"calls<={settings.llm_calls_per_minute}/min"
            ),
        )
    )
    rows.append(
        (
            "业务子预算",
            OK,
            f"推荐增强={settings.recommendation_enhance_timeout_s}s 识别={settings.draft_vision_timeout_s}s",
        )
    )
    return rows


def _print(rows: list[tuple[str, str, str]], title: str) -> None:
    width = max(len(name) for name, _, _ in rows) + 2
    print(f"\n{title}")
    print("=" * 78)
    for name, status, detail in rows:
        print(f"{name.ljust(width)} {status.ljust(8)} {detail}")
    print("=" * 78)


def _call_text(client: LlmClient, timeout_s: float | None, max_calls: int) -> int:
    """发 1–`max_calls` 次结构化探针。

    重复的价值在观察限流与重试：连续几次里出现 `rate_limited` 是供应商配额问题，
    而不是代码问题。每次只发同一句合成提示词，不夹带任何用户数据。
    """
    print(
        f"\n将要发送：脚本内置的一句合成提示词，共 {max_calls} 次"
        "（不含衣柜、历史、偏好或任何用户数据）"
    )
    failures = 0
    for index in range(1, max_calls + 1):
        started = time.monotonic()
        try:
            result = client.generate_structured(
                TextRequest(prompt=PROBE_PROMPT, temperature=0.0, max_output_tokens=64),
                TextProbe,
                total_timeout_s=timeout_s,
            )
        except LlmError as exc:
            failures += 1
            print(
                f"#{index} FAILED category={exc.category.value} "
                f"耗时={int((time.monotonic() - started) * 1000)}ms"
            )
            continue

        print(
            f"#{index} OK 结构化通过 | {result.info.provider}/{result.info.model} "
            f"fake={result.info.fake} 耗时={result.latency_ms}ms 尝试={result.attempts}"
        )
        if result.usage:
            print(
                f"    用量 prompt={result.usage.prompt_tokens} "
                f"completion={result.usage.completion_tokens}"
            )

    if failures:
        print(f"\n结果：{failures}/{max_calls} 次失败")
        return 3
    print("\n结果：全部成功（以上只是连通性与结构化能力，不代表回答质量）")
    return 0


def _call_vision(client: LlmClient, image_path: Path, settings: Settings) -> int:
    info = client.info
    if not info.supports(Capability.vision):
        print("\nBLOCKED 当前模型没有声明 vision 能力（设 ONLINE_MODEL_VISION=true 并确认能看图）")
        return 2
    if not image_path.is_file():
        print(f"\nBLOCKED 找不到图片：{image_path}")
        return 2

    data = image_path.read_bytes()
    media_type = _sniff_image(data)
    if media_type is None:
        print("\nBLOCKED 只接受 JPEG / PNG（按文件头判断，不看扩展名）")
        return 2
    if len(data) > settings.llm_max_image_bytes:
        print(
            f"\nBLOCKED 图片 {len(data)} 字节，超过 LLM_MAX_IMAGE_BYTES="
            f"{settings.llm_max_image_bytes}"
        )
        return 2

    print(f"\n将要发送：仅这一张图（{image_path.name}，{len(data)} 字节，{media_type}）；"
          "不含衣柜、历史或偏好")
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
        print(f"结果      FAILED category={exc.category.value}")
        print(f"耗时      {int((time.monotonic() - started) * 1000)} ms")
        return 3

    # 只报"能不能按 Schema 回话"，不打印识别出的名称/颜色 —— 那是评估脚本的事。
    print("结果      OK（结构符合 VisionDraftResult）")
    print(f"来源      {result.info.provider} / {result.info.model} fake={result.info.fake}")
    print(f"耗时      {result.latency_ms} ms（尝试 {result.attempts} 次）")
    if result.usage:
        print(
            f"用量      prompt={result.usage.prompt_tokens} completion={result.usage.completion_tokens}"
        )
    print("提示      识别结果是否准确不在本命令的判定范围（见 scripts/llm_vision_eval.py）")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="在线模型接入自检：默认只检查配置，不发请求",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python scripts/llm_check.py\n"
            "  python scripts/llm_check.py --call text\n"
            "  python scripts/llm_check.py --call vision --image var/e2e/fixtures/red.jpg\n"
        ),
    )
    parser.add_argument(
        "--call",
        choices=("text", "vision"),
        help="显式发起一次真实调用（不带这个参数时完全不出站）",
    )
    parser.add_argument("--image", type=Path, help="--call vision 时发送的图片（需你本人授权）")
    parser.add_argument(
        "--max-calls",
        type=int,
        default=1,
        help=(
            "文本探针的调用次数（默认 1，硬上限 "
            f"{MAX_CALLS_HARD_LIMIT}）；视觉固定每张 1 次"
        ),
    )
    parser.add_argument("--timeout", type=float, default=None, help="文本探针的总预算（秒），只能收紧")
    args = parser.parse_args(argv)

    if args.max_calls < 1 or args.max_calls > MAX_CALLS_HARD_LIMIT:
        print(f"BLOCKED --max-calls 必须在 1–{MAX_CALLS_HARD_LIMIT} 之间")
        return 2
    if args.call == "vision" and args.image is None:
        print("BLOCKED --call vision 需要 --image 指定一张你授权过的测试图")
        return 2

    settings, source = _load_settings()
    client = LlmClient(settings)
    try:
        rows = _rows(settings, client, source)
        _print(rows, "在线模型配置（未发任何请求）")

        blocked = [row for row in rows if row[1] == BLOCKED]
        if blocked:
            print("\n结论：配置不可用。")
            for name, _, detail in blocked:
                print(f"  - {name}: {detail}")
            print("\n只改 apps/api/.env（或部署环境的同名变量），不要把 Key 发到聊天里。")
            return 2

        print("\n结论：配置可用。文本=可用；视觉=" + (
            "可用" if client.info.supports(Capability.vision) else "未启用"
        ))
        if args.call is None:
            print("下一步（需要你明确同意后再执行）：")
            print("  python scripts/llm_check.py --call text")
            return 0

        if args.timeout is not None and args.timeout > settings.llm_total_timeout_s:
            print(
                f"\n注意：--timeout {args.timeout}s 超过 LLM_TOTAL_TIMEOUT_S="
                f"{settings.llm_total_timeout_s}s，按后者执行（只会更短）"
            )

        if args.call == "text":
            return _call_text(client, args.timeout, args.max_calls)
        return _call_vision(client, args.image, settings)
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
