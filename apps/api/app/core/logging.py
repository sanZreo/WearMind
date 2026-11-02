"""日志配置。

- text 格式便于本地开发阅读；json 格式便于后续日志采集。
- 每条日志自动带上 request_id，便于串联一次请求的完整链路。
- **出站一律过脱敏过滤器**（§12.1 / T9）：规则只在 `app/core/redact.py` 一处，
  这里只负责把它挂到 handler 上。挂 handler 而不是挂 logger，是为了让
  `logging.getLogger(__name__)` 这种随模块名变化的 logger 也覆盖到 ——
  逐个 logger 挂过滤器，新增模块时必然漏。
"""

from __future__ import annotations

import contextvars
import json
import logging
import sys
from datetime import UTC, datetime

from app.core.redact import RedactionFilter, redact_text

request_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")


def get_request_id() -> str:
    return request_id_ctx.get()


class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = get_request_id()
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "request_id": getattr(record, "request_id", "-"),
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        extra = getattr(record, "extra_fields", None)
        if isinstance(extra, dict):
            payload.update(extra)
        return json.dumps(payload, ensure_ascii=False)


class RedactingFormatter(logging.Formatter):
    """先 `format()`、再对**最终文本**脱敏（Phase 13 修的长期遗留）。

    为什么必须在这一层：`record.exc_info` 是 formatter 在过滤器**之后**渲染的，
    所以 `logger.exception(...)` 打出来的堆栈从来没有经过 `RedactionFilter`。
    而堆栈恰恰是最容易带出东西的地方 —— SQLAlchemy 的
    `[parameters: (...)]`、psycopg 的连接异常里的整条 DSN、供应商 SDK 的
    request/response 片段。

    在最终文本上再过一遍规则，是唯一"对 text 与 json 都成立、且不依赖每个调用方
    记得别写"的做法。代价是：堆栈里的邮箱、令牌会变成占位符 —— 那是本意。
    """

    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))


class RedactingJsonFormatter(JsonFormatter):
    """JSON 同理：序列化**之后**整体脱敏。

    只替换其中的字符串内容，不会破坏 JSON（所有占位符都不含引号/反斜杠）。
    """

    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))


TEXT_FORMAT = "%(asctime)s %(levelname)-8s [%(request_id)s] %(name)s: %(message)s"


def setup_logging(level: str = "INFO", fmt: str = "text") -> None:
    handler = logging.StreamHandler(stream=sys.stdout)
    # 顺序：先脱敏再补 request_id。脱敏必须发生在任何格式化之前 ——
    # 两个过滤器谁先谁后不影响 request_id，但脱敏晚一步就会漏掉被它改写前的值。
    handler.addFilter(RedactionFilter())
    handler.addFilter(RequestIdFilter())
    if fmt == "json":
        handler.setFormatter(RedactingJsonFormatter())
    else:
        handler.setFormatter(RedactingFormatter(TEXT_FORMAT, datefmt="%H:%M:%S"))

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)

    # uvicorn 自带 handler 会重复输出，统一交给 root
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
