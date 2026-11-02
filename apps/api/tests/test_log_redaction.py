"""异常链与最终输出的脱敏（Phase 13：关闭 Phase 3 遗留）。

## 为什么必须在 **formatter 层**测

`RedactionFilter` 挂在 handler 上，但 `record.exc_info` 是 formatter **之后**才渲染的
—— 也就是说 `logger.exception(...)` 打出来的堆栈从未经过过滤器。这条路径以前只靠
"调用方记得别写"来保证，而"记得"不是保证。

这些用例因此全部**取最终字符串**（text 或 json 的格式化结果）来断言，而不是查
`record.msg`：只有最终输出才是真正会进日志文件、被人贴进工单的东西。

## 合成凭据

下面所有口令/令牌/PHC 都是当场编的，只在本文件里存在；`DSN` 指向一个不存在的主机，
**不会**发起任何连接。真实 `.env`、真实密钥、真实用户数据一概不读。
"""

from __future__ import annotations

import io
import json
import logging

import pytest
from app.core.config import AppEnv, Settings
from app.core.logging import (
    TEXT_FORMAT,
    RedactingFormatter,
    RedactingJsonFormatter,
    RequestIdFilter,
)
from app.core.redact import RedactionFilter
from app.db.session import _safe_failure_detail

#: 合成凭据（不是任何真实密钥）
SYNTH_PASSWORD = "Sup3r-Synth-Passw0rd"
SYNTH_EMAIL = "leak.check@example.com"
SYNTH_TOKEN = "A" * 43
SYNTH_PHC = "$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHR2YWx1ZQ$F1n0aQ9zXk3jYbWc7pRtUv2sLm4hGd8eKq6oZx1yNcA"
SYNTH_DSN = f"postgresql+psycopg://wearmind:{SYNTH_PASSWORD}@db.invalid:5432/wearmind"
SYNTH_PARAM_MARKER = "PARAM-MARKER-9f3a"


def _handler(fmt: str) -> tuple[logging.StreamHandler, io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    # 与 `setup_logging()` 完全相同的接线顺序
    handler.addFilter(RedactionFilter())
    handler.addFilter(RequestIdFilter())
    if fmt == "json":
        handler.setFormatter(RedactingJsonFormatter())
    else:
        handler.setFormatter(RedactingFormatter(TEXT_FORMAT, datefmt="%H:%M:%S"))
    return handler, stream


def _logger(name: str, handler: logging.Handler) -> logging.Logger:
    logger = logging.getLogger(f"tests.redaction.{name}")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    return logger


def _raise_with_everything() -> None:
    raise RuntimeError(
        f"connect failed dsn={SYNTH_DSN} phc={SYNTH_PHC} token={SYNTH_TOKEN} "
        f"mail={SYNTH_EMAIL} [parameters: ('{SYNTH_PARAM_MARKER}', 1)]"
    )


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_traceback_is_scrubbed_in_both_formats(fmt):
    handler, stream = _handler(fmt)
    logger = _logger(fmt, handler)

    try:
        _raise_with_everything()
    except RuntimeError:
        logger.exception("unhandled error on POST /api/v1/items")

    output = stream.getvalue()

    for secret in (SYNTH_PASSWORD, SYNTH_EMAIL, SYNTH_TOKEN, SYNTH_PHC, SYNTH_PARAM_MARKER):
        assert secret not in output, f"{fmt} 输出里仍有 {secret!r}"
    # DSN 的主机/库名保留（排障要用），用户信息段必须消失
    assert "wearmind:" not in output
    assert "db.invalid" in output or fmt == "json"

    # 阳性对照：堆栈本身还在（否则"看不出问题"也是一种事故）
    if fmt == "json":
        payload = json.loads(output)
        assert "Traceback" in payload["exc_info"]
        assert "unhandled error on POST /api/v1/items" in payload["message"]
    else:
        assert "Traceback" in output
        assert "RuntimeError" in output
        assert "unhandled error on POST /api/v1/items" in output


def test_json_output_stays_valid_after_redaction():
    handler, stream = _handler("json")
    logger = _logger("json-valid", handler)

    logger.info('auth failed for %s via %s', SYNTH_EMAIL, "password=hunter2")

    payload = json.loads(stream.getvalue())
    assert payload["level"] == "INFO"
    assert SYNTH_EMAIL not in payload["message"]


def test_benign_log_line_is_not_mangled():
    """阳性对照：脱敏不能把普通日志改成看不懂的东西。"""
    handler, stream = _handler("text-benign")
    logger = _logger("text-benign", handler)

    logger.info("items.list user=%s count=%d took_ms=%.1f", "0123456789abcdef", 3, 12.5)

    output = stream.getvalue()
    assert "items.list" in output
    assert "count=3" in output
    assert "took_ms=12.5" in output


def test_filter_does_not_break_percent_formatting():
    """键值规则不能在 `%s` 模板上开火：那会让 `record.getMessage()` 直接抛错。"""
    handler, stream = _handler("text-template")
    logger = _logger("text-template", handler)

    logger.info("token=%s mail=%s", SYNTH_TOKEN, SYNTH_EMAIL)

    output = stream.getvalue()
    assert SYNTH_TOKEN not in output
    assert SYNTH_EMAIL not in output
    assert "token=" in output


def test_sqlalchemy_parameters_are_not_written_to_logs(db_session, dev_user):
    """参数块里装的是用户内容；语句里的约束名要留着（否则排障变成猜谜）。

    这里用的是**真实**的 SQLAlchemy 异常：CHECK 约束失败时，驱动把整行值
    （含 `:name` 参数）拼进 `DETAIL`，SQLAlchemy 再补一段 `[parameters: ...]`。
    只靠"源头别写"挡不住它 —— 这是 formatter 层存在的原因。
    """
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    handler, stream = _handler("text-sql")
    logger = _logger("text-sql", handler)

    try:
        with db_session.begin_nested():
            db_session.execute(
                text(
                    "INSERT INTO items (user_id, name, category) VALUES (:user_id, :name, :bad)"
                ),
                {"user_id": dev_user.id, "name": SYNTH_PARAM_MARKER, "bad": "not-a-category"},
            )
    except IntegrityError:
        logger.exception("persist failed")

    output = stream.getvalue()
    assert SYNTH_PARAM_MARKER not in output, "参数块里的用户内容不能进日志"
    assert "ck_items_category_valid" in output, "约束名要留着，否则排障只能猜"


def test_health_detail_is_redacted_and_fails_closed_in_production():
    dev = Settings(_env_file=None, database_url="", app_env=AppEnv.development)
    failure = RuntimeError(f"connection failed: {SYNTH_DSN}")

    detail = _safe_failure_detail(failure, dev)
    assert SYNTH_PASSWORD not in detail
    assert "RuntimeError" in detail

    prod = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://wearmind:secret@db:5432/wearmind",
        app_env=AppEnv.production,
        cookie_secure=True,
        cors_origins="https://wearmind.example.com",
    )
    production_detail = _safe_failure_detail(failure, prod)
    assert production_detail == "RuntimeError（详情见服务端日志）"
    assert "db.invalid" not in production_detail
